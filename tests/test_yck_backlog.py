# -*- coding: utf-8 -*-
"""collect_yckceo 的 backlog/fresh 采集模式测试（2026-12-12 用户定：6000 条/天额度）。

全部离线：列表页来自构造的 HTML，不碰真实站点。

覆盖：
- 卡片解析（源数量标签 = 真实条数 / 日期标签 / 下载量）
- 日期解析排序（N天前 → 最新；MM/DD → 当年）
- 成人标题预过滤（纯成人包不进额度，混装包放行）
- backlog 选取：条数额度 + 包数上限 + seen 跳过 + 日期优先
- fresh 选取：上限
- seen.json 幂等读写

运行：python -m unittest tests.test_yck_backlog -v
"""
import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import collect_yckceo as cy


CARD_TPL = """<div class="layui-col-xs12">
  <div class="ylist">
    <h2><a href="/yuedu/shuyuans/content/id/{cid}.html">{title}</a>
      <p class="m-right" style="top: 3px;">{date}</p>
    </h2>
    <span class="layui-badge-rim">用户: u</span>
    <span class="layui-badge-rim layui-font-green">源数量:{count}</span>
    <span class="layui-badge-rim layui-font-purple">下载:{dl}</span>
  </div>
</div>"""


def page(cards):
    return "<html><body>" + "".join(CARD_TPL.format(**c) for c in cards) + "</body></html>"


def card(cid, count, dl, m, d=1, title="t"):
    return {"id": cid, "title": title, "count": count, "dl": dl,
            "date_text": "%02d/%02d 00:00" % (m, d), "date": (m, d)}


class TestParseCards(unittest.TestCase):
    def test_uses_count_label_not_title_number(self):
        """标题里的数字是噪音（1277 标 260917 实际 225），必须取「源数量」标签。"""
        html = page([{"cid": 1277, "title": "260917小说源", "date": "11/29 17:47",
                      "count": 225, "dl": 12353}])
        cards = cy.parse_cards(html)
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["id"], "1277")
        self.assertEqual(cards[0]["count"], 225)
        self.assertEqual(cards[0]["dl"], 12353)

    def test_reads_date_label(self):
        html = page([{"cid": 1365, "title": "karin", "date": "15小时前",
                      "count": 854, "dl": 2443}])
        self.assertEqual(cy.parse_cards(html)[0]["date_text"], "15小时前")


class TestParseDate(unittest.TestCase):
    def test_relative_is_latest(self):
        self.assertGreater(cy.parse_date("15小时前"), cy.parse_date("11/29 17:47"))

    def test_mmdd(self):
        self.assertEqual(cy.parse_date("11/29 17:47"), (11, 29))

    def test_newer_first(self):
        self.assertGreater(cy.parse_date("11/29 17:47"), cy.parse_date("06/08 10:41"))


class TestAdultTitle(unittest.TestCase):
    def test_pure_pack_blocked(self):
        self.assertTrue(cy.adult_title_blocked("视频源，纯18+"))
        self.assertTrue(cy.adult_title_blocked("色色发抖  色色撸管"))

    def test_mixed_pack_allowed(self):
        """混装包（含 18+ 但有大量正常源）不能整包跳过，交给内容过滤。"""
        self.assertFalse(cy.adult_title_blocked("IOS 自用（书源+漫画，含 18+）"))
        self.assertFalse(cy.adult_title_blocked("看书 / 听书 / 视频 整理书源（740）"))


class TestPickBacklog(unittest.TestCase):
    def test_respects_quota(self):
        cards = [card(str(i), 3000, 100 - i, 11, 20) for i in range(10)]
        picked = cy.pick_backlog(cards, quota=6000, max_packs=12, seen=set())
        total = sum(c["count"] for c in picked)
        self.assertGreaterEqual(total, 6000)
        self.assertLessEqual(total, 6000 * 1.5)

    def test_respects_max_packs_for_small_packs(self):
        """小包被下载量顶到前面时，靠包数上限兜住请求数。"""
        cards = [card(str(i), 5, 9999 - i, 11, 20) for i in range(40)]
        picked = cy.pick_backlog(cards, quota=6000, max_packs=12, seen=set())
        self.assertEqual(len(picked), 12)

    def test_skips_seen(self):
        cards = [card("1", 500, 9, 12, 1), card("2", 500, 8, 11, 1)]
        picked = cy.pick_backlog(cards, quota=6000, max_packs=12, seen={"1"})
        self.assertEqual([c["id"] for c in picked], ["2"])

    def test_prefers_newer_over_popular(self):
        cards = [card("old", 100, 90000, 6, 1), card("new", 100, 10, 12, 6)]
        picked = cy.pick_backlog(cards, quota=6000, max_packs=12, seen=set())
        self.assertEqual(picked[0]["id"], "new")

    def test_skips_adult_without_consuming_quota(self):
        cards = [card("1", 15, 99999, 12, 10, title="视频源，纯18+"),
                 card("2", 500, 1, 12, 1, title="正常包")]
        picked = cy.pick_backlog(cards, quota=6000, max_packs=12, seen=set())
        self.assertEqual([c["id"] for c in picked], ["2"])


class TestPickFresh(unittest.TestCase):
    def test_limits_count(self):
        cards = [card(str(i), 50, i, 12, 10) for i in range(30)]
        self.assertEqual(len(cy.pick_fresh(cards, limit=20, seen=set())), 20)

    def test_skips_seen(self):
        cards = [card("1", 50, 1, 12, 10), card("2", 50, 2, 12, 9)]
        self.assertEqual([c["id"] for c in cy.pick_fresh(cards, limit=20, seen={"1"})], ["2"])


class TestSeen(unittest.TestCase):
    def test_roundtrip_is_union(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "seen.json")
            cy.save_seen(p, ["1", "2"])
            cy.save_seen(p, ["2", "3"])
            self.assertEqual(cy.load_seen(p), {"1", "2", "3"})

    def test_missing_file_is_empty(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(cy.load_seen(os.path.join(d, "nope.json")), set())


class TestHosts(unittest.TestCase):
    def test_mirror_order(self):
        self.assertTrue(cy.HOSTS[0].endswith("yck2026.fun"))
        self.assertTrue(cy.HOSTS[1].endswith("yck2027.vip"))
        self.assertNotIn("yckceo.com", " ".join(cy.HOSTS))


class TestPayload(unittest.TestCase):
    def test_carries_tier(self):
        cards = [card("1", 500, 9, 12, 1)]
        src = {"bookSourceName": "a", "bookSourceUrl": "http://a.com", "searchUrl": "/s?q={key}"}
        payload = cy.build_daily_payload([src], cards, "backlog", "run-x")
        self.assertEqual(payload["tier"], "backlog")
        self.assertEqual(payload["sources"][0]["_tier"], "backlog")
        self.assertEqual(payload["packs"][0]["id"], "1")


SRC = {"bookSourceName": "a", "bookSourceUrl": "https://www.a.com",
       "searchUrl": "/s?q={key}", "ruleSearch": {"bookList": "x"}}


class TestKnownFilter(unittest.TestCase):
    """跨轮去重：库里已扫描/在池/已淘汰的源，采集端就要剔掉，别占探测配额。"""

    def test_load_known_ids_reads_all_three_fields(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "pool.json")
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"scanned_ids": ["s1", "s2"],
                           "pool": [{"source_id": "p1", "content_hash": "h1"}],
                           "retired": {"r1": {"at": "x"}}}, f)
            ids, hashes = cy.load_known_ids(p)
            self.assertEqual(ids, {"s1", "s2", "p1", "r1"})
            self.assertEqual(hashes, {"h1"})

    def test_load_known_ids_handles_list_retired(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "pool.json")
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"retired": ["r1", "r2"]}, f)
            ids, _ = cy.load_known_ids(p)
            self.assertEqual(ids, {"r1", "r2"})

    def test_missing_state_is_empty_not_error(self):
        ids, hashes = cy.load_known_ids("no-such-state.json")
        self.assertEqual(ids, set())
        self.assertEqual(hashes, set())

    def test_exclude_known_drops_scanned_source(self):
        import lib
        sid_a = lib.source_id(SRC["bookSourceUrl"])
        rows = [dict(SRC), dict(SRC, bookSourceUrl="https://www.b.com",
                                bookSourceName="b")]
        kept, dropped = cy.exclude_known(rows, known_ids={sid_a}, known_hashes=set())
        self.assertEqual([r["bookSourceUrl"] for r in kept], ["https://www.b.com"])
        self.assertEqual(dropped, 1)

    def test_exclude_known_drops_same_content_on_new_domain(self):
        """换皮站：URL 不同但规则内容一致，也算重复。"""
        import lib
        h = lib.content_hash(SRC)
        rows = [dict(SRC)]
        kept, dropped = cy.exclude_known(rows, known_ids=set(), known_hashes={h})
        self.assertEqual(kept, [])
        self.assertEqual(dropped, 1)

    def test_collect_daily_excludes_already_scanned(self):
        import lib
        sid_a = lib.source_id(SRC["bookSourceUrl"])
        html = page([{"cid": "1", "title": "t", "date": "12/01 00:00", "count": 2, "dl": 9}])
        # 规则必须与 SRC 不同，否则 content_hash 相同会被 dedupe_sources 合并（换皮）
        new_src = dict(SRC, bookSourceUrl="https://www.c.com", bookSourceName="c",
                       ruleSearch={"bookList": "different"})
        with tempfile.TemporaryDirectory() as d:
            state = os.path.join(d, "pool.json")
            with open(state, "w", encoding="utf-8") as f:
                json.dump({"scanned_ids": [sid_a]}, f)
            payload = cy.collect_daily(
                mode="backlog", pages=1, seen_path=os.path.join(d, "seen.json"),
                fetch_html=lambda p: html, fetch_json=lambda cid: [SRC, new_src],
                state_path=state, log=lambda *a: None)
        urls = [s["bookSourceUrl"] for s in payload["sources"]]
        self.assertNotIn(SRC["bookSourceUrl"], urls)
        self.assertIn(new_src["bookSourceUrl"], urls)


class TestPickBacklogQuota(unittest.TestCase):
    def test_oversized_pack_is_skipped_not_fatal(self):
        """一个超额度巨包不该把后面所有小包端掉。"""
        cards = [card("1", 12000, 900, 12, 1), card("2", 500, 100, 12, 1),
                 card("3", 500, 99, 12, 1)]
        picked = cy.pick_backlog(cards, quota=6000, max_packs=12, seen=set())
        ids = [c["id"] for c in picked]
        self.assertNotIn("1", ids)
        self.assertEqual(ids, ["2", "3"])


if __name__ == "__main__":
    unittest.main()
