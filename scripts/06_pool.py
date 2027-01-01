# -*- coding: utf-8 -*-
"""精选池维护：跨轮累积优质源，恒定维持 POOL_SIZE 个，死源淘汰后补新。

规则（用户定义）：
- 精选池固定 N 个（默认 45）。
- 每轮测一批候选：把「合格」的源并入池，直到池满。
- 池满后，下一轮改为「复测池内源」；连续失败达阈值的移出池，再用新候选补满。
- 每个源记判定历史（轮次、时间、状态、失败计数），保证「死得快」能被发现。

两种模式（由 pool.json 的 pool 长度决定）：
  fill    : 池未满 → 本轮探测 50 新候选 + 15 池内复测；合格者入池，复测坏源淘汰
  recheck : 池已满 → 本轮轮转复测池内源（≤50），失败者累计，达阈值则移出

状态文件 state/pool.json（跨轮持久化，路径独立于 run_id）：
  pool[]        当前精选源，每条含完整 source 规则体 + 判定历史
  retired{}     已淘汰 source_id → 原因/时间（避免反复选回）
  cursor        候选池扫描游标（fill 模式从此处继续取新源）

子命令：
  python 06_pool.py plan <run_id> [--size 45]
      → 依据 pool 状态决定本轮模式，写 runs/<run_id>/round_plan.json
        {mode, targets:[{source_id, source, domain, ...}], size}
  python 06_pool.py commit <run_id> [--fail 2] [--blocked 3]
      → 读 matrix.jsonl + round_plan.json，把结果并入池，写回 state/pool.json，
        导出 bookSources.json（池内全部源，可直接导入阅读 APP）
"""
import json
import os
import sys
from collections import defaultdict
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

from lib import (TIER_RANK, apply_measured_respond_time, dump_json, dump_jsonl,
                 extract_domain, is_blacklisted_domain, load_json, load_jsonl,
                 load_seed_blacklist, probeable, root_reachable_many, run_dir,
                 runs_root, site_fingerprint, source_id)

POOL_SIZE = 45             # 精品池目标容量（用户 2026-12-31 定：66 → 45，贴近实际供给与稳态）
NEW_CANDIDATE_BATCH = 50   # fill 模式每轮新候选探测数（用户 2026-12-30 定）
RECHECK_BATCH = 15         # fill 模式每轮池内复测名额（用户 2026-12-30 定：15）
PROBE_BATCH = 50           # recheck 模式（池满）探测上限，与池容量解耦（预算 1200s 约束）
ROOT_PRECHECK = True       # D1 根域门禁前置（用户 2026-12-31 定）：出队前先筛够 50 个可达新源
PRECHECK_BATCH = 100       # 每批并发预筛候选数（按 ~50% 不可达率，一批基本补足 50）
FAIL_LIMIT = 2      # 连续 FAILED 达此值移出（真失效）
BLOCKED_LIMIT = 3   # 连续 BLOCKED 达此值移出（机房 IP 长期连不上，等价于不可用）
# 搜索污染率门禁（用户 2026-11-21 确认）：no_title_match 占比 ≥25% 判不合格。
# 挡住"多数书命中、招牌书全是同人/错书"的站（如 sou78 47%）。严格不等号：达到即淘汰。
MISMATCH_LIMIT = 0.25

# 候选层级权重见 lib.TIER_RANK（唯一真值，collect_yiove 去重时也用同一张表）。
# 只影响取源顺序，不改任何门禁常量。


def mismatch_rate(r):
    """搜索污染率 = no_title_match 失败本数 / 实际探测本数。

    数据源为 matrix 行已有的 steps[*].stage（main.rs 透传，无需改 Rust）与
    attempts。steps 只记失败步骤，stage 前缀 SEARCH_PARSE:no_title_match 即
    「搜到了但书名/作者校验失败」。分母 ≤0（gate 阶段就失败）时返回 0.0，
    交由 search_ok/PASSED 门禁处理，不在本函数除零。
    """
    steps = r.get("steps") or {}
    nom = sum(1 for v in steps.values()
              if str(v.get("stage", "")).startswith("SEARCH_PARSE:no_title_match"))
    attempts = sum((r.get("attempts") or {}).values())
    return nom / attempts if attempts > 0 else 0.0


def should_retire_by_mismatch(p, row):
    """存量池源是否因搜索污染率超标立即剔除。

    条件：本轮测到该源（row 非 None）、status 不是 TIMEOUT（没测完不判）、
    且污染率 ≥ 阈值。独立于白名单误伤守卫——高污染且 blocked 非空仍剔除
    （用户"宁可错杀"）。p 仅为接口对称保留，判定只依赖 row。
    """
    if row is None or row.get("status") == "TIMEOUT":
        return False
    return mismatch_rate(row) >= MISMATCH_LIMIT

# 成人过滤规则单一真值：复用 02_normalize 的 load_adult_patterns/is_adult。
# 用 importlib 按路径加载（文件名以数字开头，不能用常规 import）。
ADULT_FILTER_PY = os.path.join(HERE, "02_normalize.py")


def _adult_blocker():
    """返回 (is_adult_fn, 规则数)；加载失败则返回恒 False，绝不因过滤拖垮导出。"""
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("_norm02", ADULT_FILTER_PY)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        pats = mod.load_adult_patterns()
        return (lambda s: mod.is_adult(s or {}, pats)), len(pats)
    except Exception as e:
        print("[池] 警告：成人过滤规则加载失败（%s），本轮跳过二次过滤" % e)
        return (lambda s: (False, "")), 0


def _seed_blacklist():
    """加载种子域名黑名单（conf/blacklist_seeds.txt）。

    入口 02_normalize 已拦新候选，但池内存量源不会自己消失——出口按
    bookSourceUrl 域再扫一遍，命中即移出（2027-01-01 用户定：
    rouwenwu3.com 加黑后仍留在池里）。加载失败返回空集，不拖垮导出。
    """
    try:
        seeds, _ = load_seed_blacklist()
        return set(seeds or ())
    except Exception as e:
        print("[池] 警告：域名黑名单加载失败（%s），本轮跳过黑名单过滤" % e)
        return set()

# 状态文件：放在 runs 根目录，跨 run_id 共享
STATE_PATH = os.path.join(runs_root(), "_state", "pool.json")


def _now():
    return datetime.now(timezone.utc).isoformat()


def init_state(size):
    return {
        "schema": "pool-state-v1", "size": size, "updated_at": _now(),
        "round": 0, "cursor": 0, "pool": [], "retired": {},
        # 已探过的 source_id 集合：候选列表每轮由采集重生成、顺序会变，
        # 按数组索引的 cursor 会漂移导致重复/漏扫；按 id 记录则不受重排影响。
        "scanned_ids": [],
    }


def load_state(size=None):
    """size 不为 None 时覆盖容量（plan 阶段）；否则沿用状态文件里的值（commit 阶段）。"""
    if os.path.exists(STATE_PATH):
        try:
            st = load_json(STATE_PATH)
            st.setdefault("retired", {})
            st.setdefault("cursor", 0)
            st.setdefault("pool", [])
            st.setdefault("round", 0)
            st.setdefault("size", POOL_SIZE)
            st.setdefault("scanned_ids", [])  # 兼容旧 state（无此字段）
            if size is not None:
                st["size"] = size
            return st
        except Exception as e:
            print("[池] 状态文件损坏(%s)，重建" % str(e)[:60])
    return init_state(size if size is not None else POOL_SIZE)


def save_state(st):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    st["updated_at"] = _now()
    dump_json(STATE_PATH, st)


def evict_from_candidate_pool(pool_path, evicted_ids):
    """从持久候选池删除已选定的 source_id（spec §5.1：与 scanned_ids 同步）。

    probe 失败也出队（既有 scanned_ids 行为）；文件缺失/损坏不报错。
    """
    if not pool_path or not os.path.exists(pool_path) or not evicted_ids:
        return []
    kept = []
    try:
        with open(pool_path, "r", encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                if isinstance(row, dict) and str(row.get("source_id") or "") in evicted_ids:
                    continue
                kept.append(row)
    except Exception:
        return []
    dump_jsonl(pool_path, kept)
    return kept


def plan(run_id, size):
    d = run_dir(run_id)
    os.makedirs(d, exist_ok=True)
    st = load_state(size)
    retired = st["retired"]
    pool_ids = {p["source_id"] for p in st["pool"]}
    cands = load_jsonl(os.path.join(d, "candidates.jsonl"))
    clean = [r for r in cands if probeable(r)]
    # 候选排序（用户 2026-12-12 定）：新鲜度优先，premium 垫底。
    # 依据来源实测通过率：yck fresh/backlog 11.9% > pages 6% > other 1.2% > premium 0.5%。
    # 排序只改取源顺序，不动任何门禁常量；稳定排序保持同层内原顺序。
    clean.sort(key=lambda r: TIER_RANK.get(r.get("tier") or "other", 4))

    if len(st["pool"]) < size:
        mode = "fill"
        # 每轮固定探 NEW_CANDIDATE_BATCH 个新候选（用户 2026-12-30 定：50 新 + 15 复测）。
        # 与池容量 size 解耦：历史上 BATCH=size，池 50→66 时一轮探 66 个，
        # 撞穿 1200s 探测预算（历史 84 个被 SIGKILL）。新候选恒定 50。
        # 跳过条件按 source_id（scanned_ids ∪ 池中 ∪ 已淘汰），不按数组索引：
        # 候选每轮由采集重生成、顺序会变（合集访问量/上游更新/新补给并入），
        # 旧 cursor 按索引记会漂移 → 重复探或漏探。按 id 记录则顺序怎么变都不重。
        BATCH = NEW_CANDIDATE_BATCH
        scanned = set(st["scanned_ids"])
        remaining = [r for r in clean
                     if r["source_id"] not in scanned
                     and r["source_id"] not in pool_ids
                     and r["source_id"] not in retired]
        picked = []
        checked_ids = []
        n_unreachable = 0
        idx = 0
        # D1 根域门禁前置（2026-12-31 用户定案）：出队前并发预筛，凑够 50 个根域可达
        # 的新候选再送 Rust，避免旧流程「先出队 50 → D1 拦掉约一半 → 只探 26 个」的浪费。
        # 被检过的候选（含不可达）统一记入 scanned_ids 并出队，下轮不会重复探。
        while len(picked) < BATCH and idx < len(remaining):
            chunk = remaining[idx:idx + max(PRECHECK_BATCH, BATCH)]
            idx += len(chunk)
            urls = [str((r.get("source") or {}).get("bookSourceUrl", "")) for r in chunk]
            reach = root_reachable_many(urls) if ROOT_PRECHECK else {u: (True, "ok") for u in urls}
            for r in chunk:
                u = str((r.get("source") or {}).get("bookSourceUrl", ""))
                checked_ids.append(r["source_id"])
                ok, _why = reach[u]
                if ok:
                    picked.append(r)
                    if len(picked) >= BATCH:
                        break
                else:
                    n_unreachable += 1
        if ROOT_PRECHECK:
            print("[预筛] 根域可达 %d / 已检 %d（拦掉 %d）→ 补足 %d 个新候选"
                  % (len(picked), len(checked_ids), n_unreachable, BATCH))
        # 本轮所有检查过的 id 记入 scanned_ids，顺序无关。
        st["scanned_ids"] = list(dict.fromkeys(st["scanned_ids"] + checked_ids))
        # 候选池出队：与 scanned_ids 同步删掉本轮检过的全部候选（spec §5.1）。
        # 池文件在 runs/_state/，随 artifact 跨轮；缺文件不报错。
        pool_file = os.path.join(runs_root(), "_state", "candidate_pool.jsonl")
        if checked_ids and os.path.exists(pool_file):
            evict_from_candidate_pool(pool_file, set(checked_ids))
            print("[池] 候选池出队 %d 条（剩 %d 条跨轮留存）"
                  % (len(checked_ids), sum(1 for _ in open(pool_file, encoding="utf-8")
                                           if _.strip())))
        # cursor 仅保留写（看板/历史报告字段兼容），不再用于选源判定。
        i = len(clean)
        # 出口白名单冷启动（方案 §3.3.1）：新候选首轮标 is_new，强制 observe 一轮。
        # d1_prechecked 标记已过出队前根域门禁，make_probe_input 不再重复探新源。
        targets = []
        for t in picked:
            t = dict(t)
            t["is_new"] = True
            t["d1_prechecked"] = True
            targets.append(t)
        # 池内复测（方案 §19.3 存量复检）：按 last_checked_round 优先复测最久未测的。
        # 用户 2026-12-30 定：固定留 RECHECK_BATCH=15 个名额，本轮 targets = 50 新 + 15 复测 = 65。
        # 老源不加 d1_prechecked：在 make_probe_input 仍走 D1，拦掉补 FAILED 累计 fail_streak。
        due = sorted(st["pool"], key=lambda p: p.get("last_checked_round", -1))
        for p in due[:RECHECK_BATCH]:
            sid = p["source_id"]
            if sid in {t["source_id"] for t in targets}:
                continue
            targets.append({
                "source_id": sid, "domain": p.get("domain", ""),
                "bookSourceName": p.get("bookSourceName", ""),
                "content_hash": p.get("content_hash", ""),
                # 源更新（content_hash 与上轮不同）降回 observe 一轮（方案 §3.3.1）。
                # 池内存 source 的 hash 由 commit 写回；这里比较的目标 hash 若与
                # 记录一致则为老源（False），不一致说明本轮前刚更新过（True）。
                "is_new": bool(p.get("pending_observe", False)),
                "risk_level": "clean", "source": p["source"],
            })
            # 消费标记 + 登记轮次，让复测在池内轮转（不总测同一批）。
            p["pending_observe"] = False
            p["last_checked_round"] = st["round"]
        st["cursor"] = i  # 推进游标，即使没选够也跳过扫描过的
    else:
        mode = "recheck"
        # 轮转复测：每轮最多 PROBE_BATCH 个，按 last_checked_round 优先测最久未测的。
        # 当前池目标 45 ≤ PROBE_BATCH 50，满池一轮即可全测（~270s，远低于 1200s 预算）；
        # 历史池目标 66 > 50 时曾按两轮轮转，保留 due[:PROBE_BATCH] 上限以兼容未来调大容量。
        targets = []
        due = sorted(st["pool"], key=lambda p: p.get("last_checked_round", -1))
        for p in due[:PROBE_BATCH]:
            targets.append({
                "source_id": p["source_id"], "domain": p.get("domain", ""),
                "bookSourceName": p.get("bookSourceName", ""),
                "content_hash": p.get("content_hash", ""),
                "is_new": bool(p.get("pending_observe", False)),
                "risk_level": "clean", "source": p["source"],
            })
            # 消费 observe 标记 + 登记本轮轮次，下一轮 due 排序会把刚测过的排后面，
            # 保证轮转覆盖全池（池 45 一轮全测，池 > PROBE_BATCH 时按轮次轮转）。
            p["pending_observe"] = False
            p["last_checked_round"] = st["round"]

    save_state(st)
    plan_obj = {"run_id": run_id, "mode": mode, "planned_at": _now(),
                "pool_before": len(st["pool"]), "size": size,
                "target_count": len(targets), "cursor": st["cursor"]}
    dump_json(os.path.join(d, "round_plan.json"), plan_obj)
    dump_jsonl(os.path.join(d, "targets.jsonl"), targets)
    print("[池] 模式=%s，池内=%d/%d，本轮目标=%d，游标=%d"
          % (mode, len(st["pool"]), size, len(targets), st["cursor"]))
    return plan_obj


def _row_ok(r):
    # 与 04_select 同口径：只有 clean 源能进池/算合格。
    # quarantine（L4 观测到 java.* 危险调用）/suspicious 一律不许入池。
    # 搜索污染率门禁（2026-11-21）：no_title_match 占比 ≥25% 一票否决，
    # 挡住"命中够数但招牌书全是同人"的站。
    return (r.get("search_ok") is True and r.get("status") == "PASSED"
            and r.get("risk_level") == "clean"
            and mismatch_rate(r) < MISMATCH_LIMIT)


def _merge_new(st, rows, by_id, size):
    """fill 模式：把合格且不在池的新源并入，直到池满。返回新入池数。"""
    added = 0
    # 书全评分（§17.1 B-2）：长尾主指标 > 腰部 > 头部，其次响应快。
    def fullness(r):
        return (r.get("hit_longtail") or 0, r.get("hit_waist") or 0,
                (r.get("hit_classic") or 0) + (r.get("hit_hot") or 0))

    ranked = sorted([r for r in rows if _row_ok(r)],
                    key=lambda r: (fullness(r), -(r.get("respond_time_ms") or 99999)),
                    reverse=True)
    cur_ids = {p["source_id"] for p in st["pool"]}
    # 同源多域名去重（2026-12-21）：按站点指纹判重，拦「换域名不换规则」的变体。
    # 池内老源可能没有该字段，用 source 现算；算不出指纹的源跳过此判定（不误伤）。
    cur_fp = set()
    for p in st["pool"]:
        fp = site_fingerprint(p.get("source") or {})
        if fp:
            cur_fp.add(fp)
    for r in ranked:
        if len(st["pool"]) >= size:
            break
        sid = r["source_id"]
        if sid in cur_ids or sid in st["retired"]:
            continue
        rec = by_id.get(sid)
        if not rec or not rec.get("source"):
            continue
        fp = site_fingerprint(rec["source"])
        if fp and fp in cur_fp:
            print("[池] 同源去重跳过 %s（指纹 %s 已在池）"
                  % (rec["source"].get("bookSourceName", sid), fp))
            continue
        st["pool"].append({
            "source_id": sid, "domain": r.get("domain", rec.get("domain", "")),
            "bookSourceName": r.get("bookSourceName", rec.get("bookSourceName", "")),
            "content_hash": r.get("content_hash", rec.get("content_hash", "")),
            "source": rec["source"], "added_round": st["round"], "added_at": _now(),
            "fail_streak": 0, "blocked_streak": 0,
            "history": [{"round": st["round"], "at": _now(),
                         "status": r.get("status"), "search_ok": True,
                         "hit_classic": r.get("hit_classic"), "hit_hot": r.get("hit_hot"),
                         "hit_waist": r.get("hit_waist"), "hit_longtail": r.get("hit_longtail"),
                         "steps_ok": r.get("steps_ok"),
                         "respond_time_ms": r.get("respond_time_ms")}],
        })
        cur_ids.add(sid)
        if fp:
            cur_fp.add(fp)
        added += 1
    return added


def _recheck(st, rows, fail_limit, blocked_limit):
    """recheck 模式：更新池内源的判定历史，连续失败/被拦达阈值则移出。"""
    by_id = {r["source_id"]: r for r in rows}
    removed = []
    kept = []
    for p in st["pool"]:
        r = by_id.get(p["source_id"])
        if not r:
            # 本轮没测到（异常），保留不动
            kept.append(p)
            continue
        status = r.get("status")
        p.setdefault("history", []).append({
            "round": st["round"], "at": _now(), "status": status,
            "search_ok": r.get("search_ok"),
            "hit_classic": r.get("hit_classic"), "hit_hot": r.get("hit_hot"),
            "hit_waist": r.get("hit_waist"), "hit_longtail": r.get("hit_longtail"),
            "steps_ok": r.get("steps_ok"),
            "respond_time_ms": r.get("respond_time_ms"),
        })
        p["history"] = p["history"][-10:]  # 只留最近 10 次
        if _row_ok(r):
            p["fail_streak"] = 0
            p["blocked_streak"] = 0
        elif status == "TIMEOUT":
            # 本轮没测完（撞单源 deadline 或整轮预算），既不算失败也不算通过：
            # 不累计也不清零 streak，留给下一轮重测。
            # 宁可多留一个坏源，也不能让慢好源连续两轮被超时截断就淘汰。
            pass
        elif status == "BLOCKED":
            p["blocked_streak"] = p.get("blocked_streak", 0) + 1
            p["fail_streak"] = 0
        else:  # FAILED / UNKNOWN
            p["fail_streak"] = p.get("fail_streak", 0) + 1
            p["blocked_streak"] = 0

        reason = None
        if p.get("fail_streak", 0) >= fail_limit:
            reason = "fail_streak>=%d" % fail_limit
        elif p.get("blocked_streak", 0) >= blocked_limit:
            reason = "blocked_streak>=%d" % blocked_limit
        if reason:
            st["retired"][p["source_id"]] = {
                "reason": reason, "name": p.get("bookSourceName"),
                "domain": p.get("domain"), "at": _now(), "round": st["round"]}
            removed.append((p.get("bookSourceName"), reason))
        else:
            kept.append(p)
    st["pool"] = kept
    return removed


def _refresh_respond_times(st, rows):
    """用本轮实测 respond_time_ms 刷新池内所有源的 source.respondTime。

    必须在 fill/recheck 两个分支之后统一跑：fill 模式不进 _recheck，
    但池内源本轮同样被探测过（targets 里带复测），不刷新就会一直留着
    上游导出的老数字，页面显示陈旧甚至「待复测」。

    只采纳 status 为正常探测（非 TIMEOUT / 非 BLOCKED）的行：
    - TIMEOUT 行的 respond_time_ms 不是 0，而是"已跑完那几次探测的平均耗时"
      （kernel 用 total_ms/probe_count 算），写回去会让一个撞满单源 deadline
      的源在页面上显示成"4.4s 一般"，纯属误导；
    - BLOCKED 行同理（被出口白名单拦下的源也有耗时值）。
    实测值无效（0 / None）时保留原值，不清零。
    返回刷新条数。
    """
    by_id = {r.get("source_id"): r for r in rows if r.get("source_id")}
    n = 0
    for p in st["pool"]:
        src = p.get("source")
        if not isinstance(src, dict):
            continue
        r = by_id.get(p.get("source_id"))
        if not r or r.get("status") in ("TIMEOUT", "BLOCKED"):
            continue
        if apply_measured_respond_time(src, r.get("respond_time_ms")):
            n += 1
    return n


def _site_keep_key(p, rows_by_id):
    """同源组保留优先级（越大越优先保留）：本轮合格 > 无失败累计 > 历史最近验活。"""
    r = rows_by_id.get(p["source_id"])
    ok = 1 if (r and _row_ok(r)) else 0
    hist = p.get("history") or []
    last_ok = 1 if (hist and hist[-1].get("status") == "PASSED") else 0
    return (
        ok,
        -int(p.get("fail_streak", 0) or 0),
        -int(p.get("blocked_streak", 0) or 0),
        last_ok,
        p.get("last_checked_round", -1),
    )


def _dedup_by_site(pool, retired, round_no, rows_by_id):
    """出口同源去重：池内同 site_fingerprint 只留最健康的一条，其余移出并记 retired。

    补齐 2026-12-21 的 D2 同源去重只覆盖 _merge_new（新入池）、不扫存量的缺口：
    历史遗留的同源变体（如 rulianshi.cn 与 rulianshi.cc 指纹相同）不会自己消失。
    调在风险/成人/污染率过滤之后，坏源已先被清掉，不会占住保留名额。
    算不出指纹的源跳过判定，不误伤。
    """
    groups = {}
    for p in pool:
        fp = site_fingerprint(p.get("source") or {})
        if fp:
            groups.setdefault(fp, []).append(p)
    removed = []
    drop = set()
    for fp, items in groups.items():
        if len(items) < 2:
            continue
        ranked = sorted(items, key=lambda p: _site_keep_key(p, rows_by_id), reverse=True)
        winner = ranked[0]
        keep_tag = winner.get("domain") or winner.get("bookSourceName") or "?"
        for p in ranked[1:]:
            reason = "same_site:%s(keep:%s)" % (fp, keep_tag)
            retired[p["source_id"]] = {
                "reason": reason, "name": p.get("bookSourceName"),
                "domain": p.get("domain"), "at": _now(), "round": round_no}
            drop.add(p["source_id"])
            removed.append((p.get("bookSourceName"), reason))
    if not removed:
        return pool, []
    return [p for p in pool if p["source_id"] not in drop], removed


def commit(run_id, fail_limit, blocked_limit):
    d = run_dir(run_id)
    st = load_state()
    plan_obj = load_json(os.path.join(d, "round_plan.json"))
    mode = plan_obj["mode"]
    rows = load_jsonl(os.path.join(d, "matrix.jsonl"))
    targets = load_jsonl(os.path.join(d, "targets.jsonl"))
    by_id = {t["source_id"]: t for t in targets}

    st["round"] += 1
    added = removed = 0
    if mode == "fill":
        # 本轮 15 个复测目标的结果必须进 fail_streak/blocked_streak 淘汰，
        # 否则复测只写 history 不淘汰坏源。_recheck 对本轮未测到的源保留不动，
        # 且此时新候选尚未入池，只处理这 15 个复测目标。先淘汰再补位。
        gone = _recheck(st, rows, fail_limit, blocked_limit)
        for name, reason in gone:
            print("[池]   复测淘汰 %-20s (%s)" % (str(name)[:20], reason))
        removed = len(gone)
        added = _merge_new(st, rows, by_id, st["size"])
        print("[池] fill：新入池 %d 个（池内 %d/%d，复测淘汰 %d）"
              % (added, len(st["pool"]), st["size"], removed))
    else:
        gone = _recheck(st, rows, fail_limit, blocked_limit)
        removed = len(gone)
        for name, reason in gone:
            print("[池]   淘汰 %-20s (%s)" % (str(name)[:20], reason))
        print("[池] recheck：淘汰 %d 个，池内剩 %d" % (removed, len(st["pool"])))

    # 响应时间写回：fill / recheck 都要做，否则页面数字永远是上游老值
    n_rt = _refresh_respond_times(st, rows)
    print("[池] 响应时间写回 %d/%d 个（TIMEOUT/BLOCKED 不覆盖，保留原值）"
          % (n_rt, len(st["pool"])))

    # 导出前二次安全过滤：源头 02_normalize 已筛过新候选，但池内可能残留
    # 旧规则漏网的源（成人新变体域名），或历史版本放过的高低风险源。
    # 命中即移出池并记入 retired，确保 docs/sources.json 只含 clean 源。
    # 风险来源：matrix 的 risk_level（L4 行为观测）写回池内 history，取最近一次。
    is_adult, n_rules = _adult_blocker()
    seed_bl = _seed_blacklist()
    risk_by_id = {r["source_id"]: r.get("risk_level") for r in rows}
    status_by_id = {r["source_id"]: r.get("status") for r in rows}
    rows_by_id = {r["source_id"]: r for r in rows}
    # 出口白名单拦截记录（方案 §5 误伤发现）：只有**真实拦截**（action=blocked）
    # 才能触发误伤守卫。observe 阶段所有记录都是 would_block，且陌生域 GET（第 3 档）
    # 几乎每源都有——若把 would_block 也算，任何 risk 非 clean 的源都会被守卫保留，
    # risk_filter 退役路径被架空。半拦/全拦阶段才会出现 action=blocked。
    blocked_by_id = {
        r["source_id"]: [b for b in (r.get("blocked_hosts") or [])
                         if isinstance(b, dict) and b.get("action") == "blocked"]
        for r in rows
    }
    kept = []
    safety_removed = []
    guard_blocks = []
    for p in st["pool"]:
        src = p.get("source") or {}
        hit, ev = is_adult(src)
        bl_dom = extract_domain(str(src.get("bookSourceUrl", "") or ""))
        if hit:
            reason = "adult_filter:" + ev
            risk = None
        elif bl_dom and is_blacklisted_domain(bl_dom, seed_bl):
            # 种子域名黑名单出口兜底：清掉黑名单上线前已入池的存量源（2027-01-01）
            reason = "blacklist_filter:" + bl_dom
            risk = None
        else:
            # 只在本轮测到该源且有明确非 clean 判定时才移出；本轮没测到的保留不动。
            risk = risk_by_id.get(p["source_id"])
            # TIMEOUT = 本轮没测完，不是判定结果：既不能更新轮次
            # （否则下一轮会以为刚测过而跳过），也不能按 risk 移出池。
            timed_out = status_by_id.get(p["source_id"]) == "TIMEOUT"
            # 本轮被复测到的池内源，登记轮次供 plan 轮转（避免每轮重复测同一批）。
            if risk is not None and not timed_out:
                p["last_checked_round"] = st["round"]
            reason = ("risk_filter:" + str(risk)) if (risk is not None and not timed_out and risk != "clean") else None

            # content_hash 变更检测（方案 §3.3.1）：本轮测到的源若 hash 与池内存
            # 不同，说明源 JSON 更新（换域名/改规则），下一轮降回 observe 一轮。
            if risk is not None and not timed_out:
                # hash 来自 matrix 行的 content_hash（Rust 透传 targets 的值），
                # 若与池记录不同则标记。注意 targets 的 hash 就是池内存值，
                # 真正的变更由候选重采触发，这里以「matrix 与池记录不一致」为准。
                row_hash = next((r.get("content_hash") for r in rows
                                 if r["source_id"] == p["source_id"]), None)
                if row_hash and p.get("content_hash") and row_hash != p["content_hash"]:
                    p["pending_observe"] = True
                    p["content_hash"] = row_hash

            # 白名单误伤守卫：有 blocked_hosts 且非 clean → 保留源，仅记录告警。
            if reason and blocked_by_id.get(p["source_id"]):
                guard_blocks.append((p.get("bookSourceName"), reason,
                                     len(blocked_by_id[p["source_id"]])))
                reason = None

            # 搜索污染率门禁（2026-11-21，用户"宁可错杀"）：独立于白名单误伤守卫——
            # 即使上面因 blocked 被守卫清空 reason，高污染仍一票否决剔除。
            # TIMEOUT / 本轮未测到（row=None）不判，由 should_retire_by_mismatch 保证。
            row = rows_by_id.get(p["source_id"])
            if should_retire_by_mismatch(p, row):
                reason = "mismatch_filter:%.0f%%>=%.0f%%" % (
                    mismatch_rate(row) * 100, MISMATCH_LIMIT * 100)
        if reason:
            st["retired"][p["source_id"]] = {
                "reason": reason, "name": p.get("bookSourceName"),
                "domain": p.get("domain"), "at": _now(), "round": st["round"]}
            safety_removed.append((p.get("bookSourceName"), reason))
        else:
            kept.append(p)
    if safety_removed:
        st["pool"] = kept
        for name, reason in safety_removed:
            print("[池]   安全过滤移出 %s (%s)" % (name, reason))
        # 分开统计命中原因：成人规则命中的是源，n_rules 只是规则库规模，
        # 混在一句里容易被误读成"移出 N 个成人源"（历史日志就出现过这个歧义）。
        n_adult = sum(1 for _, r in safety_removed if r.startswith("adult_filter:"))
        n_mismatch = sum(1 for _, r in safety_removed if r.startswith("mismatch_filter:"))
        n_blacklist = sum(1 for _, r in safety_removed if r.startswith("blacklist_filter:"))
        n_risk = len(safety_removed) - n_adult - n_mismatch - n_blacklist
        print("[池] 二次安全过滤：移出 %d 个（成人规则命中 %d 个 / 污染率超标 %d 个 / "
              "域名黑名单 %d 个 / risk 过滤 %d 个；规则库 %d 条），池内剩 %d"
              % (len(safety_removed), n_adult, n_mismatch, n_blacklist, n_risk,
                 n_rules, len(st["pool"])))
    if guard_blocks:
        print("[池] 出口白名单误伤守卫：%d 个源因 blocked_hosts 非空被保留（待人工核对）:"
              % len(guard_blocks))
        for name, reason, n in guard_blocks[:10]:
            print("   - %-20s risk=%s blocked=%d" % (str(name)[:20], reason, n))

    # 出口同源去重（2027-01-01 用户定案）：清掉历史遗留的同指纹重复源，
    # 保留本轮最健康的一条（本轮合格 > 无失败累计 > 历史最近验活）。
    st["pool"], site_removed = _dedup_by_site(st["pool"], st["retired"], st["round"], rows_by_id)
    if site_removed:
        print("[池] 出口同源去重：移出 %d 个（池内剩 %d）"
              % (len(site_removed), len(st["pool"])))
        for name, reason in site_removed:
            print("   - %-20s (%s)" % (str(name)[:20], reason))

    save_state(st)

    # 导出池内全部源（可直接导入阅读 APP）
    sources = [p["source"] for p in st["pool"]]
    out = os.path.join(d, "bookSources.json")
    dump_json(out, sources)
    dump_json(os.path.join(d, "pool_report.json"), {
        "run_id": run_id, "round": st["round"], "mode": mode,
        "pool_size": len(st["pool"]), "target_size": st["size"],
        "added": added, "removed": removed, "cursor": st["cursor"],
        "retired_total": len(st["retired"]), "at": _now(),
    })
    print("[池] 已导出 %d 条 → %s" % (len(sources), out))
    print("  状态 → %s" % STATE_PATH)


def main():
    if len(sys.argv) < 3:
        print("用法: python 06_pool.py <plan|commit> <run_id> [--size N] [--fail N] [--blocked N]")
        sys.exit(1)
    cmd, run_id = sys.argv[1], sys.argv[2]

    def arg(name, default):
        return int(sys.argv[sys.argv.index(name) + 1]) if name in sys.argv else default

    if cmd == "plan":
        plan(run_id, arg("--size", POOL_SIZE))
    elif cmd == "commit":
        commit(run_id, arg("--fail", FAIL_LIMIT), arg("--blocked", BLOCKED_LIMIT))
    else:
        print("未知命令:", cmd)
        sys.exit(1)


if __name__ == "__main__":
    main()
