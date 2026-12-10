# 全项目自动实施 · 第一阶段成果与第二阶段方案

**日期**：2026-12-10
**协作模式**：自动实施、最终集中验收
**本轮范围**：仅执行器准备与方案完善。**未启动全项目真实执行，未修改生产源码，未启动 P-3/P-4/P-5。**
**状态**：等最终执行授权

---

## 一、第一阶段：三个阻断问题的修复

### 1.1 问题清单与状态

| # | 复审指出的问题 | 状态 | 位置 |
|---|---|---|---|
| 1 | 执行器路径与 ROOT 定位不一致 | **已修**（本轮） | `_verify_root` / 新增 `_verify_paths` |
| 2 | `--pipeline` 没有真实执行入口 | **已修**（上轮） | 新增 `--pipeline-apply` |
| 3 | 补丁锚点校验没有真正实现 | **已修**（上轮） | 新增 `locate_patch` |

### 1.2 问题 1 · 路径与 ROOT 定位

**实际排查结论**：`ROOT` 的推导公式本身是对的——`dirname(dirname(dirname(_SELF)))` 正确解析到 `/root/icarus-v152-dev`，`_verify_root()` 也能通过。真正的问题是**四个路径各用不同的推导方式，彼此没有交叉校验**：

| 路径 | 原推导方式 | 风险 |
|---|---|---|
| `ROOT` | `dirname(dirname(dirname(_SELF)))` | 硬编码三层深度 |
| `PATCHES_PATH` | `dirname(_SELF)/patches.json` | 与 ROOT 无关联校验 |
| `BASELINE_DIR` | `ROOT/.bak/1210-0222-P1` | **硬编码时间戳快照名** |
| `AUTH_FILE` | `ROOT/.bak/ISS2b-AUTHORIZE.json` | 与 ROOT 无关联校验 |

若 `executor.py` 被复制或移动到别处，`ROOT` 会静默算错而不报错；若 `.bak/1210-0222-P1` 被清理，要到流水线很晚才失败。

**修复内容**：

1. `_verify_root()` 增加**自指校验**：`ROOT/tools/iss2b-executor/executor.py` 必须就是 `_SELF`（用 `realpath` 比对），防止文件被移动后 ROOT 静默错位。
2. 新增 `_verify_paths()`：统一校验四个路径，逐项报告：
   - `ROOT` —— 锚点 + 自指
   - `PATCHES_PATH` —— 必须在 ROOT 之下且文件存在
   - `BASELINE_DIR` —— 目录存在且含 5 个基线源文件
   - `AUTH_FILE` —— 父目录存在（**文件本身不存在属正常未授权状态**，不判失败）
3. `BASELINE_DIR` 改为 `DEFAULT_BASELINE_NAME` 常量 + 可由 `--baseline-dir` 覆盖，不再在模块级假设某个时间戳目录一定可用。
4. `run_pipeline()` 开头强制跑 `print_paths()`，不一致即中止（退出码 7）。
5. 新增 `--check-paths` 独立入口。

**实测**：

```
── 路径一致性校验 ──
  [OK ] ROOT           ROOT=/root/icarus-v152-dev（锚点全部存在，自指校验通过）
  [OK ] PATCHES_PATH   /root/icarus-v152-dev/tools/iss2b-executor/patches.json（在 ROOT 下=True，存在=True）
  [OK ] BASELINE_DIR   /root/icarus-v152-dev/.bak/1210-0222-P1（目录存在=True，缺文件=无）
  [OK ] AUTH_FILE      /root/icarus-v152-dev/.bak/ISS2b-AUTHORIZE.json（父目录存在=True；文件存在=False——不存在属正常未授权）
  总判定：一致
```

反例（`--baseline-dir /tmp/nonexistent`）：

```
  [BAD] BASELINE_DIR   /tmp/nonexistent（目录存在=False，缺文件=['events.py','commit.py','validate.py','tick.py','tests/test_bplus.py']）
  总判定：不一致
  退出码 7
```

流水线遇路径不一致：`[中止] 路径一致性校验未通过，不进入流水线。`，退出码 7。

### 1.3 问题 2 · 真实执行入口

- `--pipeline` → `do_apply=False`（演练，仍过闸一、闸三，**不写任何生产文件**）
- `--pipeline-apply` → `do_apply=True`（**必须过闸一 + 闸二 + 闸三**）
- 两者互斥，同时给 → 退出码 2
- `--execute` 硬拦截**完全未动**

### 1.4 问题 3 · 锚点校验

`locate_patch()` 用 **anchor + ctx_before + base_text + ctx_after** 四段联合定位，不使用 `base_start` 行号。三种失败分开报：`ANCHOR_MISSING` / `ANCHOR_AMBIGUOUS` / `CONTEXT_MISMATCH`。

修此问题时发现并修了我自己造成的真实缺陷：`patches.json` 有 8 块纯插入 patch 的 `base_text` 为空、anchor 为重复空行，补 2 行上下文指纹后 42/42 唯一命中。

### 1.5 本轮边界确认

| 项 | 状态 |
|---|---|
| 生产源码（events/commit/validate/tick/test_bplus） | **未修改**，MD5 与开工时一致 |
| 原始基线 `.bak/1210-0222-P1/` | **未覆盖**，5 个文件 MD5 保持原值 |
| `BASELINE_FILES` 常量 | **未修改** |
| 三道授权闸 | **保留**，且锚点校验更严 |
| `--execute` | **仍硬拦截** |
| P-3 / P-4 / P-5 | **未启动** |

---

## 二、第二阶段：全项目实施的依赖图

### 2.1 阶段定义（来自冻结计划）

| 阶段 | 内容 | 交付物 | 计划出处 |
|---|---|---|---|
| **P-1** | 12 项 patch 规格与实施 | 12 项 patch 应用记录 + md5_after 表 | §1、§6.3 |
| **P-4** | 52 条测试逐条落实 | `tests/test_iss2b.py`（52 条） | §3、§6.3 |
| **P-3** | 模块导入与真实运行验证 | L1+L2+L3 三级全绿 + 完整输出 | §4、§6.3 |
| **P-5** | `--execute` 实现 | `--execute` 分支 + 审计日志格式 | §5、§6.3 |

### 2.2 依赖关系（硬约束）

```
P-1  ─────────────────────────────┐
（12 项 patch 已应用且可验证）        │
                                   ↓
                              P-4（52 条测试）
                              test_iss2b.py 要测 P-1 的改动
                                   ↓
                              P-3（L1→L2→L3）
                              跑 test_iss2b.py，需它先存在
                                   ↓
                              P-5（--execute）
                              要跑测试，需测试可用
```

**关键依赖说明**：

- **P-4 必须在 P-1 之后**：52 条测试里 R-CP-3a/3b/4a~4d 等直接验证锁凭据行为，P-1 的 C3 未落地时这些测试无从写起。
- **P-3 必须在 P-4 之后**：P-3 的 L1 是「模块可导入」，L2 是「`python3 -m unittest tests.test_iss2b -v` 跑通」，L3 是「`Ran 52 tests` 与冻结矩阵一致」。文件不存在时 P-3 只能是 `PENDING`。
- **P-5 必须在 P-3 之后**：`--execute` 要调用测试并解析结果，测试链路不通时实现出来也无法验证。
- **P-1 内部有子依赖**：`T1 → T2 → T3 → T5 → T4`；`E1 → E2 → C1 → C2 → P1.2`；`{E1,C1,C2} → T4`；`V1 → T1`；C3 独立。

### 2.3 当前实际进度

| 阶段 | 进度 | 卡在哪 |
|---|---|---|
| P-1 规格文档 | 12/12 七要素齐全，§1.8 内容有 2 处缺陷（`text`） | 修订提案待批 |
| P-1 实施 | **代码已改完**（42 块 patch 可重放），但**无原始应用记录** | 只能事后重建 |
| P-4 | **0/52** | 未启动 |
| P-3 | **0/3 级** | 依赖 P-4 |
| P-5 | **0%** | 依赖 P-3 |

---

## 三、执行顺序与每阶段动作

### 3.1 阶段 A · P-1 收尾（不需授权即可完成的部分）

| 步骤 | 动作 | 产出 | 是否需要授权 |
|---|---|---|---|
| A1 | 确认候选基线（5 文件 MD5 + 依据） | 候选基线表 | 否（只读） |
| A2 | 生成 12 项 patch 的正式应用记录 | `P1-PATCH-RECORD.md` + md5_after 表 | 否（当前代码已就位，记录为事后重建） |
| A3 | 产出 `text` 字段规格修订正式文件 | 修订记录 v2 | 否（文档） |
| A4 | 登记 R-A / R-B / PAUSED-NOTE / TEST-ROUNDS 为计划外变更 | 已有 | 否 |

**A 阶段完成后 P-1 的交付物即齐**，但「事后重建」性质不变，验收方需接受或要求重做。

### 3.2 阶段 B · P-4 实施（52 条测试）

| 步骤 | 动作 | 风险 |
|---|---|---|
| B1 | 读计划 §3 的 52 条用例定义 | — |
| B2 | 创建 `tests/test_iss2b.py` | 52 条逐条对齐计划，不得少写 |
| B3 | 跑 `python3 -m unittest tests.test_iss2b -v` | 必然有失败（47 个锁凭据问题） |
| B4 | 分析失败：区分生产缺陷 / 测试适配 / 环境 / 规格 | 关键：**不得改断言掩盖问题** |

**已知会失败的 47 项**：`test_bplus` 里 47 个测试写于 C3 之前，不传 `lock_token`。按计划 §2b 属 B 类，需在 fixture 里真实 `acquire_lock` 并在 `tearDown` 释放。这是**测试适配**，不是生产缺陷。

### 3.3 阶段 C · P-3 验证

| 级 | 内容 | 判据 |
|---|---|---|
| L1 | 模块可导入 | `import tests.test_iss2b` 无异常 |
| L2 | 测试可跑 | `python3 -m unittest tests.test_iss2b -v` 有 `Ran N tests` |
| L3 | 数量与矩阵一致 | `Ran 52 tests` 且逐条对得上冻结矩阵 |

**L1 通过 ≠ P-3 关闭**，必须三级全绿。

### 3.4 阶段 D · P-5 实现

| 步骤 | 动作 |
|---|---|
| D1 | 实现 `--execute` 分支（解除硬拦截的前提是 4 项待确认全消除） |
| D2 | 实现审计日志格式 |
| D3 | 用隔离副本验证，不碰生产 |

**注意**：`--execute` 硬拦截的解除条件写在代码里是「4 项待确认未消除」。P-5 实施意味着要改这个判断，这是**规格变更**，需明确授权。

---

## 四、验收矩阵草案

| # | 计划要求 | 判据 | 当前状态 | 阶段 |
|---|---|---|---|---|
| 1 | §1 十二项 patch 规格齐全（七要素） | 12/12 | 形式满足，2 处内容缺陷 | P-1 |
| 2 | §6.2 P-1 规格文档关闭 | 每项可独立实施 | 有条件满足 | P-1 |
| 3 | §6.3 P-1 实施交付 | 12 项应用记录 + md5_after | **不满足**（仅事后重建） | P-1 |
| 4 | §3 P-4 52 条测试 | `test_iss2b.py` 存在且 52 条 | **0/52** | P-4 |
| 5 | §3 R-CP-1 矩阵计数 | `countTestCases() == 52` | 未实施 | P-4 |
| 6 | §3 R-CP-2 test_bplus 全绿 | `Ran 256 / OK` | **FAILED (errors=47)** | P-4 |
| 7 | §3 R-CP-3 layers_resume 绿 | 退出码 0 | 未验证 | P-4 |
| 8 | §3 R-CP-4 crash_test 绿 | 退出码 0 | 未验证 | P-4 |
| 9 | §3 R-CP-5 simulate 无 write-config | 参数检查 | 未验证 | P-4 |
| 10 | §4 P-3 L1 | 模块导入 | **PENDING** | P-3 |
| 11 | §4 P-3 L2 | 测试可跑 | **PENDING** | P-3 |
| 12 | §4 P-3 L3 | 52 条与矩阵一致 | **PENDING** | P-3 |
| 13 | §5 P-5 `--execute` 实现 | 分支 + 审计日志 | **0%** | P-5 |
| 14 | 执行器：结构化 PATCHES | 42 块可定位 | **完成** | 已做 |
| 15 | 执行器：锚点校验 | 四段联合 | **完成** | 已做 |
| 16 | 执行器：路径一致性 | `_verify_paths` | **完成** | 已做 |
| 17 | 执行器：三道闸 | 拒绝路径实测 | **完成** | 已做 |
| 18 | 执行器：失败暂停/回滚/报告 | 代码已实现 | 演练验证，成功路径未跑 | 已做 |

---

## 五、阻断项与风险清单

### 5.1 阻断全项目自动实施的硬阻断

| # | 阻断 | 为什么阻断 | 谁能解除 |
|---|---|---|---|
| **H1** | `text` 字段规格修订未批准 | `validate.py` / `tick.py` 的 `ALLOWED_FIELDS` / `ALLOWED_CONTENT_KEYS` 含 `text`，依据是未批准的提案。撤销会导致系统不可运行，批准需复审方裁定 | 复审方 |
| **H2** | R-A / R-B / PAUSED-NOTE / TEST-ROUNDS 无书面授权 | 四项计划外变更，只有会话内口头指令 | 复审方追认 |
| **H3** | 12 项 patch 无原始应用记录 | 原始 diff 丢失，只能事后重建 | 复审方接受或要求重做 |
| **H4** | 基线漂移 | `BASELINE_FILES` 与当前 5 文件 MD5 不符，dry-run 恒 `STRUCTURAL_FAIL`，闸三恒拦 | 复审方确认候选基线 |
| **H5** | 47 个锁凭据错误 | `test_bplus` 无法全绿，`R-CP-2` 无法通过 | 阶段 B 实施时解决 |
| **H6** | `--execute` 硬拦截解除条件 | 代码写的是「4 项待确认未消除」，P-5 要改这个判断，属规格变更 | 复审方明确授权 |

### 5.2 风险（不阻断，但要知晓）

| # | 风险 | 影响 |
|---|---|---|
| R1 | 授权机制非密码学安全 | 单机同用户权限下，三道闸只能提高成本+留痕，不能保证「只有人能授权」 |
| R2 | `patches.json` 是事后重建 | 它证明「当前状态 = 基线 + 这 42 块」，但不证明「当时是这么改的」 |
| R3 | 64 个 R-* 编号与 52 条用例无映射表 | 计划未给映射，实施 P-4 时需自行建立并留档 |
| R4 | `--pipeline-apply` 成功路径未验证 | 需真实授权 + TTY，本轮未跑 |
| R5 | 52 条测试与既有 256 条的关系未定义 | `test_iss2b` 是新增还是合并进 `test_bplus`，计划未明说 |

---

## 六、本轮交付物

| 文件 | 说明 |
|---|---|
| `ISS2b-第一阶段与第二阶段方案.md` | 本文件 |
| `executor.py` | 含路径校验、真实执行入口、锚点校验 |
| `patches.json` | 42 块，含上下文指纹 |
| `test_executor_pipeline.py` | 29 项测试 |
| `ISS2b-路径校验修复.diff` | 本轮 129 行 diff |

### 本轮修改哈希

| 文件 | 改前 SHA-256 | 改后 SHA-256 |
|---|---|---|
| `executor.py` | `65be133ac064e3b7a0763dab36058fef29c85b5a0c709ad1e60954e86bf5d0b6` | `23acc29dd7d68fb7d7c1d5767d389d9afa2e7eb5fff245844eb5f631e74a4353` |

`executor.py` 大小 61659 字节，MD5 `59fada667e8c21dfc8855ed9af231d04`。

### 测试结果

```
tests.test_executor_pipeline   Ran 29 tests   OK
tests.test_rounds_recovery +
tests.test_reject_order +
tests.test_blocker_fix         Ran 42 tests   OK
```

---

## 七、本轮边界声明

- **未启动全项目真实执行**；
- **未修改生产源码**（5 个文件 MD5 与开工时完全一致）；
- **未覆盖原始基线**（`.bak/1210-0222-P1/` 5 个文件 MD5 保持原值）；
- **未启动 P-3 / P-4 / P-5**；
- **未伪造授权、未绕过 TTY 确认**；
- **未把演练结果伪装成真实执行结果**——所有「演练」字样均明确标注；
- 未把尚未获得授权的事项视为已授权（见 §5.1 六项硬阻断）。

**等待最终执行授权。**
