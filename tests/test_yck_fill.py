# -*- coding: utf-8 -*-
"""fill 模式测试：候选池蓄水 + 缺口采集（spec §4.4 / §6）。

规则：
- need<=0 → 不打任何网络请求，payload 为空
- need>0 → 按「日期新 → 下载量高」取包，跳过 seen.json 已抓包
- 单包不设上限：一个包过滤后超出 need 也全收
- 跨轮去重（scanned/pool/retired）与成人过滤照旧

运行：python -m unittest tests.test_yck_fill -v
"""
import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import collect_yckceo as cy  # noqa: E402
import lib  # noqa: E402


def card(cid, count, dl, m, d=1, title="t"):
    return {"id": cid, "title": title, "count": count, "dl": dl,
            "date_text": "%02d/%02d 00:00" % (m, d), "date": (m, d)}


def source(name, url, adult=False):
    # ruleSearch 用 url 派生，避免 content_hash 把不同源折叠成一条
    s = {"bookSourceName": name, "bookSourceUrl": url,
         "searchUrl": "/s?q={key}", "ruleSearch": {"bookList": url}}
    if adult:
        s["bookSourceName"] = "成人 " + name
    return s


def cards_html(cards):
    """把 card dict 列表拼成可被 parse_cards 识别的列表页 HTML（测试用）。"""
    rows = []
    for c in cards:
        rows.append(
            '<a href="/yuedu/shuyuans/content/id/%s.html">%s</a>'
            '<p class="m-right">%s</p>源数量:%d 下载:%d'
            % (c["id"], c["title"], c["date_text"], c["count"], c["dl"]))
    return "".join(rows)


class TestNeedZero(unittest.TestCase):
    def test_need_zero_no_requests(self):
        calls = []

        def fetch_html(p):
            calls.append(("html", p))
            return "<html></html>"

        def fetch_json(c):
            calls.append(("json", c))
            return []

        with tempfile.TemporaryDirectory() as d:
            payload = cy.collect_fill(need=0, seen_path=os.path.join(d, "seen.json"),
                                      fetch_html=fetch_html, fetch_json=fetch_json,
                                      log=lambda *a: None)
        self.assertEqual(calls, [])
        self.assertEqual(payload["source_count"], 0)
        self.assertEqual(payload["packs"], [])
        self.assertEqual(payload["tier"], "backlog")

    def test_negative_need_also_no_requests(self):
        calls = []
        with tempfile.TemporaryDirectory() as d:
            payload = cy.collect_fill(need=-5, seen_path=os.path.join(d, "seen.json"),
                                      fetch_html=lambda p: calls.append(p),
                                      fetch_json=lambda c: [],
                                      log=lambda *a: None)
        self.assertEqual(calls, [])
        self.assertEqual(payload["source_count"], 0)


class TestFillOrdering(unittest.TestCase):
    def test_newest_and_most_downloaded_first(self):
        cards = [card("901", 100, 10, 3), card("902", 100, 10, 12),
                 card("903", 100, 900, 12)]
        order = cy.sort_cards_for_fill(cards)
        self.assertEqual([c["id"] for c in order], ["903", "902", "901"])

    def test_skip_seen(self):
        cards = [card("101", 10, 5, 12), card("102", 10, 4, 12)]
        seen = {"101"}
        order = cy.sort_cards_for_fill(cards, seen=seen)
        self.assertEqual([c["id"] for c in order], ["102"])


class TestFillAccumulate(unittest.TestCase):
    def test_stops_when_need_met(self):
        """两个包各 3 条，need=4 → 取两个包（累计 6 ≥ 4），不取第三个。"""
        cards = [card("101", 3, 9, 12), card("102", 3, 8, 12), card("103", 3, 7, 12)]
        html = cards_html(cards)
        data = {
            "101": [source("a1", "http://a1.com"), source("a2", "http://a2.com"), source("a3", "http://a3.com")],
            "102": [source("b1", "http://b1.com"), source("b2", "http://b2.com"), source("b3", "http://b3.com")],
            "103": [source("c1", "http://c1.com")],
        }
        with tempfile.TemporaryDirectory() as d:
            payload = cy.collect_fill(
                need=4, pages=1, seen_path=os.path.join(d, "seen.json"),
                fetch_html=lambda p: html,
                fetch_json=lambda c: data[c],
                log=lambda *a: None)
        got = [s["bookSourceUrl"] for s in payload["sources"]]
        self.assertEqual(len(got), 6)
        self.assertIn("http://a1.com", got)
        self.assertIn("http://b3.com", got)
        self.assertNotIn("http://c1.com", got)

    def test_oversized_pack_fully_kept(self):
        """单包过滤后 10 条、need=2 → 10 条全收，不截断。"""
        cards = [card("104", 10, 9, 12), card("105", 2, 8, 12)]
        html = cards_html(cards)
        data = {"104": [source("b%d" % i, "http://big%d.com" % i) for i in range(10)],
                "105": [source("s", "http://small.com")]}
        with tempfile.TemporaryDirectory() as d:
            payload = cy.collect_fill(
                need=2, pages=1, seen_path=os.path.join(d, "seen.json"),
                fetch_html=lambda p: html, fetch_json=lambda c: data[c],
                log=lambda *a: None)
        self.assertEqual(payload["source_count"], 10)
        self.assertEqual([c["id"] for c in payload["packs"]], ["104"])

    def test_cross_round_exclusion(self):
        """scanned_ids 里的源不入 payload。"""
        cards = [card("101", 2, 9, 12)]
        html = cards_html(cards)
        data = {"101": [source("old", "http://old.com"), source("new", "http://new.com")]}
        sid = lib.source_id("http://old.com")
        with tempfile.TemporaryDirectory() as d:
            st = os.path.join(d, "pool.json")
            with open(st, "w", encoding="utf-8") as f:
                json.dump({"scanned_ids": [sid], "pool": [], "retired": {}}, f)
            payload = cy.collect_fill(
                need=2, pages=1, seen_path=os.path.join(d, "seen.json"),
                state_path=st, fetch_html=lambda p: html,
                fetch_json=lambda c: data[c], log=lambda *a: None)
        urls = [s["bookSourceUrl"] for s in payload["sources"]]
        self.assertNotIn("http://old.com", urls)
        self.assertIn("http://new.com", urls)

    def test_failed_pack_not_written_to_seen(self):
        """下载失败的包不写 seen，下轮自动重试。"""
        cards = [card("106", 5, 9, 12), card("107", 2, 8, 12)]
        html = cards_html(cards)
        data = {"106": [], "107": [source("o", "http://ok.com")]}
        data["106"] = []
        with tempfile.TemporaryDirectory() as d:
            seen_path = os.path.join(d, "seen.json")
            payload = cy.collect_fill(
                need=2, pages=1, seen_path=seen_path,
                fetch_html=lambda p: html,
                fetch_json=lambda c: data[c], log=lambda *a: None)
            seen = cy.load_seen(seen_path)
        self.assertNotIn("106", seen)
        self.assertIn("107", seen)
        self.assertEqual(payload["source_count"], 1)


if __name__ == "__main__":
    unittest.main()
