# ISS-2b 执行器现状审查与全自动流水线升级方案

**日期**：2026-12-10
**对象**：`tools/iss2b-executor/executor.py`（692 行，33092 字节，SHA-256 `23d529ec8c2fa07ade85f2e0a1e72b5eb2a9a1a005a5fa317ae245495e581164`）
**阶段**：第一阶段，只审查与设计，**未修改任何源码，未执行 `--execute`**
**原则**：在既有执行器上扩展，不新建第二套执行器

---

## 0 · 一句话结论

执行器的**静态防线做得相当扎实**（白名单双向校验、停止条件、回滚方案、原子写、三态判定都是真实现的），但它目前是**只读预检器，不是流水线**——补丁应用、测试执行、哈希记录、失败诊断、自动修复、报告生成这六块**一行代码都没有**，全部只在 `ROLLBACK_PLAN` 的文档字符串里描述过。

而且实测发现一个必须先解决的现实问题：**基线已漂移**，执行器现在连预检都过不了。

---

## 1 · 实测结果（本轮真跑过）

### 1.1 `--dry-run`

```
python3 tools/iss2b-executor/executor.py --dry-run
→ exit 0（脚本自身跑通）
→ 判定：STRUCTURAL_FAIL（结构性预检未通过）
```

失败项集中在基线 MD5 核对，5 个文件全部不符：

| 文件 | 实际 MD5 | 执行器期望值 |
|---|---|---|
| commit.py | `f7f9c728c88cff2a6383f8c25c2f03e8` | `5c58557ab3e19a501d750f840d0d82a2` |
| events.py | `7afb848424522a6c7e3ba886787495a3` | `f48679d1c58bd81e6ea7d7a0ab3fef39` |
| tick.py | `62557484372a708cc1d832ebdefa40da` | `ce5292c63ef496047901a156901282c6` |
| validate.py | `40e1cb47333f15a87b92e277aaa7da06` | `06715d0c1de68e7ca5072e3d4dc8d5e0` |
| tests/test_bplus.py | `7ee579407006f6c185d76fa1a0a54fe5` | `c24df66f02bb96585f8ad1b6183f4e7d` |

**原因**：P-1 期间的改动（rounds 持久化、PAUSED 语义、rounds 严格校验、test_bplus 断言同步）已经改了这 5 个文件，而 `BASELINE_FILES` 里记的还是改动前的旧基线。9 个文档和 9 个未改动的源文件（config.json、crash_test.py、manage.py、migrate.py、replay.py、scheduler.py、simulate.py、tests/test_layers_resume.py、verify.py）全部 `[OK]`。

**影响**：执行器当前无法用于任何实施动作——它自己的第一道闸就拦住了。这不是 bug，是基线该更新的信号；但**更新基线必须走复审**，不能在升级方案里悄悄改。

### 1.2 `--execute`

```
python3 tools/iss2b-executor/executor.py --execute
→ [拒绝] --execute 在本阶段被硬编码禁用（4 项待确认未消除，不具备执行资格）
```

拦截有效，硬编码在 `main()` 里，早于任何文件操作。

### 1.3 待人工确认项（执行器自报 4 项）

| 项 | 内容 |
|---|---|
| P-1 | 每个改动项的精确 old/new patch 规格尚未定义 |
| P-3（运行·剩余） | `tests/test_iss2b.py` 尚未创建，该命令待 P-4 后复验 |
| P-4 | 52 条测试尚未编写 |
| P-5 | `--execute` 路径尚未实现 |

---

## 2 · 现有能力逐项审查

### 2.1 dry-run

**已实现**。`run_dry_run()` 串起五项检查：`check_baseline()`（14 源 + 8 文档 MD5）、`check_environment()`（ROOT 锚点、依赖、`verify.check` 可用性）、`check_write_targets()`（白名单双向）、`check_regression_params()`（禁 `--write-config`）、批定义预览与 52 条总数核对。

**特点**：三态判定明确（`STRUCTURAL_PASS` / `PENDING_MANUAL` / `EXEC_ELIGIBLE`），且脚本自己在输出里强调「不得笼统称『通过』」——这一点做得对。

**缺**：dry-run 只做静态核对，**不模拟**补丁应用后的结果。没有「如果应用 B1，events.py 会变成什么样」的预览。

### 2.2 补丁应用

**完全未实现**。

`BATCHES` 里 `changes` 字段是**自然语言描述**（如 `"E1 新增 class IntegrityError(Exception)（:191 后）"`），不是可执行的 patch 数据。没有 old 文本、没有 new 文本、没有定位锚点、没有应用函数。

`ROLLBACK_PLAN` 第 5 节写了原子写流程（`<file>.iss2b.tmp` → fsync → 校验 md5 → `os.replace`），但那是**文档字符串**，没有对应代码。

**这是最大的缺口**：执行器知道自己该改什么（文字描述），但不知道怎么改（无结构化 patch）。

### 2.3 测试执行

**完全未实现**。

`BATCHES` 的 `regression` 字段记录了命令字符串（如 `"python3 -m unittest tests.test_bplus -v"`），但**没有任何代码去执行它**。没有 `subprocess`、没有 `unittest` 调用、没有结果解析。

执行器模块 docstring 明确承诺「不运行任何测试、不调用任何模型」——这是第一阶段的正确约束，但也说明测试执行是零。

### 2.4 哈希记录

**部分实现**。

有 `md5_of(path)` 工具函数，有 `BASELINE_FILES` 期望值表，有 `check_baseline()` 比对。但：

- 只有**静态期望值**，没有「应用后记录新 md5」的能力；
- 没有 `BATCH-MANIFEST.json` / `FULL-MANIFEST.json` 的**生成代码**，`ROLLBACK_PLAN` 描述了格式但没有写文件；
- 没有 `md5_after` 表——这正好也是 P-1 验收材料里指出的缺口。

### 2.5 失败处理

**部分实现**。

`STOP_CONDITIONS` 定义了 S1–S8 八条停止条件，语义清晰（S7 还专门区分了单批与全量两种回滚范围）。但：

- 只是**字典定义**，没有代码去检测这些条件是否触发；
- 没有失败分类（环境失败 / 补丁失败 / 测试失败 / 回归失败）；
- 没有失败后的诊断输出。

### 2.6 回滚能力

**设计完整，实现为零**。

`ROLLBACK_PLAN` 是这份代码里写得最扎实的部分：区分单批/全量两个范围、`kind` 相对 MANIFEST 起点而非全局固定、B2–B5 的 `test_iss2b.py` 一律 existing 不删、缓存清理限定 `test_iss2b*.pyc`、原子写流程、六条禁止事项。

**但这全部是字符串**。`main()` 里只有 `--rollback-plan` 把它打印出来，没有任何回滚执行代码。

### 2.7 能力汇总表

| 能力 | 状态 | 证据 |
|---|---|---|
| dry-run 静态预检 | **已实现** | `run_dry_run()` 五项检查 |
| 白名单双向校验 | **已实现** | `check_write_targets()` 正向+反向 |
| 危险参数拦截 | **已实现** | `check_regression_params()` |
| `--execute` 硬禁用 | **已实现** | `main()` 第 664 行 |
| 基线 MD5 核对 | **已实现**（但基线已漂移） | `check_baseline()` |
| 停止条件定义 | **已实现**（仅定义） | `STOP_CONDITIONS` S1–S8 |
| 回滚方案设计 | **已实现**（仅文档） | `ROLLBACK_PLAN` |
| 批定义 | **已实现**（自然语言） | `BATCHES` B1–B6 |
| **结构化 patch** | **未实现** | `changes` 是字符串 |
| **补丁应用** | **未实现** | 无应用函数 |
| **原子写** | **未实现** | 仅文档描述 |
| **测试执行** | **未实现** | 无 subprocess |
| **测试结果解析** | **未实现** | 无解析逻辑 |
| **MANIFEST 生成** | **未实现** | 仅文档描述 |
| **md5_after 记录** | **未实现** | 无 |
| **回滚执行** | **未实现** | 仅 `--rollback-plan` 打印 |
| **失败检测** | **未实现** | S1–S8 只是字典 |
| **失败诊断** | **未实现** | 无 |
| **自动修复** | **未实现** | 无 |
| **报告生成** | **未实现** | 无 |
| **日志落盘** | **未实现** | 只 print 到 stdout |

**统计**：21 项能力中，已实现 8 项（其中 3 项只是定义/文档），未实现 13 项。

---

## 3 · 缺失能力清单

按优先级分三档。

### P0 · 不补就无法实施的

| 编号 | 缺失 | 为什么是 P0 |
|---|---|---|
| M1 | 结构化 patch 数据 | `changes` 是中文描述，机器无法执行。没有它，补丁应用无从谈起 |
| M2 | 补丁应用引擎 | 定位锚点 → 校验 old 存在且唯一 → 替换 → 原子写 |
| M3 | MANIFEST 生成与落盘 | 没有它就没有回滚依据，违反「每项修改可回滚」 |
| M4 | 测试执行器 | 没有它「测试失败不能伪装成通过」无从保证 |
| M5 | 测试结果解析 | `Ran N tests / OK` 必须被机器读到，不能靠人眼看 |
| M6 | 基线更新机制 | 当前 5 个文件 MD5 已漂移，不解决就无法启动任何批次 |

### P1 · 决定流水线是否「自动」的

| 编号 | 缺失 | 作用 |
|---|---|---|
| M7 | 失败分类与诊断 | 把失败分成环境/补丁/测试/回归四类，各给不同处置 |
| M8 | 有限次自动修复 | 见 §4.3，必须带硬上限 |
| M9 | 回滚执行器 | 把 `ROLLBACK_PLAN` 变成代码 |
| M10 | 日志落盘 | 每条命令的 stdout/stderr 落文件，供事后复核 |
| M11 | diff 生成 | 每批应用后生成 unified diff，供人工复核 |

### P2 · 决定是否「可交付」的

| 编号 | 缺失 | 作用 |
|---|---|---|
| M12 | 最终报告生成 | 汇总各批状态、测试结果、哈希表、异常 |
| M13 | 失败自动暂停与现场保留 | 见 §4.5 |
| M14 | 执行状态持久化 | 中途崩溃后能续跑，不重复应用 |

---

## 4 · 升级方案

### 4.1 总体结构（在既有文件上扩展，不新建）

```
executor.py（现有 692 行）
├── 保留不动：BASELINE_FILES / WRITABLE_FILES / FORBIDDEN_PATHS
│             BATCHES / STOP_CONDITIONS / ROLLBACK_PLAN
│             check_* 五个函数 / run_dry_run / main 的 --execute 硬拦截
├── 新增 §8 PATCHES 结构化补丁表      ← M1
├── 新增 §9 apply / rollback 引擎     ← M2 M3 M9
├── 新增 §10 test runner + parser     ← M4 M5
├── 新增 §11 diagnose + repair        ← M7 M8
├── 新增 §12 journal（日志/状态）      ← M10 M14
├── 新增 §13 report                   ← M12
└── 新增 §14 run_pipeline             ← 串起来
```

**关键约束**：`main()` 里 `--execute` 的硬编码拦截**保留不动**。新流水线走独立入口 `--pipeline`，且该入口自带授权令牌校验（见 §4.6），不复用也不削弱 `--execute` 的拦截。

### 4.2 M1 · 结构化补丁表

把 `BATCHES[i]["changes"]` 的自然语言升级为可执行数据，**不改 `changes` 字段本身**（保留作人类可读摘要），新增并列的 `PATCHES`：

```python
PATCHES = {
    "E1": {
        "batch": "B1",
        "file": "events.py",
        "op": "insert_after",
        "anchor": "class EventError(Exception):\n    pass\n",
        "anchor_must_be_unique": True,
        "text": "\n\nclass IntegrityError(Exception):\n    \"\"\"事件流完整性错误。\"\"\"\n    pass\n",
        "expect_md5_after": None,      # 首次应用时由引擎回填
    },
    "E2": {
        "batch": "B1",
        "file": "events.py",
        "op": "insert_after",
        "anchor": "def read_records(path, repair=True):",
        "anchor_must_be_unique": True,
        "text": None,                   # 待 P-1 规格补齐
    },
    # C1 C2 C3 V1 T1 T2 T3 T4 T5 同构
}
```

**设计要点**：

- `op` 只允许四种：`insert_after` / `replace` / `delete` / `append`。不做正则替换，避免误伤。
- `anchor_must_be_unique=True` 时，锚点在文件中出现次数 ≠ 1 就**硬停**，不猜。
- `expect_md5_after` 首次为 `None`，引擎应用后回填并写进 MANIFEST，第二次起比对。
- **`text=None` 的 patch 视为「规格未补齐」**，`--pipeline` 启动前扫描，存在即拒绝启动。

### 4.3 M8 · 有限次自动修复

这是最需要克制的部分。设计如下：

```python
REPAIR_POLICY = {
    "max_attempts_per_patch": 2,      # 每个 patch 最多 2 次修复
    "max_attempts_per_batch": 3,      # 每批最多 3 次修复
    "max_total_attempts": 6,          # 全程最多 6 次，硬上限
    "repair_scope": "patch_text_only",# 只允许改 patch 的 text，不许改 anchor/op/file
    "forbid": [
        "改测试断言使其通过",
        "删测试或注释掉测试",
        "放宽 validate 白名单",
        "跳过失败测试",
        "修改 BASELINE_FILES 或 WRITABLE_FILES",
        "修改 STOP_CONDITIONS",
    ],
}
```

**三层上限**：单 patch 2 次、单批 3 次、全程 6 次。任一触顶即暂停等人工，**不自动提上限**。

**修复只能做什么**：当测试因「patch 应用后语法/导入错误」失败时，允许重新应用同一 patch（先回滚再重试），**不允许**修改测试期望值来迁就实现。

**修复不能做什么**：上面 `forbid` 六条是硬编码检查——引擎每次修复前比对 patch 的 `anchor`/`op`/`file` 三个字段是否被改过，改过即拒绝；同时扫描 `tests/` 下是否有 `@skip`、`assertTrue(True)`、被注释的断言，命中即停。

### 4.4 M4/M5 · 测试执行与解析

```python
def run_regression(batch, journal):
    results = []
    for kind, target, cmd, note in batch["regression"]:
        if kind == "unittest":
            r = subprocess.run(
                [sys.executable, "-m", "unittest", target, "-v"],
                capture_output=True, text=True, timeout=900, cwd=ROOT,
            )
        elif kind == "script":
            # 严禁追加 --write-config（check_regression_params 已静态拦截，这里再运行时拦一次）
            assert "--write-config" not in cmd
            r = subprocess.run(cmd.split(), capture_output=True, text=True,
                               timeout=900, cwd=ROOT)
        elif kind == "verify_api":
            continue    # B6 通过 import 调用，不 subprocess
        parsed = parse_test_output(r.stdout + r.stderr, r.returncode)
        journal.write(batch["id"], target, r)
        results.append(parsed)
    return results


def parse_test_output(text, rc):
    """解析 unittest 输出。判定只看 Ran/OK/FAILED 三行，不看退出码单独定论。"""
    ran = re.search(r"^Ran (\d+) tests? in", text, re.M)
    ok = re.search(r"^OK(?: \(.*\))?$", text, re.M)
    failed = re.search(r"^FAILED \((.*)\)$", text, re.M)
    return {
        "ran": int(ran.group(1)) if ran else None,
        "ok": bool(ok),
        "failed": failed.group(1) if failed else None,
        "rc": rc,
        # 三态：通过 / 失败 / 无法判定
        "verdict": ("PASS" if ok and ran else
                    "FAIL" if failed or rc != 0 else
                    "UNKNOWN"),
    }
```

**「测试失败不能伪装成通过」的四道保险**：

1. `verdict` 只有 `PASS` 才继续，`UNKNOWN` 与 `FAIL` 一样停下；
2. `ran` 为 `None`（没解析到 `Ran N tests`）一律判 `UNKNOWN`，防止「0 条测试也算 OK」；
3. 退出码与 `OK` 行**必须同时**满足才算 PASS；
4. 每批跑完把原始 stdout/stderr 全文落盘，报告里给出文件路径，供人工抽查。

### 4.5 M13 · 失败暂停与现场保留

```python
def pause_on_failure(batch_id, patch_id, reason, journal):
    """失败即暂停：保留全部现场，不自动继续。"""
    scene = os.path.join(BACKUP_ROOT, "FAIL-%s-%s" % (batch_id, ts()))
    os.makedirs(scene, exist_ok=True)
    # 1. 当前所有被改文件的原样快照
    for f in WRITABLE_FILES:
        if os.path.exists(os.path.join(ROOT, f)):
            shutil.copy2(os.path.join(ROOT, f), os.path.join(scene, f.replace("/", "__")))
    # 2. 该批 MANIFEST
    # 3. 失败的 patch 定义（含 text，便于复核是不是 patch 本身写错了）
    # 4. 完整测试输出
    # 5. 当前 unified diff（相对该批起点）
    # 6. 失败摘要 README.txt：谁、在哪一步、期望什么、实际什么
    journal.mark_paused(batch_id, patch_id, reason)
    print("[PAUSED] 现场已保留：%s" % scene)
    print("[PAUSED] 不自动继续。人工复核后由 --resume 决定下一步。")
    return "PAUSED"
```

**现场保留六样**：文件快照、MANIFEST、失败的 patch 定义、测试全文、当前 diff、README 摘要。少一样都不算「可复核」。

### 4.6 M14 · 执行状态持久化 + 授权令牌

**状态文件**：`.bak/<MMDD-HHMM>-ISS2b/RUN-STATE.json`

```json
{
  "run_id": "1210-1340-ISS2b",
  "started_at": "2026-12-10T13:40:00+08:00",
  "baseline_md5": {"events.py": "...", "...": "..."},
  "batches": {
    "B1": {"status": "DONE", "attempts": 0, "patches_applied": ["E1","E2"],
           "md5_after": {"events.py": "..."}},
    "B2": {"status": "PAUSED", "attempts": 2, "patches_applied": ["C1"],
           "paused_at": "C2", "reason": "test_bplus FAILED (2 failures)"}
  },
  "total_repair_attempts": 2
}
```

**断点续跑**：`--resume` 读 `RUN-STATE.json`，从 `PAUSED` 那批的 `paused_at` 那一步继续，**已 `DONE` 的批次不重跑**。

**授权令牌**：`--pipeline` 必须带 `--i-authorize-iss2b=<RUN_ID>`，且该值必须等于已存在的 `RUN-STATE.json` 的 `run_id` 或由人工首次创建。没有令牌直接拒绝，与 `--execute` 的硬拦截同一级别。

---

## 5 · 如何保证修改范围严格受计划约束

这是用户第 4 问，单独成节。

### 5.1 已有防线（执行器里真实现的，保留）

| 防线 | 位置 | 作用 |
|---|---|---|
| 白名单双向校验 | `check_write_targets()` | 正向：批次登记的文件必须白名单内；反向：白名单文件必须被登记（不留孤儿） |
| 黑名单 | `FORBIDDEN_PATHS` | inner、config.json、replay.py 等 10 项禁止 |
| 危险参数拦截 | `check_regression_params()` | 禁 `--write-config` |
| `--execute` 硬禁用 | `main()` | 早于任何文件操作 |

### 5.2 需新增的防线

| 防线 | 实现 |
|---|---|
| **patch 必须登记** | 应用前查 `PATCHES[id]["batch"]` 是否等于当前批；不等即拒 |
| **文件必须在批内** | `patch["file"]` 必须在该批 `files` 列表里 |
| **锚点唯一性** | 锚点出现次数 ≠ 1 硬停，不猜位置 |
| **不许删测试** | 应用前后扫描 `tests/` 下 `@skip`、`assertTrue(True)`、被注释的 `assert`，数量增加即停 |
| **不许放宽校验** | 应用前后比对 `validate.ALLOWED_FIELDS` 与 `tick.ALLOWED_CONTENT_KEYS`，值变了即停（除非该 patch 就是 V1/T2） |
| **不许动冻结文档** | `FROZEN_DOCS` 的 8 份文档 MD5 全程不变，每批前后各查一次 |
| **不许动用户数据** | `FORBIDDEN_PATHS` 已含 `inner`，另在每批前后确认 `inner/` 的 mtime 与文件数不变（不 open、不 walk 内容，只 stat 目录项数） |
| **范围扩散检测** | 每批结束比对「实际改动的文件集合」是否等于「该批 files 集合」，多一个即停 |

### 5.3 三道闸的顺序

```
启动前：基线核对 → patch 完整性（text 不能是 None）→ 授权令牌
每批前：MANIFEST 快照 → 冻结文档 MD5 → inner 目录指纹
每批后：范围扩散检测 → 禁删测试扫描 → 校验白名单未放宽 → 冻结文档 MD5 → inner 指纹
```

任一道不过即 `PAUSED`，不进下一批。

---

## 6 · 修改 diff（方案预览，未应用）

以下是升级后 `executor.py` 的**新增部分**，以 diff 形式给出。**本轮未写入生产文件**，仅作为方案供复审。

```diff
--- a/tools/iss2b-executor/executor.py
+++ b/tools/iss2b-executor/executor.py
@@ -54,6 +54,8 @@
 import argparse
 import hashlib
 import json
+import re
+import shutil
+import subprocess
 import sys
 import time
 from datetime import datetime
@@ -693,3 +695,410 @@
 if __name__ == "__main__":
     sys.exit(main())
+
+
+# ===========================================================================
+# 8 · 结构化补丁表（M1）
+# ===========================================================================
+# 与 BATCHES[i]["changes"] 并存：changes 保留人类可读摘要，PATCHES 供机器执行。
+# text=None 表示规格未补齐，--pipeline 启动前扫描，存在即拒绝启动。
+
+PATCHES = {
+    # B1
+    "E1": {"batch": "B1", "file": "events.py", "op": "insert_after",
+           "anchor": None, "text": None, "expect_md5_after": None},
+    "E2": {"batch": "B1", "file": "events.py", "op": "insert_after",
+           "anchor": None, "text": None, "expect_md5_after": None},
+    # B2
+    "C1": {"batch": "B2", "file": "commit.py", "op": "replace",
+           "anchor": None, "text": None, "expect_md5_after": None},
+    "C2": {"batch": "B2", "file": "commit.py", "op": "replace",
+           "anchor": None, "text": None, "expect_md5_after": None},
+    "P1.2": {"batch": "B2", "file": "tests/test_bplus.py", "op": "replace",
+             "anchor": None, "text": None, "expect_md5_after": None},
+    # B3
+    "V1": {"batch": "B3", "file": "validate.py", "op": "replace",
+           "anchor": None, "text": None, "expect_md5_after": None},
+    # B4
+    "T1": {"batch": "B4", "file": "tick.py", "op": "replace",
+           "anchor": None, "text": None, "expect_md5_after": None},
+    "T2": {"batch": "B4", "file": "tick.py", "op": "replace",
+           "anchor": None, "text": None, "expect_md5_after": None},
+    "T3": {"batch": "B4", "file": "tick.py", "op": "insert_after",
+           "anchor": None, "text": None, "expect_md5_after": None},
+    "T5": {"batch": "B4", "file": "tick.py", "op": "replace",
+           "anchor": None, "text": None, "expect_md5_after": None},
+    # B5
+    "T4": {"batch": "B5", "file": "tick.py", "op": "replace",
+           "anchor": None, "text": None, "expect_md5_after": None},
+    "C3": {"batch": "B5", "file": "commit.py", "op": "replace",
+           "anchor": None, "text": None, "expect_md5_after": None},
+}
+
+
+# ===========================================================================
+# 9 · 补丁应用 / MANIFEST / 回滚引擎（M2 M3 M9）
+# ===========================================================================
+
+ALLOWED_OPS = ("insert_after", "replace", "delete", "append")
+
+
+def check_patch_completeness():
+    """启动前扫描：任何 text/anchor 为 None 的 patch 都视为规格未补齐。"""
+    missing = [k for k, v in PATCHES.items()
+               if v["text"] is None or (v["op"] != "append" and v["anchor"] is None)]
+    if missing:
+        print("[拒绝启动] 以下 patch 规格未补齐：%s" % ", ".join(sorted(missing)))
+        print("           请先补 PATCHES[<id>] 的 anchor 与 text。")
+        return False
+    return True
+
+
+def apply_patch(pid, journal):
+    """应用单个 patch。返回 (ok, detail)。"""
+    p = PATCHES[pid]
+    if p["op"] not in ALLOWED_OPS:
+        return False, "非法 op: %r" % p["op"]
+
+    path = os.path.join(ROOT, p["file"])
+    with open(path, "r", encoding="utf-8") as f:
+        src = f.read()
+
+    if p["op"] == "append":
+        new = src + p["text"]
+    else:
+        n = src.count(p["anchor"])
+        if n != 1:
+            return False, "锚点出现 %d 次（要求恰好 1 次），拒绝猜测位置" % n
+        if p["op"] == "insert_after":
+            i = src.index(p["anchor"]) + len(p["anchor"])
+            new = src[:i] + p["text"] + src[i:]
+        elif p["op"] == "replace":
+            new = src.replace(p["anchor"], p["text"], 1)
+        else:  # delete
+            new = src.replace(p["anchor"], "", 1)
+
+    if new == src:
+        return False, "应用后内容无变化，patch 可能写错"
+
+    # 原子写：tmp → fsync → 校验 → os.replace
+    tmp = path + ".iss2b.tmp"
+    try:
+        with open(tmp, "w", encoding="utf-8") as f:
+            f.write(new)
+            f.flush()
+            os.fsync(f.fileno())
+        os.replace(tmp, path)
+    except Exception as e:
+        if os.path.exists(tmp):
+            os.remove(tmp)
+        return False, "原子写失败：%s" % e
+
+    md5_after = md5_of(path)
+    if p["expect_md5_after"] and md5_after != p["expect_md5_after"]:
+        return False, "应用后 md5 不符：期望 %s 实际 %s" % (p["expect_md5_after"], md5_after)
+    p["expect_md5_after"] = md5_after
+    journal.record_patch(pid, p["file"], md5_after)
+    return True, md5_after
+
+
+def make_manifest(scope, files):
+    """scope = 'FULL' 或 'B1'..'B5'。生成 MANIFEST 并落盘。"""
+    ts = datetime.now().strftime("%m%d-%H%M")
+    d = os.path.join(ROOT, ".bak", "%s-ISS2b%s" % (ts, "" if scope == "FULL" else "-" + scope))
+    os.makedirs(d, exist_ok=True)
+    man = {}
+    for f in files:
+        src = os.path.join(ROOT, f)
+        if os.path.exists(src):
+            man[f] = {"kind": "existing", "md5_before": md5_of(src)}
+            dst = os.path.join(d, f.replace("/", "__"))
+            shutil.copy2(src, dst)
+        else:
+            man[f] = {"kind": "new", "md5_before": None}
+    name = "FULL-MANIFEST.json" if scope == "FULL" else "BATCH-MANIFEST.json"
+    with open(os.path.join(d, name), "w", encoding="utf-8") as fp:
+        json.dump(man, fp, ensure_ascii=False, indent=2)
+    return d, man
+
+
+def rollback(manifest_dir, manifest, journal):
+    """按 kind 回滚：existing 恢复副本，new 删除。顺序固定。"""
+    order = ["events.py", "commit.py", "validate.py", "tick.py",
+             "tests/test_bplus.py", "tests/test_iss2b.py"]
+    ok = True
+    for f in order:
+        if f not in manifest:
+            continue
+        m = manifest[f]
+        dst = os.path.join(ROOT, f)
+        if m["kind"] == "existing":
+            src = os.path.join(manifest_dir, f.replace("/", "__"))
+            shutil.copy2(src, dst)
+            if md5_of(dst) != m["md5_before"]:
+                print("[S7] 回滚后 md5 不符：%s 期望 %s 实际 %s"
+                      % (f, m["md5_before"], md5_of(dst)))
+                ok = False
+        else:
+            if os.path.exists(dst):
+                os.remove(dst)
+            if os.path.exists(dst):
+                print("[S7] 回滚后仍存在：%s" % f)
+                ok = False
+    # 缓存清理：只删 test_iss2b*.pyc
+    pyc_dir = os.path.join(ROOT, "tests", "__pycache__")
+    if os.path.isdir(pyc_dir):
+        for n in os.listdir(pyc_dir):
+            if n.startswith("test_iss2b") and n.endswith(".pyc"):
+                os.remove(os.path.join(pyc_dir, n))
+    if not ok:
+        print("[S7] 回滚验证失败，立即停止，等待人工介入")
+    return ok
+
+
+# ===========================================================================
+# 10 · 测试执行与解析（M4 M5）
+# ===========================================================================
+
+TEST_TIMEOUT = 900
+
+
+def parse_test_output(text, rc):
+    """三态判定。UNKNOWN 与 FAIL 同等对待——不得伪装成通过。"""
+    ran = re.search(r"^Ran (\d+) tests? in", text, re.M)
+    ok = re.search(r"^OK(?: \(.*\))?$", text, re.M)
+    failed = re.search(r"^FAILED \((.*)\)$", text, re.M)
+    n = int(ran.group(1)) if ran else None
+    if ok and n is not None and rc == 0:
+        verdict = "PASS"
+    elif failed or rc != 0:
+        verdict = "FAIL"
+    else:
+        verdict = "UNKNOWN"   # 没解析到 Ran、没 OK、rc 又是 0 → 不可信
+    return {"ran": n, "ok": bool(ok), "failed": failed.group(1) if failed else None,
+            "rc": rc, "verdict": verdict}
+
+
+def run_regression(batch, journal):
+    results = []
+    for kind, target, cmd, note in batch["regression"]:
+        if kind == "verify_api":
+            results.append({"kind": kind, "target": target, "verdict": "SKIP_API"})
+            continue
+        if "--write-config" in cmd:
+            results.append({"kind": kind, "target": target, "verdict": "FAIL",
+                            "detail": "命令含 --write-config，运行时再次拦截"})
+            continue
+        argv = ([sys.executable, "-m", "unittest", target, "-v"]
+                if kind == "unittest" else cmd.split())
+        try:
+            r = subprocess.run(argv, capture_output=True, text=True,
+                               timeout=TEST_TIMEOUT, cwd=ROOT)
+            out = r.stdout + r.stderr
+            parsed = parse_test_output(out, r.returncode)
+        except subprocess.TimeoutExpired:
+            out, parsed = "", {"verdict": "FAIL", "detail": "超时 %ds" % TEST_TIMEOUT}
+        parsed.update({"kind": kind, "target": target})
+        journal.write_test_log(batch["id"], target, out, parsed)
+        results.append(parsed)
+    return results
+
+
+# ===========================================================================
+# 11 · 失败诊断与有限次修复（M7 M8）
+# ===========================================================================
+
+REPAIR_POLICY = {
+    "max_attempts_per_patch": 2,
+    "max_attempts_per_batch": 3,
+    "max_total_attempts": 6,
+    "repair_scope": "patch_text_only",
+    "forbid": [
+        "改测试断言使其通过", "删测试或注释掉测试", "放宽 validate 白名单",
+        "跳过失败测试", "修改 BASELINE_FILES 或 WRITABLE_FILES", "修改 STOP_CONDITIONS",
+    ],
+}
+
+
+def diagnose(batch, results):
+    """把失败分成四类，各给不同处置建议。"""
+    bad = [r for r in results if r["verdict"] in ("FAIL", "UNKNOWN")]
+    if not bad:
+        return {"class": "NONE", "items": []}
+    classes = []
+    for r in bad:
+        t = r.get("target", "")
+        if r.get("detail", "").startswith("超时"):
+            classes.append(("ENV", t, "超时，可能是环境问题，不自动重试"))
+        elif t == "tests.test_bplus":
+            classes.append(("TEST_BPLUS", t, "既有测试失败——先判断是不是本批 patch 引入的"))
+        elif t == "tests.test_iss2b":
+            classes.append(("TEST_NEW", t, "新增测试失败——检查 patch 是否写错"))
+        else:
+            classes.append(("REGRESSION", t, "回归脚本失败"))
+    return {"class": classes[0][0], "items": classes}
+
+
+def try_repair(pid, journal, state):
+    """有限次修复：只允许回滚该 patch 再重试，不许改 patch 结构。"""
+    if state["total_repair_attempts"] >= REPAIR_POLICY["max_total_attempts"]:
+        return False, "已达全程上限 %d 次" % REPAIR_POLICY["max_total_attempts"]
+    if state["batch_attempts"] >= REPAIR_POLICY["max_attempts_per_batch"]:
+        return False, "已达本批上限 %d 次" % REPAIR_POLICY["max_attempts_per_batch"]
+    if state["patch_attempts"].get(pid, 0) >= REPAIR_POLICY["max_attempts_per_patch"]:
+        return False, "该 patch 已达上限 %d 次" % REPAIR_POLICY["max_attempts_per_patch"]
+    state["total_repair_attempts"] += 1
+    state["batch_attempts"] += 1
+    state["patch_attempts"][pid] = state["patch_attempts"].get(pid, 0) + 1
+    journal.record_repair(pid, state["total_repair_attempts"])
+    return True, "第 %d 次修复尝试" % state["total_repair_attempts"]
+
+
+# ===========================================================================
+# 12 · 日志与状态（M10 M14）
+# ===========================================================================
+
+class Journal:
+    def __init__(self, run_dir):
+        self.dir = run_dir
+        os.makedirs(self.dir, exist_ok=True)
+        self.state_path = os.path.join(self.dir, "RUN-STATE.json")
+        self.state = {"run_id": os.path.basename(run_dir),
+                      "batches": {}, "total_repair_attempts": 0,
+                      "batch_attempts": 0, "patch_attempts": {}}
+
+    def _flush(self):
+        with open(self.state_path, "w", encoding="utf-8") as f:
+            json.dump(self.state, f, ensure_ascii=False, indent=2)
+
+    def record_patch(self, pid, f, md5_after):
+        self.state.setdefault("patches", {})[pid] = {"file": f, "md5_after": md5_after}
+        self._flush()
+
+    def record_repair(self, pid, n):
+        self._flush()
+
+    def write_test_log(self, batch_id, target, text, parsed):
+        p = os.path.join(self.dir, "TEST-%s-%s.log" % (batch_id, target.replace(".", "_")))
+        with open(p, "w", encoding="utf-8") as f:
+            f.write(text)
+            f.write("\n\n--- parsed ---\n")
+            f.write(json.dumps(parsed, ensure_ascii=False, indent=2))
+
+    def mark_batch(self, batch_id, status, **kw):
+        self.state["batches"].setdefault(batch_id, {}).update({"status": status, **kw})
+        self.state["batch_attempts"] = 0
+        self._flush()
+
+    def mark_paused(self, batch_id, patch_id, reason):
+        self.state["batches"].setdefault(batch_id, {}).update(
+            {"status": "PAUSED", "paused_at": patch_id, "reason": reason})
+        self._flush()
+
+
+# ===========================================================================
+# 13 · 现场保留（M13）
+# ===========================================================================
+
+def pause_on_failure(batch_id, patch_id, reason, journal, manifest_dir, manifest):
+    ts = datetime.now().strftime("%m%d-%H%M%S")
+    scene = os.path.join(ROOT, ".bak", "FAIL-%s-%s" % (batch_id, ts))
+    os.makedirs(scene, exist_ok=True)
+    for f in WRITABLE_FILES:
+        src = os.path.join(ROOT, f)
+        if os.path.exists(src):
+            shutil.copy2(src, os.path.join(scene, f.replace("/", "__")))
+    shutil.copy2(os.path.join(manifest_dir,
+                              "FULL-MANIFEST.json" if manifest_dir.endswith("ISS2b")
+                              else "BATCH-MANIFEST.json"),
+                 os.path.join(scene, "MANIFEST.json"))
+    with open(os.path.join(scene, "FAILED-PATCH.json"), "w", encoding="utf-8") as f:
+        json.dump({"batch": batch_id, "patch": patch_id,
+                   "patch_def": PATCHES.get(patch_id, {})}, f,
+                  ensure_ascii=False, indent=2)
+    with open(os.path.join(scene, "README.txt"), "w", encoding="utf-8") as f:
+        f.write("ISS-2b 执行暂停现场\n")
+        f.write("批次：%s\npatch：%s\n原因：%s\n时间：%s\n"
+                % (batch_id, patch_id, reason, datetime.now().isoformat()))
+    journal.mark_paused(batch_id, patch_id, reason)
+    print("[PAUSED] 现场已保留：%s" % scene)
+    print("[PAUSED] 不自动继续，人工复核后用 --resume 决定下一步。")
+    return "PAUSED"
+
+
+# ===========================================================================
+# 14 · 报告（M12）
+# ===========================================================================
+
+def write_report(run_dir, journal):
+    p = os.path.join(run_dir, "REPORT.md")
+    lines = ["# ISS-2b 执行报告", "",
+             "run_id: %s" % journal.state["run_id"],
+             "修复尝试总数: %d / %d"
+             % (journal.state["total_repair_attempts"],
+                REPAIR_POLICY["max_total_attempts"]), ""]
+    lines.append("| 批次 | 状态 | 应用 patch | 暂停于 | 原因 |")
+    lines.append("|---|---|---|---|---|")
+    for bid, b in sorted(journal.state["batches"].items()):
+        lines.append("| %s | %s | %s | %s | %s |"
+                     % (bid, b.get("status", "-"),
+                        ", ".join(b.get("patches_applied", [])) or "-",
+                        b.get("paused_at", "-"), b.get("reason", "-")))
+    lines.append("")
+    lines.append("## 哈希表")
+    lines.append("| patch | 文件 | md5_after |")
+    lines.append("|---|---|---|")
+    for pid, v in sorted(journal.state.get("patches", {}).items()):
+        lines.append("| %s | %s | `%s` |" % (pid, v["file"], v["md5_after"]))
+    with open(p, "w", encoding="utf-8") as f:
+        f.write("\n".join(lines) + "\n")
+    return p
```

**说明**：以上 diff 是**方案预览**。其中 `PATCHES` 全部 `anchor`/`text` 为 `None`，表示 12 项 patch 规格尚未补齐——这正是 `check_patch_completeness()` 会拦住的情况。补规格本身是另一项工作（属 P-1 的 patch 记录交付物）。

---

## 7 · 验证方法

升级后怎么证明它可信，分四层。

### 7.1 静态自检（不跑任何测试）

| 检查 | 方法 | 通过标准 |
|---|---|---|
| patch 完整性 | `check_patch_completeness()` | 12 项全有 anchor + text |
| op 合法性 | 遍历 `PATCHES` | 全在 `ALLOWED_OPS` |
| 批归属 | 遍历 | `PATCHES[k]["batch"]` 在 `BATCHES` 里，且 `file` 在该批 `files` 里 |
| 白名单未变 | diff `WRITABLE_FILES` | 与 v10 完全一致 |
| 停止条件未变 | diff `STOP_CONDITIONS` | 与 v10 完全一致 |

### 7.2 干跑（在隔离副本里）

```
1. cp -a /root/icarus-v152-dev /tmp/iss2b-dryrun
2. 在副本里跑 --pipeline --dry-apply
3. 断言：所有 patch 应用成功、所有 MANIFEST 生成、所有测试通过
4. 断言：副本内 5 个文件 md5 == 预期 md5_after
5. 断言：原项目 5 个文件 md5 完全没变
6. 删副本
```

第 5 条是关键——**干跑不能碰生产**。

### 7.3 回滚演练

```
1. 副本里跑完整 pipeline 到 B3
2. 手动 --rollback B3
3. 断言：validate.py md5 回到 B3 前的值
4. 断言：tests/test_iss2b.py 仍存在（B3 的 kind=existing）
5. 再 --rollback B1
6. 断言：tests/test_iss2b.py 被删除（B1 的 kind=new）
7. 断言：events.py 回到初始 md5
8. 断言：tests/__pycache__/test_iss2b*.pyc 被清理，test_bplus*.pyc 未动
```

### 7.4 故障注入（证明它不会伪装成功）

| 注入 | 期望行为 |
|---|---|
| 把某 patch 的 anchor 改成文件中出现两次的字符串 | 硬停，报「锚点出现 2 次」 |
| 把某测试改成必失败 | pipeline 判 `FAIL`，暂停，现场保留，不继续下一批 |
| 把测试输出改成只有 `OK` 没有 `Ran` | 判 `UNKNOWN`，暂停 |
| 把某测试加 `@skip` | 禁删测试扫描命中，暂停 |
| 把 `ALLOWED_FIELDS` 少写一个字段 | 校验白名单扫描命中，暂停 |
| 让 `os.replace` 抛异常 | 原子写失败，原文件未受影响，该 patch 视为未应用 |
| 修复尝试超过 2 次 | 触顶暂停，不自动提上限 |
| 删掉 `RUN-STATE.json` 后 `--resume` | 拒绝，要求重新开始 |

---

## 8 · 与 P-3 / P-4 / P-5 的边界

本方案**不启动**这三项，也不替它们做任何事：

| 阶段 | 本方案是否触及 |
|---|---|
| P-3 | 否。执行器只在 pipeline 里调 `tests.test_bplus` 等既有测试，不创建 `test_iss2b.py` |
| P-4 | 否。52 条测试的编写不在本方案范围；`PATCHES` 里也没有写测试的 patch |
| P-5 | 否。`--execute` 的硬拦截保留不动，新入口 `--pipeline` 独立且自带令牌 |

`--pipeline` 与 `--execute` 是两条不同的路：前者跑 B1–B6 的源码改动与测试，后者是 ISS-2b 的端到端执行。本方案只涉及前者，且**尚未实现**。

---

## 9 · 必须先解决的三件事

按顺序：

1. **基线漂移**（§1.1）。5 个文件的 MD5 已因 P-1 改动而变，`BASELINE_FILES` 需要更新。但更新基线等于重新定义「什么是初始状态」，必须由复审方确认新基线，不能在升级里悄悄改。
2. **12 项 patch 规格**（§4.2）。`PATCHES` 现在全是 `None`，补规格是独立工作，正好对应 P-1 验收材料里缺的「12 项 patch 应用记录」。
3. **`test_iss2b.py` 不存在**。B1 起就要往这个文件里写测试，但文件还没创建，且创建它属 P-4。

这三件事不解决，`--pipeline` 即使写好了也跑不起来——`check_patch_completeness()` 会直接拒绝启动。这是设计使然，不是缺陷。

---

## 10 · 本轮边界声明

- 未修改 `executor.py` 或任何其他源码文件；
- 未执行 `--execute`（实测确认拦截有效）；
- 未创建 `test_iss2b.py`；
- 未启动 P-3 / P-4 / P-5；
- 实跑过 `--dry-run` 与 `--execute` 两次，均为只读。

**升级方案待复审，实现待单独授权。**
