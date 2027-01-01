# -*- coding: utf-8 -*-
"""出口同源指纹去重回归（2027-01-01 用户定案：扩到出口，清存量重复）。

覆盖：
- 同 site_fingerprint 的存量组只保留最健康的一条，其余移出并记 retired:same_site
- 保留优先级：本轮合格 > 无失败累计 > 历史最近验活（.cc 健康、.cn 根域 502 时保留 .cc）
- 算不出指纹的源跳过去重，不同主体同规则不误伤
- commit() 端到端：出口把存量同指纹坏源清掉，bookSources.json 只留健康源

运行：python -m unittest tests.test_site_dedup_exit -v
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
    "site_dedup_mod", os.path.join(ROOT, "scripts", "06_pool.py"))
P = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(P)


def source(url, search_url, rule=None):
    s = {"bookSourceUrl": url, "searchUrl": search_url}
    if rule:
        s["ruleSearch"] = rule
    return s


def pooled(sid, src, **kw):
    p = {
        "source_id": sid,
        "domain": kw.pop("domain", sid + ".com"),
        "bookSourceName": kw.pop("name", sid),
        "content_hash": "h_" + sid,
        "last_checked_round": kw.pop("checked", 0),
        "fail_streak": kw.pop("fail", 0),
        "blocked_streak": kw.pop("blocked", 0),
        "history": kw.pop("history", []),
        "source": src,
    }
    p.update(kw)
    return p


def passed_row(sid):
    return {"source_id": sid, "status": "PASSED", "search_ok": True,
            "risk_level": "clean", "steps": {}, "attempts": {"a": 1}}


RULE = {"bookList": "class.bookbox", "name": "h4@a@text"}
CC = source("http://www.rulianshi.cc",
            "http://www.rulianshi.cc/s.php?ie=utf-8&q={{key}}", RULE)
CN = source("http://www.rulianshi.cn",
            "http://www.rulianshi.org/s.php?ie=utf-8&q={{key}}", RULE)


class SiteDedupExitTests(unittest.TestCase):
    def test_same_fingerprint_pair_keeps_healthy_source(self):
        self.assertEqual(P.site_fingerprint(CC), P.site_fingerprint(CN))
        good = pooled("cc", CC, domain="www.rulianshi.cc", checked=70,
                      history=[{"round": 70, "status": "PASSED"}])
        bad = pooled("cn", CN, domain="www.rulianshi.cn", fail=1, checked=67,
                     history=[{"round": 68, "status": "FAILED"}])
        retired = {}
        kept, removed = P._dedup_by_site([good, bad], retired, 71,
                                         {"cc": passed_row("cc")})
        self.assertEqual([p["source_id"] for p in kept], ["cc"])
        self.assertEqual(len(removed), 1)
        self.assertEqual(removed[0][0], "cn")
        self.assertTrue(removed[0][1].startswith("same_site:"))
        self.assertIn("keep:www.rulianshi.cc", removed[0][1])
        self.assertEqual(retired["cn"]["round"], 71)
        self.assertEqual(retired["cn"]["domain"], "www.rulianshi.cn")

    def test_keeps_source_without_fingerprint_and_different_anchors(self):
        no_fp = pooled("nofp", {"bookSourceUrl": ""})
        other = pooled("other", source("http://www.other.com",
                                       "http://www.other.com/s?q={{key}}", RULE))
        kept, removed = P._dedup_by_site([no_fp, other], {}, 71, {})
        self.assertEqual(len(kept), 2)
        self.assertEqual(removed, [])

    def test_commit_cleans_existing_duplicate_and_exports_one(self):
        with tempfile.TemporaryDirectory() as d:
            state_path = os.path.join(d, "_state", "pool.json")
            run_d = os.path.join(d, "ci")
            os.makedirs(os.path.dirname(state_path), exist_ok=True)
            os.makedirs(run_d, exist_ok=True)
            good = pooled("cc", CC, domain="www.rulianshi.cc", checked=70,
                          history=[{"round": 70, "status": "PASSED"}])
            bad = pooled("cn", CN, domain="www.rulianshi.cn", fail=1, checked=67,
                         history=[{"round": 68, "status": "FAILED"}])
            other = pooled("ok", source("http://www.ok.com",
                                        "http://www.ok.com/s?q={{key}}", RULE))
            P.dump_json(state_path, {
                "schema": "pool-state-v1", "size": 45, "round": 70,
                "cursor": 0, "scanned_ids": [], "retired": {},
                "pool": [good, bad, other],
            })
            P.dump_json(os.path.join(run_d, "round_plan.json"),
                        {"run_id": "ci", "mode": "fill"})
            P.dump_jsonl(os.path.join(run_d, "matrix.jsonl"),
                         [passed_row("cc"), passed_row("ok")])
            P.dump_jsonl(os.path.join(run_d, "targets.jsonl"), [])
            with mock.patch.object(P, "STATE_PATH", state_path), \
                 mock.patch.object(P, "runs_root", return_value=d), \
                 mock.patch.object(P, "run_dir", return_value=run_d):
                P.commit("ci", P.FAIL_LIMIT, P.BLOCKED_LIMIT)
            st = P.load_json(state_path)
            self.assertEqual({p["source_id"] for p in st["pool"]}, {"cc", "ok"})
            self.assertIn("cn", st["retired"])
            self.assertTrue(st["retired"]["cn"]["reason"].startswith("same_site:"))
            exported = P.load_json(os.path.join(run_d, "bookSources.json"))
            self.assertEqual(len(exported), 2)
            self.assertNotIn("http://www.rulianshi.cn",
                             [s.get("bookSourceUrl") for s in exported])


if __name__ == "__main__":
    unittest.main()
