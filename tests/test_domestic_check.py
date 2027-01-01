# -*- coding: utf-8 -*-
"""国内可达性抽检脚本回归（2027-01-01）。

覆盖：
- 根域 200/404 可达；5xx / 网络异常判 root_fail
- 搜索 200 判 ok；403/captcha 判 search_blocked；超时判 search_fail
- searchUrl 是动态 JS 时跳过搜索、仅凭根域判 ok
- summarize / render_md 输出

运行：python -m unittest tests.test_domestic_check -v
"""
import importlib.util
import os
import sys
import unittest
from unittest import mock
from urllib.error import HTTPError, URLError

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

_spec = importlib.util.spec_from_file_location(
    "domestic_check_mod", os.path.join(ROOT, "scripts", "domestic_check.py"))
dc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dc)


class FakeResp:
    def __init__(self, code=200, body=b"ok"):
        self._code = code
        self._body = body
        self.headers = {"Content-Type": "text/html; charset=utf-8"}

    def getcode(self):
        return self._code

    def read(self, n=-1):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeOpener:
    """handler(req, timeout) -> FakeResp | raise。记录请求。"""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def open(self, req, timeout=None):
        self.calls.append((req.full_url, req.get_method(), timeout, dict(req.header_items())))
        return self.handler(req, timeout)


def http_error(url, code):
    return HTTPError(url, code, "err", {}, None)


def src(url="https://www.example.com", search_url="/s?q={{key}}", **kw):
    s = {"bookSourceName": kw.pop("name", "测试源"), "bookSourceUrl": url,
         "searchUrl": search_url}
    s.update(kw)
    return s


class RootCheckTests(unittest.TestCase):
    def test_200_and_404_are_reachable(self):
        for code in (200, 404):
            op = FakeOpener(lambda req, t, c=code: FakeResp(c))
            with mock.patch.object(dc, "DIRECT", op):
                ok, detail, _ = dc.root_check(src())
            self.assertTrue(ok, code)
            self.assertEqual(detail, "http_%d" % code)
            self.assertEqual(op.calls[0][0], "https://www.example.com/")

    def test_502_and_network_error_are_unreachable(self):
        op = FakeOpener(lambda req, t: (_ for _ in ()).throw(http_error(req.full_url, 502)))
        with mock.patch.object(dc, "DIRECT", op):
            ok, detail, _ = dc.root_check(src())
        self.assertFalse(ok)
        self.assertEqual(detail, "http_502")

        op = FakeOpener(lambda req, t: (_ for _ in ()).throw(URLError("timed out")))
        with mock.patch.object(dc, "DIRECT", op):
            ok, detail, _ = dc.root_check(src())
        self.assertFalse(ok)
        self.assertEqual(detail, "error:URLError")

    def test_no_domain(self):
        ok, detail, _ = dc.root_check({"bookSourceUrl": ""})
        self.assertFalse(ok)
        self.assertEqual(detail, "no_domain")


class SearchCheckTests(unittest.TestCase):
    def test_search_200_ok(self):
        op = FakeOpener(lambda req, t: FakeResp(200, "我的书".encode("utf-8")))
        with mock.patch.object(dc, "DIRECT", op):
            state, detail, _ = dc.search_check(src())
        self.assertEqual(state, "ok")
        self.assertEqual(detail, "http_200")

    def test_search_403_blocked(self):
        op = FakeOpener(lambda req, t: (_ for _ in ()).throw(http_error(req.full_url, 403)))
        with mock.patch.object(dc, "DIRECT", op):
            state, detail, _ = dc.search_check(src())
        self.assertEqual(state, "blocked")
        self.assertEqual(detail, "http_403")

    def test_search_captcha_body_blocked(self):
        op = FakeOpener(lambda req, t: FakeResp(200, "请输入验证码".encode("utf-8")))
        with mock.patch.object(dc, "DIRECT", op):
            state, _, _ = dc.search_check(src())
        self.assertEqual(state, "blocked")

    def test_dynamic_js_search_skipped(self):
        op = FakeOpener(lambda req, t: FakeResp(200))
        with mock.patch.object(dc, "DIRECT", op):
            state, detail, _ = dc.search_check(src(search_url="@js:search()"))
        self.assertEqual(state, "skip")


class HttpsCheckTests(unittest.TestCase):
    def test_https_source_skips(self):
        state, detail, _ = dc.https_check({"bookSourceUrl": "https://a.com"})
        self.assertEqual(state, "skip")
        self.assertEqual(detail, "already_https")

    def test_http_source_https_ok_and_fail(self):
        op = FakeOpener(lambda req, t: FakeResp(200))
        with mock.patch.object(dc, "DIRECT", op):
            state, _, _ = dc.https_check({"bookSourceUrl": "http://a.com"})
        self.assertEqual(state, "ok")
        self.assertEqual(op.calls[0][0], "https://a.com/")

        op = FakeOpener(lambda req, t: (_ for _ in ()).throw(URLError("timed out")))
        with mock.patch.object(dc, "DIRECT", op):
            state, detail, _ = dc.https_check({"bookSourceUrl": "http://a.com"})
        self.assertEqual(state, "fail")
        self.assertEqual(detail, "error:URLError")


class CheckOneTests(unittest.TestCase):
    def _run(self, root_handler, search_handler):
        def handler(req, t):
            if req.full_url.endswith("/"):
                return root_handler(req, t)
            return search_handler(req, t)
        op = FakeOpener(handler)
        with mock.patch.object(dc, "DIRECT", op):
            return dc.check_one(src())

    def test_verdict_ok(self):
        r = self._run(lambda req, t: FakeResp(200), lambda req, t: FakeResp(200))
        self.assertEqual(r["verdict"], "ok")

    def test_https_fail_when_http_ok(self):
        def handler(req, t):
            if req.full_url.startswith("https://") and req.full_url.endswith("/"):
                raise URLError("timed out")
            return FakeResp(200)
        op = FakeOpener(handler)
        with mock.patch.object(dc, "DIRECT", op):
            r = dc.check_one(src(url="http://www.a.com", search_url="/s?q={{key}}"))
        self.assertEqual(r["verdict"], "https_fail")

    def test_root_fail_wins(self):
        r = self._run(lambda req, t: (_ for _ in ()).throw(URLError("timeout")),
                      lambda req, t: FakeResp(200))
        self.assertEqual(r["verdict"], "root_fail")

    def test_search_fail(self):
        r = self._run(lambda req, t: FakeResp(200),
                      lambda req, t: (_ for _ in ()).throw(http_error(req.full_url, 500)))
        self.assertEqual(r["verdict"], "search_fail")

    def test_search_blocked(self):
        r = self._run(lambda req, t: FakeResp(200),
                      lambda req, t: (_ for _ in ()).throw(http_error(req.full_url, 429)))
        self.assertEqual(r["verdict"], "search_blocked")

    def test_dynamic_search_ok_by_root(self):
        op = FakeOpener(lambda req, t: FakeResp(200))
        with mock.patch.object(dc, "DIRECT", op):
            r = dc.check_one(src(search_url="@js:x()"))
        self.assertEqual(r["verdict"], "ok")
        self.assertEqual(r["search"]["state"], "skip")


class ReportTests(unittest.TestCase):
    def test_summarize_and_render(self):
        rows = [
            {"name": "a", "domain": "a.com", "verdict": "ok", "url": "u",
             "root": {"ok": True, "detail": "http_200", "ms": 100},
             "https": {"state": "skip", "detail": "already_https", "ms": 0},
             "search": {"state": "ok", "detail": "http_200", "ms": 100}},
            {"name": "b", "domain": "b.com", "verdict": "root_fail", "url": "u",
             "root": {"ok": False, "detail": "error:URLError", "ms": 12000},
             "https": {"state": "fail", "detail": "error:URLError", "ms": 100},
             "search": {"state": "failed", "detail": "error:URLError", "ms": 0}},
        ]
        counts = dc.summarize(rows)
        self.assertEqual(counts, {"ok": 1, "root_fail": 1})
        md = dc.render_md(rows, counts, "20270101-000000")
        self.assertIn("根域不通 1", md)
        self.assertIn("b.com", md)
        self.assertNotIn("| a |", md)



if __name__ == "__main__":
    unittest.main()
