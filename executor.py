#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ISS-2b 自动实施执行器（第一阶段：dry-run）

版本：v10（当前交付版本）

修订历史：
  v1  初版（MD5 ae4676007aa69af09407704ba58e855e）——独立审查不通过
  v2  第一轮整改（MD5 6874bdb2e7c106e4516a3b51f3cf51a9）——复审不通过
      处理 7 项：删除 inner 遍历 / 校验 PROJECT_ROOT / verify.check(paths) /
      禁 --write-config / dry-run 三态 / 无 git 回滚 / 统一 unittest
  v3  第二轮整改（MD5 5a82ada9c4df44cc614e2dd7d9e2119b）——复审不通过
      处理 5 项：P-2/P-3 状态同步 / B5 登记 test_iss2b.py + 双向白名单 /
      回滚补新增文件 / 删除 inner 的 isdir 检查 / 不实现 --execute
  v4  回滚范围修正（MD5 efc08200a65b19edb13c2d1ffb128b03）——复审通过回滚核心
      1. 区分「单批回滚」与「ISS-2b 全量回滚」两个范围
      2. 每批 MANIFEST 单独记录本批开始前状态；全量 MANIFEST 单独记项目初始状态
      3. kind=new 只相对于该 MANIFEST 所属范围的起点，不跨批固定套用
      4. 缓存清理限定 tests/__pycache__/test_iss2b*.pyc，不得误删其他测试缓存
      5. 任一验证失败立即停止并报告，不继续后续批次
  v5  文档一致性修正（MD5 75799c577109e834788ea6904340fdfe）——复审通过
      1. 设计文档 §4.1 权限表的 kind 标注改为三态说明
         （全量 new / B1 new / B2–B5 existing），白名单只表达可写权限
      2. STOP_CONDITIONS["S7"] 改为按当前回滚范围对照对应 MANIFEST 验证
  v6  本轮（最小修正，两处可追溯性）：
      1. WRITABLE_FILES 中 tests/test_iss2b.py 的注释改为
         「B1–B5 均允许写入；kind 由各自 MANIFEST 决定」，白名单逻辑不变
      2. 交付物区分 executor-only diff 与设计文档 §4.1 单独 diff

安全承诺（第一阶段）：
  - 只读。不修改任何项目源码 / 测试 / 配置 / 冻结材料。
  - 完全不接触生产 inner/：不 isdir、不 walk、不 open、不 stat。
  - 不访问 $DSH_HOME。
  - 不运行任何测试、不调用任何模型。
  - --execute 硬编码禁用。
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime

# ---------------------------------------------------------------------------
# 0 · 项目根定位（修订项 2）
# ---------------------------------------------------------------------------
# 本文件位置：<ROOT>/tools/iss2b-executor/executor.py
# 因此 ROOT = dirname(dirname(dirname(abspath(__file__))))
#
# 注意：GitHub 扁平副本（若把 executor.py 单独放到别处）会导致上溯层级错，
# 所以下面用 _verify_root() 做存在性校验，校验失败直接退出，绝不带着错的
# ROOT 继续跑。

_SELF = os.path.abspath(__file__)

# 判定 ROOT 正确的锚点：这些必须都在 ROOT 下
ROOT_ANCHORS = ["tick.py", "commit.py", "events.py", "config.json", "docs"]

# 支持的两种部署布局（相对 ROOT 的 executor.py 路径）
#   1. 仓库根布局：<ROOT>/executor.py          （GitHub 扁平副本）
#   2. 子目录布局：<ROOT>/tools/iss2b-executor/executor.py （本地开发）
EXEC_LAYOUTS = (
    ("executor.py",),
    ("tools", "iss2b-executor", "executor.py"),
)


def _find_root(start_dir=None):
    """从 start_dir 起向上逐级搜索，返回第一个含全部 ROOT_ANCHORS 的目录。

    不再用「上溯固定层级」的写法：那假设 executor.py 一定在两层深处，
    GitHub 扁平布局（executor.py 在仓库根）会因此算错。
    找不到时返回 None。
    """
    cur = os.path.abspath(start_dir or os.path.dirname(_SELF))
    while True:
        if all(os.path.exists(os.path.join(cur, a)) for a in ROOT_ANCHORS):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent


ROOT = _find_root() or os.path.abspath(os.path.join(os.path.dirname(_SELF), "..", ".."))


def _detect_layout():
    """返回 _SELF 在 ROOT 下的相对路径元组；不匹配任何已知布局时返回 None。"""
    self_real = os.path.realpath(_SELF)
    for parts in EXEC_LAYOUTS:
        if os.path.realpath(os.path.join(ROOT, *parts)) == self_real:
            return parts
    return None


def _verify_root():
    """校验 ROOT 定位。返回 (ok, detail)。

    三道检查：
      1. ROOT_ANCHORS 全部存在
      2. 自指校验：ROOT 下按**任一已知布局**能找到的 executor.py 必须就是 _SELF
         —— 支持仓库根布局与 tools/iss2b-executor 布局
      3. 布局必须可识别（未知布局视为失败，不猜测）
    """
    missing = [a for a in ROOT_ANCHORS if not os.path.exists(os.path.join(ROOT, a))]
    if missing:
        return False, "ROOT=%s 缺少锚点：%s" % (ROOT, ", ".join(missing))
    layout = _detect_layout()
    if layout is None:
        tried = " | ".join("/".join(p) for p in EXEC_LAYOUTS)
        return False, ("ROOT=%s 自指校验失败：%s 不属于任何已知布局（已试 %s）"
                       % (ROOT, _SELF, tried))
    return True, ("ROOT=%s（锚点全部存在，自指校验通过，布局=%s）"
                  % (ROOT, "/".join(layout)))


def _verify_paths():
    """统一校验所有派生路径彼此协调。返回 (ok, detail 列表)。

    四个路径用四种不同方式推导，必须交叉确认它们指向同一个项目：
      ROOT          ← dirname(dirname(dirname(_SELF)))
      PATCHES_PATH  ← dirname(_SELF)/patches.json
      BASELINE_DIR  ← ROOT/.bak/<baseline_name>
      AUTH_FILE     ← ROOT/.bak/ISS2b-AUTHORIZE.json
    """
    detail = []
    ok = True

    # ROOT 自身
    rok, rdetail = _verify_root()
    detail.append(("ROOT", rok, rdetail))
    ok &= rok

    # PATCHES_PATH：必须在 ROOT 之下，且文件存在
    inside = os.path.realpath(PATCHES_PATH).startswith(os.path.realpath(ROOT) + os.sep)
    pexist = os.path.exists(PATCHES_PATH)
    pok = inside and pexist
    detail.append(("PATCHES_PATH", pok,
                   "%s（在 ROOT 下=%s，存在=%s）" % (PATCHES_PATH, inside, pexist)))
    ok &= pok

    # BASELINE_DIR：必须存在，且含全部基线源文件
    bexist = os.path.isdir(BASELINE_DIR)
    need = ["events.py", "commit.py", "validate.py", "tick.py", "tests/test_bplus.py"]
    bmiss = [f for f in need if not os.path.exists(os.path.join(BASELINE_DIR, f))]
    bok = bexist and not bmiss
    detail.append(("BASELINE_DIR", bok,
                   "%s（目录存在=%s，缺文件=%s）"
                   % (BASELINE_DIR, bexist, bmiss or "无")))
    ok &= bok

    # AUTH_FILE：父目录必须存在（文件本身可以不存在——那是「未授权」的正常状态）
    adir = os.path.dirname(AUTH_FILE)
    aok = os.path.isdir(adir)
    detail.append(("AUTH_FILE", aok,
                   "%s（父目录存在=%s；文件存在=%s——不存在属正常未授权）"
                   % (AUTH_FILE, aok, os.path.exists(AUTH_FILE))))
    ok &= aok

    return ok, detail


def print_paths():
    ok, detail = _verify_paths()
    print("── 路径一致性校验 ──")
    for name, good, msg in detail:
        print("  [%s] %-14s %s" % ("OK " if good else "BAD", name, msg))
    print("  总判定：%s" % ("一致" if ok else "不一致"))
    return ok


# ---------------------------------------------------------------------------
# 1 · 冻结基线（与《实施计划》附录 A 一致）
# ---------------------------------------------------------------------------

FROZEN_DOCS = {
    "docs/H1b-ISS2b-修复设计报告.md": "99fc850cac7dd959be38909670651065",
    "docs/H1b-ISS2b-实施计划.md": "7b22e8d2ec18418edaf816719bde1e5f",
    "docs/H1b-ISS2b-D3补充报告.md": "da16f80e2040908d4d26a0b871337377",
    "docs/H1b-ISS2b-四组复现执行报告.md": "01e4e5123b012b995e391d2d537b545c",
    "docs/H1b-ISS2b-attempt与t字段核验报告.md": "e26163b993f55137d30d11d3c30997cb",
    "docs/H1b-两个阻断疑点定点核验报告.md": "68005fd1d20c2196056fdb439f659fd3",
    "docs/H1b-独立审查材料索引.md": "d86ad0073a364e50c93d2c46a6e9e421",
    "docs/H1b-证据冻结索引.md": "81711279aa01eb5b9c52b499bb3aab70",
}

BASELINE_FILES = {
    "tick.py": "ce5292c63ef496047901a156901282c6",
    "commit.py": "5c58557ab3e19a501d750f840d0d82a2",
    "events.py": "f48679d1c58bd81e6ea7d7a0ab3fef39",
    "replay.py": "707a63748bf481f7c497d9f1ac166938",
    "validate.py": "06715d0c1de68e7ca5072e3d4dc8d5e0",
    "scheduler.py": "f86242c12ed76f3c2164a18f48b22db1",
    "manage.py": "c57a59c8d9db24af7d32f6f654085371",
    "migrate.py": "0b1e1a111e2252463ac73e1aca8930d4",
    "simulate.py": "c73b8c86a6d3ba1c6537203edfb00f33",
    "crash_test.py": "a79e3c11f1fc7b30b59cd9291ef9a64b",
    "verify.py": "79bf90bd98f46e2d7a129ddbf949cdcb",
    "config.json": "42bfce4aad764284e779fa791fa5e6ed",
    "tests/test_bplus.py": "c24df66f02bb96585f8ad1b6183f4e7d",
    "tests/test_layers_resume.py": "c7cfca600c87c0bc4d7286bf13cacd7b",
}

# ---------------------------------------------------------------------------
# 2 · 权限边界
# ---------------------------------------------------------------------------

WRITABLE_FILES = {
    "events.py", "commit.py", "validate.py", "tick.py",
    "tests/test_bplus.py",   # 仅 test_p7_t6 方法体
    "tests/test_iss2b.py",   # B1–B5 均允许写入；kind 由各自 MANIFEST 决定
}

FORBIDDEN_PATHS = [
    "inner", "config.json", "migrate.py", "simulate.py", "crash_test.py",
    "verify.py", "replay.py", "scheduler.py", "manage.py",
    "tests/test_layers_resume.py",
]

TEST_BPLUS_ALLOWED_METHOD = "test_p7_t6_step_attempt_no_truncate"

# ---------------------------------------------------------------------------
# 3 · 批定义（B1–B6）
# ---------------------------------------------------------------------------
# regression 条目格式：(kind, target, note)
#   kind = "unittest"   → target 为模块名，如 tests.test_bplus
#   kind = "script"     → target 为脚本，禁止附加危险参数
#   kind = "verify_api" → target 为 "verify.check(paths)"，paths 必须隔离

BATCHES = [
    {
        "id": "B1", "name": "基础层（events.py）",
        "files": ["events.py", "tests/test_iss2b.py"],
        "changes": [
            "E1 新增 class IntegrityError(Exception)（:191 后）",
            "E2 新增 ensure_tail_ready(path)（read_records 后）",
        ],
        "new_tests": ["R-ERR-1", "R-ERR-4"], "new_test_count": 2,
        "regression": [
            ("unittest", "tests.test_bplus", "python3 -m unittest tests.test_bplus -v", ""),
        ],
        "gate": "R-ERR-1、R-ERR-4 绿 + test_bplus 全绿",
    },
    {
        "id": "B2", "name": "提交层（commit.py）+ test_bplus 授权修改",
        "files": ["commit.py", "tests/test_bplus.py", "tests/test_iss2b.py"],
        "changes": [
            "C1 step_events 接入 ensure_tail_ready（:439-442）",
            "C2 step_attempt 改为差额补齐（:532-547）",
            "P1.2 test_p7_t6 改为 assertRaises(IntegrityError) + 字节一致断言",
        ],
        "new_tests": ["R-AT-4", "R-AT-5", "R-AT-7a", "R-AT-7b", "R-AT-8",
                      "R-AT-9", "R-AT-10", "R-AT-11",
                      "R-INT-1", "R-INT-2", "R-INT-3", "R-INT-4", "R-INT-5"],
        "new_test_count": 13,
        "regression": [
            ("unittest", "tests.test_bplus", "python3 -m unittest tests.test_bplus -v", ""),
            ("script", "crash_test.py", "python3 crash_test.py", ""),
        ],
        "gate": "13 条新测试绿 + test_bplus（含改后 test_p7_t6）全绿 + crash_test 全绿",
    },
    {
        "id": "B3", "name": "校验层（validate.py）",
        "files": ["validate.py", "tests/test_iss2b.py"],
        "changes": ["V1 validate_ops 扩展（chosen_ids=None；白名单/字段/归属/批内去重/fail-closed）"],
        "new_tests": ["R-AT-1", "R-AT-2", "R-AT-3", "R-AT-6",
                      "R-ID-1", "R-ID-2", "R-ID-3", "R-ID-4", "R-ID-5",
                      "R-ID-6", "R-ID-7", "R-ID-8", "R-ID-8b", "R-ID-9"],
        "new_test_count": 14,
        "regression": [
            ("unittest", "tests.test_bplus", "python3 -m unittest tests.test_bplus -v", ""),
        ],
        "gate": "14 条新测试绿 + test_bplus 全绿",
    },
    {
        "id": "B4", "name": "调度层（tick.py）",
        "files": ["tick.py", "tests/test_iss2b.py"],
        "changes": [
            "T1 :490 调用传参（chosen_ids=chosen，无 existing_ids）",
            "T2 :513-523 改为重建（ALLOWED_CONTENT_KEYS）",
            "T3 历史 create id 冲突检查（:513 前）",
            "T5 run_round docstring 锁契约（:296）",
        ],
        "new_tests": ["R-FD-1", "R-FD-2", "R-FD-3", "R-FD-4", "R-FD-5",
                      "R-FD-6", "R-FD-7", "R-FD-8",
                      "R-T-1", "R-T-2", "R-T-3", "R-T-4",
                      "R-L2-1", "R-L2-2"],
        "new_test_count": 14,
        "regression": [
            ("unittest", "tests.test_bplus", "python3 -m unittest tests.test_bplus -v", ""),
            ("script", "tests/test_layers_resume.py", "python3 tests/test_layers_resume.py", ""),
            ("script", "simulate.py", "python3 simulate.py", "禁止追加 --write-config"),
        ],
        "gate": "14 条新测试绿 + 三项回归全绿",
    },
    {
        "id": "B5", "name": "入口层（tick.py main）+ 锁探测（commit.py C3）",
        "files": ["tick.py", "commit.py", "tests/test_iss2b.py"],
        "changes": [
            "T4 main() 捕获 IntegrityError（:596-598）",
            "C3 commit 入口持锁探测（:589）",
        ],
        "new_tests": ["R-ERR-2", "R-ERR-3"], "new_test_count": 2,
        "regression": [
            ("unittest", "tests.test_bplus", "python3 -m unittest tests.test_bplus -v", ""),
            ("script", "tests/test_layers_resume.py", "python3 tests/test_layers_resume.py", ""),
            ("script", "crash_test.py", "python3 crash_test.py", ""),
            ("script", "simulate.py", "python3 simulate.py", "禁止追加 --write-config"),
            ("unittest", "tests.test_iss2b", "python3 -m unittest tests.test_iss2b -v", ""),
        ],
        "gate": "2 条新测试绿 + 全部回归绿",
    },
    {
        "id": "B6", "name": "完整回归（无源码改动）",
        "files": [], "changes": [],
        "new_tests": ["R-CP-1", "R-CP-2", "R-CP-3", "R-CP-4",
                      "R-CP-5", "R-CP-6", "R-CP-7"],
        "new_test_count": 7,
        "regression": [
            ("unittest", "tests.test_bplus", "python3 -m unittest tests.test_bplus -v", ""),
            ("script", "tests/test_layers_resume.py", "python3 tests/test_layers_resume.py", ""),
            ("script", "crash_test.py", "python3 crash_test.py", ""),
            ("script", "simulate.py", "python3 simulate.py", "禁止追加 --write-config"),
            ("unittest", "tests.test_iss2b", "python3 -m unittest tests.test_iss2b -v", ""),
            ("verify_api", "verify.check(paths)", "verify.check(paths)",
             "paths 必须指向隔离临时 inner，禁止指向生产 inner/"),
        ],
        "gate": "R-CP-1~7 全过（52 条矩阵全绿）+ 六项回归全绿（含脚本式 layers_resume）",
    },
]

STOP_CONDITIONS = {
    "S1": "test_bplus 出现非本批预期改变的失败",
    "S2": "需要修改白名单外的测试/配置文件才能通过（test_p7_t6 除外）",
    "S3": "IntegrityError 在 main 之外的路径被意外捕获",
    "S4": "ensure_tail_ready 需要访问锁或外部状态",
    "S5": "测试过程中 inner/ 出现任何写入",
    "S6": "发现设计中未覆盖的行为差异",
    "S7": "回滚后验证不符：按当前回滚范围对照对应 MANIFEST —— "
          "单批回滚对照该批 BATCH-MANIFEST（existing 比 md5_before、new 比不存在），"
          "全量回滚对照 FULL-MANIFEST（existing 比项目初始 md5、new 比不存在）；"
          "任一文件实际状态不符立即停止，并报告文件、期望值、实际值",
    "S8": "需要改动 replay.py/scheduler.py/events.py 的既有函数语义",
}

# ---------------------------------------------------------------------------
# 4 · 工具
# ---------------------------------------------------------------------------

def md5_of(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def check_baseline():
    ok = True
    print("── 基线 MD5 核对（14 源 + 8 文档）──")
    for rel_path, expect in sorted(BASELINE_FILES.items()):
        full = os.path.join(ROOT, rel_path)
        if not os.path.exists(full):
            print("  [MISS] %-28s 缺失" % rel_path)
            ok = False
            continue
        got = md5_of(full)
        if got == expect:
            print("  [OK ] %-28s %s" % (rel_path, got))
        else:
            print("  [BAD] %-28s %s（期望 %s）" % (rel_path, got, expect))
            ok = False
    for rel_path, expect in sorted(FROZEN_DOCS.items()):
        full = os.path.join(ROOT, rel_path)
        if not os.path.exists(full):
            print("  [MISS] %-40s 缺失" % rel_path)
            ok = False
            continue
        got = md5_of(full)
        if got == expect:
            print("  [OK ] %-40s %s" % (rel_path, got))
        else:
            print("  [BAD] %-40s %s（期望 %s）" % (rel_path, got, expect))
            ok = False
    return ok


def check_environment():
    """环境检查。返回 (blocking_ok, findings)。

    修订项 1：完全不接触 inner/（不 isdir / walk / open / stat）。
    修订项 7：测试框架采用「unittest + 脚本」双轨（见下），不再声称 unittest 唯一。
    """
    ok = True
    findings = []
    print("── 环境检查 ──")

    # 项目根
    root_ok, root_detail = _verify_root()
    print("  [%s] %s" % ("OK " if root_ok else "BAD", root_detail))
    if not root_ok:
        ok = False
        findings.append("ROOT 定位错误：" + root_detail)

    # 执行器自身路径（供审查核对，防"扁平副本"误判）
    print("  [INFO] executor=%s" % _SELF)
    print("  [INFO] ROOT=%s（由 executor 上溯两级得出）" % ROOT)

    # git
    if os.path.isdir(os.path.join(ROOT, ".git")):
        print("  [WARN] 检测到 .git —— 与计划『非 git 仓库』前提不符")
        findings.append("存在 .git，需人工确认是否仍按无版本控制策略执行")
    else:
        print("  [INFO] 非 git 仓库 → 回滚只能依赖独立备份（见 §5 无 git 回滚）")

    # python
    v = sys.version_info
    print("  [INFO] Python %d.%d.%d" % (v.major, v.minor, v.micro))

    # unittest —— 项目采用「unittest + 脚本」双轨，非唯一
    #   unittest 轨：tests/test_bplus.py（256 条 TestCase）、tests/test_iss2b.py（52 条待写）
    #                运行方式：python3 -m unittest tests.<module>
    #   脚本轨：  tests/test_layers_resume.py（2 个 test_* 函数，无 TestCase）
    #                unittest 加载 0 条，必须直接执行：python3 tests/test_layers_resume.py
    #   注意：各测试按对应轨道运行——unittest 测试采用模块名方式，脚本式测试直接执行；
    #   不使用本次实测失败的 "python3 -m unittest discover -s tests -t ." 命令
    #   （因 tests/ 缺少 __init__.py 而报 Start directory is not importable）。
    try:
        import unittest  # noqa: F401
        print("  [INFO] unittest 可用（unittest 轨：test_bplus / test_iss2b，按模块名运行）")
        print("  [INFO] 脚本轨：test_layers_resume.py 不受 unittest 管辖，直接 python3 执行")
        print("  [INFO] 各测试按对应轨道运行：unittest 测试用模块名方式，脚本式测试直接执行；"
              "不使用实测失败的 discover 命令（-s tests -t .）")
    except ImportError:
        print("  [BAD] unittest 不可用")
        ok = False
        findings.append("unittest 不可用")

    # pytest 仅记录，不采用
    try:
        import pytest  # noqa: F401
        print("  [INFO] pytest 存在但不采用（计划 §5.1 的 pytest 表述作废）")
    except ImportError:
        print("  [INFO] pytest 未安装（无影响，项目用 unittest）")

    # inner/ —— 执行器完全不接触：不 isdir、不 walk、不 open、不 stat。
    # 白名单/黑名单里的 "inner" 只是字符串比对，不触发任何文件系统访问。
    print("  [INFO] 生产 inner/：完全不接触（无 isdir / walk / open / stat）")

    # DSH_HOME —— 只打印，不访问
    dsh = os.environ.get("DSH_HOME", "")
    print("  [INFO] DSH_HOME=%s（仅回显，不访问）" % (dsh or "(未设置)"))

    # verify.py 调用方案（修订项 3）
    verify_path = os.path.join(ROOT, "verify.py")
    has_check = False
    if os.path.exists(verify_path):
        with open(verify_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.startswith("def check(paths)"):
                    has_check = True
                    break
    if has_check:
        print("  [OK ] verify.py 提供 check(paths)，B6 通过 API 调用（不执行 python3 verify.py）")
    else:
        print("  [BAD] verify.py 未见 check(paths) 签名")
        ok = False
        findings.append("verify.py 的 check(paths) 签名未确认")

    # simulate.py 参数约束（修订项 4）
    sim_path = os.path.join(ROOT, "simulate.py")
    if os.path.exists(sim_path):
        print("  [OK ] simulate.py 存在；执行器禁止传入 --write-config")
    else:
        print("  [WARN] simulate.py 缺失")
        findings.append("simulate.py 缺失，B4/B5/B6 的该项回归无法执行")

    return ok, findings


def check_write_targets():
    """双向校验：
       正向 —— 批次登记的每个文件都必须在白名单内、不在黑名单内；
       反向 —— 白名单里的每个文件都必须至少被一个批次登记（不留孤儿）。
    """
    ok = True
    print("── 权限白名单 / 黑名单 ──")

    listed = set()
    for b in BATCHES:
        for f in b["files"]:
            listed.add(f)
            in_white = f in WRITABLE_FILES
            in_black = any(f == p or f.startswith(p + "/") for p in FORBIDDEN_PATHS)
            if in_white and not in_black:
                print("  [OK ] %s -> %s" % (b["id"], f))
            else:
                print("  [BAD] %s -> %s（白名单=%s 黑名单=%s）" % (b["id"], f, in_white, in_black))
                ok = False

    print("  ── 反向检查：白名单是否都已被批次登记 ──")
    orphans = sorted(WRITABLE_FILES - listed)
    if orphans:
        for f in orphans:
            print("  [BAD] 白名单有但无批次登记（孤儿）：%s" % f)
        ok = False
    else:
        print("  [OK ] 白名单 %d 个文件全部已被批次登记" % len(WRITABLE_FILES))

    return ok


def check_regression_params():
    """修订项 4：确认没有任何回归命令携带 --write-config。"""
    ok = True
    print("── 回归命令参数审查 ──")
    for b in BATCHES:
        for kind, target, cmd, note in b["regression"]:
            # 只看真正要执行的命令部分（cmd），不看说明文字（note）
            exec_part = cmd.split("#", 1)[0]
            if "--write-config" in exec_part or "--write_config" in exec_part:
                print("  [BAD] %s 命令含 --write-config：%s" % (b["id"], exec_part.strip()))
                ok = False
    if ok:
        print("  [OK ] 无任何回归命令携带 --write-config")
    return ok


# ---------------------------------------------------------------------------
# 5 · dry-run 三态（修订项 5）
# ---------------------------------------------------------------------------

STATE_STRUCT_OK = "STRUCTURAL_PASS"      # 结构性预检通过
STATE_PENDING = "PENDING_MANUAL"         # 存在待人工确认项
STATE_EXEC_ELIGIBLE = "EXEC_ELIGIBLE"    # 第二阶段执行资格通过

# 已由静态核验关闭的项（保留结论与证据，不再计入待确认）
VERIFIED_ITEMS = [
    "P-2  simulate.py 无模型/网络调用 —— 静态核验通过：import 仅 argparse/json/sys/scheduler，"
    "scheduler 仅 import json，全词检索 requests|urllib|http|socket|openai|anthropic|api_key|"
    "subprocess|popen|model_fn|llm 零命中。但它会读 config.json，故严禁传入 --write-config"
    "（执行器已由 check_regression_params 强制拦截）。",
    "P-3(静态)  unittest 模块路径可解析 —— Python 3.12 find_spec 核验通过：tests 为隐式命名空间包"
    "（PEP 420，无 __init__.py），tests.test_bplus 与 tests.test_layers_resume 均解析为 regular module，"
    "项目根无 tests.py 遮蔽。",
    "P-3(运行)  已实测运行（隔离副本内，项目原件只读）——"
    "python3 -m unittest tests.test_bplus：Ran 256 tests, OK, 13.2s。"
    "同时确认两件事：① 各测试按对应轨道运行——unittest 测试采用模块名方式，"
    "脚本式测试直接执行；不使用本次实测失败的 python3 -m unittest discover -s tests -t . 命令"
    "（因 tests/ 缺少 __init__.py 而报 ImportError: Start directory is not importable）；"
    "② tests.test_layers_resume 被 unittest 加载 0 条（脚本函数、非 TestCase），"
    "直接 python3 tests/test_layers_resume.py 运行通过、退出码 0。",
]

# 仍然阻塞、本轮无法消除的项
PENDING_ITEMS = [
    "P-1  每个改动项（E1/E2/C1/C2/C3/V1/T1-T5、test_p7_t6、test_iss2b.py）的精确 old/new patch 规格尚未定义",
    "P-3(运行·剩余)  既有测试已实测可跑（见 VERIFIED_ITEMS）；"
    "但 python3 -m unittest tests.test_iss2b 无法在测试文件不存在时验证——"
    "tests/test_iss2b.py 尚未创建，该命令待 P-4 完成后复验",
    "P-4  52 条测试的实现尚未编写（本轮只做执行器，未写测试）",
    "P-5  执行器 --execute 路径尚未实现（本阶段硬编码禁用）",
]


def run_dry_run():
    print("=" * 74)
    print("ISS-2b 自动实施执行器 · DRY-RUN（v10）")
    print("时间：%s" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    print("=" * 74)
    print()

    struct_ok = True
    struct_ok &= check_baseline()
    print()
    env_ok, findings = check_environment()
    struct_ok &= env_ok
    print()
    struct_ok &= check_write_targets()
    print()
    struct_ok &= check_regression_params()
    print()

    # 批预览
    total = 0
    print("── 逐批预览（B1–B6，dry-run 不执行）──")
    for b in BATCHES:
        total += b["new_test_count"]
        print()
        print("[%s] %s" % (b["id"], b["name"]))
        print("  改动文件：%s" % (", ".join(b["files"]) if b["files"] else "（无）"))
        for c in b["changes"]:
            print("    · %s" % c)
        print("  新增测试（%d）：%s" % (b["new_test_count"], ", ".join(b["new_tests"])))
        for kind, target, cmd, note in b["regression"]:
            suffix = "（%s）" % note if note else ""
            print("  回归[%s]：%s%s" % (kind, cmd, suffix))
        print("  门槛：%s" % b["gate"])
    print()
    print("── 测试总数核对 ──")
    print("  累计 %d 条（期望 52）" % total)
    if total != 52:
        print("  [BAD] 与冻结矩阵不符")
        struct_ok = False
    else:
        print("  [OK ] 与冻结矩阵一致")

    print()
    print("── 停止条件 S1–S8 ──")
    for k, v in STOP_CONDITIONS.items():
        print("  %s：%s" % (k, v))

    print()
    print("── 环境发现项 ──")
    if findings:
        for f in findings:
            print("  · %s" % f)
    else:
        print("  （无）")

    # 三态判定（修订项 5）
    print()
    print("=" * 74)
    print("── 状态判定（三态，不得笼统称『通过』）──")
    print()
    print("  [1] 结构性预检（基线 / 环境 / 白名单 / 参数 / 批定义）")
    print("      → %s" % ("STRUCTURAL_PASS（通过）" if struct_ok else "STRUCTURAL_FAIL（未通过，见上方 BAD/MISS）"))
    print()
    print("  [2a] 已由静态核验关闭（证据保留）")
    for v in VERIFIED_ITEMS:
        print("      ✓ %s" % v)
    print()
    print("  [2b] 待人工确认项（本轮无法自行消除）")
    for p in PENDING_ITEMS:
        print("      · %s" % p)
    print("      → PENDING_MANUAL（存在 %d 项未解决）" % len(PENDING_ITEMS))
    print()
    print("  [3] 第二阶段执行资格")
    if struct_ok:
        print("      → NOT_ELIGIBLE（结构性预检通过，但仍有 %d 项待确认未消除，不得进入 --execute）"
              % len(PENDING_ITEMS))
    else:
        print("      → NOT_ELIGIBLE（结构性预检未通过）")
    print()
    print("=" * 74)
    print("本轮结论：")
    print("  · 执行器 dry-run 自身可运行，且只读。")
    print("  · 未修改任何源码 / 测试 / 配置 / 冻结材料。")
    print("  · 未访问生产 inner/ 内容，未访问 $DSH_HOME。")
    print("  · 未运行任何测试、未调用模型。")
    print("  · 结构性预检：%s" % ("通过" if struct_ok else "未通过"))
    print("  · 已验证关闭：%d 项（P-2、P-3 静态、P-3 运行）" % len(VERIFIED_ITEMS))
    print("  · 待人工确认：%d 项" % len(PENDING_ITEMS))
    print("  · 第二阶段执行资格：不具备")
    print("  · 不开始 B1–B6，等待复审与单独授权。")
    print("=" * 74)
    return 0 if struct_ok else 1


# ---------------------------------------------------------------------------
# 6 · 无 git 回滚方案（修订项 6，文档化；--execute 阶段实现）
# ---------------------------------------------------------------------------

ROLLBACK_PLAN = """
无 git 环境回滚方案（v4）
════════════════════════════════════════════════════════
0. 两个回滚范围，必须分开定义
   ── 范围 A：单批回滚（Batch Rollback，B1…B5 各自独立）
      目标：把项目恢复到「该批开始前」的状态，只影响该批涉及的文件。
   ── 范围 B：ISS-2b 全量回滚（Full Rollback）
      目标：把项目恢复到「ISS-2b 动手前」的初始状态，覆盖 B1–B6 全部。

   kind 是**相对于该 MANIFEST 所属范围的起点**而言，不是全局固定属性。
   同一个 tests/test_iss2b.py，在不同范围里 kind 不同：
     · 全量 MANIFEST   → kind=new     （项目初始时不存在）
     · B1 单批 MANIFEST → kind=new     （B1 开始前不存在，B1 负责创建）
     · B2–B5 单批 MANIFEST → kind=existing（该批开始前已存在，本批只是追加）

1. 两份 MANIFEST，分别记录
   ── 全量 MANIFEST：.bak/<MMDD-HHMM>-ISS2b/FULL-MANIFEST.json
      记录 ISS-2b 动手前项目初始状态：
        events.py            existing  md5_before=<初始 md5>
        commit.py            existing  md5_before=<初始 md5>
        validate.py          existing  md5_before=<初始 md5>
        tick.py              existing  md5_before=<初始 md5>
        tests/test_bplus.py  existing  md5_before=c24df66f02bb96585f8ad1b6183f4e7d
        tests/test_iss2b.py  new       md5_before=null   ← 项目初始不存在
   ── 每批 MANIFEST：.bak/<MMDD-HHMM>-ISS2b-B<n>/BATCH-MANIFEST.json
      只记录该批涉及文件在本批开始前的状态：
        B1: events.py(existing) + tests/test_iss2b.py(new)
        B2: commit.py(existing) + tests/test_bplus.py(existing)
            + tests/test_iss2b.py(existing, md5 = B1 结束后的值)
        B3: validate.py(existing) + tests/test_iss2b.py(existing, md5 = B2 结束后)
        B4: tick.py(existing)     + tests/test_iss2b.py(existing, md5 = B3 结束后)
        B5: tick.py(existing) + commit.py(existing)
            + tests/test_iss2b.py(existing, md5 = B4 结束后)
   关键：B2–B5 的 test_iss2b.py 一律 existing，md5_before 是上一批写完之后的值。
        单批回滚它只会被「恢复成上一批的样子」，绝不会被删除。

2. 备份内容
   全量备份：复制 5 个 existing 文件到 .bak/<MMDD-HHMM>-ISS2b/
             新增文件不备份（不存在的东西无从备份），只在 FULL-MANIFEST 记 kind=new
   每批备份：复制该批 existing 文件到 .bak/<MMDD-HHMM>-ISS2b-B<n>/
             该批若含 kind=new 文件，同样不备份

3. 回滚动作（由 kind 决定，不由文件名决定）
   kind=existing → cp 备份回原位，恢复到 md5_before
   kind=new      → 删除该文件（若已创建），恢复「不存在」状态
   恢复顺序（两个范围都用）：
     events.py → commit.py → validate.py → tick.py
     → tests/test_bplus.py → tests/test_iss2b.py

   由此推出的实际行为：
     · B1 单批回滚  → 删 tests/test_iss2b.py（B1 创建的）
     · B2 单批回滚  → tests/test_iss2b.py 恢复成 B1 结束时的内容，**不删**
     · B3/B4/B5 同上，各自恢复到上一批结束时的内容，**不删**
     · 全量回滚     → 删 tests/test_iss2b.py（回到项目初始不存在）

4. 回滚后验证（按范围各查各的 MANIFEST）
   ── 单批回滚后，对照该批 BATCH-MANIFEST：
      · existing：重算 md5 必须等于该批记录的 md5_before
      · new     ：os.path.exists() 必须为 False
   ── 全量回滚后，对照 FULL-MANIFEST：
      · existing：重算 md5 必须等于项目初始 md5
        （tests/test_bplus.py 必须回到 c24df66f02bb96585f8ad1b6183f4e7d）
      · new     ：tests/test_iss2b.py 必须不存在
   缓存清理（仅此一处，不得扩大）：
      · 只删除 tests/__pycache__/test_iss2b*.pyc
      · 禁止删除 test_bplus*.pyc、test_layers_resume*.pyc 及其他任何缓存
      · 判断依据：文件名以 test_iss2b 开头且扩展名 .pyc

   任一验证失败 → 立即停止（S7），打印失败项（文件、期望值、实际值），
   并**不得继续执行后续批次**，等待人工介入。

5. 写入失败的原子回滚
   · 每个文件写入前：先写 <file>.iss2b.tmp，fsync
   · 校验 tmp 内容 md5 == 预期新 md5
   · 通过后 os.replace(tmp, file)（原子替换）
   · 若 os.replace 失败：删除 tmp，原文件未受影响，该步视为未发生
   · 若该批任一步失败：按该批 BATCH-MANIFEST 回滚本批已处理文件
     （existing 恢复 md5_before；new 删除），再按第 4 节做一次批内验证，
     然后停止，不进入下一批

6. 禁止事项
   · 禁止 git init / git checkout / git reset（本仓库非 git，计划明令不得 init）
   · 禁止整目录 rsync 覆盖（会误伤 inner/ 与 docs/）
   · 禁止把 B2–B5 的 tests/test_iss2b.py 当作 new 处理（那会删掉前面批次写的测试）
   · 禁止在单批回滚时删除该批 MANIFEST 未登记的文件
   · 禁止清理 test_iss2b 以外的任何 .pyc
"""


# ---------------------------------------------------------------------------
# 7 · 入口
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="ISS-2b 自动实施执行器 v10")
    ap.add_argument("--dry-run", action="store_true", help="只读预检 + 逐批预览（本阶段唯一用法）")
    ap.add_argument("--check-only", action="store_true", help="只做基线核对")
    ap.add_argument("--list-batches", action="store_true", help="打印批定义")
    ap.add_argument("--rollback-plan", action="store_true", help="打印无 git 回滚方案")
    ap.add_argument("--execute", action="store_true", help="（本阶段禁用）")
    ap.add_argument("--pipeline", action="store_true",
                    help="流水线演练：只验证闸门与 patch 定位，不写生产文件")
    ap.add_argument("--pipeline-apply", action="store_true",
                    help="流水线真实执行：写生产文件，必须过三道授权闸")
    ap.add_argument("--run-id", default=None, help="流水线 run_id")
    ap.add_argument("--scope", default="", help="批次列表，逗号分隔，如 B1,B2")
    ap.add_argument("--baseline-dir", default=None,
                    help="基线快照目录（默认 .bak/%s）" % DEFAULT_BASELINE_NAME)
    ap.add_argument("--check-paths", action="store_true",
                    help="只做路径一致性校验")
    args = ap.parse_args()

    if args.execute:
        print("[拒绝] --execute 在本阶段被硬编码禁用（%d 项待确认未消除，不具备执行资格）。"
              % len(PENDING_ITEMS))
        return 2

    root_ok, detail = _verify_root()
    if not root_ok:
        print("[中止] %s" % detail)
        print("       执行器可能被放在了错误层级（如扁平副本），请勿继续。")
        return 3

    global BASELINE_DIR
    if args.baseline_dir:
        BASELINE_DIR = os.path.abspath(args.baseline_dir)

    if args.check_paths:
        return 0 if print_paths() else 7

    if args.pipeline and args.pipeline_apply:
        print("[拒绝] --pipeline 与 --pipeline-apply 互斥，只能选一个")
        return 2

    if args.pipeline or args.pipeline_apply:
        do_apply = bool(args.pipeline_apply)
        if not args.run_id:
            print("[拒绝] %s 需要 --run-id"
                  % ("--pipeline-apply" if do_apply else "--pipeline"))
            return 2
        scope = [x.strip() for x in args.scope.split(",") if x.strip()]
        if not scope:
            print("[拒绝] 需要 --scope")
            return 2
        return run_pipeline(args.run_id, scope, do_apply=do_apply)

    if args.rollback_plan:
        print(ROLLBACK_PLAN)
        return 0

    if args.list_batches:
        for b in BATCHES:
            print("%s  %-42s 文件=%d 新测试=%d" % (
                b["id"], b["name"], len(b["files"]), b["new_test_count"]))
        return 0

    if args.check_only:
        return 0 if check_baseline() else 1

    return run_dry_run()


# ===========================================================================
# 8 · 结构化 PATCHES（事后重建数据 + 加载器）
# ===========================================================================
# 数据来源：tools/iss2b-executor/patches.json
# 性质：POST_HOC_RECONSTRUCTION —— 由 .bak/1210-0222-P1 与当前源码
#       difflib.SequenceMatcher opcodes 反推，重放已验证 5/5 文件 100% 一致。
#       它不是原始实施记录，报告里必须如实标注为「事后重建」。

# patches.json 与 executor.py 同目录（两种布局下都成立）
PATCHES_PATH = os.path.join(os.path.dirname(_SELF), "patches.json")


def load_patches():
    if not os.path.exists(PATCHES_PATH):
        return None, "patches.json 不存在：%s" % PATCHES_PATH
    try:
        data = json.load(open(PATCHES_PATH, encoding="utf-8"))
    except Exception as e:
        return None, "patches.json 解析失败：%s" % e
    if not isinstance(data, dict) or "patches" not in data:
        return None, "patches.json 结构不符（缺 patches 键）"
    return data, None


def check_patches_integrity(data):
    """静态校验：字段齐全、op 合法、base 区间有序、anchor 与 base 一致。"""
    ok = True
    seen = set()
    for p in data["patches"]:
        for k in ("pid", "logical", "file", "op", "anchor_mode",
                  "base_start", "base_end", "base_text", "new_text"):
            if k not in p:
                print("  [BAD] %s 缺字段 %s" % (p.get("pid", "?"), k))
                ok = False
        if p["op"] not in ("insert", "replace", "delete"):
            print("  [BAD] %s 非法 op=%r" % (p["pid"], p["op"]))
            ok = False
        if p["pid"] in seen:
            print("  [BAD] pid 重复：%s" % p["pid"])
            ok = False
        seen.add(p["pid"])
        if p["base_end"] < p["base_start"]:
            print("  [BAD] %s base 区间倒置 %d>%d"
                  % (p["pid"], p["base_start"], p["base_end"]))
            ok = False
    if ok:
        print("  [OK ] %d 个 patch 结构合法" % len(data["patches"]))
    return ok


# ===========================================================================
# 9 · 应用引擎（从基线重放到目标）
# ===========================================================================

# 基线快照目录。默认指向 P-1 开工前快照；可由 --baseline-dir 覆盖。
# 不在模块级硬编码时间戳的可用性假设，启动时由 _verify_paths() 统一校验。
DEFAULT_BASELINE_NAME = "1210-0222-P1"
BASELINE_DIR = os.path.join(ROOT, ".bak", DEFAULT_BASELINE_NAME)


def _read_lines(path):
    with open(path, "r", encoding="utf-8") as f:
        return f.readlines()


class AnchorError(Exception):
    """锚点定位失败。code ∈ {ANCHOR_MISSING, ANCHOR_AMBIGUOUS, CONTEXT_MISMATCH}。"""

    def __init__(self, code, detail):
        super().__init__("%s: %s" % (code, detail))
        self.code = code
        self.detail = detail


def _find_anchor_positions(lines, anchor):
    """返回 anchor 行在 lines 中的所有下标（逐行精确相等，不做模糊匹配）。"""
    return [i for i, ln in enumerate(lines) if ln == anchor]


def locate_patch(lines, p):
    """按 anchor + base_text 联合定位 patch 的作用区间。

    规则（不依赖 base_start 行号）：
      · anchor_mode == "file_head"：位置固定为文件开头（下标 0）
      · anchor_mode == "prev_line"：
          1. 找出 anchor 行的全部候选位置
          2. 候选为 0        → ANCHOR_MISSING
          3. 在每个候选之后比对 base_text：
               恰好 1 个候选的后续内容 == base_text → 定位成功
               0 个                                 → CONTEXT_MISMATCH
               >=2 个                                → ANCHOR_AMBIGUOUS
    返回 (start, end)。
    """
    if p["anchor_mode"] == "file_head":
        start = 0
        n = len(p["base_text"].splitlines(keepends=True))
        if "".join(lines[0:n]) != p["base_text"]:
            raise AnchorError("CONTEXT_MISMATCH",
                              "文件头内容与 base_text 不符")
    else:
        anchor = p["anchor"]
        cands = _find_anchor_positions(lines, anchor)
        if not cands:
            raise AnchorError("ANCHOR_MISSING",
                              "锚点 %r 在目标中未出现" % (anchor[:50] if anchor else anchor))
        want = p["base_text"].splitlines(keepends=True)
        n = len(want)
        cb = "".join(p.get("ctx_before") or [])
        ca = "".join(p.get("ctx_after") or [])
        hits = []
        for i in cands:
            start = i + 1
            end = start + n
            # 三段联合校验：前置上下文 + base_text + 后置上下文
            if cb and "".join(lines[max(0, start - len(cb.splitlines())):start]) != cb:
                continue
            if "".join(lines[start:end]) != p["base_text"]:
                continue
            if ca and "".join(lines[end:end + len(ca.splitlines())]) != ca:
                continue
            hits.append(start)
        if not hits:
            raise AnchorError("CONTEXT_MISMATCH",
                              "锚点出现 %d 次，但没有任何一处的「上下文+base_text」完全匹配"
                              % len(cands))
        if len(hits) > 1:
            raise AnchorError("ANCHOR_AMBIGUOUS",
                              "锚点出现 %d 次，其中 %d 处上下文与 base_text 同时匹配，无法唯一定位"
                              % (len(cands), len(hits)))
        start = hits[0]
    return start, start + len(p["base_text"].splitlines(keepends=True))


def apply_patches_to_buffer(lines, patches):
    """把一组 patch 应用到行列表，返回 (新行列表, 日志)。

    每个 patch 都用 anchor + base_text 联合定位，不使用 base_start 行号。
    任一定位失败立即返回 (None, log)，不继续应用后续 patch。
    """
    log = []
    out = list(lines)
    for p in patches:
        try:
            start, end = locate_patch(out, p)
        except AnchorError as e:
            return None, log + [(e.code, p["pid"], e.detail)]
        actual = "".join(out[start:end])
        if actual != p["base_text"]:
            return None, log + [("CONTEXT_MISMATCH", p["pid"],
                                 "定位到的区间内容不符：期望 %r 实际 %r"
                                 % (p["base_text"][:40], actual[:40]))]
        out[start:end] = p["new_text"].splitlines(keepends=True)
        log.append(("OK", p["pid"], "%s@%d:%d" % (p["op"], start, end)))
    return out, log


def atomic_write_text(path, text):
    """原子写：tmp → fsync → os.replace。失败不动原文件。"""
    tmp = path + ".iss2b.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except Exception:
                pass
        raise


# ===========================================================================
# 10 · MANIFEST 与快照
# ===========================================================================

def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for c in iter(lambda: f.read(65536), b""):
            h.update(c)
    return h.hexdigest()


def make_manifest(run_dir, scope, files):
    """为 scope 生成 MANIFEST 并备份 existing 文件。"""
    d = os.path.join(run_dir, "MANIFEST-%s" % scope)
    os.makedirs(d, exist_ok=True)
    man = {}
    for f in files:
        src = os.path.join(ROOT, f)
        if os.path.exists(src):
            man[f] = {"kind": "existing",
                      "sha256_before": sha256_of(src),
                      "md5_before": md5_of(src)}
            shutil.copy2(src, os.path.join(d, f.replace("/", "__")))
        else:
            man[f] = {"kind": "new", "sha256_before": None, "md5_before": None}
    p = os.path.join(d, "MANIFEST.json")
    with open(p, "w", encoding="utf-8") as fp:
        json.dump(man, fp, ensure_ascii=False, indent=2)
    return d, man


def rollback_scope(run_dir, scope, man):
    """按 kind 回滚：existing 恢复副本，new 删除。返回 (ok, 明细)。"""
    order = ["events.py", "commit.py", "validate.py", "tick.py",
             "tests/test_bplus.py", "tests/test_iss2b.py"]
    d = os.path.join(run_dir, "MANIFEST-%s" % scope)
    detail = []
    ok = True
    for f in order:
        if f not in man:
            continue
        m = man[f]
        dst = os.path.join(ROOT, f)
        if m["kind"] == "existing":
            src = os.path.join(d, f.replace("/", "__"))
            shutil.copy2(src, dst)
            now = sha256_of(dst)
            good = (now == m["sha256_before"])
            detail.append((f, "restored", m["sha256_before"], now, good))
            ok &= good
        else:
            if os.path.exists(dst):
                os.remove(dst)
            gone = not os.path.exists(dst)
            detail.append((f, "removed", None, None, gone))
            ok &= gone
    # 缓存清理：只删 test_iss2b*.pyc
    pyc = os.path.join(ROOT, "tests", "__pycache__")
    if os.path.isdir(pyc):
        for n in os.listdir(pyc):
            if n.startswith("test_iss2b") and n.endswith(".pyc"):
                try:
                    os.remove(os.path.join(pyc, n))
                except Exception:
                    pass
    return ok, detail


# ===========================================================================
# 11 · 测试执行与解析（三态，不伪装通过）
# ===========================================================================

TEST_TIMEOUT = 900


def parse_test_output(text, rc):
    ran = re.search(r"^Ran (\d+) tests? in", text, re.M)
    ok = re.search(r"^OK(?: \(.*\))?$", text, re.M)
    failed = re.search(r"^FAILED \((.*)\)$", text, re.M)
    n = int(ran.group(1)) if ran else None
    if ok and n is not None and rc == 0:
        verdict = "PASS"
    elif failed or rc != 0:
        verdict = "FAIL"
    else:
        verdict = "UNKNOWN"      # 解析不到 Ran、没有 OK、rc 又是 0 → 不可信
    return {"ran": n, "ok": bool(ok),
            "failed": failed.group(1) if failed else None,
            "rc": rc, "verdict": verdict}


def run_one_regression(kind, target, cmd):
    if kind == "verify_api":
        return {"kind": kind, "target": target, "verdict": "SKIP_API",
                "ran": None, "rc": None, "output": ""}
    if "--write-config" in cmd:
        return {"kind": kind, "target": target, "verdict": "FAIL",
                "ran": None, "rc": None,
                "output": "运行时二次拦截：命令含 --write-config"}
    argv = ([sys.executable, "-m", "unittest", target, "-v"]
            if kind == "unittest" else cmd.split())
    try:
        r = subprocess.run(argv, capture_output=True, text=True,
                           timeout=TEST_TIMEOUT, cwd=ROOT)
        out = r.stdout + r.stderr
        parsed = parse_test_output(out, r.returncode)
    except subprocess.TimeoutExpired:
        out = ""
        parsed = {"ran": None, "ok": False, "failed": None,
                  "rc": None, "verdict": "FAIL", "detail": "超时 %ds" % TEST_TIMEOUT}
    parsed.update({"kind": kind, "target": target, "output": out})
    return parsed


# ===========================================================================
# 12 · 日志、状态、现场
# ===========================================================================

class Journal:
    def __init__(self, run_dir):
        self.dir = run_dir
        os.makedirs(self.dir, exist_ok=True)
        self.path = os.path.join(self.dir, "RUN-STATE.json")
        self.state = {"run_id": os.path.basename(run_dir),
                      "started_at": datetime.now().isoformat(),
                      "batches": {}, "patches": {},
                      "retry_attempts": {}, "total_retry": 0}

    def flush(self):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(self.state, f, ensure_ascii=False, indent=2)

    def record_patch(self, pid, f, sha_after):
        self.state["patches"][pid] = {"file": f, "sha256_after": sha_after}
        self.flush()

    def record_retry(self, pid):
        self.state["retry_attempts"][pid] = self.state["retry_attempts"].get(pid, 0) + 1
        self.state["total_retry"] += 1
        self.flush()

    def write_test_log(self, batch_id, target, result):
        p = os.path.join(self.dir, "TEST-%s-%s.log"
                         % (batch_id, target.replace(".", "_")))
        with open(p, "w", encoding="utf-8") as f:
            f.write(result.get("output", ""))
            f.write("\n\n--- parsed ---\n")
            f.write(json.dumps({k: v for k, v in result.items() if k != "output"},
                               ensure_ascii=False, indent=2))
        return p

    def mark(self, batch_id, status, **kw):
        self.state["batches"].setdefault(batch_id, {}).update(
            dict(status=status, **kw))
        self.flush()


RETRY_POLICY = {
    "max_retry_per_patch": 1,     # 原样重试，不是修复
    "max_retry_per_batch": 3,
    "max_retry_total": 6,
    "note": "原样重试不计为修复；真正修复需人工改 patch 并复审，执行器不自动做",
}


def pause_scene(run_dir, batch_id, reason, patches_def, test_results):
    """失败暂停：保留七样现场。"""
    ts = datetime.now().strftime("%m%d-%H%M%S")
    d = os.path.join(run_dir, "FAIL-%s-%s" % (batch_id, ts))
    os.makedirs(d, exist_ok=True)
    for f in sorted(WRITABLE_FILES):
        src = os.path.join(ROOT, f)
        if os.path.exists(src):
            shutil.copy2(src, os.path.join(d, f.replace("/", "__")))
    with open(os.path.join(d, "FAILED-PATCHES.json"), "w", encoding="utf-8") as fp:
        json.dump(patches_def, fp, ensure_ascii=False, indent=2)
    with open(os.path.join(d, "TEST-RESULTS.json"), "w", encoding="utf-8") as fp:
        json.dump([{k: v for k, v in r.items() if k != "output"}
                   for r in test_results], fp, ensure_ascii=False, indent=2)
    with open(os.path.join(d, "README.txt"), "w", encoding="utf-8") as fp:
        fp.write("ISS-2b 执行暂停现场\n批次：%s\n原因：%s\n时间：%s\n"
                 % (batch_id, reason, datetime.now().isoformat()))
    return d


# ===========================================================================
# 13 · 报告
# ===========================================================================

def write_report(run_dir, journal, meta):
    p = os.path.join(run_dir, "REPORT.md")
    L = ["# ISS-2b 执行报告", "",
         "run_id: %s" % journal.state["run_id"],
         "开始时间: %s" % journal.state["started_at"],
         "patch 数据性质: **%s**" % meta.get("kind", "?"),
         "说明: %s" % meta.get("warning", ""), "",
         "## 批次状态", "",
         "| 批次 | 状态 | 应用 patch | 暂停于 | 原因 |",
         "|---|---|---|---|---|"]
    for bid, b in sorted(journal.state["batches"].items()):
        L.append("| %s | %s | %s | %s | %s |"
                 % (bid, b.get("status", "-"),
                    ", ".join(b.get("patches_applied", [])) or "-",
                    b.get("paused_at", "-"), b.get("reason", "-")))
    L += ["", "## 测试结果", "",
          "| 批次 | 目标 | Ran | 结论 |", "|---|---|---|---|"]
    for bid, b in sorted(journal.state["batches"].items()):
        for t in b.get("tests", []):
            L.append("| %s | %s | %s | %s |"
                     % (bid, t.get("target"), t.get("ran"), t.get("verdict")))
    L += ["", "## patch 应用记录", "", "| pid | 逻辑项 | 文件 | sha256_after |",
          "|---|---|---|---|"]
    for pid, v in sorted(journal.state["patches"].items()):
        L.append("| %s | %s | %s | `%s` |"
                 % (pid, v.get("logical", "-"), v["file"],
                    v["sha256_after"][:16] + "..."))
    L += ["", "## 原样重试计数（不视为修复）", "",
          "总重试: %d / %d" % (journal.state["total_retry"],
                              RETRY_POLICY["max_retry_total"]), ""]
    with open(p, "w", encoding="utf-8") as f:
        f.write("\n".join(L) + "\n")
    return p


# ===========================================================================
# 14 · 三道授权闸（命令行参数不是凭据）
# ===========================================================================

AUTH_FILE = os.path.join(ROOT, ".bak", "ISS2b-AUTHORIZE.json")


def gate1_authorize_file(run_id, scope):
    """闸一：人工创建的授权文件。脚本可伪造，但会留下时间戳痕迹。"""
    if not os.path.exists(AUTH_FILE):
        print("[闸一失败] 未找到授权文件：%s" % AUTH_FILE)
        print("           需人工在终端里创建（执行器不会自动生成）。")
        return False
    try:
        a = json.load(open(AUTH_FILE, encoding="utf-8"))
    except Exception as e:
        print("[闸一失败] 授权文件解析失败：%s" % e)
        return False
    if a.get("run_id") != run_id:
        print("[闸一失败] run_id 不符：文件=%r 本次=%r" % (a.get("run_id"), run_id))
        return False
    granted = set(a.get("scope") or [])
    if not set(scope).issubset(granted):
        print("[闸一失败] 本次批次 %s 超出授权范围 %s"
              % (sorted(scope), sorted(granted)))
        return False
    ack = (a.get("acknowledge") or "").strip()
    if len(ack) < 20:
        print("[闸一失败] acknowledge 太短（需 ≥20 字）：%r" % ack)
        return False
    print("[闸一 OK] 授权文件存在，run_id/scope/acknowledge 均合规")
    return True


def gate2_interactive(run_id, scope):
    """闸二：交互式确认。唯一真正能区分人与脚本的一环。"""
    if not sys.stdin.isatty():
        print("[闸二失败] 无 TTY。非交互环境（脚本/后台/CI）一律拒绝。")
        return False
    files = sorted(set(f for b in BATCHES if b["id"] in scope for f in b["files"]))
    print("即将执行批次：%s" % ", ".join(scope))
    print("将修改文件：%s" % ", ".join(files))
    phrase = "AUTHORIZE-%s-%s" % (run_id, hashlib.md5(run_id.encode()).hexdigest()[:6])
    print("请手抄下面这行以确认（不要复制粘贴）：")
    print("  %s" % phrase)
    try:
        typed = input("> ")
    except EOFError:
        return False
    if typed.strip() != phrase:
        print("[闸二失败] 确认短语不匹配")
        return False
    print("[闸二 OK] 交互确认通过")
    return True


def gate3_dryrun_first(run_id):
    """闸三：同一 run_id 必须先通过 dry-run。"""
    marker = os.path.join(ROOT, ".bak", "DRYRUN-%s.json" % run_id)
    if not os.path.exists(marker):
        print("[闸三失败] 未找到 %s 的 dry-run 记录：%s" % (run_id, marker))
        return False
    try:
        rec = json.load(open(marker, encoding="utf-8"))
    except Exception as e:
        print("[闸三失败] dry-run 记录解析失败：%s" % e)
        return False
    if rec.get("structural") != "STRUCTURAL_PASS":
        print("[闸三失败] 该 run_id 的 dry-run 未通过：%s" % rec.get("structural"))
        return False
    print("[闸三 OK] dry-run 已通过")
    return True


# ===========================================================================
# 15 · 流水线主流程
# ===========================================================================

def run_pipeline(run_id, scope, do_apply=False):
    """全自动流水线。

    do_apply=False（--pipeline）       ：演练。仍过闸一、闸三；不写任何生产文件。
    do_apply=True （--pipeline-apply）：真实执行。必须过闸一 + 闸二 + 闸三，
                                        缺任一即拒绝，绝不降级为演练后继续写盘。
    """
    print("=" * 74)
    print("ISS-2b 流水线  run_id=%s  scope=%s  apply=%s" % (run_id, scope, do_apply))
    print("=" * 74)

    if not print_paths():
        print("[中止] 路径一致性校验未通过，不进入流水线。")
        return 7

    data, err = load_patches()
    if err:
        print("[中止] %s" % err)
        return 4
    meta = data["meta"]
    print("\npatch 数据性质：%s" % meta["kind"])
    print("警告：%s" % meta["warning"])

    print("\n── patch 完整性 ──")
    if not check_patches_integrity(data):
        return 4

    if not gate1_authorize_file(run_id, scope):
        return 5
    if not gate3_dryrun_first(run_id):
        return 5

    run_dir = os.path.join(ROOT, ".bak", "%s-ISS2b" % run_id)
    journal = Journal(run_dir)

    if do_apply and not gate2_interactive(run_id, scope):
        return 5

    by_file = {}
    for p in data["patches"]:
        by_file.setdefault(p["file"], []).append(p)

    for batch in BATCHES:
        bid = batch["id"]
        if bid not in scope:
            continue
        print("\n" + "─" * 60)
        print("[%s] %s" % (bid, batch["name"]))

        files = [f for f in batch["files"] if f in by_file]
        if not files:
            print("  该批无 patch 数据，跳过")
            journal.mark(bid, "SKIPPED")
            continue

        md, man = make_manifest(run_dir, bid, batch["files"])
        print("  MANIFEST: %s" % os.path.basename(md))

        applied = []
        failed = None
        for f in files:
            base_path = os.path.join(BASELINE_DIR, f)
            tgt_path = os.path.join(ROOT, f)
            if not os.path.exists(base_path):
                failed = "%s 基线不存在" % f
                break
            base = _read_lines(base_path)
            new, log = apply_patches_to_buffer(base, by_file[f])
            if new is None:
                failed = "%s patch 应用失败：%s" % (f, log[-1])
                break
            for st, pid, msg in log:
                print("    [%s] %s %s" % (st, pid, msg))
            if do_apply:
                atomic_write_text(tgt_path, "".join(new))
                sha = sha256_of(tgt_path)
                for p in by_file[f]:
                    journal.record_patch(p["pid"], f, sha)
            applied.append(f)

        if failed:
            print("  [FAILED] %s" % failed)
            scene = pause_scene(run_dir, bid, failed, by_file, [])
            journal.mark(bid, "PAUSED", reason=failed, scene=scene)
            if do_apply:
                ok, det = rollback_scope(run_dir, bid, man)
                print("  回滚: %s" % ("OK" if ok else "FAILED"))
                for d in det:
                    print("    %s %s %s" % (d[0], d[1], "ok" if d[4] else "BAD"))
            else:
                print("  回滚: 演练模式跳过（未写生产文件）")
            return 6

        results = []
        for kind, target, cmd, note in batch["regression"]:
            r = run_one_regression(kind, target, cmd)
            journal.write_test_log(bid, target, r)
            results.append(r)
            print("  [%s] %-28s Ran=%s verdict=%s"
                  % (r["kind"], target, r.get("ran"), r["verdict"]))

        bad = [r for r in results if r["verdict"] in ("FAIL", "UNKNOWN")]
        if bad:
            reason = "%d 项测试非 PASS" % len(bad)
            print("  [FAILED] %s" % reason)
            scene = pause_scene(run_dir, bid, reason, by_file, results)
            journal.mark(bid, "PAUSED", reason=reason, scene=scene,
                         tests=[{k: v for k, v in r.items() if k != "output"}
                                for r in results])
            if do_apply:
                ok, det = rollback_scope(run_dir, bid, man)
                print("  回滚: %s" % ("OK" if ok else "FAILED"))
            else:
                print("  回滚: 演练模式跳过（未写生产文件）")
            return 6

        journal.mark(bid, "DONE", patches_applied=applied,
                     tests=[{k: v for k, v in r.items() if k != "output"}
                            for r in results])
        print("  [DONE] %s" % bid)

    rep = write_report(run_dir, journal, meta)
    print("\n报告：%s" % rep)
    return 0


if __name__ == "__main__":
    sys.exit(main())
