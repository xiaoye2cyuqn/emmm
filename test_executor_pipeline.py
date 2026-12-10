#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ISS-2b 执行器：锚点校验与三道授权闸的回归测试。

覆盖复审提出的两个问题：
  1. apply_patches_to_buffer 只校验行号和 base_text，未校验 anchor
     → 现改为 anchor + base_text 联合定位，本文件验证三种失败模式
  2. --pipeline 固定 do_apply=False，无真实执行入口
     → 现加 --pipeline-apply，本文件验证三道闸的拒绝路径

安全边界：本文件不写任何生产文件，不伪造授权，不模拟真实授权通过。
"""

import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
_EXEC_DIR = os.path.join(_ROOT, "tools", "iss2b-executor")
if _EXEC_DIR not in sys.path:
    sys.path.insert(0, _EXEC_DIR)

import executor as ex  # noqa: E402


def _mkpatch(op="insert", anchor="ANCHOR\n", base_text="", new_text="NEW\n",
             mode="prev_line", pid="T#01", ctx_before=None, ctx_after=None):
    return {
        "pid": pid, "logical": "TEST", "file": "f.py", "op": op,
        "anchor": anchor, "anchor_mode": mode,
        "ctx_before": ctx_before or [], "ctx_after": ctx_after or [],
        "base_start": 0, "base_end": 0,
        "base_text": base_text, "new_text": new_text,
    }


class TestAnchorLocate(unittest.TestCase):
    """锚点定位：唯一性 + 上下文一致性，均不依赖固定行号。"""

    def test_anchor_missing(self):
        lines = ["a\n", "b\n", "c\n"]
        p = _mkpatch(anchor="NOT_THERE\n")
        with self.assertRaises(ex.AnchorError) as cm:
            ex.locate_patch(lines, p)
        self.assertEqual(cm.exception.code, "ANCHOR_MISSING")
        self.assertIn("未出现", cm.exception.detail)

    def test_anchor_duplicated_indistinguishable(self):
        """锚点出现两次，且两处后续内容都与 base_text 相同 → 无法唯一定位。"""
        lines = ["A\n", "X\n", "A\n", "X\n"]
        p = _mkpatch(anchor="A\n", base_text="X\n")
        with self.assertRaises(ex.AnchorError) as cm:
            ex.locate_patch(lines, p)
        self.assertEqual(cm.exception.code, "ANCHOR_AMBIGUOUS")
        self.assertIn("无法唯一定位", cm.exception.detail)

    def test_context_mismatch(self):
        """锚点存在，但后续内容与 base_text 不符。"""
        lines = ["A\n", "WRONG\n"]
        p = _mkpatch(anchor="A\n", base_text="EXPECTED\n")
        with self.assertRaises(ex.AnchorError) as cm:
            ex.locate_patch(lines, p)
        self.assertEqual(cm.exception.code, "CONTEXT_MISMATCH")

    def test_anchor_duplicated_but_disambiguated_by_context(self):
        """锚点重复，但只有一处后续匹配 base_text → 可以唯一定位（tick.py 的空行场景）。"""
        lines = ["A\n", "X\n", "\n", "B\n", "A\n", "Y\n"]
        p = _mkpatch(anchor="A\n", base_text="Y\n")
        start, end = ex.locate_patch(lines, p)
        self.assertEqual((start, end), (5, 6))

    def test_not_dependent_on_line_number(self):
        """把 base_start 故意写错，仍应按 anchor 定位成功。"""
        lines = ["pad1\n", "pad2\n", "ANCHOR\n", "BODY\n"]
        p = _mkpatch(anchor="ANCHOR\n", base_text="BODY\n")
        p["base_start"] = 999
        p["base_end"] = 1000
        start, end = ex.locate_patch(lines, p)
        self.assertEqual((start, end), (3, 4))

    def test_file_head_mode(self):
        lines = ["HEAD\n", "BODY\n"]
        p = _mkpatch(anchor=None, mode="file_head", base_text="HEAD\n")
        start, end = ex.locate_patch(lines, p)
        self.assertEqual((start, end), (0, 1))


class TestApplyBuffer(unittest.TestCase):
    """apply_patches_to_buffer：失败即停，不继续应用后续 patch。"""

    def test_apply_success(self):
        lines = ["A\n", "B\n"]
        p = _mkpatch(anchor="A\n", base_text="B\n", new_text="B2\n")
        out, log = ex.apply_patches_to_buffer(lines, [p])
        self.assertIsNotNone(out)
        self.assertEqual("".join(out), "A\nB2\n")
        self.assertEqual(log[0][0], "OK")

    def test_apply_stops_on_anchor_missing(self):
        lines = ["A\n"]
        bad = _mkpatch(pid="BAD", anchor="NOPE\n")
        out, log = ex.apply_patches_to_buffer(lines, [bad])
        self.assertIsNone(out)
        self.assertEqual(log[-1][0], "ANCHOR_MISSING")

    def test_apply_stops_on_ambiguous(self):
        lines = ["A\n", "X\n", "A\n", "X\n"]
        bad = _mkpatch(anchor="A\n", base_text="X\n")
        out, log = ex.apply_patches_to_buffer(lines, [bad])
        self.assertIsNone(out)
        self.assertEqual(log[-1][0], "ANCHOR_AMBIGUOUS")

    def test_apply_stops_on_context_mismatch(self):
        lines = ["A\n", "WRONG\n"]
        bad = _mkpatch(anchor="A\n", base_text="EXPECTED\n")
        out, log = ex.apply_patches_to_buffer(lines, [bad])
        self.assertIsNone(out)
        self.assertEqual(log[-1][0], "CONTEXT_MISMATCH")

    def test_real_patches_all_locatable(self):
        """用真实 patches.json 在基线文件上逐块定位，全部应唯一命中。"""
        data, err = ex.load_patches()
        self.assertIsNone(err)
        base_dir = ex.BASELINE_DIR
        checked = 0
        for f in sorted(set(p["file"] for p in data["patches"])):
            base_path = os.path.join(base_dir, f)
            if not os.path.exists(base_path):
                continue
            with open(base_path, encoding="utf-8") as fp:
                lines = fp.readlines()
            for p in [x for x in data["patches"] if x["file"] == f]:
                start, end = ex.locate_patch(lines, p)
                self.assertEqual(
                    "".join(lines[start:end]), p["base_text"],
                    "%s 定位区间内容应与 base_text 一致" % p["pid"])
                checked += 1
        self.assertEqual(checked, len(data["patches"]),
                         "所有 patch 都应能在基线上定位")


class TestGates(unittest.TestCase):
    """三道授权闸的拒绝路径。不伪造授权，只验证「缺什么就拒什么」。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="iss2b-gate-")
        self.auth = os.path.join(self.tmp, "AUTHORIZE.json")
        self.p = mock.patch.object(ex, "AUTH_FILE", self.auth)
        self.p.start()
        self.addCleanup(self.p.stop)
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, True))

    def _write_auth(self, **kw):
        base = {
            "run_id": "R1",
            "authorized_by": "test",
            "authorized_at": "2026-12-10T16:00:00+08:00",
            "scope": ["B1"],
            "acknowledge": "这是一个长度足够的确认说明文本用于测试闸门",
        }
        base.update(kw)
        with open(self.auth, "w", encoding="utf-8") as f:
            json.dump(base, f, ensure_ascii=False)

    # ---- 闸一 ----
    def test_gate1_missing_file(self):
        self.assertFalse(ex.gate1_authorize_file("R1", ["B1"]))

    def test_gate1_run_id_mismatch(self):
        self._write_auth(run_id="OTHER")
        self.assertFalse(ex.gate1_authorize_file("R1", ["B1"]))

    def test_gate1_scope_exceeded(self):
        self._write_auth(scope=["B1"])
        self.assertFalse(ex.gate1_authorize_file("R1", ["B1", "B2"]))

    def test_gate1_acknowledge_too_short(self):
        self._write_auth(acknowledge="太短")
        self.assertFalse(ex.gate1_authorize_file("R1", ["B1"]))

    def test_gate1_broken_json(self):
        with open(self.auth, "w", encoding="utf-8") as f:
            f.write("{not json")
        self.assertFalse(ex.gate1_authorize_file("R1", ["B1"]))

    def test_gate1_pass(self):
        self._write_auth()
        self.assertTrue(ex.gate1_authorize_file("R1", ["B1"]))

    # ---- 闸二 ----
    def test_gate2_rejects_without_tty(self):
        with mock.patch.object(sys.stdin, "isatty", return_value=False):
            self.assertFalse(ex.gate2_interactive("R1", ["B1"]))

    def test_gate2_rejects_wrong_phrase(self):
        with mock.patch.object(sys.stdin, "isatty", return_value=True), \
             mock.patch("builtins.input", return_value="WRONG"):
            self.assertFalse(ex.gate2_interactive("R1", ["B1"]))

    # ---- 闸三 ----
    def _dryrun_path(self):
        d = os.path.join(self.tmp, ".bak")
        os.makedirs(d, exist_ok=True)
        return os.path.join(d, "DRYRUN-R1.json")

    def test_gate3_missing_dryrun_record(self):
        with mock.patch.object(ex, "ROOT", self.tmp):
            self.assertFalse(ex.gate3_dryrun_first("R1"))

    def test_gate3_dryrun_not_passed(self):
        with open(self._dryrun_path(), "w", encoding="utf-8") as f:
            json.dump({"run_id": "R1", "structural": "STRUCTURAL_FAIL"}, f)
        with mock.patch.object(ex, "ROOT", self.tmp):
            self.assertFalse(ex.gate3_dryrun_first("R1"))

    def test_gate3_pass(self):
        with open(self._dryrun_path(), "w", encoding="utf-8") as f:
            json.dump({"run_id": "R1", "structural": "STRUCTURAL_PASS"}, f)
        with mock.patch.object(ex, "ROOT", self.tmp):
            self.assertTrue(ex.gate3_dryrun_first("R1"))


class TestPipelineEntry(unittest.TestCase):
    """入口互斥与拒绝路径。不触发任何写盘。"""

    def _run_main(self, argv):
        with mock.patch.object(sys, "argv", ["executor.py"] + argv):
            return ex.main()

    def test_pipeline_and_apply_mutually_exclusive(self):
        rc = self._run_main(["--pipeline", "--pipeline-apply",
                             "--run-id", "R1", "--scope", "B1"])
        self.assertEqual(rc, 2)

    def test_pipeline_requires_run_id(self):
        rc = self._run_main(["--pipeline", "--scope", "B1"])
        self.assertEqual(rc, 2)

    def test_pipeline_requires_scope(self):
        rc = self._run_main(["--pipeline", "--run-id", "R1"])
        self.assertEqual(rc, 2)

    def test_execute_still_blocked(self):
        rc = self._run_main(["--execute"])
        self.assertEqual(rc, 2)

    def test_pipeline_apply_rejected_without_auth(self):
        """真实执行入口在无授权文件时必须拒绝，退出码 5。"""
        tmp = tempfile.mkdtemp(prefix="iss2b-noauth-")
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, True))
        missing = os.path.join(tmp, "NOPE.json")
        with mock.patch.object(ex, "AUTH_FILE", missing):
            rc = self._run_main(["--pipeline-apply",
                                 "--run-id", "R1", "--scope", "B1"])
        self.assertEqual(rc, 5)


class TestLayoutAdaptive(unittest.TestCase):
    """ROOT 推导与自指校验必须同时支持仓库根布局与子目录布局。"""

    def _mk_repo(self, layout):
        """造一个最小仓库：锚点齐全，executor.py 按 layout 放置。"""
        tmp = tempfile.mkdtemp(prefix="iss2b-layout-")
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, True))
        for a in ex.ROOT_ANCHORS:
            if a == "docs":
                os.makedirs(os.path.join(tmp, "docs"), exist_ok=True)
            else:
                open(os.path.join(tmp, a), "w").close()
        d = os.path.join(tmp, *layout[:-1]) if len(layout) > 1 else tmp
        os.makedirs(d, exist_ok=True)
        exe = os.path.join(d, layout[-1])
        open(exe, "w").close()
        return tmp, exe

    def test_find_root_flat_layout(self):
        """executor.py 在仓库根：向上搜索应停在仓库根，不是它的父目录。"""
        tmp, exe = self._mk_repo(("executor.py",))
        self.assertEqual(ex._find_root(os.path.dirname(exe)), tmp)

    def test_find_root_nested_layout(self):
        """executor.py 在 tools/iss2b-executor/：向上搜索应跨两层停在仓库根。"""
        tmp, exe = self._mk_repo(("tools", "iss2b-executor", "executor.py"))
        self.assertEqual(ex._find_root(os.path.dirname(exe)), tmp)

    def test_find_root_returns_none_when_no_anchors(self):
        tmp = tempfile.mkdtemp(prefix="iss2b-empty-")
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, True))
        self.assertIsNone(ex._find_root(tmp))

    def test_detect_layout_flat(self):
        tmp, exe = self._mk_repo(("executor.py",))
        with mock.patch.object(ex, "ROOT", tmp), \
             mock.patch.object(ex, "_SELF", exe):
            self.assertEqual(ex._detect_layout(), ("executor.py",))
            ok, detail = ex._verify_root()
        self.assertTrue(ok, detail)
        self.assertIn("布局=executor.py", detail)

    def test_detect_layout_nested(self):
        tmp, exe = self._mk_repo(("tools", "iss2b-executor", "executor.py"))
        with mock.patch.object(ex, "ROOT", tmp), \
             mock.patch.object(ex, "_SELF", exe):
            self.assertEqual(ex._detect_layout(),
                             ("tools", "iss2b-executor", "executor.py"))
            ok, detail = ex._verify_root()
        self.assertTrue(ok, detail)
        self.assertIn("布局=tools/iss2b-executor/executor.py", detail)

    def test_detect_layout_unknown_returns_none(self):
        """executor.py 放在既不是根也不是 tools/iss2b-executor 的位置 → 不猜测，判失败。"""
        tmp, exe = self._mk_repo(("somewhere", "else", "executor.py"))
        with mock.patch.object(ex, "ROOT", tmp), \
             mock.patch.object(ex, "_SELF", exe):
            self.assertIsNone(ex._detect_layout())
            ok, detail = ex._verify_root()
        self.assertFalse(ok)
        self.assertIn("不属于任何已知布局", detail)


class TestVerifyRoot(unittest.TestCase):
    """_verify_root() 的真实目录验证。"""

    def test_verify_root_real(self):
        ok, detail = ex._verify_root()
        self.assertTrue(ok, detail)
        self.assertIn("ROOT=", detail)
        self.assertEqual(ex.ROOT, _ROOT)

    def test_verify_root_rejects_missing_anchor(self):
        """ROOT 下缺少任一锚点时，_verify_root 必须返回 False。"""
        with mock.patch.object(ex, "ROOT_ANCHORS",
                               list(ex.ROOT_ANCHORS) + ["__NOT_EXIST__"]):
            ok, detail = ex._verify_root()
        self.assertFalse(ok)
        self.assertIn("__NOT_EXIST__", detail)


if __name__ == "__main__":
    unittest.main()
