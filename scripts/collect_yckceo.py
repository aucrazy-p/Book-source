# -*- coding: utf-8 -*-
"""从 yckceo 书源站采集「精选/校验/大数量」合集，产出一份可提交的静态基线。

数据源（实测 2026-11-20 可用，服务端渲染 + 官方 JSON 直链）：
  列表页  https://www.yckceo.com/yuedu/shuyuans/index.html?page=N
  合集JSON https://www.yckceo.com/yuedu/shuyuans/json/id/<id>.json   → 标准 legado 数组

设计（用户 2026-11-20 定）：
- 只抓第 1 页（--pages 1），不抓全部 9 页
- 只挑「精选 / 精品 / 校验 / 大数量」合集，小包（<50 条）排除
- 三级去重复用 lib.source_id / lib.content_hash，与 02_normalize 同口径
- 成人过滤「严格」：组标签整组剔除 + 名称/URL/备注四字段强规则
        
产物：conf/yck_baseline.json.gz，结构与 conf/candidate_seed.json.gz 完全一致，
由 collect_yiove.py 的 merge_yck_baseline() 在每轮采集时合并进候选池（daily.yml 零改动）。

用法：
  python scripts/collect_yckceo.py                          # 抓第1页，落 conf/yck_baseline.json.gz
  python scripts/collect_yckceo.py --pages 1 --top 10 --dry-run
  python scripts/collect_yckceo.py --out out/seeds/tmp.json.gz
"""
import gzip
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from urllib.error import HTTPError
from urllib.request import Request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

sys.path.insert(0, HERE)
from lib import SYSTEM_OPENER, UA, decode_body, dump_json   # noqa: E402
import lib as _lib                                          # noqa: E402

# 镜像（2026-12-12 实测）：yckceo.com 本机 SSL 全挂（schannel 握手失败 +
# python UNEXPECTED_EOF），yck2027.vip / yck2026.fun 数据完全一致、可直连。
# 两站都有间歇性 TLS 断连，靠 HOSTS 轮转 + 重试兜底。
HOSTS = ["https://www.yck2026.fun", "https://www.yck2027.vip"]
LIST_PATH = "/yuedu/shuyuans/index.html?page=%d"
JSON_PATH = "/yuedu/shuyuans/json/id/%s.json"
LIST_URL = HOSTS[0] + LIST_PATH          # 兼容旧接口
JSON_URL = HOSTS[0] + JSON_PATH
DEFAULT_OUT = os.path.join(ROOT, "conf", "yck_baseline.json.gz")
DEFAULT_SEEN = os.path.join(ROOT, "conf", "yck_seen.json")

REQUEST_DELAY = 0.8
RETRIES = 3        # 站点 TLS 抖动明显：3 次重试（共 4 次尝试）实测 100% 成功
TIMEOUT = 40

# 合集标题筛选：精选类关键词
TITLE_KEYWORD = re.compile(r"精选|精品|校验|优选|去重|无18\+|去马|精简")
# 标题自带条数的下限：低于此值的明确小包直接排除（"21精选书源"）
MIN_TITLE_HINT = 50
# 下载后按真实条数二次过滤（标题无数字的包只能下载后判）
DEFAULT_MIN_SOURCES = 100

# ---- 严格成人过滤 ----------------------------------------------------------
# 中文/emoji 敏感词：四个字段全扫（名称/URL/备注/分组）
STRICT_CN = re.compile(
    r"里番|禁书|肉文|肉书|步兵|无码|无修|工口|エロ|福利姬|约炮|黄文|h漫|本子|"
    r"色情|情色|成人|r18|18禁|涩|🔞|敏感资源|绅士|刘备",
    re.I)
# 英文缩写：只扫名称/URL/分组，**绝不扫 bookSourceComment**
# —— 备注里常写 java.ajax() / java.md5Encode() 等规则说明，"jav" 会大面积误杀正常源
# 名称/分组按词边界（避免 java 之类误伤）；URL 按子串（javbus.com 这类连写域名必须命中）
STRICT_EN_TEXT = re.compile(r"(?<![a-z])jav(?![a-z])|(?<![a-z])av(?![a-z])", re.I)
STRICT_EN_URL = re.compile(r"jav|(?<![a-z])av(?![a-z])", re.I)
CN_FIELDS = ("bookSourceName", "bookSourceUrl", "bookSourceComment", "bookSourceGroup")
EN_TEXT_FIELDS = ("bookSourceName", "bookSourceGroup")

_normalize = None


def _normalize_mod():
    """惰性加载 02_normalize（文件名以数字开头，不能直接 import）。"""
    global _normalize
    if _normalize is None:
        import importlib.util
        path = os.path.join(HERE, "02_normalize.py")
        spec = importlib.util.spec_from_file_location("normalize_mod", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _normalize = mod
    return _normalize


def http_get_text(url):
    """GET 文本；失败返回 None。"""
    for attempt in range(RETRIES + 1):
        try:
            req = Request(url, headers={"User-Agent": UA, "Accept": "text/html,application/json"})
            resp = SYSTEM_OPENER.open(req, timeout=TIMEOUT)
            return decode_body(resp.read(16 * 1024 * 1024), resp.headers)
        except (HTTPError, Exception):
            if attempt < RETRIES:
                time.sleep(1.5)
    return None


def http_get_json(url):
    text = http_get_text(url)
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        return None


def parse_list_page(html):
    """从列表页提取 [(id, 标题)]，按出现顺序、按 id 去重。"""
    out, seen = [], set()
    for m in re.finditer(r"/yuedu/shuyuans/content/id/(\d+)\.html\"[^>]*>([^<]{0,160})", html or ""):
        cid, title = m.group(1), _unescape(m.group(2))
        if cid in seen:
            continue
        seen.add(cid)
        out.append((cid, title.strip()))
    return out


def _unescape(s):
    try:
        from html import unescape
        return unescape(s)
    except Exception:
        return s


def numeric_hint(title):
    """从标题抽「条数」提示值：优先 N万，其次最大数字；日期数字不计。"""
    t = title or ""
    m = re.search(r"(\d+(?:\.\d+)?)\s*万", t)
    if m:
        return int(float(m.group(1)) * 10000)
    t2 = re.sub(r"\d+\s*[年月日]", "", t)          # 去掉 2026年11月07日
    nums = [int(x) for x in re.findall(r"\d+", t2)]
    return max(nums) if nums else 0


def pick_collections(items, top=10):
    """精选类合集筛选：大数量包 或 无数字的精选包，排除小包与泛泛标题。"""
    picked = []
    for cid, title in items:
        hint = numeric_hint(title)
        if hint >= MIN_TITLE_HINT:
            picked.append((cid, title))
        elif hint == 0 and TITLE_KEYWORD.search(title):
            picked.append((cid, title))
        if len(picked) >= top:
            break
    return picked


def dedupe_sources(rows):
    """两级去重：source_id（归一化后含 host+path，抓同站换皮） → content_hash（抓改名复用）。"""
    step1 = {}
    for s in rows:
        if not isinstance(s, dict) or not s.get("searchUrl"):
            continue
        key = _lib.source_id(s.get("bookSourceUrl") or "")
        if not key:
            continue
        step1.setdefault(key, s)
    step2 = {}
    for s in step1.values():
        step2.setdefault(_lib.content_hash(s), s)
    return list(step2.values())


def filter_adult(rows, strict=True):
    """成人过滤（strict 默认开）：组标签整组剔除 + 四字段强规则。

    返回 (kept, dropped)，dropped 元素为 (source, reason)。
    """
    mod = _normalize_mod()
    pats = mod.load_adult_patterns()
    kept, dropped = [], []
    for s in rows:
        hit, ev = mod.is_adult(s, pats)
        if hit:
            dropped.append((s, ev))
            continue
        if strict:
            cn = " ".join(str(s.get(f) or "") for f in CN_FIELDS)
            m = STRICT_CN.search(cn)
            if m:
                dropped.append((s, "strict_adult:" + m.group(0)))
                continue
            en = " ".join(str(s.get(f) or "") for f in EN_TEXT_FIELDS)
            m = STRICT_EN_TEXT.search(en)
            if m:
                dropped.append((s, "strict_adult:" + m.group(0)))
                continue
            m = STRICT_EN_URL.search(str(s.get("bookSourceUrl") or ""))
            if m:
                dropped.append((s, "strict_adult_url:" + m.group(0)))
                continue
        kept.append(s)
    return kept, dropped


def build_payload(sources, provenance, run_id):
    blob = json.dumps(sources, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return {
        "run_id": run_id,
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "upstream": "yckceo",
        "strategy": "manual_one_shot_top_collections",
        "source_count": len(sources),
        "sha256": hashlib.sha256(blob).hexdigest()[:16],
        "provenance": provenance,
        "sources": sources,
    }


# ===========================================================================
# 日更模式（2026-12-12 用户定）：backlog 消化前两页 2026 库存，fresh 追周一新包
# ---------------------------------------------------------------------------
# 与上面一次性 baseline 的区别：
#   - 按「源条数额度」取批，不按包数（包从 3 条到 6400 条，包数无意义）
#   - 列表页「源数量:NNN」标签 = 真实条数（15/15 抽测吻合），不用下载就能筛
#   - seen.json 记录已抓合集 id，天然断点续跑，重跑不重复下载
#   - 双 host 轮转，单 host TLS 抖动时自动切换
# ===========================================================================

# 纯成人包标题预过滤：命中就整包跳过（省下载额度）。
# 只收「明确纯成人」信号；"含 18+" 这类混装包放行，交给内容层严格过滤。
ADULT_TITLE_RE = re.compile(r"纯\s*18|十八禁|色色|里番|肉文|工口|🔞|涩涩|绅士资源", re.I)

# 单包允许超出额度比例：避免 6400 条的大包永远排不进批次
QUOTA_OVERFLOW = 1.5


def parse_cards(html):
    """解析列表页卡片 → [{id,title,count,dl,date_text,date}]。

    count 取「源数量:NNN」标签而不是标题数字 —— 标题里的数字是噪音
    （1277 标「260917小说源」实际只有 225 条，1323 标「17844极乐AI」实际 3 条）。
    """
    out = []
    for block in re.split(r'(?=/yuedu/shuyuans/content/id/\d+\.html")', html or "")[1:]:
        m = re.match(r'/yuedu/shuyuans/content/id/(\d+)\.html"[^>]*>([^<]{0,200})', block)
        if not m:
            continue
        cid, title = m.group(1), _unescape(m.group(2)).strip()
        cnt = re.search(r"源数量[：:]\s*(\d+)", block)
        dl = re.search(r"下载[：:]\s*(\d+)", block)
        dt = re.search(r'm-right"[^>]*>([^<]{1,24})<', block)
        date_text = dt.group(1).strip() if dt else ""
        out.append({
            "id": cid, "title": title,
            "count": int(cnt.group(1)) if cnt else 0,
            "dl": int(dl.group(1)) if dl else 0,
            "date_text": date_text,
            "date": parse_date(date_text),
        })
    return out


def parse_date(text):
    """日期标签 → (月, 日) 排序键。相对时间（N小时前/N天前）返回 (13, 0) 排最前。

    列表页只有 MM/DD（当年），p1/p2 全为当年合集，故不处理跨年。
    """
    t = (text or "").strip()
    if not t:
        return (0, 0)
    if "前" in t:
        return (13, 0)
    m = re.match(r"(\d{1,2})/(\d{1,2})", t)
    if m:
        return (int(m.group(1)), int(m.group(2)))
    m = re.search(r"(\d{1,2})月(\d{1,2})日", t)
    if m:
        return (int(m.group(1)), int(m.group(2)))
    return (0, 0)


def adult_title_blocked(title):
    """标题是否明确是纯成人包（整包跳过，不占额度）。"""
    return bool(ADULT_TITLE_RE.search(title or ""))


def _selectable(cards, seen):
    return [c for c in cards
            if c["id"] not in seen and c["count"] > 0
            and not adult_title_blocked(c["title"])]


def pick_backlog(cards, quota=6000, max_packs=12, seen=None):
    """库存批：按日期新→下载量高排序，累计条数到 quota（可超 1.5 倍）或包数满为止。

    小包靠下载量顶到前面时由 max_packs 兜住请求数；大包靠 quota 兜住流量。
    """
    cand = sorted(_selectable(cards, seen or set()),
                  key=lambda c: (-c["date"][0], -c["date"][1], -c["dl"]))
    picked, acc = [], 0
    for c in cand:
        if len(picked) >= max_packs:
            break
        # 超大单包（> quota×1.5）直接跳过：否则一个巨包会把额度一次吃光，
        # 后面更优质的小包一个都进不来。全部候选都超大时退化为取最小的那个。
        if c["count"] > quota * QUOTA_OVERFLOW:
            continue
        if acc + c["count"] > quota * QUOTA_OVERFLOW:
            break
        picked.append(c)
        acc += c["count"]
        if acc >= quota:
            break
    if not picked and cand:
        picked = [min(cand, key=lambda c: c["count"])]
    return picked


def pick_fresh(cards, limit=20, seen=None):
    """增量批：按日期近→下载量高取前 limit 个未抓合集。"""
    cand = sorted(_selectable(cards, seen or set()),
                  key=lambda c: (-c["date"][0], -c["date"][1], -c["dl"]))
    return cand[:limit]


def sort_cards_for_fill(cards, seen=None):
    """fill 模式排序：日期新 → 下载量高，剔除 seen 已抓包。

    新包因为日期新天然排前，周一的 fresh 特殊性由排序保证，无需单独步骤。
    """
    return sorted(_selectable(cards, seen or set()),
                  key=lambda c: (-c["date"][0], -c["date"][1], -c["dl"]))


def collect_fill(need, pages=1, seen_path=None, state_path=None, out_path=None,
                 min_sources=1, fetch_html=None, fetch_json=None, run_id=None, log=print):
    """缺口采集：按「日期新→下载量高」逐包下载过滤，候选累计 ≥ need 即停。

    need<=0 → 不打任何网络请求，返回空 payload（池内够一轮探测）。
    单包不设上限：一个包过滤后超出 need 也全收（有初步过滤系统，超量是好事）。
    失败的包不写 seen，下轮自动重试。
    """
    seen_path = seen_path or DEFAULT_SEEN
    fetch_html = fetch_html or (lambda p: http_get_text_any(LIST_PATH % p))
    fetch_json = fetch_json or (lambda c: http_get_json_any(JSON_PATH, c))
    run_id = run_id or datetime.now().strftime("yck-%Y%m%d")

    if need <= 0:
        log("[yck:fill] 池内可用 ≥50，本轮不采集")
        payload = build_daily_payload([], [], "backlog", run_id)
        if out_path:
            d = os.path.dirname(out_path)
            if d:
                os.makedirs(d, exist_ok=True)
            with open(out_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
        return payload

    cards = []
    for p in range(1, pages + 1):
        html = fetch_html(p)
        got = parse_cards(html) if html else []
        log("[yck:fill] 列表页 %d：%d 个合集" % (p, len(got)))
        cards.extend(got)
        if not got:
            break
        time.sleep(REQUEST_DELAY)

    seen = load_seen(seen_path)
    ordered = sort_cards_for_fill(cards, seen=seen)
    known_ids, known_hashes = load_known_ids(state_path)
    # 入池真值规则（2026-12-19 方案1：与 02_normalize 共用 lib 单一真值）。
    # 停止条件改看「净可入池数」——粗筛 filter_adult 会高估，实测粗筛 106 精筛只留 4。
    seeds, _ = _lib.load_seed_blacklist()
    adult_pats = _lib.load_adult_patterns()
    log("[yck:fill] need=%d / 待抓 %d 个合集 / 已抓过 %d"
        % (need, len(ordered), len(seen)))

    raw, ok_ids, picked = [], [], []
    for c in ordered:
        arr = fetch_json(c["id"])
        n = len(arr) if isinstance(arr, list) else 0
        if not isinstance(arr, list) or n < min_sources:
            log("  ✗ %-28s %4d 条（失败/空包，跳过，下轮重试）" % (c["title"][:28], n))
            time.sleep(REQUEST_DELAY)
            continue
        for s in arr:
            if isinstance(s, dict):
                s = dict(s)
                s["_upstream"] = "yckceo:fill:%s" % c["id"]
                s["_upstream_name"] = c["title"][:60]
                s["_tier"] = "backlog"
                raw.append(s)
        ok_ids.append(c["id"])
        picked.append(c)
        log("  ✓ %-28s %4d 条" % (c["title"][:28], n))
        time.sleep(REQUEST_DELAY)
        # 单包全收；每次下载后按「净可入池数」判断缺口是否补满。
        # 2026-12-19 方案1：停止条件改用 lib 入池真值，与 02_normalize 口径一致。
        # 旧口径只算粗筛（去重+跨轮剔+成人过滤），会高估——实测粗筛 106 精筛仅 4 入池，
        # 导致采一包就误判补满。现在逐条过 pool_eligible，不够就接着抓下一包。
        deduped = dedupe_sources(raw)
        deduped, _ = exclude_known(deduped, known_ids, set())
        deduped, _ = exclude_known(deduped, set(), known_hashes)
        kept, _ = filter_adult(deduped, strict=True)
        net = sum(1 for s in kept if _lib.pool_eligible(s, seeds, adult_pats)[0])
        if net >= need:
            break

    final_deduped = dedupe_sources(raw)
    final_deduped, dup_ids = exclude_known(final_deduped, known_ids, set())
    final_deduped, dup_hash = exclude_known(final_deduped, set(), known_hashes)
    kept, dropped = filter_adult(final_deduped, strict=True)
    net_final = sum(1 for s in kept if _lib.pool_eligible(s, seeds, adult_pats)[0])
    log("[yck:fill] 原始 %d → 去重 %d → 跨轮剔 %d/%d → 成人过滤保留 %d（剔 %d）→ 净可入池 %d"
        % (len(raw), len(final_deduped) + dup_ids + dup_hash,
           dup_ids, dup_hash, len(kept), len(dropped), net_final))

    if ok_ids and seen_path:
        save_seen(seen_path, ok_ids)

    payload = build_daily_payload(kept, picked, "backlog", run_id)
    if out_path:
        d = os.path.dirname(out_path)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        log("[yck:fill] 已写 %s（%d 条）" % (out_path, len(kept)))
    return payload


DEFAULT_STATE = os.path.join(_lib.runs_root(), "_state", "pool.json")


def load_known_ids(state_path=None):
    """读 pool state，返回 (已见过的 source_id 集合, 已见过的 content_hash 集合)。

    三个来源合并：scanned_ids（已探过的）/ pool（在池的）/ retired（淘汰的）。
    state 缺失或损坏一律返回空集 —— 跨轮去重是增强，不能成为采集的单点故障。
    """
    path = state_path or DEFAULT_STATE
    try:
        with open(path, "r", encoding="utf-8") as f:
            st = json.load(f)
    except Exception:
        return set(), set()
    if not isinstance(st, dict):
        return set(), set()

    ids = {str(i) for i in (st.get("scanned_ids") or [])}
    hashes = set()
    for p in st.get("pool") or []:
        if isinstance(p, dict):
            if p.get("source_id"):
                ids.add(str(p["source_id"]))
            if p.get("content_hash"):
                hashes.add(str(p["content_hash"]))
    ret = st.get("retired") or {}
    ids |= {str(k) for k in (ret.keys() if isinstance(ret, dict) else ret)}
    return ids, hashes


def exclude_known(rows, known_ids=None, known_hashes=None):
    """剔除库里已经有的源（跨轮去重），返回 (保留列表, 剔除条数)。

    两档：source_id（同 URL 换协议/尾斜杠）→ content_hash（换皮站，URL 不同规则相同）。
    """
    known_ids = known_ids or set()
    known_hashes = known_hashes or set()
    kept, dropped = [], 0
    for s in rows:
        if not isinstance(s, dict):
            continue
        sid = _lib.source_id(s.get("bookSourceUrl") or "")
        if sid and sid in known_ids:
            dropped += 1
            continue
        if known_hashes and _lib.content_hash(s) in known_hashes:
            dropped += 1
            continue
        kept.append(s)
    return kept, dropped


def load_seen(path):
    """已抓合集 id 集合。文件缺失/损坏一律返回空集，不报错。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            obj = json.load(f)
    except Exception:
        return set()
    ids = obj.get("ids", []) if isinstance(obj, dict) else obj
    return {str(i) for i in ids or []}


def save_seen(path, new_ids):
    """并集写回：只增不减，保证重跑幂等。"""
    ids = load_seen(path)
    ids.update(str(i) for i in new_ids)
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"updated_at": datetime.now(timezone.utc).isoformat(),
                   "count": len(ids), "ids": sorted(ids, key=lambda x: (len(x), x))},
                  f, ensure_ascii=False)


def build_daily_payload(sources, cards, tier, run_id):
    """日更批次产物结构：与 build_payload 兼容，额外带 tier + packs 溯源。

    统一在出口补 _tier 标记（调用方不用关心），下游 06_pool 靠它做候选排序。
    """
    sources = [dict(s, _tier=tier) if isinstance(s, dict) else s for s in sources]
    blob = json.dumps(sources, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return {
        "run_id": run_id,
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "upstream": "yckceo",
        "tier": tier,
        "strategy": "daily_%s" % tier,
        "source_count": len(sources),
        "sha256": hashlib.sha256(blob).hexdigest()[:16],
        "packs": [{k: c[k] for k in ("id", "title", "count", "dl", "date_text")}
                  for c in cards],
        "sources": sources,
    }


def http_get_text_any(path):
    """按 HOSTS 顺序取文本，单 host 失败自动切下一个。全部失败返回 None。"""
    for host in HOSTS:
        text = http_get_text(host + path)
        if text:
            return text
    return None


def http_get_json_any(path_tpl, key):
    text = http_get_text_any(path_tpl % key)
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        return None


def collect_daily(mode="backlog", pages=2, quota=6000, max_packs=12, limit=20,
                  min_sources=1, seen_path=None, out_path=None, state_path=None,
                  fetch_html=None, fetch_json=None, run_id=None, log=print):
    """日更采集：列表页 → 选批 → 下载合集 → 去重 → 跨轮剔除 → 成人过滤 → 落 payload。

    fetch_html(page)->str / fetch_json(cid)->list 可注入（测试用）。
    单包下载失败不写 seen，下轮自动重试。
    state_path 指向 pool state（跨轮去重基准），缺失则跳过该档。
    """
    seen_path = seen_path or DEFAULT_SEEN
    fetch_html = fetch_html or (lambda p: http_get_text_any(LIST_PATH % p))
    fetch_json = fetch_json or (lambda c: http_get_json_any(JSON_PATH, c))
    run_id = run_id or datetime.now().strftime("yck-%Y%m%d")

    cards = []
    for p in range(1, pages + 1):
        html = fetch_html(p)
        got = parse_cards(html) if html else []
        log("[yck:%s] 列表页 %d：%d 个合集" % (mode, p, len(got)))
        cards.extend(got)
        if not got:
            break
        time.sleep(REQUEST_DELAY)

    seen = load_seen(seen_path)
    picked = (pick_fresh(cards, limit=limit, seen=seen) if mode == "fresh"
              else pick_backlog(cards, quota=quota, max_packs=max_packs, seen=seen))
    log("[yck:%s] 待抓 %d 个合集 / 条数合计 %d / 已抓过 %d"
        % (mode, len(picked), sum(c["count"] for c in picked), len(seen)))

    raw, ok_ids = [], []
    for c in picked:
        arr = fetch_json(c["id"])
        n = len(arr) if isinstance(arr, list) else 0
        if not isinstance(arr, list) or n < min_sources:
            log("  ✗ %-28s %4d 条（失败/空包，跳过，下轮重试）" % (c["title"][:28], n))
            time.sleep(REQUEST_DELAY)
            continue
        for s in arr:
            if isinstance(s, dict):
                s = dict(s)
                s["_upstream"] = "yckceo:%s:%s" % (mode, c["id"])
                s["_upstream_name"] = c["title"][:60]
                s["_tier"] = mode
                raw.append(s)
        ok_ids.append(c["id"])
        log("  ✓ %-28s %4d 条" % (c["title"][:28], n))
        time.sleep(REQUEST_DELAY)

    deduped = dedupe_sources(raw)
    # 跨轮去重（用户 2026-12-12 提出）：库里探过的源不重复进候选队列，
    # 也避免"批次看着很大、实际全是老源"的假繁荣。
    known_ids, known_hashes = load_known_ids(state_path)
    deduped, dup_scanned = exclude_known(deduped, known_ids, set())
    deduped, dup_faced = exclude_known(deduped, set(), known_hashes)
    if dup_scanned or dup_faced:
        log("[yck:%s] 跨轮剔除：已扫描 %d 条 / 换皮 %d 条" % (mode, dup_scanned, dup_faced))
    kept, dropped = filter_adult(deduped, strict=True)
    log("[yck:%s] 原始 %d → 去重 %d → 跨轮剔 %d → 成人过滤保留 %d（剔 %d）"
        % (mode, len(raw), len(deduped) + dup_scanned + dup_faced,
           dup_scanned + dup_faced, len(kept), len(dropped)))

    # 只登记成功下载的包；失败的下轮重试（幂等：seen 是并集）
    if ok_ids and seen_path:
        save_seen(seen_path, ok_ids)

    payload = build_daily_payload(kept, picked, mode, run_id)
    if out_path:
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        log("[yck:%s] 已写 %s（%d 条）" % (mode, out_path, len(kept)))
    return payload


def collect(pages=1, top=10, min_sources=DEFAULT_MIN_SOURCES,
            fetch_html=None, fetch_json=None, run_id=None, log=print):
    """采集主流程。fetch_html(page)->str / fetch_json(cid)->list 可注入（测试用）。"""
    fetch_html = fetch_html or (lambda p: http_get_text(LIST_URL % p))
    fetch_json = fetch_json or (lambda c: http_get_json(JSON_URL % c))
    run_id = run_id or datetime.now().strftime("yck-%Y%m%d")

    items = []
    for p in range(1, pages + 1):
        html = fetch_html(p)
        got = parse_list_page(html) if html else []
        log("[yckceo] 列表页 %d：%d 条" % (p, len(got)))
        items.extend(got)
        if not got:
            break
        time.sleep(REQUEST_DELAY)

    picked = pick_collections(items, top=top)
    log("[yckceo] 精选候选合集 %d 个 / 列表 %d 条" % (len(picked), len(items)))

    raw, provenance = [], []
    for cid, title in picked:
        arr = fetch_json(cid)
        n = len(arr) if isinstance(arr, list) else 0
        meta = {"kind": "collection", "id": cid, "name": title, "count": n,
                "url": JSON_URL % cid}
        if isinstance(arr, list) and n >= min_sources:
            for s in arr:
                if isinstance(s, dict):
                    s = dict(s)
                    s["_upstream"] = "yckceo:collection:%s" % cid
                    s["_upstream_name"] = title[:60]
                    raw.append(s)
            meta["taken"] = True
            log("  ✓ %-30s %4d 条" % (title[:30], n))
        elif isinstance(arr, list):
            meta["taken"] = False
            meta["skip"] = "低于 min_sources=%d" % min_sources
            log("  - %-30s %4d 条（低于阈值，跳过）" % (title[:30], n))
        else:
            meta["error"] = "非数组或请求失败"
            log("  ✗ %-30s 请求失败" % title[:30])
        provenance.append(meta)
        time.sleep(REQUEST_DELAY)

    log("[yckceo] 原始合并 %d 条" % len(raw))
    deduped = dedupe_sources(raw)
    log("[yckceo] 三级去重后 %d 条" % len(deduped))
    kept, dropped = filter_adult(deduped, strict=True)
    log("[yckceo] 成人过滤剔除 %d 条 → 保留 %d 条" % (len(dropped), len(kept)))
    for s, why in dropped[:10]:
        log("    - %-20s %s" % (str(s.get("bookSourceName"))[:20], why))

    return build_payload(kept, provenance, run_id)


def write_baseline(payload, path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with gzip.open(path, "wb") as f:
        f.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    return path


def _arg(name, default, cast=int):
    return cast(sys.argv[sys.argv.index(name) + 1]) if name in sys.argv else default


def main():
    if "-h" in sys.argv or "--help" in sys.argv:
        print(__doc__)
        return

    # ---- 计算缺口：给 daily.yml 的 compute-need 步骤用 ----
    if len(sys.argv) > 1 and sys.argv[1] == "need":
        state = (sys.argv[sys.argv.index("--state") + 1]
                 if "--state" in sys.argv else DEFAULT_STATE)
        pool = (sys.argv[sys.argv.index("--pool") + 1]
                if "--pool" in sys.argv else
                os.path.join(_lib.runs_root(), "_state", "candidate_pool.jsonl"))
        # 水位 150/90（2026-12-31）：与预筛出队量（约 82 条/轮）对齐，
        # 见 lib.compute_need 注释。与 lib 默认值保持一致。
        need = _lib.compute_need(state, pool,
                                 target=_arg("--target", 150),
                                 trigger=_arg("--trigger", 90))
        print(need)
        return

    # ---- fill 模式（候选池方案，2026-12-12）：缺口采集 ----
    # daily.yml 调用：
    #   python3 scripts/collect_yckceo.py fill --need 50 --out runs/ci/yck_fill.json
    # need=0 不打任何网络请求；need>0 按日期新+下载量高取包，累计候选 ≥ need 停。
    if len(sys.argv) > 1 and sys.argv[1] == "fill":
        need = _arg("--need", 0)
        seen_path = (sys.argv[sys.argv.index("--seen") + 1]
                     if "--seen" in sys.argv else DEFAULT_SEEN)
        out_path = (sys.argv[sys.argv.index("--out") + 1]
                    if "--out" in sys.argv else "runs/ci/yck_fill.json")
        payload = collect_fill(
            need=need, pages=_arg("--pages", 2),
            seen_path=seen_path, out_path=out_path,
            state_path=(sys.argv[sys.argv.index("--state") + 1]
                        if "--state" in sys.argv else None))
        print("[yck:fill] 完成：need=%d → %d 个包 / %d 条源"
              % (need, len(payload["packs"]), payload["source_count"]))
        return

    # ---- 旧日更模式：backlog / fresh（保留供手动调用与回归测试）----
    if len(sys.argv) > 1 and sys.argv[1] in ("backlog", "fresh"):
        mode = sys.argv[1]
        seen_path = (sys.argv[sys.argv.index("--seen") + 1]
                     if "--seen" in sys.argv else DEFAULT_SEEN)
        out_path = (sys.argv[sys.argv.index("--out") + 1]
                    if "--out" in sys.argv else "runs/ci/yck_%s.json" % mode)
        payload = collect_daily(
            mode=mode,
            pages=_arg("--pages", 2),
            quota=_arg("--quota", 6000),
            max_packs=_arg("--max-packs", 12),
            limit=_arg("--limit", 20),
            seen_path=seen_path,
            out_path=out_path,
        )
        print("[yck:%s] 批次完成：%d 个包 / %d 条源"
              % (mode, len(payload["packs"]), payload["source_count"]))
        return

    pages = _arg("--pages", 1)
    top = _arg("--top", 10)
    min_sources = _arg("--min-sources", DEFAULT_MIN_SOURCES)
    out = sys.argv[sys.argv.index("--out") + 1] if "--out" in sys.argv else DEFAULT_OUT
    dry = "--dry-run" in sys.argv

    payload = collect(pages=pages, top=top, min_sources=min_sources)
    if dry:
        print("[yckceo] --dry-run：不落盘，条数 %d" % payload["source_count"])
        return
    write_baseline(payload, out)
    print("[yckceo] 已写 %s（%d 条，sha256=%s，%.1f MB）"
          % (out, payload["source_count"], payload["sha256"], os.path.getsize(out) / 1e6))


if __name__ == "__main__":
    main()
