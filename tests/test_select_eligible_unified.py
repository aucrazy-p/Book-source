# -*- coding: utf-8 -*-
"""04_select.eligible 与 06_pool._row_ok 口径统一回归（2026-12-26）。

背景：run 51814775530（北京 12-26）唯一 PASSED「海棠小说网」mismatch_rate=0.25，
被 06_pool 的「≥25% 一票否决」拒之池外，但 04_select 未带该门禁，日志显示
「精选 1、覆盖 24/40」紧接着「新入池 0」，口径漂移易误读。
"""
import importlib.util
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, "scripts", filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sel = _load("select04", "04_select.py")
pool = _load("pool06", "06_pool.py")


def row(status="PASSED", risk="clean", search_ok=True, nom=0, total=4, name="测试源"):
    """构造 matrix 行；nom/total 控制 SEARCH_PARSE:no_title_match 污染率。"""
    steps = {}
    for i in range(nom):
        steps["b%d" % i] = {"stage": "SEARCH_PARSE:no_title_match"}
    for i in range(total - nom):
        steps["ok%d" % i] = {"stage": "SEARCH_OK"}
    return {
        "source_id": "sid_test",
        "domain": "example.com",
        "bookSourceName": name,
        "status": status,
        "risk_level": risk,
        "search_ok": search_ok,
        "steps": steps,
        "attempts": {"b": nom, "o": total - nom},
        "hit_titles": ["书%d" % i for i in range(20)],
        "hit_longtail": 0.5,
        "hit_waist": 0.7,
        "hit_classic": 0.8,
        "hit_hot": 0.8,
        "respond_time_ms": 623,
    }


class TestSelectEligibleUnified(unittest.TestCase):
    def test_eligible_matches_pool_row_ok(self):
        """同一判定真值：任意行上 eligible 与 06_pool._row_ok 结论一致。"""
        rows = [
            row(),
            row(nom=1, total=4),
            row(nom=0, total=4),
            row(status="FAILED"),
            row(risk="suspicious"),
            row(search_ok=False),
        ]
        self.assertEqual([pool._row_ok(r) for r in rows],
                         [bool(sel.eligible([r])) for r in rows])

    def test_mismatch_25_rejected(self):
        """复现 12-26：污染率恰好 25% 的 PASSED clean 源不得入选。"""
        r = row(nom=1, total=4)
        self.assertEqual(pool.mismatch_rate(r), 0.25)
        self.assertEqual(sel.eligible([r]), [])

    def test_mismatch_below_25_accepted(self):
        r = row(nom=1, total=5)
        self.assertLess(pool.mismatch_rate(r), pool.MISMATCH_LIMIT)
        self.assertEqual(len(sel.eligible([r])), 1)

    def test_basic_gates_still_apply(self):
        self.assertEqual(sel.eligible([row(status="FAILED")]), [])
        self.assertEqual(sel.eligible([row(risk="suspicious")]), [])
        self.assertEqual(sel.eligible([row(search_ok=False)]), [])

    def test_select_excludes_high_mismatch_source(self):
        """04_select.select 也不能把高污染源写进 white.json。"""
        bad = row(nom=1, total=4, name="高污染源")
        good = row(nom=0, total=4, name="干净源")
        chosen, _, _ = sel.select([bad, good], total_books=40)
        self.assertEqual(len(chosen), 1)
        self.assertEqual(chosen[0]["bookSourceName"], "干净源")


if __name__ == "__main__":
    unittest.main()
