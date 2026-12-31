# -*- coding: utf-8 -*-
"""D1 根域门禁前置回归（2026-12-31 用户定案）。

目标：每轮 fill 出队前先并发筛出 50 个根域可达的新候选，避免旧流程
「先出队 50 → D1 拦掉约一半 → Rust 只探 26 个」的浪费。

覆盖：
- plan 补足 50 个可达新源（100 候选里 40 不可达 → 仍出 50 个可达目标）
- 被检过的死源记入 scanned_ids 并从 candidate_pool.jsonl 出队
- targets 标 d1_prechecked；make_probe_input 对新源跳过 D1、老源仍走 D1
- lib.root_reachable_many 并发映射正确

运行：python -m unittest tests.test_root_precheck -v
"""
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import lib
import make_probe_input as mpi

_spec = importlib.util.spec_from_file_location(
    "pool_precheck_mod", os.path.join(ROOT, "scripts", "06_pool.py"))
P = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(P)


def cand(sid, reachable=True):
    url = "http://%s.com" % sid
    return {
        "source_id": sid, "risk_level": "clean", "domain": sid + ".com",
        "bookSourceName": sid, "tier": "fill", "content_hash": "h_" + sid,
        "source": {"bookSourceName": sid, "bookSourceUrl": url,
                   "searchUrl": url + "/s?q={{key}}"},
        "_reachable": reachable,
    }


def fake_reach_many(urls, *a, **kw):
    """按 URL 中是否含 dead 判定可达性，模拟 40% 根域失效。"""
    return {u: ("dead" not in u, "ok" if "dead" not in u else "error:URLError")
            for u in dict.fromkeys(urls)}


class PrecheckPlanTests(unittest.TestCase):
    def test_plan_fills_50_reachable_new_sources(self):
        with tempfile.TemporaryDirectory() as d:
            st = {"size": 66, "round": 10, "cursor": 0, "scanned_ids": [],
                  "retired": {}, "pool": []}
            cands = [cand("dead%03d" % i, False) for i in range(40)]
            cands += [cand("live%03d" % i, True) for i in range(60)]
            pool_file = os.path.join(d, "_state", "candidate_pool.jsonl")
            os.makedirs(os.path.dirname(pool_file), exist_ok=True)
            with open(pool_file, "w", encoding="utf-8") as f:
                for r in cands:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
            with mock.patch.object(P, "STATE_PATH", os.path.join(d, "_state", "pool.json")), \
                 mock.patch.object(P, "runs_root", return_value=d), \
                 mock.patch.object(P, "run_dir", return_value=os.path.join(d, "ci")), \
                 mock.patch.object(P, "root_reachable_many", side_effect=fake_reach_many):
                os.makedirs(os.path.join(d, "ci"), exist_ok=True)
                P.dump_jsonl(os.path.join(d, "ci", "candidates.jsonl"), cands)
                P.dump_json(P.STATE_PATH, st)
                P.plan("ci", 66)
                targets = P.load_jsonl(os.path.join(d, "ci", "targets.jsonl"))
                saved = P.load_json(P.STATE_PATH)
                # 50 个可达新源，全部来自 live 组，且都带 d1_prechecked 标记
                self.assertEqual(len(targets), 50)
                self.assertTrue(all(t["source_id"].startswith("live") for t in targets))
                self.assertTrue(all(t.get("d1_prechecked") and t.get("is_new") for t in targets))
                # 检过 40 死源 + 50 个可达源即凑满（剩 10 条 live 留存），全部出队防重
                self.assertEqual(len(saved["scanned_ids"]), 90)
                left = [json.loads(l) for l in open(pool_file, encoding="utf-8") if l.strip()]
                self.assertEqual(len(left), 10, "未检的 10 条 live 候选应跨轮留存")
                self.assertTrue(all("live" in r["source_id"] for r in left))

    def test_recheck_mode_does_not_precheck_new_candidates(self):
        with tempfile.TemporaryDirectory() as d:
            pool_list = [{"source_id": "p%02d" % i, "domain": "p%02d.com" % i,
                          "bookSourceName": "p%02d" % i, "content_hash": "h",
                          "last_checked_round": i, "fail_streak": 0,
                          "blocked_streak": 0, "history": [],
                          "source": {"bookSourceUrl": "http://p%02d.com" % i,
                                     "searchUrl": "http://p%02d.com/s?q={{key}}"}}
                         for i in range(66)]
            with mock.patch.object(P, "STATE_PATH", os.path.join(d, "_state", "pool.json")), \
                 mock.patch.object(P, "runs_root", return_value=d), \
                 mock.patch.object(P, "run_dir", return_value=os.path.join(d, "ci")), \
                 mock.patch.object(P, "root_reachable_many", side_effect=fake_reach_many) as m:
                os.makedirs(os.path.dirname(P.STATE_PATH), exist_ok=True)
                os.makedirs(os.path.join(d, "ci"), exist_ok=True)
                P.dump_json(P.STATE_PATH, {"size": 66, "round": 10, "cursor": 0,
                                           "scanned_ids": [], "retired": {},
                                           "pool": pool_list})
                P.dump_jsonl(os.path.join(d, "ci", "candidates.jsonl"), [])
                P.plan("ci", 66)
                m.assert_not_called()


class PrecheckInputTests(unittest.TestCase):
    def test_new_source_skips_d1_old_source_still_checked(self):
        src = lambda name, url: {
            "bookSourceName": name, "bookSourceUrl": url,
            "searchUrl": url + "/s?q={{key}}",
            "ruleSearch": {"bookList": "div.item", "name": "a@text", "bookUrl": "a@href"},
        }
        with tempfile.TemporaryDirectory() as td:
            d = os.path.join(td, "runs", "ci")
            os.makedirs(d, exist_ok=True)
            targets = [
                {"source_id": "new_ok", "is_new": True, "d1_prechecked": True,
                 "source": src("新源", "http://dead.example.com")},
                {"source_id": "old_bad", "is_new": False,
                 "source": src("老源", "http://olddead.example.com")},
            ]
            with open(os.path.join(d, "targets.jsonl"), "w", encoding="utf-8") as f:
                for t in targets:
                    f.write(json.dumps(t, ensure_ascii=False) + "\n")
            with mock.patch.object(mpi, "root_reachable",
                                   return_value=(False, "error:URLError")) as reach, \
                 mock.patch.object(mpi, "run_dir", return_value=d), \
                 mock.patch.object(sys, "argv", ["make_probe_input.py", "ci"]):
                mpi.main()
            reach.assert_called_once()
            inp = json.load(open(os.path.join(d, "probe_input.json"), encoding="utf-8"))
            self.assertEqual([r["source_id"] for r in inp], ["new_ok"])
            d1 = [json.loads(l) for l in open(os.path.join(d, "d1_skipped.jsonl"), encoding="utf-8")]
            self.assertEqual([r["source_id"] for r in d1], ["old_bad"])
            self.assertEqual(d1[0]["fail_stage"], "ROOT_UNREACHABLE")


class RootReachableManyTests(unittest.TestCase):
    def test_concurrent_mapping(self):
        def fake_urlopen(req, timeout):
            if "bad" in req.full_url:
                raise urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", {}, None)
            resp = mock.MagicMock()
            resp.getcode.return_value = 200
            resp.__enter__ = mock.MagicMock(return_value=resp)
            resp.__exit__ = mock.MagicMock(return_value=False)
            return resp
        with mock.patch.object(lib.urllib.request, "urlopen", side_effect=fake_urlopen):
            got = lib.root_reachable_many(["http://good.com", "http://bad.com", "http://good.com"])
        self.assertEqual(got, {"http://good.com": (True, "ok"),
                               "http://bad.com": (False, "http_502")})


if __name__ == "__main__":
    unittest.main()
