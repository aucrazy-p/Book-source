# -*- coding: utf-8 -*-
"""把本轮 targets.jsonl（06_pool plan 产出）转成 Rust probe-kernel 的输入。

Rust CLI 读一个 JSON 数组，元素为 {source_id, content_hash, source,
declared_hosts, is_new}。source_id 必须透传 Python 侧的 sha256 算法结果——
06_pool commit 要用它把 matrix 关联回 targets，两边 source_id 算法不同，
绝不能让 Rust 重算。

出口白名单（方案 §3.5）：
- declared_hosts：从书源 JSON 所有字符串字段静态提取的 URL host（实测 100% 覆盖，
  93% 的源 ≤3 个域）。Rust 侧不硬编码域名，全靠这个字段注入。
- is_new：新源首轮 / content_hash 变更源，强制 observe 一轮只记不拦。
- 同时把 conf/host_policy.json 复制到 runs/<run_id>/，容器已有 runs 挂载，
  不用新增挂载或改镜像。

用法: python make_probe_input.py <run_id>
输出: runs/<run_id>/probe_input.json（JSON 数组，非 JSONL——Rust CLI 只吃数组）
"""
import json
import os
import re
import shutil
import sys
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

from lib import dump_json, dump_jsonl, extract_domain, load_jsonl, run_dir

# 根域可达性门禁（2026-12-21）：探测只验 searchUrl，不验 bookSourceUrl 自身。
# 事故：殓师灵异 .cn 根域 502，但 searchUrl=.org 跳到还活着的 .cc → 探测 PASSED →
# 入站后用户点开打不开。这里在进 Rust 前 GET 一次根域，5xx/网络错/超时拦掉。
# 4xx 放行（需登录/UA 的站首页常返回 401/403，不代表书源不可用）。
CHECK_ROOT_REACHABLE = True
ROOT_TIMEOUT_SEC = 8
_ROOT_UA = "Mozilla/5.0 (compatible; BookSourceProbe/1.0)"


def root_reachable(url):
    """探测 bookSourceUrl 主域是否可达。返回 (ok: bool, reason: str)。

    只拦明确失效（5xx / 网络错误 / 超时）；4xx 与 301/302 跳转视为可达。
    单测可 mock 本函数，不真发网络请求。
    """
    host = extract_domain(url)
    if not host:
        return False, "no_domain"
    # 优先沿用原 URL 的 scheme；没有则用 http（书源多是无证书小站）。
    m = re.match(r"https?://", str(url), re.I)
    scheme = m.group(0).lower() if m else "http://"
    target = scheme + host + "/"
    req = urllib.request.Request(target, headers={"User-Agent": _ROOT_UA})
    try:
        with urllib.request.urlopen(req, timeout=ROOT_TIMEOUT_SEC) as resp:
            code = resp.getcode()
            if code is None or code < 500:
                return True, "ok"
            return False, "http_%d" % code
    except urllib.error.HTTPError as e:
        # 4xx 放行；5xx 拦
        if 400 <= e.code < 500:
            return True, "http_%d" % e.code
        return False, "http_%d" % e.code
    except Exception as e:
        return False, "error:%s" % type(e).__name__

# 静态提取 URL host：必须遍历所有字符串字段，不能只取 bookSourceUrl——
# 实测该字段常是书源名（如 "69-明月"），真域名埋在 searchUrl/jsLib 的 JS 串里。
URL_HOST_RE = re.compile(r"https?://([A-Za-z0-9.\-]+)", re.I)
HOSTED_SUFFIXES = ("github.io", "pages.dev", "vercel.app", "netlify.app",
                   "workers.dev", "web.app", "firebaseapp.com")


def extract_declared_hosts(source: dict) -> list:
    """递归遍历书源所有字符串字段，提取去 www. 的小写 host，去重保序。"""
    found = []

    def walk(v):
        if isinstance(v, str):
            for m in URL_HOST_RE.finditer(v):
                h = m.group(1).lower().rstrip(".")
                if h.startswith("www."):
                    h = h[4:]
                if h and h not in found:
                    found.append(h)
        elif isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)

    walk(source)
    return found


# ---------------------------------------------------------------------------
# Rust BookSource 类型清洗（2026-12-08 事故修复）
#
# Rust 侧 probe-kernel 用 `serde_json::from_str::<Vec<SourceRec>>` 整体解析输入。
# 只要任意一条 source 的字段类型不匹配（实测 ruleExplore / ruleReview 写成 list），
# 整批解析失败 → fallback 到 `Vec<BookSource>` → 50 条真实源被当成空书源，
# 探测 50/50 builder error，workflow 却仍然 success。
#
# 这里在写出前按 Rust 结构约定清洗 + 校验，绝不让脏类型流到 Rust 触发静默降级。
# 规则字段 deserialize_rule_option 只接受 null / JSON字符串 / object，list 必失败。
RULE_FIELDS = (
    "ruleSearch", "ruleExplore", "ruleBookInfo", "ruleToc", "ruleContent", "ruleReview",
)
# Option<String> 字段：Rust normalize_string_fields 会兜底，但 Python 侧先归一，
# 保证 SourceRec 一次解析成功，不走 fallback。
STRING_FIELDS = (
    "bookSourceName", "bookSourceGroup", "bookSourceUrl", "bookSourceComment",
    "bookUrlPattern", "jsLib", "concurrentRate", "header", "loginUrl", "loginUi",
    "loginCheckJs", "coverDecodeJs", "exploreUrl", "exploreScreen", "searchUrl",
    "variableComment", "ruleSearchUrl", "ruleFindUrl", "httpUserAgent",
)
BOOL_FIELDS = ("enabled", "enabledExplore", "enabledCookieJar", "loadWithBaseUrl", "singleUrl")
INT_FIELDS = ("bookSourceType", "customOrder", "weight")
I64_FIELDS = ("lastUpdateTime", "respondTime")


def _compact_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def sanitize_source_for_rust(source: dict):
    """把书源清洗成 Rust BookSource 可反序列化的形态。

    返回 (clean, changes)，clean 是浅拷贝，changes 是 "字段:原类型→动作" 列表。
    语义对齐 legado Gson：非字符串标量/对象→紧凑 JSON 字符串；非法规则 list 丢弃。
    """
    clean = dict(source)
    changes = []

    # 1. 规则字段：list → 丢弃；dict 内部非字符串子字段 → 紧凑 JSON 字符串。
    # Rust 的规则结构体（SearchRule / ContentRule / …）每个子字段都是 Option<String>，
    # deserialzie_rule_option 走 serde_json::from_value 不做标量归一，
    # 哪怕一条 ruleContent.replaceRegex 写成 list 也会拖垮整批 Vec<SourceRec>。
    for key in RULE_FIELDS:
        value = clean.get(key)
        if isinstance(value, list):
            clean.pop(key, None)
            changes.append("%s:list→drop" % key)
        elif isinstance(value, dict):
            fixed = dict(value)
            sub_changed = False
            for sub_key, sub_value in fixed.items():
                if sub_value is None or isinstance(sub_value, str):
                    continue
                fixed[sub_key] = _compact_json(sub_value)
                sub_changed = True
            if sub_changed:
                clean[key] = fixed
                changes.append("%s:子字段→str" % key)

    # 2. String 字段写成 dict/list/bool/number → 字符串
    for key in STRING_FIELDS:
        value = clean.get(key)
        if value is None or isinstance(value, str):
            continue
        if isinstance(value, (dict, list)):
            clean[key] = _compact_json(value)
            changes.append("%s:%s→str" % (key, type(value).__name__))
        elif isinstance(value, bool):
            clean[key] = "true" if value else "false"
            changes.append("%s:bool→str" % key)
        elif isinstance(value, (int, float)):
            clean[key] = str(value)
            changes.append("%s:num→str" % key)

    # 3. bool 字段写成 "true"/"false" 字符串 → 真 bool
    for key in BOOL_FIELDS:
        value = clean.get(key)
        if isinstance(value, str) and value.strip().lower() in ("true", "false"):
            clean[key] = value.strip().lower() == "true"
            changes.append("%s:str→bool" % key)
        elif isinstance(value, (dict, list)):
            clean.pop(key, None)
            changes.append("%s:bad→drop" % key)

    # 4. 数值字段写成数字字符串 → int；容器/布尔 → 丢弃
    for keys, label in ((INT_FIELDS, "int"), (I64_FIELDS, "i64")):
        for key in keys:
            value = clean.get(key)
            if value is None:
                continue
            if isinstance(value, str) and value.strip().lstrip("-").isdigit():
                clean[key] = int(value.strip())
                changes.append("%s:str→%s" % (key, label))
            elif isinstance(value, (dict, list, bool, float)):
                clean.pop(key, None)
                changes.append("%s:bad→drop" % key)

    return clean, changes


def validate_probe_source(source: dict):
    """返回会导致 Rust 反序列化失败的字段清单；空列表表示安全。"""
    problems = []
    for key in RULE_FIELDS:
        value = source.get(key)
        if isinstance(value, list):
            problems.append("%s 是 list" % key)
        elif isinstance(value, dict):
            for sub_key, sub_value in value.items():
                if sub_value is not None and not isinstance(sub_value, str):
                    problems.append("%s.%s 是 %s" % (key, sub_key, type(sub_value).__name__))
    for key in STRING_FIELDS:
        value = source.get(key)
        if value is not None and not isinstance(value, str):
            problems.append("%s 是 %s" % (key, type(value).__name__))
    for key in BOOL_FIELDS:
        value = source.get(key)
        if value is not None and not isinstance(value, bool):
            problems.append("%s 不是 bool" % key)
    for keys in (INT_FIELDS, I64_FIELDS):
        for key in keys:
            value = source.get(key)
            if value is not None and (not isinstance(value, int) or isinstance(value, bool)):
                problems.append("%s 不是 int" % key)
    return problems


def copy_host_policy(run_d: str) -> bool:
    """复制 conf/host_policy.json 到 runs/<run_id>/，供容器 --host-policy 读取。"""
    src = os.path.join(ROOT, "conf", "host_policy.json")
    dst = os.path.join(run_d, "host_policy.json")
    if not os.path.exists(src):
        return False
    shutil.copyfile(src, dst)
    return True


def merge_d1(run_id):
    """把 D1 拦截记录补进 matrix.jsonl（按 source_id 去重，只补缺失的）。

    Rust 探测不碰被 D1 拦掉的源，matrix 里没有它们 → 06_pool 淘汰判定看不见。
    这里补一条 FAILED 行，让 _recheck 的 fail_streak 能累计、最终淘汰存量坏源。
    幂等：重复调用不会重复写（以 matrix 现有 source_id 为准）。
    """
    d = run_dir(run_id)
    mpath = os.path.join(d, "matrix.jsonl")
    d1_path = os.path.join(d, "d1_skipped.jsonl")
    if not os.path.exists(d1_path):
        print("[merge_d1] 无 d1_skipped.jsonl，跳过")
        return 0
    d1_rows = load_jsonl(d1_path)
    if not d1_rows:
        return 0
    matrix = load_jsonl(mpath)
    have = {r.get("source_id") for r in matrix if r.get("source_id")}
    add = [r for r in d1_rows if r.get("source_id") not in have]
    if add:
        # 追加写：只补 matrix 里缺的，不动 Rust 已有的行。
        with open(mpath, "a", encoding="utf-8") as f:
            for r in add:
                f.write(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n")
    print("[merge_d1] D1 拦截 %d 条，补进 matrix %d 条（已存在 %d 条跳过）"
          % (len(d1_rows), len(add), len(d1_rows) - len(add)))
    return len(add)


def main():
    if len(sys.argv) < 2:
        print("用法: python make_probe_input.py <run_id> | python make_probe_input.py merge-d1 <run_id>")
        sys.exit(1)
    if sys.argv[1] == "merge-d1":
        if len(sys.argv) < 3:
            print("用法: python make_probe_input.py merge-d1 <run_id>")
            sys.exit(1)
        merge_d1(sys.argv[2])
        return
    run_id = sys.argv[1]
    d = run_dir(run_id)
    targets = load_jsonl(os.path.join(d, "targets.jsonl"))
    rows = []
    skipped = []
    d1_failed = []  # D1 拦截记录：写进 matrix 让 _recheck 累计 fail_streak（2026-12-21）。
    n_cleaned = 0
    for t in targets:
        source = t.get("source")
        if not source or not source.get("searchUrl"):
            continue
        clean, changes = sanitize_source_for_rust(source)
        problems = validate_probe_source(clean)
        if problems:
            # 清洗不掉说明出现了新类型，宁可丢这一条，也不能让整批被 Rust 静默降级。
            skipped.append((t.get("source_id", "?"), problems))
            continue
        if changes:
            n_cleaned += 1
            print("[类型清洗] %s %s" % (t["source_id"], ",".join(changes)))
        # 根域可达性门禁（2026-12-21）：bookSourceUrl 自身 5xx/超时/网络错 → 跳过，
        # 不进 Rust 探测、不入池。searchUrl 还活着但根域挂了的源在此拦掉。
        if CHECK_ROOT_REACHABLE:
            ok, why = root_reachable(source.get("bookSourceUrl", ""))
            if not ok:
                skipped.append((t.get("source_id", "?"), ["根域不可达:%s" % why]))
                print("[根域不可达] %s %s -> %s"
                      % (t.get("source_id", "?"), source.get("bookSourceName", ""), why))
                # 失败记录：让本源参与 06_pool 淘汰判定。不写进 probe_input，
                # 但要进 matrix（由 merge_d1 补），否则"没被探测"反而躲过淘汰。
                d1_failed.append({
                    "source_id": t.get("source_id", "?"),
                    "status": "FAILED",
                    "search_ok": False,
                    "fail_stage": "ROOT_UNREACHABLE",
                    "fail_reason": why,
                    "bookSourceName": source.get("bookSourceName", ""),
                    "domain": t.get("domain", extract_domain(source.get("bookSourceUrl", ""))),
                    "content_hash": t.get("content_hash", ""),
                })
                continue
        rows.append({
            "source_id": t["source_id"],
            "content_hash": t.get("content_hash", ""),
            "declared_hosts": extract_declared_hosts(clean),
            "is_new": bool(t.get("is_new", False)),
            "source": clean,
        })
    if skipped:
        print("[脏源跳过] %d 条：" % len(skipped))
        for sid, problems in skipped[:10]:
            print("  %s %s" % (sid, "; ".join(problems)))

    # 最终防线：写出前再全量校验一次。清洗后仍非法 → 直接抛错让 workflow 变红，
    # 绝不让 Rust 走 fallback 假装成功（2026-12-08 就是被绿灯骗过去的）。
    for r in rows:
        problems = validate_probe_source(r["source"])
        if problems:
            raise RuntimeError("probe_input 清洗后仍有非法字段 %s: %s"
                               % (r["source_id"], "; ".join(problems)))

    # Rust CLI 第一步用 serde_json::from_str::<Vec<SourceRec>> 整体解析，
    # 只接受 JSON 数组，不接受 JSONL（逐行 map）。必须输出数组格式，否则报
    # "invalid type: map, expected a sequence"。
    dump_json(os.path.join(d, "probe_input.json"), rows)
    # D1 拦截记录单独落盘：Rust 探测后由 merge_d1 补进 matrix，参与淘汰判定。
    d1_path = os.path.join(d, "d1_skipped.jsonl")
    if d1_failed:
        dump_jsonl(d1_path, d1_failed)
        print("[D1失败记录] %d 条 → %s（供 merge_d1 补进 matrix）"
              % (len(d1_failed), d1_path))
    copied = copy_host_policy(d)

    n_hosted = sum(1 for r in rows for h in r["declared_hosts"]
                   if any(h.endswith(s) for s in HOSTED_SUFFIXES))
    n_empty = sum(1 for r in rows if not r["declared_hosts"])
    n_new = sum(1 for r in rows if r["is_new"])
    print("[Rust输入] %d 条 → %s（类型清洗 %d 条 / 脏源跳过 %d 条）"
          % (len(rows), os.path.join(d, "probe_input.json"), n_cleaned, len(skipped)))
    print("[出口白名单] 声明域提取失败 %d 条 / 托管域 host %d 个 / 新源(强制observe) %d 条 / 策略文件复制=%s"
          % (n_empty, n_hosted, n_new, "OK" if copied else "缺失"))


if __name__ == "__main__":
    main()
