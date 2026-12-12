# -*- coding: utf-8 -*-
"""20 页分页源采集 + >10 个月剔除 单测（TDD：先红后绿）。

覆盖：
- recent_page_filter：≤10月保留 / >10月剔除 / 无时间戳剔除 / 脏值剔除 / 边界
- fetch_recent_pages：1..20 页 URL 拼接、单页失败跳过、标记 upstream
- merge_pages_pool：前置并入、去重、_is_valid 标记
- premium_filter 阈值收紧到 10 个月
- workflow：pages 周级缓存 key + --pages-recent 20 参数

运行：python -m unittest tests.test_recent_pages -v
"""
import json
import os
import sys
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import collect_yiove as cyv

DAY = 24 * 3600 * 1000


def src(name, url, lut=None):
    s = {"bookSourceName": name, "bookSourceUrl": url,
         "searchUrl": url.rstrip("/") + "/s?q={{key}}"}
    if lut is not None:
        s["lastUpdateTime"] = lut
    return s


class TestRecentPageFilter(unittest.TestCase):
    """10 个月（300 天）新鲜度过滤。"""

    def test_keeps_recent_and_drops_old(self):
        now = int(time.time() * 1000)
        rows = [src("fresh", "https://a.com", now - 100 * DAY),
                src("old", "https://b.com", now - 400 * DAY)]
        kept, meta = cyv.recent_page_filter(rows)
        self.assertEqual([s["bookSourceName"] for s in kept], ["fresh"])
        self.assertEqual(meta["dropped_stale"], 1)

    def test_boundary_300_days(self):
        now = int(time.time() * 1000)
        rows = [src("edge_in", "https://c.com", now - 299 * DAY),
                src("edge_out", "https://d.com", now - 301 * DAY)]
        kept, meta = cyv.recent_page_filter(rows)
        self.assertEqual([s["bookSourceName"] for s in kept], ["edge_in"])
        self.assertEqual(meta["dropped_stale"], 1)

    def test_drops_no_timestamp_and_dirty(self):
        rows = [src("no_time", "https://e.com"),
                src("dirty", "https://f.com", "abc"),
                src("future", "https://g.com", 4102444800001)]
        kept, meta = cyv.recent_page_filter(rows)
        self.assertEqual(kept, [])
        self.assertEqual(meta["dropped_no_time"], 3)

    def test_empty_input(self):
        kept, meta = cyv.recent_page_filter([])
        self.assertEqual(kept, [])
        self.assertEqual(meta["before"], 0)


class TestFetchRecentPages(unittest.TestCase):
    """分页采集 URL 拼接与降级（2026-12-11 改并行，仍须保序）。"""

    def test_urls_are_1_to_20_and_tagged(self):
        calls = []

        def fake_get(url, **kw):
            calls.append(url)
            page = int(url.rsplit("/", 1)[-1].split("-")[0])
            return [src("p%d" % page, "https://p%d.com" % page, int(time.time() * 1000))], {"http": 200}

        with mock.patch.object(cyv, "get_json", side_effect=fake_get):
            rows, meta = cyv.fetch_recent_pages(pages=20)
        expected = [cyv.PAGE_IMPORT + "/%d-50" % p for p in range(1, 21)]
        # 并发拉取，调用到达顺序不保证；URL 集合必须完整
        self.assertEqual(sorted(calls), sorted(expected))
        # 结果必须按页号顺序，保证候选池内顺序可复现
        self.assertEqual([s["bookSourceName"] for s in rows], ["p%d" % p for p in range(1, 21)])
        self.assertTrue(all(s.get("_upstream") == "yiove:pages" for s in rows))
        self.assertTrue(all(s.get("_is_valid") is True for s in rows))
        self.assertEqual(meta["workers"], 5)

    def test_single_page_failure_skipped(self):
        def fake_get(url, **kw):
            if url.endswith("/3-50"):
                return None, {"error": "HTTP 403"}
            p = int(url.rsplit("/", 1)[-1].split("-")[0])
            return [src("p%d" % p, "https://p%d.com" % p)], {"http": 200}

        with mock.patch.object(cyv, "get_json", side_effect=fake_get):
            rows, meta = cyv.fetch_recent_pages(pages=5)
        self.assertEqual(len(rows), 4)
        self.assertEqual(meta["failed_pages"], 1)
        self.assertEqual([s["bookSourceName"] for s in rows], ["p1", "p2", "p4", "p5"])


class TestMergePages(unittest.TestCase):
    """pages 源前置并入常规候选。"""

    def test_pages_first_dedup_and_tag(self):
        # 用完全相同的 URL 构造重复（source_id 按规范化 URL 计算）
        regular = [src("regular", "https://r.com")]
        pages = [src("page", "https://p.com"), src("dup", "https://r.com")]
        out, meta = cyv.merge_pages_pool(regular, pages)
        self.assertEqual(out[0]["bookSourceName"], "page")
        self.assertEqual(len(out), 2)
        self.assertEqual(meta["overlap"], 1)
        self.assertTrue(all(s.get("_upstream") == "yiove:pages" for s in out[:1]))


class TestPremiumStaleThreshold(unittest.TestCase):
    """premium 大合集同样剔除 >10 个月。"""

    def test_premium_drops_11_month_source(self):
        now = int(time.time() * 1000)
        rows = [src("fresh", "https://x.com", lut=now - 100 * DAY),
                src("stale", "https://y.com", lut=now - 330 * DAY)]
        kept, meta = cyv.premium_filter(rows)
        names = [s["bookSourceName"] for s in kept]
        self.assertIn("fresh", names)
        self.assertNotIn("stale", names)
        self.assertGreaterEqual(meta["dropped_stale"], 1)


class TestPagesSafetyChain(unittest.TestCase):
    """分页源必经 premium_filter（成人/结构），不能只过新鲜度。"""

    def test_adult_page_source_blocked_in_collect(self):
        import tempfile
        from unittest import mock
        import collect_yiove as cyv

        adult = src("辣文小说", "https://adult-example.com", int(time.time() * 1000))
        fresh = src("正常小说", "https://fresh-example.com", int(time.time() * 1000))
        with tempfile.TemporaryDirectory() as td:
            def fake_run_dir(run_id):
                return td
            with mock.patch.object(cyv, "run_dir", side_effect=fake_run_dir), \
                 mock.patch.object(cyv, "get_json", return_value=(None, {"error": "skip"})), \
                 mock.patch.object(cyv, "fetch_recent_pages", return_value=([adult, fresh], {"count": 2})), \
                 mock.patch.object(cyv, "load_seed", return_value=([], {"error": "skip"})):
                cyv.collect("t", 0, 0, 0, premium=False, pages_recent=1)
            with open(os.path.join(td, "sources_snapshot.json"), encoding="utf-8") as f:
                snap = json.load(f)
        names = [s.get("bookSourceName") for s in snap["sources"]]
        self.assertIn("正常小说", names)
        self.assertNotIn("辣文小说", names, "成人源必须被 premium_filter 挡在候选池外")


class TestWorkflowWiring(unittest.TestCase):
    """workflow 参数与缓存 key。"""

    @classmethod
    def setUpClass(cls):
        p = os.path.join(ROOT, ".github", "workflows", "daily.yml")
        cls.text = open(p, encoding="utf-8").read()

    def test_collect_flags_after_disable(self):
        """2026-12-12 用户停用 premium 与 pages：两个参数都必须为关闭态。"""
        self.assertIn("--pages-recent 0", self.text)
        self.assertIn("--collections 0", self.text)
        for line in self.text.splitlines():
            if line.strip().startswith("run: python3 scripts/collect_yiove.py"):
                self.assertNotIn("--premium", line)

    def test_pages_cache_removed(self):
        """pages 停用后缓存步骤一并删除：既无 key 也无缓存路径。"""
        self.assertNotIn("pages-recent-", self.text)
        self.assertNotIn("runs/ci/pages_pool.jsonl", self.text)


if __name__ == "__main__":
    unittest.main()
