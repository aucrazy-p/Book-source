# -*- coding: utf-8 -*-
"""候选池出队测试（spec §5.1）：探测选定的 50 条从候选池删除。

出队与 scanned_ids 同步；probe 失败也出队（既有行为，spec 已记录）。

运行：python -m unittest tests.test_pool_evict -v
"""
import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import importlib.util  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "pool_mod", os.path.join(ROOT, "scripts", "06_pool.py"))
P = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(P)


def rec(sid):
    return {"source_id": sid, "content_hash": "h" + sid,
            "bookSourceUrl": "http://%s.com" % sid,
            "bookSourceName": sid, "domain": "%s.com" % sid,
            "tier": "backlog", "risk_level": "clean", "findings": [],
            "source": {"bookSourceUrl": "http://%s.com" % sid,
                       "searchUrl": "/s?q={key}",
                       "bookSourceName": sid}}


class TestEvict(unittest.TestCase):
    def test_evict_selected_ids(self):
        with tempfile.TemporaryDirectory() as d:
            pool_path = os.path.join(d, "candidate_pool.jsonl")
            rows = [rec("s1"), rec("s2"), rec("s3")]
            with open(pool_path, "w", encoding="utf-8") as f:
                for r in rows:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
            left = P.evict_from_candidate_pool(pool_path, {"s1", "s2"})
            self.assertEqual([r["source_id"] for r in left], ["s3"])
            with open(pool_path, "r", encoding="utf-8") as f:
                on_disk = [json.loads(l) for l in f if l.strip()]
            self.assertEqual([r["source_id"] for r in on_disk], ["s3"])

    def test_evict_all(self):
        with tempfile.TemporaryDirectory() as d:
            pool_path = os.path.join(d, "candidate_pool.jsonl")
            with open(pool_path, "w", encoding="utf-8") as f:
                f.write(json.dumps(rec("s1"), ensure_ascii=False) + "\n")
            left = P.evict_from_candidate_pool(pool_path, {"s1"})
            self.assertEqual(left, [])
            self.assertEqual(os.path.getsize(pool_path), 0)

    def test_missing_pool_no_error(self):
        with tempfile.TemporaryDirectory() as d:
            left = P.evict_from_candidate_pool(os.path.join(d, "none.jsonl"), {"s1"})
            self.assertEqual(left, [])

    def test_corrupt_lines_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            pool_path = os.path.join(d, "candidate_pool.jsonl")
            with open(pool_path, "w", encoding="utf-8") as f:
                f.write("not json\n")
                f.write(json.dumps(rec("s1"), ensure_ascii=False) + "\n")
            left = P.evict_from_candidate_pool(pool_path, {"s1"})
            self.assertEqual(left, [])


if __name__ == "__main__":
    unittest.main()
