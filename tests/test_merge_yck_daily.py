# -*- coding: utf-8 -*-
"""merge_yck_daily：把 daily 采集的两层 yck 批次并入候选源。

用户 2026-12-12 定：每周新合集（fresh）排最前，库存批（backlog）次之，
老的静态基线（baseline）最后。tier 标记透传到 06_pool 做排序。

运行：python -m unittest tests.test_merge_yck_daily -v
"""
import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import collect_yiove as cy


def src(url, name="s", rule="r"):
    return {"bookSourceName": name, "bookSourceUrl": url, "searchUrl": "/s?q={key}",
            "ruleSearch": rule}


class TestMergeYckDaily(unittest.TestCase):
    def _write(self, d, tier, rows):
        p = os.path.join(d, "yck_%s.json" % tier)
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"tier": tier, "sources": rows}, f)
        return p

    def test_merges_both_tiers_with_marker(self):
        with tempfile.TemporaryDirectory() as d:
            self._write(d, "fresh", [src("https://f.com", rule="rf")])
            self._write(d, "backlog", [src("https://b.com", rule="rb")])
            out, meta = cy.merge_yck_daily([], run_dir_path=d, log=lambda *a: None)
        tiers = {s["bookSourceUrl"]: s["_tier"] for s in out}
        self.assertEqual(tiers, {"https://f.com": "fresh", "https://b.com": "backlog"})
        self.assertEqual(meta["added"], 2)
        self.assertEqual(meta["by_tier"], {"fresh": 1, "backlog": 1})

    def test_dedups_against_existing_sources(self):
        with tempfile.TemporaryDirectory() as d:
            self._write(d, "backlog", [src("https://dup.com", rule="rd")])
            out, meta = cy.merge_yck_daily([src("https://dup.com", rule="rd")],
                                           run_dir_path=d, log=lambda *a: None)
        self.assertEqual(len(out), 1)
        self.assertEqual(meta["added"], 0)
        self.assertEqual(meta["overlap"], 1)

    def test_missing_files_are_not_errors(self):
        with tempfile.TemporaryDirectory() as d:
            out, meta = cy.merge_yck_daily([], run_dir_path=d, log=lambda *a: None)
        self.assertEqual(out, [])
        self.assertEqual(meta["added"], 0)
        self.assertNotIn("error", meta)

    def test_corrupt_file_is_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "yck_fresh.json"), "w", encoding="utf-8") as f:
                f.write("{not json")
            out, meta = cy.merge_yck_daily([], run_dir_path=d, log=lambda *a: None)
        self.assertEqual(out, [])
        self.assertEqual(meta["added"], 0)


    def test_duplicate_gets_tier_upgraded(self):
        """重复源不新增，但层级要按更优先者升级（否则 baseline/pages 会吃掉 fresh）。"""
        with tempfile.TemporaryDirectory() as d:
            self._write(d, "fresh", [src("https://dup.com", rule="rd")])
            existing = dict(src("https://dup.com", rule="rd"), _tier="baseline")
            out, meta = cy.merge_yck_daily([existing], run_dir_path=d, log=lambda *a: None)
        self.assertEqual(len(out), 1)
        self.assertEqual(meta["added"], 0)
        self.assertEqual(out[0]["_tier"], "fresh")
        self.assertEqual(meta["upgraded"], 1)

    def test_lower_priority_does_not_downgrade(self):
        with tempfile.TemporaryDirectory() as d:
            self._write(d, "backlog", [src("https://dup.com", rule="rd")])
            existing = dict(src("https://dup.com", rule="rd"), _tier="fresh")
            out, meta = cy.merge_yck_daily([existing], run_dir_path=d, log=lambda *a: None)
        self.assertEqual(out[0]["_tier"], "fresh")
        self.assertEqual(meta["upgraded"], 0)


if __name__ == "__main__":
    unittest.main()
