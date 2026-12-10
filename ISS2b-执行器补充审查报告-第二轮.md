# ISS-2b 执行器 · 补充审查报告（第二轮）

**日期**：2026-12-10
**性质**：补充核对，只读。未修改 `executor.py`（SHA 仍为 `23d529ec8c2fa07ade85f2e0a1e72b5eb2a9a1a005a5fa317ae245495e581164`），未执行 `--execute`，未启动 P-3/P-4/P-5
**结论前置**：**上一轮方案中的 `--pipeline` 授权设计存在可伪造缺陷，本轮予以撤回并重设计。** 详见 §4。

---

## 1 · 基线治理

### 1.1 处置原则

**保留原 `BASELINE_FILES` 不动**，不覆盖、不改写、不注释掉任何一行。新增并列结构 `CANDIDATE_BASELINE_P1`，只有通过证据核验的文件才进入，其余标 `PENDING_VERIFY`。

理由：原 `BASELINE_FILES` 记录的是「P-1 开工前」这一历史时点的状态，它是历史事实，不该被后来的状态覆盖。覆盖它就等于销毁「P-1 之前项目长什么样」这条证据。

### 1.2 历史基线定位

`BASELINE_FILES` 里 5 个源文件的期望 MD5，在 `.bak/1210-0222-P1/` 中**全部精确匹配**：

| 文件 | 执行器期望 MD5 | 在 `.bak/1210-0222-P1/` 中 |
|---|---|---|
| events.py | `f48679d1c58bd81e6ea7d7a0ab3fef39` | 匹配 |
| commit.py | `5c58557ab3e19a501d750f840d0d82a2` | 匹配 |
| validate.py | `06715d0c1de68e7ca5072e3d4dc8d5e0` | 匹配（同目录存在副本） |
| tick.py | `ce5292c63ef496047901a156901282c6` | 匹配（同目录存在副本） |
| tests/test_bplus.py | `c24df66f02bb96585f8ad1b6183f4e7d` | 匹配（同目录存在副本） |

**结论**：`BASELINE_FILES` = `.bak/1210-0222-P1/` 快照 = P-1 开工前状态。这条基线本身是准确的，**不是记录错误**。

### 1.3 逐文件证据核验

`.bak/1210-0222-P1/` 之后共有 12 个备份目录，其中 8 个与本 5 个文件相关。逐项核验如下。

#### events.py

| 项 | 内容 |
|---|---|
| 当前 MD5 | `7afb848424522a6c7e3ba886787495a3` |
| 原期望 MD5 | `f48679d1c58bd81e6ea7d7a0ab3fef39` |
| 差异内容 | ① 新增 `class IntegrityError(Exception)`（约 +8 行）② 新增 `def ensure_tail_ready(path)`（约 +27 行） |
| P-1 修改依据 | 计划 §1.1 **E1**「新增 class IntegrityError(Exception)（:191 后）」、§1.2 **E2**「新增 ensure_tail_ready(path)（read_records 后）」 |
| 验收证据 | `test_blocker_fix.py` 相关用例通过；`test_rounds_recovery.py` 16 项通过（间接依赖 IntegrityError） |
| 判定 | **可列为候选基线** |

#### commit.py

| 项 | 内容 |
|---|---|
| 当前 MD5 | `f7f9c728c88cff2a6383f8c25c2f03e8` |
| 原期望 MD5 | `5c58557ab3e19a501d750f840d0d82a2` |
| 差异内容 | ① 新增 `_LockToken` 类、`acquire_lock` / `release_lock`、`_ISSUED` 登记表（约 +190 行）② `step_events` 接入 `ensure_tail_ready` ③ `step_attempt` 改差额补齐 ④ `commit()` 入口锁校验 |
| P-1 修改依据 | 计划 §1.12 **C3**（锁凭据签发接口）、§1.3 **C1**（接入 ensure_tail_ready）、§1.4 **C2**（step_attempt 差额补齐） |
| 验收证据 | `_require_lock_token` 的 isinstance 闸在 L155/L194 存在；47 个测试因缺 token 报错，反证校验生效 |
| 判定 | **可列为候选基线** |

#### validate.py

| 项 | 内容 |
|---|---|
| 当前 MD5 | `40e1cb47333f15a87b92e277aaa7da06` |
| 原期望 MD5 | `06715d0c1de68e7ca5072e3d4dc8d5e0` |
| 差异内容 | `validate_ops(ops, prior_text)` → `validate_ops(ops, prior_text, chosen_ids=None)`；新增 `ALLOWED_OPS`、`ALLOWED_FIELDS`（**含 `text`**）、白名单校验、批内去重、fail-closed |
| P-1 修改依据 | 计划 §1.6 **V1**（validate_ops 扩展）——**但 `ALLOWED_FIELDS` 含 `text` 依赖 §1.8 修订提案，而该提案未批准** |
| 验收证据 | `test_blocker_fix.py::TestCreateTextField` 6 项通过；但该测试本身是围绕「text 合法」写的，属自我论证 |
| 判定 | **PENDING_VERIFY** — V1 的骨架有依据，但 `text` 字段进入白名单这一具体值，其依据是**未批准的修订提案**，不能算「已批准版本」 |

#### tick.py

| 项 | 内容 |
|---|---|
| 当前 MD5 | `62557484372a708cc1d832ebdefa40da` |
| 原期望 MD5 | `ce5292c63ef496047901a156901282c6` |
| 差异内容 | 7 个 hunk：① T1 传 chosen_ids ② T2 字段重建 ③ T3 历史 create id 冲突 ④ T5 docstring ⑤ T4 main 捕获 ⑥ **rounds 持久化到最小版 pending** ⑦ **rounds 严格校验 + bad_rounds 硬停** |
| P-1 修改依据 | 前 5 项对应 §1.7 T1 / §1.8 T2 / §1.9 T3 / §1.10 T5 / §1.11 T4；**后 2 项（rounds）不在计划 §1.2 的 12 项里**，是复审期间追加的修复，只有会话内的 diff 文件作依据 |
| 验收证据 | `test_rounds_recovery.py` 16 项全过（覆盖后 2 项）；前 5 项无独立 R-* 用例 |
| 判定 | **PENDING_VERIFY** — 一个文件里混了两类改动：有计划依据的 5 项 + 只有会话 diff 依据的 2 项。不能整体算「已批准版本」 |

#### tests/test_bplus.py

| 项 | 内容 |
|---|---|
| 当前 MD5 | `7ee579407006f6c185d76fa1a0a54fe5` |
| 原期望 MD5 | `c24df66f02bb96585f8ad1b6183f4e7d` |
| 差异内容 | 75 行增删：① P1.2 `test_p7_t6` 改为 `assertRaises(IntegrityError)` ② `test_pending_write_dir_sync_fail_keeps_replaced_pending` 的键集合断言加 `rounds` |
| P-1 修改依据 | ① 对应 §1.5 P1.2（计划明确授权改这个测试）② 对应 rounds 修复，**计划未授权改 test_bplus** |
| 验收证据 | P1.2 用例通过；② 是本轮为适配新 pending 结构而改 |
| 判定 | **PENDING_VERIFY** — P1.2 部分有依据；rounds 断言部分属「为适配实现而改测试」，需复审单独确认是否允许 |

### 1.4 候选基线汇总

```python
# 新增，不替换 BASELINE_FILES
CANDIDATE_BASELINE_P1 = {
    "events.py": {
        "md5": "7afb848424522a6c7e3ba886787495a3",
        "status": "CANDIDATE",
        "basis": ["E1", "E2"],
        "evidence": ["test_blocker_fix.py", "test_rounds_recovery.py"],
    },
    "commit.py": {
        "md5": "f7f9c728c88cff2a6383f8c25c2f03e8",
        "status": "CANDIDATE",
        "basis": ["C1", "C2", "C3"],
        "evidence": ["_require_lock_token 存在", "47 个缺 token 报错反证"],
    },
    "validate.py": {
        "md5": "40e1cb47333f15a87b92e277aaa7da06",
        "status": "PENDING_VERIFY",
        "basis": ["V1（骨架）"],
        "blocker": "ALLOWED_FIELDS 含 text 依赖 §1.8 修订提案，该提案未批准",
    },
    "tick.py": {
        "md5": "62557484372a708cc1d832ebdefa40da",
        "status": "PENDING_VERIFY",
        "basis": ["T1", "T2", "T3", "T5", "T4"],
        "blocker": "混有 rounds 持久化/严格校验两项，无计划规格依据，仅有会话内 diff",
    },
    "tests/test_bplus.py": {
        "md5": "7ee579407006f6c185d76fa1a0a54fe5",
        "status": "PENDING_VERIFY",
        "basis": ["P1.2"],
        "blocker": "rounds 键集合断言属「为适配实现改测试」，计划未授权",
    },
}
```

**统计**：5 个文件中 **2 个可列候选**（events.py、commit.py），**3 个待核验**（validate.py、tick.py、test_bplus.py）。

**关键判断**：待核验的 3 个不是「有问题」，而是「依据不完整」——它们各自都混了一部分有批准依据的改动和一部分没有的。整文件级无法二分，所以只能整体挂起，等复审对「rounds 修复是否算 P-1 范围内」给出裁定。

---

## 2 · 三类数据的严格区分

上一轮把这三样混在一起谈过，本轮分开。

| 类别 | 是什么 | 当前状态 | 能否互证 |
|---|---|---|---|
| **A · 12 项规格** | 计划 §1 的文字规格（目标文件/定位/原文/目标代码/前置/验证/回滚） | 12 项齐全，§1.8 内容有缺陷 | — |
| **B · 机器可执行 PATCHES** | 结构化 patch 数据（anchor + text + op） | **全部为空**（`text=None`） | **不能** |
| **C · 实际实施记录** | 12 项 patch 应用记录 + md5_after 表 | **完全未产出** | **不能** |

### 2.1 三条不等价关系

**规格齐全 ≠ 代码已改。** §1.1 写了 E1 该加什么，不等于 events.py 里已经有 `IntegrityError`。要证明后者，得看 C 类记录。

**PATCHES 填满 ≠ patch 已应用。** PATCHES 是「打算怎么改」的机器表示，填满它只是让执行器能动手，不代表动过手。这是上一轮方案最容易误导的地方——我写「`PATCHES` 全 `None` 所以拒绝启动」，容易被读成「填上就能跑通」，实际填上只是「允许开始跑」。

**规格文档验收 ≠ 实施交付验收。** 这一点在 P-1 验收材料里已按 §6.2 / §6.3 分开判过：规格文档「有条件满足」，实施交付「不满足」（patch 记录 + md5_after 缺失）。

### 2.2 当前三者的一致性

| 关系 | 状态 |
|---|---|
| A 已写、B 未填 | 规格存在但未机器化 |
| A 已写、C 未产出 | **实施过程无留档** |
| 代码实际已改（5 个文件 MD5 已变） | **但 C 类记录不存在** |

**这是当前最需要点明的矛盾**：代码确实改了（可 diff 证明），但「谁改的、什么时候改的、改完验证了什么」这条链**没有正式记录**，只有零散的 `.bak/` 快照和会话内 diff。C 类交付物缺失，正是 P-1 实施交付验收不满足的原因。

---

## 3 · 自动修复语义修正

上一轮把「回滚重试」当成「修复」，这个说法不准确。本轮三分。

### 3.1 三种动作的严格定义

| 动作 | 定义 | 是否改变 patch 内容 | 是否算修复成功 |
|---|---|---|---|
| **回滚（rollback）** | 把已改文件恢复到该批 MANIFEST 记录的状态 | 否 | **不适用**（这是撤销，不是修复） |
| **原样重试（retry）** | 回滚后，用**完全相同**的 patch（同 anchor、同 text、同 op）再应用一次 | 否 | **否** —— 只证明「这次没偶然失败」，不证明 patch 对了 |
| **真正修复（repair）** | 修改 patch 的内容使其正确，然后重新应用 | **是** | 需要新 diff + 新审查记录 |

### 3.2 上一轮的错误

上一轮 `try_repair()` 的注释写「只允许回滚该 patch 再重试」，同时把计数器叫 `total_repair_attempts`，还把「第 N 次修复尝试」写进日志。这是把**原样重试**包装成**修复**，语义上误导。

**修正**：

```python
def retry_patch(pid, journal, state):
    """原样重试：patch 内容不变。不计入 repair 计数。"""
    if state["retry_attempts"].get(pid, 0) >= RETRY_POLICY["max_per_patch"]:
        return False, "该 patch 原样重试已达上限"
    state["retry_attempts"][pid] = state["retry_attempts"].get(pid, 0) + 1
    journal.record_retry(pid, state["retry_attempts"][pid])
    return True, "原样重试第 %d 次（不视为修复）"


RETRY_POLICY = {
    "max_per_patch": 1,       # 原样重试最多 1 次：第二次还失败，说明 patch 本身有问题
    "on_exhausted": "PAUSE",  # 不自动进入 repair
}
```

### 3.3 真正修复的门槛

「真正修复」不允许执行器自己做。理由：改 patch 内容等于改「要做什么」，那是人的决策，不是自动化的决策。

```python
def propose_repair(pid, failure, journal):
    """只生成修复提案，不应用。"""
    proposal = {
        "patch_id": pid,
        "failed_at": datetime.now().isoformat(),
        "failure": failure,
        "current_patch": PATCHES[pid],
        "suggestion": None,        # 由人填
        "requires": [
            "1. 人工给出新的 text（或 anchor）",
            "2. 生成新的修订 diff",
            "3. 写审查记录：为什么改、改成什么、怎么验证",
            "4. 复审批准后才能应用",
        ],
    }
    p = os.path.join(journal.dir, "REPAIR-PROPOSAL-%s.json" % pid)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(proposal, f, ensure_ascii=False, indent=2)
    print("[REPAIR-PROPOSAL] 已生成：%s" % p)
    print("[REPAIR-PROPOSAL] 需要人工补 text + 新 diff + 审查记录，执行器不自动应用。")
    return "PAUSED_FOR_REPAIR"
```

### 3.4 硬性禁止（不因修复而放宽）

以下六条在任何情况下都不允许：

| 禁止项 | 检查方式 |
|---|---|
| 改测试断言使其通过 | 应用前后比对 `tests/` 下 assert 行数与该批起点 |
| 删除或注释测试 | 扫描 `@skip`、`# assert`、`def test_` 数量减少 |
| 放宽 validate 白名单 | 比对 `ALLOWED_FIELDS` / `ALLOWED_CONTENT_KEYS` 值 |
| 跳过失败测试 | 解析结果中 `skipped > 0` 即停 |
| 修改 `BASELINE_FILES` / `WRITABLE_FILES` | 文件 MD5 前后比对 |
| 修改 `STOP_CONDITIONS` | 同上 |

### 3.5 修正后的三层上限

| 层 | 上限 | 超限行为 |
|---|---|---|
| 原样重试 | 每 patch 1 次 | 转 `PAUSED`，生成修复提案 |
| 真正修复 | 每 patch 0 次（**执行器不自动做**） | 必须人工介入 |
| 整轮暂停次数 | 3 次 | 第 3 次暂停后不再提供 `--resume`，需重新建 RUN_ID |

---

## 4 · `--pipeline` 授权机制审查

### 4.1 上一轮设计的缺陷（撤回）

上一轮写的是：

```
--pipeline 必须带 --i-authorize-iss2b=<RUN_ID>，且该值必须等于已存在的 RUN-STATE.json 的 run_id
```

**这个设计是可伪造的**，用户指出的完全正确：

1. **RUN_ID 由谁产生？** 上一轮没说清。如果由执行器自己生成，那攻击者先跑一次生成，再带同一个 ID 就能过。
2. **命令行参数不是凭据。** 任何能执行 `python3 executor.py` 的人（或脚本）都能把 `--i-authorize-iss2b=xxx` 填成任意值。参数名里带 `i-authorize` 不产生任何约束力。
3. **没有验证环节。** 「等于已存在的 run_id」只是字符串比较，没有任何东西证明「这个字符串是人给的」。

**结论：上一轮的授权设计作废，不再采用。**

### 4.2 本地单机环境的根本限制

必须先说清楚一件事：**在本地单机、无外部信任根的环境里，任何「授权」都无法真正区分「人」和「脚本」。**

原因：执行器和调用者运行在同一台机器、同一个用户权限下。执行器能读的任何文件，调用者也能写。任何「凭据文件」都可以被脚本预先创建。

所以正确的目标不是「保证只有人能授权」，而是：

1. **提高伪造成本**（不是不可伪造，是「伪造需要多一步且留痕」）；
2. **留下审计痕迹**（谁在什么时候授权了什么，事后可查）；
3. **默认关闭**（没有授权痕迹就不跑，而不是「有参数就跑」）。

### 4.3 重设计：三道独立闸

#### 闸一 · 人工创建授权文件（提高成本 + 留痕）

授权文件必须**由人在终端里手工创建**，且格式包含人工填写的内容：

```bash
# 人在终端里执行（不是脚本，不是执行器自己生成）
cat > /root/icarus-v152-dev/.bak/ISS2b-AUTHORIZE.json <<'EOF'
{
  "run_id": "1210-1400-ISS2b",
  "authorized_by": "冶进军",
  "authorized_at": "2026-12-10T14:00:00+08:00",
  "scope": ["B1", "B2"],
  "acknowledge": "我确认已知悉本次执行会修改 events.py / commit.py 等源文件，并已备份",
  "max_batches": 2
}
EOF
```

**执行器检查**：
- 文件必须存在，否则拒绝；
- `run_id` 必须与本次要用的 ID 一致；
- `scope` 必须覆盖本次要跑的批次，**不得超出**；
- `acknowledge` 必须非空且长度 ≥ 20（防「随手填空」）；
- `authorized_at` 必须早于执行时刻，且不早于 24 小时前（防陈旧授权复用）。

**能防什么**：脚本要伪造，得写一个结构完整的 JSON 并自己编 `acknowledge`。这不难，但**它会在 `.bak/` 里留下一个文件**，事后可查「这个文件是谁什么时候写的」。

**不能防什么**：脚本完全可以自己写这个文件。所以这只是第一道。

#### 闸二 · 交互式确认（只在有 TTY 时可用）

```python
def confirm_interactive(run_id, scope):
    if not sys.stdin.isatty():
        print("[拒绝] 无 TTY，不能进行交互式确认。")
        print("       非交互环境（脚本、CI、后台）一律拒绝，这是设计使然。")
        return False
    print("即将执行 ISS-2b 批次：%s" % ", ".join(scope))
    print("将修改以下文件：%s" % ", ".join(sorted(
        set(f for b in BATCHES if b["id"] in scope for f in b["files"]))))
    print("请手抄下面这行以确认（不要复制粘贴）：")
    phrase = "AUTHORIZE-%s-%s" % (run_id, hashlib.md5(
        run_id.encode()).hexdigest()[:6])
    print("  %s" % phrase)
    typed = input("> ")
    if typed.strip() != phrase:
        print("[拒绝] 确认短语不匹配。")
        return False
    return True
```

**能防什么**：**这是唯一真正区分人/脚本的一环**——脚本无法通过 `input()` 敲入一个需要人眼读取屏幕后手抄的短语。`isatty()` 检查确保非交互环境直接拒绝。

**不能防什么**：如果脚本用 `pty` 模拟终端并自动读取输出、自动输入，能绕过。但这需要相当刻意的工程，且仍会在日志里留下「有 TTY 的交互会话」记录。

#### 闸三 · 只读预演强制先行

```python
def require_dryrun_first(run_id):
    """同一 run_id 必须先成功跑过 --dry-run，才允许 --pipeline。"""
    marker = os.path.join(ROOT, ".bak", "DRYRUN-%s.json" % run_id)
    if not os.path.exists(marker):
        print("[拒绝] 未找到 %s 的 dry-run 记录。" % run_id)
        print("       请先执行：executor.py --dry-run --run-id %s" % run_id)
        return False
    rec = json.load(open(marker, encoding="utf-8"))
    if rec.get("structural") != "STRUCTURAL_PASS":
        print("[拒绝] 该 run_id 的 dry-run 未通过结构性预检：%s" % rec.get("structural"))
        return False
    return True
```

**作用**：强制「先看后动」。且因为 §1 的基线漂移，现在 dry-run 是 `STRUCTURAL_FAIL`，这一闸会直接拦住——这是正确的行为。

### 4.4 三道闸的组合效果

| 闸 | 脚本能否绕过 | 绕过后的痕迹 |
|---|---|---|
| 一（授权文件） | 能，但需构造完整 JSON | `.bak/ISS2b-AUTHORIZE.json` 落盘，含时间戳 |
| 二（交互确认） | 需 pty 模拟 | 需伪造 TTY 会话，日志会显示 |
| 三（dry-run 先行） | 能（跑一次 dry-run） | `.bak/DRYRUN-<id>.json` 落盘 |

**诚实结论**：三道闸都**不是密码学意义上的不可绕过**。它们的作用是「让绕过需要多步操作且每步留痕」，而不是「保证只有人能授权」。在没有外部信任根的单机环境里，这是能做到的上限。**不应把 `--i-authorize-*` 这类参数名当作安全承诺。**

### 4.5 撤回的具体改动

上一轮 diff 里如果有 `--i-authorize-iss2b` 参数，**全部撤回**，改为上面三道闸。参数名不再出现在命令行，避免「参数名暗示授权」的误导。

---

## 5 · 升级后的状态机

### 5.1 状态定义

```
IDLE
  ↓ (人工创建授权文件 + 交互确认 + dry-run 已过)
PREFLIGHT
  ↓ 通过
BATCH_READY ──→ BATCH_APPLYING ──→ BATCH_VERIFYING
                    ↑                    │
                    │                    ├─ 通过 → BATCH_DONE → 下一批 / ALL_DONE
                    │                    │
                    └── 回滚 ←── BATCH_FAILED ←─┘ 失败
                                     │
                                     ├─ 原样重试（1 次）→ BATCH_APPLYING
                                     └─ 超限 → PAUSED
PAUSED
  ├─ 人工介入 → 生成修复提案 → 等复审 → RESUME（新 RUN_ID）
  └─ 放弃 → ABORTED
ALL_DONE → REPORTED
```

### 5.2 各阶段规格

#### S0 · IDLE → PREFLIGHT

| 项 | 内容 |
|---|---|
| **输入** | 授权文件、`--run-id`、可选 `--scope` |
| **动作** | 检查三道闸；加载 `BASELINE_FILES` 与 `CANDIDATE_BASELINE_P1`；扫描 `PATCHES` 完整性 |
| **输出** | `.bak/<run-id>/PREFLIGHT.json`（含闸检查结果、patch 完整性、基线状态） |
| **停止条件** | 任一闸未过 / 任一 patch `text=None` / 候选基线仍有 `PENDING_VERIFY` 而本次要动的文件在其中 |
| **回滚范围** | 无（未改任何文件） |
| **现场保留** | 无需 |

**注**：按 §1.4，`validate.py`/`tick.py`/`test_bplus.py` 是 `PENDING_VERIFY`，若 `--scope` 包含 B2/B3/B4/B5，PREFLIGHT 必须拒绝。当前只能跑 B1（仅 events.py + test_iss2b.py），而 test_iss2b.py 不存在 → **实际一批都跑不了**。这是正确状态。

#### S1 · PREFLIGHT → BATCH_READY

| 项 | 内容 |
|---|---|
| **输入** | PREFLIGHT 通过的批列表 |
| **动作** | 为当前批生成 `BATCH-MANIFEST.json` + 备份 existing 文件 |
| **输出** | `.bak/<run-id>-<batch>/BATCH-MANIFEST.json` + 文件副本 |
| **停止条件** | MANIFEST 写入失败 / 备份 md5 与预期不符 |
| **回滚范围** | 该批（尚未改动，删 MANIFEST 即可） |
| **现场保留** | 保留 MANIFEST |

#### S2 · BATCH_READY → BATCH_APPLYING

| 项 | 内容 |
|---|---|
| **输入** | 该批的 patch 列表 |
| **动作** | 逐个应用：锚点唯一性检查 → tmp 写 → fsync → md5 校验 → `os.replace` |
| **输出** | 每个 patch 的 `md5_after` 写入 `RUN-STATE.json` |
| **停止条件** | 锚点非唯一 / 应用后无变化 / md5 不符 / `os.replace` 失败 |
| **回滚范围** | 该批已应用的 patch（按 MANIFEST） |
| **现场保留** | 失败时全量（见 S5） |

#### S3 · BATCH_APPLYING → BATCH_VERIFYING

| 项 | 内容 |
|---|---|
| **输入** | 该批 `regression` 列表 |
| **动作** | 跑测试；解析 `Ran N / OK / FAILED`；三态判定 |
| **输出** | `TEST-<batch>-<target>.log` + 解析结果 |
| **停止条件** | 任一 `verdict != PASS` / 超时 / 解析不到 `Ran` |
| **回滚范围** | 该批全部 patch |
| **现场保留** | 失败时全量 |

#### S4 · BATCH_VERIFYING → BATCH_DONE / BATCH_FAILED

| 项 | 内容 |
|---|---|
| **输入** | 测试结果 |
| **动作** | 通过则记 `DONE`；失败则判类型（`TEST_BPLUS` / `TEST_NEW` / `REGRESSION` / `ENV`） |
| **输出** | `RUN-STATE.json` 该批状态 |
| **停止条件** | — |
| **回滚范围** | 失败时该批 |
| **现场保留** | 失败时全量 |

#### S5 · BATCH_FAILED → 处置

**三条分支，顺序执行，不跳步**：

```
① 回滚该批（按 MANIFEST）
   ├─ 回滚成功 → ②
   └─ 回滚失败（S7）→ PAUSED，现场保留，不重试

② 原样重试一次（patch 内容完全不变）
   ├─ 通过 → BATCH_DONE（记 retry=1）
   └─ 仍失败 → ③

③ 暂停 + 生成修复提案
   → PAUSED_FOR_REPAIR
   → 等人工补 text + 新 diff + 审查记录 + 复审批准
   → 批准后用**新 RUN_ID** 重跑，不复用旧 ID
```

**关键约束**：
- 原样重试**不计为修复**，日志里记 `retry` 而非 `repair`；
- 第 ③ 步执行器**不自动改 patch**，只生成提案；
- 修复后必须新 RUN_ID，防止「同一个 ID 反复试到通过」掩盖问题。

#### S6 · 全部完成 → REPORTED

| 项 | 内容 |
|---|---|
| **输入** | `RUN-STATE.json` 全部批次 |
| **动作** | 生成 `REPORT.md`：批次状态表、md5_after 表、修复/重试记录、暂停记录 |
| **输出** | `.bak/<run-id>/REPORT.md` |
| **停止条件** | — |
| **回滚范围** | 不适用（已全部完成） |
| **现场保留** | 全部 |

### 5.3 完整失败流程（含现场保留清单）

任一阶段失败，现场必须包含以下七样，少一样都不算「可复核」：

| # | 内容 | 路径 |
|---|---|---|
| 1 | 当前所有 `WRITABLE_FILES` 的快照 | `FAIL-<batch>-<ts>/<file>` |
| 2 | 该批 MANIFEST | `FAIL-<batch>-<ts>/MANIFEST.json` |
| 3 | 失败的 patch 定义（含 text，便于判断是 patch 错还是环境错） | `FAIL-<batch>-<ts>/FAILED-PATCH.json` |
| 4 | 完整测试输出（stdout + stderr 全文） | `FAIL-<batch>-<ts>/TEST-*.log` |
| 5 | 当前 unified diff（相对该批起点） | `FAIL-<batch>-<ts>/CHANGES.diff` |
| 6 | `RUN-STATE.json` 副本 | `FAIL-<batch>-<ts>/RUN-STATE.json` |
| 7 | 人读摘要（谁、哪一步、期望什么、实际什么、下一步建议） | `FAIL-<batch>-<ts>/README.txt` |

### 5.4 停止条件对照

| 阶段 | 触发停止的 S 编号 | 处理 |
|---|---|---|
| PREFLIGHT | 无（闸不过直接拒绝） | 退出码 4 |
| BATCH_APPLYING | S2（白名单外）、S8（改既有语义） | 回滚该批 → PAUSED |
| BATCH_VERIFYING | S1（test_bplus 非预期失败）、S5（inner 被写） | 回滚该批 → PAUSED |
| 回滚后 | S7（验证不符） | **不回滚第二次**，直接 PAUSED |
| 任意阶段 | S3（IntegrityError 在 main 外被捕获）、S4（ensure_tail_ready 访问锁）、S6（未覆盖的行为差异） | PAUSED + 现场保留 |

---

## 6 · 尚未解决的阻断项

按严重程度排序。

### 6.1 阻断升级实施的

| # | 阻断项 | 为什么阻断 | 解除条件 |
|---|---|---|---|
| **A1** | `validate.py` / `tick.py` / `test_bplus.py` 三个文件 `PENDING_VERIFY` | 它们混了有批准依据和无依据的改动，整文件无法二分。候选基线不成立，任何批次的 MANIFEST 都没有可靠起点 | 复审裁定：① rounds 修复是否算 P-1 范围；② §1.8 `text` 是否批准；③ test_bplus 的 rounds 断言改动是否授权 |
| **A2** | `PATCHES` 全部 `text=None` | 执行器无法执行任何 patch | 补齐 12 项 patch 规格（对应 P-1 实施交付物缺失项） |
| **A3** | `tests/test_iss2b.py` 不存在 | B1 起就要往里写测试 | 属 P-4 范围，未启动 |
| **A4** | `BASELINE_FILES` 与当前状态不符，dry-run 恒为 `STRUCTURAL_FAIL` | 闸三（dry-run 先行）会直接拒绝所有 `--pipeline` | 先由复审确认候选基线，再决定是否切基线 |

### 6.2 阻断验收的

| # | 阻断项 | 说明 |
|---|---|---|
| **B1** | 12 项 patch 应用记录未产出 | §6.3 明确要求的 P-1 实施交付物 |
| **B2** | `md5_after` 表未产出 | 同上 |
| **B3** | 12 项原始 patch 的 diff 未留档 | 只有当前终态和复审期间的 6 份 diff |

### 6.3 设计上已接受、但需复审知晓的

| # | 项 | 说明 |
|---|---|---|
| **C1** | 授权机制不是密码学安全 | 三道闸只能提高成本 + 留痕，不能保证「只有人能授权」。单机环境的上限 |
| **C2** | 执行器不自动做「真正修复」 | 改 patch 内容属人的决策，执行器只生成提案 |
| **C3** | 修复后必须换新 RUN_ID | 防止同一 ID 反复试到通过 |

### 6.4 当前可执行范围

按上述阻断，**当前 `--pipeline` 一批都跑不了**：

- B1 需要 `test_iss2b.py`（A3）→ 缺；
- B2–B5 涉及 `PENDING_VERIFY` 文件（A1）→ 拒绝；
- 所有批次需要 `PATCHES` 补齐（A2）→ 缺；
- 所有批次需要 dry-run 通过（A4）→ 当前恒失败。

这是正确的失败姿态，不是缺陷。

---

## 7 · 本轮边界

- `executor.py` 未修改，SHA 仍为 `23d529ec8c2fa07ade85f2e0a1e72b5eb2a9a1a005a5fa317ae245495e581164`；
- 未执行 `--execute`；
- 未启动 P-3 / P-4 / P-5；
- 只读了 `.bak/` 下的历史副本与当前文件做对比，未写入任何 `.bak/` 内容；
- 上一轮方案中的 `--i-authorize-iss2b` 参数设计**本轮撤回**。

**等待复审对 §6.1 四项阻断给出裁定。**
