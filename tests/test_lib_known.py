# -*- coding: utf-8 -*-
"""跨轮去重共享判定测试（候选池方案 §4.3）。

三处（采集算缺口 / normalize 入池 / plan 探测过滤）必须共用同一套判定：
scanned_ids ∪ pool[].source_id ∪ retired.keys() + source_id/content_hash 双键。

运行：python -m unittest tests.test_lib_known -v
"""
import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import lib  # noqa: E402


class TestLoadKnown(unittest.TestCase):
    def _state(self, scanned, pool, retired):
        return {"scanned_ids": scanned, "pool": pool, "retired": retired}

    def test_merges_three_sources(self):
        st = self._state(
            ["sid1", "sid2"],
            [{"source_id": "sid3", "content_hash": "h3"},
             {"source_id": "sid1", "content_hash": "h1"}],
            {"sid4": "x", "sid5": "y"},
        )
        ids, hashes = lib.load_known(st)
        self.assertTrue({"sid1", "sid2", "sid3", "sid4", "sid5"} <= ids)
        self.assertTrue({"h1", "h3"} <= hashes)

    def test_retired_as_list(self):
        st = self._state([], [], ["sidA", "sidB"])
        ids, _ = lib.load_known(st)
        self.assertIn("sidA", ids)
        self.assertIn("sidB", ids)

    def test_missing_or_corrupt_returns_empty(self):
        self.assertEqual(lib.load_known(None), (set(), set()))
        self.assertEqual(lib.load_known({}), (set(), set()))

    def test_from_file_missing(self):
        ids, hashes = lib.load_known_from_file("/nonexistent/pool.json")
        self.assertEqual((ids, hashes), (set(), set()))

    def test_from_file_valid(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "pool.json")
            with open(p, "w", encoding="utf-8") as f:
                json.dump(self._state(["sidX"], [], {}), f)
            ids, _ = lib.load_known_from_file(p)
            self.assertIn("sidX", ids)


class TestIsKnown(unittest.TestCase):
    def setUp(self):
        self.known = ({"sid1", "sid2"}, {"h1"})

    def test_by_source_id(self):
        self.assertTrue(lib.is_known_source({"source_id": "sid1", "content_hash": "z"}, self.known))

    def test_by_content_hash(self):
        self.assertTrue(lib.is_known_source({"source_id": "z", "content_hash": "h1"}, self.known))

    def test_fresh_passes(self):
        self.assertFalse(lib.is_known_source({"source_id": "fresh", "content_hash": "fresh"}, self.known))

    def test_empty_known_passes(self):
        self.assertFalse(lib.is_known_source({"source_id": "a"}, (set(), set())))



class TestComputeNeed(unittest.TestCase):
    def test_pool_enough_no_collect(self):
        with tempfile.TemporaryDirectory() as d:
            sp = os.path.join(d, "pool.json")
            cp = os.path.join(d, "candidate_pool.jsonl")
            with open(sp, "w", encoding="utf-8") as f:
                json.dump({"scanned_ids": [], "pool": [], "retired": {}}, f)
            with open(cp, "w", encoding="utf-8") as f:
                for i in range(50):
                    f.write(json.dumps({"source_id": "s%d" % i,
                                        "content_hash": "h%d" % i,
                                        "risk_level": "clean",
                                        "source": {"searchUrl": "/s?q={key}"}}) + "\n")
            self.assertEqual(lib.compute_need(sp, cp, target=100, trigger=50), 0)

    def test_pool_empty_collect_100(self):
        with tempfile.TemporaryDirectory() as d:
            sp = os.path.join(d, "pool.json")
            cp = os.path.join(d, "candidate_pool.jsonl")
            with open(sp, "w", encoding="utf-8") as f:
                json.dump({"scanned_ids": [], "pool": [], "retired": {}}, f)
            # 空池文件
            with open(cp, "w", encoding="utf-8") as f:
                pass
            self.assertEqual(lib.compute_need(sp, cp, target=100, trigger=50), 100)

    def test_partial_pool_collect_gap(self):
        with tempfile.TemporaryDirectory() as d:
            sp = os.path.join(d, "pool.json")
            cp = os.path.join(d, "candidate_pool.jsonl")
            with open(sp, "w", encoding="utf-8") as f:
                json.dump({"scanned_ids": [], "pool": [], "retired": {}}, f)
            with open(cp, "w", encoding="utf-8") as f:
                for i in range(20):
                    f.write(json.dumps({"source_id": "s%d" % i,
                                        "content_hash": "h%d" % i,
                                        "risk_level": "clean",
                                        "source": {"searchUrl": "/s?q={key}"}}) + "\n")
            self.assertEqual(lib.compute_need(sp, cp, target=100, trigger=50), 80)

    def test_known_in_pool_not_counted(self):
        with tempfile.TemporaryDirectory() as d:
            sp = os.path.join(d, "pool.json")
            cp = os.path.join(d, "candidate_pool.jsonl")
            with open(sp, "w", encoding="utf-8") as f:
                json.dump({"scanned_ids": ["s0", "s1"], "pool": [], "retired": {}}, f)
            with open(cp, "w", encoding="utf-8") as f:
                for i in range(20):
                    f.write(json.dumps({"source_id": "s%d" % i,
                                        "content_hash": "h%d" % i,
                                        "risk_level": "clean",
                                        "source": {"searchUrl": "/s?q={key}"}}) + "\n")
            # 20 条里 2 条已扫 → 可用 18 → need=82
            self.assertEqual(lib.compute_need(sp, cp, target=100, trigger=50), 82)


    def test_quarantine_not_counted(self):
        with tempfile.TemporaryDirectory() as d:
            sp = os.path.join(d, "pool.json")
            cp = os.path.join(d, "candidate_pool.jsonl")
            with open(sp, "w", encoding="utf-8") as f:
                json.dump({"scanned_ids": [], "pool": [], "retired": {}}, f)
            with open(cp, "w", encoding="utf-8") as f:
                for i in range(50):
                    f.write(json.dumps({"source_id": "s%d" % i,
                                        "content_hash": "h%d" % i,
                                        "risk_level": "quarantine"}) + "\n")
            # 50 条全是 quarantine → 可用 0 → need=100
            self.assertEqual(lib.compute_need(sp, cp, target=100, trigger=50), 100)

    def test_missing_files_mean_empty_pool(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(lib.compute_need(
                os.path.join(d, "no-state.json"),
                os.path.join(d, "no-pool.jsonl"), target=100, trigger=50), 100)


class TestNeedDefaults(unittest.TestCase):
    """2026-12-31 水位 150/90：与预筛出队量（约 82 条/轮）对齐。"""

    def _write_pool(self, d, n):
        sp = os.path.join(d, "pool.json")
        cp = os.path.join(d, "candidate_pool.jsonl")
        with open(sp, "w", encoding="utf-8") as f:
            json.dump({"scanned_ids": [], "pool": [], "retired": {}}, f)
        with open(cp, "w", encoding="utf-8") as f:
            for i in range(n):
                f.write(json.dumps({"source_id": "s%d" % i,
                                    "content_hash": "h%d" % i,
                                    "risk_level": "clean",
                                    "source": {"searchUrl": "/s?q={key}"}}) + "\n")
        return sp, cp

    def test_defaults_are_150_90(self):
        with tempfile.TemporaryDirectory() as d:
            sp, cp = self._write_pool(d, 90)
            self.assertEqual(lib.compute_need(sp, cp), 0)
        with tempfile.TemporaryDirectory() as d:
            sp, cp = self._write_pool(d, 89)
            self.assertEqual(lib.compute_need(sp, cp), 61)
        with tempfile.TemporaryDirectory() as d:
            sp, cp = self._write_pool(d, 0)
            self.assertEqual(lib.compute_need(sp, cp), 150)

    def test_collect_cli_defaults_match_lib(self):
        """collect_yckceo.py need 的 CLI 默认参数与 lib 水位一致。"""
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        src = open(os.path.join(root, "scripts", "collect_yckceo.py"),
                   encoding="utf-8").read()
        self.assertIn('_arg("--target", 150)', src)
        self.assertIn('_arg("--trigger", 90)', src)



class TestProbeable(unittest.TestCase):
    def test_clean_with_searchurl(self):
        rec = {"risk_level": "clean", "source": {"searchUrl": "/s?q={key}"}}
        self.assertTrue(lib.probeable(rec))

    def test_clean_without_searchurl_not_probeable(self):
        rec = {"risk_level": "clean", "source": {}}
        self.assertFalse(lib.probeable(rec))

    def test_quarantine_not_probeable(self):
        rec = {"risk_level": "quarantine", "source": {"searchUrl": "/s"}}
        self.assertFalse(lib.probeable(rec))

    def test_missing_risk_level_not_probeable(self):
        self.assertFalse(lib.probeable({"source": {"searchUrl": "/s"}}))

    def test_compute_need_uses_probeable(self):
        """无 searchUrl 的 clean 条目不算可用（与 plan 口径一致）。"""
        import json as _json, os as _os, tempfile as _tf
        with _tf.TemporaryDirectory() as d:
            sp = _os.path.join(d, "pool.json")
            cp = _os.path.join(d, "candidate_pool.jsonl")
            with open(sp, "w", encoding="utf-8") as f:
                _json.dump({"scanned_ids": [], "pool": [], "retired": {}}, f)
            with open(cp, "w", encoding="utf-8") as f:
                for i in range(50):
                    f.write(_json.dumps({"source_id": "s%d" % i,
                                        "content_hash": "h%d" % i,
                                        "risk_level": "clean",
                                        "source": {}}) + "\n")
            # 50 条都无 searchUrl → plan 探不了 → need=100
            self.assertEqual(lib.compute_need(sp, cp, target=100, trigger=50), 100)


if __name__ == "__main__":
    unittest.main()
