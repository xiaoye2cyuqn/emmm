#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""B+ 必需项（M-1 至 M-5）单元测试。

覆盖：
  * _write_all：短写、EINTR、零字节返回
  * read_pending_strict：11 种 pending 状态
  * read_events_strict：8 种账本完整性状态
  * _exit_code_of：8 种返回形态的退出码映射
  * D-4 恢复判据：VALID_MIN / VALID_FULL × 写入情况
  * cmd_promote 锁竞争

所有测试在独立临时目录执行，不触碰生产 inner/。
运行：python3 -m unittest tests.test_bplus -v
"""
import fcntl
import importlib
import io
import json
import os
import shutil
import subprocess
import sys
import stat
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import commit
import events


# ---------------------------------------------------------------- _write_all

class TestWriteAll(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="bplus-wa-")
        self.p = os.path.join(self.d, "x.bin")

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_full_write(self):
        data = b"hello world\n" * 1000
        fd = os.open(self.p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            n = events._write_all(fd, data)
        finally:
            os.close(fd)
        self.assertEqual(n, len(data))
        with open(self.p, "rb") as f:
            self.assertEqual(f.read(), data)

    def test_short_write_is_retried(self):
        """mock os.write 每次只写 3 字节，_write_all 必须补齐。"""
        data = b"0123456789"
        real_write = os.write
        calls = {"n": 0}

        def fake_write(fd, buf):
            calls["n"] += 1
            return real_write(fd, bytes(buf[:3]))

        fd = os.open(self.p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            with mock.patch("os.write", side_effect=fake_write):
                n = events._write_all(fd, data)
        finally:
            os.close(fd)
        self.assertEqual(n, len(data))
        self.assertGreaterEqual(calls["n"], 4)      # 10 字节 / 3 = 4 次
        with open(self.p, "rb") as f:
            self.assertEqual(f.read(), data)

    def test_eintr_is_retried(self):
        """EINTR 不推进 total，直接重试。"""
        data = b"abcdef"
        real_write = os.write
        state = {"raised": False}

        def fake_write(fd, buf):
            if not state["raised"]:
                state["raised"] = True
                raise InterruptedError("simulated EINTR")
            return real_write(fd, bytes(buf))

        fd = os.open(self.p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            with mock.patch("os.write", side_effect=fake_write):
                n = events._write_all(fd, data)
        finally:
            os.close(fd)
        self.assertEqual(n, len(data))
        with open(self.p, "rb") as f:
            self.assertEqual(f.read(), data)

    def test_zero_return_raises(self):
        """os.write 返回 0 必须抛 OSError，不能死循环。"""
        fd = os.open(self.p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            with mock.patch("os.write", return_value=0):
                with self.assertRaises(OSError):
                    events._write_all(fd, b"abc")
        finally:
            os.close(fd)

    def test_append_checks_length(self):
        """append 必须校验写入长度。"""
        with mock.patch("events._write_all", return_value=1):
            with self.assertRaises(OSError):
                events.append(self.p, {"op": "create", "id": "t1"})

    def test_append_normal(self):
        rec = events.append(self.p, {"op": "create", "id": "t1", "rid": "r1"})
        self.assertIn("eid", rec)
        with open(self.p, encoding="utf-8") as f:
            line = f.readline()
        self.assertTrue(line.endswith("\n"))
        self.assertEqual(json.loads(line)["id"], "t1")


# ---------------------------------------------------- read_pending_strict

class TestReadPendingStrict(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="bplus-pd-")
        self.p = os.path.join(self.d, "pending.json")
        import tick
        importlib.reload(tick)
        self.tick = tick

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def _write(self, obj, raw=None):
        with open(self.p, "wb") as f:
            if raw is not None:
                f.write(raw)
            else:
                f.write(json.dumps(obj).encode("utf-8"))

    def _kind(self):
        return self.tick.read_pending_strict(self.p).kind

    def test_absent(self):
        self.assertEqual(self._kind(), self.tick.PENDING_ABSENT)

    def test_empty_dict(self):
        self._write({})
        self.assertEqual(self._kind(), self.tick.PENDING_EMPTY_VALUE)

    def test_null(self):
        self._write(None)
        self.assertEqual(self._kind(), self.tick.PENDING_EMPTY_VALUE)

    def test_parse_error(self):
        self._write(None, raw=b"{invalid json")
        self.assertEqual(self._kind(), self.tick.PENDING_PARSE_ERROR)

    def test_not_dict(self):
        self._write([1, 2, 3])
        self.assertEqual(self._kind(), self.tick.PENDING_NOT_DICT)

    def test_missing_prepared(self):
        self._write({"rid": "r1"})
        self.assertEqual(self._kind(), self.tick.PENDING_MISSING_PREPARED)

    def test_prepared_null(self):
        self._write({"prepared": None})
        self.assertEqual(self._kind(), self.tick.PENDING_PREPARED_NULL)

    def test_prepared_not_dict(self):
        self._write({"prepared": "abc"})
        self.assertEqual(self._kind(), self.tick.PENDING_PREPARED_NOT_DICT)

    def test_missing_rid(self):
        self._write({"prepared": {"round_seq": 1, "events": []}})
        self.assertEqual(self._kind(), self.tick.PENDING_MISSING_RID)

    def test_unknown_structure(self):
        self._write({"prepared": {"rid": "r1", "round_seq": 1,
                                  "events": [], "foo": 1}})
        self.assertEqual(self._kind(), self.tick.PENDING_UNKNOWN_STRUCTURE)

    def test_valid_min(self):
        self._write({"rid": "r1", "round_seq": 1,
                     "prepared": {"rid": "r1", "round_seq": 1, "events": []},
                     "done": []})
        st = self.tick.read_pending_strict(self.p)
        self.assertEqual(st.kind, self.tick.PENDING_VALID_MIN)
        self.assertEqual(st.prepared["rid"], "r1")

    def test_valid_full(self):
        pr = {"rid": "r1", "round_seq": 1, "attempted_ids": [],
              "events": [], "probe": None, "self_text": None,
              "log_entry": None, "state_patch": {"round_seq": 1, "rounds": 1}}
        self._write({"rid": "r1", "round_seq": 1, "prepared": pr, "done": []})
        st = self.tick.read_pending_strict(self.p)
        self.assertEqual(st.kind, self.tick.PENDING_VALID_FULL)

    def test_does_not_modify_file(self):
        """损坏文件必须原样保留。"""
        raw = b"{broken"
        self._write(None, raw=raw)
        before = os.stat(self.p).st_mtime_ns
        self.tick.read_pending_strict(self.p)
        after = os.stat(self.p).st_mtime_ns
        with open(self.p, "rb") as f:
            self.assertEqual(f.read(), raw)
        self.assertEqual(before, after)


# ----------------------------------------------------- read_events_strict

class TestReadEventsStrict(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="bplus-ev-")
        self.p = os.path.join(self.d, "events.jsonl")

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def _rec(self, eid, op="create", tid="t1", rid="r1"):
        return json.dumps({"v": 1, "eid": eid, "rid": rid, "op": op,
                           "id": tid, "t": "2026-12-09 00:00"},
                          ensure_ascii=False, sort_keys=True) + "\n"

    def _write(self, text):
        with open(self.p, "w", encoding="utf-8") as f:
            f.write(text)

    def test_absent(self):
        recs, integ, _ = events.read_events_strict(self.p)
        self.assertEqual(integ, events.INTEGRITY_ABSENT)
        self.assertEqual(recs, [])

    def test_empty_file(self):
        self._write("")
        recs, integ, _ = events.read_events_strict(self.p)
        self.assertEqual(integ, events.INTEGRITY_OK)

    def test_ok(self):
        self._write(self._rec("e1") + self._rec("e2", op="note"))
        recs, integ, _ = events.read_events_strict(self.p)
        self.assertEqual(integ, events.INTEGRITY_OK)
        self.assertEqual(len(recs), 2)

    def test_tail_truncated(self):
        """末段无换行且 JSON 不完整 → TAIL_TRUNCATED，且不修改文件。"""
        text = self._rec("e1") + '{"v":1,"eid":"e2"'
        self._write(text)
        before = os.stat(self.p).st_size
        recs, integ, _ = events.read_events_strict(self.p)
        self.assertEqual(integ, events.INTEGRITY_TAIL_TRUNCATED)
        self.assertEqual(len(recs), 1)
        self.assertEqual(os.stat(self.p).st_size, before)   # 未截断

    def test_mid_corrupt(self):
        """中间损坏 → MID_CORRUPT，且后续记录不被删除。"""
        text = self._rec("e1") + "{bad}\n" + self._rec("e3")
        self._write(text)
        before = os.stat(self.p).st_size
        recs, integ, detail = events.read_events_strict(self.p)
        self.assertEqual(integ, events.INTEGRITY_JSON_ERROR)
        self.assertEqual(len(recs), 1)
        self.assertEqual(os.stat(self.p).st_size, before)
        self.assertIn("位置", detail)

    def test_mid_struct_invalid(self):
        """中间行结构不合规（非 dict / 缺 op）→ MID_CORRUPT。"""
        text = self._rec("e1") + '{"noop":1}\n' + self._rec("e3")
        self._write(text)
        recs, integ, _ = events.read_events_strict(self.p)
        self.assertEqual(integ, events.INTEGRITY_MID_CORRUPT)

    def test_dup_eid(self):
        self._write(self._rec("e1") + self._rec("e1", op="note"))
        recs, integ, detail = events.read_events_strict(self.p)
        self.assertEqual(integ, events.INTEGRITY_DUP_EID)
        self.assertIn("e1", detail)

    def test_missing_eid(self):
        line = json.dumps({"v": 1, "rid": "r1", "op": "create",
                           "id": "t1", "t": "x"}) + "\n"
        self._write(line)
        recs, integ, _ = events.read_events_strict(self.p)
        self.assertEqual(integ, events.INTEGRITY_MISSING_EID)

    def test_read_error(self):
        recs, integ, _ = events.read_events_strict(
            os.path.join(self.d, "no-such-dir", "x.jsonl"))
        self.assertEqual(integ, events.INTEGRITY_ABSENT)

    def test_continuable_set(self):
        self.assertIn(events.INTEGRITY_ABSENT, events.INTEGRITY_CONTINUABLE)
        self.assertIn(events.INTEGRITY_OK, events.INTEGRITY_CONTINUABLE)
        self.assertIn(events.INTEGRITY_TAIL_TRUNCATED,
                      events.INTEGRITY_CONTINUABLE)
        self.assertNotIn(events.INTEGRITY_MID_CORRUPT,
                         events.INTEGRITY_CONTINUABLE)
        self.assertNotIn(events.INTEGRITY_DUP_EID,
                         events.INTEGRITY_CONTINUABLE)


# ------------------------------------------------------- _exit_code_of

class TestExitCodeOf(unittest.TestCase):
    def setUp(self):
        import tick
        importlib.reload(tick)
        self.f = tick._exit_code_of

    def test_stopped_pending(self):
        self.assertEqual(self.f({"stopped": "pending", "reason": "X"}), 5)

    def test_stopped_events(self):
        self.assertEqual(self.f({"stopped": "events", "reason": "X"}), 5)

    def test_paused(self):
        self.assertEqual(self.f({"skipped": "PAUSED"}), 0)

    def test_aborted_before_model(self):
        self.assertEqual(self.f({"aborted_before_model": "r1",
                                 "consecutive_rejects": 1}), 0)

    def test_aborted(self):
        self.assertEqual(self.f({"aborted": "r1",
                                 "consecutive_rejects": 1}), 0)

    def test_rejected(self):
        self.assertEqual(self.f({"rejected": "x", "warnings": []}), 0)

    def test_recovered(self):
        self.assertEqual(self.f({"recovered": "r1"}), 0)

    def test_normal(self):
        self.assertEqual(self.f({"rid": "r1", "chosen": [], "accepted": 0}), 0)

    def test_unknown(self):
        self.assertEqual(self.f({"something_new": 1}), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)


# ---------------------------------------------------- D-4 恢复判据（集成）

class TestD4Recovery(unittest.TestCase):
    """在临时 inner 上验证恢复分支的判定与副作用。

    每例都设 ICARUS_INNER 后 reload tick，保证 INNER 指向临时目录。
    """

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="bplus-d4-")
        self.inner = os.path.join(self.d, "inner")
        os.makedirs(self.inner)
        os.environ["ICARUS_INNER"] = self.inner
        import tick
        import scheduler
        importlib.reload(tick)
        self.tick = tick
        self.cfg = scheduler.load_config(os.path.join(ROOT, "config.json"))
        self.p = tick.paths()

        # 第 0 批锁凭据适配：run_round/commit 需要 acquire_lock 签发的凭据
        self._lock_token = commit.acquire_lock(
            os.path.join(self.inner, "tick.lock"))
    def tearDown(self):
        # 第 0 批锁凭据适配：先释放锁，再清理临时目录
        if getattr(self, "_lock_token", None) is not None:
            commit.release_lock(self._lock_token)
            self._lock_token = None
        os.environ.pop("ICARUS_INNER", None)
        import tick
        importlib.reload(tick)
        shutil.rmtree(self.d, ignore_errors=True)

    # ---- 辅助 ----

    def _no_model(self):
        def f(context, cfg, env):
            raise AssertionError("恢复分支不应调用模型")
        return f

    def _write_pending(self, obj):
        with open(os.path.join(self.inner, "pending.json"), "w",
                  encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)

    def _min_pending(self, rid="r1", seq=1):
        self._write_pending({"rid": rid, "round_seq": seq,
                             "prepared": {"rid": rid, "round_seq": seq,
                                          "events": []},
                             "done": []})

    def _full_pending(self, rid="r1", seq=1, events=None, attempted=None):
        pr = {"rid": rid, "round_seq": seq,
              "attempted_ids": attempted or [],
              "events": events or [],
              "probe": None, "self_text": None, "log_entry": None,
              "state_patch": {"round_seq": seq, "rounds": seq}}
        self._write_pending({"rid": rid, "round_seq": seq,
                             "prepared": pr, "done": []})

    def _event(self, eid, rid="r1", op="create", tid="t1"):
        return {"v": 1, "eid": eid, "rid": rid, "op": op,
                "id": tid, "t": "2026-12-09 00:00"}

    def _append_events(self, recs):
        for r in recs:
            events.append(self.p["events"], r)

    def _state(self):
        with open(self.p["state"], encoding="utf-8") as f:
            return json.load(f)

    def _pending_exists(self):
        return os.path.exists(os.path.join(self.inner, "pending.json"))

    # ---- 用例 ----

    def test_valid_min_aborts(self):
        self._min_pending()
        r = self.tick.run_round(self.cfg, self._no_model(), lock_token=self._lock_token)
        self.assertIn("aborted_before_model", r)
        self.assertEqual(r["consecutive_rejects"], 1)
        self.assertFalse(self._pending_exists())
        self.assertEqual(self._state()["consecutive_rejects"], 1)

    def test_valid_full_empty_events_commits(self):
        """D-4 核心：合法空 events 必须正常提交，不记 reject。"""
        self._full_pending(events=[], attempted=["t1"])
        r = self.tick.run_round(self.cfg, self._no_model(), lock_token=self._lock_token)
        self.assertIn("recovered", r)
        self.assertNotIn("consecutive_rejects", r)
        self.assertFalse(self._pending_exists())
        st = self._state()
        self.assertEqual(st.get("consecutive_rejects", 0), 0)

    def test_valid_full_zero_write_commits(self):
        """P-1 修复后：非空 events 一条没落盘 → 走 commit 补齐，不再 reject。

        prepared["events"] 是模型产出的唯一副本，作废等于销毁它。
        step_events 按 eid 去重，零写入等价于写全部，幂等。
        """
        want = [self._event("e1"), self._event("e2", op="note")]
        self._full_pending(events=want)
        r = self.tick.run_round(self.cfg, self._no_model(), lock_token=self._lock_token)
        self.assertIn("recovered", r)
        self.assertNotIn("consecutive_rejects", r)
        self.assertFalse(self._pending_exists())
        recs, _, _ = events.read_events_strict(self.p["events"])
        eids = sorted(x["eid"] for x in recs if x.get("op") != "attempt")
        self.assertEqual(eids, ["e1", "e2"])
        self.assertEqual(self._state().get("consecutive_rejects", 0), 0)

    def test_valid_full_partial_write_completes(self):
        """部分写入 → 补齐差集，不记 reject。"""
        want = [self._event("e1"), self._event("e2", op="note")]
        self._full_pending(events=want)
        self._append_events([want[0]])          # 只写第一条
        r = self.tick.run_round(self.cfg, self._no_model(), lock_token=self._lock_token)
        self.assertIn("recovered", r)
        recs, _, _ = events.read_events_strict(self.p["events"])
        self.assertEqual(len(recs), 2)          # 已补齐
        self.assertEqual(self._state().get("consecutive_rejects", 0), 0)

    def test_valid_full_all_written_idempotent(self):
        """全部已写 → 幂等，不重复。"""
        want = [self._event("e1"), self._event("e2", op="note")]
        self._full_pending(events=want)
        self._append_events(want)
        r = self.tick.run_round(self.cfg, self._no_model(), lock_token=self._lock_token)
        self.assertIn("recovered", r)
        recs, _, _ = events.read_events_strict(self.p["events"])
        eids = [x["eid"] for x in recs if x.get("op") != "attempt"]
        self.assertEqual(sorted(eids), ["e1", "e2"])

    def test_corrupt_pending_stops_and_preserves(self):
        """D-9：pending 损坏 → 停止，文件原样保留。"""
        path = os.path.join(self.inner, "pending.json")
        with open(path, "wb") as f:
            f.write(b"{broken")
        r = self.tick.run_round(self.cfg, self._no_model(), lock_token=self._lock_token)
        self.assertEqual(r.get("stopped"), "pending")
        self.assertTrue(os.path.exists(path))
        with open(path, "rb") as f:
            self.assertEqual(f.read(), b"{broken")

    def test_unknown_structure_stops(self):
        """UNKNOWN_STRUCTURE 必须停止并保留原文件（A-8 不授权）。"""
        self._write_pending({"prepared": {"rid": "r1", "round_seq": 1,
                                          "events": [], "foo": 1}})
        r = self.tick.run_round(self.cfg, self._no_model(), lock_token=self._lock_token)
        self.assertEqual(r.get("stopped"), "pending")
        self.assertEqual(r.get("reason"), "UNKNOWN_STRUCTURE")
        self.assertTrue(self._pending_exists())

    def test_mid_corrupt_events_stops(self):
        """D-10：events 中间损坏 → 停止，文件原样保留。"""
        self._full_pending(events=[self._event("e1")])
        self._append_events([self._event("e1")])
        with open(self.p["events"], "a", encoding="utf-8") as f:
            f.write("{bad}\n")
        before = os.stat(self.p["events"]).st_size
        r = self.tick.run_round(self.cfg, self._no_model(), lock_token=self._lock_token)
        self.assertEqual(r.get("stopped"), "events")
        self.assertEqual(os.stat(self.p["events"]).st_size, before)
        self.assertTrue(self._pending_exists())

    def test_tail_truncated_continues(self):
        """尾部残缺可继续，且判定阶段不截断。"""
        self._full_pending(events=[self._event("e1")])
        self._append_events([self._event("e1")])
        with open(self.p["events"], "a", encoding="utf-8") as f:
            f.write('{"v":1,"eid":"e2"')       # 尾部残缺
        before = os.stat(self.p["events"]).st_size
        r = self.tick.run_round(self.cfg, self._no_model(), lock_token=self._lock_token)
        self.assertIn("recovered", r)
        # 判定阶段未截断；提交阶段 step_events 可能修复，这里只断言不抛错


# ------------------------------------------------- cmd_promote 锁竞争

class TestPromoteLock(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="bplus-pm-")
        self.inner = os.path.join(self.d, "inner")
        os.makedirs(self.inner)
        os.environ["ICARUS_INNER"] = self.inner
        import manage
        importlib.reload(manage)
        self.manage = manage

    def tearDown(self):
        os.environ.pop("ICARUS_INNER", None)
        import manage
        importlib.reload(manage)
        shutil.rmtree(self.d, ignore_errors=True)

    def test_promote_blocked_when_locked(self):
        """tick.lock 被占用时 promote 必须返回 1，不写 events。"""
        lock_path = os.path.join(self.inner, "tick.lock")
        holder = open(lock_path, "w")
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            class A(object):
                id = "t1"
                note = ""
            rc = self.manage.cmd_promote(A())
            self.assertEqual(rc, 1)
            ev = os.path.join(self.inner, "thoughts.events.jsonl")
            self.assertFalse(os.path.exists(ev) and os.path.getsize(ev) > 0)
        finally:
            fcntl.flock(holder, fcntl.LOCK_UN)
            holder.close()

    def test_promote_succeeds_when_free(self):
        class A(object):
            id = "t1"
            note = "测试"
        rc = self.manage.cmd_promote(A())
        self.assertIsNone(rc)                   # 成功路径返回 None
        ev = os.path.join(self.inner, "thoughts.events.jsonl")
        self.assertTrue(os.path.exists(ev))
        recs, _, _ = events.read_events_strict(ev)
        self.assertEqual(recs[0]["op"], "promote")


# ============================================================
# P-1：部分写入不再误判为零写入（方案 B：删除判据 2）
# ============================================================

class TestP1PartialWrite(unittest.TestCase):
    """1/3/7 字节残缺都必须走 commit 补齐，不得 reject。"""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="bplus-p1-")
        self.inner = os.path.join(self.d, "inner")
        os.makedirs(self.inner)
        os.environ["ICARUS_INNER"] = self.inner
        import tick
        import scheduler
        importlib.reload(tick)
        self.tick = tick
        self.cfg = scheduler.load_config(os.path.join(ROOT, "config.json"))
        self.p = tick.paths()

        # 第 0 批锁凭据适配：run_round/commit 需要 acquire_lock 签发的凭据
        self._lock_token = commit.acquire_lock(
            os.path.join(self.inner, "tick.lock"))
    def tearDown(self):
        # 第 0 批锁凭据适配：先释放锁，再清理临时目录
        if getattr(self, "_lock_token", None) is not None:
            commit.release_lock(self._lock_token)
            self._lock_token = None
        os.environ.pop("ICARUS_INNER", None)
        import tick
        importlib.reload(tick)
        shutil.rmtree(self.d, ignore_errors=True)

    def _no_model(self):
        def f(context, cfg, env):
            raise AssertionError("恢复分支不应调用模型")
        return f

    def _full_pending(self, rid="r1", seq=1, events=None):
        pr = {"rid": rid, "round_seq": seq, "attempted_ids": [],
              "events": events or [], "probe": None, "self_text": None,
              "log_entry": None,
              "state_patch": {"round_seq": seq, "rounds": seq}}
        with open(os.path.join(self.inner, "pending.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"rid": rid, "round_seq": seq,
                       "prepared": pr, "done": []}, f, ensure_ascii=False)

    def _event(self, eid, op="create", tid="t1"):
        return {"v": 1, "eid": eid, "rid": "r1", "op": op,
                "id": tid, "t": "2026-12-09 00:00"}

    def _write_tail(self, tail_bytes):
        with open(self.p["events"], "wb") as f:
            f.write(tail_bytes)

    def _eids(self):
        recs, _, _ = events.read_events_strict(self.p["events"])
        return sorted(r["eid"] for r in recs if r.get("op") != "attempt")

    def _state(self):
        with open(self.p["state"], encoding="utf-8") as f:
            return json.load(f)

    def _pending_exists(self):
        return os.path.exists(os.path.join(self.inner, "pending.json"))

    # ---- 1 / 3 / 7 字节残缺（八字节阈值方案会误判的三个） ----

    def test_p1_1byte_tail(self):
        """1 字节残缺 `{` → 必须 recovered，不得 reject。"""
        self._write_tail(b"{")
        self._full_pending(events=[self._event("e1")])
        r = self.tick.run_round(self.cfg, self._no_model(), lock_token=self._lock_token)
        self.assertIn("recovered", r)
        self.assertEqual(self._eids(), ["e1"])
        self.assertFalse(self._pending_exists())
        self.assertEqual(self._state().get("consecutive_rejects", 0), 0)

    def test_p1_3byte_tail(self):
        """3 字节残缺 `{"e` → 必须 recovered。"""
        self._write_tail(b'{"e')
        self._full_pending(events=[self._event("e1")])
        r = self.tick.run_round(self.cfg, self._no_model(), lock_token=self._lock_token)
        self.assertIn("recovered", r)
        self.assertEqual(self._eids(), ["e1"])

    def test_p1_7byte_tail(self):
        """7 字节残缺 `{"eid":` → 必须 recovered。"""
        self._write_tail(b'{"eid":')
        self._full_pending(events=[self._event("e1")])
        r = self.tick.run_round(self.cfg, self._no_model(), lock_token=self._lock_token)
        self.assertIn("recovered", r)
        self.assertEqual(self._eids(), ["e1"])

    def test_p1_empty_events_zero_write(self):
        """events 完全为空 → 走 commit 写全部。"""
        self._full_pending(events=[self._event("e1"), self._event("e2", "note")])
        r = self.tick.run_round(self.cfg, self._no_model(), lock_token=self._lock_token)
        self.assertIn("recovered", r)
        self.assertEqual(self._eids(), ["e1", "e2"])

    def test_p1_partial_one_of_two(self):
        """1/2 已写 → 补齐第 2 条。"""
        e1 = self._event("e1")
        e2 = self._event("e2", "note")
        self._full_pending(events=[e1, e2])
        events.append(self.p["events"], e1)
        r = self.tick.run_round(self.cfg, self._no_model(), lock_token=self._lock_token)
        self.assertIn("recovered", r)
        self.assertEqual(self._eids(), ["e1", "e2"])

    def test_p1_no_duplicate_on_retry(self):
        """全部已写 → 幂等，不产生重复 eid。"""
        e1 = self._event("e1")
        e2 = self._event("e2", "note")
        self._full_pending(events=[e1, e2])
        events.append(self.p["events"], e1)
        events.append(self.p["events"], e2)
        r = self.tick.run_round(self.cfg, self._no_model(), lock_token=self._lock_token)
        self.assertIn("recovered", r)
        self.assertEqual(self._eids(), ["e1", "e2"])     # 无重复

    def test_p1_valid_min_still_aborts(self):
        """VALID_MIN 仍是「模型产出前中断」→ 必须 reject，不得混淆。"""
        with open(os.path.join(self.inner, "pending.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"rid": "r1", "round_seq": 1,
                       "prepared": {"rid": "r1", "round_seq": 1, "events": []},
                       "done": []}, f, ensure_ascii=False)
        r = self.tick.run_round(self.cfg, self._no_model(), lock_token=self._lock_token)
        self.assertIn("aborted_before_model", r)
        self.assertEqual(r["consecutive_rejects"], 1)
        self.assertFalse(self._pending_exists())


# ============================================================
# P-7：只读路径不得截断 events
# ============================================================

class TestP7ReadOnlyPaths(unittest.TestCase):
    """中间损坏必须停止，文件字节数不变；尾部残缺在只读路径不得被修。"""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="bplus-p7-")
        self.inner = os.path.join(self.d, "inner")
        os.makedirs(self.inner)
        os.environ["ICARUS_INNER"] = self.inner
        import tick, manage, scheduler
        importlib.reload(tick)
        importlib.reload(manage)
        self.tick = tick
        self.manage = manage
        self.cfg = scheduler.load_config(os.path.join(ROOT, "config.json"))
        self.p = tick.paths()

        # 第 0 批锁凭据适配：run_round/commit 需要 acquire_lock 签发的凭据
        self._lock_token = commit.acquire_lock(
            os.path.join(self.inner, "tick.lock"))
    def tearDown(self):
        # 第 0 批锁凭据适配：先释放锁，再清理临时目录
        if getattr(self, "_lock_token", None) is not None:
            commit.release_lock(self._lock_token)
            self._lock_token = None
        os.environ.pop("ICARUS_INNER", None)
        import tick, manage
        importlib.reload(tick)
        importlib.reload(manage)
        shutil.rmtree(self.d, ignore_errors=True)

    def _ser(self, rec):
        return json.dumps(rec, ensure_ascii=False,
                          sort_keys=True).encode("utf-8") + b"\n"

    def _event(self, eid, op="create", tid="t1"):
        return {"v": 1, "eid": eid, "rid": "r1", "op": op,
                "id": tid, "t": "2026-12-09 00:00"}

    def _mk_mid_corrupt(self):
        data = (self._ser(self._event("e1"))
                + b"{bad}\n"
                + self._ser(self._event("e3", "close")))
        with open(self.p["events"], "wb") as f:
            f.write(data)
        return len(data)

    def _mk_tail(self):
        data = (self._ser(self._event("e1"))
                + self._ser(self._event("e2", "note"))
                + b'{"v":1,"eid":"e3"')
        with open(self.p["events"], "wb") as f:
            f.write(data)
        return len(data)

    # ---- P7-T1：新一轮 + 中间损坏 ----

    def test_p7_t1_fresh_round_mid_corrupt_stops(self):
        before = self._mk_mid_corrupt()
        r = self.tick.run_round(self.cfg, self.tick.script_model, lock_token=self._lock_token)
        self.assertEqual(r.get("stopped"), "events")
        self.assertEqual(os.path.getsize(self.p["events"]), before)  # 不截断

    # ---- P7-T2：新一轮 + 尾部残缺 → 正常跑完且不截断 ----

    def test_p7_t2_fresh_round_tail_continues(self):
        """尾部残缺不是中间损坏：新一轮正常跑完并完成截断。

        新一轮跑完后会进入提交阶段，step_events 的 repair=True
        会截断尾部残缺——这是允许的修复流程，不是只读路径的越权。

        本用例断言最终完整性严格为 OK：若截断未发生，文件仍会是
        TAIL_TRUNCATED，这里必须失败。
        """
        before = self._mk_tail()
        # 本用例的测点是「events 完整性判据」——尾部残缺不该像中段损坏那样
        # 硬停（对比 test_p7_t1）。它原来顺带覆盖了「state 缺失」这条路径，
        # 而 H1b-P1 第二轮起，「尾部残缺 + state 缺失 + 算不出 max_seq」会被
        # state 严格闸先拦下（那是另一条独立判据，见
        # TestH1bP1R2Evidence.test_e3_*）。补一个 state 让本用例回到原本的
        # 测点，不改变它断言的内容。
        with open(self.p["state"], "w", encoding="utf-8") as f:
            json.dump({"round_seq": 0, "rounds": 0, "consecutive_rejects": 0}, f)
        r = self.tick.run_round(self.cfg, self.tick.script_model, lock_token=self._lock_token)
        self.assertNotIn("stopped", r)

        with open(self.p["events"], "rb") as f:
            data = f.read()

        # 1. 必须严格为 OK
        recs, integ, detail = events.read_events_strict(self.p["events"])
        self.assertEqual(integ, events.INTEGRITY_OK, "尾部未截断: %s" % detail)

        # 2. 文件必须以换行结尾
        self.assertTrue(data.endswith(b"\n"))

        # 3. 原始残缺字节不得残留
        self.assertNotIn(b'{"v":1,"eid":"e3"', data)

        # 4. 原有记录必须保留
        eids = [x["eid"] for x in recs]
        self.assertIn("e1", eids)
        self.assertIn("e2", eids)

        # 5. eid 不得重复
        self.assertEqual(len(eids), len(set(eids)), "存在重复 eid")

        # 6. pending 必须被删除
        self.assertFalse(os.path.exists(os.path.join(self.inner, "pending.json")))

    # ---- P7-T3：cmd_status + 中间损坏 ----

    def test_p7_t3_status_mid_corrupt_no_truncate(self):
        before = self._mk_mid_corrupt()
        rc = self.manage.cmd_status(None)
        self.assertEqual(rc, 1)
        self.assertEqual(os.path.getsize(self.p["events"]), before)

    def test_p7_t3b_status_tail_no_truncate(self):
        """cmd_status 遇尾部残缺：正常返回，不截断。

        cmd_status 现在显式 return 0（批次 1 加共享锁时引入），
        与原来隐式返回 None 在 main() 的 `or 0` 下等价。
        """
        before = self._mk_tail()
        rc = self.manage.cmd_status(None)
        self.assertEqual(rc, 0)
        self.assertEqual(os.path.getsize(self.p["events"]), before)

    # ---- P7-T4：cmd_resume + 中间损坏 ----

    def test_p7_t4_resume_mid_corrupt_no_truncate(self):
        before = self._mk_mid_corrupt()
        rc = self.manage.cmd_resume(None)
        self.assertEqual(rc, 1)
        self.assertEqual(os.path.getsize(self.p["events"]), before)
        # PAUSED 不应被删（检查在操作之前）
        self.assertFalse(os.path.exists(os.path.join(self.inner, "PAUSED")))

    def test_p7_t4b_resume_keeps_paused_on_corrupt(self):
        """损坏时即使 PAUSED 存在也不得删除。"""
        before = self._mk_mid_corrupt()
        open(os.path.join(self.inner, "PAUSED"), "w").write("{}")
        rc = self.manage.cmd_resume(None)
        self.assertEqual(rc, 1)
        self.assertTrue(os.path.exists(os.path.join(self.inner, "PAUSED")))
        self.assertEqual(os.path.getsize(self.p["events"]), before)

    # ---- P7-T5：恢复路径 + 尾部残缺 → step_events 截断 ----

    def test_p7_t5_recovery_tail_truncates(self):
        before = self._mk_tail()
        pr = {"rid": "r1", "round_seq": 1, "attempted_ids": [],
              "events": [self._event("e1"), self._event("e2", "note")],
              "probe": None, "self_text": None, "log_entry": None,
              "state_patch": {"round_seq": 1, "rounds": 1}}
        with open(os.path.join(self.inner, "pending.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"rid": "r1", "round_seq": 1, "prepared": pr, "done": []},
                      f, ensure_ascii=False)
        r = self.tick.run_round(self.cfg, self.tick.script_model, lock_token=self._lock_token)
        self.assertIn("recovered", r)
        after = os.path.getsize(self.p["events"])
        self.assertLess(after, before)                    # 截断了
        self.assertEqual(after, len(self._ser(self._event("e1")))
                         + len(self._ser(self._event("e2", "note"))))

    # ---- P7-T6：step_attempt 遇中间损坏不截断 ----

    def test_p7_t6_step_attempt_no_truncate(self):
        import commit
        before = self._mk_mid_corrupt()
        with open(self.p["events"], "rb") as f:
            raw_before = f.read()
        self.assertEqual(len(raw_before), before)

        n = commit.step_attempt(self.p, {"rid": "r9", "round_seq": 9,
                                         "attempted_ids": ["t1"]})

        with open(self.p["events"], "rb") as f:
            raw_after = f.read()

        # 1) 原有字节逐字节保留：中间损坏的 {bad} 行必须原样还在
        self.assertEqual(raw_after[:before], raw_before)
        self.assertIn(b"{bad}", raw_after)

        # 2) 只允许在尾部追加，绝不截断
        self.assertGreaterEqual(len(raw_after), before)

        # 3) 差额补齐语义：attempted_ids 只有 t1，应写入 1 条
        self.assertEqual(n, 1)

        # 4) 追加内容必须是一条完整的 attempt 记录
        appended = raw_after[before:]
        self.assertTrue(appended.endswith(b"\n"))
        rec = json.loads(appended.decode("utf-8").strip())
        self.assertEqual(rec["op"], "attempt")
        self.assertEqual(rec["id"], "t1")
        self.assertEqual(rec["rid"], "r9")
        self.assertEqual(rec["round_seq"], 9)


# ============================================================
# P-3：尾部截断七场景
# ============================================================

class TestP3Truncation(unittest.TestCase):
    """逐场景断言文件字节、长度、记录内容、pending 状态。"""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="bplus-p3-")
        self.inner = os.path.join(self.d, "inner")
        os.makedirs(self.inner)
        os.environ["ICARUS_INNER"] = self.inner
        import tick, scheduler
        importlib.reload(tick)
        self.tick = tick
        self.cfg = scheduler.load_config(os.path.join(ROOT, "config.json"))
        self.p = tick.paths()

        # 第 0 批锁凭据适配：run_round/commit 需要 acquire_lock 签发的凭据
        self._lock_token = commit.acquire_lock(
            os.path.join(self.inner, "tick.lock"))
    def tearDown(self):
        # 第 0 批锁凭据适配：先释放锁，再清理临时目录
        if getattr(self, "_lock_token", None) is not None:
            commit.release_lock(self._lock_token)
            self._lock_token = None
        os.environ.pop("ICARUS_INNER", None)
        import tick
        importlib.reload(tick)
        shutil.rmtree(self.d, ignore_errors=True)

    def _ser(self, rec):
        return json.dumps(rec, ensure_ascii=False,
                          sort_keys=True).encode("utf-8") + b"\n"

    def _event(self, eid, op="create", tid="t1"):
        return {"v": 1, "eid": eid, "rid": "r1", "op": op,
                "id": tid, "t": "2026-12-09 00:00"}

    def _full_pending(self, events):
        pr = {"rid": "r1", "round_seq": 1, "attempted_ids": [],
              "events": events, "probe": None, "self_text": None,
              "log_entry": None,
              "state_patch": {"round_seq": 1, "rounds": 1}}
        with open(os.path.join(self.inner, "pending.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"rid": "r1", "round_seq": 1, "prepared": pr, "done": []},
                      f, ensure_ascii=False)

    def _pending_exists(self):
        return os.path.exists(os.path.join(self.inner, "pending.json"))

    def _read(self):
        with open(self.p["events"], "rb") as f:
            return f.read()

    # ---- T1：多条完整 + 残缺 ----

    def test_t1_multi_complete_then_tail(self):
        e1, e2 = self._event("e1"), self._event("e2", "note")
        tail = b'{"v":1,"eid":"e3"'
        data = self._ser(e1) + self._ser(e2) + tail
        with open(self.p["events"], "wb") as f:
            f.write(data)
        before = len(data)

        # 判定阶段：不改文件
        recs, integ, _ = events.read_events_strict(self.p["events"])
        self.assertEqual(integ, events.INTEGRITY_TAIL_TRUNCATED)
        self.assertEqual(len(recs), 2)
        self.assertEqual(os.path.getsize(self.p["events"]), before)

        # 提交阶段：精确截断
        self._full_pending([e1, e2])
        r = self.tick.run_round(self.cfg, self.tick.script_model, lock_token=self._lock_token)
        self.assertIn("recovered", r)

        after = os.path.getsize(self.p["events"])
        self.assertEqual(after, before - len(tail))
        self.assertEqual(self._read(), self._ser(e1) + self._ser(e2))
        self.assertTrue(self._read().endswith(b"\n"))
        self.assertFalse(self._pending_exists())

    # ---- T2：只有一条残缺 ----

    def test_t2_only_tail(self):
        tail = b'{"v":1,"eid":"e9"'
        with open(self.p["events"], "wb") as f:
            f.write(tail)
        recs, integ, _ = events.read_events_strict(self.p["events"])
        self.assertEqual(integ, events.INTEGRITY_TAIL_TRUNCATED)
        self.assertEqual(recs, [])

        self._full_pending([self._event("e1")])
        r = self.tick.run_round(self.cfg, self.tick.script_model, lock_token=self._lock_token)
        self.assertIn("recovered", r)
        # 残缺被清空后写入 e1
        self.assertEqual(self._read(), self._ser(self._event("e1")))

    # ---- T3：空文件 ----

    def test_t3_empty_file(self):
        with open(self.p["events"], "wb") as f:
            f.write(b"")
        recs, integ, _ = events.read_events_strict(self.p["events"])
        self.assertEqual(integ, events.INTEGRITY_OK)
        self.assertEqual(os.path.getsize(self.p["events"]), 0)

    # ---- T4：全部完整 ----

    def test_t4_all_complete(self):
        e1, e2 = self._event("e1"), self._event("e2", "note")
        data = self._ser(e1) + self._ser(e2)
        with open(self.p["events"], "wb") as f:
            f.write(data)
        before = len(data)
        recs, integ, _ = events.read_events_strict(self.p["events"])
        self.assertEqual(integ, events.INTEGRITY_OK)
        self.assertEqual(os.path.getsize(self.p["events"]), before)

        self._full_pending([e1, e2])
        r = self.tick.run_round(self.cfg, self.tick.script_model, lock_token=self._lock_token)
        self.assertIn("recovered", r)
        self.assertEqual(os.path.getsize(self.p["events"]) >= before, True)

    # ---- T5a：中间损坏（恢复路径） ----

    def test_t5a_mid_corrupt_recovery(self):
        data = (self._ser(self._event("e1")) + b"{bad}\n"
                + self._ser(self._event("e3", "close")))
        with open(self.p["events"], "wb") as f:
            f.write(data)
        before = len(data)
        self._full_pending([self._event("e1")])
        r = self.tick.run_round(self.cfg, self.tick.script_model, lock_token=self._lock_token)
        self.assertEqual(r.get("stopped"), "events")
        self.assertEqual(os.path.getsize(self.p["events"]), before)
        self.assertTrue(self._pending_exists())

    # ---- T5b：中间损坏（正常新一轮） ----

    def test_t5b_mid_corrupt_fresh_round(self):
        data = (self._ser(self._event("e1")) + b"{bad}\n"
                + self._ser(self._event("e3", "close")))
        with open(self.p["events"], "wb") as f:
            f.write(data)
        before = len(data)
        r = self.tick.run_round(self.cfg, self.tick.script_model, lock_token=self._lock_token)
        self.assertEqual(r.get("stopped"), "events")
        self.assertEqual(os.path.getsize(self.p["events"]), before)

    # ---- T6：truncate 失败 ----

    def test_t6_truncate_failure_keeps_pending(self):
        e1 = self._event("e1")
        tail = b'{"v":1,"eid":"e2"'
        data = self._ser(e1) + tail
        with open(self.p["events"], "wb") as f:
            f.write(data)
        before = len(data)
        self._full_pending([e1])

        def boom(*a, **k):
            raise OSError(5, "simulated EIO on truncate")

        # patch read_records 而非 io.IOBase.truncate：后者会污染 C 类型，
        # 导致同进程后续用例的文件对象失去 truncate
        with mock.patch("events.read_records", boom):
            with self.assertRaises(OSError):
                self.tick.run_round(self.cfg, self.tick.script_model, lock_token=self._lock_token)

        self.assertEqual(os.path.getsize(self.p["events"]), before)
        self.assertTrue(self._pending_exists())

        # 下次重试可成功
        r = self.tick.run_round(self.cfg, self.tick.script_model, lock_token=self._lock_token)
        self.assertIn("recovered", r)

    # ---- T7：truncate 成功但 fsync 失败 ----

    def test_t7_fsync_failure_after_truncate(self):
        e1 = self._event("e1")
        tail = b'{"v":1,"eid":"e2"'
        data = self._ser(e1) + tail
        with open(self.p["events"], "wb") as f:
            f.write(data)
        before = len(data)
        self._full_pending([e1])

        def always_fail(fd):
            raise OSError(5, "simulated EIO on fsync")

        with mock.patch("os.fsync", always_fail):
            with self.assertRaises(OSError):
                self.tick.run_round(self.cfg, self.tick.script_model, lock_token=self._lock_token)

        # truncate 已生效（内存中文件长度已变）
        self.assertEqual(os.path.getsize(self.p["events"]),
                         len(self._ser(e1)))
        self.assertLess(os.path.getsize(self.p["events"]), before)
        self.assertTrue(self._pending_exists())      # pending 保留


# ============================================================
# P-2：stopped 后不再循环
# ============================================================

class TestP2StopLoop(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="bplus-p2-")
        self.inner = os.path.join(self.d, "inner")
        os.makedirs(self.inner)
        os.environ["ICARUS_INNER"] = self.inner
        import tick
        importlib.reload(tick)
        self.tick = tick

    def tearDown(self):
        os.environ.pop("ICARUS_INNER", None)
        import tick
        importlib.reload(tick)
        shutil.rmtree(self.d, ignore_errors=True)

    def test_p2_stop_breaks_loop(self):
        """stopped 时 run_round 只调用一次，退出码 5。"""
        with mock.patch.object(self.tick, "run_round",
                               return_value={"stopped": "pending",
                                             "reason": "X", "detail": ""}) as m:
            with mock.patch.object(sys, "argv", ["tick.py", "--rounds", "3"]):
                rc = self.tick.main()
        self.assertEqual(m.call_count, 1)
        self.assertEqual(rc, 5)

    def test_p2_normal_loop_not_broken(self):
        """正常返回不 break，跑满 rounds。"""
        with mock.patch.object(self.tick, "run_round",
                               return_value={"rid": "r1"}) as m:
            with mock.patch.object(sys, "argv", ["tick.py", "--rounds", "3"]):
                rc = self.tick.main()
        self.assertEqual(m.call_count, 3)
        self.assertEqual(rc, 0)


# ============================================================
# R-1 / R-2：写入闸门（cmd_resume / cmd_promote 的完整性保护）
# ============================================================

class TestR1R2WriteGate(unittest.TestCase):
    """写入前必须过闸：中间损坏停止，尾部残缺先截断并复核。"""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="bplus-r1r2-")
        self.inner = os.path.join(self.d, "inner")
        os.makedirs(self.inner)
        os.environ["ICARUS_INNER"] = self.inner
        import manage
        importlib.reload(manage)
        self.manage = manage
        self.p = manage.paths()

    def tearDown(self):
        os.environ.pop("ICARUS_INNER", None)
        import manage
        importlib.reload(manage)
        shutil.rmtree(self.d, ignore_errors=True)

    # ---- 夹具 ----

    def _ser(self, rec):
        return json.dumps(rec, ensure_ascii=False,
                          sort_keys=True).encode("utf-8") + b"\n"

    def _event(self, eid, op="create", tid="t1"):
        return {"v": 1, "eid": eid, "rid": "r1", "op": op,
                "id": tid, "t": "2026-12-09 00:00"}

    def _mk_tail(self):
        data = self._ser(self._event("e1")) + b'{"v":1,"eid":"e2"'
        with open(self.p["events"], "wb") as f:
            f.write(data)
        return len(data)

    def _mk_mid_corrupt(self):
        data = (self._ser(self._event("e1"))
                + b"{bad}\n"
                + self._ser(self._event("e3", "close")))
        with open(self.p["events"], "wb") as f:
            f.write(data)
        return len(data)

    def _seed_state(self, seq=7):
        st = {"round_seq": seq, "rounds": 3, "consecutive_rejects": 5}
        with open(self.p["state"], "w", encoding="utf-8") as f:
            json.dump(st, f)
        return st

    def _read_state(self):
        with open(self.p["state"], encoding="utf-8") as f:
            return json.load(f)

    def _read_events(self):
        with open(self.p["events"], "rb") as f:
            return f.read()

    def _paused_path(self):
        return os.path.join(self.inner, "PAUSED")

    def _args(self, note="", pid="t1"):
        class A(object):
            pass
        a = A()
        a.note = note
        a.id = pid
        return a

    # ---- R-1：cmd_resume ----

    def test_r1_resume_tail_truncated_recovers(self):
        """TAIL_TRUNCATED → 先截断再追加，最终必须是 OK 且无粘连。"""
        before = self._mk_tail()
        self._seed_state()
        open(self._paused_path(), "w").write("{}")

        rc = self.manage.cmd_resume(self._args(note="测试恢复"))
        self.assertEqual(rc, 0)                     # cmd_resume 成功返回 0

        data = self._read_events()
        recs, integ, detail = events.read_events_strict(self.p["events"])

        # 1. 最终完整性必须是 OK（截断确实发生）
        self.assertEqual(integ, events.INTEGRITY_OK, detail)
        # 2. 残缺字节不得残留
        self.assertNotIn(b'{"v":1,"eid":"e2"', data)
        # 3. 文件以换行结尾，无粘连
        self.assertTrue(data.endswith(b"\n"))
        # 4. eid 无重复
        eids = [r["eid"] for r in recs]
        self.assertEqual(len(eids), len(set(eids)))
        # 5. 人工恢复记录确实写进去了
        ops = [r["op"] for r in recs]
        self.assertIn("create", ops)
        self.assertIn("note", ops)
        # 6. PAUSED 被删除、state 被清零
        self.assertFalse(os.path.exists(self._paused_path()))
        self.assertEqual(self._read_state()["consecutive_rejects"], 0)

    def test_r1_resume_mid_corrupt_untouched(self):
        """MID_CORRUPT → 文件、PAUSED、state 全部原样（字节级 + 内容级）。"""
        before = self._mk_mid_corrupt()
        original_data = self._read_events()
        st_before = self._seed_state()
        paused_before = b'{"marker": "paused-v1"}'
        with open(self._paused_path(), "wb") as f:
            f.write(paused_before)

        rc = self.manage.cmd_resume(self._args(note="不该执行"))
        self.assertEqual(rc, 1)

        # events：长度 + 完整字节
        self.assertEqual(os.path.getsize(self.p["events"]), before)
        self.assertEqual(self._read_events(), original_data)

        # PAUSED：仍存在 + 内容逐字节一致
        self.assertTrue(os.path.exists(self._paused_path()))
        with open(self._paused_path(), "rb") as f:
            self.assertEqual(f.read(), paused_before)

        # state：完整字典比较
        self.assertEqual(self._read_state(), st_before)

    def test_r1_resume_truncate_failure_keeps_state(self):
        """read_records 抛 OSError → 不追加、不删 PAUSED、不改 state。"""
        before = self._mk_tail()
        original_data = self._read_events()
        st_before = self._seed_state()
        paused_before = b'{"marker": "paused-v2"}'
        with open(self._paused_path(), "wb") as f:
            f.write(paused_before)

        def boom(*a, **k):
            raise OSError(5, "simulated EIO on truncate")

        with mock.patch("events.read_records", boom):
            rc = self.manage.cmd_resume(self._args(note="失败"))

        self.assertEqual(rc, 1)
        self.assertEqual(os.path.getsize(self.p["events"]), before)
        self.assertEqual(self._read_events(), original_data)   # 未追加
        self.assertTrue(os.path.exists(self._paused_path()))
        with open(self._paused_path(), "rb") as f:
            self.assertEqual(f.read(), paused_before)
        self.assertEqual(self._read_state(), st_before)

    def test_r1_resume_ok_file_untouched_then_appends(self):
        """账本本来就 OK → 不截断，只追加。"""
        data = self._ser(self._event("e1"))
        with open(self.p["events"], "wb") as f:
            f.write(data)
        before = len(data)
        self._seed_state()

        rc = self.manage.cmd_resume(self._args(note="正常"))
        self.assertEqual(rc, 0)

        after = self._read_events()
        self.assertTrue(after.startswith(data))     # 原记录未被改动
        self.assertGreater(len(after), before)
        _recs, integ, _ = events.read_events_strict(self.p["events"])
        self.assertEqual(integ, events.INTEGRITY_OK)

    # ---- R-2：cmd_promote ----

    def test_r2_promote_tail_truncated_ok(self):
        """TAIL_TRUNCATED → 截断后正常 promote。"""
        self._mk_tail()
        rc = self.manage.cmd_promote(self._args(pid="t1"))
        self.assertIsNone(rc)

        recs, integ, detail = events.read_events_strict(self.p["events"])
        self.assertEqual(integ, events.INTEGRITY_OK, detail)
        self.assertNotIn(b'{"v":1,"eid":"e2"', self._read_events())
        promoted = [r for r in recs if r.get("op") == "promote"]
        self.assertEqual(len(promoted), 1)
        self.assertEqual(promoted[0]["id"], "t1")

    def test_r2_promote_mid_corrupt_no_write(self):
        """MID_CORRUPT → 文件不变，不写入 promote（字节级比较）。"""
        before = self._mk_mid_corrupt()
        original_data = self._read_events()
        rc = self.manage.cmd_promote(self._args(pid="t1"))
        self.assertEqual(rc, 1)
        self.assertEqual(os.path.getsize(self.p["events"]), before)
        self.assertEqual(self._read_events(), original_data)

    def test_r2_promote_fsync_failure_no_append(self):
        """修复失败 → 不追加 promote 记录。"""
        before = self._mk_tail()

        def boom(*a, **k):
            raise OSError(5, "simulated EIO")

        with mock.patch("events.read_records", boom):
            rc = self.manage.cmd_promote(self._args(pid="t1"))

        self.assertEqual(rc, 1)
        self.assertEqual(os.path.getsize(self.p["events"]), before)

    def test_r2_promote_ok_file_untouched_then_appends(self):
        """账本 OK → 原记录不动，只在末尾追加。"""
        data = self._ser(self._event("e1"))
        with open(self.p["events"], "wb") as f:
            f.write(data)

        rc = self.manage.cmd_promote(self._args(pid="t2"))
        self.assertIsNone(rc)

        after = self._read_events()
        self.assertTrue(after.startswith(data))
        _recs, integ, _ = events.read_events_strict(self.p["events"])
        self.assertEqual(integ, events.INTEGRITY_OK)


# ============================================================
# R-1 / R-2 补充：真实 fsync 失败（truncate 已执行）
#
# events.read_records(repair=True) 的实际顺序（events.py:128-133）：
#     with open(path, "r+b") as f:
#         f.truncate(good_end)      # ① 先截断，立即生效
#         f.flush()                 # ②
#         os.fsync(f.fileno())      # ③ 后 fsync
#
# 所以 mock os.fsync 抛 OSError 时，truncate 已经落盘。
# 本组用例证明：truncate 已生效、fsync 确实失败、后续写入被阻断。
# ============================================================

class TestR1R2FsyncFailure(unittest.TestCase):
    """真实 fsync 故障注入：truncate 成功，fsync 抛 OSError。"""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="bplus-fsync-")
        self.inner = os.path.join(self.d, "inner")
        os.makedirs(self.inner)
        os.environ["ICARUS_INNER"] = self.inner
        import manage
        importlib.reload(manage)
        self.manage = manage
        self.p = manage.paths()

    def tearDown(self):
        os.environ.pop("ICARUS_INNER", None)
        import manage
        importlib.reload(manage)
        shutil.rmtree(self.d, ignore_errors=True)

    # ---- 夹具 ----

    def _ser(self, rec):
        return json.dumps(rec, ensure_ascii=False,
                          sort_keys=True).encode("utf-8") + b"\n"

    def _event(self, eid, op="create", tid="t1"):
        return {"v": 1, "eid": eid, "rid": "r1", "op": op,
                "id": tid, "t": "2026-12-09 00:00"}

    def _mk_tail(self):
        """完整 e1 + 残缺尾部；返回 (原始长度, 截断后应有长度)。"""
        full = self._ser(self._event("e1"))
        data = full + b'{"v":1,"eid":"e2"'
        with open(self.p["events"], "wb") as f:
            f.write(data)
        return len(data), len(full)

    def _seed_state(self):
        st = {"round_seq": 7, "rounds": 3, "consecutive_rejects": 5}
        with open(self.p["state"], "w", encoding="utf-8") as f:
            json.dump(st, f)
        return st

    def _read_state(self):
        with open(self.p["state"], encoding="utf-8") as f:
            return json.load(f)

    def _read_events(self):
        with open(self.p["events"], "rb") as f:
            return f.read()

    def _paused_path(self):
        return os.path.join(self.inner, "PAUSED")

    def _args(self, note="", pid="t1"):
        class A(object):
            pass
        a = A()
        a.note = note
        a.id = pid
        return a

    def _fsync_fault(self, observed):
        """第一次 fsync 时记录文件大小并抛 OSError。"""
        real_fsync = os.fsync

        def boom(fd):
            observed["calls"] = observed.get("calls", 0) + 1
            if observed["calls"] == 1:
                # 此刻 truncate 已执行，取实际文件大小
                observed["size_at_fsync"] = os.path.getsize(self.p["events"])
                raise OSError(5, "simulated EIO on fsync")
            return real_fsync(fd)
        return boom

    # ---- R-1：cmd_resume ----

    def test_r1_resume_fsync_failure_after_truncate(self):
        """truncate 已生效、fsync 失败 → 命令失败，不追加、PAUSED/state 保留。"""
        before, truncated_len = self._mk_tail()
        st_before = self._seed_state()
        paused_before = b'{"marker": "paused-fsync"}'
        with open(self._paused_path(), "wb") as f:
            f.write(paused_before)

        observed = {}
        with mock.patch("os.fsync", self._fsync_fault(observed)):
            rc = self.manage.cmd_resume(self._args(note="fsync 失败"))

        # 1. fsync 确实被调用过
        self.assertGreaterEqual(observed.get("calls", 0), 1)
        # 2. fsync 被调用时 truncate 已经生效
        self.assertEqual(observed["size_at_fsync"], truncated_len)
        # 3. 命令返回失败
        self.assertEqual(rc, 1)
        # 4. 文件确实被截断，fsync 失败没有回滚 truncate
        self.assertEqual(os.path.getsize(self.p["events"]), truncated_len)
        self.assertEqual(self._read_events(), self._ser(self._event("e1")))
        # 5. 截断后完整性为 OK（残缺已消失）
        _recs, integ, _ = events.read_events_strict(self.p["events"])
        self.assertEqual(integ, events.INTEGRITY_OK)
        # 6. 没有追加任何人工恢复记录
        self.assertEqual(self._read_events().count(b"\n"), 1)
        # 7. PAUSED 原样保留
        self.assertTrue(os.path.exists(self._paused_path()))
        with open(self._paused_path(), "rb") as f:
            self.assertEqual(f.read(), paused_before)
        # 8. state 原样
        self.assertEqual(self._read_state(), st_before)

    # ---- R-2：cmd_promote ----

    def test_r2_promote_fsync_failure_after_truncate(self):
        """truncate 已生效、fsync 失败 → promote 失败，不追加 promote 记录。"""
        before, truncated_len = self._mk_tail()

        observed = {}
        with mock.patch("os.fsync", self._fsync_fault(observed)):
            rc = self.manage.cmd_promote(self._args(pid="t1"))

        # 1. fsync 确实被调用过
        self.assertGreaterEqual(observed.get("calls", 0), 1)
        # 2. fsync 被调用时 truncate 已经生效
        self.assertEqual(observed["size_at_fsync"], truncated_len)
        # 3. 命令返回失败
        self.assertEqual(rc, 1)
        # 4. 文件已被截断（不回滚）
        self.assertEqual(os.path.getsize(self.p["events"]), truncated_len)
        self.assertEqual(self._read_events(), self._ser(self._event("e1")))
        # 5. 完整性为 OK
        _recs, integ, _ = events.read_events_strict(self.p["events"])
        self.assertEqual(integ, events.INTEGRITY_OK)
        # 6. 没有写入 promote 记录
        self.assertNotIn(b'"promote"', self._read_events())
        self.assertEqual(self._read_events().count(b"\n"), 1)


# ============================================================
# P0 批次：只读命令的共享锁 + state 损坏处理
# ============================================================

_HOLD_LOCK_SRC = '''
import fcntl, os, sys, time
path, mode, sec = sys.argv[1], sys.argv[2], float(sys.argv[3])
fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
op = fcntl.LOCK_SH if mode == "SH" else fcntl.LOCK_EX
fcntl.flock(fd, op)
sys.stdout.write("held\\n"); sys.stdout.flush()
time.sleep(sec)
os.close(fd)
'''


class TestP0ReadLock(unittest.TestCase):
    """cmd_status / cmd_verify 的共享锁，以及 state 损坏的 fail-closed 处理。

    锁语义测试使用真实文件描述符 + 真实 flock（子进程持锁），不用 mock。
    """

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="bplus-p0-")
        self.inner = os.path.join(self.d, "inner")
        os.makedirs(self.inner)
        os.environ["ICARUS_INNER"] = self.inner
        import manage
        importlib.reload(manage)
        self.manage = manage
        self.p = manage.paths()
        self.lock_path = os.path.join(self.inner, "tick.lock")
        self._procs = []

    def tearDown(self):
        for pr in self._procs:
            try:
                pr.kill()
                pr.wait(timeout=5)
            except Exception:
                pass
        os.environ.pop("ICARUS_INNER", None)
        import manage
        importlib.reload(manage)
        shutil.rmtree(self.d, ignore_errors=True)

    # ---------- 辅助 ----------

    def _hold(self, mode, seconds=3.0):
        """起一个子进程持锁，等它真正拿到锁再返回。"""
        pr = subprocess.Popen(
            [sys.executable, "-c", _HOLD_LOCK_SRC,
             self.lock_path, mode, str(seconds)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self._procs.append(pr)
        line = pr.stdout.readline()
        self.assertEqual(line.strip(), "held", "子进程未能取得 %s 锁" % mode)
        return pr

    def _args(self, note="", pid="t1"):
        class A(object):
            pass
        a = A()
        a.note = note
        a.id = pid
        return a

    def _write_events(self, records):
        data = b""
        for r in records:
            data += json.dumps(r, ensure_ascii=False, sort_keys=True).encode() + b"\n"
        with open(self.p["events"], "wb") as f:
            f.write(data)
        return data

    def _ev(self, eid, op="create", tid="t1", seq=0):
        return {"v": 1, "eid": eid, "rid": "r1", "op": op,
                "id": tid, "round_seq": seq, "t": "2026-12-09 00:00"}

    # ---------- 1. 两个共享锁可并发 ----------

    def test_two_shared_locks_concurrent(self):
        """两个 LOCK_SH 必须能同时持有（否则 status 之间会互相阻塞）。"""
        p1 = self._hold("SH", 2.0)
        p2 = self._hold("SH", 2.0)
        self.assertIsNone(p1.poll(), "第一个 SH 持有者意外退出")
        self.assertIsNone(p2.poll(), "第二个 SH 持有者意外退出")

    # ---------- 2. 共享锁与独占锁互斥 ----------

    def test_shared_exclusive_mutual(self):
        """持有 LOCK_SH 时，LOCK_EX 必须拿不到。"""
        p1 = self._hold("SH", 2.0)
        pr = subprocess.run(
            [sys.executable, "-c",
             "import fcntl,os,sys\n"
             "fd=os.open(sys.argv[1],os.O_RDWR|os.O_CREAT)\n"
             "try:\n"
             "    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB);print('GOT')\n"
             "except BlockingIOError:\n"
             "    print('BLOCKED')\n",
             self.lock_path],
            capture_output=True, text=True)
        self.assertEqual(pr.stdout.strip(), "BLOCKED")

    # ---------- 3/4. 独占锁持有时 status / verify 不输出结果 ----------

    def test_status_blocked_by_exclusive(self):
        """tick 持 EX 时，cmd_status 必须返回 1 且不打印统计。"""
        self._write_events([self._ev("e1")])
        self._hold("EX", 3.0)

        buf = io.StringIO()
        old = sys.stdout
        sys.stdout = buf
        try:
            rc = self.manage.cmd_status(self._args())
        finally:
            sys.stdout = old
        out = buf.getvalue()

        self.assertEqual(rc, 1)
        self.assertNotIn("事件", out, "锁冲突时不应输出统计")
        self.assertNotIn("rounds=", out, "锁冲突时不应输出 state")

    def test_verify_blocked_by_exclusive(self):
        """tick 持 EX 时，cmd_verify 必须返回 1 且不给出一致性结论。"""
        self._write_events([self._ev("e1")])
        self._hold("EX", 3.0)

        buf = io.StringIO()
        old = sys.stdout
        sys.stdout = buf
        try:
            rc = self.manage.cmd_verify(self._args())
        finally:
            sys.stdout = old
        out = buf.getvalue()

        self.assertEqual(rc, 1)
        self.assertNotIn("8 项检查全部通过", out)

    # ---------- 5. 锁释放后正常工作 ----------

    def test_status_ok_after_release(self):
        """锁释放后 status 必须能正常取得共享锁并输出统计。"""
        self._write_events([self._ev("e1")])
        pr = self._hold("EX", 1.0)
        pr.wait(timeout=10)                       # 等它自然释放

        buf = io.StringIO()
        old = sys.stdout
        sys.stdout = buf
        try:
            rc = self.manage.cmd_status(self._args())
        finally:
            sys.stdout = old
        out = buf.getvalue()

        self.assertEqual(rc, 0)
        self.assertIn("事件", out)
        self.assertIn("rounds=", out)

    # ---------- 6. status 遇损坏 state：不崩栈、不改文件 ----------

    def test_status_corrupt_state_no_crash(self):
        """state.json 损坏时 status 不得抛异常，且不得修改该文件。"""
        self._write_events([self._ev("e1")])
        bad = b'{"rounds": 3, "round_seq": '
        with open(self.p["state"], "wb") as f:
            f.write(bad)

        buf = io.StringIO()
        old = sys.stdout
        sys.stdout = buf
        try:
            rc = self.manage.cmd_status(self._args())   # 不得抛异常
        finally:
            sys.stdout = old
        out = buf.getvalue()

        self.assertEqual(rc, 0)
        self.assertIn("不可解析", out)
        self.assertIn("rounds=?", out)
        with open(self.p["state"], "rb") as f:
            self.assertEqual(f.read(), bad, "status 不得修改损坏的 state")

    # ---------- 7/8. resume 遇损坏 state：停止且字节不变 ----------

    def test_resume_corrupt_state_stops(self):
        """resume 遇损坏 state 必须返回 1，且 PAUSED/state/events 字节全不变。"""
        ev_data = self._write_events([self._ev("e1")])
        bad = b'{"rounds": 3, "round_seq": '
        with open(self.p["state"], "wb") as f:
            f.write(bad)
        paused_data = b'{"since": "2026-12-09 00:00", "reason": "test"}'
        with open(os.path.join(self.inner, "PAUSED"), "wb") as f:
            f.write(paused_data)

        rc = self.manage.cmd_resume(self._args(note="损坏测试"))
        self.assertEqual(rc, 1)

        with open(self.p["state"], "rb") as f:
            self.assertEqual(f.read(), bad, "state.json 必须保持原字节")
        with open(os.path.join(self.inner, "PAUSED"), "rb") as f:
            self.assertEqual(f.read(), paused_data, "PAUSED 必须保留")
        with open(self.p["events"], "rb") as f:
            self.assertEqual(f.read(), ev_data, "events 必须保持原字节")

    # ---------- 9. state 缺失但账本有历史：不得重置 round_seq ----------

    def test_resume_state_missing_with_history_stops(self):
        """state 不存在但账本已有 round_seq>0 的轮次时，resume 必须停止。"""
        ev_data = self._write_events([
            self._ev("e1", seq=0),
            self._ev("e2", op="attempt", seq=3),
        ])
        # 不写 state.json
        self.assertFalse(os.path.exists(self.p["state"]))
        paused_data = b'{"since": "2026-12-09 00:00"}'
        with open(os.path.join(self.inner, "PAUSED"), "wb") as f:
            f.write(paused_data)

        rc = self.manage.cmd_resume(self._args(note="缺 state"))
        self.assertEqual(rc, 1)

        self.assertFalse(os.path.exists(self.p["state"]),
                         "不得创建 state.json")
        with open(os.path.join(self.inner, "PAUSED"), "rb") as f:
            self.assertEqual(f.read(), paused_data)
        with open(self.p["events"], "rb") as f:
            self.assertEqual(f.read(), ev_data)

    # ---------- 10. 正常 state 下 resume 行为不变 ----------

    def test_resume_normal_state_unchanged(self):
        """合法 state 下 resume 仍然清零、删 PAUSED、保留 rounds/round_seq。"""
        self._write_events([self._ev("e1", seq=7)])
        st = {"rounds": 5, "round_seq": 7, "consecutive_rejects": 4}
        with open(self.p["state"], "w", encoding="utf-8") as f:
            json.dump(st, f)
        with open(os.path.join(self.inner, "PAUSED"), "w") as f:
            f.write("{}")

        rc = self.manage.cmd_resume(self._args(note="正常"))
        self.assertEqual(rc, 0)

        with open(self.p["state"], encoding="utf-8") as f:
            after = json.load(f)
        self.assertEqual(after["consecutive_rejects"], 0)
        self.assertIsNone(after["alert"])
        self.assertEqual(after["rounds"], 5, "rounds 不得丢失")
        self.assertEqual(after["round_seq"], 7, "round_seq 不得被重置")
        self.assertFalse(os.path.exists(os.path.join(self.inner, "PAUSED")))


# ============================================================
# M-3a~d：state 缺失时的初始化安全判据
# ============================================================

class TestM3Initialization(unittest.TestCase):
    """state.json 不存在时，必须由 events / rejects / pending 三源共同证明无历史轮次。"""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="bplus-m3-")
        self.inner = os.path.join(self.d, "inner")
        os.makedirs(self.inner)
        os.environ["ICARUS_INNER"] = self.inner
        import manage
        importlib.reload(manage)
        self.manage = manage
        self.p = manage.paths()

    def tearDown(self):
        os.environ.pop("ICARUS_INNER", None)
        import manage
        importlib.reload(manage)
        shutil.rmtree(self.d, ignore_errors=True)

    # ---------- 辅助 ----------

    def _args(self, note=""):
        class A(object):
            pass
        a = A()
        a.note = note
        a.id = "t1"
        return a

    def _write(self, path, data):
        with open(path, "wb") as f:
            f.write(data)

    def _read(self, path):
        if not os.path.exists(path):
            return None
        with open(path, "rb") as f:
            return f.read()

    def _ev(self, eid="e1", seq=0, with_seq=True):
        r = {"v": 1, "eid": eid, "rid": "r1", "op": "create",
             "id": "t1", "t": "2026-12-09 00:00"}
        if with_seq:
            r["round_seq"] = seq
        return r

    def _ev_line(self, rec):
        return json.dumps(rec, ensure_ascii=False, sort_keys=True).encode() + b"\n"

    def _rej_line(self, rec):
        return json.dumps(rec, ensure_ascii=False, sort_keys=True).encode() + b"\n"

    def _snapshot(self):
        """记录五个文件的原始字节（不存在记 None）。"""
        return {
            "state": self._read(self.p["state"]),
            "events": self._read(self.p["events"]),
            "rejects": self._read(self.p["rejects"]),
            "pending": self._read(os.path.join(self.inner, "pending.json")),
            "paused": self._read(os.path.join(self.inner, "PAUSED")),
        }

    def _assert_unchanged(self, snap, label=""):
        now = self._snapshot()
        for k in snap:
            self.assertEqual(now[k], snap[k], "%s：%s 被修改了" % (label, k))

    def _run_resume_expect_fail(self, label):
        """跑一次 resume，断言失败且五文件字节不变。"""
        snap = self._snapshot()
        rc = self.manage.cmd_resume(self._args(note=label))
        self.assertEqual(rc, 1, "%s：应返回 1" % label)
        self._assert_unchanged(snap, label)
        return rc

    # ---------- 1-2. rejects 历史轮次 ----------

    def test_init_blocked_by_rejects_higher_seq(self):
        """rejects 有 round_seq=7 的 reject，state 缺失 → 阻止初始化。"""
        self._write(self.p["rejects"],
                    self._rej_line({"rid": "r1", "round_seq": 7,
                                    "kind": "reject", "reason": "x"}))
        self._write(os.path.join(self.inner, "PAUSED"), b"{}")
        self._run_resume_expect_fail("rejects_higher_seq")

    def test_init_blocked_by_reset_record(self):
        """rejects 有 round_seq=3 的 resume_reset → 阻止初始化。"""
        self._write(self.p["rejects"],
                    self._rej_line({"kind": "resume_reset",
                                    "round_seq": 3, "note": "n"}))
        self._run_resume_expect_fail("reset_record")

    # ---------- 3-7. rejects 字段非法 ----------

    def test_rejects_missing_round_seq_stops(self):
        """rejects 记录缺 round_seq → fail-closed。"""
        self._write(self.p["rejects"],
                    self._rej_line({"rid": "r1", "kind": "reject"}))
        self._run_resume_expect_fail("rejects_missing_seq")

    def test_rejects_bool_seq_stops(self):
        """rejects 的 round_seq 是 bool → fail-closed。"""
        self._write(self.p["rejects"],
                    self._rej_line({"rid": "r1", "round_seq": True,
                                    "kind": "reject"}))
        self._run_resume_expect_fail("rejects_bool")

    def test_rejects_float_seq_stops(self):
        """rejects 的 round_seq 是 float → fail-closed。"""
        self._write(self.p["rejects"],
                    self._rej_line({"rid": "r1", "round_seq": 3.5,
                                    "kind": "reject"}))
        self._run_resume_expect_fail("rejects_float")

    def test_rejects_string_seq_stops(self):
        """rejects 的 round_seq 是字符串 → fail-closed（不做 int 转换）。"""
        self._write(self.p["rejects"],
                    self._rej_line({"rid": "r1", "round_seq": "3",
                                    "kind": "reject"}))
        self._run_resume_expect_fail("rejects_string")

    def test_rejects_negative_seq_stops(self):
        """rejects 的 round_seq 是负数 → fail-closed。"""
        self._write(self.p["rejects"],
                    self._rej_line({"rid": "r1", "round_seq": -1,
                                    "kind": "reject"}))
        self._run_resume_expect_fail("rejects_negative")

    # ---------- 8-9. rejects 行级问题 ----------

    def test_rejects_corrupt_line_stops(self):
        """rejects 有坏行 → fail-closed。"""
        self._write(self.p["rejects"], b'{"rid": "r1"\n{bad\n')
        self._run_resume_expect_fail("rejects_corrupt_line")

    def test_rejects_blank_line_ok(self):
        """rejects 只有空行和 round_seq=0 的记录 → 允许初始化。"""
        self._write(self.p["rejects"],
                    b"\n" + self._rej_line({"rid": "r1", "round_seq": 0,
                                            "kind": "reject"}) + b"\n")
        rc = self.manage.cmd_resume(self._args(note="blank_ok"))
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.exists(self.p["state"]))

    # ---------- 10-12. events round_seq ----------

    def test_events_missing_seq_ok(self):
        """events 缺 round_seq 的合法旧记录 → 按 0 处理，允许初始化。"""
        self._write(self.p["events"], self._ev_line(self._ev(with_seq=False)))
        rc = self.manage.cmd_resume(self._args(note="ev_no_seq"))
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.exists(self.p["state"]))

    def test_events_bad_seq_stops(self):
        """events 的 round_seq 是字符串 → fail-closed。"""
        self._write(self.p["events"], self._ev_line(self._ev(seq="abc")))
        self._run_resume_expect_fail("events_string_seq")

    def test_events_bool_seq_stops(self):
        """events 的 round_seq 是 bool → fail-closed。"""
        self._write(self.p["events"], self._ev_line(self._ev(seq=False)))
        self._run_resume_expect_fail("events_bool_seq")

    # ---------- 13-16. pending 各种形态 ----------

    def test_pending_valid_min_blocks(self):
        """pending 是 VALID_MIN → 阻止初始化，pending 字节不变。"""
        pend = {"rid": "r1", "round_seq": 1,
                "prepared": {"rid": "r1", "round_seq": 1, "events": []},
                "done": []}
        self._write(os.path.join(self.inner, "pending.json"),
                    json.dumps(pend).encode())
        self._run_resume_expect_fail("pending_min")

    def test_pending_valid_full_blocks(self):
        """pending 是 VALID_FULL → 阻止初始化。"""
        prep = {"rid": "r1", "round_seq": 2, "attempted_ids": ["t1"],
                "events": [], "probe": None, "self_text": None,
                "log_entry": None, "state_patch": {}}
        pend = {"rid": "r1", "round_seq": 2, "prepared": prep, "done": []}
        self._write(os.path.join(self.inner, "pending.json"),
                    json.dumps(pend).encode())
        self._run_resume_expect_fail("pending_full")

    def test_pending_unknown_structure_blocks(self):
        """pending 键组合异常 → 阻止初始化。"""
        pend = {"rid": "r1", "round_seq": 1,
                "prepared": {"rid": "r1", "weird": 1}, "done": []}
        self._write(os.path.join(self.inner, "pending.json"),
                    json.dumps(pend).encode())
        self._run_resume_expect_fail("pending_unknown")

    def test_pending_corrupt_blocks(self):
        """pending 是坏 JSON → 阻止初始化，字节不变。"""
        self._write(os.path.join(self.inner, "pending.json"), b'{"rid": ')
        self._run_resume_expect_fail("pending_corrupt")

    # ---------- 17. 顶层与内层不一致 ----------

    def test_pending_seq_mismatch_blocks(self):
        """顶层 round_seq=3、prepared.round_seq=5 → 存在即阻止。"""
        pend = {"rid": "r1", "round_seq": 3,
                "prepared": {"rid": "r1", "round_seq": 5, "events": []},
                "done": []}
        self._write(os.path.join(self.inner, "pending.json"),
                    json.dumps(pend).encode())
        self._run_resume_expect_fail("pending_mismatch")

    # ---------- 18-19. 允许初始化的场景 ----------

    def test_init_allowed_all_absent(self):
        """三个文件都不存在 → 允许初始化。"""
        rc = self.manage.cmd_resume(self._args(note="all_absent"))
        self.assertEqual(rc, 0)
        with open(self.p["state"], encoding="utf-8") as f:
            st = json.load(f)
        self.assertEqual(st["consecutive_rejects"], 0)
        self.assertIsNone(st["alert"])

    def test_init_allowed_only_seed_zero(self):
        """events 只有 round_seq=0 的 seed，无 rejects、无 pending → 允许。"""
        self._write(self.p["events"], self._ev_line(self._ev(seq=0)))
        rc = self.manage.cmd_resume(self._args(note="seed_zero"))
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.exists(self.p["state"]))

    # ---------- 20. events 与 rejects 最大值不同 ----------

    def test_init_blocked_rejects_higher_than_events(self):
        """events 最大 2、rejects 最大 5 → 阻止初始化。"""
        self._write(self.p["events"],
                    self._ev_line(self._ev("e1", seq=2)))
        self._write(self.p["rejects"],
                    self._rej_line({"rid": "r1", "round_seq": 5,
                                    "kind": "reject"}))
        self._run_resume_expect_fail("rejects_higher_than_events")

    # ---------- 21. 读取异常 fail-closed ----------

    def test_scan_oserror_fail_closed(self):
        """rejects 读取抛 OSError → fail-closed，不初始化。"""
        self._write(self.p["rejects"], b'{"rid":"r","round_seq":0}\n')
        snap = self._snapshot()

        real_open = open
        def boom(path, *a, **k):
            if str(path) == str(self.p["rejects"]):
                raise OSError(5, "simulated EIO")
            return real_open(path, *a, **k)

        with mock.patch("builtins.open", boom):
            rc = self.manage.cmd_resume(self._args(note="oserror"))
        self.assertEqual(rc, 1)
        self._assert_unchanged(snap, "oserror")


# ============================================================
# P-1 回归：M-3 检查失败时不得修改 events
# ============================================================

class TestP1NoSideEffectOnM3Fail(unittest.TestCase):
    """events 为 TAIL_TRUNCATED 时，M-3 检查失败必须先于任何截断。"""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="bplus-p1-")
        self.inner = os.path.join(self.d, "inner")
        os.makedirs(self.inner)
        os.environ["ICARUS_INNER"] = self.inner
        import manage
        importlib.reload(manage)
        self.manage = manage
        self.p = manage.paths()

    def tearDown(self):
        os.environ.pop("ICARUS_INNER", None)
        import manage
        importlib.reload(manage)
        shutil.rmtree(self.d, ignore_errors=True)

    def _args(self, note=""):
        class A(object):
            pass
        a = A()
        a.note = note
        a.id = "t1"
        return a

    def _write(self, path, data):
        with open(path, "wb") as f:
            f.write(data)

    def _read(self, path):
        if not os.path.exists(path):
            return None
        with open(path, "rb") as f:
            return f.read()

    def _snapshot(self):
        return {
            "state": self._read(self.p["state"]),
            "events": self._read(self.p["events"]),
            "rejects": self._read(self.p["rejects"]),
            "pending": self._read(os.path.join(self.inner, "pending.json")),
            "paused": self._read(os.path.join(self.inner, "PAUSED")),
        }

    def _assert_unchanged(self, snap, label=""):
        now = self._snapshot()
        for k in snap:
            self.assertEqual(now[k], snap[k], "%s：%s 被修改了" % (label, k))

    def _tail_events(self):
        """写一条完整记录 + 一段无换行的残缺尾部，返回原始字节。"""
        full = json.dumps(
            {"v": 1, "eid": "e1", "rid": "r1", "op": "create",
             "id": "t1", "t": "2026-12-09 00:00", "round_seq": 0},
            ensure_ascii=False, sort_keys=True).encode() + b"\n"
        data = full + b'{"v":1,"eid":"e2"'
        self._write(self.p["events"], data)
        return data

    # ---------- 场景 1：rejects 有历史 ----------

    def test_m3_fail_does_not_truncate_events(self):
        """TAIL_TRUNCATED + state 缺失 + rejects 有 round_seq=5 → 零副作用。"""
        self._tail_events()
        self._write(self.p["rejects"],
                    json.dumps({"rid": "r1", "round_seq": 5, "kind": "reject"},
                               ensure_ascii=False,
                               sort_keys=True).encode() + b"\n")
        self._write(os.path.join(self.inner, "PAUSED"), b'{"since":"x"}')

        snap = self._snapshot()
        rc = self.manage.cmd_resume(self._args(note="p1_rejects"))
        self.assertEqual(rc, 1, "应返回 1")
        self._assert_unchanged(snap, "p1_rejects")
        self.assertIsNone(snap["state"], "state 必须仍然不存在")

    # ---------- 场景 2：pending 存在 ----------

    def test_m3_fail_with_pending_does_not_truncate_events(self):
        """TAIL_TRUNCATED + state 缺失 + pending 存在 → 零副作用。"""
        self._tail_events()
        pend = {"rid": "r1", "round_seq": 1,
                "prepared": {"rid": "r1", "round_seq": 1, "events": []},
                "done": []}
        self._write(os.path.join(self.inner, "pending.json"),
                    json.dumps(pend).encode())
        self._write(os.path.join(self.inner, "PAUSED"), b'{"since":"y"}')

        snap = self._snapshot()
        rc = self.manage.cmd_resume(self._args(note="p1_pending"))
        self.assertEqual(rc, 1, "应返回 1")
        self._assert_unchanged(snap, "p1_pending")
        self.assertIsNone(snap["state"], "state 必须仍然不存在")


# ============================================================
# H-1a：目录持久性保障
# ============================================================

class TestH1aDirPersistence(unittest.TestCase):
    """events.append 的首次创建目录 fsync + step_events 的无条件目录同步。

    mock 只用在「目录 fsync 这个接缝」上；文件写入、eid 去重、
    异常传播全部走真实代码路径。
    """

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="bplus-h1a-")
        self.inner = os.path.join(self.d, "inner")
        os.makedirs(self.inner)
        self.p = {
            "events": os.path.join(self.inner, "events.jsonl"),
            "rejects": os.path.join(self.inner, "rejects.jsonl"),
            "state": os.path.join(self.inner, "state.json"),
            "log": os.path.join(self.inner, "log.md"),
            "pending": os.path.join(self.inner, "pending.json"),
        }
        self._orig_crash = commit.CRASH_HOOK
        commit.CRASH_HOOK = None

        # 第 0 批锁凭据适配：run_round/commit 需要 acquire_lock 签发的凭据
        self._lock_token = commit.acquire_lock(
            os.path.join(self.inner, "tick.lock"))
    def tearDown(self):
        # 第 0 批锁凭据适配：先释放锁，再清理临时目录
        if getattr(self, "_lock_token", None) is not None:
            commit.release_lock(self._lock_token)
            self._lock_token = None
        commit.CRASH_HOOK = self._orig_crash
        shutil.rmtree(self.d, ignore_errors=True)

    def _ev(self, eid, tid="t1"):
        return {"v": 1, "eid": eid, "rid": "r1", "op": "create",
                "id": tid, "t": "2026-12-09 00:00", "round_seq": 0}

    def _prepared(self, eids):
        return {"rid": "r1", "round_seq": 0,
                "events": [self._ev(e) for e in eids]}

    # ---------- 1. 首次创建 + 目录 fsync 成功 ----------

    def test_append_creates_and_fsyncs_dir(self):
        """首次 append：文件被创建、内容正确，目录 fsync 真的执行。"""
        real = events.ensure_dir_synced
        calls = []

        def spy(path):
            calls.append(path)
            return real(path)

        with mock.patch("events.ensure_dir_synced", spy):
            events.append(self.p["events"], self._ev("e1"))

        self.assertTrue(os.path.exists(self.p["events"]))
        self.assertEqual(len(calls), 1, "首次创建必须执行一次目录 fsync")
        with open(self.p["events"], "rb") as f:
            self.assertEqual(len(f.read().splitlines()), 1)

    # ---------- 2. 首次创建 + 目录 fsync 失败 → 异常传播 ----------

    def test_append_dir_fsync_failure_propagates(self):
        """目录 fsync 失败必须抛出来，不吞。"""
        def boom(path):
            raise OSError(5, "simulated dir fsync EIO")

        with mock.patch("events.ensure_dir_synced", boom):
            with self.assertRaises(OSError):
                events.append(self.p["events"], self._ev("e1"))

        # 文件内容已经写进去了（这是 append 的既有语义，不回滚）
        self.assertTrue(os.path.exists(self.p["events"]))

    # ---------- 3+4. 重启后全部 eid 已存在，仍然执行目录 fsync ----------

    def test_restart_all_eids_exist_still_fsyncs_dir(self):
        """核心回归：首次创建目录 fsync 失败 → 重启 → 全部跳过 → 仍 fsync 目录。

        磁盘状态构造：先正常写入 e1、e2（模拟「上次内容写完了」），
        再让目录 fsync 失败（模拟「目录项没确认」）。
        """
        prepared = self._prepared(["e1", "e2"])
        for rec in prepared["events"]:
            events.append(self.p["events"], rec)     # 内容已落盘

        # 第一次恢复：eid 全部已存在，末尾目录 fsync 失败
        def boom(path):
            raise OSError(5, "simulated dir fsync EIO")

        with mock.patch("events.ensure_dir_synced", boom):
            with self.assertRaises(OSError):
                commit.step_events(self.p, prepared)
        self.assertTrue(os.path.exists(self.p["events"]))

        # 第二次（重启后）：eid 全部已存在，一条都不写
        calls = []
        real = events.ensure_dir_synced

        def spy(path):
            calls.append(path)
            return real(path)

        with mock.patch("events.ensure_dir_synced", spy):
            n = commit.step_events(self.p, prepared)

        self.assertEqual(n, 0, "全部 eid 已存在，不应写入")
        self.assertEqual(len(calls), 1,
                         "即使一条都没写，也必须执行目录 fsync")

    # ---------- 5. 部分 eid 已存在 ----------

    def test_restart_partial_eids_still_fsyncs_dir(self):
        """部分已存在：补写剩下的，然后 fsync 目录。"""
        events.append(self.p["events"], self._ev("e1"))

        calls = []
        real = events.ensure_dir_synced

        def spy(path):
            calls.append(path)
            return real(path)

        prepared = self._prepared(["e1", "e2"])
        with mock.patch("events.ensure_dir_synced", spy):
            n = commit.step_events(self.p, prepared)

        self.assertEqual(n, 1, "只补写 e2")
        self.assertEqual(len(calls), 1)

        recs, _ = events.read_records(self.p["events"], repair=False)
        self.assertEqual(len(recs), 2)

    # ---------- 6. 没有任何 eid 存在 ----------

    def test_restart_no_eids_still_fsyncs_dir(self):
        """全部新写：写完 fsync 目录。"""
        calls = []
        real = events.ensure_dir_synced

        def spy(path):
            calls.append(path)
            return real(path)

        prepared = self._prepared(["e1", "e2"])
        with mock.patch("events.ensure_dir_synced", spy):
            n = commit.step_events(self.p, prepared)

        self.assertEqual(n, 2)
        # 精确计数：只有第一个 append 触发首次创建（1 次目录 fsync），
        # 第二个 append 文件已存在不再触发；step_events 末尾无条件再确认 1 次。
        self.assertEqual(len(calls), 2, "首次创建 1 次 + 末尾确认 1 次")
        self.assertEqual(calls[-1], self.p["events"])

    # ---------- 7. 目录 fsync 再次失败，pending 保留 ----------

    def test_step_events_dir_fsync_fail_pending_kept(self):
        """step_events 的目录 fsync 失败 → 异常上抛，pending 不被记为 done。"""
        pending_data = b'{"rid": "r1", "round_seq": 0, "prepared": {}, "done": []}'
        with open(self.p["pending"], "wb") as f:
            f.write(pending_data)

        def boom(path):
            raise OSError(5, "simulated dir fsync EIO")

        with mock.patch("events.ensure_dir_synced", boom):
            with self.assertRaises(OSError):
                commit.step_events(self.p, self._prepared(["e1"]))

        with open(self.p["pending"], "rb") as f:
            self.assertEqual(f.read(), pending_data, "pending 必须原样保留")

    # ---------- 8. 失败后后续步骤未执行 ----------

    def test_dir_fsync_fail_stops_commit(self):
        """step_events 目录 fsync 失败 → probe/self/log/attempt/state 都不执行。"""
        def boom(path):
            raise OSError(5, "simulated dir fsync EIO")

        touched = []
        with mock.patch("events.ensure_dir_synced", boom), \
             mock.patch("commit.step_probe", side_effect=lambda *a: touched.append("probe")), \
             mock.patch("commit.step_self", side_effect=lambda *a: touched.append("self")), \
             mock.patch("commit.step_log", side_effect=lambda *a: touched.append("log")), \
             mock.patch("commit.step_attempt", side_effect=lambda *a: touched.append("attempt")), \
             mock.patch("commit.step_state", side_effect=lambda *a: touched.append("state")):
            with self.assertRaises(OSError):
                commit.commit(self.p, self._prepared(["e1"]), lock_token=self._lock_token)

        self.assertEqual(touched, [], "后续五步一步都不该执行")
        self.assertFalse(os.path.exists(self.p["state"]), "state 不该被创建")

    # ---------- 9. 成功后正常完成 ----------

    def test_success_commit_completes(self):
        """目录 fsync 成功 → 六步走完。"""
        done = commit.commit(self.p, self._prepared(["e1"]), lock_token=self._lock_token)
        self.assertEqual(done["events"], 1)
        self.assertIn("state", done)
        self.assertTrue(os.path.exists(self.p["state"]))

    # ---------- 10. 多次重试不产生重复 eid ----------

    def test_retry_no_duplicate_eid(self):
        """重复跑 step_events 不产生重复 eid。"""
        prepared = self._prepared(["e1", "e2"])
        commit.step_events(self.p, prepared)
        commit.step_events(self.p, prepared)
        commit.step_events(self.p, prepared)

        recs, _ = events.read_records(self.p["events"], repair=False)
        eids = [r.get("eid") for r in recs]
        self.assertEqual(eids, ["e1", "e2"], "不得重复")


# ============================================================
# H-1a-R1/R2/R3：管理命令重试补做目录 fsync + 首次创建短写
# ============================================================

class TestH1aManageRetry(unittest.TestCase):
    """cmd_promote / cmd_resume 首次创建目录 fsync 失败后，重试必须补做。"""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="bplus-h1ar-")
        self.inner = os.path.join(self.d, "inner")
        os.makedirs(self.inner)
        os.environ["ICARUS_INNER"] = self.inner
        import manage
        importlib.reload(manage)
        self.manage = manage
        self.p = manage.paths()

    def tearDown(self):
        os.environ.pop("ICARUS_INNER", None)
        import manage
        importlib.reload(manage)
        shutil.rmtree(self.d, ignore_errors=True)

    def _promote_args(self, tid="t1"):
        class A(object):
            pass
        a = A()
        a.id = tid
        a.note = ""
        return a

    def _resume_args(self, note=""):
        class A(object):
            pass
        a = A()
        a.note = note
        return a

    def _read(self, path):
        if not os.path.exists(path):
            return None
        with open(path, "rb") as f:
            return f.read()

    # ---------- R2：cmd_promote ----------

    def test_promote_retry_after_dir_fsync_fail_still_syncs(self):
        """promote 首次创建目录 fsync 失败 → 重试时文件已存在，仍 fsync 目录。"""
        def boom(path):
            raise OSError(5, "simulated dir fsync EIO")

        # 第一次：文件建好、内容写入、目录 fsync 失败
        with mock.patch("events.ensure_dir_synced", boom):
            with self.assertRaises(OSError):
                self.manage.cmd_promote(self._promote_args("t1"))
        self.assertTrue(os.path.exists(self.p["events"]),
                        "内容已写入（append 的既有语义，不回滚）")

        # 第二次：文件已存在，append 走 FileExistsError 分支，
        # 但 cmd_promote 末尾的无条件 fsync 必须执行
        calls = []
        real = events.ensure_dir_synced

        def spy(path):
            calls.append(path)
            return real(path)

        with mock.patch("events.ensure_dir_synced", spy):
            rc = self.manage.cmd_promote(self._promote_args("t1"))

        self.assertIsNone(rc, "成功路径隐式返回 None")
        self.assertEqual(len(calls), 1,
                         "重试必须补做一次目录 fsync")

    def test_promote_dir_fsync_fail_does_not_report_success(self):
        """目录 fsync 失败时不能报成功。"""
        def boom(path):
            raise OSError(5, "simulated dir fsync EIO")

        buf = io.StringIO()
        old = sys.stdout
        sys.stdout = buf
        try:
            with mock.patch("events.ensure_dir_synced", boom):
                with self.assertRaises(OSError):
                    self.manage.cmd_promote(self._promote_args("t1"))
        finally:
            sys.stdout = old
        self.assertNotIn("已 promote", buf.getvalue())

    # ---------- R1：cmd_resume ----------

    def test_resume_retry_after_dir_fsync_fail_still_syncs(self):
        """resume 首次创建目录 fsync 失败 → 重试时仍 fsync 目录。

        同时记录第一次失败后的 PAUSED / state / events 实际状态。
        """
        paused_path = os.path.join(self.inner, "PAUSED")
        with open(paused_path, "wb") as f:
            f.write(b'{"since":"x"}')

        def boom(path):
            raise OSError(5, "simulated dir fsync EIO")

        with mock.patch("events.ensure_dir_synced", boom):
            with self.assertRaises(OSError):
                self.manage.cmd_resume(self._resume_args(note="first"))

        # ---- 第一次失败后的实际状态（这是已知的半完成状态）----
        self.assertFalse(os.path.exists(paused_path),
                         "PAUSED 已被删除（第 2 步，早于 state 写入）")
        # BATCH-1 之后 state 写入自带目录 fsync，失败点从 events 提前到 state：
        # state 已 replace 成功，但 events.append 一个都没执行。
        self.assertIsNotNone(self._read(self.p["state"]),
                             "state 已 replace 成功")
        self.assertIsNone(self._read(self.p["events"]),
                          "events 尚未创建（目录 fsync 在 append 之前就失败了）")

        # ---- 第二次重试：仍必须 fsync 目录 ----
        calls = []
        real = events.ensure_dir_synced

        def spy(path):
            calls.append(path)
            return real(path)

        with mock.patch("events.ensure_dir_synced", spy):
            rc = self.manage.cmd_resume(self._resume_args(note="second"))

        self.assertEqual(rc, 0, "第二次应成功")
        # 第二次执行共五处目录 fsync：
        #   1) cmd_resume 手写原子写的 state 目录确认（BATCH-1 新增）
        #   2) events.append 首次创建文件时 events.py 内部的目录确认
        #      （第一次失败停在 state，events 一个都没写，所以这次是首建）
        #   3) cmd_resume :388 的 events 目录确认
        #   4) append_reset 入口
        #   5) append_reset 写后
        self.assertEqual(len(calls), 5,
                         "重试必须补做目录 fsync（state + events首建 + events + reset×2）")
        self.assertFalse(os.path.exists(paused_path))

    def test_resume_dir_fsync_fail_does_not_report_success(self):
        """目录 fsync 失败时 resume 不能返回 0。"""
        def boom(path):
            raise OSError(5, "simulated dir fsync EIO")

        buf = io.StringIO()
        old_out, old_err = sys.stdout, sys.stderr
        sys.stdout, sys.stderr = buf, buf
        try:
            with mock.patch("events.ensure_dir_synced", boom):
                with self.assertRaises(OSError):
                    self.manage.cmd_resume(self._resume_args(note="x"))
        finally:
            sys.stdout, sys.stderr = old_out, old_err


class TestH1aFirstCreateShortWrite(unittest.TestCase):
    """首次创建路径 + 短写：O_EXCL|O_APPEND 下不能覆盖或重复。"""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="bplus-h1asw-")
        self.path = os.path.join(self.d, "events.jsonl")

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_first_create_short_write_appends(self):
        """首次创建时 os.write 短写，第二次写必须追加而非覆盖开头。"""
        real_write = os.write
        state = {"n": 0}

        def half_write(fd, data):
            state["n"] += 1
            if state["n"] == 1:
                # 只写一半，模拟短写
                n = max(1, len(data) // 2)
                return real_write(fd, data[:n])
            return real_write(fd, data)

        rec = {"v": 1, "eid": "e1", "rid": "r1", "op": "create",
               "id": "t1", "t": "2026-12-09 00:00", "round_seq": 0}
        with mock.patch("os.write", half_write):
            events.append(self.path, rec)

        self.assertGreaterEqual(state["n"], 2, "应发生至少一次短写重试")
        with open(self.path, "rb") as f:
            raw = f.read()

        # 内容完整、只一条、以换行结尾、能解析
        self.assertTrue(raw.endswith(b"\n"))
        lines = raw.splitlines()
        self.assertEqual(len(lines), 1, "短写后不得产生重复行")
        parsed = json.loads(lines[0].decode("utf-8"))
        self.assertEqual(parsed["eid"], "e1")
        self.assertEqual(parsed["op"], "create")


# ============================================================
# H-1a-R5/R6/R7：rejects 双次目录 fsync + commit 末尾目录确认
# ============================================================

class TestH1aRejectsDirSync(unittest.TestCase):
    """append_reject / append_reset 入口与写后各一次目录 fsync。

    关键时序：入口 fsync 成功 → 写文件 → 写后 fsync 抛 OSError → 重试。
    不允许用「入口就抛」冒充这个场景。
    """

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="bplus-h1ar5-")
        self.inner = os.path.join(self.d, "inner")
        os.makedirs(self.inner)
        self.p = {
            "events": os.path.join(self.inner, "thoughts.events.jsonl"),
            "rejects": os.path.join(self.inner, "rejects.jsonl"),
            "state": os.path.join(self.inner, "state.json"),
            "log": os.path.join(self.inner, "log.md"),
            "probe": os.path.join(self.inner, "probe.jsonl"),
            "self": os.path.join(self.inner, "self.md"),
            "pending": os.path.join(self.inner, "pending.json"),
        }

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def _lines(self, path):
        with open(path, "rb") as f:
            return f.read().splitlines()

    def _second_call_boom(self, seq):
        """第 2 次调用抛 OSError（入口成功、写后失败）。"""
        real = events.ensure_dir_synced

        def fn(path):
            seq.append(path)
            if len(seq) == 2:
                raise OSError(5, "simulated dir fsync EIO after write")
            return real(path)
        return fn

    # ---------- R5-a：append_reject ----------

    def test_append_reject_write_then_fsync_fail_retry_still_syncs(self):
        seq = []

        # 调用 1：入口 fsync 成功 → 写文件 → 写后 fsync 抛
        with mock.patch("events.ensure_dir_synced", self._second_call_boom(seq)):
            with self.assertRaises(OSError):
                commit.append_reject(self.p, "r1", 0, "violation-x")

        self.assertEqual(len(seq), 2, "入口 1 次 + 写后 1 次")
        self.assertEqual(seq[0], self.p["rejects"])
        self.assertEqual(seq[1], self.p["rejects"])

        # 第 5 步：文件确实存在、内容完整
        self.assertTrue(os.path.exists(self.p["rejects"]))
        lines = self._lines(self.p["rejects"])
        self.assertEqual(len(lines), 1)
        rec = json.loads(lines[0].decode("utf-8"))
        self.assertEqual(rec["rid"], "r1")
        self.assertEqual(rec["kind"], "reject")
        self.assertEqual(rec["reason"], "violation-x")

        # 调用 2：入口 fsync 成功 → rid 已存在 → 幂等 return 0，
        # 但入口那次目录 fsync 必须已经执行
        with mock.patch("events.ensure_dir_synced",
                        self._spy(seq)):
            rc = commit.append_reject(self.p, "r1", 0, "violation-x")

        self.assertEqual(rc, 0, "同一 rid 只写一次")
        self.assertEqual(len(seq), 3, "重试必须再执行一次目录 fsync")
        self.assertEqual(seq[2], self.p["rejects"])
        self.assertEqual(len(self._lines(self.p["rejects"])), 1,
                         "幂等返回不得重复写记录")

    def _spy(self, seq):
        real = events.ensure_dir_synced

        def fn(path):
            seq.append(path)
            return real(path)
        return fn

    # ---------- R5-b：append_reset ----------

    def test_append_reset_write_then_fsync_fail_retry_still_syncs(self):
        seq = []

        with mock.patch("events.ensure_dir_synced", self._second_call_boom(seq)):
            with self.assertRaises(OSError):
                commit.append_reset(self.p, 3, "note-a")

        self.assertEqual(len(seq), 2)
        self.assertTrue(os.path.exists(self.p["rejects"]))
        lines = self._lines(self.p["rejects"])
        self.assertEqual(len(lines), 1)
        rec = json.loads(lines[0].decode("utf-8"))
        self.assertEqual(rec["kind"], "resume_reset")
        self.assertEqual(rec["round_seq"], 3)
        self.assertEqual(rec["note"], "note-a")

        # 重试：append_reset 没有幂等判据，会再写一条；入口与写后各 fsync 一次
        with mock.patch("events.ensure_dir_synced", self._spy(seq)):
            rec2 = commit.append_reset(self.p, 3, "note-a")

        self.assertEqual(len(seq), 4, "重试：入口 1 次 + 写后 1 次")
        self.assertEqual(rec2["kind"], "resume_reset")

    def test_append_reset_retry_duplicates_record_documented(self):
        """记录幂等性边界：append_reset 重试会重复写一条 resume_reset。

        这是既有语义（本批不改）。测试把它固化下来，避免以后误以为它幂等。
        """
        commit.append_reset(self.p, 7, "x")
        commit.append_reset(self.p, 7, "x")

        lines = self._lines(self.p["rejects"])
        self.assertEqual(len(lines), 2, "append_reset 不幂等，重试会重复")
        kinds = [json.loads(l.decode("utf-8"))["kind"] for l in lines]
        self.assertEqual(kinds, ["resume_reset", "resume_reset"])

    def test_append_reset_dir_fsync_fail_propagates(self):
        """入口目录 fsync 失败：异常上抛，且尚未写入任何 reset 记录。

        入口 fsync 位于 `with open(path, "a")` 之前，所以失败时文件不该存在。
        """
        def boom(path):
            raise OSError(5, "simulated dir fsync EIO at entry")

        with mock.patch("events.ensure_dir_synced", boom):
            with self.assertRaises(OSError):
                commit.append_reset(self.p, 1, "y")

        self.assertFalse(os.path.exists(self.p["rejects"]),
                         "入口 fsync 失败时不得创建 rejects.jsonl")
        # 再确认一遍：没有任何 reset 记录落盘
        if os.path.exists(self.p["rejects"]):
            self.assertEqual(self._lines(self.p["rejects"]), [],
                             "不得写入 reset 记录")


class TestH1aCommitTailDirSync(unittest.TestCase):
    """commit() 六步之后、返回之前的目录确认。"""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="bplus-h1ar6-")
        self.inner = os.path.join(self.d, "inner")
        os.makedirs(self.inner)
        self.p = {
            "events": os.path.join(self.inner, "thoughts.events.jsonl"),
            "rejects": os.path.join(self.inner, "rejects.jsonl"),
            "state": os.path.join(self.inner, "state.json"),
            "log": os.path.join(self.inner, "log.md"),
            "probe": os.path.join(self.inner, "probe.jsonl"),
            "self": os.path.join(self.inner, "self.md"),
            "pending": os.path.join(self.inner, "pending.json"),
        }
        self._orig_crash = commit.CRASH_HOOK
        commit.CRASH_HOOK = None

        # 第 0 批锁凭据适配：run_round/commit 需要 acquire_lock 签发的凭据
        self._lock_token = commit.acquire_lock(
            os.path.join(self.inner, "tick.lock"))
    def tearDown(self):
        # 第 0 批锁凭据适配：先释放锁，再清理临时目录
        if getattr(self, "_lock_token", None) is not None:
            commit.release_lock(self._lock_token)
            self._lock_token = None
        commit.CRASH_HOOK = self._orig_crash
        shutil.rmtree(self.d, ignore_errors=True)

    def _prepared(self):
        return {
            "rid": "r1", "round_seq": 0,
            "events": [{"v": 1, "eid": "e1", "rid": "r1", "op": "create",
                        "id": "t1", "t": "2026-12-09 00:00", "round_seq": 0}],
            "probe": {"rid": "r1", "note": "p"},
            "log_entry": "\n## x · rid:r1\n\n- create t1\n",
        }

    def _wrap_step(self, name, timeline):
        fn = getattr(commit, name)

        def f(*a, **k):
            timeline.append(("step", name))
            return fn(*a, **k)
        return f

    def test_commit_tail_fsync_sequence(self):
        """确认完整调用序列：六步按序完成，末尾再来一次目录 fsync。"""
        timeline = []
        real = events.ensure_dir_synced

        def spy(path):
            timeline.append(("sync", path))
            return real(path)

        with mock.patch("events.ensure_dir_synced", spy), \
             mock.patch("commit.step_events", self._wrap_step("step_events", timeline)), \
             mock.patch("commit.step_probe", self._wrap_step("step_probe", timeline)), \
             mock.patch("commit.step_self", self._wrap_step("step_self", timeline)), \
             mock.patch("commit.step_log", self._wrap_step("step_log", timeline)), \
             mock.patch("commit.step_attempt", self._wrap_step("step_attempt", timeline)), \
             mock.patch("commit.step_state", self._wrap_step("step_state", timeline)):
            done = commit.commit(self.p, self._prepared(), lock_token=self._lock_token)

        steps = [n for (k, n) in timeline if k == "step"]
        self.assertEqual(steps, ["step_events", "step_probe", "step_self",
                                 "step_log", "step_attempt", "step_state"],
                         "六步顺序不得改变")

        syncs = [p for (k, p) in timeline if k == "sync"]
        self.assertGreaterEqual(len(syncs), 1)
        # BATCH-1 之后 _atomic_write 会传各自文件路径，这里只要求同属 INNER 目录
        inner_abs = os.path.dirname(os.path.abspath(self.p["events"]))
        self.assertTrue(
            all(os.path.dirname(os.path.abspath(x)) == inner_abs for x in syncs),
            "所有目录 fsync 都落在同一个 INNER 目录")
        # 最后一次调用必须发生在 step_state 之后（即 commit 末尾那次）
        last_step_pos = max(i for i, (k, _) in enumerate(timeline) if k == "step")
        last_sync_pos = max(i for i, (k, _) in enumerate(timeline) if k == "sync")
        self.assertGreater(last_sync_pos, last_step_pos,
                           "末尾目录 fsync 必须在六步全部完成之后")

        self.assertEqual(done["events"], 1)
        self.assertTrue(os.path.exists(self.p["state"]))

    def test_commit_tail_fsync_failure_propagates_and_keeps_pending(self):
        """末尾 fsync 失败：异常上抛，pending 不被删（commit 本身不碰 pending）。"""
        pending_data = b'{"rid": "r1", "round_seq": 0, "prepared": {}, "done": []}'
        with open(self.p["pending"], "wb") as f:
            f.write(pending_data)

        n = {"c": 0}
        real = events.ensure_dir_synced

        def spy(path):
            n["c"] += 1
            # 让最后一次（commit 末尾）失败：先数出总次数再决定
            return real(path)

        def boom_on_last(path):
            n["c"] += 1
            raise OSError(5, "simulated tail dir fsync EIO")

        # 只让 commit 末尾那次失败：先记录正常调用次数
        with mock.patch("events.ensure_dir_synced", spy):
            commit.commit(self.p, self._prepared(), lock_token=self._lock_token)
        total = n["c"]
        self.assertGreaterEqual(total, 2, "step_events 内 + 末尾至少两次")

        # 重来一次，让第 total 次失败
        shutil.rmtree(self.d, ignore_errors=True)
        os.makedirs(self.inner)
        with open(self.p["pending"], "wb") as f:
            f.write(pending_data)

        n2 = {"c": 0}
        def fail_at_last(path):
            n2["c"] += 1
            if n2["c"] == total:
                raise OSError(5, "simulated tail dir fsync EIO")
            return real(path)

        with mock.patch("events.ensure_dir_synced", fail_at_last):
            with self.assertRaises(OSError):
                commit.commit(self.p, self._prepared(), lock_token=self._lock_token)

        with open(self.p["pending"], "rb") as f:
            self.assertEqual(f.read(), pending_data, "pending 必须原样保留")

    def test_midstep_failure_skips_tail_fsync(self):
        """中途步骤失败：末尾 fsync 不执行，异常上抛。"""
        timeline = []
        real = events.ensure_dir_synced

        def spy(path):
            timeline.append(path)
            return real(path)

        def boom_log(*a, **k):
            raise OSError(28, "simulated step_log ENOSPC")

        with mock.patch("events.ensure_dir_synced", spy), \
             mock.patch("commit.step_log", boom_log):
            with self.assertRaises(OSError):
                commit.commit(self.p, self._prepared(), lock_token=self._lock_token)

        # 只有 step_events 内部那两次（append 首建 + step_events 末尾）
        self.assertEqual(len(timeline), 2,
                         "step_log 失败后不得再执行 commit 末尾的目录 fsync")

    def test_valid_min_branch_reject_syncs_dir(self):
        """tick 的 PENDING_VALID_MIN 恢复分支不经过 commit()，靠 append_reject 自包含。"""
        os.environ["ICARUS_INNER"] = self.inner
        import tick
        importlib.reload(tick)
        try:
            rid = "r-min-1"
            pending = {"rid": rid, "round_seq": 0,
                       "prepared": {"rid": rid, "round_seq": 0, "events": []},
                       "done": []}
            with open(os.path.join(self.inner, "pending.json"), "w",
                      encoding="utf-8") as f:
                json.dump(pending, f)
            with open(os.path.join(self.inner, "state.json"), "w",
                      encoding="utf-8") as f:
                json.dump({"round_seq": 0, "consecutive_rejects": 0}, f)

            timeline = []
            real = events.ensure_dir_synced

            def spy(path):
                timeline.append(path)
                return real(path)

            cfg = tick.scheduler.load_config(
                os.path.join(tick.ROOT, "config.json"))
            with mock.patch("events.ensure_dir_synced", spy):
                # VALID_MIN 分支在调用模型之前就返回，model_fn 不会被使用
                out = tick.run_round(cfg, lambda *a, **k: None, lock_token=self._lock_token)

            self.assertIsInstance(out, dict)
            self.assertIn("aborted_before_model", out, "应走 VALID_MIN 分支")
            self.assertGreaterEqual(len(timeline), 1,
                                    "VALID_MIN 分支必须触发 rejects 的目录 fsync")
            self.assertIn(os.path.join(self.inner, "rejects.jsonl"), timeline,
                          "确认的是 rejects.jsonl 所在目录")
        finally:
            os.environ.pop("ICARUS_INNER", None)
            import importlib as _il
            _il.reload(tick) if tick else None


# ============================================================
# H-1a R12/R13：VALID_FULL 恢复链 + state_patch 绝对值契约
# ============================================================

class TestH1aR12FullRecoveryChain(unittest.TestCase):
    """真实经过 tick.run_round 的 VALID_FULL 恢复链。

    第一次：六步全部完成，commit() 末尾目录 fsync 抛 OSError。
    第二次：恢复重跑六步，末尾 fsync 成功，pending 被删。
    mock 只注入末尾 fsync 故障，不替换任何提交步骤。
    """

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="bplus-r12-")
        self.inner = os.path.join(self.d, "inner")
        os.makedirs(self.inner)
        os.environ["ICARUS_INNER"] = self.inner
        import tick
        importlib.reload(tick)
        self.tick = tick
        self.p = tick.paths()
        self.p["pending"] = os.path.join(self.inner, "pending.json")
        self._orig_crash = commit.CRASH_HOOK
        commit.CRASH_HOOK = None
        self.rid = "r-recover-1"
        self.seq = 3

        # 第 0 批锁凭据适配：run_round/commit 需要 acquire_lock 签发的凭据
        self._lock_token = commit.acquire_lock(
            os.path.join(self.inner, "tick.lock"))
    def tearDown(self):
        # 第 0 批锁凭据适配：先释放锁，再清理临时目录
        if getattr(self, "_lock_token", None) is not None:
            commit.release_lock(self._lock_token)
            self._lock_token = None
        commit.CRASH_HOOK = self._orig_crash
        os.environ.pop("ICARUS_INNER", None)
        import tick
        importlib.reload(tick)
        shutil.rmtree(self.d, ignore_errors=True)

    def _ev(self, op, tid, extra=None):
        rec = {"v": 1, "eid": "e-%s-%s" % (op, tid), "rid": self.rid,
               "op": op, "id": tid, "t": "2026-12-09 00:00",
               "round_seq": self.seq}
        if extra:
            rec.update(extra)
        return rec

    def _write_pending(self):
        prepared = {
            "rid": self.rid, "round_seq": self.seq,
            "attempted_ids": ["t1"],
            "events": [self._ev("create", "t1", {"text": "任务一"})],
            "probe": {"rid": self.rid, "round_seq": self.seq, "note": "probe-x"},
            "self_text": "self-content-x",
            "log_entry": "\n## 第 %d 轮 · rid:%s\n\n- create t1\n" % (self.seq, self.rid),
            # 绝对值快照：rounds 构造时已算成 1，不是「+1 操作」
            "state_patch": {"round_seq": self.seq, "rounds": 1},
        }
        pending = {"rid": self.rid, "round_seq": self.seq,
                   "prepared": prepared, "done": []}
        with open(self.p["pending"], "w", encoding="utf-8") as f:
            json.dump(pending, f, ensure_ascii=False, sort_keys=True)
        with open(self.p["state"], "w", encoding="utf-8") as f:
            json.dump({"round_seq": self.seq - 1, "rounds": 0,
                       "consecutive_rejects": 0}, f)
        with open(self.p["pending"], "rb") as f:
            return f.read()

    def _lines(self, path):
        if not os.path.exists(path):
            return []
        with open(path, "rb") as f:
            return f.read().splitlines()

    def _state(self):
        with open(self.p["state"], encoding="utf-8") as f:
            return json.load(f)

    def _cfg(self):
        return self.tick.scheduler.load_config(
            os.path.join(self.tick.ROOT, "config.json"))

    def test_valid_full_recovery_chain_tail_fsync_failure(self):
        pending_before = self._write_pending()
        calls = []
        real = events.ensure_dir_synced      # patch 之前取真函数，避免自递归
        ev_abs = os.path.abspath(self.p["events"])
        ev_n = {"n": 0}

        def fail_on_last(path):
            """只在 commit() 末尾那次（events 路径第 3 次）抛错。

            BATCH-1 之后 _atomic_write 也会各自调一次目录 fsync，
            所以不能按总次数计数；按 events 路径计数：首建 → step_events
            末尾 → commit 末尾。
            """
            calls.append(path)
            if os.path.abspath(path) == ev_abs:
                ev_n["n"] += 1
                if ev_n["n"] == 3:
                    raise OSError(5, "simulated tail dir fsync EIO")
            return real(path)

        # ---- 第一次：六步全完成，末尾 fsync 抛错 ----
        with mock.patch("events.ensure_dir_synced", fail_on_last):
            with self.assertRaises(OSError):
                self.tick.run_round(self._cfg(), lambda *a, **k: None, lock_token=self._lock_token)

        self.assertEqual(ev_n["n"], 3,
                         "events 首建 1 次 + step_events 末尾 1 次 + commit 末尾 1 次")

        # 断言 4：pending 仍在，字节与执行前一致
        self.assertTrue(os.path.exists(self.p["pending"]))
        with open(self.p["pending"], "rb") as f:
            self.assertEqual(f.read(), pending_before, "pending 必须逐字节不变")

        # 断言 5：state 已更新、其余步骤已落盘
        st = self._state()
        self.assertEqual(st["round_seq"], self.seq)
        self.assertEqual(st["rounds"], 1)
        evs = self._lines(self.p["events"])
        self.assertEqual(len(evs), 2, "create + attempt")
        ops = [json.loads(l.decode("utf-8"))["op"] for l in evs]
        self.assertEqual(sorted(ops), ["attempt", "create"])
        self.assertEqual(len(self._lines(self.p["probe"])), 1)
        # log_entry 自身带空行，按行数断言不稳；改数 rid 标记出现次数
        log_bytes = b"".join(self._lines(self.p["log"]))
        self.assertEqual(log_bytes.count(b"rid:" + self.rid.encode()), 1)
        self.assertTrue(os.path.exists(self.p["self"]))

        # ---- 第二次：恢复，末尾 fsync 成功 ----
        ok_calls = []
        real2 = events.ensure_dir_synced   # 同样在 patch 之前取

        def spy(path):
            ok_calls.append(path)
            return real2(path)

        with mock.patch("events.ensure_dir_synced", spy):
            out = self.tick.run_round(self._cfg(), lambda *a, **k: None, lock_token=self._lock_token)

        self.assertIsInstance(out, dict)
        self.assertEqual(out.get("recovered"), self.rid, "走 VALID_FULL 恢复")

        # 断言 7：pending 被删
        self.assertFalse(os.path.exists(self.p["pending"]), "pending 应被删除")

        # 断言 8：没有重复写入
        self.assertEqual(len(self._lines(self.p["events"])), 2,
                         "events 不得重复（create + attempt 各一条）")
        self.assertEqual(len(self._lines(self.p["probe"])), 1,
                         "probe 不得重复")
        log_bytes2 = b"".join(self._lines(self.p["log"]))
        self.assertEqual(log_bytes2.count(b"rid:" + self.rid.encode()), 1,
                         "log 不得重复")
        attempts = [json.loads(l.decode("utf-8"))
                    for l in self._lines(self.p["events"])
                    if json.loads(l.decode("utf-8"))["op"] == "attempt"]
        self.assertEqual(len(attempts), 1, "attempt 不得重复")

        # 断言 9：rounds / round_seq 没有重复增加
        st2 = self._state()
        self.assertEqual(st2["round_seq"], self.seq)
        self.assertEqual(st2["rounds"], 1, "绝对值 patch 重放不得累加")
        self.assertGreaterEqual(len(ok_calls), 1,
                                "第二次执行必须执行目录 fsync")


class TestH1aR13StatePatchAbsolute(unittest.TestCase):
    """state_patch 绝对值契约：同一 patch 重放必须幂等。"""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="bplus-r13-")
        self.p = {
            "events": os.path.join(self.d, "thoughts.events.jsonl"),
            "state": os.path.join(self.d, "state.json"),
            "rejects": os.path.join(self.d, "rejects.jsonl"),
        }
        with open(self.p["state"], "w", encoding="utf-8") as f:
            json.dump({"round_seq": 4, "rounds": 7, "consecutive_rejects": 2}, f)

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def _state(self):
        with open(self.p["state"], encoding="utf-8") as f:
            return json.load(f)

    def test_same_patch_replayed_twice_is_idempotent(self):
        prepared = {"rid": "r1", "round_seq": 5,
                    "state_patch": {"round_seq": 5, "rounds": 8}}

        commit.step_state(self.p, prepared)
        first = self._state()
        self.assertEqual(first["rounds"], 8)
        self.assertEqual(first["round_seq"], 5)

        commit.step_state(self.p, prepared)
        second = self._state()

        self.assertEqual(second, first, "同一绝对值 patch 重放后 state 必须完全一致")
        self.assertEqual(second["rounds"], 8, "rounds 不得重复增加")
        self.assertEqual(second["consecutive_rejects"], 2,
                         "未涉及的键不得被改写")

    def test_patch_is_absolute_not_incremental(self):
        """证明 patch 是赋值语义：重复写同一个值不会累加。"""
        # BATCH-7：state_patch 非空时必须是精确两键 dict 且 round_seq 与顶层相等，
        # 所以这里补上 round_seq。本测试验的是「赋值不累加」，与 round_seq 无关。
        prepared = {"rid": "r1", "round_seq": 5,
                    "state_patch": {"round_seq": 5, "rounds": 3}}
        for _ in range(3):
            commit.step_state(self.p, prepared)
        self.assertEqual(self._state()["rounds"], 3,
                         "写三次同一个绝对值，结果仍是 3")


# ============================================================
# H-1b / BATCH-1：三处原子写入补 replace 后目录 fsync
# ============================================================

class TestH1bBatch1AtomicDirSync(unittest.TestCase):
    """_atomic_write / atomic_json / cmd_resume 手写版 的目录项确认。

    只验证「调用发生、顺序正确、失败传播」，不验证掉电语义——
    fsync(dirfd) 是否真让目录项落盘，普通测试无法证明。
    """

    _safe_dirs = []

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="bplus-b1-")
        self.inner = os.path.join(self.d, "inner")
        os.makedirs(self.inner)
        os.environ["ICARUS_INNER"] = self.inner
        import tick
        import manage
        importlib.reload(tick)
        importlib.reload(manage)
        self.tick = tick
        self.manage = manage
        self.p = tick.paths()
        self.p["pending"] = os.path.join(self.inner, "pending.json")

        # 第 0 批锁凭据适配：run_round/commit 需要 acquire_lock 签发的凭据
        self._lock_token = commit.acquire_lock(
            os.path.join(self.inner, "tick.lock"))
    def tearDown(self):
        # 第 0 批锁凭据适配：先释放锁，再清理临时目录
        if getattr(self, "_lock_token", None) is not None:
            commit.release_lock(self._lock_token)
            self._lock_token = None
        # 关键顺序：先把 ICARUS_INNER 指向一个**不会被删**的安全目录再 reload，
        # 禁止 reload 后 tick.INNER 指回生产 inner/。
        safe = tempfile.mkdtemp(prefix="bplus-b1-safe-")
        os.environ["ICARUS_INNER"] = safe
        self._safe_dirs.append(safe)
        import tick
        import manage
        importlib.reload(tick)
        importlib.reload(manage)
        shutil.rmtree(self.d, ignore_errors=True)

    @classmethod
    def tearDownClass(cls):
        for s in cls._safe_dirs:
            shutil.rmtree(s, ignore_errors=True)
        cls._safe_dirs = []

    def _read(self, path):
        with open(path, "rb") as f:
            return f.read()

    # ---------- 1. commit._atomic_write ----------

    def test_atomic_write_normal_syncs_parent(self):
        target = self.p["state"]
        seen = []
        real = events.ensure_dir_synced

        def spy(path):
            seen.append(path)
            return real(path)

        with mock.patch("events.ensure_dir_synced", spy):
            commit._atomic_write(target, "hello-b1")

        self.assertEqual(seen, [target], "replace 后必须对目标路径调一次目录确认")
        self.assertEqual(os.path.dirname(os.path.abspath(target)), self.inner)
        self.assertEqual(self._read(target), b"hello-b1")
        self.assertFalse(os.path.exists(target + ".tmp"),
                         "tmp 已被 replace 消耗，不得残留")

    def test_atomic_write_dir_sync_fail_propagates(self):
        target = self.p["state"]
        commit._atomic_write(target, "old")
        seen = []

        def boom(path):
            seen.append(path)
            raise OSError(5, "simulated dir fsync EIO")

        with mock.patch("events.ensure_dir_synced", boom):
            with self.assertRaises(OSError):
                commit._atomic_write(target, "new-b1")

        self.assertEqual(seen, [target], "失败时也必须已经拿到目标路径")
        self.assertEqual(self._read(target), b"new-b1",
                         "replace 已成功，正式文件必须是新内容")
        self.assertFalse(os.path.exists(target + ".tmp"),
                         "tmp 已被 replace 消耗")

    # ---------- 2. tick.atomic_json ----------

    def test_atomic_json_normal_syncs_parent(self):
        target = self.p["state"]
        seen = []
        real = events.ensure_dir_synced

        def spy(path):
            seen.append(path)
            return real(path)

        with mock.patch("events.ensure_dir_synced", spy):
            self.tick.atomic_json(target, {"a": 1})

        self.assertEqual(seen, [target])
        self.assertEqual(json.loads(self._read(target)), {"a": 1})
        self.assertFalse(os.path.exists(target + ".tmp"))

    def test_atomic_json_dir_sync_fail_propagates(self):
        target = self.p["state"]
        self.tick.atomic_json(target, {"a": 0})

        def boom(path):
            raise OSError(5, "simulated dir fsync EIO")

        with mock.patch("events.ensure_dir_synced", boom):
            with self.assertRaises(OSError):
                self.tick.atomic_json(target, {"a": 2})

        self.assertEqual(json.loads(self._read(target)), {"a": 2},
                         "replace 已成功，正式文件是新内容")
        self.assertFalse(os.path.exists(target + ".tmp"))

    # ---------- 3. step_state 内部的 _atomic_write 失败 → pending 保留 ----------

    def test_step_state_dir_sync_fail_keeps_pending(self):
        """真跑 tick.run_round 的 VALID_FULL 恢复：state 目录确认失败时 pending 不删。"""
        rid = "r-b1-1"
        prepared = {
            "rid": rid, "round_seq": 2, "attempted_ids": ["t1"],
            "events": [{"v": 1, "eid": "e-b1-create", "rid": rid,
                        "op": "create", "id": "t1", "t": "2026-12-09 00:00",
                        "round_seq": 2, "text": "t"}],
            "probe": {"rid": rid, "round_seq": 2, "note": "p"},
            "self_text": "self-b1",
            "log_entry": "\n## x · rid:%s\n\n- create t1\n" % rid,
            "state_patch": {"round_seq": 2, "rounds": 1},
        }
        with open(self.p["pending"], "w", encoding="utf-8") as f:
            json.dump({"rid": rid, "round_seq": 2, "prepared": prepared,
                       "done": []}, f)
        with open(self.p["state"], "w", encoding="utf-8") as f:
            json.dump({"round_seq": 1, "rounds": 0, "consecutive_rejects": 0}, f)
        before = self._read(self.p["pending"])

        state_abs = os.path.abspath(self.p["state"])
        real_sync = events.ensure_dir_synced     # patch 前保存，避免自递归

        def fail_on_state(path):
            if os.path.abspath(path) == state_abs:
                raise OSError(5, "simulated dir fsync EIO on state")
            return real_sync(path)

        cfg = self.tick.scheduler.load_config(
            os.path.join(self.tick.ROOT, "config.json"))
        with mock.patch("events.ensure_dir_synced", fail_on_state):
            with self.assertRaises(OSError):
                self.tick.run_round(cfg, lambda *a, **k: None, lock_token=self._lock_token)

        self.assertTrue(os.path.exists(self.p["pending"]),
                        "目录 fsync 失败时 pending 必须保留")
        self.assertEqual(self._read(self.p["pending"]), before,
                         "pending 必须逐字节不变")
        st = json.loads(self._read(self.p["state"]))
        self.assertEqual(st["round_seq"], 2, "replace 已成功，state 是新值")
        self.assertEqual(st["rounds"], 1)

    # ---------- 4. manage.cmd_resume 手写版 ----------

    def _seed_resume(self):
        with open(self.p["state"], "w", encoding="utf-8") as f:
            json.dump({"round_seq": 3, "rounds": 5,
                       "consecutive_rejects": 7, "alert": "boom"}, f)
        with open(os.path.join(self.inner, "PAUSED"), "w", encoding="utf-8") as f:
            json.dump({"since": "2026-12-09 00:00", "reason": "x"}, f)

    def test_cmd_resume_normal_syncs_parent(self):
        self._seed_resume()
        seen = []
        real = events.ensure_dir_synced

        def spy(path):
            seen.append(os.path.abspath(path))
            return real(path)

        args = type("A", (), {"note": "b1-normal"})()
        with mock.patch("events.ensure_dir_synced", spy):
            rc = self.manage.cmd_resume(args)

        self.assertEqual(rc, 0)
        self.assertIn(os.path.abspath(self.p["state"]), seen,
                      "手写版 replace 后必须确认 state 的父目录")
        st = json.loads(self._read(self.p["state"]))
        self.assertEqual(st["consecutive_rejects"], 0)
        self.assertIsNone(st["alert"])

    def test_cmd_resume_dir_sync_fail_aborts_before_note(self):
        self._seed_resume()
        state_abs = os.path.abspath(self.p["state"])
        real_sync = events.ensure_dir_synced     # 同上

        def boom_on_state(path):
            if os.path.abspath(path) == state_abs:
                raise OSError(5, "simulated dir fsync EIO on state")
            return real_sync(path)

        args = type("A", (), {"note": "b1-fail"})()
        with mock.patch("events.ensure_dir_synced", boom_on_state):
            with self.assertRaises(OSError):
                self.manage.cmd_resume(args)

        # state 已 replace 成功 → 新内容
        st = json.loads(self._read(self.p["state"]))
        self.assertEqual(st["consecutive_rejects"], 0)
        self.assertIsNone(st["alert"])
        self.assertFalse(os.path.exists(self.p["state"] + ".tmp"),
                         "tmp 已被 replace 消耗")
        # 后续步骤都没有执行
        self.assertFalse(os.path.exists(self.p["rejects"]),
                         "append_reset 不得执行（rejects.jsonl 不应产生）")
        self.assertFalse(os.path.exists(self.p["log"]),
                         "log 的人工恢复记录不得写入")
        if os.path.exists(self.p["events"]):
            self.assertEqual(self._read(self.p["events"]), b"",
                             "note 事件不得写入")
        # 既有行为（本批不改，仅记录）：PAUSED 在 state 写入之前就被删了
        self.assertFalse(os.path.exists(os.path.join(self.inner, "PAUSED")),
                         "PAUSED 已在第 2 步删除，这是既有顺序")

    # ---------- 5. pending.json 首次写入的目录 fsync 失败 ----------

    def test_pending_write_dir_sync_fail_keeps_replaced_pending(self):
        """tick.py:373 首次落盘 pending 时目录 fsync 失败。

        真实顺序（已核对 tick.py）：
          :266 state = read_json(...)  →  :267 round_seq = state.round_seq
          :340 round_seq += 1
          :361-370 构造 prepared
          :373 atomic_json(pending)   ← 本测试注入点，模型调用**之前**
          :382 result = model_fn(...)
          :418 第二次 atomic_json(pending)（完整版），模型之后

        所以只有注入在 :373 才能同时证明「模型未调用」。
        """
        # state 初始 round_seq=0 → 本轮 round_seq 应为 1
        with open(self.p["state"], "w", encoding="utf-8") as f:
            json.dump({"round_seq": 0, "rounds": 0, "consecutive_rejects": 0}, f)

        pending_abs = os.path.abspath(self.p["pending"])
        real_sync = events.ensure_dir_synced     # patch 前保存，避免自递归
        seen = []

        def fail_on_pending(path):
            seen.append(os.path.abspath(path))
            if os.path.abspath(path) == pending_abs:
                raise OSError(5, "simulated dir fsync EIO on pending")
            return real_sync(path)

        model_calls = []

        def model_fn(*a, **k):
            model_calls.append(1)
            return {"events": []}

        saved_hook = commit.CRASH_HOOK
        commit.CRASH_HOOK = None
        try:
            cfg = self.tick.scheduler.load_config(
                os.path.join(self.tick.ROOT, "config.json"))
            with mock.patch("events.ensure_dir_synced", fail_on_pending):
                with self.assertRaises(OSError):
                    self.tick.run_round(cfg, model_fn, lock_token=self._lock_token)
        finally:
            commit.CRASH_HOOK = saved_hook

        # 4. 注入点确实是 pending 目标路径，且异常发生在 replace 之后
        self.assertEqual(seen, [pending_abs],
                         "本次故障注入必须落在 pending.json 的目录确认上")

        # 5+6. pending 内容必须是本次 atomic_json 已 replace 的**最小版**，
        #     不是「初始版或新版任选」，也不是模型之后的完整版。
        self.assertTrue(os.path.exists(self.p["pending"]))
        data = json.loads(self._read(self.p["pending"]).decode("utf-8"))
        self.assertEqual(set(data.keys()),
                         {"rid", "round_seq", "rounds", "prepared", "done"},
                         "顶层键必须正好是这次写下的五个（rounds 为 P-1 新增）")
        self.assertIsInstance(data["rid"], str)
        self.assertTrue(data["rid"], "rid 不能为空")
        self.assertEqual(data["round_seq"], 1, "state.round_seq=0 → 本轮为 1")
        self.assertEqual(data["rounds"], 1,
                         "最小版必须持久化本轮绝对 rounds（state.rounds=0 → 1）")
        self.assertEqual(data["done"], [], "首次落盘 done 必须是空列表")

        prep = data["prepared"]
        self.assertEqual(set(prep.keys()), {"rid", "round_seq", "events"},
                         "首次落盘只带最小键集，不能是完整版")
        self.assertEqual(prep["rid"], data["rid"])
        self.assertEqual(prep["round_seq"], 1)
        self.assertEqual(prep["events"], [])
        for absent in ("attempted_ids", "probe", "self_text",
                       "log_entry", "state_patch"):
            self.assertNotIn(absent, prep,
                             "模型尚未调用，完整版字段不可能存在")

        # 6b. 这份内容必须能被恢复逻辑识别为 VALID_MIN
        st = self.tick.read_pending_strict(self.p["pending"])
        self.assertEqual(st.kind, self.tick.PENDING_VALID_MIN,
                         "落盘的 pending 必须可被 read_pending_strict 识别")

        # 7. 临时文件已被 replace 消耗
        self.assertFalse(os.path.exists(self.p["pending"] + ".tmp"),
                         "tmp 已被 os.replace 消耗，不得残留")

        # 8. 异常传播后：模型没被调用，events / log / commit 步骤都没跑
        self.assertEqual(model_calls, [], "模型调用发生在 pending 落盘之后，不该发生")
        self.assertFalse(os.path.exists(self.p["events"]),
                         "events 一条都不该写")
        self.assertFalse(os.path.exists(self.p["log"]),
                         "log 不该写")
        st_state = json.loads(self._read(self.p["state"]).decode("utf-8"))
        self.assertEqual(st_state, {"round_seq": 0, "rounds": 0,
                                    "consecutive_rejects": 0},
                         "state 不该被本轮改写")


# ============================================================
# H-1b / BATCH-2：四处 pending 删除后补目录 fsync
# ============================================================

class TestH1bBatch2PendingRemoveDirSync(unittest.TestCase):
    """tick.py 四处 os.remove(pending) 之后的目录项确认。

    注入点一律按「ensure_dir_synced 收到 pending.json 路径的第 N 次」定位，
    不按全局调用次数——前面的 append_reject / atomic_json / commit 各自都会
    触发目录 fsync，按总数计数是脆弱的。

      VALID_MIN / VALID_FULL 恢复：pending 路径只出现 1 次（删除后）
      quiet_violation / 正常轮次：pending 路径先出现 2 次（两次落盘），
                                   第 3 次才是删除后
    """

    _safe_dirs = []

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="bplus-b2-")
        self.inner = os.path.join(self.d, "inner")
        os.makedirs(self.inner)
        os.environ["ICARUS_INNER"] = self.inner
        import tick
        importlib.reload(tick)
        self.tick = tick
        self.p = tick.paths()
        self.p["pending"] = os.path.join(self.inner, "pending.json")
        self.paused = os.path.join(self.inner, "PAUSED")
        self._orig_crash = commit.CRASH_HOOK
        commit.CRASH_HOOK = None

        # 第 0 批锁凭据适配：run_round/commit 需要 acquire_lock 签发的凭据
        self._lock_token = commit.acquire_lock(
            os.path.join(self.inner, "tick.lock"))
    def tearDown(self):
        # 第 0 批锁凭据适配：先释放锁，再清理临时目录
        if getattr(self, "_lock_token", None) is not None:
            commit.release_lock(self._lock_token)
            self._lock_token = None
        commit.CRASH_HOOK = self._orig_crash
        # 先把环境指向不会被删的安全目录再 reload，禁止模块指回生产 inner/
        safe = tempfile.mkdtemp(prefix="bplus-b2-safe-")
        os.environ["ICARUS_INNER"] = safe
        self._safe_dirs.append(safe)
        import tick
        importlib.reload(tick)
        shutil.rmtree(self.d, ignore_errors=True)

    @classmethod
    def tearDownClass(cls):
        for s in cls._safe_dirs:
            shutil.rmtree(s, ignore_errors=True)
        cls._safe_dirs = []

    # ---------- 通用工具 ----------

    def _read(self, path):
        with open(path, "rb") as f:
            return f.read()

    def _json(self, path):
        return json.loads(self._read(path).decode("utf-8"))

    def _cfg(self):
        return self.tick.scheduler.load_config(
            os.path.join(self.tick.ROOT, "config.json"))

    def _counter(self, fail_on_n):
        """只在收到 pending.json 路径的第 fail_on_n 次抛 OSError。"""
        real = events.ensure_dir_synced          # patch 前取真函数
        pending_abs = os.path.abspath(self.p["pending"])
        st = {"n": 0}

        def spy(path):
            if os.path.abspath(path) == pending_abs:
                st["n"] += 1
                if st["n"] == fail_on_n:
                    raise OSError(5, "simulated dir fsync EIO after pending remove")
            return real(path)
        return spy, st

    def _write_min_pending(self, rid="r-min"):
        with open(self.p["pending"], "w", encoding="utf-8") as f:
            json.dump({"rid": rid, "round_seq": 0,
                       "prepared": {"rid": rid, "round_seq": 0, "events": []},
                       "done": []}, f)
        with open(self.p["state"], "w", encoding="utf-8") as f:
            json.dump({"round_seq": 0, "rounds": 0, "consecutive_rejects": 0}, f)
        return rid

    def _write_full_pending(self, rid="r-full", seq=2):
        prepared = {
            "rid": rid, "round_seq": seq, "attempted_ids": ["t1"],
            "events": [{"v": 1, "eid": "e-b2-" + rid, "rid": rid,
                        "op": "create", "id": "t1", "t": "2026-12-09 00:00",
                        "round_seq": seq, "text": "t"}],
            "probe": {"rid": rid, "round_seq": seq, "note": "p"},
            "self_text": "self-b2",
            "log_entry": "\n## x · rid:%s\n\n- create t1\n" % rid,
            "state_patch": {"round_seq": seq, "rounds": 1},
        }
        with open(self.p["pending"], "w", encoding="utf-8") as f:
            json.dump({"rid": rid, "round_seq": seq, "prepared": prepared,
                       "done": []}, f)
        with open(self.p["state"], "w", encoding="utf-8") as f:
            json.dump({"round_seq": seq - 1, "rounds": 0,
                       "consecutive_rejects": 0}, f)
        return rid, prepared

    # ---------- ① VALID_MIN ----------

    def test_valid_min_pending_remove_dir_sync_fail(self):
        rid = self._write_min_pending()
        spy, st = self._counter(1)

        with mock.patch("events.ensure_dir_synced", spy):
            with self.assertRaises(OSError):
                self.tick.run_round(self._cfg(), lambda *a, **k: None, lock_token=self._lock_token)

        self.assertEqual(st["n"], 1,
                         "VALID_MIN 分支下 pending 路径只该在删除后被 fsync 一次")
        self.assertFalse(os.path.exists(self.p["pending"]),
                         "删除在 fsync 之前已执行（进程内视角）")
        # state 已按原流程写入
        stt = self._json(self.p["state"])
        self.assertEqual(stt["consecutive_rejects"], 1)
        self.assertEqual(stt["round_seq"], 0)
        # rejects 已记账
        self.assertTrue(os.path.exists(self.p["rejects"]))
        recs = [json.loads(l) for l in self._read(self.p["rejects"]).splitlines()]
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["rid"], rid)
        self.assertEqual(recs[0]["kind"], "reject")
        # PAUSED：n=1 < pause_after_consecutive_rejects=5，不该创建
        self.assertFalse(os.path.exists(self.paused),
                         "未达阈值，不该写 PAUSED")

    def test_valid_min_paused_written_when_threshold_hit(self):
        """补充：阈值命中时 PAUSED 会在删 pending 之前写出（既有顺序）。"""
        cfg = self._cfg()
        cfg["pause_after_consecutive_rejects"] = 1
        self._write_min_pending()
        spy, st = self._counter(1)

        with mock.patch("events.ensure_dir_synced", spy):
            with self.assertRaises(OSError):
                self.tick.run_round(cfg, lambda *a, **k: None, lock_token=self._lock_token)

        self.assertTrue(os.path.exists(self.paused),
                        "PAUSED 在删 pending 之前已写（既有顺序，本批不改）")
        self.assertFalse(os.path.exists(self.p["pending"]))

    # ---------- ② VALID_FULL 恢复 ----------

    def test_valid_full_pending_remove_dir_sync_fail(self):
        rid, _ = self._write_full_pending()
        spy, st = self._counter(1)

        with mock.patch("events.ensure_dir_synced", spy):
            with self.assertRaises(OSError):
                self.tick.run_round(self._cfg(), lambda *a, **k: None, lock_token=self._lock_token)

        self.assertEqual(st["n"], 1,
                         "VALID_FULL 恢复下 pending 路径只该在删除后被 fsync 一次")
        self.assertFalse(os.path.exists(self.p["pending"]))
        # commit 已完成：六个产物齐备
        self.assertTrue(os.path.exists(self.p["events"]))
        self.assertTrue(os.path.exists(self.p["probe"]))
        self.assertTrue(os.path.exists(self.p["self"]))
        self.assertTrue(os.path.exists(self.p["log"]))
        stt = self._json(self.p["state"])
        self.assertEqual(stt["round_seq"], 2)
        self.assertEqual(stt["rounds"], 1)

    def test_valid_full_pending_absent_skips_remove_and_sync(self):
        """pending 在 commit 期间被移走 → exists 为 False，既不删也不 fsync。"""
        rid, _ = self._write_full_pending()
        real_commit = commit.commit
        pending_path = self.p["pending"]

        def commit_then_remove_pending(*a, **k):
            r = real_commit(*a, **k)
            if os.path.exists(pending_path):
                os.remove(pending_path)      # 模拟别处已处理
            return r

        spy, st = self._counter(1)
        with mock.patch("commit.commit", commit_then_remove_pending), \
             mock.patch("events.ensure_dir_synced", spy):
            out = self.tick.run_round(self._cfg(), lambda *a, **k: None, lock_token=self._lock_token)

        self.assertEqual(out.get("recovered"), rid)
        self.assertEqual(st["n"], 0,
                         "exists 为 False 时不该执行本处新增的目录 fsync")
        self.assertFalse(os.path.exists(pending_path))

    # ---------- ③ quiet_violation ----------

    def test_quiet_violation_pending_remove_dir_sync_fail(self):
        """真实调度：events 里有 open 任务 → select 选中 → 模型不交代 → 违规。"""
        events.append(self.p["events"],
                      {"op": "create", "id": "t1", "rid": "seed",
                       "round_seq": 0, "text": "待办任务"})
        with open(self.p["state"], "w", encoding="utf-8") as f:
            json.dump({"round_seq": 0, "rounds": 0,
                       "consecutive_rejects": 0}, f)

        # 先确认真实 select 会选中 t1（不 mock 调度）
        tasks, _, _, _ = self.tick.replay.load(self.p["events"], repair=False)
        chosen = self.tick.scheduler.select(tasks, self._cfg(), 1)
        self.assertEqual(chosen, ["t1"],
                         "真实 scheduler.select 必须选中该 open 任务")

        model_calls = []

        def model_fn(*a, **k):
            model_calls.append(1)
            return {"events": []}          # 不交代 t1 → quiet_violation 非空

        # quiet_violation 分支在第二次落盘之前就 return，所以 pending 路径只有
        # 两次：第 1 次是 :373 首次落盘，第 2 次是删除后的目录确认。
        spy, st = self._counter(2)
        with mock.patch("events.ensure_dir_synced", spy):
            with self.assertRaises(OSError):
                self.tick.run_round(self._cfg(), model_fn, lock_token=self._lock_token)

        self.assertEqual(len(model_calls), 1, "模型确实被调用过一次")
        self.assertEqual(st["n"], 2,
                         "pending 路径：第 1 次首次落盘，第 2 次删除后")
        self.assertFalse(os.path.exists(self.p["pending"]))
        # rejects 已记账
        recs = [json.loads(l) for l in self._read(self.p["rejects"]).splitlines()]
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["kind"], "reject")
        self.assertIn("t1", recs[0]["reason"])
        # state 已写（rounds 走了相对增量，本批不改）
        stt = self._json(self.p["state"])
        self.assertEqual(stt["round_seq"], 1)
        self.assertEqual(stt["rounds"], 1,
                         "本批不解决 rounds 重放重复累加，单次执行应为 1")

    # ---------- ④ 正常轮次 ----------

    def test_normal_round_pending_remove_dir_sync_fail(self):
        with open(self.p["state"], "w", encoding="utf-8") as f:
            json.dump({"round_seq": 0, "rounds": 0,
                       "consecutive_rejects": 0}, f)

        model_calls = []

        def model_fn(*a, **k):
            model_calls.append(1)
            return {"events": []}

        spy, st = self._counter(3)          # 两次落盘 + 一次删除后
        with mock.patch("events.ensure_dir_synced", spy):
            with self.assertRaises(OSError):
                self.tick.run_round(self._cfg(), model_fn, lock_token=self._lock_token)

        self.assertEqual(len(model_calls), 1)
        self.assertEqual(st["n"], 3)
        self.assertFalse(os.path.exists(self.p["pending"]),
                         "删除在 fsync 之前已执行（进程内视角）")
        # commit 产物齐备
        self.assertTrue(os.path.exists(self.p["state"]))
        stt = self._json(self.p["state"])
        self.assertEqual(stt["round_seq"], 1)
        self.assertEqual(stt["rounds"], 1)


# ============================================================
# H-1b / BATCH-3：PAUSED 改原子写入
# ============================================================

class TestH1bBatch3PausedAtomic(unittest.TestCase):
    """两处 PAUSED 裸写改 atomic_json 后的持久性与失败语义。

    注入一律按「缓存 PAUSED.json 路径的目录确认失败」定位，
    不依赖前面的 rejects / state / pending 各次 fsync 计数。
    """

    _safe_dirs = []

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="bplus-b3-")
        self.inner = os.path.join(self.d, "inner")
        os.makedirs(self.inner)
        os.environ["ICARUS_INNER"] = self.inner
        import tick
        importlib.reload(tick)
        self.tick = tick
        self.p = tick.paths()
        self.p["pending"] = os.path.join(self.inner, "pending.json")
        self.paused = os.path.join(self.inner, "PAUSED")
        self._orig_crash = commit.CRASH_HOOK
        commit.CRASH_HOOK = None

    def tearDown(self):
        commit.CRASH_HOOK = self._orig_crash
        safe = tempfile.mkdtemp(prefix="bplus-b3-safe-")
        os.environ["ICARUS_INNER"] = safe
        self._safe_dirs.append(safe)
        import tick
        importlib.reload(tick)
        shutil.rmtree(self.d, ignore_errors=True)

    @classmethod
    def tearDownClass(cls):
        for s in cls._safe_dirs:
            shutil.rmtree(s, ignore_errors=True)
        cls._safe_dirs = []

    def _read(self, p):
        with open(p, "rb") as f:
            return f.read()

    def _json(self, p):
        return json.loads(self._read(p).decode("utf-8"))

    def _cfg(self, threshold=1):
        c = self.tick.scheduler.load_config(
            os.path.join(self.tick.ROOT, "config.json"))
        c["pause_after_consecutive_rejects"] = threshold
        return c

    def _fail_on_paused(self):
        real = events.ensure_dir_synced
        paused_abs = os.path.abspath(self.paused)
        st = {"n": 0}

        def spy(path):
            if os.path.abspath(path) == paused_abs:
                st["n"] += 1
                raise OSError(5, "simulated dir fsync EIO on PAUSED")
            return real(path)
        return spy, st

    def _spy_paused(self):
        real = events.ensure_dir_synced
        paused_abs = os.path.abspath(self.paused)
        seen = []

        def spy(path):
            if os.path.abspath(path) == paused_abs:
                seen.append(os.path.abspath(path))
            return real(path)
        return spy, seen

    def _write_min_pending(self, rid="r-b3min"):
        with open(self.p["pending"], "w", encoding="utf-8") as f:
            json.dump({"rid": rid, "round_seq": 0,
                       "prepared": {"rid": rid, "round_seq": 0, "events": []},
                       "done": []}, f)
        with open(self.p["state"], "w", encoding="utf-8") as f:
            json.dump({"round_seq": 0, "rounds": 0, "consecutive_rejects": 0}, f)
        return rid

    # ---------- ① VALID_MIN 分支 ----------

    def test_valid_min_paused_dir_sync_fail_keeps_pending(self):
        """PAUSED 目录确认失败 → 异常上抛，pending 不删（删 pending 在其后）。"""
        rid = self._write_min_pending()
        spy, st = self._fail_on_paused()

        with mock.patch("events.ensure_dir_synced", spy):
            with self.assertRaises(OSError):
                self.tick.run_round(self._cfg(threshold=1), lambda *a, **k: None)

        self.assertEqual(st["n"], 1, "PAUSED 的目录确认被触发一次并失败")
        # PAUSED 已 replace 成新内容（进程内视角）
        self.assertTrue(os.path.exists(self.paused))
        pj = self._json(self.paused)
        self.assertEqual(set(pj.keys()), {"since", "reason"})
        self.assertEqual(pj["reason"], "中止未提交轮次累计")
        self.assertTrue(pj["since"])
        self.assertFalse(os.path.exists(self.paused + ".tmp"))
        # 关键：pending 必须保留（删 pending 在写 PAUSED 之后，异常已跳出）
        self.assertTrue(os.path.exists(self.p["pending"]),
                        "PAUSED 写入失败时 pending 必须保留，下一轮才能重试")
        # state 已先写（顺序在 PAUSED 之前）
        s = self._json(self.p["state"])
        self.assertEqual(s["consecutive_rejects"], 1)

    def test_valid_min_paused_written_atomically_on_success(self):
        """正常路径：PAUSED 走 atomic_json，内容可解析、无 tmp 残留。"""
        self._write_min_pending()
        spy, seen = self._spy_paused()

        with mock.patch("events.ensure_dir_synced", spy):
            out = self.tick.run_round(self._cfg(threshold=1), lambda *a, **k: None)

        self.assertIn("aborted_before_model", out)
        self.assertEqual(seen, [os.path.abspath(self.paused)],
                         "PAUSED 必须经过一次目录确认（原子写）")
        pj = self._json(self.paused)
        self.assertEqual(pj["reason"], "中止未提交轮次累计")
        self.assertFalse(os.path.exists(self.paused + ".tmp"))
        self.assertFalse(os.path.exists(self.p["pending"]),
                         "正常路径下 pending 已删")

    # ---------- ③ quiet_violation 分支 ----------

    def test_quiet_violation_paused_dir_sync_fail_keeps_pending(self):
        """PAUSED 的目录确认失败 → 异常上抛；pending 必须保留。

        故障注入点：_fail_on_paused 拦的是 ensure_dir_synced(PAUSED)，
        即 atomic_json 内部 os.replace 之后的那一步。因此抛出时：
          * PAUSED 文件已就位（replace 成功），只差目录项确认
          * state 已先落盘（_reject_round 中 state 先于 PAUSED）
          * pending 尚未删除
        """
        events.append(self.p["events"],
                      {"op": "create", "id": "t1", "rid": "seed",
                       "round_seq": 0, "text": "待办任务"})
        with open(self.p["state"], "w", encoding="utf-8") as f:
            json.dump({"round_seq": 0, "rounds": 0,
                       "consecutive_rejects": 0}, f)

        spy, st = self._fail_on_paused()
        with mock.patch("events.ensure_dir_synced", spy):
            with self.assertRaises(OSError):
                self.tick.run_round(self._cfg(threshold=1),
                                    lambda *a, **k: {"events": []})

        # ① PAUSED 的目录确认被调用并失败了一次
        self.assertEqual(st["n"], 1)

        # ② PAUSED 文件已就位，内容可解析，无 tmp 残留
        self.assertTrue(os.path.exists(self.paused))
        self.assertEqual(self._json(self.paused)["reason"],
                         "带入 1 条但没交代 t1")
        self.assertFalse(os.path.exists(self.paused + ".tmp"))

        # ③ 核心意图：pending 必须保留，等下一轮重跑收尾
        self.assertTrue(os.path.exists(self.p["pending"]),
                        "PAUSED 目录确认失败时 pending 必须保留")

        # ④ state 已先于 PAUSED 落盘，且与本轮实际拒绝事务一致
        pend = self._json(self.p["pending"])
        s = self._json(self.p["state"])
        self.assertEqual(s["round_seq"], pend["round_seq"],
                         "state.round_seq 必须等于本轮 pending 的 round_seq")
        self.assertEqual(s["round_seq"], 1,
                         "本轮是第 1 轮，state.round_seq 应为 1")
        self.assertEqual(s["consecutive_rejects"], 1,
                         "state 必须已记入本次拒绝")
        self.assertEqual(s["rounds"], 1,
                         "state.rounds 必须已按 prepared 绝对值更新")

        # ⑤ reject 账本同样已记入，且原因与 PAUSED 一致
        rej = [json.loads(x) for x in
               open(self.p["rejects"], encoding="utf-8").read().splitlines() if x.strip()]
        self.assertEqual(len(rej), 1)
        self.assertEqual(rej[0]["rid"], pend["rid"])
        self.assertEqual(rej[0]["reason"], "带入 1 条但没交代 t1")


# ============================================================
# H-1b / BATCH-4：rounds 改为 prepared.state_patch 绝对值
# ============================================================

class TestH1bBatch4RoundsAbsolute(unittest.TestCase):
    """quiet_violation 分支不再对当前 state 做 rounds+1，改用 prepared 里的绝对值。"""

    _safe_dirs = []

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="bplus-b4-")
        self.inner = os.path.join(self.d, "inner")
        os.makedirs(self.inner)
        os.environ["ICARUS_INNER"] = self.inner
        import tick
        importlib.reload(tick)
        self.tick = tick
        self.p = tick.paths()
        self.p["pending"] = os.path.join(self.inner, "pending.json")
        self._orig_crash = commit.CRASH_HOOK
        commit.CRASH_HOOK = None

        # 第 0 批锁凭据适配：run_round/commit 需要 acquire_lock 签发的凭据
        self._lock_token = commit.acquire_lock(
            os.path.join(self.inner, "tick.lock"))
    def tearDown(self):
        # 第 0 批锁凭据适配：先释放锁，再清理临时目录
        if getattr(self, "_lock_token", None) is not None:
            commit.release_lock(self._lock_token)
            self._lock_token = None
        commit.CRASH_HOOK = self._orig_crash
        safe = tempfile.mkdtemp(prefix="bplus-b4-safe-")
        os.environ["ICARUS_INNER"] = safe
        self._safe_dirs.append(safe)
        import tick
        importlib.reload(tick)
        shutil.rmtree(self.d, ignore_errors=True)

    @classmethod
    def tearDownClass(cls):
        for s in cls._safe_dirs:
            shutil.rmtree(s, ignore_errors=True)
        cls._safe_dirs = []

    def _read(self, p):
        with open(p, "rb") as f:
            return f.read()

    def _json(self, p):
        return json.loads(self._read(p).decode("utf-8"))

    def _cfg(self):
        return self.tick.scheduler.load_config(
            os.path.join(self.tick.ROOT, "config.json"))

    def _seed_open_task(self, rounds=0, round_seq=0):
        events.append(self.p["events"],
                      {"op": "create", "id": "t1", "rid": "seed",
                       "round_seq": 0, "text": "待办任务"})
        with open(self.p["state"], "w", encoding="utf-8") as f:
            json.dump({"round_seq": round_seq, "rounds": rounds,
                       "consecutive_rejects": 0}, f)

    def test_violation_writes_absolute_rounds_from_prepared(self):
        """写入 state 的 rounds 必须等于 prepared.state_patch.rounds。"""
        self._seed_open_task(rounds=5, round_seq=7)
        state_abs = os.path.abspath(self.p["state"])
        captured = {}
        real_atomic = self.tick.atomic_json

        def spy_atomic(path, obj):
            if os.path.abspath(path) == state_abs:
                captured.update(obj)
            return real_atomic(path, obj)

        with mock.patch.object(self.tick, "atomic_json", spy_atomic):
            out = self.tick.run_round(self._cfg(), lambda *a, **k: {"events": []}, lock_token=self._lock_token)

        self.assertIn("rejected", out)
        # 轮次开始时 rounds=5 → prepared.state_patch.rounds=6
        self.assertEqual(captured.get("rounds"), 6,
                         "必须写绝对值 6，而不是对当前 state 再 +1")
        self.assertEqual(captured.get("round_seq"), 8)
        # 文件里也是 6
        self.assertEqual(self._json(self.p["state"])["rounds"], 6)

    def test_consecutive_violations_increment_by_exactly_one(self):
        """连续两次拒绝：rounds 5→6→7，每次只加 1（口径未变）。"""
        self._seed_open_task(rounds=5, round_seq=7)
        cfg = self._cfg()
        mf = lambda *a, **k: {"events": []}

        self.tick.run_round(cfg, mf, lock_token=self._lock_token)
        self.assertEqual(self._json(self.p["state"])["rounds"], 6)
        # 清掉上一轮的 open 任务，重建一条，保持 select 仍选中
        with open(self.p["events"], "w", encoding="utf-8"):
            pass
        events.append(self.p["events"],
                      {"op": "create", "id": "t2", "rid": "seed2",
                       "round_seq": 0, "text": "第二个待办"})
        self.tick.run_round(cfg, mf, lock_token=self._lock_token)
        self.assertEqual(self._json(self.p["state"])["rounds"], 7,
                         "第二次拒绝应在 6 基础上 +1，不是跳到别的值")

    def test_same_prepared_replayed_twice_does_not_double_rounds(self):
        """把同一份 prepared 交给 commit 两次，rounds 必须停在同一个绝对值。"""
        rid = "r-b4-replay"
        prepared = {
            "rid": rid, "round_seq": 3, "attempted_ids": [],
            "events": [], "probe": None, "self_text": None,
            "log_entry": None,
            "state_patch": {"round_seq": 3, "rounds": 42},
        }
        with open(self.p["state"], "w", encoding="utf-8") as f:
            json.dump({"round_seq": 2, "rounds": 41,
                       "consecutive_rejects": 0}, f)

        commit.commit(self.p, prepared, lock_token=self._lock_token)
        self.assertEqual(self._json(self.p["state"])["rounds"], 42)
        # 同一份 prepared 再跑一次：绝对值语义下仍应为 42，不得累加成 43
        commit.commit(self.p, prepared, lock_token=self._lock_token)
        self.assertEqual(self._json(self.p["state"])["rounds"], 42,
                         "同一 prepared 重放不得让 rounds 累加")


# ============================================================
# H-1b / BATCH-5：self.bak 目录与备份文件持久性
# ============================================================

class TestH1bBatch5SelfBakDurability(unittest.TestCase):
    """step_self 里 self.bak 的目录创建、备份内容与目录项都要有确认。"""

    _safe_dirs = []

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="bplus-b5-")
        self.inner = os.path.join(self.d, "inner")
        os.makedirs(self.inner)
        os.environ["ICARUS_INNER"] = self.inner
        import tick
        importlib.reload(tick)
        self.tick = tick
        self.p = tick.paths()
        self.bak = os.path.join(os.path.dirname(self.p["self"]), "self.bak")
        self._orig_crash = commit.CRASH_HOOK
        commit.CRASH_HOOK = None

    def tearDown(self):
        commit.CRASH_HOOK = self._orig_crash
        safe = tempfile.mkdtemp(prefix="bplus-b5-safe-")
        os.environ["ICARUS_INNER"] = safe
        self._safe_dirs.append(safe)
        import tick
        importlib.reload(tick)
        shutil.rmtree(self.d, ignore_errors=True)

    @classmethod
    def tearDownClass(cls):
        for s in cls._safe_dirs:
            shutil.rmtree(s, ignore_errors=True)
        cls._safe_dirs = []

    def _read(self, p):
        with open(p, "rb") as f:
            return f.read()

    def _seed_self(self, text="old-self-content"):
        with open(self.p["self"], "w", encoding="utf-8") as f:
            f.write(text)

    def _prepared(self, rid="r-b5", text="new-self-content"):
        return {"rid": rid, "round_seq": 1, "self_text": text,
                "state_patch": {"round_seq": 1, "rounds": 1}}

    def test_backup_written_and_both_dirs_synced(self):
        """备份文件内容正确、命名不变，且 bak 与 bak_path 各确认一次。"""
        self._seed_self()
        seen = []
        real = events.ensure_dir_synced

        def spy(path):
            seen.append(os.path.abspath(path))
            return real(path)

        with mock.patch("events.ensure_dir_synced", spy):
            n = commit.step_self(self.p, self._prepared())

        self.assertEqual(n, 1, "self_text 非空时应返回 1")
        bak_path = os.path.join(self.bak, "self-r-b5.md")
        # 备份内容 = 旧 self.md，命名语义未变
        self.assertEqual(self._read(bak_path).decode("utf-8"),
                         "old-self-content")
        self.assertEqual(self._read(self.p["self"]).decode("utf-8"),
                         "new-self-content")
        # 前两次目录确认必须依次是 self.bak 目录本身与备份文件
        self.assertGreaterEqual(len(seen), 2)
        self.assertEqual(seen[0], os.path.abspath(self.bak),
                         "self.bak 目录创建后必须确认（dirname 会落到 INNER）")
        self.assertEqual(seen[1], os.path.abspath(bak_path),
                         "备份文件写完后必须确认其目录项")
        # .ok 也已写入
        self.assertTrue(os.path.exists(self.p["self"] + ".ok"))

    def test_bak_file_dir_sync_fail_leaves_self_untouched(self):
        """备份文件的目录确认失败 → 异常上抛，self.md 尚未替换。"""
        self._seed_self()
        bak_path = os.path.join(self.bak, "self-r-b5.md")
        bak_abs = os.path.abspath(bak_path)
        real = events.ensure_dir_synced

        def fail_on_bak(path):
            if os.path.abspath(path) == bak_abs:
                raise OSError(5, "simulated dir fsync EIO on self.bak file")
            return real(path)

        with mock.patch("events.ensure_dir_synced", fail_on_bak):
            with self.assertRaises(OSError):
                commit.step_self(self.p, self._prepared())

        # 备份文件已写出（replace 前是直接写，内容已在）
        self.assertEqual(self._read(bak_path).decode("utf-8"),
                         "old-self-content")
        # 关键：self.md 还没被替换（_atomic_write 排在这之后）
        self.assertEqual(self._read(self.p["self"]).decode("utf-8"),
                         "old-self-content",
                         "备份失败时 self.md 不该被替换")
        self.assertFalse(os.path.exists(self.p["self"] + ".ok"))

    def test_bak_mkdir_dir_sync_fail_propagates(self):
        """self.bak 目录创建的确认失败 → 异常上抛，备份不写。"""
        self._seed_self()
        bak_abs = os.path.abspath(self.bak)
        real = events.ensure_dir_synced

        def fail_on_bak_dir(path):
            if os.path.abspath(path) == bak_abs:
                raise OSError(5, "simulated dir fsync EIO on self.bak mkdir")
            return real(path)

        with mock.patch("events.ensure_dir_synced", fail_on_bak_dir):
            with self.assertRaises(OSError):
                commit.step_self(self.p, self._prepared())

        # 目录已被 makedirs 创建（进程内），但备份文件没写
        self.assertEqual(os.listdir(self.bak), [],
                         "目录创建确认失败后不该继续写备份文件")
        self.assertEqual(self._read(self.p["self"]).decode("utf-8"),
                         "old-self-content")


# ============================================================
# H-1b / BATCH-6：原子写入失败后的 tmp 清理
# ============================================================

class TestH1bBatch6TmpCleanup(unittest.TestCase):
    """_atomic_write / atomic_json 异常时清理本次 tmp，且不碰正式文件。"""

    _safe_dirs = []

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="bplus-b6-")
        self.inner = os.path.join(self.d, "inner")
        os.makedirs(self.inner)
        os.environ["ICARUS_INNER"] = self.inner
        import tick
        importlib.reload(tick)
        self.tick = tick

    def tearDown(self):
        safe = tempfile.mkdtemp(prefix="bplus-b6-safe-")
        os.environ["ICARUS_INNER"] = safe
        self._safe_dirs.append(safe)
        import tick
        importlib.reload(tick)
        shutil.rmtree(self.d, ignore_errors=True)

    @classmethod
    def tearDownClass(cls):
        for s in cls._safe_dirs:
            shutil.rmtree(s, ignore_errors=True)
        cls._safe_dirs = []

    def _read(self, p):
        with open(p, "rb") as f:
            return f.read()

    def _fail_file_fsync_once(self):
        """只让第一次「普通文件」的 fsync 失败，目录 fsync 放行。"""
        real_fsync = os.fsync
        fired = []

        def spy(fd):
            try:
                is_reg = stat.S_ISREG(os.fstat(fd).st_mode)
            except OSError:
                is_reg = False
            if is_reg and not fired:
                fired.append(1)
                raise OSError(5, "simulated file fsync EIO")
            return real_fsync(fd)
        return spy, fired

    def test_atomic_write_failure_removes_own_tmp(self):
        target = os.path.join(self.inner, "t.md")
        commit._atomic_write(target, "old")
        spy, fired = self._fail_file_fsync_once()

        with mock.patch("os.fsync", spy):
            with self.assertRaises(OSError):
                commit._atomic_write(target, "new-long-content")

        self.assertEqual(fired, [1], "注入必须命中的是文件 fsync")
        self.assertFalse(os.path.exists(target + ".tmp"),
                         "写文件阶段失败后不得留下 tmp")
        self.assertEqual(self._read(target).decode("utf-8"), "old",
                         "正式文件必须保持旧内容，不得被误删或误改")

    def test_atomic_json_failure_removes_own_tmp(self):
        target = os.path.join(self.inner, "s.json")
        self.tick.atomic_json(target, {"v": 1})
        spy, fired = self._fail_file_fsync_once()

        with mock.patch("os.fsync", spy):
            with self.assertRaises(OSError):
                self.tick.atomic_json(target, {"v": 2, "pad": "x" * 200})

        self.assertEqual(fired, [1])
        self.assertFalse(os.path.exists(target + ".tmp"),
                         "写文件阶段失败后不得留下 tmp")
        self.assertEqual(json.loads(self._read(target).decode("utf-8")),
                         {"v": 1}, "正式文件必须保持旧内容")

    def test_dir_sync_failure_does_not_delete_replaced_file(self):
        """replace 成功后目录确认失败：tmp 已不存在，清理逻辑绝不能动正式文件。"""
        target = os.path.join(self.inner, "t.md")
        commit._atomic_write(target, "old")
        real = events.ensure_dir_synced

        def fail_sync(path):
            raise OSError(5, "simulated dir fsync EIO")

        with mock.patch("events.ensure_dir_synced", fail_sync):
            with self.assertRaises(OSError):
                commit._atomic_write(target, "new")

        self.assertEqual(self._read(target).decode("utf-8"), "new",
                         "replace 已成功，正式文件必须是新内容，不能被清理逻辑删掉")
        self.assertFalse(os.path.exists(target + ".tmp"))

    def test_normal_write_leaves_no_tmp(self):
        target = os.path.join(self.inner, "n.md")
        commit._atomic_write(target, "ok")
        self.tick.atomic_json(os.path.join(self.inner, "n.json"), {"a": 1})
        self.assertEqual(
            sorted(x for x in os.listdir(self.inner) if x.endswith(".tmp")), [],
            "正常路径不应残留任何 tmp")


# ============================================================
# H-1b / BATCH-7：prepared 契约双层校验 + 事件 round_seq 强制赋值
# ============================================================

def _md5(p):
    import hashlib
    if not os.path.exists(p):
        return None
    with open(p, "rb") as f:
        return hashlib.md5(f.read()).hexdigest()


class TestH1bBatch7PreparedContract(unittest.TestCase):
    """round_seq / state_patch 契约：解析层、commit 入口、step_state 边界三层校验。

    覆盖 v5 决策稿的 A / B / C / D 四组矩阵。
    所有用例在独立临时目录执行，不触碰生产 inner/。
    """

    _safe_dirs = []

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="bplus-b7-")
        self.inner = os.path.join(self.d, "inner")
        os.makedirs(self.inner)
        os.environ["ICARUS_INNER"] = self.inner
        import tick
        importlib.reload(tick)
        self.tick = tick
        self.p = tick.paths()
        self.p["pending"] = os.path.join(self.inner, "pending.json")
        self._orig_crash = commit.CRASH_HOOK
        commit.CRASH_HOOK = None

        # 第 0 批锁凭据适配：run_round/commit 需要 acquire_lock 签发的凭据
        self._lock_token = commit.acquire_lock(
            os.path.join(self.inner, "tick.lock"))
    def tearDown(self):
        # 第 0 批锁凭据适配：先释放锁，再清理临时目录
        if getattr(self, "_lock_token", None) is not None:
            commit.release_lock(self._lock_token)
            self._lock_token = None
        commit.CRASH_HOOK = self._orig_crash
        safe = tempfile.mkdtemp(prefix="bplus-b7-safe-")
        os.environ["ICARUS_INNER"] = safe
        self._safe_dirs.append(safe)
        import tick
        importlib.reload(tick)
        shutil.rmtree(self.d, ignore_errors=True)

    @classmethod
    def tearDownClass(cls):
        for s in cls._safe_dirs:
            shutil.rmtree(s, ignore_errors=True)
        cls._safe_dirs = []

    # ---------- 构造工具 ----------

    def _read(self, p):
        with open(p, "rb") as f:
            return f.read()

    def _json(self, p):
        return json.loads(self._read(p).decode("utf-8"))

    def _cfg(self):
        return self.tick.scheduler.load_config(
            os.path.join(self.tick.ROOT, "config.json"))

    def _seed_state(self, round_seq=0, rounds=0):
        with open(self.p["state"], "w", encoding="utf-8") as f:
            json.dump({"round_seq": round_seq, "rounds": rounds,
                       "consecutive_rejects": 0}, f,
                      ensure_ascii=False, sort_keys=True)

    def _seed_open_task(self):
        events.append(self.p["events"],
                      {"op": "create", "id": "t1", "rid": "seed",
                       "round_seq": 0, "text": "待办任务"})

    def _min_prepared(self, round_seq=1):
        return {"rid": "r1", "round_seq": round_seq, "events": []}

    def _full_prepared(self, round_seq=1, patch="default"):
        pr = {"rid": "r1", "round_seq": round_seq,
              "attempted_ids": ["t1"],
              "events": [{"v": 1, "eid": "e1", "rid": "r1", "op": "create",
                          "id": "t1", "t": "2026-12-09 00:00",
                          "round_seq": round_seq}],
              "probe": {"rid": "r1", "round_seq": round_seq, "note": "p"},
              "self_text": "self-body",
              "log_entry": "\n## x · rid:r1\n\n- create t1\n"}
        if patch == "default":
            pr["state_patch"] = {"round_seq": round_seq, "rounds": 1}
        elif patch != "omit":
            pr["state_patch"] = patch
        return pr

    def _write_pending(self, prepared):
        obj = {"rid": prepared.get("rid", "r1"),
               "round_seq": prepared.get("round_seq", 0),
               "prepared": prepared, "done": []}
        with open(self.p["pending"], "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, sort_keys=True)

    def _assert_untouched(self, before_state, before_pending):
        self.assertEqual(_md5(self.p["state"]), before_state,
                         "state.json 字节不得改变")
        self.assertEqual(_md5(self.p["pending"]), before_pending,
                         "pending.json 字节不得改变")

    # ================================================================
    # A 组：解析层 read_pending_strict
    # ================================================================

    def _parse(self, prepared):
        self._write_pending(prepared)
        return self.tick.read_pending_strict(self.p["pending"])

    def test_a1_patch_omitted_is_unknown_structure(self):
        """state_patch 键缺失：解析层判 UNKNOWN_STRUCTURE。

        PENDING_FULL_KEYS 硬要求含 state_patch，所以「最小完整版」仍是既有
        VALID_FULL 契约的一部分。A1′ 的「缺失合法」只适用于直接调用
        commit.commit（那里 prepared 可能有 7 键），解析层不放松。
        """
        st = self._parse(self._full_prepared(patch="omit"))
        self.assertEqual(st.kind, self.tick.PENDING_UNKNOWN_STRUCTURE)

    def test_a2_empty_patch_is_legal(self):
        """state_patch 为空 dict → 合法。"""
        st = self._parse(self._full_prepared(patch={}))
        self.assertEqual(st.kind, self.tick.PENDING_VALID_FULL)

    def test_a3_patch_null_rejected(self):
        """state_patch 为 None → BAD_STATE_PATCH（不是「空」）。"""
        self.assertIsInstance(self._parse(self._full_prepared(patch=None)),
                              self.tick.PendingState)
        self.assertEqual(self._parse(self._full_prepared(patch=None)).kind,
                         self.tick.PENDING_BAD_STATE_PATCH)

    def test_a4_patch_not_dict_rejected(self):
        """state_patch 为字符串 / 列表 → BAD_STATE_PATCH。"""
        for bad in ("abc", [], [1, 2]):
            st = self._parse(self._full_prepared(patch=bad))
            self.assertEqual(st.kind, self.tick.PENDING_BAD_STATE_PATCH,
                             "patch=%r 必须被拒" % (bad,))

    def test_a5_patch_missing_key_rejected(self):
        """非空 patch 缺 round_seq 或 rounds → BAD_STATE_PATCH。"""
        for bad in ({"rounds": 1}, {"round_seq": 1}):
            st = self._parse(self._full_prepared(patch=bad))
            self.assertEqual(st.kind, self.tick.PENDING_BAD_STATE_PATCH,
                             "patch=%r 必须被拒" % (bad,))

    def test_a6_patch_extra_key_rejected(self):
        """非空 patch 有额外键 → BAD_STATE_PATCH。"""
        st = self._parse(self._full_prepared(
            patch={"round_seq": 1, "rounds": 1, "evil": 1}))
        self.assertEqual(st.kind, self.tick.PENDING_BAD_STATE_PATCH)

    def test_a7_patch_bad_value_types_rejected(self):
        """rounds 为字符串 / bool / 负数 / 浮点 → BAD_STATE_PATCH。"""
        for bad in ("42", True, False, -1, 3.7):
            st = self._parse(self._full_prepared(
                patch={"round_seq": 1, "rounds": bad}))
            self.assertEqual(st.kind, self.tick.PENDING_BAD_STATE_PATCH,
                             "rounds=%r 必须被拒" % (bad,))

    def test_a8_top_round_seq_bad_types_rejected(self):
        """顶层 round_seq 为 bool / 字符串 / 负数 → BAD_STATE_PATCH。"""
        for bad in (True, "10", -1, None, 3.5):
            pr = self._full_prepared(round_seq=1)
            pr["round_seq"] = bad
            st = self._parse(pr)
            self.assertEqual(st.kind, self.tick.PENDING_BAD_STATE_PATCH,
                             "round_seq=%r 必须被拒" % (bad,))

    def test_a9_inconsistent_round_seq_rejected(self):
        """顶层与 patch 的 round_seq 不等（两个方向）→ BAD_STATE_PATCH。"""
        for top, patch_seq in ((10, 20), (20, 10)):
            pr = self._full_prepared(
                round_seq=top,
                patch={"round_seq": patch_seq, "rounds": 1})
            st = self._parse(pr)
            self.assertEqual(st.kind, self.tick.PENDING_BAD_STATE_PATCH,
                             "top=%r patch=%r 必须被拒" % (top, patch_seq))

    def test_a10_valid_full_passes(self):
        """合法完整 prepared → VALID_FULL。"""
        st = self._parse(self._full_prepared(round_seq=8,
                                             patch={"round_seq": 8, "rounds": 6}))
        self.assertEqual(st.kind, self.tick.PENDING_VALID_FULL)

    def test_a11_valid_min_passes(self):
        """最小版 pending 只含 {rid, round_seq, events} → VALID_MIN。"""
        st = self._parse(self._min_prepared(round_seq=3))
        self.assertEqual(st.kind, self.tick.PENDING_VALID_MIN)

    def test_a12_min_bad_round_seq_rejected(self):
        """最小版顶层 round_seq 非法 → BAD_STATE_PATCH（不因为是 MIN 就放过）。"""
        for bad in (True, "3", -1, None):
            st = self._parse({"rid": "r1", "round_seq": bad, "events": []})
            self.assertEqual(st.kind, self.tick.PENDING_BAD_STATE_PATCH,
                             "min round_seq=%r 必须被拒" % (bad,))

    def test_a13_parse_rejection_leaves_files_untouched(self):
        """非法 pending：state 与 pending 字节都不变，且无 tmp 残留。"""
        self._seed_state(round_seq=1, rounds=1)
        self._write_pending(self._full_prepared(
            round_seq=10, patch={"round_seq": 20, "rounds": 1}))
        before_state = _md5(self.p["state"])
        before_pending = _md5(self.p["pending"])

        st = self.tick.read_pending_strict(self.p["pending"])
        self.assertEqual(st.kind, self.tick.PENDING_BAD_STATE_PATCH)
        self._assert_untouched(before_state, before_pending)
        self.assertEqual(
            sorted(x for x in os.listdir(self.inner) if x.endswith(".tmp")), [])

    def test_a14_bad_state_patch_not_recoverable(self):
        """BAD_STATE_PATCH 不在 PENDING_RECOVERABLE 里，必须硬停。"""
        self.assertNotIn(self.tick.PENDING_BAD_STATE_PATCH,
                         self.tick.PENDING_RECOVERABLE)

    # ================================================================
    # B 组：commit.commit 入口拒绝（六产物字节不变）
    # ================================================================

    def _six_artifacts(self):
        """六步产物对应的落盘文件。

        step_attempt 不是独立文件，它写进 events.jsonl，
        所以 attempt 的变化由 events 的 MD5 一并覆盖。
        """
        return [self.p["events"], self.p["probe"], self.p["self"],
                self.p["log"], self.p["state"]]

    def _snapshot_six(self):
        return [_md5(x) for x in self._six_artifacts()]

    def _base_six(self):
        """先用合法 prepared 跑一次，造出六产物作为基线。"""
        self._seed_state(round_seq=0, rounds=0)
        commit.commit(self.p, self._full_prepared(round_seq=1), lock_token=self._lock_token)

    def test_b1_patch_omitted_commits_without_touching_state(self):
        """patch 缺失：提交成功，但 state 不被 patch 改写。"""
        self._seed_state(round_seq=0, rounds=7)
        commit.commit(self.p, self._full_prepared(round_seq=1, patch="omit"), lock_token=self._lock_token)
        st = self._json(self.p["state"])
        self.assertEqual(st["rounds"], 7, "缺 patch 时 rounds 不得被改")
        self.assertEqual(st["round_seq"], 0, "缺 patch 时 round_seq 不得被改")

    def test_b2_empty_patch_commits_without_touching_state(self):
        """空 dict patch：同上。"""
        self._seed_state(round_seq=0, rounds=7)
        commit.commit(self.p, self._full_prepared(round_seq=1, patch={}), lock_token=self._lock_token)
        st = self._json(self.p["state"])
        self.assertEqual(st["rounds"], 7)
        self.assertEqual(st["round_seq"], 0)

    def test_b3_entry_rejects_and_leaves_six_artifacts_untouched(self):
        """非法 patch 在入口被拒：六产物字节全部不变。

        这条是 BATCH-7 的核心断言——拒绝必须发生在第一步之前，
        不能出现「前五步已写、第六步才失败」的半截提交。
        """
        self._base_six()
        before = self._snapshot_six()
        bad_cases = [
            None, "abc", [], {"rounds": 1}, {"round_seq": 1},
            {"round_seq": 1, "rounds": 1, "evil": 1},
            {"round_seq": 1, "rounds": "42"},
            {"round_seq": 1, "rounds": True},
            {"round_seq": 1, "rounds": -1},
            {"round_seq": 1, "rounds": 3.7},
        ]
        for bad in bad_cases:
            pr = self._full_prepared(round_seq=1)
            pr["state_patch"] = bad
            with self.assertRaises(ValueError, msg="patch=%r 必须被拒" % (bad,)):
                commit.commit(self.p, pr, lock_token=self._lock_token)
            self.assertEqual(self._snapshot_six(), before,
                             "patch=%r 被拒后六产物必须字节不变" % (bad,))

    def test_b4_entry_rejects_inconsistent_round_seq(self):
        """顶层与 patch 的 round_seq 不等 → 入口 ValueError，六产物不变。"""
        self._base_six()
        before = self._snapshot_six()
        pr = self._full_prepared(round_seq=1,
                                 patch={"round_seq": 2, "rounds": 1})
        with self.assertRaises(ValueError):
            commit.commit(self.p, pr, lock_token=self._lock_token)
        self.assertEqual(self._snapshot_six(), before)

    def test_b5_entry_rejects_bad_top_round_seq(self):
        """顶层 round_seq 非法 → 入口 ValueError（即使 patch 合法）。"""
        self._base_six()
        before = self._snapshot_six()
        for bad in (True, "1", -1, None):
            pr = self._full_prepared(round_seq=1, patch={})
            pr["round_seq"] = bad
            with self.assertRaises(ValueError, msg="round_seq=%r" % (bad,)):
                commit.commit(self.p, pr, lock_token=self._lock_token)
        self.assertEqual(self._snapshot_six(), before)

    # ================================================================
    # C 组：step_state 边界拒绝（state 不变 + 无 tmp 残留）
    # ================================================================

    def test_c1_step_state_rejects_bad_patch(self):
        """直接调 step_state 传非法 patch：写盘前 ValueError，state 字节不变。"""
        self._seed_state(round_seq=4, rounds=7)
        before = _md5(self.p["state"])
        bad_cases = [None, "abc", [], {"rounds": 1}, {"round_seq": 1},
                     {"round_seq": 1, "rounds": True},
                     {"round_seq": 1, "rounds": "9"}]
        for bad in bad_cases:
            pr = {"rid": "r1", "round_seq": 1, "state_patch": bad}
            with self.assertRaises(ValueError, msg="patch=%r" % (bad,)):
                commit.step_state(self.p, pr)
            self.assertEqual(_md5(self.p["state"]), before,
                             "patch=%r 被拒后 state 必须字节不变" % (bad,))
        self.assertEqual(
            sorted(x for x in os.listdir(self.inner) if x.endswith(".tmp")), [],
            "边界拒绝不得留下 tmp")

    def test_c2_step_state_rejects_inconsistent(self):
        """直接调 step_state，顶层与 patch 不一致 → ValueError。"""
        self._seed_state(round_seq=4, rounds=7)
        before = _md5(self.p["state"])
        pr = {"rid": "r1", "round_seq": 5,
              "state_patch": {"round_seq": 6, "rounds": 8}}
        with self.assertRaises(ValueError):
            commit.step_state(self.p, pr)
        self.assertEqual(_md5(self.p["state"]), before)

    def test_c3_step_state_accepts_legal(self):
        """合法 patch 正常写入。"""
        self._seed_state(round_seq=4, rounds=7)
        commit.step_state(self.p,
                          {"rid": "r1", "round_seq": 5,
                           "state_patch": {"round_seq": 5, "rounds": 8}})
        st = self._json(self.p["state"])
        self.assertEqual(st["round_seq"], 5)
        self.assertEqual(st["rounds"], 8)

    def test_c4_step_state_accepts_missing_patch(self):
        """patch 缺失：正常返回且不改 state。"""
        self._seed_state(round_seq=4, rounds=7)
        before = self._json(self.p["state"]).copy()
        commit.step_state(self.p, {"rid": "r1", "round_seq": 5})
        self.assertEqual(self._json(self.p["state"]), before)

    # ================================================================
    # D 组：tick.py 事件 round_seq 强制赋值（R1）
    # ================================================================

    def test_d1_model_supplied_round_seq_is_overridden(self):
        """模型在事件里自带 round_seq=999 → 落盘时被程序轮次号覆盖。

        走真实 run_round 路径：模型返回的事件经 validate_ops 原样保留，
        再由 tick.py 的强制赋值改写 round_seq。
        """
        self._seed_state(round_seq=0, rounds=0)
        self._seed_open_task()

        def model_fn(*a, **k):
            return {"events": [{"op": "defer", "id": "t1",
                                "round_seq": 999}]}

        out = self.tick.run_round(self._cfg(), model_fn, lock_token=self._lock_token)
        self.assertNotIn("stopped", out)

        recs, _ = events.read_records(self.p["events"], repair=False)
        deferred = [r for r in recs if r.get("op") == "defer"]
        self.assertEqual(len(deferred), 1, "应写入一条 defer")
        self.assertEqual(deferred[0]["round_seq"], 1,
                         "模型给的 999 必须被本轮真实轮次号覆盖")

    def test_d2_model_without_round_seq_still_gets_real_value(self):
        """模型不带 round_seq → 仍写入真实轮次号（与改动前一致）。"""
        self._seed_state(round_seq=0, rounds=0)
        self._seed_open_task()

        def model_fn(*a, **k):
            return {"events": [{"op": "defer", "id": "t1"}]}

        self.tick.run_round(self._cfg(), model_fn, lock_token=self._lock_token)
        recs, _ = events.read_records(self.p["events"], repair=False)
        deferred = [r for r in recs if r.get("op") == "defer"]
        self.assertEqual(len(deferred), 1)
        self.assertEqual(deferred[0]["round_seq"], 1)


# ============================================================
# H-1b / BATCH-8：extra_state / extra 收口（两个拒绝边界）
# ============================================================

class TestH1bBatch8ExtraRejected(unittest.TestCase):
    """extra_state 与 extra 只允许 None：commit 入口 + step_state 边界双重拒绝。

    A 组在 commit() 入口拒绝，验证五个落盘文件字节不变——拒绝先于任何一步。
    B 组直接调 step_state()、完全不经过 commit()，验证边界独立有效。
    D 组验证省略参数与显式 None 行为一致。

    extra 与 extra_state 在新契约下都只接受 None：0 / "" / [] / False
    虽然都是假值，但不是 None，一律拒绝。旧代码用 if extra: 做真值判断，
    这些假值会被静默跳过；收紧之后它们不再等价于「没传」。
    """

    _safe_dirs = []

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="bplus-b8-")
        self.inner = os.path.join(self.d, "inner")
        os.makedirs(self.inner)
        os.environ["ICARUS_INNER"] = self.inner
        import tick
        importlib.reload(tick)
        self.tick = tick
        self.p = tick.paths()
        self._orig_crash = commit.CRASH_HOOK
        commit.CRASH_HOOK = None

        # 第 0 批锁凭据适配：run_round/commit 需要 acquire_lock 签发的凭据
        self._lock_token = commit.acquire_lock(
            os.path.join(self.inner, "tick.lock"))
    def tearDown(self):
        # 第 0 批锁凭据适配：先释放锁，再清理临时目录
        if getattr(self, "_lock_token", None) is not None:
            commit.release_lock(self._lock_token)
            self._lock_token = None
        commit.CRASH_HOOK = self._orig_crash
        safe = tempfile.mkdtemp(prefix="bplus-b8-safe-")
        os.environ["ICARUS_INNER"] = safe
        self._safe_dirs.append(safe)
        import tick
        importlib.reload(tick)
        shutil.rmtree(self.d, ignore_errors=True)

    @classmethod
    def tearDownClass(cls):
        for s in cls._safe_dirs:
            shutil.rmtree(s, ignore_errors=True)
        cls._safe_dirs = []

    # ---------- 构造工具 ----------

    def _json(self, p):
        with open(p, "rb") as f:
            return json.loads(f.read().decode("utf-8"))

    def _seed_state(self, round_seq=0, rounds=0):
        with open(self.p["state"], "w", encoding="utf-8") as f:
            json.dump({"round_seq": round_seq, "rounds": rounds,
                       "consecutive_rejects": 0}, f,
                      ensure_ascii=False, sort_keys=True)

    def _full_prepared(self, round_seq=1):
        return {"rid": "r1", "round_seq": round_seq,
                "attempted_ids": ["t1"],
                "events": [{"v": 1, "eid": "e1", "rid": "r1", "op": "create",
                            "id": "t1", "t": "2026-12-09 00:00",
                            "round_seq": round_seq}],
                "probe": {"rid": "r1", "round_seq": round_seq, "note": "p"},
                "self_text": "self-body",
                "log_entry": "\n## x · rid:r1\n\n- create t1\n",
                "state_patch": {"round_seq": round_seq, "rounds": 1}}

    def _artifacts(self):
        """五步落盘文件；step_attempt 写进 events.jsonl，由 events 一并覆盖。"""
        return [self.p["events"], self.p["probe"], self.p["self"],
                self.p["log"], self.p["state"]]

    def _snapshot(self):
        return [_md5(x) for x in self._artifacts()]

    def _base(self):
        self._seed_state(round_seq=0, rounds=0)
        commit.commit(self.p, self._full_prepared(round_seq=1), lock_token=self._lock_token)

    def _no_tmp(self):
        return sorted(x for x in os.listdir(self.inner) if x.endswith(".tmp"))

    # ================================================================
    # A 组：commit() 入口拒绝（五个产物字节不变）
    # ================================================================

    def test_a1_extra_state_empty_dict_rejected(self):
        """extra_state={} 在入口被拒，五个产物字节全部不变。"""
        self._base()
        before = self._snapshot()
        with self.assertRaises(TypeError):
            commit.commit(self.p, self._full_prepared(round_seq=2),
                          extra_state={}, lock_token=self._lock_token)
        self.assertEqual(self._snapshot(), before,
                         "空 dict 被拒后五个产物必须字节不变")

    def test_a2_extra_state_nonempty_dict_rejected(self):
        """extra_state={"x":1} 在入口被拒，五个产物字节全部不变。"""
        self._base()
        before = self._snapshot()
        with self.assertRaises(TypeError):
            commit.commit(self.p, self._full_prepared(round_seq=2),
                          extra_state={"x": 1}, lock_token=self._lock_token)
        self.assertEqual(self._snapshot(), before)

    def test_a3_extra_state_falsy_values_rejected(self):
        """0 / "" / [] / False 都不是 None，同样在入口被拒。"""
        self._base()
        before = self._snapshot()
        for bad in (0, "", [], False):
            with self.assertRaises(TypeError,
                                   msg="extra_state=%r 必须被拒" % (bad,)):
                commit.commit(self.p, self._full_prepared(round_seq=2),
                              extra_state=bad, lock_token=self._lock_token)
            self.assertEqual(self._snapshot(), before,
                             "extra_state=%r 被拒后五个产物必须字节不变" % (bad,))

    def test_a4_extra_state_none_explicit_is_accepted(self):
        """显式传 None：正常跑六步。"""
        self._seed_state(round_seq=0, rounds=0)
        done = commit.commit(self.p, self._full_prepared(round_seq=1),
                             extra_state=None, lock_token=self._lock_token)
        self.assertEqual(done["state"], 1, "第六步应正常返回 1")
        self.assertEqual(self._json(self.p["state"])["round_seq"], 1)

    def test_a5_extra_state_omitted_is_accepted(self):
        """不传第三参：正常跑六步。"""
        self._seed_state(round_seq=0, rounds=0)
        done = commit.commit(self.p, self._full_prepared(round_seq=1), lock_token=self._lock_token)
        self.assertEqual(done["state"], 1)
        self.assertEqual(self._json(self.p["state"])["round_seq"], 1)

    # ================================================================
    # B 组：step_state() 边界拒绝（完全不经过 commit）
    # ================================================================

    def test_b1_extra_empty_dict_rejected_by_step_state(self):
        """绕过 commit() 直接调 step_state，extra={} 被拒。

        state 字节不变，且不产生 tmp —— 拒绝发生在 _crash / _read_json /
        _atomic_write 全部之前。
        """
        self._seed_state(round_seq=4, rounds=7)
        before = _md5(self.p["state"])
        pr = {"rid": "r1", "round_seq": 5,
              "state_patch": {"round_seq": 5, "rounds": 8}}
        with self.assertRaises(TypeError):
            commit.step_state(self.p, pr, {})
        self.assertEqual(_md5(self.p["state"]), before,
                         "被拒后 state 必须字节不变")
        self.assertEqual(self._no_tmp(), [], "边界拒绝不得留下 tmp")

    def test_b2_extra_nonempty_dict_rejected_by_step_state(self):
        """绕过 commit() 直接调 step_state，extra={"x":1} 被拒。"""
        self._seed_state(round_seq=4, rounds=7)
        before = _md5(self.p["state"])
        pr = {"rid": "r1", "round_seq": 5,
              "state_patch": {"round_seq": 5, "rounds": 8}}
        with self.assertRaises(TypeError):
            commit.step_state(self.p, pr, {"x": 1})
        self.assertEqual(_md5(self.p["state"]), before)
        self.assertEqual(self._no_tmp(), [])

    def test_b3_extra_falsy_values_rejected_by_step_state(self):
        """0 / "" / [] / False 在边界同样被拒。"""
        self._seed_state(round_seq=4, rounds=7)
        before = _md5(self.p["state"])
        pr = {"rid": "r1", "round_seq": 5,
              "state_patch": {"round_seq": 5, "rounds": 8}}
        for bad in (0, "", [], False):
            with self.assertRaises(TypeError, msg="extra=%r 必须被拒" % (bad,)):
                commit.step_state(self.p, pr, bad)
            self.assertEqual(_md5(self.p["state"]), before,
                             "extra=%r 被拒后 state 必须字节不变" % (bad,))
        self.assertEqual(self._no_tmp(), [])

    def test_b4_extra_none_explicit_is_accepted(self):
        """显式 extra=None：正常写入。"""
        self._seed_state(round_seq=4, rounds=7)
        commit.step_state(self.p,
                          {"rid": "r1", "round_seq": 5,
                           "state_patch": {"round_seq": 5, "rounds": 8}},
                          None)
        st = self._json(self.p["state"])
        self.assertEqual(st["round_seq"], 5)
        self.assertEqual(st["rounds"], 8)

    def test_b5_extra_omitted_is_accepted(self):
        """不传 extra：正常写入。"""
        self._seed_state(round_seq=4, rounds=7)
        commit.step_state(self.p,
                          {"rid": "r1", "round_seq": 5,
                           "state_patch": {"round_seq": 5, "rounds": 8}})
        st = self._json(self.p["state"])
        self.assertEqual(st["round_seq"], 5)
        self.assertEqual(st["rounds"], 8)

    # ================================================================
    # D 组：省略参数与显式 None 行为一致
    # ================================================================

    # events.jsonl 里跨运行不稳定的字段。排除且仅排除这两个：
    #   eid —— attempt 记录由 new_eid()（uuid4）生成，两趟几乎必然不同；
    #   t   —— attempt 记录由 now_str() 生成，精度只到分钟，两趟可能相同
    #          也可能不同，属于不确定，不承载语义。
    # 其余字段（v/rid/op/id/round_seq 以及将来新增的任何字段）全部纳入。
    _VOLATILE_EVENT_KEYS = ("eid", "t")

    def _event_shape(self, recs):
        """把事件记录序列压成可比较的形状，保持原有顺序。

        每条记录先断言 v 等于 events.V —— 那验的是「版本号写对了」，
        不是「两趟互相相等」。用排除法而非白名单：将来事件新增稳定字段
        会自动纳入比较；白名单会静默漏掉。字段值本身参与比较，不做
        repr 字符串化。
        """
        shapes = []
        for r in recs:
            self.assertEqual(r.get("v"), events.V,
                             "事件版本必须等于 events.V")
            shapes.append(tuple(sorted(
                (k, val) for k, val in r.items()
                if k not in self._VOLATILE_EVENT_KEYS)))
        return shapes

    def test_d1_commit_omitted_equals_explicit_none(self):
        """commit() 省略第三参与显式 None 产出一致。

        probe / self / log / state 四个文件逐字节相同。
        events.jsonl 按记录顺序逐条比较：排除且仅排除 eid 与 t 两个动态
        字段，其余字段全部纳入，用值本身比较。

        为什么不比 eid / t：见 _VOLATILE_EVENT_KEYS 的注释。
        为什么用排除法：白名单会在将来新增稳定字段时静默漏比。
        """

        def one_run(explicit_none):
            # 本测试会重建 inner/，旧 token 指向的 tick.lock 已随目录删除，
            # 必须重新签发（不能复用 setUp 里那一份）。
            if getattr(self, "_lock_token", None) is not None:
                try:
                    commit.release_lock(self._lock_token)
                except Exception:
                    pass
                self._lock_token = None
            shutil.rmtree(self.inner, ignore_errors=True)
            os.makedirs(self.inner)
            self._lock_token = commit.acquire_lock(
                os.path.join(self.inner, "tick.lock"))
            self._seed_state(round_seq=0, rounds=0)
            pr = self._full_prepared(round_seq=1)
            if explicit_none:
                done = commit.commit(self.p, pr, extra_state=None, lock_token=self._lock_token)
            else:
                done = commit.commit(self.p, pr, lock_token=self._lock_token)
            md5s = {n: _md5(self.p[n])
                    for n in ("probe", "self", "log", "state")}
            recs, _ = events.read_records(self.p["events"], repair=False)
            return done, md5s, self._event_shape(recs)

        done_a, md5_a, shape_a = one_run(False)
        done_b, md5_b, shape_b = one_run(True)

        self.assertEqual(done_a, done_b, "两趟六步的返回结构必须一致")
        self.assertEqual(md5_a, md5_b,
                         "probe / self / log / state 必须逐字节一致")
        self.assertEqual(shape_a, shape_b,
                         "events 的记录序列必须逐条一致（仅排除 eid / t）")

    def test_d2_step_state_omitted_equals_explicit_none(self):
        """step_state() 省略与显式 None 写出的 state 完全一致。"""
        body = {"rid": "r1", "round_seq": 5,
                "state_patch": {"round_seq": 5, "rounds": 8}}

        self._seed_state(round_seq=4, rounds=7)
        commit.step_state(self.p, dict(body))
        omitted = _md5(self.p["state"])

        self._seed_state(round_seq=4, rounds=7)
        commit.step_state(self.p, dict(body), None)
        explicit = _md5(self.p["state"])

        self.assertEqual(omitted, explicit)


# ============================================================
# H-1b / BATCH-9：原子写的 tmp 所有权与异常优先级
# ============================================================

class TestH1bBatch9AtomicWriteOwnership(unittest.TestCase):
    """commit._atomic_write 与 tick.atomic_json 的 tmp 所有权语义。

    两组共用同一套用例（subTest 参数化），验证两个函数行为一致：
      created 只在 open 成功后才置真；open 失败时磁盘上遗留的 tmp 不属于
      本次，必须原样保留；本次已接管的 tmp 在任何后续失败路径上都要清理；
      清理失败只输出诊断，绝不覆盖原始的写入 / fsync / replace 异常。

    这些用例证明的是异常路径上的所有权判定与异常优先级，不是断电行为。
    """

    def setUp(self):
        from unittest import mock          # noqa: F401  局部引入，供各用例使用
        self.mock = mock
        self.d = tempfile.mkdtemp(prefix="bplus-b9-")
        self.path = os.path.join(self.d, "state.json")
        self.tmp = self.path + ".tmp"
        import tick
        self.tick = tick

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def _writers(self):
        """(名字, 可调用, 该函数期望的第二参数)。"""
        return [("commit._atomic_write", commit._atomic_write, "payload"),
                ("tick.atomic_json", self.tick.atomic_json, {"a": 1})]

    def _desc(self):
        return "正式文件走的是同一个 .tmp 名字"

    # ---------- open 本身失败 ----------

    def test_t1_open_failure_keeps_preexisting_tmp(self):
        """open 失败时，磁盘上遗留的 tmp 是别人的，不能删。"""
        real_open = open
        for name, fn, arg in self._writers():
            with self.subTest(writer=name):
                with open(self.tmp, "w", encoding="utf-8") as f:
                    f.write("legacy")

                def fake_open(p, *a, **k):
                    if str(p) == self.tmp:
                        raise PermissionError(13, "denied")
                    return real_open(p, *a, **k)

                with self.mock.patch("builtins.open", fake_open):
                    with self.assertRaises(PermissionError):
                        fn(self.path, arg)

                self.assertTrue(os.path.exists(self.tmp),
                                "open 失败不得删除已存在的 tmp")
                with open(self.tmp, encoding="utf-8") as f:
                    self.assertEqual(f.read(), "legacy",
                                     "遗留 tmp 内容必须原样保留")
                os.remove(self.tmp)

    # ---------- 写入失败 ----------

    def test_t2_write_failure_cleans_own_tmp(self):
        """open 已成功、write 失败：本次接管的 tmp 必须清理。"""
        real_open = open

        class BadFile(object):
            def __init__(self, p):
                self._f = real_open(p, "w", encoding="utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *a):
                self._f.close()
                return False

            def write(self, s):
                raise OSError(28, "No space left on device")

            def flush(self):
                self._f.flush()

            def fileno(self):
                return self._f.fileno()

        for name, fn, arg in self._writers():
            with self.subTest(writer=name):
                def fake_open(p, *a, **k):
                    if str(p) == self.tmp:
                        return BadFile(p)
                    return real_open(p, *a, **k)

                with self.mock.patch("builtins.open", fake_open):
                    with self.assertRaises(OSError) as ctx:
                        fn(self.path, arg)

                self.assertEqual(ctx.exception.errno, 28)
                self.assertFalse(os.path.exists(self.tmp),
                                 "本次已接管的 tmp 必须被清理")
                self.assertFalse(os.path.exists(self.path),
                                 "失败时不得留下正式文件")

    # ---------- fsync 失败 ----------

    def test_t3_fsync_failure_cleans_own_tmp(self):
        """fsync 失败：本次接管的 tmp 必须清理，原异常上抛。"""
        for name, fn, arg in self._writers():
            with self.subTest(writer=name):
                def fake_fsync(fd):
                    raise OSError(5, "Input/output error")

                with self.mock.patch("os.fsync", fake_fsync):
                    with self.assertRaises(OSError) as ctx:
                        fn(self.path, arg)

                self.assertEqual(ctx.exception.errno, 5)
                self.assertFalse(os.path.exists(self.tmp))
                self.assertFalse(os.path.exists(self.path))

    # ---------- replace 失败 ----------

    def test_t4_replace_failure_cleans_own_tmp(self):
        """replace 失败：tmp 仍在，本次接管的必须清理。"""
        for name, fn, arg in self._writers():
            with self.subTest(writer=name):
                def fake_replace(a, b):
                    raise OSError(18, "Invalid cross-device link")

                with self.mock.patch("os.replace", fake_replace):
                    with self.assertRaises(OSError) as ctx:
                        fn(self.path, arg)

                self.assertEqual(ctx.exception.errno, 18)
                self.assertFalse(os.path.exists(self.tmp))
                self.assertFalse(os.path.exists(self.path))

    # ---------- 清理失败 ----------

    def test_t5_cleanup_failure_does_not_mask_original(self):
        """清理抛 OSError 时，抛出的仍是 replace 的原始异常对象。"""
        import contextlib
        original = OSError(18, "original replace failure")

        def fake_replace(a, b):
            raise original

        def fake_remove(p):
            raise OSError(13, "cleanup denied")

        buf = io.StringIO()
        for name, fn, arg in self._writers():
            with self.subTest(writer=name):
                buf.truncate(0)
                buf.seek(0)
                with self.mock.patch("os.replace", fake_replace), \
                        self.mock.patch("os.remove", fake_remove), \
                        contextlib.redirect_stderr(buf):
                    with self.assertRaises(OSError) as ctx:
                        fn(self.path, arg)

                self.assertIs(ctx.exception, original,
                              "清理失败不得覆盖原始异常")
                self.assertEqual(ctx.exception.errno, 18,
                                 "errno 必须是 replace 的那个")
                self.assertIn("失败", buf.getvalue(),
                              "清理失败应留下简短 stderr 诊断")
                self.assertTrue(os.path.exists(self.tmp),
                                "清理失败后 tmp 仍存在，属预期")
                os.remove(self.tmp)

    # ---------- replace 成功后目录确认失败 ----------

    def test_t6_dir_sync_failure_after_replace_is_not_masked(self):
        """replace 已成功、tmp 已不在：清理走 FileNotFoundError 分支，不覆盖。"""
        def fake_sync(p):
            raise OSError(5, "dir sync failed")

        for name, fn, arg in self._writers():
            with self.subTest(writer=name):
                with self.mock.patch("events.ensure_dir_synced", fake_sync):
                    with self.assertRaises(OSError) as ctx:
                        fn(self.path, arg)

                self.assertEqual(ctx.exception.errno, 5)
                self.assertTrue(os.path.exists(self.path),
                                "replace 已成功，正式文件应在")
                self.assertFalse(os.path.exists(self.tmp))
                os.remove(self.path)

    # ---------- 正常路径 ----------

    def test_t7_normal_path_leaves_no_tmp(self):
        """正常路径：正式文件就位，tmp 不残留。"""
        for name, fn, arg in self._writers():
            with self.subTest(writer=name):
                fn(self.path, arg)
                self.assertTrue(os.path.exists(self.path))
                self.assertFalse(os.path.exists(self.tmp),
                                 "正常路径不得残留 tmp")
                os.remove(self.path)


# ============================================================
# H-1b / P1：state.json 严格读取
# ============================================================

class TestH1bP1StateStrict(unittest.TestCase):
    """state.json 缺失/损坏时的 fail-closed 行为。

    核心判据（与 manage._load_state_for_resume 一致）：
      * 文件存在但解析失败 / 顶层非 dict → 一律停止
      * 文件不存在 → 只有 events / rejects / pending 三个来源共同证明
        「无历史轮次」时才允许初始化为 {}；有历史或有 pending 就停止
      * 恢复路径（require_evidence=False）允许 state 合法缺失，
        因为 pending 本身携带 round_seq；但只要文件存在仍必须合法

    每个失败场景都验证四件事：不覆盖原 state、不产生提交副作用、
    不推进 round_seq、不删除 pending。
    """

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="bplus-p1s-")
        self.inner = os.path.join(self.d, "inner")
        os.makedirs(self.inner)
        self.p = {
            "events": os.path.join(self.inner, "thoughts.events.jsonl"),
            "probe": os.path.join(self.inner, "probe.jsonl"),
            "self": os.path.join(self.inner, "self.md"),
            "log": os.path.join(self.inner, "log.md"),
            "state": os.path.join(self.inner, "state.json"),
            "rejects": os.path.join(self.inner, "rejects.jsonl"),
        }
        self.pending = os.path.join(self.inner, "pending.json")

        # 第 0 批锁凭据适配：run_round/commit 需要 acquire_lock 签发的凭据
        self._lock_token = commit.acquire_lock(
            os.path.join(self.inner, "tick.lock"))
    def tearDown(self):
        # 第 0 批锁凭据适配：先释放锁，再清理临时目录
        if getattr(self, "_lock_token", None) is not None:
            commit.release_lock(self._lock_token)
            self._lock_token = None
        shutil.rmtree(self.d, ignore_errors=True)

    # ---------- 辅助 ----------

    def _md5(self, path):
        import hashlib
        if not os.path.exists(path):
            return None
        with open(path, "rb") as f:
            return hashlib.md5(f.read()).hexdigest()

    def _snapshot(self):
        """五个提交产物的 (存在, md5) 快照，外加 pending 的存在性。"""
        snap = {}
        for k in ("events", "probe", "self", "log", "state", "rejects"):
            snap[k] = self._md5(self.p[k])
        snap["pending"] = os.path.exists(self.pending)
        return snap

    def _write(self, path, text):
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def _seed_events(self, seq):
        self._write(self.p["events"], json.dumps(
            {"op": "create", "id": "t1", "rid": "r0", "round_seq": seq,
             "v": 1, "eid": "e1", "t": "2026-12-09 00:00"}) + "\n")

    def _seed_rejects(self, seq):
        self._write(self.p["rejects"], json.dumps(
            {"rid": "r9", "round_seq": seq, "kind": "reject",
             "reason": "x", "t": "2026-12-09 00:00"}) + "\n")

    def _full_prepared(self, round_seq=1):
        return {
            "rid": "r1", "round_seq": round_seq,
            "attempted_ids": ["t1"],
            "events": [{"op": "create", "id": "t1", "rid": "r1",
                        "round_seq": round_seq, "v": 1, "eid": "e1",
                        "t": "2026-12-09 00:00"}],
            "probe": {"round": 1, "probe": "p", "rid": "r1"},
            "self_text": "# self",
            "log_entry": "\n## log rid:r1\n\n- create t1\n",
            "state_patch": {"round_seq": round_seq, "rounds": 1},
        }

    # ---------- A 组：read_state_strict 单元 ----------

    def test_a1_parse_error_always_fails(self):
        """JSON 语法损坏：两种模式都 fail-closed。"""
        self._write(self.p["state"], "{not json")
        before = self._md5(self.p["state"])
        for ev in (True, False):
            with self.subTest(require_evidence=ev):
                st, kind, detail = commit.read_state_strict(
                    self.p, require_evidence=ev)
                self.assertIsNone(st)
                self.assertEqual(kind, commit.STATE_PARSE_ERROR)
                self.assertIn("无法解析", detail)
        self.assertEqual(self._md5(self.p["state"]), before,
                         "读取失败不得修改原 state")

    def test_a2_top_level_not_dict_always_fails(self):
        """顶层不是 dict：两种模式都 fail-closed。"""
        for payload in ("[1, 2, 3]", '"str"', "123", "null"):
            with self.subTest(payload=payload):
                self._write(self.p["state"], payload)
                for ev in (True, False):
                    st, kind, detail = commit.read_state_strict(
                        self.p, require_evidence=ev)
                    self.assertIsNone(st)
                    self.assertEqual(kind, commit.STATE_NOT_DICT)
                    self.assertIn("顶层不是对象", detail)

    def test_a3_absent_with_empty_ledger_is_allowed(self):
        """文件不存在 + 账本全空：允许初始化成 {}。"""
        st, kind, _ = commit.read_state_strict(self.p)
        self.assertEqual(kind, commit.STATE_ABSENT)
        self.assertEqual(st, {})

    def test_a4_absent_but_events_has_history_stops(self):
        """文件不存在但 events 有历史轮次：不得初始化。"""
        self._seed_events(7)
        st, kind, detail = commit.read_state_strict(self.p)
        self.assertIsNone(st)
        self.assertEqual(kind, commit.STATE_HISTORY_EXISTS)
        self.assertIn("7", detail)

    def test_a5_absent_but_rejects_has_history_stops(self):
        """文件不存在但 rejects 有历史轮次：不得初始化。"""
        self._seed_rejects(5)
        st, kind, detail = commit.read_state_strict(self.p)
        self.assertIsNone(st)
        self.assertEqual(kind, commit.STATE_HISTORY_EXISTS)
        self.assertIn("5", detail)

    def test_a6_absent_but_pending_exists_stops(self):
        """文件不存在但 pending 存在：不得初始化。"""
        self._write(self.pending, "{}")
        st, kind, detail = commit.read_state_strict(self.p)
        self.assertIsNone(st)
        self.assertEqual(kind, commit.STATE_PENDING_EXISTS)
        self.assertIn("pending", detail)

    def test_a7_recovery_mode_allows_absent_state(self):
        """恢复路径（require_evidence=False）允许 state 合法缺失。"""
        self._seed_events(3)
        self._write(self.pending, "{}")
        st, kind, _ = commit.read_state_strict(self.p, require_evidence=False)
        self.assertEqual(kind, commit.STATE_ABSENT)
        self.assertEqual(st, {})

    def test_a8_valid_state_is_ok(self):
        """合法 dict：原样返回。"""
        self._write(self.p["state"], json.dumps({"round_seq": 4, "rounds": 9}))
        st, kind, _ = commit.read_state_strict(self.p)
        self.assertEqual(kind, commit.STATE_OK)
        self.assertEqual(st, {"round_seq": 4, "rounds": 9})

    # ---------- B 组：commit.commit 入口预检 ----------

    def test_b1_commit_stops_before_any_side_effect_on_parse_error(self):
        """commit 入口发现 state 损坏：前五步一个字节都不写。"""
        self._write(self.p["state"], "{broken")
        before = self._snapshot()
        with self.assertRaises(commit.StateUnsafe) as ctx:
            commit.commit(self.p, self._full_prepared(1), lock_token=self._lock_token)
        self.assertIn("STATE_PARSE_ERROR", str(ctx.exception))
        self.assertEqual(self._snapshot(), before,
                         "失败路径不得产生 events/probe/self/log 副作用")

    def test_b2_commit_stops_on_top_level_not_dict(self):
        """commit 入口发现顶层非 dict：同样零副作用。"""
        self._write(self.p["state"], "[1,2]")
        before = self._snapshot()
        with self.assertRaises(commit.StateUnsafe) as ctx:
            commit.commit(self.p, self._full_prepared(1), lock_token=self._lock_token)
        self.assertIn("STATE_NOT_DICT", str(ctx.exception))
        self.assertEqual(self._snapshot(), before)

    # ---------- C 组：step_state 直接调用 ----------

    def test_c1_step_state_direct_call_stops_on_broken_state(self):
        """绕过 commit 直接调 step_state：损坏的 state 同样被拦住。"""
        self._write(self.p["state"], "{broken")
        before = self._md5(self.p["state"])
        with self.assertRaises(commit.StateUnsafe):
            commit.step_state(self.p, self._full_prepared(1))
        self.assertEqual(self._md5(self.p["state"]), before,
                         "step_state 失败不得覆盖原 state")

    def test_c2_step_state_still_writes_when_state_valid(self):
        """state 合法时 step_state 正常写入 —— 确认闸没有误伤正常路径。"""
        self._write(self.p["state"], json.dumps(
            {"round_seq": 0, "rounds": 0, "consecutive_rejects": 0}))
        n = commit.step_state(self.p, self._full_prepared(1))
        self.assertEqual(n, 1)
        with open(self.p["state"], encoding="utf-8") as f:
            st = json.load(f)
        self.assertEqual(st["round_seq"], 1)
        self.assertEqual(st["rounds"], 1)
        self.assertEqual(st["consecutive_rejects"], 0,
                         "未被 patch 的字段必须保留，不能被整体覆盖")

    # ---------- D 组：tick 恢复分支 ----------

    def _run_round(self, pending_payload=None):
        """跑一轮。pending_payload 非 None 时先落盘 —— 调用方要在本函数
        之前取快照的话，请自己写 pending 再传 None，避免把「测试写 pending」
        误当成被测代码的副作用。"""
        import tick
        tick.INNER = self.inner
        if pending_payload is not None:
            self._write(self.pending, json.dumps(pending_payload))
        cfg = {"pause_after_consecutive_rejects": 3}
        return tick.run_round(cfg, lambda ctx, c, e: {}, lock_token=self._lock_token)

    def test_d1_valid_min_with_broken_state_stops_and_keeps_pending(self):
        """VALID_MIN + state 损坏：停止，不删 pending，不改 state。"""
        self._write(self.p["state"], "{broken")
        self._write(self.pending, json.dumps({
            "rid": "r1", "round_seq": 1,
            "prepared": {"rid": "r1", "round_seq": 1, "events": []},
            "done": []}))
        before = self._snapshot()
        r = self._run_round()
        self.assertEqual(r.get("stopped"), "state")
        self.assertEqual(r.get("reason"), commit.STATE_PARSE_ERROR)
        self.assertEqual(self._snapshot(), before,
                         "恢复分支失败不得改 state、不得删 pending")

    def test_d2_valid_full_with_broken_state_stops_and_keeps_pending(self):
        """VALID_FULL + state 损坏：停止在 commit 入口，pending 保留。"""
        self._write(self.p["state"], "{broken")
        pr = self._full_prepared(1)
        self._write(self.pending, json.dumps({
            "rid": "r1", "round_seq": 1, "prepared": pr, "done": []}))
        before = self._snapshot()
        r = self._run_round()
        self.assertEqual(r.get("stopped"), "state")
        self.assertEqual(self._snapshot(), before,
                         "提交入口失败不得写任何产物、不得删 pending")

    def test_d3_valid_min_with_absent_state_is_allowed(self):
        """VALID_MIN + state 缺失：这是恢复的正常形态，允许继续。"""
        r = self._run_round({
            "rid": "r1", "round_seq": 1,
            "prepared": {"rid": "r1", "round_seq": 1, "events": []},
            "done": []})
        self.assertNotIn("stopped", r)
        self.assertEqual(r.get("aborted_before_model"), "r1")
        self.assertFalse(os.path.exists(self.pending),
                         "正常作废路径应删除 pending")
        with open(self.p["state"], encoding="utf-8") as f:
            st = json.load(f)
        self.assertEqual(st["round_seq"], 1,
                         "round_seq 必须按 pending 里的值落盘")

    def test_d4_fresh_round_with_broken_state_stops(self):
        """无 pending + state 损坏：开始新一轮前被拦住，零副作用。"""
        import tick
        tick.INNER = self.inner
        before = self._snapshot()
        self._write(self.p["state"], "{broken")
        before = self._snapshot()
        cfg = {"pause_after_consecutive_rejects": 3}
        r = tick.run_round(cfg, lambda ctx, c, e: {}, lock_token=self._lock_token)
        self.assertEqual(r.get("stopped"), "state")
        self.assertEqual(self._snapshot(), before,
                         "新一轮入口失败不得产生任何产物")

    def test_d5_fresh_round_with_absent_state_but_history_stops(self):
        """无 pending、state 缺失、账本有历史：不得初始化，防止撞号。"""
        import tick
        tick.INNER = self.inner
        self._seed_events(7)
        before = self._snapshot()
        cfg = {"pause_after_consecutive_rejects": 3}
        r = tick.run_round(cfg, lambda ctx, c, e: {}, lock_token=self._lock_token)
        self.assertEqual(r.get("stopped"), "state")
        self.assertEqual(r.get("reason"), commit.STATE_HISTORY_EXISTS)
        self.assertEqual(self._snapshot(), before,
                         "不得写 state、不得追加 events")


# ============================================================
# H1b-P1 第二轮：state 字段级校验
# ============================================================

class TestH1bP1R2StateFields(unittest.TestCase):
    """read_state_strict 对已存在 state 的字段级校验。

    判据三件事：
      * 字段缺失合法（{} 是合法初始态，tick 用 .get(k, 0) 补默认）
      * 字段存在则必须是非负整数且非 bool（复用 commit._is_nonneg_int）
      * 未知键放行（保持既有兼容策略，不改）
    """

    BAD_VALUES = [
        ("str", "abc"),
        ("neg", -5),
        ("bool", True),
        ("float", 1.5),
        ("none", None),
        ("list", [1]),
    ]

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="bplus-p1r2-")
        self.inner = os.path.join(self.d, "inner")
        os.makedirs(self.inner)
        self.p = {
            "events": os.path.join(self.inner, "thoughts.events.jsonl"),
            "probe": os.path.join(self.inner, "probe.jsonl"),
            "self": os.path.join(self.inner, "self.md"),
            "log": os.path.join(self.inner, "log.md"),
            "state": os.path.join(self.inner, "state.json"),
            "rejects": os.path.join(self.inner, "rejects.jsonl"),
        }
        self.pending = os.path.join(self.inner, "pending.json")

        # 第 0 批锁凭据适配：run_round/commit 需要 acquire_lock 签发的凭据
        self._lock_token = commit.acquire_lock(
            os.path.join(self.inner, "tick.lock"))
    def tearDown(self):
        # 第 0 批锁凭据适配：先释放锁，再清理临时目录
        if getattr(self, "_lock_token", None) is not None:
            commit.release_lock(self._lock_token)
            self._lock_token = None
        shutil.rmtree(self.d, ignore_errors=True)

    def _write_state(self, obj):
        with open(self.p["state"], "w", encoding="utf-8") as f:
            json.dump(obj, f)

    def _md5(self, path):
        import hashlib
        if not os.path.exists(path):
            return None
        with open(path, "rb") as f:
            return hashlib.md5(f.read()).hexdigest()

    # ---------- 逐字段逐类型 ----------

    def test_round_seq_rejects_each_bad_type(self):
        for name, val in self.BAD_VALUES:
            with self.subTest(kind=name, field="round_seq"):
                self._write_state({"round_seq": val})
                before = self._md5(self.p["state"])
                st, kind, detail = commit.read_state_strict(self.p)
                self.assertIsNone(st)
                self.assertEqual(kind, commit.STATE_FIELD_INVALID)
                self.assertIn("round_seq", detail)
                self.assertEqual(self._md5(self.p["state"]), before,
                                 "校验失败不得改动原 state")

    def test_rounds_rejects_each_bad_type(self):
        for name, val in self.BAD_VALUES:
            with self.subTest(kind=name, field="rounds"):
                self._write_state({"rounds": val})
                before = self._md5(self.p["state"])
                st, kind, detail = commit.read_state_strict(self.p)
                self.assertIsNone(st)
                self.assertEqual(kind, commit.STATE_FIELD_INVALID)
                self.assertIn("rounds", detail)
                self.assertEqual(self._md5(self.p["state"]), before)

    def test_error_detail_names_field_and_category_not_value(self):
        """错误信息给字段名与类别，不回显字段值。"""
        self._write_state({"round_seq": "SECRET-LOOKING-PAYLOAD"})
        _, kind, detail = commit.read_state_strict(self.p)
        self.assertEqual(kind, commit.STATE_FIELD_INVALID)
        self.assertIn("round_seq", detail)
        self.assertIn("str", detail)
        self.assertNotIn("SECRET-LOOKING-PAYLOAD", detail,
                         "错误文本不得回显字段值")

        self._write_state({"rounds": -3})
        _, kind, detail = commit.read_state_strict(self.p)
        self.assertIn("rounds", detail)
        self.assertIn("负数", detail)
        self.assertNotIn("-3", detail)

    def test_both_fields_reported_together(self):
        self._write_state({"round_seq": "x", "rounds": True})
        _, kind, detail = commit.read_state_strict(self.p)
        self.assertEqual(kind, commit.STATE_FIELD_INVALID)
        self.assertIn("round_seq", detail)
        self.assertIn("rounds", detail)

    # ---------- 合法形态 ----------

    def test_missing_fields_are_allowed(self):
        """两个字段都缺 / 只缺一个，都合法（{} 是初始态）。"""
        for obj in ({}, {"rounds": 3}, {"round_seq": 7},
                    {"consecutive_rejects": 2, "alert": None}):
            with self.subTest(state=obj):
                self._write_state(obj)
                st, kind, _ = commit.read_state_strict(self.p)
                self.assertEqual(kind, commit.STATE_OK, "合法缺失被拒绝：%r" % (obj,))
                self.assertEqual(st, obj)

    def test_zero_is_legal(self):
        """0 是合法值，不能被当成缺失或非法。"""
        self._write_state({"round_seq": 0, "rounds": 0})
        st, kind, _ = commit.read_state_strict(self.p)
        self.assertEqual(kind, commit.STATE_OK)
        self.assertEqual(st, {"round_seq": 0, "rounds": 0})

    def test_unknown_keys_still_pass(self):
        """未知键保持既有放行策略（本批不改兼容策略）。"""
        obj = {"round_seq": 4, "rounds": 9, "future_field": {"a": 1}}
        self._write_state(obj)
        st, kind, _ = commit.read_state_strict(self.p)
        self.assertEqual(kind, commit.STATE_OK)
        self.assertEqual(st, obj, "未知键必须原样保留，不得被剥离")

    def test_unknown_keys_are_not_validated_even_if_weird(self):
        """未知键的值形态如何都不参与校验。"""
        self._write_state({"unknown": "任意值", "another": [None, False, -1]})
        _, kind, _ = commit.read_state_strict(self.p)
        self.assertEqual(kind, commit.STATE_OK)

    # ---------- 恢复路径与提交入口的覆盖 ----------

    def test_field_invalid_blocks_both_modes(self):
        """两种 require_evidence 模式下，字段非法都 fail-closed。"""
        self._write_state({"round_seq": "abc"})
        for ev in (True, False):
            with self.subTest(require_evidence=ev):
                _, kind, _ = commit.read_state_strict(self.p, require_evidence=ev)
                self.assertEqual(kind, commit.STATE_FIELD_INVALID)

    def test_commit_entry_raises_on_field_invalid(self):
        """commit 入口抛 StateUnsafe，且五产物零副作用。"""
        self._write_state({"rounds": True})
        snap_before = self._snapshot()
        with self.assertRaises(commit.StateUnsafe) as ctx:
            commit.commit(self.p, self._prepared(), lock_token=self._lock_token)
        self.assertIn("STATE_FIELD_INVALID", str(ctx.exception))
        self.assertEqual(self._snapshot(), snap_before)

    def test_step_state_direct_call_raises_on_field_invalid(self):
        self._write_state({"round_seq": 1.5})
        before = self._md5(self.p["state"])
        with self.assertRaises(commit.StateUnsafe):
            commit.step_state(self.p, self._prepared())
        self.assertEqual(self._md5(self.p["state"]), before)

    def _prepared(self, round_seq=1):
        return {
            "rid": "r1", "round_seq": round_seq,
            "attempted_ids": [],
            "events": [], "probe": None, "self_text": None, "log_entry": None,
            "state_patch": {"round_seq": round_seq, "rounds": 1},
        }

    def _snapshot(self):
        out = {}
        for k in ("events", "probe", "self", "log", "state", "rejects"):
            out[k] = self._md5(self.p[k])
        out["pending"] = os.path.exists(self.pending)
        return out

    # ---------- 不写 pending、不调模型 ----------

    def test_bad_state_stops_before_pending_and_model(self):
        """非法 state：新一轮不写 pending、不调模型、不改 state。"""
        import tick
        tick.INNER = self.inner
        self._write_state({"round_seq": "abc", "rounds": 0})
        calls = []
        cfg = {"pause_after_consecutive_rejects": 3}

        def model_fn(ctx, c, env):
            calls.append(1)
            return {"events": []}

        before = self._snapshot()
        r = tick.run_round(cfg, model_fn, lock_token=self._lock_token)
        self.assertEqual(r.get("stopped"), "state")
        self.assertEqual(r.get("reason"), commit.STATE_FIELD_INVALID)
        self.assertEqual(calls, [], "非法 state 不得调用模型")
        self.assertFalse(os.path.exists(self.pending), "非法 state 不得写 pending")
        self.assertEqual(self._snapshot(), before)

    def test_bad_state_stops_in_valid_min_branch_without_reject_write(self):
        """恢复路径 VALID_MIN：字段非法时 rejects 未写、pending 未删。"""
        import tick
        tick.INNER = self.inner
        self._write_state({"rounds": None})
        with open(self.pending, "w", encoding="utf-8") as f:
            json.dump({"rid": "r1", "round_seq": 1,
                       "prepared": {"rid": "r1", "round_seq": 1, "events": []},
                       "done": []}, f)
        before = self._snapshot()
        cfg = {"pause_after_consecutive_rejects": 3}
        r = tick.run_round(cfg, lambda ctx, c, e: {}, lock_token=self._lock_token)
        self.assertEqual(r.get("stopped"), "state")
        self.assertEqual(r.get("reason"), commit.STATE_FIELD_INVALID)
        self.assertEqual(self._snapshot(), before,
                         "字段非法时不得写 rejects、不得删 pending")

    def test_valid_min_still_works_with_legal_state(self):
        """VALID_MIN 不回归：state 合法时正常作废。"""
        import tick
        tick.INNER = self.inner
        self._write_state({"round_seq": 0, "rounds": 2})
        with open(self.pending, "w", encoding="utf-8") as f:
            json.dump({"rid": "r1", "round_seq": 1,
                       "prepared": {"rid": "r1", "round_seq": 1, "events": []},
                       "done": []}, f)
        cfg = {"pause_after_consecutive_rejects": 3}
        r = tick.run_round(cfg, lambda ctx, c, e: {}, lock_token=self._lock_token)
        self.assertNotIn("stopped", r)
        self.assertEqual(r.get("aborted_before_model"), "r1")
        self.assertFalse(os.path.exists(self.pending))
        with open(self.p["state"], encoding="utf-8") as f:
            st = json.load(f)
        self.assertEqual(st["round_seq"], 1)
        self.assertEqual(st["rounds"], 2, "未被 patch 的字段必须保留")

    def test_valid_full_still_works_with_legal_state(self):
        """VALID_FULL 不回归：state 合法时正常提交。"""
        import tick
        tick.INNER = self.inner
        self._write_state({"round_seq": 0, "rounds": 2, "consecutive_rejects": 1})
        pr = self._prepared(1)
        with open(self.pending, "w", encoding="utf-8") as f:
            json.dump({"rid": "r1", "round_seq": 1, "prepared": pr, "done": []}, f)
        cfg = {"pause_after_consecutive_rejects": 3}
        r = tick.run_round(cfg, lambda ctx, c, e: {}, lock_token=self._lock_token)
        self.assertNotIn("stopped", r)
        self.assertIn("recovered", r)
        with open(self.p["state"], encoding="utf-8") as f:
            st = json.load(f)
        self.assertEqual(st["round_seq"], 1)
        self.assertEqual(st["rounds"], 1)
        self.assertEqual(st["consecutive_rejects"], 1,
                         "未被 patch 的字段必须保留")


# ============================================================
# H1b-P1 第二轮：历史证据完整性
# ============================================================

class TestH1bP1R2Evidence(unittest.TestCase):
    """scan_history_max_seq 的初始化证据判据。

    主流程的 INTEGRITY_CONTINUABLE 判据不动（tick.py 侧）。
    这里只测「用账本证明没有历史」这一件事的强度。
    """

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="bplus-p1r2e-")
        self.inner = os.path.join(self.d, "inner")
        os.makedirs(self.inner)
        self.p = {
            "events": os.path.join(self.inner, "thoughts.events.jsonl"),
            "probe": os.path.join(self.inner, "probe.jsonl"),
            "self": os.path.join(self.inner, "self.md"),
            "log": os.path.join(self.inner, "log.md"),
            "state": os.path.join(self.inner, "state.json"),
            "rejects": os.path.join(self.inner, "rejects.jsonl"),
        }
        self.pending = os.path.join(self.inner, "pending.json")

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def _rec(self, eid, seq=None):
        r = {"v": 1, "eid": eid, "rid": "r1", "op": "create",
             "id": "t1", "t": "2026-12-09 00:00"}
        if seq is not None:
            r["round_seq"] = seq
        return r

    def _raw(self, *chunks):
        with open(self.p["events"], "wb") as f:
            for c in chunks:
                f.write(c)
                f.write(b"\n")

    def _raw_tail(self, *chunks):
        """最后一段不带换行，制造尾部残缺。"""
        with open(self.p["events"], "wb") as f:
            for c in chunks:
                f.write(c + b"\n")
            f.write(b'{"v":1,"eid":"trunc"')

    # ---------- TAIL_TRUNCATED + max_seq = 0 ----------

    def test_tail_truncated_with_no_complete_round_seq_blocks_init(self):
        """只有残缺行、完整记录一条都没有 → 不得证明无历史。"""
        with open(self.p["events"], "wb") as f:
            # 整份文件只有一行且不完整 —— 唯一的记录就是残缺那条，
            # read_events_strict 返回 recs=[]、integ=TAIL_TRUNCATED。
            f.write(b'{"v":1,"eid":"e1","rid":"r1","op":"create","id":"t1"')
        st, kind, detail = commit.read_state_strict(self.p)
        self.assertIsNone(st)
        self.assertEqual(kind, commit.STATE_EVIDENCE_INCOMPLETE)
        self.assertIn("尾部残缺", detail)

    def test_tail_truncated_with_legacy_records_and_no_seq_blocks_init(self):
        """完整记录存在但都不带 round_seq → 同样算不出 max_seq → 拒绝。"""
        self._raw_tail(json.dumps(self._rec("e1")).encode("utf-8"))
        st, kind, detail = commit.read_state_strict(self.p)
        self.assertIsNone(st)
        self.assertEqual(kind, commit.STATE_EVIDENCE_INCOMPLETE)
        self.assertIn("尾部残缺", detail)

    # ---------- TAIL_TRUNCATED + max_seq > 0 ----------

    def test_tail_truncated_with_max_seq_positive_still_blocks(self):
        """完整记录已算出 max_seq > 0 → 仍走 HISTORY_EXISTS（更强的那条）。"""
        self._raw_tail(json.dumps(self._rec("e1", 7)).encode("utf-8"))
        st, kind, detail = commit.read_state_strict(self.p)
        self.assertIsNone(st)
        self.assertEqual(kind, commit.STATE_HISTORY_EXISTS)
        self.assertIn("7", detail)

    def test_tail_truncated_with_seq_zero_still_blocks_init(self):
        """完整记录带 round_seq=0，尾部又残缺 → 仍然阻止初始化。

        这是判据的保守侧：round_seq=0 本身是合法轮次值（初始轮），账本的轮次轴
        其实可读；但「尾部残缺 + max_seq 恰为 0」无法排除「残缺那条携带更大的
        round_seq」，因此按 fail-closed 处理。代价是「全新账本 + 第一条记录就
        写坏 + state 也丢了」这种极端组合会要求人工介入 —— 与人工检查相比，
        撞号覆盖的代价更高，所以接受这个代价。
        """
        self._raw_tail(json.dumps(self._rec("e1", 0)).encode("utf-8"))
        st, kind, detail = commit.read_state_strict(self.p)
        self.assertIsNone(st)
        self.assertEqual(kind, commit.STATE_EVIDENCE_INCOMPLETE)
        self.assertIn("尾部残缺", detail)

    # ---------- 正常 OK / 缺失 / 空 ----------

    def test_integrity_ok_without_history_allows_init(self):
        self._raw(json.dumps(self._rec("e1")).encode("utf-8"))
        st, kind, _ = commit.read_state_strict(self.p)
        self.assertEqual(kind, commit.STATE_ABSENT)

    def test_empty_events_file_allows_init(self):
        open(self.p["events"], "w").close()
        st, kind, _ = commit.read_state_strict(self.p)
        self.assertEqual(kind, commit.STATE_ABSENT)

    def test_missing_events_allows_init(self):
        st, kind, _ = commit.read_state_strict(self.p)
        self.assertEqual(kind, commit.STATE_ABSENT)

    def test_missing_rejects_with_empty_events_allows_init(self):
        open(self.p["events"], "w").close()
        self.assertFalse(os.path.exists(self.p["rejects"]))
        _, kind, _ = commit.read_state_strict(self.p)
        self.assertEqual(kind, commit.STATE_ABSENT)

    def test_integrity_ok_with_history_blocks(self):
        self._raw(json.dumps(self._rec("e1", 12)).encode("utf-8"))
        _, kind, detail = commit.read_state_strict(self.p)
        self.assertEqual(kind, commit.STATE_HISTORY_EXISTS)
        self.assertIn("12", detail)

    def test_pending_still_wins_over_tail_truncated(self):
        """pending 存在优先报 PENDING_EXISTS，不被尾部残缺判据盖过。"""
        self._raw_tail(json.dumps(self._rec("e1")).encode("utf-8"))
        with open(self.pending, "w", encoding="utf-8") as f:
            f.write("{}")
        _, kind, detail = commit.read_state_strict(self.p)
        self.assertEqual(kind, commit.STATE_PENDING_EXISTS)
        self.assertIn("pending", detail)

    def test_mid_corrupt_still_hard_stops(self):
        """中段损坏不因新判据而放宽。"""
        self._raw(json.dumps(self._rec("e1")).encode("utf-8"),
                  b"{bad}", json.dumps(self._rec("e3")).encode("utf-8"))
        _, kind, detail = commit.read_state_strict(self.p)
        self.assertEqual(kind, commit.STATE_EVIDENCE_INCOMPLETE)
        self.assertIn("账本完整性", detail)

    # ---------- 端到端：不写 state、不追加 events ----------

    def test_fresh_round_tail_truncated_stops_with_zero_side_effect(self):
        import tick
        tick.INNER = self.inner
        with open(self.p["events"], "wb") as f:
            f.write(b'{"v":1,"eid":"e1"')
        def snap():
            return {k: (os.path.getsize(self.p[k]) if os.path.exists(self.p[k]) else None)
                    for k in ("events", "probe", "self", "log", "state", "rejects")}
        before = snap()
        calls = []
        cfg = {"pause_after_consecutive_rejects": 3}
        r = tick.run_round(cfg, lambda c, cc, e: (calls.append(1), {"events": []})[1])
        self.assertEqual(r.get("stopped"), "state")
        self.assertEqual(r.get("reason"), commit.STATE_EVIDENCE_INCOMPLETE)
        self.assertEqual(calls, [], "不得调用模型")
        self.assertEqual(snap(), before, "不得写任何产物")
        self.assertFalse(os.path.exists(self.pending))
