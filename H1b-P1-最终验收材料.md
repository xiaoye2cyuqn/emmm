# P-1 最终验收材料

**生成时间**：2026-12-10
**状态**：待伊卡洛斯独立复审；**本材料不宣布 P-1 关闭**
**范围声明**：本轮只做核对与汇总，未修改任何代码，未启动 P-3 / P-4 / P-5

---

## 1 · P-1 全部要求及逐项完成状态

计划 §2 定义的 P-1 共 **12 个改动项**，外加复审期间追加的 **4 轮修复**。

### 1.1 计划定义的 12 项

| 编号 | 文件 | 类型 | 源码是否落地 | 正式用例是否执行 |
|---|---|---|---|---|
| E1 | events.py | 新增异常类 | 是 | **否** |
| E2 | events.py | 新增函数 | 是 | **否** |
| C1 | commit.py | 插入 1 行 | 是 | **否** |
| C2 | commit.py | 替换函数 | 是 | **否** |
| P1.2 | test_bplus.py | 替换测试 | 是 | 是（单测通过） |
| V1 | validate.py | 扩展函数 | 是 | **否** |
| T1 | tick.py | 改调用 | 是 | **否** |
| T2 | tick.py | 改循环 | 是 | **否** |
| T3 | tick.py | 插入块 | 是 | **否** |
| T5 | tick.py | 改签名 + docstring | 是 | 无（文档性） |
| T4 | tick.py | 改 main | 是 | **否** |
| C3 | commit.py + tick.py | 锁凭据签发接口 | 是 | **否** |

**关键区分**：12 项的**源码改动全部落地**；但计划为它们指定的正式用例号（R-ERR-1/2/3、R-AT-*、R-T-1、R-FD-1~8、R-ID-*、R-CP-3a~3e）**一项都没有实际执行过**。原因见 §4.2。

### 1.2 复审期间追加的 4 轮修复

| 轮次 | 问题 | 状态 |
|---|---|---|
| 第 1 轮 | T1 拒绝路径未完成事务收尾 | 已修 |
| 第 1 轮 | create 的 `text` 字段契约冲突 | 已修 + 计划修订记录 |
| 第 2 轮 | `_reject_round` 中 PAUSED 与 state 写入顺序崩溃窗口 | 已修 |
| 第 3 轮 | `rounds` 崩溃恢复漏洞 | 已修 |
| 第 3 轮 | PAUSED 失败语义注释与代码不符 | 已修 |
| 第 3 轮 | PAUSED 目录同步失败测试补齐 | 已补 |
| 第 4 轮 | `rounds` 严格校验（bool / 负数 / 字符串 / 浮点 / null） | 已加 |
| 第 4 轮 | 真实恢复中断测试 | 已加 |
| 第 5 轮 | `test_third_replay_still_stable` 命名不准确 | 已改名 |

---

## 2 · 每项要求对应的源码、测试、文档位置

### 2.1 源码位置（`/root/icarus-v152-dev/`）

| 项 | 位置 | 说明 |
|---|---|---|
| E1 | `events.py` | `IntegrityError` 类 |
| E2 | `events.py` | 完整性检查函数 |
| C1 | `commit.py` | 提交入口的完整性闸 |
| C2 | `commit.py` | `commit()` 主流程 |
| C3 | `commit.py:155,194` | `_require_lock_token` 两道 isinstance 闸；`acquire_lock` / `release_lock` |
| V1 | `validate.py:75` | `ALLOWED_FIELDS = ("op","id","text","note","rid","eid","t","round_seq")` |
| T1 | `tick.py:504-511` | `validate_ops(..., chosen_ids=chosen)` + `_reject_round` 拒绝 |
| T2 | `tick.py:652` | `ALLOWED_CONTENT_KEYS = ("op","id","text","note")` |
| T3 | `tick.py:537-551` | 历史 create id 冲突检查 |
| T5 | `tick.py:364` | `run_round` 签名 + 锁契约 docstring |
| T4 | `tick.py` main 循环 | `IntegrityError` 捕获 |
| 收尾统一 | `tick.py:294` | `_reject_round()` 唯一实现 |
| rounds 持久化 | `tick.py:612` | 最小版 pending 顶层 `"rounds"` |
| rounds 严格校验 | `tick.py:442-476` | 三分支 + `bad_rounds` 硬停 |
| PAUSED 顺序 | `tick.py:313-341` | state 先于 PAUSED |

### 2.2 测试位置

| 文件 | 用例数 | 覆盖内容 |
|---|---|---|
| `tests/test_rounds_recovery.py` | 16 | rounds 持久化 / 崩溃恢复 / 严格校验 / 真实恢复中断 / PAUSED 目录 fsync 六断言 |
| `tests/test_reject_order.py` | 12 | 顺序不变量 / 阈值一致 / state 失败 / pending 删除失败 / 目录 fsync |
| `tests/test_blocker_fix.py` | 14 | T1 收尾 / reject 幂等 / create text 契约 |
| `tests/test_bplus.py` | 256 | 既有全量（含 P1.2 冻结用例） |

### 2.3 文档位置（`docs/`）

| 文件 | 用途 |
|---|---|
| `H1b-门槛关闭计划-P1P3P4P5.md` | v12.1 冻结计划，91126 字节 |
| `H1b-P1-实施报告.md` | 实施报告，11593 字节 |
| `H1b-计划-v121-§1.8字段白名单修订记录.md` | §1.8 白名单修订提案，4700 字节 |

---

## 3 · 尚未解决的问题及其影响

### 3.1 阻断级

**无。** 复审已确认「四项收尾通过，没有新的实现阻断」。

### 3.2 非阻断但影响验收完整性

| 问题 | 影响 | 归属 |
|---|---|---|
| 12 项正式用例（R-*）零执行 | 源码改了但计划指定的验证一条没跑，无法声称「按计划验证通过」 | 需在 P-4 解除锁错误后补跑 |
| 47 个 lock_token 错误 | `test_bplus.py` 无法全绿 | P-4 |
| 端到端全流程未跑 | `executor.py --execute` 未执行，真实提交链路未验证 | P-5 |
| `acquire_lock` / `release_lock` 并发未验 | 锁的并发安全性未知 | P-4 |
| MANIFEST 未生成 | 交付清单只有本材料，无机器可校验的清单文件 | S7 |
| GitHub 未上传 | 本机无凭据，需人工上传 | 用户手工 |
| PAUSED 需人工删除 | pending 删除失败 / 目录 fsync 失败后必须人工介入，非自动恢复 | 设计接受 |

---

## 4 · 测试结果

### 4.1 已通过的

```
python3 -m unittest tests.test_rounds_recovery tests.test_reject_order tests.test_blocker_fix
Ran 42 tests in 1.287s
OK
```

三文件 42 项全过，零失败零错误。

**P1.2 冻结用例**（`TestP7ReadOnlyPaths.test_p7_t6_step_attempt_no_truncate`）：通过，四组断言未改动。

### 4.2 未通过的：47 个 lock_token 错误

```
python3 -m unittest tests.test_bplus
Ran 256 tests in 12.847s
FAILED (errors=47)

47 RuntimeError: commit 需要 acquire_lock() 签发的凭据
```

**错误类型单一**：47 个全是 `RuntimeError: commit 需要 acquire_lock() 签发的凭据`，**零 failure、零其他异常类型**。

按测试类分布：

| 测试类 | 错误数 |
|---|---|
| TestH1bBatch7PreparedContract | 7 |
| TestP1PartialWrite | 6 |
| TestH1bBatch8ExtraRejected | 6 |
| TestP3Truncation | 5 |
| TestD4Recovery | 5 |
| TestH1bP1StateStrict | 3 |
| TestH1bBatch2PendingRemoveDirSync | 3 |
| TestH1aCommitTailDirSync | 3 |
| TestP7ReadOnlyPaths | 2 |
| TestH1bP1R2StateFields | 2 |
| TestH1aDirPersistence | 2 |
| TestH1bBatch4RoundsAbsolute | 1 |
| TestH1bBatch1AtomicDirSync | 1 |
| TestH1aR12FullRecoveryChain | 1 |
| **合计** | **47** |

**定性：测试调用方式过时，不是实现缺陷。**

证据：
- `test_bplus.py` 中 `acquire_lock` 出现次数为 **0**；
- 47 个用例全部直接调 `run_round(cfg, model_fn)`，未传 `lock_token`；
- `run_round` 签名是 `(cfg, model_fn, crash_at=None, lock_token=None)`，docstring 明确「只透传，不获取不释放」；
- 计划 L861 明确：「`lock_token` 默认 `None` → 直接拒绝。**不存在「不传就放行」的兼容路径**」。

这些用例写于 C3 锁契约引入之前。修复方式是在 fixture 里 `acquire_lock` 拿真 token 再传入——属 P-4 范围。

### 4.3 阻断项 vs 留给 P-4 的区分

| 类别 | 数量 | 是否阻断 P-1 验收 |
|---|---|---|
| 实现阻断（新 failure / 非锁错误） | 0 | — |
| 锁凭据错误（设计使然，测试未适配） | 47 | 不阻断 P-1 源码验收；阻断「全量测试全绿」这一条 |

---

## 5 · 交付文件清单及 SHA-256

目录：`/storage/emulated/0/Download/DSH-Go/`

### 5.1 源码

| 文件 | 字节 | SHA-256 |
|---|---|---|
| tick.py | 37015 | `8d113e68431ebcd3f4f2b86b73b91e01988ea1bf26d6b044dbd423ef71c3c857` |
| validate.py | 5217 | `452e685aa67c75545f189df06b8d43d833383eb684facd61b829865f36d7369e` |
| commit.py | 40016 | `a66b968f240671a9f0d62f034e8f7ecfd703c22fe1fdd61130bbf96bfd05c8fb` |
| events.py | 9779 | `3b06bbe5948e57f33b0621805b8986e7e852db94ec0f4043949370ae2e3c79f6` |
| replay.py | 3170 | `b913e28a0228125df9b2d2eb42622f468d8b693e3bdc1204072de11d75bf5837` |
| manage.py | 16979 | `0bb55c1473c6ac4f9e7c944a63f30d98c8774c7f949f7597560310080b2aa12d` |
| scheduler.py | 2500 | `96ccc8b82b35256658f57f89cdbce10e6c6266c444ee63f65ccfee70ae80873a` |

### 5.2 测试

| 文件 | 字节 | SHA-256 |
|---|---|---|
| test_bplus.py | 240926 | `8eec0e7dcf6fb3b3782f9d418e0d491112003ad9b113d88a415453015c05ffd8` |
| test_rounds_recovery.py | 18613 | `214190b3b9718bcf66b23fa1cc941315a87376fbf9090f4b795ebad577db34ff` |
| test_reject_order.py | 13329 | `56c4182a77af86d9dcf0b7a8f59c9ef031de250c1aa9ce04817c3ca87f76f7f6` |
| test_blocker_fix.py | 8688 | `032389a1b2a208047938574ebd7dd6a8cb626421b1dc932c8d38ab2033dfc8ae` |
| test_layers_resume.py | 5252 | `dd890b282db9ddbff3e5ca72b4800aa0937ab1f4c47b18deea09cf378d2a98f3` |

### 5.3 文档

| 文件 | 字节 | SHA-256 |
|---|---|---|
| H1b-门槛关闭计划-P1P3P4P5.md | 91126 | `c17555618e5f41dd0932c6c71992088d8c0f2f9181a9d8d99900eb0a59ed093f` |
| H1b-P1-实施报告.md | 11593 | `1dea2d0c1aa3298c8e827710f2c2f73c52196a07ecdc7f1380fbfd5e625eba21` |
| H1b-计划-v121-§1.8字段白名单修订记录.md | 4700 | `56302dc5f32dc8cbf0821161e44a834387e0a92e9386362aabb45470aa023f4f` |

### 5.4 差异包

| 文件 | 字节 | 内容 |
|---|---|---|
| H1b-P1-两阻断项修复差异.diff | 6717 | T1 收尾 + text 契约 |
| H1b-P1-拒绝顺序修复差异.diff | 3218 | state/PAUSED 顺序 |
| H1b-P1-拒绝顺序与测试断言修复.diff | 6480 | 顺序 + test_bplus 断言 |
| H1b-P1-rounds恢复与PAUSED语义修复.diff | 6125 | rounds 持久化 |
| H1b-P1-四项收尾修复.diff | 14387 | 四项收尾 |
| H1b-P1-测试命名修正.diff | 1769 | 测试改名 |

---

## 6 · P-1 是否满足关闭条件

### 6.1 结论

**不满足。** 本材料不宣布 P-1 关闭。

### 6.2 具体原因

1. **12 项正式用例零执行**。计划为 E1/E2/C1/C2/V1/T1/T2/T3/T4/C3 指定的 R-* 用例一条都没跑过，全部被 47 个锁错误挡住。源码落地 ≠ 按计划验证通过。
2. **全量测试未全绿**。`test_bplus.py` 256 项里 47 个 error，虽然全是锁凭据且定性为测试未适配，但「全绿」这一验收条件当前不成立。
3. **端到端未验证**。`executor.py --execute` 从未运行，真实提交链路、锁的并发行为都未实测。
4. **MANIFEST 未生成**（S7），交付清单目前只有本材料，没有机器可校验的清单文件。
5. **47 个锁错误的修复本身在 P-4**，在 P-4 完成前，P-1 的验证闭环无法成立。

### 6.3 可以确认的部分

- 复审明确「四项收尾通过，没有新的实现阻断」；
- 三份回归测试 42 项全过；
- P1.2 冻结用例通过且断言未动；
- 锁凭据校验未放松；
- 源码改动与计划规格逐项对应，有 diff 可查。

### 6.4 建议的后续顺序

1. 伊卡洛斯独立复审本材料与全部 diff；
2. 若复审通过，先做 P-4 修 47 个锁错误；
3. P-4 全绿后补跑 12 项 R-* 用例；
4. 再走 P-3 / P-5；
5. 最后由复审方决定 P-1 是否关闭。

---

**本材料不构成关闭声明。P-1 保持未关闭。**
