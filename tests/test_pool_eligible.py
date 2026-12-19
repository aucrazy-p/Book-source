# -*- coding: utf-8 -*-
"""入池真值 lib.pool_eligible / static_pool_ok 单测（2026-12-19 方案1）。

验证 fill 与 normalize 共用的单一判定：静态关卡 + risk_scan，
以及「粗筛够但净入池不够时继续抓下一包」的核心修复场景。
"""
import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import lib  # noqa: E402
import collect_yckceo as cy  # noqa: E402


def base(name, url):
    return {"bookSourceName": name, "bookSourceUrl": url,
            "searchUrl": "/s?q={key}", "ruleSearch": {"bookList": url}}


def card(cid, count, dl, m, d=1, title="t"):
    return {"id": cid, "title": title, "count": count, "dl": dl,
            "date_text": "%02d/%02d 00:00" % (m, d), "date": (m, d)}


def cards_html(cards):
    rows = [
        '<a href="/yuedu/shuyuans/content/id/%s.html">%s</a>'
        '<p class="m-right">%s</p>源数量:%d 下载:%d'
        % (c["id"], c["title"], c["date_text"], c["count"], c["dl"])
        for c in cards
    ]
    return "".join(rows)


class TestPoolEligible(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.seeds, _ = lib.load_seed_blacklist()
        cls.pats = lib.load_adult_patterns()

    def ok(self, s):
        return lib.pool_eligible(s, self.seeds, self.pats)

    def test_clean_source_passes(self):
        self.assertEqual(self.ok(base("干净源", "http://clean-test-a.com")), (True, "ok"))

    def test_risk_quarantine_rejected(self):
        """危险字段（jsLib）粗筛会留，但真值必须剔除——这是修复的核心流失点。"""
        s = base("危险源", "http://risk-test-a.com")
        s["jsLib"] = "alert(1)"
        self.assertEqual(self.ok(s), (False, "risk_quarantine"))

    def test_credential_header_rejected(self):
        s = base("凭证源", "http://cred-test-a.com")
        s["header"] = "Cookie: token=abc"
        self.assertEqual(self.ok(s)[0], False)

    def test_book_source_type_rejected(self):
        s = base("非文本源", "http://type-test-a.com")
        s["bookSourceType"] = "1"
        self.assertEqual(self.ok(s), (False, "skip_type"))

    def test_no_domain_rejected(self):
        self.assertEqual(self.ok(base("无域名", "not-a-url")), (False, "no_domain"))

    def test_adult_rejected(self):
        self.assertEqual(self.ok(base("成人 内容", "http://adult-test-a.com"))[0], False)

    def test_static_pool_ok_excludes_risk(self):
        """static_pool_ok 不做 risk 判定（normalize 保留 quarantine 进 candidates 语义）。"""
        s = base("危险源", "http://risk-static.com")
        s["jsLib"] = "alert(1)"
        self.assertEqual(lib.static_pool_ok(s, self.seeds, self.pats), (True, "ok"))


class TestFillStopsOnNetEligible(unittest.TestCase):
    """核心修复：粗筛 kept 达标但净入池不足时，必须继续抓下一包。"""

    def test_risk_sources_do_not_satisfy_need(self):
        # 包1：3 条危险源（粗筛 kept=3，但真值净入池=0）
        # 包2：3 条干净源（净入池=3）
        # need=2 → 旧逻辑抓1包就停（3>=2），新逻辑必须抓到第2包（0<2）。
        cards = [card("201", 3, 9, 12), card("202", 3, 8, 12)]
        html = cards_html(cards)
        risky = []
        for i in range(3):
            s = base("risk%d" % i, "http://riskfill%d.com" % i)
            s["jsLib"] = "alert(1)"  # 粗筛保留，真值剔除
            risky.append(s)
        clean = [base("clean%d" % i, "http://cleanfill%d.com" % i) for i in range(3)]
        data = {"201": risky, "202": clean}
        with tempfile.TemporaryDirectory() as d:
            payload = cy.collect_fill(
                need=2, pages=1, seen_path=os.path.join(d, "seen.json"),
                fetch_html=lambda p: html, fetch_json=lambda c: data[c],
                log=lambda *a: None)
        urls = [s["bookSourceUrl"] for s in payload["sources"]]
        # 第2包被抓（干净源进 payload），证明第1包粗筛达标但净入池=0 没让循环提前停
        self.assertIn("http://cleanfill0.com", urls)
        self.assertIn("http://riskfill0.com", urls)  # 单包全收：粗筛源仍全进 payload

    def test_net_eligible_stops_immediately(self):
        """净入池达标时正常停（回归：干净源一包够就停）。"""
        cards = [card("203", 3, 9, 12), card("204", 3, 8, 12)]
        html = cards_html(cards)
        clean_a = [base("a%d" % i, "http://neta%d.com" % i) for i in range(3)]
        clean_b = [base("b", "http://netb.com")]
        data = {"203": clean_a, "204": clean_b}
        with tempfile.TemporaryDirectory() as d:
            payload = cy.collect_fill(
                need=2, pages=1, seen_path=os.path.join(d, "seen.json"),
                fetch_html=lambda p: html, fetch_json=lambda c: data[c],
                log=lambda *a: None)
        urls = [s["bookSourceUrl"] for s in payload["sources"]]
        self.assertIn("http://neta0.com", urls)
        self.assertNotIn("http://netb.com", urls)  # 第1包净入池3≥2，不抓第2包


if __name__ == "__main__":
    unittest.main()
