#!/usr/bin/env python3
"""从成稿生成传播素材包，不改正文。

产物包括标题候选、封面短句、搜一搜关键词、朋友圈/社群文案和小红书草稿。
平台随后用第一个封面短句排版封面；标题候选由运营者决定是否替换。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import app  # noqa: E402
import agent_runner  # noqa: E402
from title_audit import rank_cover_lines, rank_titles  # noqa: E402

H1_RE = re.compile(r"^#\s+(.+?)\s*$", re.MULTILINE)
MD_RE = re.compile(r"[#*`\[\]()>]")
BAD_TITLE_WORDS = ("震惊", "必看", "再不看就晚了", "万万没想到", "炸裂")


def read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def write_json(path: Path, value: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name("." + path.name + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    temp.replace(path)


def clean(value) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def article_info(article: Path, fallback: str):
    try:
        text = article.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return fallback or "封面", "", []
    found = H1_RE.search(text)
    title = clean(MD_RE.sub("", found.group(1))) if found else (fallback or "封面")
    body_lines = []
    headings = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("## "):
            headings.append(clean(MD_RE.sub("", s[3:])))
        elif s and not s.startswith("#") and not s.startswith("!["):
            body_lines.append(clean(MD_RE.sub("", s)))
    return title, "\n".join(body_lines), headings


def model_growth(title: str, body: str, headings: list, trend: str = ""):
    trend_note = ""
    if trend:
        trend_note = (
            "\n\n同赛道最近爆掉的标题（只用来判断读者关心什么，不要照抄句式，"
            "不要为了像它们而加感叹号、夸张词或互动问句）：\n" + trend)
    prompt = (
        "你是公众号增长编辑。根据下面文章生成传播素材，只能使用文中已有事实，"
        "不要编造数字、案例、机构、亲历或医疗承诺。\n"
        "输出严格 JSON，不要代码围栏，不要解释：\n"
        '{"titles":[{"title":"不超过32字","type":"搜索|数字冲突|问题|利益|反常识","reason":"一句话"}],'
        '"cover_lines":["4到14字","4到14字","4到14字"],'
        '"cover_visual":{"metaphor":"一个能一眼看懂的具体视觉隐喻",'
        '"action":"必须以橘白猫为主体的单一动作","objects":["最多4个可见物件"],'
        '"tension":"画面里形成了什么冲突或因果"},'
        '"takeaway":"一句话结论，不超过60字",'
        '"search_keywords":["5到8个关键词"],'
        '"moments":["朋友圈文案1","朋友圈文案2","朋友圈文案3"],'
        '"community":"社群转发文案",'
        '"xiaohongshu":{"title":"小红书标题，不超过20字","body":"300到600字的小红书笔记，不能伪装亲历","tags":["话题1","话题2","话题3","话题4"]}}\n\n'
        "要求：titles 正好5个；cover_lines 正好3个；不要“震惊”“必看”“再不看就晚了”；"
        "标题要具体，优先包含文章已有的对象、动作、数字、冲突或读者收益；"
        "cover_lines 不要写“先看这几个判断”“一张清单看懂”这类空泛栏目语；"
        "每条必须包含一个具体对象和一个看得见的代价、分歧或结果。"
        "cover_visual 只能使用正文里支持的对象和关系，但可以做不冒充新闻现场的"
        "编辑插画隐喻；必须只有一个视觉中心、一个动作、一个明确冲突，"
        "action 必须以橘白猫为动作主体，主人最多辅助；"
        "objects 只写物件名称和形状，不写物件上的文字、数字或英文缩写；"
        "不要泛化成猫坐在桌边配文件和手。"
        "至少使用 3 种不同结构，不要让 5 个标题都依赖“不是A而是B”或反问；"
        "不要用“真正”“本质上”“底层逻辑”制造重量。" + trend_note + "\n\n"
        "标题：%s\n小节：%s\n正文：\n%s"
        % (title, "；".join(headings), body[:7000])
    )
    try:
        run = agent_runner.run(
            "operator", prompt, [], timeout=180, cwd="/root", reasoning="medium")
        if not run.get("ok"):
            return None
        raw = run.get("stdout") or ""
        hits = re.findall(r"\{.*\}", raw, re.S)
        for candidate in reversed(hits):
            try:
                data = json.loads(candidate)
                if isinstance(data, dict) and data.get("titles"):
                    return data
            except ValueError:
                continue
    except Exception:
        pass
    return None


def fallback_growth(title: str, body: str, headings: list):
    lead = body.split("。")[0].strip()
    if len(lead) > 60:
        lead = lead[:58] + "…"
    variants = [title]
    if not title.endswith(("？", "?")):
        variants.append(title + "？")
    if len(title) <= 24:
        variants.append("看懂" + title)
    cover = [title[:10], "先看这几个判断", "一张清单看懂"]
    keywords = []
    for item in headings + [title]:
        for word in re.findall(r"[\u4e00-\u9fff]{2,8}", item):
            if word not in keywords:
                keywords.append(word)
    return {
        "titles": [{"title": t, "type": "编辑", "reason": "从原文标题改写"}
                   for t in variants[:5]],
        "cover_lines": cover,
        "cover_visual": {
            "metaphor": "把标题里的核心对象放大成主视觉，用一个小物件形成前后对照",
            "action": "橘白猫正在推动或检查那个决定结果的关键物件",
            "objects": [title[:12], "一份对比材料", "一个结果物件"],
            "tension": "表面的说明与实际代价之间形成可见落差",
        },
        "takeaway": lead or title,
        "search_keywords": keywords[:8],
        "moments": [
            "这篇把「%s」讲清楚了，转给需要的朋友。" % title,
            lead or title,
            "如果你也在纠结这个问题，先把这篇存下来。",
        ],
        "community": "群里有人问「%s」，这篇整理了判断顺序，需要的自取。" % title,
        "xiaohongshu": {
            "title": title[:20],
            "body": (lead + "\n\n" + body[:360]).strip(),
            "tags": keywords[:4] or ["公众号写作"],
        },
        "fallback": True,
    }


def normalize(data: dict, title: str, body: str, headings: list):
    if not isinstance(data, dict):
        fallback = fallback_growth(title, body, headings)
        fallback["titles"] = rank_titles(fallback.get("titles") or [])
        fallback["cover_candidates"] = rank_cover_lines(
            fallback.get("cover_lines") or [], title)
        fallback["cover_lines"] = [x["text"] for x in fallback["cover_candidates"]]
        return fallback
    titles = []
    for item in data.get("titles") or []:
        if isinstance(item, str):
            item = {"title": item, "type": "编辑", "reason": ""}
        if not isinstance(item, dict):
            continue
        t = clean(item.get("title"))[:32]
        if len(t) < 4 or any(w in t for w in BAD_TITLE_WORDS):
            continue
        if t not in [x["title"] for x in titles]:
            titles.append({"title": t, "type": clean(item.get("type"))[:12],
                           "reason": clean(item.get("reason"))[:60]})
    if not titles:
        titles = fallback_growth(title, body, headings)["titles"]
    covers = []
    for item in data.get("cover_lines") or []:
        t = clean(item)
        if 4 <= len(t) <= 14 and t not in covers:
            covers.append(t)
    if len(covers) < 3:
        covers.extend(x for x in fallback_growth(title, body, headings)["cover_lines"]
                      if x not in covers)
    cover_candidates = rank_cover_lines(covers[:5], title)
    covers = [x["text"] for x in cover_candidates[:3]]
    takeaway = clean(data.get("takeaway"))[:80] or fallback_growth(title, body, headings)["takeaway"]
    keywords = [clean(x) for x in data.get("search_keywords") or [] if clean(x)]
    if not keywords:
        keywords = fallback_growth(title, body, headings)["search_keywords"]
    moments = [clean(x) for x in data.get("moments") or [] if clean(x)]
    if not moments:
        moments = fallback_growth(title, body, headings)["moments"]
    community = clean(data.get("community")) or fallback_growth(title, body, headings)["community"]
    xhs = data.get("xiaohongshu") if isinstance(data.get("xiaohongshu"), dict) else {}
    xhs_title = clean(xhs.get("title"))[:20] or title[:20]
    xhs_body = clean(xhs.get("body"))[:800] or fallback_growth(title, body, headings)["xiaohongshu"]["body"]
    tags = [clean(x) for x in xhs.get("tags") or [] if clean(x)][:8]
    if not tags:
        tags = keywords[:4]
    fallback_visual = fallback_growth(title, body, headings)["cover_visual"]
    visual = data.get("cover_visual") if isinstance(data.get("cover_visual"), dict) else {}
    objects = [clean(x)[:24] for x in visual.get("objects") or [] if clean(x)][:4]
    cover_visual = {
        "metaphor": clean(visual.get("metaphor"))[:120] or fallback_visual["metaphor"],
        "action": clean(visual.get("action"))[:120] or fallback_visual["action"],
        "objects": objects or fallback_visual["objects"],
        "tension": clean(visual.get("tension"))[:120] or fallback_visual["tension"],
    }
    return {
        "titles": rank_titles(titles)[:5],
        "cover_lines": covers[:3],
        "cover_candidates": cover_candidates[:3],
        "cover_visual": cover_visual,
        "takeaway": takeaway,
        "search_keywords": keywords[:8],
        "moments": moments[:3],
        "community": community,
        "xiaohongshu": {"title": xhs_title, "body": xhs_body, "tags": tags},
        "fallback": False,
    }


def trend_titles(job_dir: Path, limit: int = 8) -> str:
    """从 trend.json 里取出同赛道爆款标题，作为标题生成的参考。

    这是"读者在关心什么"的事实，不是句式模板。
    没有 trend.json 就返回空串，标题生成照原样走。
    """
    data = read_json(job_dir / "trend.json") or {}
    if not data.get("ok"):
        return ""
    stats = data.get("stats") or {}
    tops = stats.get("top_articles") or []
    titles = [t.get("title") for t in tops[:limit] if t.get("title")]
    return "\n".join("- " + t for t in titles)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--job", required=True)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    job_json = Path(args.job).resolve()
    if job_json.is_dir():
        job_json = job_json / "job.json"
    job_dir = job_json.parent
    article = job_dir / "article.md"
    growth_path = job_dir / "growth.json"
    if growth_path.is_file() and not args.force:
        print(json.dumps({"status": "skipped", "reason": "传播素材已存在",
                          "growth": str(growth_path)}, ensure_ascii=False))
        return 0
    if not article.is_file():
        print(json.dumps({"status": "skipped", "reason": "article.md 还不存在"},
                         ensure_ascii=False))
        return 0
    job = read_json(job_json) or {}
    title, body, headings = article_info(article, job.get("topic") or "")
    raw = model_growth(title, body, headings, trend=trend_titles(job_dir))
    data = normalize(raw or {}, title, body, headings)
    data.update({
        "source_title": title,
        "account": job.get("account") or "",
        "model": "deepseek-flash",
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    })
    write_json(growth_path, data)
    print(json.dumps({"status": "completed", "growth": str(growth_path),
                      "titles": len(data["titles"]),
                      "cover_lines": data["cover_lines"],
                      "fallback": data.get("fallback", False)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
