# -*- coding: utf-8 -*-
"""池目标容量 45 回归（2026-12-31 用户定案：66 → 45）。

覆盖：
- 06_pool.POOL_SIZE 与 daily.yml --size 一致为 45
- 池满 45 进 recheck，一轮全测 45 个 ≤ PROBE_BATCH 50（不撞 1200s 预算）
- 池 44 进 fill，仍探 50 新 + 15 老（探测批量与池容量解耦）

运行：python -m unittest tests.test_pool_size -v
"""
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

_spec = importlib.util.spec_from_file_location(
    "pool_size_mod", os.path.join(ROOT, "scripts", "06_pool.py"))
P = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(P)


def pooled(sid, checked=0):
    return {
        "source_id": sid, "domain": sid + ".com",
        "bookSourceName": sid, "content_hash": "h_" + sid,
        "last_checked_round": checked, "fail_streak": 0,
        "blocked_streak": 0, "history": [],
        "source": {"bookSourceUrl": "http://" + sid + ".com",
                   "searchUrl": "http://" + sid + ".com/s?q={{key}}"},
    }


class PoolSizeTests(unittest.TestCase):
    def test_constant_and_workflow_agree_on_45(self):
        self.assertEqual(P.POOL_SIZE, 45)
        wf = open(os.path.join(ROOT, ".github", "workflows", "daily.yml"),
                  encoding="utf-8").read()
        self.assertIn("scripts/06_pool.py plan ci --size 45", wf)
        self.assertNotIn("scripts/06_pool.py plan ci --size 66", wf)

    def test_full_pool_45_rechecks_all_in_one_round(self):
        with tempfile.TemporaryDirectory() as d:
            pool_list = [pooled("p%02d" % i, checked=i) for i in range(45)]
            with mock.patch.object(P, "STATE_PATH", os.path.join(d, "_state", "pool.json")), \
                 mock.patch.object(P, "runs_root", return_value=d), \
                 mock.patch.object(P, "run_dir", return_value=os.path.join(d, "ci")), \
                 mock.patch.object(P, "root_reachable_many") as m:
                os.makedirs(os.path.dirname(P.STATE_PATH), exist_ok=True)
                os.makedirs(os.path.join(d, "ci"), exist_ok=True)
                P.dump_json(P.STATE_PATH, {"size": 45, "round": 10, "cursor": 0,
                                           "scanned_ids": [], "retired": {},
                                           "pool": pool_list})
                P.dump_jsonl(os.path.join(d, "ci", "candidates.jsonl"), [])
                plan = P.plan("ci", 45)
                self.assertEqual(plan["mode"], "recheck")
                targets = P.load_jsonl(os.path.join(d, "ci", "targets.jsonl"))
                self.assertEqual(len(targets), 45)
                self.assertLessEqual(len(targets), P.PROBE_BATCH)
                m.assert_not_called()

    def test_one_slot_free_uses_fill_with_50_new_plus_15_recheck(self):
        with tempfile.TemporaryDirectory() as d:
            pool_list = [pooled("p%02d" % i, checked=i) for i in range(44)]
            cands = [{"source_id": "c%03d" % i, "risk_level": "clean",
                      "domain": "c%03d.com" % i, "bookSourceName": "c%03d" % i,
                      "tier": "fill", "content_hash": "hc%03d" % i,
                      "source": {"bookSourceUrl": "http://c%03d.com" % i,
                                 "searchUrl": "http://c%03d.com/s?q={{key}}"}}
                     for i in range(60)]
            with mock.patch.object(P, "STATE_PATH", os.path.join(d, "_state", "pool.json")), \
                 mock.patch.object(P, "runs_root", return_value=d), \
                 mock.patch.object(P, "run_dir", return_value=os.path.join(d, "ci")), \
                 mock.patch.object(P, "root_reachable_many",
                                   side_effect=lambda urls: {u: (True, "ok")
                                                             for u in dict.fromkeys(urls)}):
                os.makedirs(os.path.dirname(P.STATE_PATH), exist_ok=True)
                os.makedirs(os.path.join(d, "ci"), exist_ok=True)
                P.dump_json(P.STATE_PATH, {"size": 45, "round": 10, "cursor": 0,
                                           "scanned_ids": [], "retired": {},
                                           "pool": pool_list})
                P.dump_jsonl(os.path.join(d, "ci", "candidates.jsonl"), cands)
                plan = P.plan("ci", 45)
                self.assertEqual(plan["mode"], "fill")
                targets = P.load_jsonl(os.path.join(d, "ci", "targets.jsonl"))
                self.assertEqual(len(targets), 65)
                self.assertEqual(sum(1 for t in targets if t.get("is_new")), 50)
                self.assertEqual(sum(1 for t in targets if not t.get("is_new")), 15)


if __name__ == "__main__":
    unittest.main()
