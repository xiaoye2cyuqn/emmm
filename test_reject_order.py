"""_reject_round() 持久化顺序与失败恢复语义的回归测试。

当前实现顺序（_reject_round）：
    append_reject → rebuild_consecutive_rejects
    → state.json → PAUSED（仅达阈值时）→ 删 pending → 目录 fsync

顺序约束（TestOrderInvariant 静态校验）：
    * state 必须先于 PAUSED 落盘——否则 state 写失败会留下一个「已暂停但
      拒绝状态未落盘」的死 PAUSED，run_round 入口直接 skipped，事务卡死。
    * PAUSED 必须先于删 pending——先清 pending 再写 PAUSED 的话，PAUSED
      写失败时 pending 已丢、暂停标记也没写，状态无从判断。

失败语义分两种，不要混为一谈：
    (A) _reject_round 内部 PAUSED 已存在、目录 fsync 失败
        → PAUSED 文件在位、state 已更新、pending 保留。
        → 下一次 run_round 入口 `if os.path.exists(PAUSED): return
          {"skipped": "PAUSED"}` 直接跳过，必须人工检查并删除 PAUSED。
    (B) state 写入失败后重跑
        → 进 PENDING_VALID_MIN 恢复分支；该分支会重新计算连续拒绝数，
          并在 n 达到阈值时写入 PAUSED（reason 为「中止未提交轮次累计」）。
          也就是说恢复分支确实会补写 PAUSED，补的是恢复路径的标记。

本文件只覆盖这一处，不改动 test_bplus.py 或 test_blocker_fix.py。
"""

import importlib
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class _Base(unittest.TestCase):
    THRESHOLD = 1

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="rejorder-")
        self.inner = os.path.join(self.d, "inner")
        os.makedirs(self.inner)
        os.environ["ICARUS_INNER"] = self.inner
        import tick
        import validate
        import commit
        import scheduler
        importlib.reload(tick)
        importlib.reload(validate)
        importlib.reload(commit)
        self.tick = tick
        self.validate = validate
        self.commit = commit
        self.cfg = dict(scheduler.load_config(os.path.join(ROOT, "config.json")))
        self.cfg["pause_after_consecutive_rejects"] = self.THRESHOLD
        self.p = tick.paths()
        self.lock_path = os.path.join(self.inner, "tick.lock")
        self.token = self.commit.acquire_lock(self.lock_path)

    def tearDown(self):
        try:
            self.commit.release_lock(self.token)
        except Exception:
            pass
        os.environ.pop("ICARUS_INNER", None)
        import tick
        import validate
        import commit
        importlib.reload(tick)
        importlib.reload(validate)
        importlib.reload(commit)
        shutil.rmtree(self.d, ignore_errors=True)

    # ---- helpers ----
    def _run_illegal(self):
        """带非法字段 → validate_ops 判 rejected → 走 _reject_round。"""
        def model_fn(ctx, cfg, env):
            return {"events": [
                {"op": "create", "id": "t_bad", "text": "x", "bogus": 1},
            ]}
        return self.tick.run_round(self.cfg, model_fn, lock_token=self.token)

    def _pending_path(self):
        return os.path.join(self.inner, "pending.json")

    def _paused_path(self):
        return os.path.join(self.inner, "PAUSED")

    def _pending_exists(self):
        return os.path.exists(self._pending_path())

    def _paused_exists(self):
        return os.path.exists(self._paused_path())

    def _clear_paused(self):
        """模拟人工解除暂停（PAUSED 只是「停下」标记，不是数据）。"""
        try:
            os.remove(self._paused_path())
        except FileNotFoundError:
            pass

    def _state(self):
        with open(self.p["state"], encoding="utf-8") as f:
            return json.load(f)

    def _rejects(self):
        if not os.path.exists(self.p["rejects"]):
            return []
        out = []
        with open(self.p["rejects"], encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    out.append(json.loads(line))
        return out


class TestThresholdReachedFinalState(_Base):
    """阈值触发时 PAUSED / state / pending 三者必须一致。"""

    THRESHOLD = 1

    def test_all_three_consistent_after_threshold(self):
        r = self._run_illegal()
        self.assertIn("rejected", r)

        rej = self._rejects()
        self.assertEqual(len(rej), 1)
        self.assertIn("validate_ops", rej[0]["reason"])

        st = self._state()
        self.assertEqual(st["consecutive_rejects"], 1)

        self.assertTrue(self._paused_exists(), "达阈值必须写 PAUSED")
        with open(self._paused_path(), encoding="utf-8") as f:
            paused = json.load(f)
        self.assertIn("validate_ops", paused["reason"])

        self.assertFalse(self._pending_exists(), "收尾后 pending 必须删除")

    def test_below_threshold_no_paused(self):
        self.cfg["pause_after_consecutive_rejects"] = 5
        self._run_illegal()
        self.assertFalse(self._paused_exists())
        self.assertEqual(len(self._rejects()), 1)
        self.assertEqual(self._state()["consecutive_rejects"], 1)
        self.assertFalse(self._pending_exists())

    def test_paused_implies_state_complete(self):
        """不变量：只要 PAUSED 存在，state 必须已反映本次拒绝。"""
        self._run_illegal()
        if self._paused_exists():
            self.assertTrue(os.path.exists(self.p["state"]),
                            "PAUSED 存在但 state 缺失 —— 死锁条件")
            self.assertEqual(self._state()["consecutive_rejects"], 1)


class TestStateWriteFailure(_Base):
    """state.json 写失败时，绝不能留下 PAUSED。"""

    THRESHOLD = 1

    def _fail_state_write(self):
        real = self.tick.atomic_json
        state_path = os.path.abspath(self.p["state"])

        def boom(path, obj):
            if os.path.abspath(path) == state_path:
                raise OSError(5, "simulated EIO on state.json")
            return real(path, obj)

        return mock.patch.object(self.tick, "atomic_json", side_effect=boom)

    def test_state_failure_leaves_no_paused(self):
        with self._fail_state_write():
            with self.assertRaises(OSError):
                self._run_illegal()

        # 核心断言：state 没落盘 → PAUSED 必须不存在
        self.assertFalse(self._paused_exists(),
                         "state 写失败却留下了 PAUSED，恢复通道被堵死")
        self.assertTrue(self._pending_exists())
        self.assertEqual(len(self._rejects()), 1)

    def test_recovery_after_state_failure(self):
        """修好 state 写入后重跑，事务能自动补完。"""
        with self._fail_state_write():
            with self.assertRaises(OSError):
                self._run_illegal()

        # PAUSED 不存在 → 不会被 run_round 开头的 skipped 拦下
        self.assertFalse(self._paused_exists())
        self._run_illegal()

        self.assertTrue(self._paused_exists(), "重跑后 PAUSED 应被补写")
        self.assertEqual(self._state()["consecutive_rejects"], 1)
        self.assertFalse(self._pending_exists())
        rej = self._rejects()
        self.assertEqual(len(rej), 1, "重跑不得重复记账")
        self.assertIn("validate_ops", rej[0]["reason"])


class TestPendingRemoveFailure(_Base):
    """pending 删除失败：事务已完整，解除 PAUSED 后重跑必须安全恢复。"""

    THRESHOLD = 1

    def _fail_pending_remove(self):
        real = os.remove
        pending = os.path.abspath(self._pending_path())

        def boom(path, *a, **kw):
            if os.path.abspath(path) == pending:
                raise OSError(5, "simulated EIO on remove(pending)")
            return real(path, *a, **kw)

        return mock.patch("os.remove", side_effect=boom)

    def test_remove_failure_keeps_transaction_complete(self):
        with self._fail_pending_remove():
            with self.assertRaises(OSError):
                self._run_illegal()

        # 事务本身已完整
        self.assertEqual(len(self._rejects()), 1)
        self.assertEqual(self._state()["consecutive_rejects"], 1)
        self.assertTrue(self._paused_exists())
        # 只差 pending 没删掉
        self.assertTrue(self._pending_exists())

    def test_rerun_while_paused_is_skipped(self):
        """PAUSED 存在时重跑直接 skipped —— 这是设计，不是丢账。"""
        with self._fail_pending_remove():
            with self.assertRaises(OSError):
                self._run_illegal()

        r = self._run_illegal()
        self.assertEqual(r, {"skipped": "PAUSED"})
        # 数据没被动过
        self.assertEqual(len(self._rejects()), 1)
        self.assertEqual(self._state()["consecutive_rejects"], 1)

    def test_recovery_after_clearing_paused(self):
        """人工解除 PAUSED 后重跑，pending 被清掉且不重复计数。"""
        with self._fail_pending_remove():
            with self.assertRaises(OSError):
                self._run_illegal()

        self._clear_paused()
        self._run_illegal()

        self.assertFalse(self._pending_exists(), "解除 PAUSED 后重跑应清掉 pending")
        rej = self._rejects()
        self.assertEqual(len(rej), 1, "重跑不得重复记账")
        self.assertIn("validate_ops", rej[0]["reason"])
        self.assertEqual(self._state()["consecutive_rejects"], 1)


class TestDirSyncFailure(_Base):
    """目录 fsync 失败：事务已完成，只差目录项确认。"""

    THRESHOLD = 1

    def _fail_final_dir_sync(self):
        """只在「pending 已删除」之后的那次目录确认上抛。

        写 pending 时 atomic_json 内部也会调 ensure_dir_synced(pending)，
        那时文件刚建出来；收尾那次调用时文件已被 remove。
        用 exists 区分，避免误伤前面所有步骤。
        """
        real = self.tick.events.ensure_dir_synced
        pending = os.path.abspath(self._pending_path())

        def boom(path):
            if os.path.abspath(path) == pending and not os.path.exists(pending):
                raise OSError(5, "simulated EIO on final fsync")
            return real(path)

        return mock.patch.object(self.tick.events, "ensure_dir_synced",
                                 side_effect=boom)

    def test_dir_sync_failure_state(self):
        with self._fail_final_dir_sync():
            with self.assertRaises(OSError):
                self._run_illegal()

        # 事务已完成：reject / state / PAUSED 全在
        self.assertEqual(len(self._rejects()), 1)
        self.assertEqual(self._state()["consecutive_rejects"], 1)
        self.assertTrue(self._paused_exists())
        # remove 在 fsync 之前，所以 pending 已经不在了
        self.assertFalse(self._pending_exists(),
                         "remove 先于 fsync，失败时 pending 应已不存在")

    def test_recovery_after_dir_sync_failure(self):
        with self._fail_final_dir_sync():
            with self.assertRaises(OSError):
                self._run_illegal()

        before_rej = len(self._rejects())
        before_n = self._state()["consecutive_rejects"]

        # PAUSED 在 → 重跑 skipped，数据不变
        r = self._run_illegal()
        self.assertEqual(r, {"skipped": "PAUSED"})
        self.assertEqual(len(self._rejects()), before_rej)
        self.assertEqual(self._state()["consecutive_rejects"], before_n)

        # 解除 PAUSED 后重跑：pending 已不存在，走的是全新一轮。
        # 这一轮同样非法 → 会新增一条 reject，属预期行为，不是重复记账。
        self._clear_paused()
        self._run_illegal()
        self.assertEqual(len(self._rejects()), before_rej + 1,
                         "解除暂停后应正常开启新一轮并独立记账")


class TestOrderInvariant(_Base):
    """静态不变量：源码里 state 的落盘必须先于 PAUSED。"""

    def test_state_written_before_paused(self):
        import inspect
        src = inspect.getsource(self.tick._reject_round)
        i_state = src.find('atomic_json(p["state"], state)')
        i_paused = src.find('atomic_json(os.path.join(INNER, "PAUSED")')
        self.assertGreater(i_state, -1, "找不到 state 落盘")
        self.assertGreater(i_paused, -1, "找不到 PAUSED 落盘")
        self.assertLess(i_state, i_paused,
                        "state 必须先于 PAUSED 落盘，否则 state 失败会留下死 PAUSED")

    def test_pending_removed_after_paused(self):
        """pending 清理必须在 PAUSED 之后：先清 pending 再写 PAUSED，
        一旦 PAUSED 写失败，pending 已丢、暂停标记也没写，状态无从判断。"""
        import inspect
        src = inspect.getsource(self.tick._reject_round)
        i_paused = src.find('atomic_json(os.path.join(INNER, "PAUSED")')
        i_remove = src.find('os.remove(os.path.join(INNER, "pending.json"))')
        self.assertGreater(i_remove, -1)
        self.assertLess(i_paused, i_remove,
                        "PAUSED 必须先于 pending 删除")


if __name__ == "__main__":
    unittest.main()
