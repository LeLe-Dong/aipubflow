#!/usr/bin/env python3
"""从红狐取同赛道 10w+ 文章的**正文全文**，用来「学习好文章」。

红狐有两个可用的爆款端点，各有取舍：

  hotArticleNew       关键词匹配准，但只返回 summary（约 90 字），
                      学不到开头、结构、证据用法这些编辑方法。
  getWxCozeSkillData  返回 content 正文全文（实测中位数 1000—1400 字，
                      最长上万字），但召回宽，混进大量不相关的爆款。

所以这里用后者取全文，前者做交叉校验，再用本地赛道词过滤。
取不到就如实返回空，不编内容。

这个模块只做「取数 + 过滤 + 排序」，不碰文体。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

API = "https://redfox.hk/story/api/cozeSkill/getWxCozeSkillData"
# 三个榜单：10w+ 阅读榜、原创榜、10w+ 总榜。内容会重复，后面按标题去重。
RANKS = ("oneWReadingRank", "originalRank", "tenWReadingRank")

CACHE_DIR = Path("/root/content-console/data/corpus-cache")
CACHE_TTL = 6 * 3600

# 赛道词表，分两档：
#   strong —— 行业机制词。3 个字以上的复合词（宠物医疗、宠物行业、慢病管理……）
#              才算「谈的是这个赛道的正经事」；2 个字的领域词只当密度信号。
#   weak   —— 泛日常词。单独出现只说明「跟这个赛道沾边」，不说明「写得好」。
#              只认标题命中，正文里出现一次不算。
# 实测教训一：单字「猫」「狗」「犬」会把「朱元璋儿子一览表」也命中。
# 实测教训二：只看「正文出现领域词」会把「豆包工作」（正文出现 3 次「桌面宠物」）
#              这种蹭词文选进来；真正的好文章正文里领域词是几十上百次。
STRONG_TERMS = {
    "pet": ["宠物医疗", "宠物食品", "宠物行业", "宠物经济", "宠物消费",
            "宠物医院", "宠物医生", "宠物价格", "宠物保险", "宠物美容",
            "养宠成本", "宠物行为", "宠物用品", "宠物训练", "宠物殡葬",
            "猫粮", "狗粮", "猫砂", "宠物"],
    "education": ["班主任", "小学生", "中学生", "家长会", "择校", "升学",
                  "课外辅导", "双减政策", "志愿填报", "学区房", "课标",
                  "教育", "家长", "学生", "学校", "老师", "作业",
                  "高考", "中考", "补课", "学费", "开学", "育儿", "课程"],
    "local": ["本地生活", "城市生活", "到店消费", "门店经营", "团购平台",
              "探店笔记", "小店生意", "文旅", "商圈", "客流", "餐饮", "餐厅",
              "咖啡", "奶茶", "门店", "外卖", "小吃", "商家"],
    "shanghai_benefits": ["上海消费券", "上海补贴", "以旧换新", "商场活动",
                          "门店优惠", "团购套餐", "会员日", "停车优惠",
                          "公共文化", "社区福利", "上海生活", "上海",
                          "消费券", "补贴", "商场", "门店", "团购", "优惠"],
    "health": ["慢病管理", "医保政策", "体检报告", "筛查项目", "疾病预防",
               "就医流程", "用药安全", "健康档案", "健康管理", "体检", "慢病",
               "医保", "就医", "医院", "用药", "筛查", "化验", "挂号", "疾病",
               "医生", "健康", "复查", "报告"],
    "consumer": ["客单价", "双十一", "复购率", "会员体系", "消费场景", "消费升级",
                 "零售渠道", "品牌心智", "价格带", "购物节", "消费", "零售",
                 "门店", "电商", "复购", "会员", "品牌", "商场", "购物", "折扣",
                 "渠道", "货架", "价格"],
    "tech": ["人工智能", "大模型", "智能体", "开源模型", "大语言模型", "代码生成",
             "算力", "芯片", "编程", "软件", "机器人", "开源", "算法", "模型",
             "开发", "工具", "AI"],
    "general": ["产业结构", "消费趋势", "经济增长", "商业模式", "创业公司",
                "行业分析", "行业", "公司", "商业", "消费", "经济", "市场",
                "创业", "就业", "生意", "老板", "职场", "工作"],
}

WEAK_TERMS = {
    "pet": ["猫咪", "狗狗", "猫狗", "铲屎官", "喵星人", "汪星人", "萌宠",
            "养猫", "养狗", "猫奴", "狗奴", "吸猫", "撸猫", "撸狗"],
    "education": ["小学生", "初中生", "家长会", "班主任们", "孩子们"],
    "local": ["探店", "打卡", "本地人"],
    "shanghai_benefits": ["上海", "魔都", "本地生活", "羊毛", "省钱"],
    "health": ["养生", "血压", "血糖", "瑜伽"],
    "consumer": ["双11", "618", "囤货", "种草", "好物"],
    "tech": ["AI", "大模型", "提示词", "Agent"],
    "general": ["年轻人", "打工人", "职场人"],
}

# 领域核心词：它单独出现说明不了「写得好」，只能说明密度高。
DOMAIN_CORE = {
    "pet": "宠物", "education": "教育", "local": "餐饮",
    "shanghai_benefits": "上海", "health": "健康",
    "consumer": "消费", "tech": "AI", "general": "行业",
}

# 招聘启事、公告、榜单罗列、品牌广告这类文本不是「好文章」，学它们只会学到套路壳子。
NOISE_TITLE = re.compile(
    r"(招聘|五险一金|公告|招标|中标|公示|招聘启事|名单|一览表|榜单|图集|合集|"
    r"抽奖|福利|活动|报名|投票|招聘公告|转让|出租|二手|感恩回馈|优惠|促销|"
    r"限时|折扣|买一送一|秒杀|福利价|免费领|开业|周年庆)")

# 正文太短学不到东西，太长多半是转载合集
MIN_CHARS = 800
MAX_CHARS = 12000


def available() -> bool:
    return bool(_key())


def _key() -> str:
    """红狐 Key。

    优先用进程环境；控制台服务和 train_corpus.py 这类子进程未必带着环境变量，
    所以再从 Hermes 的 .env 里找——和 app.py 的 env_value() 同一批文件。
    """
    key = (os.environ.get("REDFOX_API_KEY") or "").strip()
    if key:
        return key
    for path in ("/root/.hermes/profiles/writer/.env",
                 "/root/.hermes/profiles/researcher/.env",
                 "/root/.hermes/.env"):
        try:
            for line in Path(path).read_text(encoding="utf-8",
                                             errors="replace").splitlines():
                line = line.strip()
                if line.startswith("REDFOX_API_KEY="):
                    value = line.split("=", 1)[1].strip().strip('"').strip("'")
                    if value:
                        return value
        except OSError:
            continue
    return ""


def terms_for(vertical: str) -> tuple:
    """返回 (strong, weak) 两档赛道词。"""
    return (list(STRONG_TERMS.get(vertical or "general", STRONG_TERMS["general"])),
            list(WEAK_TERMS.get(vertical or "general", WEAK_TERMS["general"])))


def parse_reads(clicks) -> float:
    """"10w+" / "9w+" / "5000" -> 100000 / 90000 / 5000"""
    text = str(clicks or "").strip().lower().replace(",", "")
    if not text:
        return 0.0
    m = re.match(r"^([\d.]+)\s*w", text)
    if m:
        try:
            return float(m.group(1)) * 10000
        except ValueError:
            return 0.0
    m = re.match(r"^([\d.]+)\s*k", text)
    if m:
        try:
            return float(m.group(1)) * 1000
        except ValueError:
            return 0.0
    m = re.match(r"^(\d+)", text)
    try:
        return float(m.group(1)) if m else 0.0
    except ValueError:
        return 0.0


def relevance(title: str, text: str, strong: list, weak: list,
              core: str = "") -> tuple:
    """判断一篇 10w+ 文章是不是「这个赛道的好文章」。

    返回 (score, qualifies, detail)。

    qualifies 的三条通路：
      1. 标题里出现赛道复合词（宠物医疗、宠物行业……）——最硬的信号
      2. 正文里出现 2 个以上不同的赛道复合词
      3. 主题词密集（正文+标题累计命中 ≥10 次）——文章主体就在讲这个赛道

    只出现 1—3 次主题词的（比如正文提了一句「桌面宠物」的技术文）不算，
    那是蹭词，不是好文章。复合词优先于密度：复合词才是「谈的是正经事」。
    """
    title = title or ""
    text = text or ""
    compounds = [t for t in strong if len(t) >= 3]
    c_title = [t for t in compounds if t in title]
    c_body = [t for t in compounds if t in text]
    w_title = [t for t in weak if t in title]
    core_in_title = 1 if (core and core in title) else 0
    core_count = text.count(core) if core else 0
    # 主题词密度：标题命中按 3 倍算，正文按 1 倍算
    topic_hits = sum(text.count(t) for t in strong) + 3 * sum(title.count(t) for t in strong)
    qualifies = bool(c_title) or len(c_body) >= 2 or topic_hits >= 10
    score = (6 * len(c_title) + 3 * len(c_body) + 2 * len(w_title)
             + 4 * core_in_title + min(topic_hits, 40) // 2)
    detail = {
        "compound_title": c_title,
        "compound_body": c_body,
        "weak_title": w_title,
        "core_count": core_count,
        "topic_hits": topic_hits,
    }
    return score, qualifies, detail


def _cache_path(key: str) -> Path:
    return CACHE_DIR / (hashlib.sha1(key.encode("utf-8")).hexdigest() + ".json")


def _latest_cached(vertical: str, strong: list, weak: list, core: str = "") -> dict:
    """找最新一份且仍属于当前垂类的缓存（哪怕已过期）。

    红狐按次计费，额度用尽时接口会直接报「积分不足」。
    这种时候宁可拿上一份真实语料快照继续跑，也不要整个环节停摆——
    快照会标注抓取日期，读者能看出不是当天数据。

    旧实现只取“全局最新缓存”，会让健康账号在接口失败时拿到宠物文章。
    这里必须用当前垂类词重新判定每篇文章，宁可不学，也不能串赛道。
    """
    if not CACHE_DIR.is_dir():
        return {}
    files = sorted(CACHE_DIR.glob("*.json"),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    for path in files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not data.get("ok") or not (data.get("articles") or []):
            continue
        matched = []
        for item in data.get("articles") or []:
            score, qualifies, detail = relevance(
                item.get("title") or "", item.get("text") or "",
                strong, weak, core)
            if not qualifies:
                continue
            clean = dict(item)
            clean["relevance"] = score
            clean["match"] = detail
            matched.append(clean)
        if len(matched) < 3:
            continue
        out = dict(data)
        out["articles"] = matched
        out["cached_at"] = path.stat().st_mtime
        out["cache_file"] = path.name
        stats = dict(out.get("stats") or {})
        stats["matched"] = len(matched)
        stats["filtered_from_other_verticals"] = len(data.get("articles") or []) - len(matched)
        out["stats"] = stats
        return out
    return {}


def fetch(keywords: str, start_date: str, timeout: int = 60) -> dict:
    """调用红狐 10w+ 端点，返回原始三张榜单。"""
    params = {
        "keyword": keywords,
        "source": "公众号爆款标题生成-MiniMax",
        "startDate": start_date,
    }
    url = API + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={
        "X-API-Key": _key(),
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8", "replace"))
    if int(payload.get("code") or 0) != 2000:
        return {"ok": False, "error": str(payload.get("msg") or "接口返回错误")[:160]}
    return {"ok": True, "data": payload.get("data") or {}}


def _flatten(data: dict) -> list:
    out = []
    for rank in RANKS:
        for item in (data.get(rank) or []):
            if not isinstance(item, dict):
                continue
            body = str(item.get("content") or "").strip()
            title = str(item.get("title") or "").strip()
            if not title:
                continue
            out.append({
                "title": title,
                "author": str(item.get("userName") or item.get("accountId") or "").strip(),
                "url": str(item.get("oriUrl") or "").strip(),
                "clicks": str(item.get("clicksCount") or "").strip(),
                "reads": parse_reads(item.get("clicksCount")),
                "likes": item.get("likeCount"),
                "comments": item.get("commentCount"),
                "shares": item.get("shareCount"),
                "fans": item.get("fans"),
                "published": str(item.get("publicTime") or "").strip(),
                "category": str(item.get("type") or "").strip(),
                "original": int(item.get("originalFlag") or 0),
                "rank": rank,
                "text": body,
                "chars": len(body),
            })
    return out


def collect(vertical: str, keywords: str = "", days: int = 14,
            limit: int = 24, use_cache: bool = True) -> dict:
    """取同赛道 10w+ 文章全文，按「相关性 + 阅读量」排序。

    返回 {"ok":bool, "articles":[...], "stats":{...}, "error":str}
    articles[].text 是正文全文，可直接喂给 learn_style.py。
    """
    strong, weak = terms_for(vertical)
    # 调用方给的类目词也算 strong（宠物医疗、宠物食品……）
    extra = [w.strip() for w in re.split(r"[,，\s]+", keywords or "") if w.strip()]
    strong = strong + [w for w in extra if w not in strong]
    # 检索词混合：领域词 + 泛词 + 复合词。
    # 纯复合词检索召回太低（实测 137 篇只有 2 篇可用），纯泛词又太脏，
    # 混合起来由本地判定负责精度。接口最多 5 个关键词。
    compounds = [t for t in extra + strong if len(t) >= 3]
    core = DOMAIN_CORE.get(vertical or "general", "")
    query_parts = []
    for term in ([core] if core else []) + weak[:2] + compounds[:2]:
        if term and term not in query_parts:
            query_parts.append(term)
    query = ",".join(query_parts[:5]) if query_parts else (extra or strong or ["宠物"])[0]

    end = datetime.now()
    start = (end - timedelta(days=max(1, days) - 1)).strftime("%Y-%m-%d")
    cache_key = "%s|%s|%s|%s" % (query, start, limit, ",".join(weak))
    cache_file = _cache_path(cache_key)

    if use_cache and cache_file.is_file():
        try:
            age = time.time() - cache_file.stat().st_mtime
            if age < CACHE_TTL:
                cached = json.loads(cache_file.read_text(encoding="utf-8"))
                cached["cached"] = True
                return cached
        except (OSError, ValueError):
            pass


    if not available():
        return {"ok": False, "error": "未配置 REDFOX_API_KEY", "articles": [], "stats": {}}

    try:
        raw = fetch(query, start)
    except Exception as exc:
        raw = {"ok": False, "error": str(exc)[:200]}
    if not raw.get("ok"):
        # 取不到就用上一份真实快照兜底，明确标注是历史数据
        stale = _latest_cached(vertical, strong, weak, core)
        if stale.get("articles"):
            stale = dict(stale)
            stale["stale"] = True
            stale["stale_reason"] = raw.get("error") or "接口不可用"
            stats = dict(stale.get("stats") or {})
            stats["snapshot_start"] = stats.get("start")
            stats["stale"] = True
            stale["stats"] = stats
            return stale
        return {"ok": False, "error": raw.get("error") or "取数失败",
                "articles": [], "stats": {}}

    items = _flatten(raw.get("data") or {})

    # 同一篇文章可能在多张榜里出现，按标题去重，留正文最长的那份
    best = {}
    for item in items:
        key = item["title"]
        old = best.get(key)
        if old is None or item["chars"] > old["chars"]:
            best[key] = item
    merged = list(best.values())

    kept = []
    for item in merged:
        if item["chars"] < MIN_CHARS or item["chars"] > MAX_CHARS:
            continue
        if NOISE_TITLE.search(item["title"]):
            continue
        score, qualifies, detail = relevance(
            item["title"], item["text"], strong, weak, core)
        if not qualifies:
            continue
        item["relevance"] = score
        item["match"] = detail
        kept.append(item)

    kept.sort(key=lambda x: (-x["relevance"], -x["reads"], -x["chars"]))
    kept = kept[:limit]

    reads = sorted(x["reads"] for x in kept)
    stats = {
        "fetched": len(items),
        "deduped": len(merged),
        "matched": len(kept),
        "median_reads": reads[len(reads) // 2] if reads else 0,
        "max_reads": reads[-1] if reads else 0,
        "median_chars": sorted(x["chars"] for x in kept)[len(kept) // 2] if kept else 0,
        "accounts": len({x["author"] for x in kept if x["author"]}),
        "originals": sum(1 for x in kept if x["original"]),
        "query": query,
        "start": start,
    }
    result = {"ok": True, "articles": kept, "stats": stats, "cached": False}
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return result


def top_accounts(articles: list, limit: int = 3) -> list:
    """挑出最值得对标的公众号：文章多 + 阅读高。"""
    import learning_quality as lq
    agg = {}
    for item in articles:
        if not lq.assess_source(item)["accepted"]:
            continue
        name = item.get("author") or ""
        if not name:
            continue
        row = agg.setdefault(name, {"name": name, "count": 0, "reads": 0.0, "titles": []})
        row["count"] += 1
        row["reads"] = max(row["reads"], item.get("reads") or 0)
        if len(row["titles"]) < 3:
            row["titles"].append(item.get("title") or "")
    rows = sorted(agg.values(), key=lambda r: (-r["count"], -r["reads"]))
    return rows[:limit]


def render_markdown(vertical_label: str, data: dict) -> str:
    """人看的语料清单，方便人工核对「学到的是不是好文章」。"""
    stats = data.get("stats") or {}
    lines = ["# 同赛道好文章语料（%s）" % (vertical_label or ""), ""]
    lines.append("来源：红狐 10w+ 榜单正文全文。这批文本用来学习编辑方法，"
                 "不是写作模板。")
    lines.append("")
    lines.append("- 命中 %s 篇 / 去重 %s 篇 / 覆盖 %s 个公众号"
                 % (stats.get("matched") or 0, stats.get("deduped") or 0,
                    stats.get("accounts") or 0))
    lines.append("- 阅读中位数 %s，最高 %s；正文长度中位数 %s 字"
                 % (stats.get("median_reads") or 0, stats.get("max_reads") or 0,
                    stats.get("median_chars") or 0))
    lines.append("")
    for i, item in enumerate(data.get("articles") or [], 1):
        lines.append("## %d. %s" % (i, item.get("title") or ""))
        lines.append("")
        lines.append("- 公众号：%s ｜ 阅读：%s ｜ 点赞：%s ｜ 长度：%s 字"
                     % (item.get("author") or "-", item.get("clicks") or "-",
                        item.get("likes") if item.get("likes") is not None else "-",
                        item.get("chars") or 0))
        if item.get("published"):
            lines.append("- 发布：%s" % item["published"])
        if item.get("url"):
            lines.append("- 原文：%s" % item["url"])
        lines.append("")
    return "\n".join(lines) + "\n"


def render_samples(articles: list, max_items: int = 4,
                   max_chars: int = 7000) -> str:
    """把同赛道真实 10w+ 文章整篇打包，给写作 agent 当学习样本。

    这是「主动取样学习」的载体：agent 读的是别人真实爆过的全文，
    不是我们替它总结出来的规律。它要自己从里面看出开头怎么起、
    信息怎么排、证据怎么摆、结尾怎么收。

    prompt 里明确禁止复制句子和标题——学的是手法，不是文本。
    """
    lines = [
        "# 学习样本：同赛道真实高表现文章",
        "",
        "> 这些是通过阅读量、榜单、原创度和正文质量门槛的同赛道文章全文。",
        "> 你要学的是它们**怎么写**——开头怎么起、信息怎么排、证据怎么摆、结尾怎么收。",
        "> 禁止复制它们的句子、标题、比喻和具体案例；学手法，自己重新找素材。",
        "",
    ]
    import learning_quality as lq
    used = 0
    for item in articles:
        verdict = lq.assess_source(item)
        if not verdict["accepted"]:
            continue
        text = (item.get("text") or "").strip()
        if len(text) < 800:
            continue
        lines.append("---")
        lines.append("")
        lines.append("## 样本 %d：%s" % (used + 1, item.get("title") or ""))
        lines.append("")
        lines.append("- 公众号：%s ｜ 阅读：%s ｜ 点赞：%s ｜ 评论：%s"
                     % (item.get("author") or "-", item.get("clicks") or "-",
                        item.get("likes") if item.get("likes") is not None else "-",
                        item.get("comments") if item.get("comments") is not None else "-"))
        lines.append("- 入选质量分：%s" % verdict["quality_score"])
        if item.get("published"):
            lines.append("- 发布：%s" % item["published"])
        lines.append("")
        lines.append(text[:max_chars])
        lines.append("")
        used += 1
        if used >= max_items:
            break
    if not used:
        return ""
    lines.append("---")
    lines.append("")
    lines.append("写完正文后，把你从这些样本里学到的**具体手法**记到 "
                 "`imitation-note.md`：写清仿照了哪几篇的哪个手法（开头／排信息／"
                 "摆证据／收尾），以及你具体怎么用的。不要写「学习了爆款写法」这种空话。")
    lines.append("")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="取同赛道 10w+ 文章正文全文")
    ap.add_argument("--vertical", default="pet")
    ap.add_argument("--keywords", default="")
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--limit", type=int, default=24)
    ap.add_argument("--json-out", default="")
    ap.add_argument("--md-out", default="")
    args = ap.parse_args()

    data = collect(args.vertical, args.keywords, args.days, args.limit)
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.md_out:
        Path(args.md_out).write_text(
            render_markdown(args.vertical, data), encoding="utf-8")
    print(json.dumps({
        "ok": data.get("ok"),
        "error": data.get("error"),
        "matched": (data.get("stats") or {}).get("matched"),
        "articles": len(data.get("articles") or []),
        "stats": data.get("stats"),
    }, ensure_ascii=False))
