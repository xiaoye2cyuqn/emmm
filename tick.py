#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""主流程 tick：一轮 = 加锁 → 恢复 → 取快照 → 调度 → 问模型 → 校验 → 六步提交。

--script 模式不调模型，用固定回复脚本（阶段 7 的 30 轮模拟就靠它）。
--crash-at N 在第 N 步之前 os._exit(9)，专供崩溃注入测试。
"""
import argparse
import fcntl
import json
import os
import sys
import urllib.request

import commit
import events
import replay
import scheduler
import validate

ROOT = os.path.dirname(os.path.abspath(__file__))
INNER = os.environ.get("ICARUS_INNER") or os.path.join(ROOT, "inner")


def paths():
    return {
        "events": os.path.join(INNER, "thoughts.events.jsonl"),
        "probe": os.path.join(INNER, "probe.jsonl"),
        "self": os.path.join(INNER, "self.md"),
        "log": os.path.join(INNER, "log.md"),
        "state": os.path.join(INNER, "state.json"),
        "rejects": os.path.join(INNER, "rejects.jsonl"),
    }


def load_env():
    env = {}
    p = os.path.join(ROOT, ".env")
    if not os.path.exists(p):
        return env
    for line in open(p, encoding="utf-8"):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def read_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        return json.load(open(path, encoding="utf-8"))
    except Exception:
        return default


def atomic_json(path, obj):
    tmp = path + ".tmp"
    # 与 commit._atomic_write 完全一致的所有权语义：
    # created 只在 open 成功后才置真，异常路径据此决定是否有权删除 tmp。
    # open 失败时磁盘上遗留的 tmp 不属于本次，绝不能误删。
    created = False
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            created = True
            json.dump(obj, f, ensure_ascii=False, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        # 同 commit._atomic_write：replace 之后必须确认父目录项。
        # 失败不吞，异常上抛让 pending 得以保留。
        events.ensure_dir_synced(path)
    except BaseException:
        if created:
            try:
                os.remove(tmp)
            except FileNotFoundError:
                # replace 成功后 tmp 已不存在，属正常路径。
                pass
            except OSError as e:
                # 清理失败只输出诊断，绝不覆盖原始写入/fsync/replace 异常。
                try:
                    sys.stderr.write(
                        "atomic_json 清理 %s 失败：%s\n" % (tmp, e))
                except Exception:
                    pass
        raise


# ---------- pending 严格只读解析（恢复判定专用，永不修改文件） ----------

# 第一次落盘的最小 prepared 键集合
PENDING_MIN_KEYS = {"rid", "round_seq", "events"}
# 第二次落盘的完整 prepared 键集合
PENDING_FULL_KEYS = {"rid", "round_seq", "attempted_ids", "events",
                     "probe", "self_text", "log_entry", "state_patch"}

# 可恢复的状态
PENDING_ABSENT = "ABSENT"
PENDING_VALID_MIN = "VALID_MIN"
PENDING_VALID_FULL = "VALID_FULL"
# 必须停止的状态
PENDING_EMPTY_VALUE = "EMPTY_VALUE"
PENDING_PARSE_ERROR = "PARSE_ERROR"
PENDING_NOT_DICT = "NOT_DICT"
PENDING_MISSING_PREPARED = "MISSING_PREPARED"
PENDING_PREPARED_NULL = "PREPARED_NULL"
PENDING_PREPARED_NOT_DICT = "PREPARED_NOT_DICT"
PENDING_MISSING_RID = "MISSING_RID"
PENDING_UNKNOWN_STRUCTURE = "UNKNOWN_STRUCTURE"
# prepared 的 round_seq / state_patch 契约不合法。必须停止、保留原文件。
# 不加入 PENDING_RECOVERABLE —— 非法 pending 一律硬停，不允许继续写入。
PENDING_BAD_STATE_PATCH = "BAD_STATE_PATCH"

PENDING_RECOVERABLE = (PENDING_VALID_MIN, PENDING_VALID_FULL)


class PendingState(object):
    """read_pending_strict 的返回结构。"""

    def __init__(self, kind, prepared=None, outer=None, detail=""):
        self.kind = kind
        self.prepared = prepared
        self.outer = outer
        self.detail = detail

    def __repr__(self):
        return "PendingState(kind=%r, detail=%r)" % (self.kind, self.detail)


def read_pending_strict(path):
    """只读解析 pending.json，返回 PendingState。

    与 read_json 的区别：不吞异常、不把「不存在」与「损坏」合并成同一个值。
    永不修改文件 —— 损坏时调用方必须停止并保留原文件，不得覆盖。
    """
    if not os.path.exists(path):
        return PendingState(PENDING_ABSENT)

    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError as e:
        return PendingState(PENDING_PARSE_ERROR, detail="读取失败: %s" % e)

    try:
        obj = json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        return PendingState(PENDING_PARSE_ERROR, detail=str(e))

    if obj is None or obj == {}:
        return PendingState(PENDING_EMPTY_VALUE, detail=repr(obj)[:80])

    if not isinstance(obj, dict):
        return PendingState(PENDING_NOT_DICT, detail=type(obj).__name__)

    if "prepared" not in obj:
        return PendingState(PENDING_MISSING_PREPARED,
                            detail="顶层键: %s" % sorted(obj.keys()))

    pr = obj["prepared"]

    if pr is None:
        return PendingState(PENDING_PREPARED_NULL)
    if not isinstance(pr, dict):
        return PendingState(PENDING_PREPARED_NOT_DICT, detail=type(pr).__name__)
    if "rid" not in pr:
        return PendingState(PENDING_MISSING_RID,
                            detail="prepared 键: %s" % sorted(pr.keys()))

    keys = set(pr.keys())
    if keys == PENDING_MIN_KEYS:
        # 最小版没有 state_patch：_validate_prepared 走「键缺失 → 合法」，
        # 因此这里只校验顶层 round_seq，不要求 state_patch。
        # 顶层 round_seq 必须校验：step_attempt 用 prepared.get("round_seq", 0)
        # 写 attempt 事件，缺失会被静默写成 0，凭空造出一个第 0 轮。
        try:
            commit._validate_prepared(pr)
        except ValueError as e:
            return PendingState(PENDING_BAD_STATE_PATCH, detail=str(e))
        return PendingState(PENDING_VALID_MIN, prepared=pr, outer=obj)
    if PENDING_FULL_KEYS.issubset(keys):
        # 完整版：顶层 round_seq + state_patch 形状 + 两者一致性，全量校验。
        try:
            commit._validate_prepared(pr)
        except ValueError as e:
            return PendingState(PENDING_BAD_STATE_PATCH, detail=str(e))
        return PendingState(PENDING_VALID_FULL, prepared=pr, outer=obj)

    return PendingState(PENDING_UNKNOWN_STRUCTURE,
                        detail="prepared 键: %s" % sorted(keys))


# ---------- context ----------

def build_context(tasks, cfg, state, pending_ids):
    self_text = ""
    if os.path.exists(paths()["self"]):
        self_text = open(paths()["self"], encoding="utf-8").read()

    order = cfg["order"]
    buckets = {k: [] for k in order}
    for tid in pending_ids:
        t = tasks[tid]
        buckets[scheduler.layer_of(t, cfg["layers"])].append(t)

    lines = ["这一轮没有人向你发送消息。", "", "第 %d 轮" % state.get("round_seq", 0), "", "## 当前 self.md", self_text.strip(), ""]
    lines.append("## 你手上没想完的（%d 条）" % len(pending_ids))
    for name in order:
        if not buckets[name]:
            continue
        lines.append("")
        lines.append("### %s 层" % name)
        for t in buckets[name]:
            lines.append("- [%s] 试过 %d 次：%s" % (t["id"], t["attempts"], t["text"]))
    lines.append("")
    lines.append("## 本轮规则")
    lines.append("你是一个持久状态维护程序，不是正在表演内心独白的角色。")
    lines.append("只做三件事：把想完的标掉（close/drop，note 必须引用原文≥6字）、"
                 "没想完的说明卡在哪（defer，note 必填）、有新判断就 create。")
    lines.append("带进来的每一条都必须交代；没有新内容就返回空 events 数组。")
    lines.append("请严格返回 JSON：{\"events\": [...], \"self_update\": null}")
    return "\n".join(lines)


def prior_corpus(tasks, log_path):
    """本轮之前可被引用的全部材料。"""
    parts = []
    if os.path.exists(paths()["self"]):
        parts.append(open(paths()["self"], encoding="utf-8").read())
    for t in tasks.values():
        parts.append(t.get("text", ""))
        parts.extend(t.get("notes") or [])
    if os.path.exists(log_path):
        parts.append(open(log_path, encoding="utf-8").read())
    return "\n".join(parts)


# ---------- 模型 ----------

def call_model(context, cfg, env):
    body = {
        "model": env.get("MODEL", cfg["model"]["name"]),
        "messages": [
            {"role": "system", "content": "你只输出 JSON，不要解释。"},
            {"role": "user", "content": context},
        ],
        "temperature": 0.7,
    }
    req = urllib.request.Request(
        env["BASE_URL"].rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Authorization": "Bearer " + env["API_KEY"],
                 "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        data = json.loads(resp.read().decode())
    text = data["choices"][0]["message"]["content"]
    return json.loads(text)


def script_model(context, cfg, env):
    """阶段 7 的固定回复脚本：不调模型，按 context 里的任务 id 生成确定性输出。"""
    import re
    ids = re.findall(r"- \[(t\d+)\] 试过 (\d+) 次：", context)
    state_round = 0
    m = re.search(r"第 (\d+) 轮", context)
    if m:
        state_round = int(m.group(1))

    out = []
    # 池子空了一定先造一条，否则整轮无产出（崩点测试会把它当「模型产出前中断」）
    # 其余每 5 轮冒出一件新事，让池子有变化，调度才比得出来
    if not ids or state_round % 5 == 1:
        # id 用轮次序号，保证唯一（之前用 state_round//5+1，第 1 轮和第 2 轮会撞成同一个 t0001）
        out.append({"op": "create", "id": "t%04d" % (state_round + 1),
                    "text": "第 %d 轮想到的一件事" % state_round})
    for tid, n in ids:
        if int(n) >= 3:
            out.append({"op": "close", "id": tid,
                        "note": "想完了，这条到此为止"})
        elif int(n) == 0:
            out.append({"op": "defer", "id": tid,
                        "note": "还没想清楚，先挂着：%s" % tid})
        else:
            out.append({"op": "note", "id": tid, "note": "又看了一遍"})
    new_self = "# 我是谁\n\n蕾姆，鬼族女仆。第 %d 轮改过的自己。\n" % state_round
    probe = {"round": state_round, "probe": "还会想", "rid": None}
    return {"events": out, "self_update": new_self, "probe": probe}


def _reject_round(p, rid, round_seq, prepared, state, cfg, reason, warns):
    """拒绝收尾的唯一实现：记 reject → 重算计数 → 落 state → 删 pending。

    顺序不可调换，理由：
      * append_reject 按 rid 幂等（已存在直接 return 0，不覆盖 reason）。
        所以「reject 已写、pending 未删」的中间态，下一轮恢复分支再跑一遍
        也不会重复记账，也不会把 reason 改写成「中止未提交轮次」。
      * rebuild_consecutive_rejects 从 rejects.jsonl + events 重算，同样幂等。
      * 因此失败点无论落在哪一步，pending 保留都不会导致重复计数；
        反之若先删 pending 再记 reject，一旦记失败就永久丢账。
    """
    # ---- 步骤 1：记 reject（按 rid 幂等，已存在则 return 0，不覆盖 reason）----
    # 失败：异常上抛。此时只有 rejects 可能部分写入，pending 保留；
    # 下一轮恢复分支会重跑，append_reject 幂等，不会重复计数。
    commit.append_reject(p, rid, round_seq, reason)

    # ---- 步骤 2：重算连续拒绝数（从 rejects.jsonl + events 重算，幂等）----
    n = commit.rebuild_consecutive_rejects(p)

    # ---- 步骤 3：先落权威状态 state.json ----
    # 顺序不可与 PAUSED 对调：PAUSED 一旦先落，而 state 落盘失败，
    # 下次启动会因 PAUSED 存在直接退出，遗留的 pending 永远得不到处理，
    # 拒绝事务就此卡死。state 是权威，必须先落地。
    # 本轮 round_seq 必须落盘：否则下一轮还是从旧值 +1，
    # 同一 round_seq 反复覆盖，连续拒绝计数永远停在 1。
    state["round_seq"] = round_seq
    # 用 prepared 里已算好的绝对值，不对当前 state 再 +1：
    # 相对增量在「同一 prepared 被重放」时会累加，绝对值不会。
    state["rounds"] = prepared["state_patch"]["rounds"]
    state["consecutive_rejects"] = n
    # 失败：异常上抛，PAUSED 未写、pending 保留。
    #
    # 下一轮的行为要分两种情况说清楚，别混：
    #   ① 若此前已有 PAUSED（PAUSED 在 state 之前那次失败的残留），
    #      run_round 入口 `if os.path.exists(PAUSED): return {"skipped": ...}`
    #      会直接跳过，**必须人工检查并删除 PAUSED** 才能继续。
    #   ② 若尚无 PAUSED（就是本步骤 state 写失败这一路），下一轮进
    #      PENDING_VALID_MIN 恢复分支；该分支会重新计算连续拒绝数，
    #      **并在 n 达到阈值时写入 PAUSED**（reason 是「中止未提交轮次累计」，
    #      与本次拒绝原因不同）。也就是说恢复分支确实会补写 PAUSED，
    #      只是它补的是「恢复路径」的 PAUSED，不是重放本次拒绝。
    atomic_json(p["state"], state)

    # ---- 步骤 4：state 落地之后才写 PAUSED ----
    # 此时「PAUSED 存在」已蕴含「reject 与 state 均已完整落盘」，
    # 不会出现 PAUSED 堵住未完成事务的情况。
    #
    # 失败语义（重要，勿再写成「自动补写」）：
    #   atomic_json 内部先 os.replace 再 ensure_dir_synced。若 replace 成功、
    #   目录 fsync 失败，PAUSED 文件已经存在，异常上抛、pending 保留。
    #   下一次 run_round 会在入口 `if os.path.exists(PAUSED): return
    #   {"skipped": "PAUSED"}` 直接跳过，**不会**自动重试、也不会自动补写。
    #   必须人工检查后手工删除 PAUSED，系统才会继续处理遗留的 pending。
    #   这是有意的设计（PAUSED 的语义就是「停下来等人看」），不是自愈路径。
    if n >= cfg["pause_after_consecutive_rejects"]:
        atomic_json(os.path.join(INNER, "PAUSED"),
                    {"since": events.now_str(), "reason": reason})

    # ---- 步骤 5：删除 pending（事务收尾）----
    # 失败：异常上抛。但 reject/state/PAUSED 均已落盘，重跑全程幂等。
    os.remove(os.path.join(INNER, "pending.json"))

    # ---- 步骤 6：确认删除落盘 ----
    # 失败：异常上抛。语义同步骤 5——事务已完整，只差目录项确认。
    events.ensure_dir_synced(os.path.join(INNER, "pending.json"))
    return {"rejected": reason, "warnings": warns}


# ---------- 一轮 ----------

def run_round(cfg, model_fn, crash_at=None, lock_token=None):
    """跑一轮。**锁契约**：本函数不获取、不释放 tick.lock。

    lock_token 只是**透传**：main() 用 commit.acquire_lock 签发，本函数原样
    交给 commit.commit，由后者在入口校验凭据有效性。run_round 自身：
      * 不调用 acquire_lock / release_lock
      * 不检查 token 是否有效（那是 commit 的职责）
      * 任何早退分支（PAUSED、stopped、异常）都不释放锁——释放由 main 的
        finally 统一负责，保证「一轮退出」不等于「进程退出」

    契约要点（对应 T1/T2/T3）：
      * validate_ops 返回 rejected 非空时整轮拒绝（T1）
      * round_seq / rid / eid / t 由程序生成，不接受模型给值（T2）
      * 历史 create id 冲突检查在提交前完成（T3）
    """
    p = paths()
    os.makedirs(INNER, exist_ok=True)

    if os.path.exists(os.path.join(INNER, "PAUSED")):
        return {"skipped": "PAUSED"}

    # 这里只取一个临时初值：真正的判据在下面新一轮的 state 严格闸
    # （见 438 行附近注释）与两个恢复分支里。之所以不直接 int(...)：
    # state 字段非法时 int("abc") 会在 pending 判定之前抛原生 ValueError，
    # 把两个恢复分支也一起挡在闸外面，拿不到可诊断的错误。
    # 非法值一律回落 0，随后由 read_state_strict 报 STATE_FIELD_INVALID 停止。
    state = read_json(p["state"], {})
    _rs = state.get("round_seq", 0)
    round_seq = _rs if isinstance(_rs, int) and not isinstance(_rs, bool) else 0

    # 恢复：pending 存在就先重放，不调模型
    # 判定阶段只读：read_pending_strict / read_events_strict 都不修改文件。
    st_pending = read_pending_strict(os.path.join(INNER, "pending.json"))

    if st_pending.kind == PENDING_ABSENT:
        pass                                   # 无 pending，正常开新一轮
    elif st_pending.kind not in PENDING_RECOVERABLE:
        # D-9：pending 损坏或结构未知 —— 停止，保留原文件，绝不覆盖
        print("[STOP] pending.json 无法安全解析", file=sys.stderr)
        print("  状态: %s" % st_pending.kind, file=sys.stderr)
        print("  详情: %s" % (st_pending.detail or "(无)"), file=sys.stderr)
        print("  文件: %s" % os.path.join(INNER, "pending.json"), file=sys.stderr)
        print("  建议: 人工检查该文件；确认无未提交轮次后手工移走，再重跑",
              file=sys.stderr)
        return {"stopped": "pending",
                "reason": st_pending.kind,
                "detail": st_pending.detail}
    else:
        # D-10：先做账本完整性检查，判定阶段禁止截断
        ev_records, ev_integrity, ev_detail = events.read_events_strict(p["events"])
        if ev_integrity not in events.INTEGRITY_CONTINUABLE:
            print("[STOP] events.jsonl 完整性检查未通过", file=sys.stderr)
            print("  状态: %s" % ev_integrity, file=sys.stderr)
            print("  详情: %s" % (ev_detail or "(无)"), file=sys.stderr)
            print("  文件: %s" % p["events"], file=sys.stderr)
            print("  建议: 备份该文件后人工定位损坏位置；程序不会自动修复",
                  file=sys.stderr)
            return {"stopped": "events",
                    "reason": ev_integrity,
                    "detail": ev_detail}

        pr = st_pending.prepared
        rid = pr["rid"]

        # 判据 1：最小版本 → 模型未执行，或执行了但结果未持久化 → 本轮作废
        if st_pending.kind == PENDING_VALID_MIN:
            # state 检查必须在 append_reject 之前：append_reject 会写
            # rejects.jsonl，一旦先写再发现 state 损坏，就留下了一次副作用，
            # 违反「失败路径不产生提交副作用」。恢复分支允许 state 合法缺失
            # （pending 带着 round_seq），但存在就必须能解析。
            st, st_kind2, st_detail2 = commit.read_state_strict(
                p, require_evidence=False)
            if st_kind2 not in commit.STATE_USABLE:
                print("[STOP] state.json 无法安全使用（恢复分支）",
                      file=sys.stderr)
                print("  状态: %s" % st_kind2, file=sys.stderr)
                print("  详情: %s" % (st_detail2 or "(无)"), file=sys.stderr)
                print("  文件: %s" % p["state"], file=sys.stderr)
                print("  建议: 备份该文件后人工检查；pending 未删、rejects 未写",
                      file=sys.stderr)
                return {"stopped": "state", "reason": st_kind2,
                        "detail": st_detail2}
            # ---- rounds 严格校验：必须在 append_reject 之前 ----
            # 放在这里而不是后面，是因为非法 rounds 要「硬停且不产生任何副作用」；
            # 一旦先 append_reject 再发现 rounds 非法，rejects.jsonl 就多了一条
            # 本不该存在的记录，违反「失败路径不产生提交副作用」。
            #
            # 三种情形严格区分：
            #   字段不存在 → 兼容旧格式，保持 state 原值，输出 WARN
            #   字段存在且 type(x) is int 且 x >= 0 → 采用该绝对值
            #   字段存在但不合法 → 硬停：保留 pending、不写 state、不删 pending
            _outer = st_pending.outer or {}
            if "rounds" in _outer:
                _pend_rounds = _outer["rounds"]
                # 用 type() is int 而不是 isinstance()：bool 是 int 的子类，
                # isinstance(True, int) 为真，会把 True 当成 1 悄悄接受。
                if type(_pend_rounds) is not int or _pend_rounds < 0:
                    print("[STOP] pending.rounds 不合法", file=sys.stderr)
                    print("  类型: %s" % type(_pend_rounds).__name__,
                          file=sys.stderr)
                    print("  值: %r" % (_pend_rounds,), file=sys.stderr)
                    print("  文件: %s" % os.path.join(INNER, "pending.json"),
                          file=sys.stderr)
                    print("  要求: 必须是非负整数（bool / 负数 / 字符串 / "
                          "浮点 / null 均不接受）", file=sys.stderr)
                    print("  建议: 备份该文件后人工检查；pending 未删、"
                          "rejects 未写、state 未改", file=sys.stderr)
                    return {"stopped": "pending", "reason": "bad_rounds",
                            "detail": repr(_pend_rounds)[:80]}
            else:
                _pend_rounds = None

            commit.append_reject(p, rid, pr.get("round_seq", 0),
                                 "中止未提交轮次：模型产出前中断")
            n = commit.rebuild_consecutive_rejects(p)
            st["round_seq"] = pr.get("round_seq", 0)   # 必须落盘，否则下次又从旧值 +1
            # rounds 用 pending 里存的**绝对值**恢复，绝不 st["rounds"] += 1：
            # 同一轮可能被恢复多次（恢复本身也可能在删 pending 前失败），
            # 相对增量会每次都加一遍，绝对值重复赋值始终等于本轮应有的值。
            if _pend_rounds is not None:
                st["rounds"] = _pend_rounds
            else:
                # 旧格式 pending 没有该字段：无从得知本轮绝对值。
                # 保持 state 现值不动（不回退、不 +1），并显式告警，
                # 让「这一轮的 rounds 可能没计入」变成可见事实而不是静默丢账。
                print("[WARN] pending 缺少 rounds 字段，本轮 rounds 保持现值 %r；"
                      "该轮可能未计入轮次统计" % (st.get("rounds"),),
                      file=sys.stderr)
            st["consecutive_rejects"] = n
            atomic_json(p["state"], st)
            if n >= cfg["pause_after_consecutive_rejects"]:
                # 裸写不保证落盘：掉电后 PAUSED 可能只存在过一瞬。
                # 改走 atomic_json（内容 fsync + replace + 目录确认），异常照旧上抛。
                atomic_json(os.path.join(INNER, "PAUSED"),
                            {"since": events.now_str(),
                             "reason": "中止未提交轮次累计"})
            os.remove(os.path.join(INNER, "pending.json"))
            # 删除是目录项变更，必须确认落盘；失败原样上抛，不吞
            events.ensure_dir_synced(os.path.join(INNER, "pending.json"))
            return {"aborted_before_model": rid, "consecutive_rejects": n}

        # VALID_FULL：无论 events 已写入零条、部分还是全部，都进入 commit。
        #
        # prepared["events"] 是模型产出的唯一副本。零写入说明写入失败，
        # 应该重试而不是作废——原「written_events == 0 → reject」判据已删除，
        # 它会把「部分写入」和「写入失败」一并判成零写入并删掉 pending，
        # 销毁唯一副本。
        #
        # step_events 按 eid 去重（commit.py:69-70），所以：
        #   零写入   → todo = 全部，等价于写全部
        #   部分写入 → todo = 差集，等价于补齐
        #   全部写入 → todo = 空，幂等
        # 三种都安全，不会产生重复记录。
        #
        # 若 commit 失败（含 truncate/fsync 异常），异常向上传播，
        # pending 保留，下次可重试。
        try:
            commit.commit(p, pr, lock_token=lock_token)
        except commit.StateUnsafe as e:
            # 只捕获 state 不可用这一种明确情况：转成停止结果，让调用方拿到
            # 可诊断的返回值而不是裸异常。pending 保留，下次修好 state 后重试。
            # 其它任何异常（含 StateUnsafe 之外的一切）照旧向上传播，
            # 保持「commit 失败则 pending 保留」的既有契约不变。
            print("[STOP] state.json 无法安全使用（提交入口）", file=sys.stderr)
            print("  详情: %s" % e, file=sys.stderr)
            print("  文件: %s" % p["state"], file=sys.stderr)
            print("  建议: 备份该文件后人工检查；pending 未删、未提交任何产物",
                  file=sys.stderr)
            return {"stopped": "state", "reason": commit.STATE_PARSE_ERROR,
                    "detail": str(e)}
        if os.path.exists(os.path.join(INNER, "pending.json")):
            os.remove(os.path.join(INNER, "pending.json"))
            # 只对本次确实执行的删除确认目录；文件不存在时不 fsync
            events.ensure_dir_synced(os.path.join(INNER, "pending.json"))
        # 提交已成功、pending 已删；此处 state 必然刚被 step_state 写过。
        # 用 require_evidence=True：若它反而缺失，而账本又有历史，就必须停，
        # 不能把「提交成功但 state 不见了」当正常恢复返回。
        st3, st_kind3, st_detail3 = commit.read_state_strict(p)
        if st_kind3 not in commit.STATE_USABLE:
            print("[STOP] 提交完成但 state.json 不可用", file=sys.stderr)
            print("  状态: %s" % st_kind3, file=sys.stderr)
            print("  详情: %s" % (st_detail3 or "(无)"), file=sys.stderr)
            print("  文件: %s" % p["state"], file=sys.stderr)
            return {"stopped": "state", "reason": st_kind3,
                    "detail": st_detail3}
        return {"recovered": rid}

    round_seq += 1
    rid = events.new_rid()

    # 正常新一轮：先做完整性检查。中间损坏必须停止，绝不自动截断。
    # 这一步与下面的 replay.load 同处 tick.lock 临界区内，无竞争窗口。
    ev_i2, ev_integ2, ev_detail2 = events.read_events_strict(p["events"])
    if ev_integ2 not in events.INTEGRITY_CONTINUABLE:
        print("[STOP] events.jsonl 完整性检查未通过（新一轮）", file=sys.stderr)
        print("  状态: %s" % ev_integ2, file=sys.stderr)
        print("  详情: %s" % (ev_detail2 or "(无)"), file=sys.stderr)
        print("  文件: %s" % p["events"], file=sys.stderr)
        print("  建议: 备份该文件后人工定位损坏位置；程序不会自动修复",
              file=sys.stderr)
        return {"stopped": "events",
                "reason": ev_integ2,
                "detail": ev_detail2}

    # 账本完整性通过之后，再对 state 做严格闸。顺序是刻意的：
    # 账本是唯一事实来源，它有问题时先报账本（既有行为不变）；
    # 账本没问题、而 state 损坏或缺失且账本有历史时，才报 state。
    #
    # 为什么闸放在这里而不是函数入口：入口处 pending 还没判定，恢复路径
    # 允许 state 合法缺失（pending 带着 round_seq），那种情况不该被挡住。
    # 走到这一行时 st_pending 已确认为 ABSENT，账本扫描结论才有意义。
    state, st_kind, st_detail = commit.read_state_strict(p)
    if st_kind not in commit.STATE_USABLE:
        print("[STOP] state.json 无法安全使用", file=sys.stderr)
        print("  状态: %s" % st_kind, file=sys.stderr)
        print("  详情: %s" % (st_detail or "(无)"), file=sys.stderr)
        print("  文件: %s" % p["state"], file=sys.stderr)
        print("  建议: 备份该文件后人工检查；程序不会初始化也不会覆盖它",
              file=sys.stderr)
        return {"stopped": "state", "reason": st_kind, "detail": st_detail}

    tasks, recs, _, _ = replay.load(p["events"], repair=False)
    chosen = scheduler.select(tasks, cfg, round_seq)

    if crash_at == 1:
        os._exit(9)   # 崩在写 pending 之前

    context = build_context(tasks, cfg, state, chosen)
    prepared = {
        "rid": rid, "round_seq": round_seq,
        "attempted_ids": chosen, "events": [], "probe": None,
        "self_text": None, "log_entry": None,
        "state_patch": {"round_seq": round_seq,
                        "rounds": int(state.get("rounds", 0)) + 1},
    }
    commit._crash("before_pending")                 # 崩点 1：pending 还没写
    # 第一次落盘：占住 rid / round_seq，并持久化本轮应有的**绝对** rounds。
    #
    # rounds 必须写在这里，不能只留在 prepared.state_patch 里：最小版 pending
    # 不含 state_patch，一旦拒绝收尾在 state 落盘前失败，重启会进 PENDING_VALID_MIN
    # 恢复分支，那条分支只能拿到最小版 pending —— 没有本轮 rounds 的绝对值，
    # 恢复时就只能靠「现有 state.rounds + 1」猜，同一轮被恢复两次就多记一次。
    #
    # 放在顶层而不是 prepared 内：read_pending_strict 用
    # `keys == PENDING_MIN_KEYS` 严格相等判最小版，往 prepared 加键会直接
    # 掉进 UNKNOWN_STRUCTURE 硬停。
    atomic_json(os.path.join(INNER, "pending.json"),
                {"rid": rid, "round_seq": round_seq,
                 "rounds": prepared["state_patch"]["rounds"],
                 "prepared": {"rid": rid, "round_seq": round_seq, "events": []},
                 "done": []})
    commit._crash("after_pending_before_events")    # 崩点 2：pending 写了、events 还没写

    if crash_at == 2:
        os._exit(9)   # 崩在 pending 之后、events 之前

    result = model_fn(context, cfg, load_env())

    # 校验
    corpus = prior_corpus(tasks, p["log"])
    accepted, _rej, warns = validate.validate_ops(
        result.get("events") or [], corpus, chosen_ids=chosen)
    if _rej:
        # fail-closed：任一非法项 → 整轮拒绝（§1.7 T1）
        # 必须走完整收尾，否则下一轮会把本轮误判成「模型产出前中断」
        return _reject_round(p, rid, round_seq, prepared, state, cfg,
                             "validate_ops: %s" % (_rej[0].get("reason"),),
                             warns)
    violation = validate.quiet_violation(chosen, accepted)
    if violation:
        return _reject_round(p, rid, round_seq, prepared, state, cfg,
                             violation, warns)

    # 历史 create id 冲突检查（§1.9 T3）：模型不得用已存在的 id 重新 create
    # read_records 返回 (records, truncated_bytes)，必须解包后遍历
    _hist_records, _ = events.read_records(p["events"], repair=False)
    hist_ids = {r.get("id") for r in _hist_records
                if isinstance(r, dict) and r.get("op") == "create"}
    for op in accepted:
        if op.get("op") == "create" and op.get("id") in hist_ids:
            return _reject_round(p, rid, round_seq, prepared, state, cfg,
                                 "create id 已存在: %s" % op.get("id"), warns)

    # 字段按白名单重建（§1.8 T2）：只保留内容字段，其余一律由程序生成。
    # rid / round_seq / eid / t 无条件赋值——模型自带这些字段一律被覆盖，
    # 不得用 setdefault 接受模型提供的值（ISS-2b 实测 D-3：create.t 被原样接受）。
    # create 的内容字段是 text（replay.py 按 rec["text"] 落 task["text"]），
    # 其余操作的内容字段是 note。两者都必须在白名单里，否则内容会被丢。
    ALLOWED_CONTENT_KEYS = ("op", "id", "text", "note")
    for op in accepted:
        rec = {k: op[k] for k in ALLOWED_CONTENT_KEYS if k in op}
        rec["rid"] = rid
        rec["round_seq"] = round_seq
        rec["eid"] = events.new_eid()
        rec["t"] = events.now_str()
        prepared["events"].append(rec)

    prepared["self_text"] = result.get("self_update")      # 之前没接，self 步骤永远空转
    prepared["probe"] = result.get("probe")                # 同上
    prepared["log_entry"] = "\n## %s · 第 %d 轮 · rid:%s\n\n%s\n" % (
        events.now_str(), round_seq, rid,
        "\n".join("- %s %s" % (o["op"], o.get("id")) for o in accepted) or "（无产出）")
    # 第二次落盘：完整 prepared，崩溃恢复就靠这份重放
    atomic_json(os.path.join(INNER, "pending.json"),
                {"rid": rid, "round_seq": round_seq, "prepared": prepared, "done": []})

    if crash_at == 3:
        # 写一半 events
        half = prepared["events"][: max(1, len(prepared["events"]) // 2)]
        for rec in half:
            events.append(p["events"], rec)
        os._exit(9)

    done = commit.commit(p, prepared, lock_token=lock_token)

    if crash_at == 4:
        os._exit(9)   # 崩在 state 之前（此时 state 已写，模拟最后一步后再崩）

    os.remove(os.path.join(INNER, "pending.json"))
    events.ensure_dir_synced(os.path.join(INNER, "pending.json"))
    return {"rid": rid, "chosen": chosen, "accepted": len(accepted),
            "warnings": warns, "steps": done}


def _exit_code_of(r):
    """把 run_round 的返回值映射成进程退出码。

    0 = 正常完成，或「本轮作废但系统健康」（PAUSED / A 类拒绝 / 模型前中断 /
        events 未落盘）
    5 = 完整性停止（D-9 pending 损坏 / D-10 events 损坏），需人工介入
    1 = 未知返回形态，保守视为失败

    退出码 5 是人工诊断辅助，不承担自动重试控制职责（当前无外部调度器）。
    """
    if "stopped" in r:
        return 5
    if "skipped" in r:
        return 0
    if "aborted_before_model" in r:
        return 0
    if "aborted" in r:
        return 0
    if "rejected" in r:
        return 0
    if "recovered" in r or "rid" in r:
        return 0
    return 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--script", action="store_true")
    ap.add_argument("--rounds", type=int, default=1)
    ap.add_argument("--crash-at", type=int, default=None)
    args = ap.parse_args()

    cfg = scheduler.load_config(os.path.join(ROOT, "config.json"))
    model_fn = script_model if args.script else call_model

    lock_path = os.path.join(INNER, "tick.lock")
    os.makedirs(INNER, exist_ok=True)
    # T1：锁由 commit.acquire_lock 签发凭据，main 只负责持有与释放。
    # 抢不到锁时 acquire_lock 内部已回滚，不产生残留 fd 或登记。
    try:
        lock_token = commit.acquire_lock(lock_path)
    except BlockingIOError:
        print("已有 tick 在跑，退出")
        return 0
    # T3：任何路径退出（正常结束、早退 break、异常）都必须释放锁。
    try:
        rc = 0
        for _ in range(args.rounds):
            try:
                r = run_round(cfg, model_fn, crash_at=args.crash_at,
                              lock_token=lock_token)
            except events.IntegrityError as e:
                # §1.11 T4：完整性失败必须终止整个循环，不得重试
                print(json.dumps({"stopped": "integrity", "detail": str(e)},
                                 ensure_ascii=False)[:300])
                return _exit_code_of({"stopped": "integrity"})
            print(json.dumps(r, ensure_ascii=False)[:300])
            code = _exit_code_of(r)
            rc = max(rc, code)
            if "stopped" in r:
                # 完整性停止：状态不会因为重试而改变，后续轮次无意义
                break
        return rc
    finally:
        commit.release_lock(lock_token)


if __name__ == "__main__":
    sys.exit(main())
