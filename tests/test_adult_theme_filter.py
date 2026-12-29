# -*- coding: utf-8 -*-
"""耽美/百合主向站过滤单测（2026-12-29 用户定案 A，阈值 5%）。

背景：run 52337241286（北京 12-29）肉肉屋🎃#5 入池，其分类含 耽美/百合/高干/高辣；
adult_filter 原只匹配名称+URL，拦不住名称不含词的站。
规则：
1. 名称/URL 强规则（conf/adult_filter.txt，中文词 + 带词边界英文）。
2. 分类兜底：exploreUrl 分类标题含「耽美」「百合」>=2 个且占比 >=5%。
综合站（只挂 1 个「耽美」分类入口）与大分类站（利用率低）不误伤。
"""
import json
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import lib  # noqa: E402


def src(name, url="https://example.com", titles=None, **extra):
    s = {"bookSourceName": name, "bookSourceUrl": url}
    if titles is not None:
        s["exploreUrl"] = json.dumps(
            [{"title": t, "url": "/c%d" % i} for i, t in enumerate(titles)],
            ensure_ascii=False)
    s.update(extra)
    return s


class TestThemeNameRules(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pats = lib.load_adult_patterns()

    def hit(self, s):
        return lib.is_adult_source(s, self.pats)

    def test_chinese_theme_names_hit(self):
        for name in ("耽美小站", "百合小说", "腐文阁", "腐漫画", "高辣书屋", "女同社区", "双性文学"):
            self.assertTrue(self.hit(src(name))[0], name)

    def test_boundary_english_hit(self):
        for name, url in (("BL小说", "https://m.xtfree1.com"),
                          ("GL小说", "https://gl.example.com"),
                          ("ABO文学", "https://abo.example.com"),
                          ("Gay站", "https://gaygg.cc")):
            self.assertTrue(self.hit(src(name, url))[0], name)

    def test_substring_no_false_positive(self):
        """ABO/LES 子串不得误伤：iyabooks / tianyabook / modules。"""
        for name, url in (("爱雅小说网", "https://tw.iyabooks.com"),
                          ("天涯在线书库", "https://www.tianyabook.com"),
                          ("笔趣阁", "https://m.bqgxsw.com/modules/x")):
            self.assertFalse(self.hit(src(name, url))[0], name)


class TestCategoryFallback(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pats = lib.load_adult_patterns()

    def hit(self, s):
        return lib.is_adult_source(s, self.pats)

    def test_rourouwu_style_hit(self):
        titles = ["玄幻", "武侠", "言情", "穿越", "都市", "科幻", "网游", "恐怖",
                  "耽美", "校园", "高辣", "腹黑", "种田", "高干", "百合", "其他", "分  类"]
        ok, ev = self.hit(src("肉肉屋🎃#5", "https://m.rourouwu10.com", titles))
        self.assertTrue(ok)
        self.assertIn("adult_category", ev)

    def test_comprehensive_site_not_hit(self):
        """综合站只挂 1 个耽美分类 → 不命中（用户明确：综合站不动）。"""
        titles = ["玄幻", "仙侠", "都市", "历史", "网游", "科幻", "女生", "青春耽美",
                  "悬疑", "竞技", "同人", "其他"]
        self.assertFalse(self.hit(src("⚡📂免费小说", "https://www.quanwenyuedu.io", titles))[0])

    def test_large_catalog_low_ratio_not_hit(self):
        """256文学04 式：596 分类里 3 个耽美/百合，占比 0.5% → 不命中。"""
        titles = ["玄幻", "武侠"] + ["耽美", "GL百合", "耽美作者"] + ["分类%d" % i for i in range(591)]
        self.assertFalse(self.hit(src("🌺256文学04", "https://www.256wx.com", titles))[0])

    def test_pure_ai_not_counted(self):
        self.assertFalse(self.hit(src("某综合站", "https://x.com", ["纯爱", "青春纯爱", "言情"]))[0])

    def test_ratio_boundary(self):
        """10/200 = 5.0% 恰好达到阈值 → 命中；8/200 = 4% → 不命中。"""
        hit_titles = ["耽美"] * 10 + ["玄幻"] * 190
        self.assertTrue(self.hit(src("站A", "https://a.example.com", hit_titles))[0])
        low_titles = ["耽美"] * 8 + ["玄幻"] * 192
        self.assertFalse(self.hit(src("站B", "https://b.example.com", low_titles))[0])

    def test_missing_or_weird_explore_url_safe(self):
        for eu in (None, "", "not-json", 123):
            s = {"bookSourceName": "站C", "bookSourceUrl": "https://c.example.com"}
            if eu is not None:
                s["exploreUrl"] = eu
            self.assertFalse(self.hit(s)[0], repr(eu))
        # list 形式（非字符串）也能解析
        self.assertTrue(self.hit(src("站D", "https://d.example.com",
                                     None, exploreUrl=[{"title": "耽美"}, {"title": "百合"}]))[0])


if __name__ == "__main__":
    unittest.main()
