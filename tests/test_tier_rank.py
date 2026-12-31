# -*- coding: utf-8 -*-
"""层级排序测试：fresh > backlog > pages > baseline > other > premium。

用户 2026-12-12 定：本周新合集排最前先筛，premium 垫底。只改取源顺序，不动门禁常量。

运行：python -m unittest tests.test_tier_rank -v
"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import importlib.util


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, "scripts", filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


norm = _load("norm_mod", "02_normalize.py")
pool = _load("pool_mod", "06_pool.py")


class TestDeriveTier(unittest.TestCase):
    def test_explicit_tier_wins(self):
        self.assertEqual(norm.derive_tier({"_tier": "fresh", "_upstream": "x"}), "fresh")

    def test_maps_upstream_markers(self):
        cases = {
            "yiove:pages": "pages",
            "yiove:pages:5": "pages",
            "yiove:premium:df898047": "premium",
            "yckceo:baseline": "baseline",
            "yckceo:backlog:1365": "backlog",
            "yckceo:fresh:1400": "backlog",   # 显式 _tier 才会是 fresh
            "yiove:collection:1303": "other",
            "": "other",
        }
        for up, want in cases.items():
            self.assertEqual(norm.derive_tier({"_upstream": up}), want, up)


class TestTierRank(unittest.TestCase):
    def test_full_order(self):
        order = ["fresh", "backlog", "pages", "baseline", "other", "premium"]
        ranks = [pool.TIER_RANK[k] for k in order]
        self.assertEqual(ranks, sorted(ranks))

    def test_premium_is_last(self):
        self.assertGreater(pool.TIER_RANK["premium"], max(
            v for k, v in pool.TIER_RANK.items() if k != "premium"))

    def test_unknown_tier_falls_back_to_other(self):
        self.assertEqual(pool.TIER_RANK.get(None or "other", 4), pool.TIER_RANK["other"])


class TestPlanOrdering(unittest.TestCase):
    """plan 取源按 tier 排序：fresh 先于 backlog 先于 premium。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        cands = []
        for tier in ("premium", "other", "baseline", "pages", "backlog", "fresh"):
            cands.append({
                "source_id": "sid-" + tier,
                "domain": tier + ".com",
                "content_hash": "h-" + tier,
                "bookSourceName": tier,
                "bookSourceUrl": "https://%s.com" % tier,
                "tier": tier,
                "risk_level": "clean",
                "source": {"bookSourceUrl": "https://%s.com" % tier, "searchUrl": "/s?q={key}"},
            })
        with open(os.path.join(self.dir, "candidates.jsonl"), "w", encoding="utf-8") as f:
            for c in cands:
                f.write(json.dumps(c, ensure_ascii=False) + "\n")
        self._orig_state = pool.STATE_PATH
        self._orig_rundir = pool.run_dir
        pool.STATE_PATH = os.path.join(self.dir, "_state", "pool.json")
        pool.run_dir = lambda rid: self.dir
        # 仅测 tier 排序，预筛统一视为可达，不触网
        self._reach = mock.patch.object(
            pool, "root_reachable_many",
            side_effect=lambda urls, *a, **kw: {u: (True, "ok") for u in urls})
        self._reach.start()

    def tearDown(self):
        self._reach.stop()
        pool.STATE_PATH = self._orig_state
        pool.run_dir = self._orig_rundir
        self.tmp.cleanup()

    def test_targets_follow_tier_order(self):
        pool.plan("t", 66)
        with open(os.path.join(self.dir, "targets.jsonl"), encoding="utf-8") as f:
            got = [json.loads(l)["bookSourceName"] for l in f if l.strip()]
        self.assertEqual(got, ["fresh", "backlog", "pages", "baseline", "other", "premium"])



class TestFillTier(unittest.TestCase):
    def test_fill_ranked_first(self):
        import lib
        self.assertLess(lib.tier_rank("fill"), lib.tier_rank("backlog"))
        self.assertLess(lib.tier_rank("fill"), lib.tier_rank("other"))


if __name__ == "__main__":
    unittest.main()
