# -*- coding: utf-8 -*-
"""入站双门禁回归（2026-12-21）：

D1 bookSourceUrl 根域可达性（make_probe_input.root_reachable）
D2 同源多域名去重（lib.site_fingerprint + 06_pool._merge_new）

运行：python -m unittest tests.test_entry_guard -v
"""
import importlib.util
import os
import sys
import unittest
from unittest import mock
import urllib.error

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import lib
import make_probe_input as mpi

_spec = importlib.util.spec_from_file_location(
    "pool_mod_guard", os.path.join(ROOT, "scripts", "06_pool.py"))
P = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(P)


def source(name="测试源", url="http://www.example.com", search="http://www.example.com/s?q={{key}}"):
    return {
        "bookSourceName": name,
        "bookSourceUrl": url,
        "searchUrl": search,
        "ruleSearch": {"bookList": "div.item", "name": "a@text", "bookUrl": "a@href"},
        "ruleBookInfo": {"name": "h1@text", "author": "span.author@text"},
    }


class RootReachableTests(unittest.TestCase):
    """D1：根域可达性门禁。"""

    def test_200_passes(self):
        resp = mock.MagicMock()
        resp.getcode.return_value = 200
        resp.__enter__ = mock.MagicMock(return_value=resp)
        resp.__exit__ = mock.MagicMock(return_value=False)
        with mock.patch.object(mpi.urllib.request, "urlopen", return_value=resp):
            ok, why = mpi.root_reachable("http://www.example.com")
        self.assertTrue(ok)
        self.assertEqual(why, "ok")

    def test_301_passes(self):
        resp = mock.MagicMock()
        resp.getcode.return_value = 301
        resp.__enter__ = mock.MagicMock(return_value=resp)
        resp.__exit__ = mock.MagicMock(return_value=False)
        with mock.patch.object(mpi.urllib.request, "urlopen", return_value=resp):
            ok, why = mpi.root_reachable("http://www.example.com")
        self.assertTrue(ok)

    def test_502_blocked(self):
        err = urllib.error.HTTPError("http://www.example.com/", 502, "Bad Gateway", {}, None)
        with mock.patch.object(mpi.urllib.request, "urlopen", side_effect=err):
            ok, why = mpi.root_reachable("http://www.example.com")
        self.assertFalse(ok)
        self.assertEqual(why, "http_502")

    def test_403_passes(self):
        """4xx 放行：需登录/UA 的站首页常 401/403，不代表书源不可用。"""
        err = urllib.error.HTTPError("http://www.example.com/", 403, "Forbidden", {}, None)
        with mock.patch.object(mpi.urllib.request, "urlopen", side_effect=err):
            ok, why = mpi.root_reachable("http://www.example.com")
        self.assertTrue(ok)
        self.assertEqual(why, "http_403")

    def test_timeout_blocked(self):
        with mock.patch.object(mpi.urllib.request, "urlopen", side_effect=TimeoutError()):
            ok, why = mpi.root_reachable("http://www.example.com")
        self.assertFalse(ok)
        self.assertIn("error:", why)

    def test_no_domain_blocked(self):
        ok, why = mpi.root_reachable("not a url #暂无")
        self.assertFalse(ok)
        self.assertEqual(why, "no_domain")

    def test_target_url_uses_root_host_not_search(self):
        """探测目标是 bookSourceUrl 主域根路径，不是 searchUrl。"""
        resp = mock.MagicMock()
        resp.getcode.return_value = 200
        resp.__enter__ = mock.MagicMock(return_value=resp)
        resp.__exit__ = mock.MagicMock(return_value=False)
        with mock.patch.object(mpi.urllib.request, "urlopen", return_value=resp) as m:
            mpi.root_reachable("http://www.rulianshi.cn")
        called = m.call_args[0][0].full_url
        self.assertEqual(called, "http://www.rulianshi.cn/")


class SiteFingerprintTests(unittest.TestCase):
    """D2：站点指纹归一。"""

    def test_domain_variants_share_fingerprint(self):
        """rulianshi 的 .cn/.cc/.org 三变体只有域名不同 → 指纹相同。"""
        variants = [
            source("殓师灵异", "http://www.rulianshi.cn", "http://www.rulianshi.org/s.php?q={{key}}"),
            source("📂殓师灵异", "http://www.rulianshi.cc", "http://www.rulianshi.cc/s.php?q={{key}}"),
            source("x", "http://rulianshi.org", "http://www.rulianshi.cc/s.php?q={{key}}"),
        ]
        fps = {lib.site_fingerprint(s) for s in variants}
        self.assertEqual(len(fps), 1, "三变体应归一为同一指纹")
        self.assertTrue(next(iter(fps)))

    def test_different_rules_different_fingerprint(self):
        a = source("a", url="http://same.com", search="http://same.com/s?q={{key}}")
        b = source("b", url="http://same.com", search="http://same.com/s?q={{key}}")
        b["ruleSearch"]["bookList"] = "li.other"
        self.assertNotEqual(lib.site_fingerprint(a), lib.site_fingerprint(b))

    def test_path_and_query_preserved(self):
        """归一只抹 host，保留 path/query——避免同模板不同规则误判。"""
        a = source("a", url="http://a.com", search="http://a.com/search?q=a")
        b = source("b", url="http://b.com", search="http://b.com/detail?x=b")
        self.assertNotEqual(lib.site_fingerprint(a), lib.site_fingerprint(b))

    def test_empty_source_returns_empty(self):
        self.assertEqual(lib.site_fingerprint({}), "")


class MergeDedupTests(unittest.TestCase):
    """D2：_merge_new 同指纹源只入池一条。"""

    def _state(self):
        st = P.init_state(66)
        return st

    def test_same_site_variants_only_one_enters_pool(self):
        st = self._state()
        s1 = source("新源.cn", "http://www.rulianshi.cn", "http://www.rulianshi.cc/s.php?q={{key}}")
        s2 = source("老源.cc", "http://www.rulianshi.cc", "http://www.rulianshi.cc/s.php?q={{key}}")
        rows = []
        by_id = {}
        for sid, s in (("sid_cn", s1), ("sid_cc", s2)):
            rows.append({"source_id": sid, "status": "PASSED", "search_ok": True, "risk_level": "clean",
                         "hit_longtail": 1, "hit_waist": 1, "hit_classic": 1, "hit_hot": 1,
                         "respond_time_ms": 100, "domain": lib.extract_domain(s["bookSourceUrl"]),
                         "bookSourceName": s["bookSourceName"]})
            by_id[sid] = {"source_id": sid, "source": s}
        added = P._merge_new(st, rows, by_id, 66)
        self.assertEqual(added, 1, "同源两变体只应入池一条")
        self.assertEqual(len(st["pool"]), 1)

    def test_existing_pool_source_blocks_same_site(self):
        st = self._state()
        old = source("老源.cc", "http://www.rulianshi.cc", "http://www.rulianshi.cc/s.php?q={{key}}")
        st["pool"].append({
            "source_id": "sid_old", "domain": "rulianshi.cc", "bookSourceName": "老源.cc",
            "content_hash": lib.content_hash(old), "source": old,
            "added_round": 0, "added_at": "", "fail_streak": 0, "blocked_streak": 0, "history": [],
        })
        new = source("新源.cn", "http://www.rulianshi.cn", "http://www.rulianshi.cc/s.php?q={{key}}")
        rows = [{"source_id": "sid_new", "status": "PASSED", "search_ok": True, "risk_level": "clean",
                 "hit_longtail": 1,
                 "hit_waist": 1, "hit_classic": 1, "hit_hot": 1, "respond_time_ms": 100,
                 "domain": "rulianshi.cn", "bookSourceName": "新源.cn"}]
        by_id = {"sid_new": {"source_id": "sid_new", "source": new}}
        added = P._merge_new(st, rows, by_id, 66)
        self.assertEqual(added, 0, "池内已有同源老源，新变体不应入池")

    def test_different_sources_both_enter(self):
        st = self._state()
        s1 = source("a", "http://a.com", "http://a.com/s?q={{key}}")
        s2 = source("b", "http://other-site.com", "http://other-site.com/s?q={{key}}")
        rows, by_id = [], {}
        for sid, s in (("sid_a", s1), ("sid_b", s2)):
            rows.append({"source_id": sid, "status": "PASSED", "search_ok": True, "risk_level": "clean",
                         "hit_longtail": 1,
                         "hit_waist": 1, "hit_classic": 1, "hit_hot": 1, "respond_time_ms": 100,
                         "domain": lib.extract_domain(s["bookSourceUrl"]),
                         "bookSourceName": s["bookSourceName"]})
            by_id[sid] = {"source_id": sid, "source": s}
        added = P._merge_new(st, rows, by_id, 66)
        self.assertEqual(added, 2)


if __name__ == "__main__":
    unittest.main()
