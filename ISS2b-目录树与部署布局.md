# ISS-2b 目录树与部署布局说明

**日期**：2026-12-10
**触发**：GitHub 仓库把 `executor.py` 与 `patches.json` 放在**仓库根目录**，而 `_verify_root()` 原来只认 `tools/iss2b-executor/` 这一种布局，导致自指校验误判失败。
**本轮范围**：只修布局判定 + 补目录树。未启动 P-3/P-4/P-5，未启动 B1–B6，未运行 `--execute`。

---

## 一、支持的两种布局

`executor.py` 现在同时认下面两种放置方式，**不需要改任何配置**：

### 布局 A · 仓库根（GitHub 当前形态）

```
<ROOT>/
├── executor.py          ← 与项目源文件同级
├── patches.json         ← 同目录
├── tick.py
├── commit.py
├── events.py
├── validate.py
├── replay.py
├── config.json
├── docs/
├── tests/
└── .bak/
    └── 1210-0222-P1/    ← 基线快照
```

`_verify_root()` 输出：`布局=executor.py`

### 布局 B · 子目录（本地开发形态）

```
<ROOT>/
├── tick.py
├── commit.py
├── events.py
├── validate.py
├── replay.py
├── config.json
├── docs/
├── tests/
├── .bak/
│   └── 1210-0222-P1/
└── tools/
    └── iss2b-executor/
        ├── executor.py
        └── patches.json
```

`_verify_root()` 输出：`布局=tools/iss2b-executor/executor.py`

---

## 二、本机实际目录树

`/root/icarus-v152-dev/` 当前是**布局 B**：

```
/root/icarus-v152-dev/
├── tick.py                          37015 B  未改
├── commit.py                        40016 B  未改
├── events.py                         9779 B  未改
├── validate.py                       5217 B  未改
├── replay.py                         3170 B  未改
├── manage.py                        16979 B  未改
├── scheduler.py                      2500 B  未改
├── verify.py                                 未改
├── simulate.py                               未改
├── migrate.py                                未改
├── crash_test.py                             未改
├── config.json                               未改
├── inner/                                    未访问
├── docs/                                     8 份冻结文档，未改
├── tests/
│   ├── test_bplus.py               240926 B  未改
│   ├── test_rounds_recovery.py      18613 B  未改
│   ├── test_reject_order.py         13329 B  未改
│   ├── test_blocker_fix.py           8688 B  未改
│   ├── test_layers_resume.py         5252 B  未改
│   └── test_executor_pipeline.py    14299 B  **新增**（本轮 35 项）
├── tools/
│   └── iss2b-executor/
│       ├── executor.py              63125 B  **已改**
│       └── patches.json             51514 B  **新增**
└── .bak/
    ├── 1210-0222-P1/                        P-1 开工前基线（未覆盖）
    ├── 1210-1554-autonomous/                自主实施开工前
    ├── 1210-1605-review-fix/                复审修复开工前
    ├── 1210-1610-pathfix/                   路径校验开工前
    └── 1210-1619-layoutfix/                 本轮开工前
```

---

## 三、ROOT 推导的改法

### 改前（写死层级）

```python
ROOT = os.path.abspath(os.path.join(os.path.dirname(_SELF), "..", ".."))
```

假设 `executor.py` 一定在两层深处。仓库根布局下会算到 `/root`，错。

### 改后（向上搜索锚点）

```python
ROOT_ANCHORS = ["tick.py", "commit.py", "events.py", "config.json", "docs"]
EXEC_LAYOUTS = (
    ("executor.py",),                          # 仓库根
    ("tools", "iss2b-executor", "executor.py"),  # 子目录
)

def _find_root(start_dir=None):
    """从 start_dir 起向上逐级搜索，返回第一个含全部 ROOT_ANCHORS 的目录。"""
    cur = os.path.abspath(start_dir or os.path.dirname(_SELF))
    while True:
        if all(os.path.exists(os.path.join(cur, a)) for a in ROOT_ANCHORS):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent

ROOT = _find_root() or os.path.abspath(os.path.join(os.path.dirname(_SELF), "..", ".."))
```

**为什么这么改**：锚点（`tick.py` 等）是项目根的客观特征，不依赖 `executor.py` 放哪。搜索到第一个同时含全部锚点的目录就是根，两种布局都成立。

### 自指校验改成「任一已知布局」

```python
def _detect_layout():
    """返回 _SELF 在 ROOT 下的相对路径元组；不匹配任何已知布局时返回 None。"""
    self_real = os.path.realpath(_SELF)
    for parts in EXEC_LAYOUTS:
        if os.path.realpath(os.path.join(ROOT, *parts)) == self_real:
            return parts
    return None
```

`_verify_root()` 三道检查：锚点齐全 → 布局可识别 → 自指路径等于 `_SELF`。**未知布局直接判失败，不猜测**。

### `patches.json` 的位置

跟 `executor.py` 同目录（`dirname(_SELF)/patches.json`），两种布局下都自动成立，不需要额外配置。

---

## 四、两种布局的实测结果

### 布局 B · 本机子目录

```
── 路径一致性校验 ──
  [OK ] ROOT           ROOT=/root/icarus-v152-dev（锚点全部存在，自指校验通过，布局=tools/iss2b-executor/executor.py）
  [OK ] PATCHES_PATH   /root/icarus-v152-dev/tools/iss2b-executor/patches.json（在 ROOT 下=True，存在=True）
  [OK ] BASELINE_DIR   /root/icarus-v152-dev/.bak/1210-0222-P1（目录存在=True，缺文件=无）
  [OK ] AUTH_FILE      /root/icarus-v152-dev/.bak/ISS2b-AUTHORIZE.json（父目录存在=True；文件存在=False——不存在属正常未授权）
  总判定：一致
```

### 布局 A · 模拟仓库根（`/tmp/flat-repo-test`，验证后已删除）

```
── 路径一致性校验 ──
  [OK ] ROOT           ROOT=/tmp/flat-repo-test（锚点全部存在，自指校验通过，布局=executor.py）
  [OK ] PATCHES_PATH   /tmp/flat-repo-test/patches.json（在 ROOT 下=True，存在=True）
  [OK ] BASELINE_DIR   /tmp/flat-repo-test/.bak/1210-0222-P1（目录存在=True，缺文件=无）
  [OK ] AUTH_FILE      /tmp/flat-repo-test/.bak/ISS2b-AUTHORIZE.json（父目录存在=True；文件存在=False——不存在属正常未授权）
  总判定：一致
```

该模拟目录已 `rm -rf` 清理，不是真实仓库。

---

## 五、新增测试（6 项）

| 测试 | 验证 |
|---|---|
| `test_find_root_flat_layout` | 仓库根布局下向上搜索停在仓库根，不是父目录 |
| `test_find_root_nested_layout` | 子目录布局下跨两层停在仓库根 |
| `test_find_root_returns_none_when_no_anchors` | 无锚点时返回 None，不瞎猜 |
| `test_detect_layout_flat` | 根布局识别为 `('executor.py',)`，`_verify_root` 通过 |
| `test_detect_layout_nested` | 子目录布局识别正确 |
| `test_detect_layout_unknown_returns_none` | 放 `somewhere/else/` 时判失败，不猜测 |

**全量测试**：`Ran 35 tests / OK`。回归 `Ran 42 tests / OK`。

---

## 六、本轮修改与哈希

| 文件 | 改前 SHA-256 | 改后 SHA-256 |
|---|---|---|
| `executor.py` | `23acc29dd7d68fb7d7c1d5767d389d9afa2e7eb5fff245844eb5f631e74a4353` | `08fa6c5ff590465e1dc9ee9ea4f24cfcc290dc09a2ec86c1cc3e60d94692979b` |
| `test_executor_pipeline.py` | `2c131bdf9df99f8227a451f1744587216e19814db925638adeac6c3188995fbf` | `efafcf99986eebffda246b55f29eb768bc420591ca9eaaafd6b87763a21f4018` |

文件大小：`executor.py` 61659 → 63125 字节；`test_executor_pipeline.py` 11312 → 14299 字节。

**备份**：`.bak/1210-1619-layoutfix/executor.py`

---

## 七、边界声明

- 只改布局判定与目录树文档，**未扩大范围**；
- **未启动 P-3 / P-4 / P-5**，**未启动 B1–B6**；
- **未运行 `executor.py --execute`**（硬拦截原样保留）；
- 生产源码五个文件 MD5 与开工时一致；
- 原始基线 `.bak/1210-0222-P1/` 五个文件 MD5 保持原值；
- 未伪造授权，未绕过 TTY；
- 模拟仓库目录已清理，未当作真实仓库。

---

## 八、GitHub 侧的对应关系

若仓库采用布局 A，下列文件应当**平铺在仓库根**：

```
executor.py
patches.json
```

若采用布局 B，则放在 `tools/iss2b-executor/` 下。

**两种都不需要改代码**——`_find_root()` 靠锚点搜索定位，`_detect_layout()` 靠已知布局清单识别。如果将来又换了别的放法（比如 `scripts/executor.py`），会在 `_verify_root()` 报「不属于任何已知布局（已试 executor.py | tools/iss2b-executor/executor.py）」，**不会静默算错**。要支持新布局，只需往 `EXEC_LAYOUTS` 里加一条元组。
