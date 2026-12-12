# -*- coding: utf-8 -*-
"""候选池入池测试（spec §4.1 / §4.2 / §4.3 / §6）。

规则：
- 入池点唯一在 02_normalize：读旧池 + 只入 yck 源 + 共享去重 + 写回池
- baseline（yckceo:baseline）/ seed（other）不入池
- 已 scanned/pool/retired 的源不入池
- 旧池里的可用候选跨轮保留

运行：python -m unittest tests.test_candidate_pool -v
"""
import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import importlib.util  # noqa: E402

import lib  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "normalize_mod", os.path.join(ROOT, "scripts", "02_normalize.py"))
N = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(N)


def src(name, url, upstream, tier=None):
    s = {"bookSourceName": name, "bookSourceUrl": url,
         "searchUrl": "/s?q={key}", "ruleSearch": {"bookList": url},
         "_upstream": upstream}
    if tier:
        s["_tier"] = tier
    return s


def write_jsonl(path, rows):
    with open(path, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def read_jsonl(path):
    with open(path, "r", encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]


class TestCandidatePool(unittest.TestCase):
    def test_only_yck_sources_enter_pool(self):
        with tempfile.TemporaryDirectory() as d:
            snapshot = os.path.join(d, "snapshot.json")
            pool_path = os.path.join(d, "candidate_pool.jsonl")
            state_path = os.path.join(d, "pool.json")
            raw = [
                src("yck", "http://yck.com", "yckceo:fill:1", "backlog"),
                src("base", "http://base.com", "yckceo:baseline:1", "baseline"),
                src("seed", "http://seed.com", "seed:local", "other"),
            ]
            with open(snapshot, "w", encoding="utf-8") as f:
                json.dump({"sources": raw}, f)
            with open(state_path, "w", encoding="utf-8") as f:
                json.dump({"scanned_ids": [], "pool": [], "retired": {}}, f)

            N.normalize(snapshot, "ci", pool_path=pool_path, state_path=state_path)
            pool = read_jsonl(pool_path)
            urls = [r["bookSourceUrl"] for r in pool]
            self.assertIn("http://yck.com", urls)
            self.assertNotIn("http://base.com", urls)
            self.assertNotIn("http://seed.com", urls)

    def test_scanned_source_not_enter_pool(self):
        with tempfile.TemporaryDirectory() as d:
            snapshot = os.path.join(d, "snapshot.json")
            pool_path = os.path.join(d, "candidate_pool.jsonl")
            state_path = os.path.join(d, "pool.json")
            sid = lib.source_id("http://scanned.com")
            with open(snapshot, "w", encoding="utf-8") as f:
                json.dump({"sources": [
                    src("scanned", "http://scanned.com", "yckceo:fill:1", "backlog"),
                    src("fresh", "http://fresh.com", "yckceo:fill:1", "backlog"),
                ]}, f)
            with open(state_path, "w", encoding="utf-8") as f:
                json.dump({"scanned_ids": [sid], "pool": [], "retired": {}}, f)

            N.normalize(snapshot, "ci", pool_path=pool_path, state_path=state_path)
            urls = [r["bookSourceUrl"] for r in read_jsonl(pool_path)]
            self.assertNotIn("http://scanned.com", urls)
            self.assertIn("http://fresh.com", urls)

    def test_old_pool_candidates_persist(self):
        """旧池里未探的候选必须保留，不被本轮覆盖。"""
        with tempfile.TemporaryDirectory() as d:
            snapshot = os.path.join(d, "snapshot.json")
            pool_path = os.path.join(d, "candidate_pool.jsonl")
            state_path = os.path.join(d, "pool.json")
            old = src("old", "http://old-pool.com", "yckceo:fill:0", "backlog")
            old_rec = {
                "source_id": lib.source_id(old["bookSourceUrl"]),
                "content_hash": lib.content_hash(old),
                "bookSourceUrl": old["bookSourceUrl"],
                "bookSourceName": old["bookSourceName"],
                "domain": "old-pool.com", "tier": "backlog",
                "risk_level": "clean", "findings": [], "source": old,
            }
            write_jsonl(pool_path, [old_rec])
            with open(snapshot, "w", encoding="utf-8") as f:
                json.dump({"sources": [
                    src("new", "http://new.com", "yckceo:fill:1", "backlog")]}, f)
            with open(state_path, "w", encoding="utf-8") as f:
                json.dump({"scanned_ids": [], "pool": [], "retired": {}}, f)

            N.normalize(snapshot, "ci", pool_path=pool_path, state_path=state_path)
            urls = [r["bookSourceUrl"] for r in read_jsonl(pool_path)]
            self.assertIn("http://old-pool.com", urls)
            self.assertIn("http://new.com", urls)

    def test_old_pool_scanned_is_dropped(self):
        """旧池里已被探过的条目要清掉（出队保险）。"""
        with tempfile.TemporaryDirectory() as d:
            snapshot = os.path.join(d, "snapshot.json")
            pool_path = os.path.join(d, "candidate_pool.jsonl")
            state_path = os.path.join(d, "pool.json")
            old = src("old", "http://gone.com", "yckceo:fill:0", "backlog")
            old_rec = {
                "source_id": lib.source_id(old["bookSourceUrl"]),
                "content_hash": lib.content_hash(old),
                "bookSourceUrl": old["bookSourceUrl"],
                "bookSourceName": old["bookSourceName"],
                "domain": "gone.com", "tier": "backlog",
                "risk_level": "clean", "findings": [], "source": old,
            }
            write_jsonl(pool_path, [old_rec])
            with open(snapshot, "w", encoding="utf-8") as f:
                json.dump({"sources": []}, f)
            with open(state_path, "w", encoding="utf-8") as f:
                json.dump({"scanned_ids": [old_rec["source_id"]], "pool": [], "retired": {}}, f)

            N.normalize(snapshot, "ci", pool_path=pool_path, state_path=state_path)
            self.assertEqual(read_jsonl(pool_path), [])

    def test_new_source_duplicate_of_pool_not_double_added(self):
        with tempfile.TemporaryDirectory() as d:
            snapshot = os.path.join(d, "snapshot.json")
            pool_path = os.path.join(d, "candidate_pool.jsonl")
            state_path = os.path.join(d, "pool.json")
            old = src("dup", "http://dup.com", "yckceo:fill:0", "backlog")
            old_rec = {
                "source_id": lib.source_id(old["bookSourceUrl"]),
                "content_hash": lib.content_hash(old),
                "bookSourceUrl": old["bookSourceUrl"],
                "bookSourceName": old["bookSourceName"],
                "domain": "dup.com", "tier": "backlog",
                "risk_level": "clean", "findings": [], "source": old,
            }
            write_jsonl(pool_path, [old_rec])
            with open(snapshot, "w", encoding="utf-8") as f:
                json.dump({"sources": [src("dup2", "http://dup.com", "yckceo:fill:1", "backlog")]}, f)
            with open(state_path, "w", encoding="utf-8") as f:
                json.dump({"scanned_ids": [], "pool": [], "retired": {}}, f)

            N.normalize(snapshot, "ci", pool_path=pool_path, state_path=state_path)
            self.assertEqual(len(read_jsonl(pool_path)), 1)

    def test_candidates_jsonl_contains_pool(self):
        """plan 读的 candidates.jsonl 必须包含池内全部候选（含跨轮旧条目）。"""
        with tempfile.TemporaryDirectory() as d:
            snapshot = os.path.join(d, "snapshot.json")
            pool_path = os.path.join(d, "candidate_pool.jsonl")
            state_path = os.path.join(d, "pool.json")
            old = src("old", "http://pool-old.com", "yckceo:fill:0", "backlog")
            old_rec = {
                "source_id": lib.source_id(old["bookSourceUrl"]),
                "content_hash": lib.content_hash(old),
                "bookSourceUrl": old["bookSourceUrl"],
                "bookSourceName": old["bookSourceName"],
                "domain": "pool-old.com", "tier": "backlog",
                "risk_level": "clean", "findings": [], "source": old,
            }
            write_jsonl(pool_path, [old_rec])
            with open(snapshot, "w", encoding="utf-8") as f:
                json.dump({"sources": [src("new", "http://pool-new.com", "yckceo:fill:1", "backlog")]}, f)
            with open(state_path, "w", encoding="utf-8") as f:
                json.dump({"scanned_ids": [], "pool": [], "retired": {}}, f)

            run_dir_out = N.normalize(snapshot, "ci", pool_path=pool_path, state_path=state_path)
            cands = run_dir_out  # normalize 返回 final，即写入 candidates.jsonl 的内容
            urls = [r["bookSourceUrl"] for r in cands]
            self.assertIn("http://pool-old.com", urls)
            self.assertIn("http://pool-new.com", urls)



class TestPoolCorruptLine(unittest.TestCase):
    def test_one_bad_line_does_not_drop_good_candidates(self):
        """单行坏 JSON 只跳过该行，不能清空整池（Critical 评审项）。"""
        with tempfile.TemporaryDirectory() as d:
            snapshot = os.path.join(d, "snapshot.json")
            pool_path = os.path.join(d, "candidate_pool.jsonl")
            state_path = os.path.join(d, "pool.json")
            old = src("good", "http://good-old.com", "yckceo:fill:0", "backlog")
            old_rec = {
                "source_id": lib.source_id(old["bookSourceUrl"]),
                "content_hash": lib.content_hash(old),
                "bookSourceUrl": old["bookSourceUrl"],
                "bookSourceName": old["bookSourceName"],
                "domain": "good-old.com", "tier": "backlog",
                "risk_level": "clean", "findings": [], "source": old,
            }
            with open(pool_path, "w", encoding="utf-8") as f:
                f.write("BAD JSON LINE\n")
                f.write(json.dumps(old_rec, ensure_ascii=False) + "\n")
                f.write("ANOTHER BAD\n")
            with open(snapshot, "w", encoding="utf-8") as f:
                json.dump({"sources": []}, f)
            with open(state_path, "w", encoding="utf-8") as f:
                json.dump({"scanned_ids": [], "pool": [], "retired": {}}, f)

            N.normalize(snapshot, "ci", pool_path=pool_path, state_path=state_path)
            urls = [r["bookSourceUrl"] for r in read_jsonl(pool_path)]
            self.assertEqual(urls, ["http://good-old.com"])


if __name__ == "__main__":
    unittest.main()
