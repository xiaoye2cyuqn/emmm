"""P-1 修订：rounds 崩溃恢复 + PAUSED 目录同步失败语义。

覆盖两件事：

A. rounds 崩溃恢复
   最小版 pending.json 现在持久化本轮应有的**绝对** rounds。
   场景：reject 已写入、state 写入失败 → 重启进 PENDING_VALID_MIN 恢复分支。
   要求：rounds 正确增加一次；reject 不重复；重复恢复不再增加。

B. PAUSED 目录 fsync 失败（_reject_round 步骤 4）
   注入点在 atomic_json(PAUSED) 内部 os.replace 成功之后、ensure_dir_synced 失败。
   此时 PAUSED 已存在、state 已更新、reject 一条、pending 仍存在。
   未删 PAUSED 前再跑返回 skipped；人工删除后恢复不重复记账。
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
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="rounds-")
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
        self.cfg["pause_after_consecutive_rejects"] = 999
        self.p = tick.paths()
        self.token = self.commit.acquire_lock(os.path.join(self.inner, "tick.lock"))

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
    def _run(self, model_fn):
        return self.tick.run_round(self.cfg, model_fn, lock_token=self.token)

    def _illegal(self):
        def model_fn(ctx, cfg, env):
            return {"events": [
                {"op": "create", "id": "t_bad", "text": "x", "bogus": 1},
            ]}
        return self._run(model_fn)

    def _pending_path(self):
        return os.path.join(self.inner, "pending.json")

    def _paused_path(self):
        return os.path.join(self.inner, "PAUSED")

    def _state(self):
        with open(self.p["state"], encoding="utf-8") as f:
            return json.load(f)

    def _pending(self):
        with open(self._pending_path(), encoding="utf-8") as f:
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

    def _clear_paused(self):
        try:
            os.remove(self._paused_path())
        except FileNotFoundError:
            pass


class TestRoundsPersistedInMinPending(_Base):
    """最小版 pending 必须带上本轮绝对 rounds。"""

    def test_min_pending_carries_absolute_rounds(self):
        real = self.tick.atomic_json
        seen = {}

        def spy(path, obj):
            if os.path.abspath(path) == os.path.abspath(self._pending_path()):
                if "prepared" in obj and set(obj["prepared"]) == {
                        "rid", "round_seq", "events"}:
                    seen["min"] = obj
            return real(path, obj)

        with mock.patch.object(self.tick, "atomic_json", side_effect=spy):
            self._illegal()

        self.assertIn("min", seen, "没有观察到最小版 pending 写入")
        self.assertIn("rounds", seen["min"],
                      "最小版 pending 必须持久化绝对 rounds")
        self.assertEqual(seen["min"]["rounds"], 1)
        # rounds 必须在顶层：prepared 用 keys == PENDING_MIN_KEYS 严格判定
        self.assertNotIn("rounds", seen["min"]["prepared"],
                         "rounds 放进 prepared 会让 pending 变成 UNKNOWN_STRUCTURE")

    def test_min_pending_still_parses_as_valid_min(self):
        self._illegal()
        # 正常路径下 pending 已被删，这里单独造一份最小版验解析
        os.makedirs(self.inner, exist_ok=True)
        with open(self._pending_path(), "w", encoding="utf-8") as f:
            json.dump({"rid": "r-x", "round_seq": 3, "rounds": 4,
                       "prepared": {"rid": "r-x", "round_seq": 3, "events": []},
                       "done": []}, f)
        st = self.tick.read_pending_strict(self._pending_path())
        self.assertEqual(st.kind, self.tick.PENDING_VALID_MIN)


class TestRoundsCrashRecovery(_Base):
    """reject 已写、state 失败 → 重启恢复，rounds 只加一次。"""

    def _fail_state_write(self):
        real = self.tick.atomic_json
        state_path = os.path.abspath(self.p["state"])

        def boom(path, obj):
            if os.path.abspath(path) == state_path:
                raise OSError(5, "simulated EIO on state.json")
            return real(path, obj)

        return mock.patch.object(self.tick, "atomic_json", side_effect=boom)

    def test_rounds_increase_once_after_recovery(self):
        # 初始 state 不存在（首次运行），先跑一轮建立基线
        self._illegal()          # 正常完成：reject 1 条、rounds=1、pending 删
        self.assertEqual(self._state()["rounds"], 1)
        self.assertEqual(len(self._rejects()), 1)

        # 第二轮：reject 写入成功，state 写入失败
        with self._fail_state_write():
            with self.assertRaises(OSError):
                self._illegal()

        # 故障态：reject 已有 2 条，state 仍停在 rounds=1，pending 保留
        self.assertEqual(len(self._rejects()), 2)
        self.assertEqual(self._state()["rounds"], 1,
                         "state 写失败，rounds 不该变")
        self.assertTrue(os.path.exists(self._pending_path()))
        self.assertEqual(self._pending()["rounds"], 2,
                         "pending 里必须存本轮应有的绝对 rounds=2")

        # 重启恢复：走 PENDING_VALID_MIN 分支
        r = self._run(lambda *a, **k: None)
        self.assertIn("aborted_before_model", r)

        st = self._state()
        self.assertEqual(st["rounds"], 2, "恢复后 rounds 应等于本轮绝对值 2")
        self.assertEqual(st["round_seq"], 2)
        self.assertEqual(len(self._rejects()), 2, "恢复不得重复记账")
        self.assertFalse(os.path.exists(self._pending_path()))

    def test_repeated_recovery_does_not_double_count(self):
        """同一轮被恢复两次，rounds 不能加两次。"""
        self._illegal()
        self.assertEqual(self._state()["rounds"], 1)

        with self._fail_state_write():
            with self.assertRaises(OSError):
                self._illegal()

        self.assertEqual(self._state()["rounds"], 1)
        self.assertTrue(os.path.exists(self._pending_path()))

        # 第一次恢复
        self._run(lambda *a, **k: None)
        self.assertEqual(self._state()["rounds"], 2)
        self.assertFalse(os.path.exists(self._pending_path()))

        # 手工把同一份最小版 pending 放回去，模拟「恢复本身又被重放」
        with open(self._pending_path(), "w", encoding="utf-8") as f:
            json.dump({"rid": "r-replay", "round_seq": 2, "rounds": 2,
                       "prepared": {"rid": "r-replay", "round_seq": 2,
                                    "events": []},
                       "done": []}, f)

        self._run(lambda *a, **k: None)
        self.assertEqual(self._state()["rounds"], 2,
                         "重放同一轮不得把 rounds 再加一次")

    def test_legacy_pending_without_rounds_keeps_value(self):
        """旧格式 pending 无 rounds：保持现值不动，不回退也不 +1。"""
        self._illegal()
        self.assertEqual(self._state()["rounds"], 1)

        with open(self._pending_path(), "w", encoding="utf-8") as f:
            json.dump({"rid": "r-legacy", "round_seq": 2,
                       "prepared": {"rid": "r-legacy", "round_seq": 2,
                                    "events": []},
                       "done": []}, f)

        self._run(lambda *a, **k: None)
        self.assertEqual(self._state()["rounds"], 1,
                         "旧格式缺 rounds 时保持现值，不能靠 +1 猜")


class TestPausedDirSyncFailure(_Base):
    """_reject_round 步骤 4：PAUSED 的目录 fsync 失败。"""

    def setUp(self):
        super().setUp()
        self.cfg["pause_after_consecutive_rejects"] = 1   # 首轮即触发 PAUSED

    def _fail_paused_dir_sync(self):
        """只拦 PAUSED 的目录确认，且必须发生在 os.replace 之后。

        atomic_json 顺序是 open→write→fsync→replace→ensure_dir_synced。
        所以拦到 ensure_dir_synced(PAUSED) 时文件已经就位。
        """
        real = self.tick.events.ensure_dir_synced
        paused = os.path.abspath(self._paused_path())

        def boom(path):
            if os.path.abspath(path) == paused:
                raise OSError(5, "simulated EIO on PAUSED dir fsync")
            return real(path)

        return mock.patch.object(self.tick.events, "ensure_dir_synced",
                                 side_effect=boom)

    def test_six_assertions(self):
        with self._fail_paused_dir_sync():
            with self.assertRaises(OSError):
                self._illegal()

        # ① PAUSED 文件已存在，内容正确
        self.assertTrue(os.path.exists(self._paused_path()))
        with open(self._paused_path(), encoding="utf-8") as f:
            pj = json.load(f)
        self.assertIn("validate_ops", pj["reason"])
        self.assertFalse(os.path.exists(self._paused_path() + ".tmp"))

        # ② state 已更新
        st = self._state()
        self.assertEqual(st["rounds"], 1)
        self.assertEqual(st["consecutive_rejects"], 1)
        self.assertEqual(st["round_seq"], 1)

        # ③ reject 只有一条
        self.assertEqual(len(self._rejects()), 1)

        # ④ pending 仍然存在（步骤 5 还没执行）
        self.assertTrue(os.path.exists(self._pending_path()))

        # ⑤ 未人工删除 PAUSED 前，再跑必须 skipped
        r = self._run(lambda *a, **k: None)
        self.assertEqual(r, {"skipped": "PAUSED"})
        self.assertEqual(len(self._rejects()), 1)
        self.assertEqual(self._state()["rounds"], 1)
        self.assertTrue(os.path.exists(self._pending_path()))

        # ⑥ 人工删除 PAUSED 后，恢复不重复记账
        self._clear_paused()
        self._run(lambda *a, **k: None)
        self.assertEqual(len(self._rejects()), 1, "恢复不得重复记账")
        self.assertEqual(self._state()["rounds"], 1,
                         "恢复不得把 rounds 再加一次")
        self.assertFalse(os.path.exists(self._pending_path()))


if __name__ == "__main__":
    unittest.main()
