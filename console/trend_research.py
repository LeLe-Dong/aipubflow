#!/usr/bin/env python3
"""爆款数据层：拉取同赛道真实爆款文章，提炼成可用的规律卡。

为什么放在平台层而不是让写作 agent 自己找：
  写作 agent 一次要完成检索、写作、编辑和质检，容易为了赶时间跳过查证。
  爆款数据是"当前什么选题和标题在跑"的事实，不该由它凭印象编。
  这里先独立取数并落盘，写作阶段只读规律卡。

这层只提供**事实**：哪些角度在跑、标题怎么写、数据长什么样。
它不规定文体。文体由 EDITORIAL_STYLE.md 和编辑体体检负责。
把两件事混在一起，稿子会被套上爆款模板，反而卡在编辑体门禁上。

零第三方依赖：只用标准库 urllib。
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

API_URL = "https://redfox.hk/story/api/gzh/search/hotArticleNew"
ENV_KEY_NAME = "REDFOX_API_KEY"
CST = timezone(timedelta(hours=8))

# 凭据位置与服务器上的 Hermes profile 一致
ENV_FILES = [
    Path("/root/.hermes/.env"),
    Path("/root/.hermes/profiles/researcher/.env"),
]

# 缓存：同样的关键词和日期范围不重复打接口
CACHE_DIR = Path("/root/content-console/data/trend-cache")
CACHE_TTL = 6 * 3600

# 常见词过滤：统计高频词时排掉没有选题价值的虚词
STOPWORDS = set("""
的 了 是 在 我 有 和 就 不 人 都 一 一个 上 也 很 到 说 要 去 你 会 着 没有 看 好 自己 这 那
我们 你们 他们 什么 怎么 为什么 因为 所以 但是 如果 还是 这个 那个 一些 这些 那些 可以
真的 什么 已经 就是 不是 没有 这样 那样 时候 现在 之后 之前 里面 外面 大家 今天 昨天
知道 觉得 应该 可能 一定 需要 通过 进行 对于 关于 以及 或者 而且 然后 因此 目前
更加 非常 特别 尤其 其实 反而 当然 毕竟 到底 究竟 千万 一定 更加 十分 相当
""".split())

# 标题里常见的结构标记，用来归类标题套路
TITLE_PATTERNS = [
    ("疑问式", re.compile(r"[?？]|为什么|怎么|如何|是不是|该不该|要不要")),
    ("数字清单", re.compile(r"\d+\s*(?:个|件|条|种|点|招|步|大|类|年|次|块|元)")),
    ("人群指向", re.compile(r"[0-9一二三四五六七八九十]\s*岁|家长|打工人|新手|老人|学生|妈妈|爸爸")),
    ("成本价格", re.compile(r"多少钱|花了多少|贵|便宜|价格|费用|预算|性价比|花了")),
    ("对比选择", re.compile(r"vs|对比|哪个更|还是|差在哪|区别|不如|好在哪")),
    ("避坑提醒", re.compile(r"别|不要|避坑|坑|注意|警惕|小心|后悔")),
    ("结论前置", re.compile(r"其实|真正|本质|说白了|答案|结论|真相")),
]


def env_value(name: str) -> str:
    """按 ENV_FILES 顺序找 KEY=VALUE，找不到再退回当前环境变量。"""
    if name:
        for f in ENV_FILES:
            try:
                for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
                    line = line.strip()
                    if line.startswith(name + "="):
                        value = line.split("=", 1)[1].strip().strip('"').strip("'")
                        if value:
                            return value
            except OSError:
                continue
    return (os.environ.get(name) or "").strip()


def available() -> bool:
    return bool(env_value(ENV_KEY_NAME))


def keywords_for(vertical_label: str, categories: list) -> str:
    """把垂类拼成接口能吃的关键词串。

    接口最多 5 个关键词、总长 200 字符。垂类名放最前保证相关性，
    类目只留前两个——塞太多会让结果跨到别的垂类。
    """
    parts = []
    label = (vertical_label or "").strip()
    if label:
        parts.append(label)
    for c in (categories or [])[:2]:
        c = (c or "").strip()
        if c and c not in parts:
            parts.append(c)
    if not parts:
        parts = ["公众号"]
    return ",".join(parts[:3])[:200]


def _cache_path(keyword: str, start: str, end: str) -> Path:
    import hashlib
    digest = hashlib.sha1(("%s|%s|%s" % (keyword, start, end)).encode()).hexdigest()[:16]
    return CACHE_DIR / ("%s.json" % digest)


def call_api(keyword: str, start: str, end: str, key: str, timeout: int = 60) -> dict:
    """调用红狐爆款文章接口。"""
    body = json.dumps({
        "keyword": keyword,
        "startDate": start,
        "endDate": end,
        "source": "公众号爆款数据分析",
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        API_URL, data=body,
        headers={"Content-Type": "application/json",
                 "X-API-KEY": key,
                 "User-Agent": "ContentConsole/0.9 (+trend-research)"})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        payload = json.loads(response.read() or b"{}")
    code = payload.get("code")
    if code != 2000:
        raise RuntimeError("接口返回错误：code=%s msg=%s"
                           % (code, payload.get("msg") or "未知"))
    return payload.get("data") or {}


def fetch(keyword: str, days: int = 30, key: str = "", use_cache: bool = True) -> dict:
    """取一段时间内的爆款文章。失败时返回 ok=False，不抛异常。"""
    key = key or env_value(ENV_KEY_NAME)
    if not key:
        return {"ok": False, "articles": [], "error": "未配置 %s" % ENV_KEY_NAME}
    end = datetime.now(CST).date()
    start = end - timedelta(days=max(1, min(30, days)))
    start_s, end_s = start.isoformat(), end.isoformat()
    cache = _cache_path(keyword, start_s, end_s)
    if use_cache and cache.is_file():
        try:
            if time.time() - cache.stat().st_mtime < CACHE_TTL:
                data = json.loads(cache.read_text(encoding="utf-8"))
                data["cached"] = True
                return data
        except (OSError, ValueError):
            pass
    try:
        data = call_api(keyword, start_s, end_s, key)
    except urllib.error.HTTPError as e:
        return {"ok": False, "articles": [],
                "error": "HTTP %s：%s" % (e.code, e.read().decode("utf-8", "replace")[:160])}
    except Exception as e:
        return {"ok": False, "articles": [], "error": str(e)[:160]}
    articles = data.get("articles") or []
    # 按 id 去重：接口会返回重复文章
    seen, uniq = set(), []
    for a in articles:
        aid = a.get("id") or a.get("url") or ""
        if aid and aid in seen:
            continue
        seen.add(aid)
        uniq.append(a)
    articles = uniq
    result = {
        "ok": bool(articles),
        "articles": articles,
        "keyword": keyword,
        "start_date": start_s,
        "end_date": end_s,
        "cached": False,
        "error": None if articles else "这段时间没有取到爆款文章",
    }
    if articles:
        try:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
    return result


def _num(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def analyze(articles: list) -> dict:
    """从爆款文章里提炼可用的规律。"""
    items = [a for a in (articles or []) if a.get("title")]
    if not items:
        return {"total": 0, "angles": [], "title_patterns": [], "keywords": [],
                "engagement": {}, "top_articles": []}

    # 互动数据分布：阅读数中位数比平均数更能代表"常态"
    clicks = sorted(_num(a.get("clicksCount")) for a in items)
    watches = sorted(_num(a.get("watchCount")) for a in items)
    likes = sorted(_num(a.get("likeCount")) for a in items)
    comments = sorted(_num(a.get("commentsCount")) for a in items)

    def median(values):
        if not values:
            return 0
        mid = len(values) // 2
        if len(values) % 2:
            return values[mid]
        return (values[mid - 1] + values[mid]) // 2

    # 高频词：先用滑窗统计候选，再用左右邻字熵判断是不是真词。
    #
    # 中文没有词边界，滑窗会把同一个词切出错位碎片：
    # "宠物医疗" 会同时产出 "育局"、"市教育"、"教育局"。
    # 真实词的左右邻字是多样的（"教育局"前面可能是"省""市""区"），
    # 碎片则总被固定的字包住（"育局"左边永远是"教"）。
    # 左右邻字熵低 = 碎片，直接丢掉。这是无监督新词发现的标准做法。
    freq = {}
    left_chars = {}
    right_chars = {}
    for a in items:
        title = a.get("title") or ""
        for seg in re.split(r"[^\w一-鿿]+", title):
            if len(seg) < 2:
                continue
            for size in (2, 3, 4):
                for i in range(len(seg) - size + 1):
                    gram = seg[i:i + size]
                    if gram in STOPWORDS or len(set(gram)) < 2:
                        continue
                    if gram.isdigit() or any(c.isdigit() for c in gram):
                        continue
                    freq[gram] = freq.get(gram, 0) + 1
                    left = seg[i - 1] if i > 0 else ""
                    right = seg[i + size] if i + size < len(seg) else ""
                    left_chars.setdefault(gram, set()).add(left)
                    right_chars.setdefault(gram, set()).add(right)
    candidates = [(g, c) for g, c in freq.items() if c >= 3]
    keywords = []
    for gram, count in sorted(candidates, key=lambda x: (-x[1], -len(x[0]))):
        # 短词是更长的词的碎片时丢掉（"仅退" vs "仅退款"）
        if any(other != gram and gram in other and other_count >= count
               for other, other_count in candidates):
            continue
        # 邻字太单一 = 这是更长词的一部分，不是独立的词
        if len(left_chars.get(gram) or ()) < 2 or len(right_chars.get(gram) or ()) < 2:
            continue
        keywords.append({"word": gram, "count": count})
        if len(keywords) >= 12:
            break

    # 标题结构
    pattern_counts = {}
    for a in items:
        title = a.get("title") or ""
        for name, rx in TITLE_PATTERNS:
            if rx.search(title):
                pattern_counts[name] = pattern_counts.get(name, 0) + 1
    patterns = [{"name": k, "count": v} for k, v in
                sorted(pattern_counts.items(), key=lambda x: -x[1])]
    avg_len = sum(len(a.get("title") or "") for a in items) // max(1, len(items))

    # 高互动文章：用于观察"什么角度值得写"
    ranked = sorted(items, key=lambda a: -_num(a.get("clicksCount")))
    top = []
    for a in ranked[:8]:
        top.append({
            "title": (a.get("title") or "")[:60],
            "author": a.get("author") or "",
            "clicks": _num(a.get("clicksCount")),
            "watch": _num(a.get("watchCount")),
            "like": _num(a.get("likeCount")),
            "comments": _num(a.get("commentsCount")),
            "summary": (a.get("summary") or "")[:120],
            "url": a.get("url") or "",
        })

    return {
        "total": len(items),
        "keywords": keywords,
        "title_patterns": patterns,
        "title_avg_len": avg_len,
        "engagement": {
            "clicks_median": median(clicks),
            "clicks_max": clicks[-1] if clicks else 0,
            "watch_median": median(watches),
            "like_median": median(likes),
            "comment_median": median(comments),
        },
        "top_articles": top,
    }


def render_markdown(label: str, data: dict, stats: dict) -> str:
    """把规律卡整理成给写作 agent 看的资料。"""
    now = datetime.now(CST).strftime("%Y-%m-%d %H:%M")
    eng = stats.get("engagement") or {}
    lines = [
        "# 爆款规律卡：%s" % (label or ""),
        "",
        "> 由红狐爆款雷达取数，时间 %s。覆盖 %d 篇，关键词 %s。" % (
            now, stats.get("total") or 0, data.get("keyword") or ""),
        "> 这是**事实数据**，不是写作模板。用来判断「这个角度有没有人在看」，",
        "> 不用来套句式、凑 emoji 或加互动话术。",
        "",
    ]
    if eng:
        lines += [
            "## 数据水位",
            "",
            "- 阅读数中位数：%s（最高 %s）" % (
                _fmt(eng.get("clicks_median")), _fmt(eng.get("clicks_max"))),
            "- 在看中位数：%s · 点赞中位数：%s · 评论中位数：%s" % (
                _fmt(eng.get("watch_median")), _fmt(eng.get("like_median")),
                _fmt(eng.get("comment_median"))),
            "- 标题平均长度：%d 字" % (stats.get("title_avg_len") or 0),
            "",
        ]
    keywords = stats.get("keywords") or []
    if keywords:
        lines += ["## 高频词", "",
                  "、".join("%s(%d)" % (k["word"], k["count"]) for k in keywords), ""]
    patterns = stats.get("title_patterns") or []
    if patterns:
        lines += ["## 标题结构分布", ""]
        for p in patterns:
            lines.append("- %s：%d 篇" % (p["name"], p["count"]))
        lines.append("")
    top = stats.get("top_articles") or []
    if top:
        lines += ["## 跑得最好的几篇（看角度，不要抄标题）", ""]
        for t in top:
            lines.append("- 《%s》｜%s｜阅读 %s · 在看 %s · 评论 %s" % (
                t["title"], t["author"], _fmt(t["clicks"]),
                _fmt(t["watch"]), _fmt(t["comments"])))
            if t.get("summary"):
                lines.append("  - 切入角度：%s" % t["summary"])
        lines.append("")
    lines += [
        "## 怎么用这张卡",
        "",
        "1. 只用来判断**读者在关心什么**，不要照搬爆款标题的句式。",
        "2. 标题仍按 EDITORIAL_STYLE.md 写：具体对象 + 正在发生的变化或代价。",
        "3. 爆款文章已经写过的角度，换成你账号垂类里的新对象再写，",
        "   或者给出更具体的规则、价格和判断顺序——那才是信息增量。",
        "",
    ]
    return "\n".join(lines).rstrip() + "\n"


def _fmt(value) -> str:
    try:
        n = int(value or 0)
    except (TypeError, ValueError):
        return "0"
    if n >= 10000:
        return "%.1f万" % (n / 10000.0)
    return str(n)


def collect(vertical_label: str, categories: list, days: int = 30,
            key: str = "", use_cache: bool = True) -> dict:
    """取数 + 提炼，一步到位。"""
    keyword = keywords_for(vertical_label, categories)
    data = fetch(keyword, days=days, key=key, use_cache=use_cache)
    if not data.get("ok"):
        return {"ok": False, "keyword": keyword, "articles": [],
                "stats": {}, "error": data.get("error") or "取数失败"}
    stats = analyze(data.get("articles") or [])
    return {
        "ok": True,
        "keyword": keyword,
        "articles": len(data.get("articles") or []),
        "stats": stats,
        "cached": bool(data.get("cached")),
        "error": None,
    }


def probe(key: str = "") -> dict:
    """设置页的连通性测试：拉一批真实爆款文章。"""
    started = time.time()
    r = fetch("宠物", days=7, key=key, use_cache=False)
    out = {"ok": bool(r.get("ok")), "ms": int((time.time() - started) * 1000),
           "count": len(r.get("articles") or []), "error": r.get("error")}
    if r.get("articles"):
        out["sample"] = (r["articles"][0].get("title") or "")[:60]
    return out
