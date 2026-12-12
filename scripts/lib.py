# -*- coding: utf-8 -*-
"""公共库：书源归一化、去重哈希、搜索 URL 构造、编码解码。

复用 book-source-validator/scripts/step4_search.py 的 parse_search_url 与
decode_body 思路，改为独立可复用函数；不修改技能原文件。
纯标准库，Python 3.8+。
"""
import hashlib
import json
import os
import re
import ssl
import urllib.parse
from urllib.request import Request, build_opener, HTTPSHandler, ProxyHandler

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36")

# 运行产物根目录：CI 上设 LEGADO_SY_RUNS_DIR=<workspace>/runs；本地默认走 WorkSync 产物目录。
# 所有脚本统一调用本函数，避免把 D:\WorkSync 绝对路径写死导致 CI 上写飞。
def runs_root():
    env = os.environ.get("LEGADO_SY_RUNS_DIR")
    if env:
        return os.path.abspath(env)
    here = os.path.dirname(os.path.abspath(__file__))
    repo = os.path.dirname(here)
    return os.path.abspath(os.path.join(
        repo, os.pardir, os.pardir, "WorkSync", "projects", "legado-sy", "runs"))


def run_dir(run_id):
    return os.path.join(runs_root(), run_id)

_ssl_ctx = ssl.create_default_context()
_ssl_ctx.check_hostname = False
_ssl_ctx.verify_mode = ssl.CERT_NONE
# 探测书源用：跳过证书校验、不走代理（对齐 legado 行为）
DIRECT = build_opener(ProxyHandler({}), HTTPSHandler(context=_ssl_ctx))
# 抓公开网页（如豆瓣书单）用：尊重系统/环境代理，适配本机与 CI 两种环境
from urllib.request import build_opener as _bo
SYSTEM_OPENER = _bo()

# 整理者尾标：##@遇知 / #妍希 / 已整理 / @某某 等
_TAIL_MARKS = re.compile(
    r"(?:\s*(?:##?|＃＃?|@)\s*[^\s/#@]{1,20}|\s*已整理|\s*整理)\s*$"
)


def extract_domain(url):
    """取主域名（小写，去掉 # 后的注释、去掉端口）。"""
    if not url:
        return ""
    u = str(url).split("#")[0].strip()
    m = re.match(r"https?://([^/:]+)", u, re.I)
    return m.group(1).lower() if m else ""


def normalize_url(url):
    """归一化书源 URL 作为去重主键基础。"""
    if not url:
        return ""
    u = str(url).split("#")[0].strip()
    u = re.sub(r"^https?://", "", u, flags=re.I)
    u = u.rstrip("/")
    u = _TAIL_MARKS.sub("", u)
    try:
        p = urllib.parse.urlsplit("http://" + u)
        q = urllib.parse.parse_qsl(p.query, keep_blank_values=True)
        q = [(k, v) for k, v in q
             if k.lower() not in ("utm_source", "utm_medium", "utm_campaign",
                                  "from", "ref", "t", "timestamp")]
        path = "" if p.path in ("", "/") else p.path
        u = p.netloc.lower() + path
        if q:
            u += "?" + urllib.parse.urlencode(q)
    except Exception:
        u = u.lower()
    return u.strip()


def source_id(url):
    return hashlib.sha256(normalize_url(url).encode("utf-8")).hexdigest()[:16]


# 候选层级权重（用户 2026-12-12 定）：越小越先探。唯一真值，06_pool 排序与
# collect_yiove 去重时的层级升级都读这里，避免两处常量漂移。
# 依据各来源历史通过率：yck 11.9% >> pages 6% > other 1.2% > premium 0.5%。
TIER_RANK = {
    "fill": 0,       # 候选池缺口采集（2026-12-12）：按日期新+下载量高，含新包与库存
    "fresh": 0,      # 本周新合集：还没失效，通过率最高
    "backlog": 1,    # 2026 库存包（按日期新→下载量高依次消化）
    "pages": 2,      # yiove 日更前 5 页
    "baseline": 3,   # 老静态基线
    "other": 4,      # yiove 普通合集 / 种子
    "premium": 9,    # 大合集精选：0.5% 通过率，垫底兜底
}


def tier_rank(tier):
    """层级 → 权重；未知层级按 other 处理。"""
    return TIER_RANK.get(str(tier or "other"), TIER_RANK["other"])


# ---- 跨轮去重共享判定（候选池方案 §4.3，唯一真值）----
# 采集端算缺口、normalize 入池、plan 探测过滤，三处必须用同一套判定。
# 任何一处另起炉灶都会出现「采集说够、plan 说不够」的错配。

def load_known(state):
    """从 pool state 提取历史已知集合：(source_ids, content_hashes)。

    state 为 dict（pool.json 内容）。三类来源合并：
      scanned_ids（已探测） ∪ pool[].source_id（在池） ∪ retired（已淘汰，dict 取 key 或 list）
    """
    if not isinstance(state, dict):
        return set(), set()
    ids = set()
    hashes = set()
    for sid in state.get("scanned_ids") or []:
        if sid:
            ids.add(str(sid))
    for p in state.get("pool") or []:
        if isinstance(p, dict):
            if p.get("source_id"):
                ids.add(str(p["source_id"]))
            if p.get("content_hash"):
                hashes.add(str(p["content_hash"]))
    retired = state.get("retired") or {}
    if isinstance(retired, dict):
        ids.update(str(k) for k in retired if k)
    elif isinstance(retired, list):
        ids.update(str(x) for x in retired if x)
    return ids, hashes


def load_known_from_file(path):
    """读 pool.json 文件 → (ids, hashes)；缺失/损坏返回空集，不报错。"""
    if not path or not os.path.exists(path):
        return set(), set()
    try:
        with open(path, "r", encoding="utf-8") as f:
            state = json.load(f)
    except Exception:
        return set(), set()
    return load_known(state)


def is_known_source(rec, known):
    """判定候选记录是否已见过：source_id 或 content_hash 任一命中即为已知。

    rec 为 dict（normalize 后的候选，或 raw source），known 为 (ids, hashes) 二元组。
    """
    ids, hashes = known
    sid = str(rec.get("source_id") or "")
    chash = str(rec.get("content_hash") or "")
    if sid and sid in ids:
        return True
    if chash and chash in hashes:
        return True
    return False


def probeable(rec):
    """候选是否可被 plan 探测：risk_level=clean 且 source.searchUrl 非空。

    compute_need 算可用数、06_pool.plan 选源必须用同一判定（spec §4.3 单一真值）。
    """
    if not isinstance(rec, dict) or rec.get("risk_level") != "clean":
        return False
    src = rec.get("source")
    return bool(isinstance(src, dict) and src.get("searchUrl"))


def compute_need(state_path, pool_path, target=100, trigger=50):
    """计算本轮需要补采多少条候选（spec §7 步骤②）。

    可用条数 = 候选池里未被 scanned/pool/retired 命中的条数。
    available >= trigger → need=0（够一轮探测，不采集）
    否则 need = target − available
    """
    known = load_known_from_file(state_path)
    available = 0
    if pool_path and os.path.exists(pool_path):
        try:
            with open(pool_path, "r", encoding="utf-8") as f:
                for line in f:
                    if not line.strip():
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    if probeable(rec) and not is_known_source(rec, known):
                        available += 1
        except Exception:
            pass
    if available >= trigger:
        return 0
    return max(0, target - available)


CONTENT_FIELDS = (
    "ruleSearch", "ruleBookInfo", "ruleToc", "ruleContent",
    "searchUrl", "exploreUrl", "header", "jsLib", "ruleExplore",
    "loginCheckJs", "bookUrlPattern",
)


def content_hash(source):
    """规范化规则字段集合的哈希，用于抓「换皮/改名复用」。"""
    obj = {}
    for k in CONTENT_FIELDS:
        v = source.get(k)
        if v not in (None, "", [], {}):
            obj[k] = re.sub(r"\s+", "", str(v))
    blob = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def parse_search_url(source, keyword):
    """解析 searchUrl 模板，返回 (url, method, body) 或 None。
    支持普通 URL / URL,{json配置} / {{key}} / {{page}}；动态 JS / webView 返回 None。
    """
    search_url = str(source.get("searchUrl", "") or "").strip()
    if not search_url or re.match(r"^(@js|js:|<js>|JS:)", search_url):
        return None
    method, body = "GET", None
    m = re.search(r",\s*(\{.*\})\s*$", search_url, re.S)
    if m:
        try:
            cfg = json.loads(m.group(1))
            if isinstance(cfg, dict):
                if str(cfg.get("method", "GET")).upper() in ("GET", "POST"):
                    method = str(cfg["method"]).upper()
                if cfg.get("body"):
                    body = str(cfg["body"])
                if cfg.get("webView"):
                    return None
        except Exception:
            pass
        search_url = search_url[:m.start()].strip()

    # 保护 {{key}} 与 {{page}}，移除其余 JS 模板块
    def _protect(text):
        text = re.sub(r"\{\{key\}\}", "\x00KEY\x00", text, flags=re.I)
        text = re.sub(r"\{\{page[^}]*\}\}", "\x00PAGE\x00", text, flags=re.I)
        return text

    def _restore(text):
        return text.replace("\x00KEY\x00", "{{key}}").replace("\x00PAGE\x00", "{{page}}")

    search_url = _protect(search_url)
    if body:
        body = _protect(body)
    search_url = re.sub(r"\{\{.*?\}\}", "", search_url, flags=re.S)
    search_url = search_url.replace("\n", "").replace("\r", "").strip()
    search_url = _restore(search_url)
    if body:
        body = _restore(body)
    if "{{key}}" not in search_url and (body is None or "{{key}}" not in body):
        return None

    keyword_enc = urllib.parse.quote(keyword)
    search_url = search_url.replace("{{key}}", keyword_enc)
    search_url = re.sub(r"\{\{page[^}]*\}\}", "1", search_url)
    if body:
        body = body.replace("{{key}}", urllib.parse.quote_plus(keyword))
        body = re.sub(r"\{\{page[^}]*\}\}", "1", body)
    # 替换 key/page 后若仍有 {{...}} 残留（其他 JS 模板），无法可靠构造
    if re.search(r"\{\{", search_url) or (body and re.search(r"\{\{", body)):
        return None

    base = str(source.get("bookSourceUrl", "")).split("#")[0].strip()
    if not base.startswith("http"):
        base = "http://" + base
    if search_url.startswith("http"):
        full = search_url
    else:
        full = base.rstrip("/") + "/" + search_url.lstrip("/")
    return full, method, body


def decode_body(raw, headers):
    """智能解码：header charset → meta charset → utf8 → gb18030。"""
    if not raw:
        return ""
    try:
        m = re.search(r"charset=([\w-]+)", headers.get("Content-Type", "") or "", re.I)
        if m:
            try:
                return raw.decode(m.group(1), errors="ignore")
            except Exception:
                pass
    except Exception:
        pass
    try:
        m = re.search(r'charset=["\']?([\w-]+)', raw[:4096].decode("ascii", errors="ignore"), re.I)
        if m:
            try:
                return raw.decode(m.group(1), errors="ignore")
            except Exception:
                pass
    except Exception:
        pass
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gb18030", errors="ignore")


def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def dump_json(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)


def dump_jsonl(path, rows):
    with open(path, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def load_jsonl(path):
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def apply_measured_respond_time(source, respond_ms):
    """把探测实测响应时间写回书源 respondTime（毫秒，legado 原生字段）。

    历史问题：导出链路（05_export / 06_pool）此前全量透传上游原始 respondTime，
    探测实测的 respond_time_ms 从没写回，页面上的秒数与「待复测」都是陈旧/失实数据。

    只在实测值有效（能转成正整数）时覆盖：
    - None / 0 / 负数 / 非数字 → 保持原值不动。0 表示"没测到"，若写成 0，
      页面会显示成 0s 最快，比「待复测」更误导。
    返回是否写入。
    """
    try:
        ms = int(respond_ms)
    except (TypeError, ValueError, OverflowError):
        return False
    if ms <= 0:
        return False
    source["respondTime"] = ms
    return True
