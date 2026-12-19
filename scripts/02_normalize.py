# -*- coding: utf-8 -*-
"""书源规范化 + 三级去重 + 静态风险过滤。

输入：书源 JSON（数组）路径；输出：runs/<run_id>/candidates.jsonl + 去重统计。
不修改输入文件。纯标准库。

三级去重：source_id 精确 → 同 host 聚合 → content_hash 抓换皮。
静态风险：复用 book-source-validator 的黑名单作种子（只读）；字段白名单拒收
非空 jsLib / loginUi / loginCheckJs / 带 Cookie 的 header（标 quarantine，不进探测）。
"""
import json
import os
import re
import sys
from collections import defaultdict
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

from lib import (CONTENT_FIELDS, content_hash, dump_jsonl, dump_json,
                 extract_domain, is_known_source, load_json, load_known,
                 load_known_from_file, normalize_url, run_dir, runs_root, source_id,
                 # 入池真值判定（2026-12-19 方案1：迁入 lib，fill 与 normalize 共用）
                 is_adult_source as is_adult,
                 is_blacklisted_domain as is_blacklisted,
                 is_known_platform as is_known,
                 load_adult_patterns, load_seed_blacklist,
                 risk_scan_source as risk_scan, static_pool_ok,
                 SEED_LOCAL_SKILL, SEED_REPO, ADULT_FILTER,
                 KNOWN_PLATFORMS, RISK_HEADER, DANGEROUS_FIELDS)

DEFAULT_POOL_PATH = os.path.join(runs_root(), "_state", "candidate_pool.jsonl")
DEFAULT_STATE_PATH = os.path.join(runs_root(), "_state", "pool.json")


def is_yck_candidate(s):
    """只有 yck 采集的源才入候选池；baseline/seed/premium 等不入。

    避免固定 baseline（1592 条老源）天天回流，把去重和缺口计算搅乱。
    """
    explicit = str(s.get("_tier") or "")
    if explicit in ("baseline", "premium", "other", "pages"):
        return False
    up = str(s.get("_upstream") or "")
    return up.startswith("yckceo:") and not up.startswith("yckceo:baseline")


def load_candidate_pool(path, known):
    """读旧候选池，剔除已 scanned/pool/retired 的条目（跨轮出队保险）。"""
    if not path or not os.path.exists(path):
        return []
    kept = []
    try:
        f = open(path, "r", encoding="utf-8")
    except Exception as e:
        print("[候选池] 打不开（当空池处理）：%s" % e)
        return []
    with f:
        for line in f:
            if not line.strip():
                continue
            # 每行独立 try：单行坏 JSON 只丢这一行，绝不清空整池。
            # 整循环一个 try 会让一个坏行把所有历史候选抹掉（评审 Critical 2）。
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if not isinstance(rec, dict) or is_known_source(rec, known):
                continue
            kept.append(rec)
    return kept

def derive_tier(s):
    """从上游标记推导候选层级（06_pool 排序用）。

    优先级：fresh（本周新合集）> backlog（2026 库存包）> pages（日更前 5 页）
    > baseline（老静态基线）> other（yiove 普通合集/种子）> premium（0.5% 废矿）。
    显式 _tier 优先，便于测试与人工覆盖。
    """
    explicit = s.get("_tier")
    if explicit:
        return str(explicit)
    up = str(s.get("_upstream") or "")
    if up.startswith("yckceo:baseline"):
        return "baseline"
    if up.startswith("yckceo:"):
        return "backlog"
    if up.startswith("yiove:pages"):
        return "pages"
    if up.startswith("yiove:premium"):
        return "premium"
    return "other"


def normalize(input_path, run_id, pool_path=None, state_path=None):
    raw = load_json(input_path)
    if isinstance(raw, dict):
        raw = raw.get("sources") or raw.get("bookSources") or []
    seeds, seed_ok = load_seed_blacklist()
    adult_pats = load_adult_patterns()
    print("[规范化] 输入=%d 条，种子黑名单=%d 条（%s），成人规则=%d 条"
          % (len(raw), len(seeds), "已加载" if seed_ok else "未加载", len(adult_pats)))

    seen_sid, seen_hash, host_groups = set(), set(), defaultdict(list)
    candidates, stats = [], defaultdict(int)

    for s in raw:
        # 静态关卡统一走 lib.static_pool_ok（2026-12-19 方案1：fill 与 normalize 一处真值）。
        # 该函数覆盖 bookSourceType/adult/domain/blacklist/known_platform；
        # risk_scan 仍单独判定以保留「quarantine 进 candidates、入池段剔除」的既有语义。
        ok, why = static_pool_ok(s, seeds, adult_pats)
        if not ok:
            stats[why] += 1
            continue
        url = str(s.get("bookSourceUrl", "") or "").strip()
        sid = source_id(url)
        if not sid or sid in seen_sid:
            stats["dup_source_id"] += 1
            continue
        seen_sid.add(sid)
        domain = extract_domain(url)

        chash = content_hash(s)
        risk, findings = risk_scan(s)
        rec = {
            "source_id": sid,
            "normalized_url": normalize_url(url),
            "domain": domain,
            "content_hash": chash,
            "bookSourceName": s.get("bookSourceName", ""),
            "bookSourceUrl": url,
            # tier 决定探测优先级（06_pool）：fresh > backlog > pages/baseline/other > premium
            "tier": derive_tier(s),
            "risk_level": risk,
            "findings": findings,
            "source": s,
        }
        # 同 host 聚合：记录但不立即丢弃，保留第一条（后面按 hash 再筛）
        host_groups[domain].append(rec)
        candidates.append(rec)
        stats["kept"] += 1

    # content_hash 抓换皮：同 host 内相同 hash 只留一条
    final, seen_pair = [], set()
    for rec in candidates:
        key = (rec["domain"], rec["content_hash"])
        if key in seen_pair:
            stats["dup_content_hash"] += 1
            continue
        seen_pair.add(key)
        final.append(rec)

    # ---- 候选池（用户 2026-12-12 拍板：未探测候选跨轮留存，不丢弃）----
    # 旧池可用条目 + 本轮新 yck 候选合并，写回持久池；candidates.jsonl 写同一份，
    # 06_pool.plan 读它取源，不需改 plan 的读取路径。
    pool_path = pool_path or DEFAULT_POOL_PATH
    state_path = state_path or DEFAULT_STATE_PATH
    known = load_known_from_file(state_path)
    old_pool = load_candidate_pool(pool_path, known)

    pool_ids = set()
    pool_hashes = set()
    for rec in old_pool:
        if rec.get("source_id"):
            pool_ids.add(str(rec["source_id"]))
        if rec.get("content_hash"):
            pool_hashes.add(str(rec["content_hash"]))

    new_pool = []
    for rec in final:
        if not is_yck_candidate(rec.get("source") or {}):
            continue
        if rec.get("risk_level") != "clean":
            stats["pool_quarantine"] += 1
            continue
        sid = str(rec.get("source_id") or "")
        chash = str(rec.get("content_hash") or "")
        if sid in pool_ids or chash in pool_hashes:
            stats["pool_dup"] += 1
            continue
        if is_known_source(rec, known):
            stats["pool_known"] += 1
            continue
        pool_ids.add(sid)
        pool_hashes.add(chash)
        new_pool.append(rec)

    merged = old_pool + new_pool
    os.makedirs(os.path.dirname(pool_path), exist_ok=True)
    dump_jsonl(pool_path, merged)
    final = merged
    stats["pool_old"] = len(old_pool)
    stats["pool_new"] = len(new_pool)
    print("[候选池] 旧池 %d + 新增 %d = %d 条（写 %s）"
          % (len(old_pool), len(new_pool), len(merged), pool_path))

    out_dir = run_dir(run_id)
    os.makedirs(out_dir, exist_ok=True)
    dump_jsonl(os.path.join(out_dir, "candidates.jsonl"), final)
    dump_json(os.path.join(out_dir, "normalize_stats.json"), {
        "run_id": run_id, "input": len(raw), "output": len(final),
        "stats": dict(stats), "at": datetime.now(timezone.utc).isoformat(),
    })
    clean = sum(1 for r in final if r["risk_level"] == "clean")
    quar = len(final) - clean
    print("[规范化] 去重后=%d（clean=%d quarantine=%d）"
          % (len(final), clean, quar))
    for k in sorted(stats):
        print("   %s: %d" % (k, stats[k]))
    print("  输出:", os.path.join(out_dir, "candidates.jsonl"))
    print("  [提示] quarantine 源不进探测队列；改判定规则需人工复核放行。")
    return final


def main():
    if len(sys.argv) < 3:
        print("用法: python 02_normalize.py <书源JSON路径> <run_id>")
        sys.exit(1)
    normalize(sys.argv[1], sys.argv[2])


if __name__ == "__main__":
    main()
