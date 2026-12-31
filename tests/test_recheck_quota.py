# -*- coding: utf-8 -*-
"""fill 模式 50 新候选 + 15 池内复测名额测试（用户 2026-12-30 定案）。

要点：
- fill 模式先锁 15 个池内复测名额，新候选取 50，总目标 65；
- 复测按 last_checked_round 升序轮转，最久未测的先测；
- fill commit 里复测结果必须进 _recheck 的 fail_streak/blocked_streak 淘汰；
- recheck 模式（池满）上限仍为 50，避免全池根域可达时撞穿 1200s 预算。

运行：python -m unittest tests.test_recheck_quota -v
"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import importlib.util  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "pool_quota_mod", os.path.join(ROOT, "scripts", "06_pool.py"))
P = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(P)


def cand(sid):
    return {
        "source_id": sid, "content_hash": "h_" + sid,
        "bookSourceName": sid, "bookSourceUrl": "http://%s.com" % sid,
        "domain": "%s.com" % sid, "tier": "backlog",
        "risk_level": "clean", "findings": [],
        "source": {"bookSourceUrl": "http://%s.com" % sid,
                   "searchUrl": "/s?q={key}",
                   "bookSourceName": sid},
    }


def pooled(sid, last_checked_round):
    return {
        "source_id": sid, "content_hash": "h_" + sid,
        "bookSourceName": sid, "bookSourceUrl": "http://%s.com" % sid,
        "domain": "%s.com" % sid, "last_checked_round": last_checked_round,
        "fail_streak": 1, "blocked_streak": 0, "history": [],
        "source": {"bookSourceUrl": "http://%s.com" % sid,
                   "searchUrl": "/s?q={key}",
                   "bookSourceName": sid},
    }


def matrix_row(sid, status="FAILED"):
    r = cand(sid)
    r["status"] = status
    r["search_ok"] = (status == "PASSED")
    return r


class TestRecheckQuota(unittest.TestCase):
    def setUp(self):
        # 根域预筛在 plan 里并发执行；单测不触网，统一视为可达。
        self._reach = mock.patch.object(
            P, "root_reachable_many",
            side_effect=lambda urls, *a, **kw: {u: (True, "ok") for u in urls})
        self._reach.start()
        self.addCleanup(self._reach.stop)

    def test_batch_constants(self):
        self.assertEqual(P.NEW_CANDIDATE_BATCH, 50)
        self.assertEqual(P.RECHECK_BATCH, 15)
        self.assertEqual(P.PROBE_BATCH, 50)

    def test_fill_plan_50_new_plus_15_recheck(self):
        with tempfile.TemporaryDirectory() as d:
            st = {
                "size": 66, "round": 63, "cursor": 0,
                "scanned_ids": [], "retired": {},
                "pool": [pooled("p%02d" % i, i) for i in range(30)],
            }
            cands = [cand("c%03d" % i) for i in range(80)]
            with mock.patch.object(P, "STATE_PATH", os.path.join(d, "pool.json")), \
                 mock.patch.object(P, "runs_root", return_value=d), \
                 mock.patch.object(P, "run_dir", return_value=os.path.join(d, "ci")):
                os.makedirs(os.path.join(d, "ci"), exist_ok=True)
                with open(os.path.join(d, "ci", "candidates.jsonl"), "w", encoding="utf-8") as f:
                    for r in cands:
                        f.write(json.dumps(r, ensure_ascii=False) + "\n")
                P.dump_json(P.STATE_PATH, st)
                P.plan("ci", 66)
                targets = P.load_jsonl(os.path.join(d, "ci", "targets.jsonl"))
                new = [t for t in targets if t["source_id"].startswith("c")]
                old = [t for t in targets if t["source_id"].startswith("p")]
                self.assertEqual(len(targets), 65)
                self.assertEqual(len(new), 50)
                self.assertEqual(len(old), 15)
                # 复测选 last_checked_round 最小的 15 条
                self.assertEqual([t["source_id"] for t in old],
                                 ["p%02d" % i for i in range(15)])
                saved = P.load_json(P.STATE_PATH)
                self.assertEqual(len(saved["scanned_ids"]), 50)
                self.assertEqual([p["last_checked_round"] for p in saved["pool"] if p["source_id"] in
                                  {t["source_id"] for t in old}], [63] * 15)

    def test_fill_plan_recheck_capped_by_pool_size(self):
        with tempfile.TemporaryDirectory() as d:
            st = {"size": 66, "round": 63, "cursor": 0, "scanned_ids": [],
                  "retired": {}, "pool": [pooled("p1", 10), pooled("p2", 20)]}
            with mock.patch.object(P, "STATE_PATH", os.path.join(d, "pool.json")), \
                 mock.patch.object(P, "runs_root", return_value=d), \
                 mock.patch.object(P, "run_dir", return_value=os.path.join(d, "ci")):
                os.makedirs(os.path.join(d, "ci"), exist_ok=True)
                with open(os.path.join(d, "ci", "candidates.jsonl"), "w", encoding="utf-8") as f:
                    for i in range(60):
                        f.write(json.dumps(cand("c%03d" % i), ensure_ascii=False) + "\n")
                P.dump_json(P.STATE_PATH, st)
                P.plan("ci", 66)
                targets = P.load_jsonl(os.path.join(d, "ci", "targets.jsonl"))
                self.assertEqual(len(targets), 52)
                self.assertEqual(sum(1 for t in targets if t["source_id"].startswith("p")), 2)

    def test_recheck_mode_keeps_50_cap(self):
        with tempfile.TemporaryDirectory() as d:
            st = {"size": 66, "round": 63, "cursor": 0, "scanned_ids": [],
                  "retired": {}, "pool": [pooled("p%02d" % i, i) for i in range(66)]}
            with mock.patch.object(P, "STATE_PATH", os.path.join(d, "pool.json")), \
                 mock.patch.object(P, "runs_root", return_value=d), \
                 mock.patch.object(P, "run_dir", return_value=os.path.join(d, "ci")):
                os.makedirs(os.path.join(d, "ci"), exist_ok=True)
                with open(os.path.join(d, "ci", "candidates.jsonl"), "w", encoding="utf-8") as f:
                    pass
                P.dump_json(P.STATE_PATH, st)
                P.plan("ci", 66)
                targets = P.load_jsonl(os.path.join(d, "ci", "targets.jsonl"))
                self.assertEqual(P.load_json(os.path.join(d, "ci", "round_plan.json"))["mode"], "recheck")
                self.assertEqual(len(targets), 50)

    def test_fill_commit_recheck_evicts_bad_pool_source(self):
        with tempfile.TemporaryDirectory() as d:
            st = {"size": 66, "round": 63, "cursor": 0,
                  "scanned_ids": ["c%03d" % i for i in range(50)],
                  "retired": {},
                  "pool": [pooled("p%02d" % i, i) for i in range(20)]}
            plan_obj = {"run_id": "ci", "mode": "fill", "pool_before": 20, "size": 66}
            targets = [cand("c%03d" % i) for i in range(50)]
            targets += [pooled("p%02d" % i, i) for i in range(15)]
            # p00 fail_streak 1 + 本轮 FAILED = 2 ≥ FAIL_LIMIT → 淘汰
            # p01 同样本轮 FAILED，但用来确认未达阈值的保留并写 history
            rows = [matrix_row("p00", "FAILED"), matrix_row("p10", "PASSED")]
            rows += [matrix_row("c%03d" % i, "PASSED" if i == 0 else "FAILED") for i in range(50)]
            with mock.patch.object(P, "STATE_PATH", os.path.join(d, "pool.json")), \
                 mock.patch.object(P, "run_dir", return_value=os.path.join(d, "ci")):
                os.makedirs(os.path.join(d, "ci"), exist_ok=True)
                P.dump_json(P.STATE_PATH, st)
                P.dump_json(os.path.join(d, "ci", "round_plan.json"), plan_obj)
                P.dump_jsonl(os.path.join(d, "ci", "targets.jsonl"), targets)
                P.dump_jsonl(os.path.join(d, "ci", "matrix.jsonl"), rows)
                P.commit("ci", P.FAIL_LIMIT, P.BLOCKED_LIMIT)
                saved = P.load_json(P.STATE_PATH)
                ids = [p["source_id"] for p in saved["pool"]]
                self.assertIn("p00", saved["retired"])
                self.assertNotIn("p00", ids)
                self.assertIn("p01", ids)  # 本轮没测到，保留不动
                self.assertEqual(saved["pool"][0]["history"], [])  # p01 未测，history 不变
                p10 = next(p for p in saved["pool"] if p["source_id"] == "p10")
                self.assertEqual(p10["fail_streak"], 0)
                self.assertEqual(len(p10["history"]), 1)
                self.assertIn("c000", ids)  # 唯一 PASSED 新源入池
                self.assertEqual(saved["round"], 64)


if __name__ == "__main__":
    unittest.main()
