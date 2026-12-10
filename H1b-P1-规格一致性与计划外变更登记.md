# P-1 规格一致性与计划外变更登记

**日期**：2026-12-10
**性质**：规格文档整理 + 计划外变更单独登记
**前置**：自主实施授权书 v1.0 第二节 A 块

---

## 一、`text` 字段的规格一致性

### 1.1 问题

计划 v12.1 有**两处**白名单都漏了 `text`，而 `text` 是运行必需字段。

| 位置 | 计划原文 | 是否含 text |
|---|---|---|
| §1.6 V1 · `validate.ALLOWED_FIELDS` | `("op", "id", "note", "rid", "eid", "t", "round_seq")` | **否** |
| §1.8 T2 · `tick.ALLOWED_CONTENT_KEYS` | `("op", "id", "note")` | **否** |

### 1.2 为什么 `text` 是必需的（运行层面硬约束）

| 证据 | 位置 | 内容 |
|---|---|---|
| 消费端读 text | `replay.py:50` | `task["text"] = rec.get("text", "")` —— create 分支只读 text |
| 消费端读 note | `replay.py:64-88` | note/defer/close/drop/promote 五个分支读 `note` 并 append 到 `notes` |
| 上下文拼装读 text | `tick.py:217` | `"- [%s] 试过 %d 次：%s" % (t["id"], t["attempts"], t["text"])` |
| 生产端写 text | `tick.py::script_model()` | `{"op": "create", "id": ..., "text": "第 %d 轮想到的一件事" % ...}` |
| 模块文档声明 | `replay.py:6` | `id / text / status / legacy /` |

**两处必须同时含 `text`，缺一不可**：

- 只在 `ALLOWED_FIELDS` 缺 → `validate_ops` 的 `extra = set(op) - set(ALLOWED_FIELDS)` 把 `text` 判非法 → 该 op 进 rejected → **整轮被拒**，正常轮跑不起来；
- 只在 `ALLOWED_CONTENT_KEYS` 缺 → 校验通过，但字段重建 `{k: op[k] for k in ALLOWED_CONTENT_KEYS if k in op}` 把 `text` 过滤掉 → 落盘 create 无内容 → 重放后所有任务文本为空。

### 1.3 一致性处置

**代码现状**（`validate.py:75`、`tick.py:652`）两处均已含 `text`，与运行需求一致。

**规格现状**：v12.1 原文两处均未含 `text`，与代码不一致。

**处置**：本条作为**规格修订提案**（已有独立文件 `H1b-计划-v121-§1.8字段白名单修订记录.md`），**尚未获得书面批准**，因此：

- 代码保持现状（撤销会导致系统不可运行，见 §1.4）；
- 规格文档的修订状态记为 **PENDING_APPROVAL**，不记为「已生效」；
- 候选基线中 `validate.py` 与 `tick.py` 继续挂 `PENDING_VERIFY`。

### 1.4 撤销 `text` 的后果（为何不做）

| 影响面 | 后果 |
|---|---|
| 功能 | 正常轮无法运行——`script_model` 产出的 create 被判非法字段，T1 整轮拒绝 |
| 数据 | 已有落盘 create 记录带 `text`，重建时被过滤，任务文本丢失 |
| 测试 | `test_blocker_fix.py::TestCreateTextField` 6 项失败 |
| 替代路径 | 需把 `replay.py` 改成从 `note` 读 create 内容 + 数据迁移，且 `note` 语义已被 `notes` 列表占用 |

**结论：不撤销。** 等待复审批准修订。

---

## 二、计划外变更登记

以下三项**不在**计划 §2 的 12 项之内，来源为会话内口头指令，**无书面范围变更单**。

### 2.1 R-A · rounds 持久化到最小版 pending

| 项 | 内容 |
|---|---|
| 位置 | `tick.py:600-612` |
| 内容 | 首次落盘 pending 时写顶层 `"rounds": prepared["state_patch"]["rounds"]` |
| 计划依据 | **无**。计划全文 `rounds` 命中 7 处，全是 `args.rounds`（CLI 参数）与 `state_patch.rounds`（既有逻辑），无一涉及最小版 pending 持久化 |
| 来源 | 会话内用户指令：「最小版 pending.json 没有持久化本轮的绝对 rounds 值……请修复」 |
| 授权状态 | **UNKNOWN**（口头要求，无书面批准） |
| diff | `H1b-P1-rounds恢复与PAUSED语义修复.diff`（6125 字节） |
| 备份 | `.bak/1210-0429-rounds-recovery/tick.py` |
| 测试 | `tests/test_rounds_recovery.py` 16 项，`Ran 16 tests / OK` |
| 修复的问题 | 拒绝收尾在 state 落盘前失败时，重启进 `PENDING_VALID_MIN` 恢复分支拿不到本轮绝对 rounds，只能靠 `+1` 猜，同一轮恢复两次就多记一次 |
| 撤销后果 | 该崩溃窗口重新打开，rounds 会丢账 |

### 2.2 R-B · rounds 严格校验 + bad_rounds 硬停

| 项 | 内容 |
|---|---|
| 位置 | `tick.py:446-490` |
| 内容 | 恢复分支校验 `pending.rounds`：不存在→WARN 兼容旧格式；存在但非「非负 int」→ 返回 `{"stopped":"pending","reason":"bad_rounds"}` 硬停 |
| 计划依据 | **无** |
| 来源 | 会话内用户指令：「当前 isinstance(_pend_rounds, int) 会接受 True，也会接受负数……请严格校验」 |
| 授权状态 | **UNKNOWN** |
| diff | `H1b-P1-四项收尾修复.diff`（14387 字节） |
| 备份 | `.bak/1210-0435-final4/tick.py` |
| 测试 | `tests/test_rounds_recovery.py` 中 bool/负数/字符串/浮点/null 逐项硬停，全过 |
| 修复的问题 | `isinstance(True, int)` 为真会把 `True` 当 1 接受；负数、字符串、浮点、null 会被误判为「旧格式缺字段」 |
| 撤销后果 | 非法值被接受，或旧格式判断错误 |
| 判据 | 用 `type(x) is int` 而非 `isinstance`，且 `x >= 0` |

### 2.3 PAUSED-NOTE · `_reject_round` 注释修正

| 项 | 内容 |
|---|---|
| 位置 | `tick.py:313-341` |
| 内容 | 把「下一轮会重跑本函数并补写 PAUSED」的旧注释，改为区分两种情况：① 已有 PAUSED → 入口 skipped，必须人工删除；② state 写失败后 → 恢复分支会重算拒绝数并在达阈值时写 PAUSED |
| 计划依据 | **无**（纯注释） |
| 来源 | 会话内用户指出注释与代码不符 |
| 授权状态 | **UNKNOWN**（但无功能影响） |
| 功能影响 | **无**，只改注释 |

### 2.4 test_bplus.py 的 rounds 键集合断言

| 项 | 内容 |
|---|---|
| 位置 | `tests/test_bplus.py:3345-3356` |
| 内容 | 期望键集合 4 个 → 5 个（加 `rounds`），并新增 `data["rounds"] == 1` 断言 |
| 计划依据 | **无** |
| 归属 | 跟随 R-A，与 R-A 同进退 |
| 撤销后果 | 与当前源码不一致（源码写 5 键，断言要 4 键会失败） |
| 处置 | **不单独恢复旧断言**，与 R-A 一起等待裁定 |

### 2.5 三项的处置建议

| 项 | 建议 | 理由 |
|---|---|---|
| R-A | **保留，等追认** | 撤销会重开崩溃窗口 |
| R-B | **保留，等追认** | 撤销会让非法值被接受 |
| PAUSED-NOTE | **保留** | 纯注释，纠正与代码不符的表述 |
| TEST-ROUNDS 断言 | **保留，与 R-A 同进退** | 单独改会造成测试与实现不一致 |

**这三项不应被写成「原计划已有」**，本登记表即为单独留档。

---

## 三、实施记录与证据补建

### 3.1 12 项 patch 应用记录

**状态**：**事后重建**（POST_HOC_RECONSTRUCTION）。

原始实施记录未产出，本次由 `.bak/1210-0222-P1`（P-1 开工前快照）与当前源码用 `difflib.SequenceMatcher` opcodes 反推，得到 **42 个 opcode 块**，重放验证 **5/5 文件 100% 一致**。

产物：`tools/iss2b-executor/patches.json`，41586 字节。

**必须如实标注**：这不是原始记录，是事后重建。报告与 JSON 的 `meta.kind` 都标了 `POST_HOC_RECONSTRUCTION`。

### 3.2 42 块的逻辑项分布

| 逻辑项 | 块数 | 归属 |
|---|---|---|
| E1 | 2 | 计划内 §1.1 |
| E2 | — | 计划内 §1.2（并入 E1 块） |
| C1 | 1 | 计划内 §1.3 |
| C2 | 3 | 计划内 §1.4 |
| C3 | 12 | 计划内 §1.12 |
| V1 | 3 | 计划内 §1.6 |
| T1 | 3 | 计划内 §1.7 |
| T2 | 1 | 计划内 §1.8 |
| T3 | 2 | 计划内 §1.9 |
| T4 | 1 | 计划内 §1.11 |
| P1.2 | 9 | 计划内 §1.5 |
| R-A | 2 | **计划外** |
| R-B | 1 | **计划外** |
| PAUSED-NOTE | 1 | **计划外** |
| TEST-ROUNDS | 1 | **计划外** |

### 3.3 原始 diff 缺失情况

| 项 | 原始 diff | 现有证据 |
|---|---|---|
| E1/E2 | **无留档** | 当前源码 + `.bak/1210-0222-P1` 快照 + 本次重建的 patch |
| C1/C2/C3 | **无留档** | 同上 |
| V1 | 部分 | `H1b-P1-两阻断项修复差异.diff` |
| T1/T2 | 部分 | 同上 |
| T3/T5/T4 | **无留档** | 当前源码 + 快照 |
| P1.2 | 有 | 同上 |
| R-A | 有 | `H1b-P1-rounds恢复与PAUSED语义修复.diff` |
| R-B / PAUSED-NOTE | 有 | `H1b-P1-四项收尾修复.diff` |
| TEST-ROUNDS | 有 | 同上 |

**8 项无原始 diff**，只能提供「当前终态 + 基线快照 + 事后重建 patch」三重证据，不足以证明「当时怎么改的」。

### 3.4 R-* 数量与计划要求

| 数字 | 含义 | 实测 |
|---|---|---|
| 64 | 计划中实际出现的唯一 R-* 编号数 | `grep -oE 'R-[A-Z]+-[0-9]+[a-z]?' \| sort -u` = 64 |
| 52 | §6.3 要求 `test_iss2b.py` 写的用例条数 | 计划原文 |
| 48 | 按区间端点简单相加（漏子项），非计划事实 | 计算方式 |

计划**未给出**「64 → 52」的映射表，属规格可追溯性缺口。

---

## 四、七要素核对

计划 §6.2 要求 12 项各写明「目标文件 / 定位 / 原文 / 目标代码 / 前置 / 验证 / 回滚」。

| 编号 | 七要素 | 内容正确性 |
|---|---|---|
| E1 | 齐全 | 正确 |
| E2 | 齐全 | 正确 |
| C1 | 齐全 | 正确 |
| C2 | 齐全 | 正确 |
| P1.2 | 齐全 | 正确 |
| V1 | 齐全 | **`ALLOWED_FIELDS` 缺 text** |
| T1 | 齐全 | 正确 |
| T2 | 齐全 | **`ALLOWED_CONTENT_KEYS` 缺 text** |
| T3 | 齐全 | 正确 |
| T5 | 齐全 | 正确 |
| T4 | 齐全 | 正确 |
| C3 | 齐全 | 正确 |

**结论**：七要素形式 12/12 齐全；内容有 2 处缺陷（V1、T2 的 text），已有修订提案待批准。

---

## 五、本轮边界

- 本文件是文档，未改任何源码；
- R-A / R-B / PAUSED-NOTE / TEST-ROUNDS 均**未撤销**，保持现状；
- `text` 修订**未自行批准**，标记 PENDING_APPROVAL。
