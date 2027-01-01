# -*- coding: utf-8 -*-
"""国内可达性抽检（本机零成本，不走任何代理）。

背景（2027-01-01）：CI 探测出口是 GitHub Actions 美国 IP，只能证明「美国能打开」，
不能证明「国内能打开」。实测 m.xncwxw.net 从国内直连 12s 超时，但 CI 连续 PASSED，
且复测走同一出口永远绿灯、不会被淘汰。本脚本在你自己的国内机器上对已发布源
逐条做两件事：

  1. 根域可达：GET bookSourceUrl 根域（5xx/超时/连不上 = 不可达；4xx 视为可达，同 D1）
  2. 搜索可达：按 searchUrl 模板发一次 checkKeyWord 搜索，看能否正常拿到结果页

用法:
  python scripts/domestic_check.py                    # 默认读 docs/sources.json
  python scripts/domestic_check.py --limit 10         # 只抽前 10 条
  python scripts/domestic_check.py --sources <path>   # 指定源文件
  python scripts/domestic_check.py --all              # 连正常的也一起打印

输出:
  控制台汇总 + 明细（不可达/被拦的逐条列出）
  out/domestic_check/<时间戳>.json / .md

强制直连：使用 lib.DIRECT（ProxyHandler({})），忽略 HTTP_PROXY/系统代理，
否则走代理测出来的就不是「国内直连」结果了。
"""
import argparse
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from urllib.error import HTTPError
from urllib.request import Request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

from lib import UA, decode_body, extract_domain, parse_search_url  # noqa: E402

DEFAULT_KEY = "我的"
DEFAULT_TIMEOUT = 15
DEFAULT_WORKERS = 4

# 测试可注入 DIRECT；运行期 None → 每线程各自 build_opener。
# 共享同一个 OpenerDirector 并发 open 会互相污染（实测 8 线程时大量 4~83ms 假失败）。
DIRECT = None
_tls = threading.local()


def _opener():
    if DIRECT is not None:
        return DIRECT
    op = getattr(_tls, "opener", None)
    if op is None:
        from urllib.request import ProxyHandler, HTTPSHandler, build_opener
        from lib import _ssl_ctx
        op = build_opener(ProxyHandler({}), HTTPSHandler(context=_ssl_ctx))
        _tls.opener = op
    return op


# 只认真正的挑战页特征：不能匹配裸词 "cloudflare"/"验证码"，
# 普通站点页面里常带 cloudflare 的 CDN 脚本引用（实测 7 个「被拦」里 6 个是误报）。
BLOCKED_PAT = re.compile(
    r"just a moment|attention required|cf-browser-verification|cf_chl|"
    r"challenge-platform|cf-error-details|请开启javascript|请输入验证码|"
    r"人机验证|安全验证|访问验证|访问被拒绝|403 forbidden", re.I)

VERDICT_LABEL = {
    "ok": "可达",
    "root_fail": "根域不通",
    "https_fail": "https不通",
    "search_fail": "搜索不通",
    "search_blocked": "搜索被拦",
}


def _root_url(source):
    url = str(source.get("bookSourceUrl", "") or "").strip()
    host = extract_domain(url)
    if not host:
        return ""
    m = re.match(r"https?://", url, re.I)
    scheme = m.group(0).lower() if m else "http://"
    return scheme + host + "/"


def root_check(source, timeout=DEFAULT_TIMEOUT):
    """根域可达性，返回 (ok, detail, ms)。4xx 视为可达（同 D1 口径）。"""
    target = _root_url(source)
    if not target:
        return False, "no_domain", 0
    req = Request(target, headers={"User-Agent": UA})
    t0 = time.time()
    try:
        with _opener().open(req, timeout=timeout) as resp:
            code = resp.getcode()
            ms = int((time.time() - t0) * 1000)
            if code is None or code < 500:
                return True, "http_%s" % (code or 200), ms
            return False, "http_%d" % code, ms
    except HTTPError as e:
        ms = int((time.time() - t0) * 1000)
        if 400 <= e.code < 500:
            return True, "http_%d" % e.code, ms
        return False, "http_%d" % e.code, ms
    except Exception as e:
        ms = int((time.time() - t0) * 1000)
        return False, "error:%s" % type(e).__name__, ms


def search_check(source, timeout=DEFAULT_TIMEOUT):
    """按 searchUrl 模板发一次搜索，返回 (state, detail, ms)。

    state: ok / blocked / failed / skip（动态 JS 或无 {{key}} 模板，构造不了）
    """
    kw = str(source.get("checkKeyWord", "") or "").strip() or DEFAULT_KEY
    parsed = parse_search_url(source, kw)
    if parsed is None:
        return "skip", "dynamic_or_no_template", 0
    url, method, body = parsed
    headers = {"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9",
               "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
    t0 = time.time()
    try:
        data = body.encode("utf-8") if body else None
        req = Request(url, method=method, data=data, headers=headers)
        with _opener().open(req, timeout=timeout) as resp:
            raw = resp.read(300 * 1024)
            ms = int((time.time() - t0) * 1000)
            text = decode_body(raw, resp.headers)
            if BLOCKED_PAT.search(text):
                return "blocked", "captcha_or_login", ms
            return "ok", "http_%s" % (resp.getcode() or 200), ms
    except HTTPError as e:
        ms = int((time.time() - t0) * 1000)
        if e.code in (403, 429, 302, 303):
            return "blocked", "http_%d" % e.code, ms
        return "failed", "http_%d" % e.code, ms
    except Exception as e:
        ms = int((time.time() - t0) * 1000)
        return "failed", "error:%s" % type(e).__name__, ms


def https_check(source, timeout=DEFAULT_TIMEOUT):
    """书源用 http:// 时，额外看 https://同域 通不通（浏览器常自动升级 https）。

    返回 (state, detail, ms)：ok / fail / skip（源本身就是 https，已由 root_check 覆盖）。
    """
    url = str(source.get("bookSourceUrl", "") or "")
    if re.match(r"https://", url, re.I):
        return "skip", "already_https", 0
    host = extract_domain(url)
    if not host:
        return "skip", "no_domain", 0
    req = Request("https://%s/" % host, headers={"User-Agent": UA})
    t0 = time.time()
    try:
        with _opener().open(req, timeout=timeout) as resp:
            code = resp.getcode()
            ms = int((time.time() - t0) * 1000)
            if code is None or code < 500:
                return "ok", "http_%s" % (code or 200), ms
            return "fail", "http_%d" % code, ms
    except HTTPError as e:
        ms = int((time.time() - t0) * 1000)
        if 400 <= e.code < 500:
            return "ok", "http_%d" % e.code, ms
        return "fail", "http_%d" % e.code, ms
    except Exception as e:
        ms = int((time.time() - t0) * 1000)
        return "fail", "error:%s" % type(e).__name__, ms


def check_one(source, timeout=DEFAULT_TIMEOUT):
    """单源抽检 → 结果 dict。verdict 取值见 VERDICT_LABEL。"""
    r_ok, r_detail, r_ms = root_check(source, timeout)
    s_state, s_detail, s_ms = search_check(source, timeout)
    h_state, h_detail, h_ms = https_check(source, timeout)
    if not r_ok:
        verdict = "root_fail"
    elif h_state == "fail":
        verdict = "https_fail"
    elif s_state == "failed":
        verdict = "search_fail"
    elif s_state == "blocked":
        verdict = "search_blocked"
    else:
        verdict = "ok"   # 含 skip：根域可达，搜索模板无法静态构造
    return {
        "name": str(source.get("bookSourceName", "") or ""),
        "url": str(source.get("bookSourceUrl", "") or ""),
        "domain": extract_domain(str(source.get("bookSourceUrl", "") or "")),
        "verdict": verdict,
        "root": {"ok": r_ok, "detail": r_detail, "ms": r_ms},
        "https": {"state": h_state, "detail": h_detail, "ms": h_ms},
        "search": {"state": s_state, "detail": s_detail, "ms": s_ms},
    }


def summarize(rows):
    counts = {}
    for r in rows:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    return counts


def render_md(rows, counts, ts):
    lines = ["# 国内可达性抽检 %s" % ts, "",
             "共 %d 条：%s" % (len(rows), "，".join(
                 "%s %d" % (VERDICT_LABEL.get(k, k), counts.get(k, 0))
                 for k in ("ok", "root_fail", "https_fail", "search_fail", "search_blocked")
                 if counts.get(k))), ""]
    bad = [r for r in rows if r["verdict"] != "ok"]
    if not bad:
        lines.append("全部可达。")
        return "\n".join(lines) + "\n"
    lines += ["| 源 | 域名 | 判定 | 根域 | https | 搜索 |", "|---|---|---|---|---|---|"]
    for r in bad:
        h = r.get("https") or {"detail": "skip", "ms": 0}
        lines.append("| %s | %s | %s | %s %dms | %s %dms | %s %dms |" % (
            r["name"].replace("|", "/"), r["domain"],
            VERDICT_LABEL.get(r["verdict"], r["verdict"]),
            r["root"]["detail"], r["root"]["ms"],
            h["detail"], h["ms"],
            r["search"]["detail"], r["search"]["ms"]))
    return "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser(description="国内可达性抽检（直连，不走代理）")
    ap.add_argument("--sources", default=os.path.join(ROOT, "docs", "sources.json"))
    ap.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    ap.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    ap.add_argument("--limit", type=int, default=0, help="只抽前 N 条（0=全部）")
    ap.add_argument("--all", action="store_true", help="连可达的也打印")
    ap.add_argument("--out", default=os.path.join(ROOT, "out", "domestic_check"))
    args = ap.parse_args()

    if not os.path.exists(args.sources):
        print("找不到源文件: %s" % args.sources)
        return 1
    with open(args.sources, encoding="utf-8") as f:
        sources = json.load(f)
    if args.limit and args.limit > 0:
        sources = sources[:args.limit]

    proxy_env = [k for k in ("http_proxy", "https_proxy", "all_proxy",
                             "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
                 if os.environ.get(k)]
    if proxy_env:
        print("提示：检测到环境代理 %s，本脚本已强制直连（忽略代理）" % ",".join(proxy_env))
    print("开始抽检 %d 条（timeout=%ds, workers=%d）..." % (len(sources), args.timeout, args.workers))

    rows = []
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(check_one, s, args.timeout): i for i, s in enumerate(sources)}
        for fut in as_completed(futs):
            try:
                rows.append(fut.result())
            except Exception as e:  # 单条异常不影响整体
                src = sources[futs[fut]]
                rows.append({"name": str(src.get("bookSourceName", "")),
                             "url": str(src.get("bookSourceUrl", "")),
                             "domain": extract_domain(str(src.get("bookSourceUrl", ""))),
                             "verdict": "root_fail",
                             "root": {"ok": False, "detail": "error:%s" % type(e).__name__, "ms": 0},
                             "https": {"state": "skip", "detail": "not_run", "ms": 0},
                             "search": {"state": "skip", "detail": "not_run", "ms": 0}})
    rows.sort(key=lambda r: (r["verdict"] == "ok", r["verdict"]))

    counts = summarize(rows)
    print("\n汇总: " + "，".join(
        "%s %d" % (VERDICT_LABEL.get(k, k), counts[k])
        for k in ("ok", "root_fail", "https_fail", "search_fail", "search_blocked") if counts.get(k)))
    print("\n明细:")
    for r in rows:
        if r["verdict"] == "ok" and not args.all:
            continue
        print("  [%s] %-22s %-28s 根域=%s(%dms) https=%s 搜索=%s(%dms)" % (
            VERDICT_LABEL.get(r["verdict"], r["verdict"]), r["name"][:22], r["domain"],
            r["root"]["detail"], r["root"]["ms"],
            (r.get("https") or {}).get("detail", "skip"),
            r["search"]["detail"], r["search"]["ms"]))

    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    os.makedirs(args.out, exist_ok=True)
    jpath = os.path.join(args.out, "domestic_check-%s.json" % ts)
    mpath = os.path.join(args.out, "domestic_check-%s.md" % ts)
    with open(jpath, "w", encoding="utf-8") as f:
        json.dump({"at": ts, "sources": args.sources, "counts": counts, "rows": rows},
                  f, ensure_ascii=False, indent=2)
    with open(mpath, "w", encoding="utf-8") as f:
        f.write(render_md(rows, counts, ts))
    print("\n报告: %s\n      %s" % (jpath, mpath))
    return 0


if __name__ == "__main__":
    sys.exit(main())
