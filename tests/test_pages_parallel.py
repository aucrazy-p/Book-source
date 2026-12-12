# -*- coding: utf-8 -*-
"""分页源并发采集单测（2026-12-11：日更前 5 页，串行改并行）。

覆盖：
- 结果按页号顺序输出（并发返回乱序也不影响最终顺序）
- 跨页去重：同一 URL 先出现者胜（页号小的优先）
- 失败页跳过，其余页照常保留
- workers=1 与 workers=N 输出完全一致（退化路径等价）
- 空页、非数组页不炸

运行：python -m unittest tests.test_pages_parallel -v
"""
import json
import os
import sys
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import collect_yiove as cyv


def src(name, url):
    return {"bookSourceName": name, "bookSourceUrl": url,
            "searchUrl": url.rstrip("/") + "/s?q={{key}}",
            "lastUpdateTime": int(time.time() * 1000)}


class TestParallelFetch(unittest.TestCase):
    def test_order_is_by_page_not_by_completion(self):
        """故意让第 1 页最慢返回，结果仍须按页号排序。"""
        def fake_get(url, **kw):
            page = int(url.rsplit("/", 1)[-1].split("-")[0])
            time.sleep((6 - page) * 0.01)  # 页号越小越慢
            return [src("p%d" % page, "https://p%d.com" % page)], {"http": 200}

        with mock.patch.object(cyv, "get_json", side_effect=fake_get):
            rows, meta = cyv.fetch_recent_pages(pages=5, workers=5)
        self.assertEqual([s["bookSourceName"] for s in rows], ["p1", "p2", "p3", "p4", "p5"])
        self.assertEqual(meta["fetched"], 5)
        self.assertEqual(meta["count"], 5)

    def test_cross_page_dedup_keeps_first_page(self):
        """同一 bookSourceUrl 出现在多页，只保留页号最小的那份。"""
        def fake_get(url, **kw):
            page = int(url.rsplit("/", 1)[-1].split("-")[0])
            if page == 1:
                return [src("first", "https://dup.com"), src("p1only", "https://p1.com")], {"http": 200}
            if page == 2:
                return [src("second", "https://dup.com"), src("p2only", "https://p2.com")], {"http": 200}
            return [], {"http": 200}

        with mock.patch.object(cyv, "get_json", side_effect=fake_get):
            rows, _ = cyv.fetch_recent_pages(pages=3, workers=3)
        names = [s["bookSourceName"] for s in rows]
        self.assertEqual(names, ["first", "p1only", "p2only"])
        self.assertNotIn("second", names)

    def test_failed_page_skipped_others_kept(self):
        def fake_get(url, **kw):
            page = int(url.rsplit("/", 1)[-1].split("-")[0])
            if page in (2, 4):
                return None, {"error": "TimeoutError"}
            return [src("p%d" % page, "https://p%d.com" % page)], {"http": 200}

        with mock.patch.object(cyv, "get_json", side_effect=fake_get):
            rows, meta = cyv.fetch_recent_pages(pages=5, workers=5)
        self.assertEqual([s["bookSourceName"] for s in rows], ["p1", "p3", "p5"])
        self.assertEqual(meta["failed_pages"], 2)
        self.assertEqual({e["page"] for e in meta["errors"]}, {2, 4})

    def test_serial_and_parallel_equivalent(self):
        """workers=1 与 workers=5 结果必须完全一致（含去重与顺序）。"""
        def fake_get(url, **kw):
            page = int(url.rsplit("/", 1)[-1].split("-")[0])
            return [src("p%d-a" % page, "https://a%d.com" % page),
                    src("shared", "https://shared.com"),
                    src("p%d-b" % page, "https://b%d.com" % page)], {"http": 200}

        with mock.patch.object(cyv, "get_json", side_effect=fake_get):
            serial, _ = cyv.fetch_recent_pages(pages=4, workers=1)
            parallel, _ = cyv.fetch_recent_pages(pages=4, workers=5)
        self.assertEqual([s["bookSourceName"] for s in serial],
                         [s["bookSourceName"] for s in parallel])
        self.assertEqual(len(serial), 1 + 4 * 2)  # shared 只留一份

    def test_empty_page_and_non_dict_ignored(self):
        def fake_get(url, **kw):
            page = int(url.rsplit("/", 1)[-1].split("-")[0])
            if page == 1:
                return [], {"http": 200}
            if page == 2:
                return ["not-a-dict", src("ok", "https://ok.com")], {"http": 200}
            return [src("", "")], {"http": 200}  # 无 URL 丢弃

        with mock.patch.object(cyv, "get_json", side_effect=fake_get):
            rows, meta = cyv.fetch_recent_pages(pages=3, workers=3)
        self.assertEqual([s["bookSourceName"] for s in rows], ["ok"])
        self.assertEqual(meta["failed_pages"], 0)


class TestWorkflowDailyRefresh(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        p = os.path.join(ROOT, ".github", "workflows", "daily.yml")
        cls.text = open(p, encoding="utf-8").read()

    def test_pages_disabled(self):
        """pages 已停用（2026-12-12）：命令传 --pages-recent 0，日级缓存 key 不得回潮。"""
        self.assertIn("--pages-recent 0", self.text)
        self.assertNotIn("pages-recent-$(date -u +%Y-%m-%d)-v1", self.text)

    def test_premium_cache_key_removed(self):
        """premium 已停用（2026-12-12），缓存 key 不得存在于 workflow。"""
        self.assertNotIn("premium-df898047-f6f3-4437-93c6-147edc8559b3-v1", self.text)


if __name__ == "__main__":
    unittest.main()
