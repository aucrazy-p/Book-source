# -*- coding: utf-8 -*-
"""出口种子域名黑名单兜底回归（2027-01-01）。

背景：rouwenwu3.com 加进 conf/blacklist_seeds.txt 后，入口 02_normalize 会拦新候选，
但池内存量「肉肉屋🎃#4 m.rouwenwu3.com」不会被入口规则清掉，用户又反馈该域名 IP 打不开。
本次给 06_pool.commit 出口加黑名单过滤：命中即移出并记 retired:blacklist_filter:<domain>。

运行：python -m unittest tests.test_blacklist_exit -v
"""
import importlib.util
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

_spec = importlib.util.spec_from_file_location(
    "blacklist_exit_mod", os.path.join(ROOT, "scripts", "06_pool.py"))
P = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(P)


def pooled(sid, url, **kw):
    p = {
        "source_id": sid,
        "domain": kw.pop("domain", sid + ".com"),
        "bookSourceName": kw.pop("name", sid),
        "content_hash": "h_" + sid,
        "last_checked_round": 0,
        "fail_streak": 0,
        "blocked_streak": 0,
        "history": [],
        "source": {"bookSourceUrl": url, "searchUrl": url + "/s?q={{key}}"},
    }
    p.update(kw)
    return p


class BlacklistExitTests(unittest.TestCase):
    def test_seed_blacklist_loads_rouwenwu3(self):
        seeds = P._seed_blacklist()
        self.assertIn("rouwenwu3.com", seeds)

    def test_commit_removes_blacklisted_existing_source(self):
        with tempfile.TemporaryDirectory() as d:
            state_path = os.path.join(d, "_state", "pool.json")
            run_d = os.path.join(d, "ci")
            os.makedirs(os.path.dirname(state_path), exist_ok=True)
            os.makedirs(run_d, exist_ok=True)
            bad = pooled("bad", "https://m.rouwenwu3.com#🎃",
                         domain="m.rouwenwu3.com", name="肉肉屋🎃#4")
            good = pooled("good", "http://www.ok-novel.com",
                          domain="www.ok-novel.com", name="正常站")
            P.dump_json(state_path, {
                "schema": "pool-state-v1", "size": 45, "round": 71,
                "cursor": 0, "scanned_ids": [], "retired": {},
                "pool": [good, bad],
            })
            P.dump_json(os.path.join(run_d, "round_plan.json"),
                        {"run_id": "ci", "mode": "recheck"})
            P.dump_jsonl(os.path.join(run_d, "matrix.jsonl"), [])
            P.dump_jsonl(os.path.join(run_d, "targets.jsonl"), [])
            with mock.patch.object(P, "STATE_PATH", state_path), \
                 mock.patch.object(P, "runs_root", return_value=d), \
                 mock.patch.object(P, "run_dir", return_value=run_d):
                P.commit("ci", P.FAIL_LIMIT, P.BLOCKED_LIMIT)
            st = P.load_json(state_path)
            self.assertEqual({p["source_id"] for p in st["pool"]}, {"good"})
            self.assertEqual(st["retired"]["bad"]["reason"],
                             "blacklist_filter:m.rouwenwu3.com")
            exported = P.load_json(os.path.join(run_d, "bookSources.json"))
            self.assertEqual([s.get("bookSourceUrl") for s in exported],
                             ["http://www.ok-novel.com"])

    def test_subdomain_of_seed_blacklist_is_matched(self):
        seeds = P._seed_blacklist()
        self.assertTrue(P.is_blacklisted_domain("m.rouwenwu3.com", seeds))
        self.assertTrue(P.is_blacklisted_domain("rouwenwu3.com", seeds))
        self.assertFalse(P.is_blacklisted_domain("ok-novel.com", seeds))


if __name__ == "__main__":
    unittest.main()
