# -*- coding: utf-8 -*-
"""公共库：书源归一化、去重哈希、搜索 URL 构造、编码解码。

复用 book-source-validator/scripts/step4_search.py 的 parse_search_url 与
decode_body 思路，改为独立可复用函数；不修改技能原文件。
纯标准库，Python 3.8+。
"""
import concurrent.futures
import hashlib
import json
import os
import re
import ssl
import urllib.error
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


ROOT_TIMEOUT_SEC = 5
ROOT_PRECHECK_WORKERS = 8
_ROOT_UA = "Mozilla/5.0 (compatible; BookSourceProbe/1.0)"


def root_reachable(url, timeout=ROOT_TIMEOUT_SEC):
    """探测 bookSourceUrl 主域是否可达。返回 (ok: bool, reason: str)。

    只拦明确失效（5xx / 网络错误 / 超时）；4xx 与 301/302 跳转视为可达。
    2026-12-31 从 make_probe_input 迁入 lib，供 06_pool.plan 出队前预筛共用；
    单测可 mock urllib.request.urlopen 或本函数，不真发网络请求。
    """
    host = extract_domain(url)
    if not host:
        return False, "no_domain"
    m = re.match(r"https?://", str(url), re.I)
    scheme = m.group(0).lower() if m else "http://"
    target = scheme + host + "/"
    req = Request(target, headers={"User-Agent": _ROOT_UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            code = resp.getcode()
            if code is None or code < 500:
                return True, "ok"
            return False, "http_%d" % code
    except urllib.error.HTTPError as e:
        if 400 <= e.code < 500:
            return True, "http_%d" % e.code
        return False, "http_%d" % e.code
    except Exception as e:
        return False, "error:%s" % type(e).__name__


def root_reachable_many(urls, workers=ROOT_PRECHECK_WORKERS, timeout=ROOT_TIMEOUT_SEC):
    """并发探测一组 URL 的根域可达性，返回 {url: (ok, reason)}。

    8 线程 + 5s 超时：把 100 条候选的串行 8s 超时（~150s）压到 ~20-30s。
    """
    uniq = list(dict.fromkeys(str(u or "") for u in urls))
    if not uniq:
        return {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        results = list(ex.map(lambda u: root_reachable(u, timeout), uniq))
    return dict(zip(uniq, results))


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


def compute_need(state_path, pool_path, target=150, trigger=90):
    """计算本轮需要补采多少条候选（spec §7 步骤②）。

    可用条数 = 候选池里未被 scanned/pool/retired 命中的条数。
    available >= trigger → need=0（够一轮探测，不采集）
    否则 need = target − available

    水位 2026-12-31 抬到 150/90：D1 根域门禁前置后每轮预筛出队约 82 条
    （凑 50 个可达新源，实测可达率 ~61%），旧 100/50 会让候选池长期贴着
    5~18 条、每天触发补采且可达率一跌破 50% 就凑不满 50 个新源。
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


# 站点指纹（2026-12-21 同源多域名去重）：抓「同一运营主体的域名变体」——
# rulianshi.cn/.cc/.org 二级主体都是 rulianshi，规则逐字相同 → 指纹相同 → 只留一条。
# 关键：必须保留「域名主体」做锚，不能把 host 全抹成占位符，否则所有用同一套通用
# 规则的站（a.com / b.com）都会被误判同源，比漏网更糟。
_SITE_HOST_RE = re.compile(r"(https?://)([A-Za-z0-9.\-]+)", re.I)


def site_domain_key(url):
    """取域名主体作站点锚点：去 www、去末段 TLD、取最右一段。

    rulianshi.cn/.cc/.org → rulianshi；m.yiqushuku.com → yiqushuku。
    取不到返回空串。
    """
    host = extract_domain(url).lower()
    if not host:
        return ""
    parts = [p for p in host.split(".") if p]
    # 去 www 前缀
    while parts and parts[0] in ("www", "m", "wap"):
        parts.pop(0)
    if len(parts) < 2:
        return parts[0] if parts else ""
    # 去末段 TLD（含 com.cn / co.jp 这类：倒数第二段也是后缀时再退一段）
    tld2 = {"com", "net", "org", "gov", "edu", "co"}
    if len(parts) >= 3 and parts[-2] in tld2:
        return parts[-3]
    return parts[-2]


def site_fingerprint(source):
    """站点指纹 = 域名主体锚点 + 规则字段（规则内 URL 的 host 归一到锚点）。

    同一主体的域名变体（主体相同 + 规则相同）→ 指纹相同；
    不同主体或规则不同 → 指纹不同，不会误伤「同模板不同站」。
    返回空串表示源不足以算指纹（调用方应跳过去重判定）。
    """
    anchor = site_domain_key(source.get("bookSourceUrl", ""))
    if not anchor:
        return ""
    obj = {"_site": anchor}
    for k in CONTENT_FIELDS:
        v = source.get(k)
        if v in (None, "", [], {}):
            continue
        s = re.sub(r"\s+", "", str(v))
        # 规则里出现的 URL host：归一到锚点，让 .cc/.org 内部 URL 也不造成差异。
        s = _SITE_HOST_RE.sub(lambda m: m.group(1) + anchor, s)
        obj[k] = s
    if len(obj) < 2:  # 只有锚点、没有任何规则字段
        return ""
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


# ---- 候选池入池真值判定（2026-12-19 用户方案1：fill 与 normalize 共用一处）----
# 背景：此前 collect_fill 用「去重+跨轮剔+成人过滤」粗筛判断缺口是否补满，
# 但 normalize 入池还要过 bookSourceType/domain/黑名单/已知平台/risk_scan，
# 两处口径不一致。实测 run 50338617868：粗筛 106 条以为够了，精筛只留 4 条。
# 以下函数是从 02_normalize 迁入的单一真值，两处共用，避免再漂移。

_LIB_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SEED_LOCAL_SKILL = os.path.join(
    os.path.expanduser("~"), ".workbuddy", "skills", "book-source-validator",
    "scripts", "blacklist.py")
SEED_REPO = os.path.join(_LIB_ROOT, "conf", "blacklist_seeds.txt")
ADULT_FILTER = os.path.join(_LIB_ROOT, "conf", "adult_filter.txt")

# 已知平台（阅读 APP 内置，不需要自建源）——与技能 is_known_platform 对齐。
KNOWN_PLATFORMS = (
    "qidian.com", "qq.com", "yuewen.com", "tom.com", "jd.com", "dangdang.com",
    "douban.com", "zhihu.com", "weixin.qq.com", "xiaomi.com", "baidu.com",
)
RISK_HEADER = re.compile(r"cookie|authorization|token|bearer", re.I)
DANGEROUS_FIELDS = ("jsLib", "loginUi", "loginCheckJs")

# 成人分组标签规则（从 02_normalize 迁入，真值唯一）
WEAK_GROUP = re.compile(r"涩|🔞|成人|r18|敏感资源|绅士|刘备|里番|禁书|肉文|po18|海棠|废文", re.I)
EXACT_GROUP = {"h", "h+sp", "hsp", "18", "18+", "18禁", "r18", "成人", "皇叔"}
GROUP_SEP = re.compile(r"[,，;；|/、\s]+")

# 耽美/百合主向站判定（2026-12-29 用户定案：综合站不动，只剔主向站）
ADULT_CATEGORY_RE = re.compile(r"耽美|百合")
ADULT_CATEGORY_MIN_HITS = 2     # 分类标题命中数下限（综合站只挂 1 个入口）
ADULT_CATEGORY_RATIO = 0.05     # 命中所占分类总数比例下限（256文学 3/596=0.5% 不命中）


def load_seed_blacklist():
    """合并仓库内 conf 种子 + 本地技能 blacklist.py（只读抽取）。"""
    domains = set()
    if os.path.exists(SEED_REPO):
        try:
            for line in open(SEED_REPO, encoding="utf-8"):
                d = line.strip().lower()
                if d and not d.startswith("#") and "." in d and " " not in d:
                    domains.add(d)
        except Exception:
            pass
    if os.path.exists(SEED_LOCAL_SKILL):
        try:
            text = open(SEED_LOCAL_SKILL, encoding="utf-8").read()
            for m in re.finditer(r"""['"]([a-z0-9][a-z0-9.\-]*\.[a-z]{2,})['"]""", text, re.I):
                d = m.group(1).lower()
                if "." in d and not d.startswith("http"):
                    domains.add(d)
        except Exception:
            pass
    return domains, bool(domains)


def load_adult_patterns():
    """读 conf/adult_filter.txt 里的正则（# 注释、空行忽略）。"""
    pats = []
    if os.path.exists(ADULT_FILTER):
        for line in open(ADULT_FILTER, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#"):
                pats.append(line)
    return pats


def is_known_platform(domain):
    return any(domain.endswith(k) for k in KNOWN_PLATFORMS)


def is_blacklisted_domain(domain, seeds):
    return any(domain == b or domain.endswith("." + b) for b in seeds)


def _category_titles(s):
    """取 exploreUrl 里的分类标题（title 字段）。exploreUrl 可能是 JSON 字符串或 list。"""
    eu = s.get("exploreUrl")
    if not eu:
        return []
    if not isinstance(eu, str):
        try:
            eu = json.dumps(eu, ensure_ascii=False)
        except Exception:
            eu = str(eu)
    return re.findall(r'"title"\s*:\s*"([^"]*)"', eu)


def is_adult_source(s, pats):
    """(是否成人源, 命中证据)。名称+URL 强规则，分组弱规则，或分类主向兜底。

    分类兜底（2026-12-29 用户定案）：名称不含词的站，看 exploreUrl 分类标题里
    「耽美」「百合」的占比——命中 >=2 个且占比 >=5% 判为耽美/百合主向站。
    综合站只挂 1 个「耽美」分类入口（命中 1 个）或超大分类站占比极低 → 不命中。
    """
    blob = (str(s.get("bookSourceName", "") or "") + " " +
            str(s.get("bookSourceUrl", "") or "")).lower()
    for p in pats:
        if re.search(p, blob, re.I):
            return True, "adult_pattern:" + p
    grp = str(s.get("bookSourceGroup", "") or "")
    if grp:
        for tag in GROUP_SEP.split(grp):
            tag = tag.strip()
            if not tag:
                continue
            if tag.lower() in EXACT_GROUP:
                return True, "adult_group:" + tag
            m = WEAK_GROUP.search(tag)
            if m:
                return True, "adult_group:" + m.group(0)
    titles = _category_titles(s)
    if len(titles) >= ADULT_CATEGORY_MIN_HITS:
        hits = sum(1 for t in titles if ADULT_CATEGORY_RE.search(t))
        if hits >= ADULT_CATEGORY_MIN_HITS and hits / len(titles) >= ADULT_CATEGORY_RATIO:
            return True, "adult_category:耽美百合%d/%d" % (hits, len(titles))
    return False, ""


def risk_scan_source(s):
    """静态字段风险扫描，返回 (risk_level, findings[])。"""
    findings = []
    for f in DANGEROUS_FIELDS:
        if str(s.get(f, "") or "").strip():
            findings.append({"rule_id": "L1_DANGEROUS_FIELD", "field": f,
                             "evidence": str(s.get(f))[:120]})
    hdr = str(s.get("header", "") or "")
    if RISK_HEADER.search(hdr):
        findings.append({"rule_id": "L1_CREDENTIAL_HEADER", "field": "header",
                         "evidence": hdr[:120]})
    joined = " ".join(str(s.get(k, "") or "") for k in CONTENT_FIELDS)
    for pat, rid in (
        (r"getCookie", "L2_COOKIE_READ"),
        (r"startBrowser", "L2_START_BROWSER"),
        (r"webView", "L2_WEBVIEW"),
        (r"base64Decode|aesDecodeToString", "L2_DECODE"),
        (r"\beval\s*\(", "L2_EVAL"),
    ):
        if re.search(pat, joined, re.I):
            findings.append({"rule_id": rid, "evidence": "matched pattern " + pat})
    if findings:
        return "quarantine", findings
    return "clean", findings


def static_pool_ok(s, seeds, adult_pats):
    """单条源静态可入池判定（不含 risk_scan、不含跨条 sid 去重）。

    返回 (ok, reason)。normalize 逐条段用它做静态关卡；因 normalize 保留
    quarantine 进 candidates 的既有语义（仅在入池段剔除），risk 判定单独调
    risk_scan_source。fill 侧直接用下面的 pool_eligible（含 risk）。
    """
    if not isinstance(s, dict):
        return False, "skip_nonobj"
    if str(s.get("bookSourceType", "0")) not in ("0", ""):
        return False, "skip_type"
    adult, _ = is_adult_source(s, adult_pats)
    if adult:
        return False, "adult_filtered"
    url = str(s.get("bookSourceUrl", "") or "").strip()
    domain = extract_domain(url)
    if not domain:
        return False, "no_domain"
    if is_blacklisted_domain(domain, seeds):
        return False, "blacklist"
    if is_known_platform(domain):
        return False, "known_platform"
    return True, "ok"


def pool_eligible(s, seeds, adult_pats):
    """单条源能否进候选池的真值判定（fill 停止条件用）。

    覆盖 normalize 逐条段全部静态关卡 + risk_scan clean；不含跨条去重
    （那是调用方 dedupe_sources/exclude_known 的职责）。
    返回 (ok, reason)。
    """
    ok, reason = static_pool_ok(s, seeds, adult_pats)
    if not ok:
        return False, reason
    risk, _ = risk_scan_source(s)
    if risk != "clean":
        return False, "risk_quarantine"
    return True, "ok"
