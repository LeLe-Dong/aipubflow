#!/usr/bin/env python3
"""公众号可读性与 AI 模板感体检。

它不是“像不像人”的玄学判断，而是检查成熟编辑通常不会密集出现的模板特征：
固定编号小节、满屏加粗、句式重复、段落长度过于整齐、报告式转场、
连续格言短段、回扣开头和模板化行动号召。
"""
from __future__ import annotations

import argparse
import json
import math
import re
from collections import Counter
from pathlib import Path


AI_PHRASES = [
    "不难看出", "值得注意的是", "换句话说", "从某种意义上说",
    "综上所述", "总而言之", "在当今", "随着时代", "众所周知",
    "看到这里", "下面我们", "本文将", "你会发现",
]

META_OUTLINE_PHRASES = [
    "先把话说明白", "这个数字的口径值得", "把镜头拉回", "举个示意计算",
    "举个例", "反过来看", "需要做决定的时候", "更能说明问题的是",
    "更让人意外的是", "这才是问题的关键", "先分清三件事",
    "拿到一张报价单", "按一个顺序问下去",
]

REPORT_TRANSITIONS = [
    "也就是说", "相比之下", "更该问的是", "更该关心的是", "并不代表",
    "不等于", "问题在于", "反过来看", "更重要的是", "真正值得",
    "这背后", "反过来说", "不能简单", "需要分清的是",
]

CONCLUSION_TAILS = (
    "才是成本", "本身就是成本", "才是关键", "才是问题", "值得怀疑",
    "没有意义", "更接近", "不等于", "并不代表", "不能只看",
)

GENERIC_HEADINGS = [
    "背景介绍", "背景分析", "深层原因", "影响分析", "未来展望",
    "问题分析", "解决方案", "总结与思考",
]


def clean(text: str) -> str:
    text = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"[*_`>#]", "", text)
    return re.sub(r"\s+", "", text)


def parse_article(path: Path) -> dict:
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    title = next((x[2:].strip() for x in lines if x.startswith("# ")), "")
    headings = []
    blocks, cur = [], []
    for line in lines:
        s = line.strip()
        if s.startswith("## "):
            headings.append(s[3:].strip())
        if not s:
            if cur:
                blocks.append("\n".join(cur))
                cur = []
            continue
        if s.startswith("# ") or s.startswith("## ") or s.startswith("!["):
            if cur:
                blocks.append("\n".join(cur))
                cur = []
            continue
        cur.append(s)
    if cur:
        blocks.append("\n".join(cur))
    paragraphs = [b for b in blocks if clean(b)]
    return {
        "title": title,
        "headings": headings,
        "paragraphs": paragraphs,
        "text": "\n\n".join(paragraphs),
    }


def pct(part: int, total: int) -> float:
    return (part / total) if total else 0.0


def audit(path: Path) -> dict:
    data = parse_article(path)
    text = data["text"]
    paras = data["paragraphs"]
    clean_paras = [clean(p) for p in paras]
    lengths = [len(p) for p in clean_paras if p]
    body_chars = sum(lengths)
    headings = data["headings"]
    bold_count = len(re.findall(r"\*\*.+?\*\*", text))
    short_count = sum(1 for n in lengths if n <= 35)
    long_count = sum(1 for n in lengths if n > 220)
    avg_len = sum(lengths) / len(lengths) if lengths else 0
    variance = (
        sum((n - avg_len) ** 2 for n in lengths) / len(lengths)
        if lengths else 0
    )
    std = math.sqrt(variance)
    cv = std / avg_len if avg_len else 0

    phrase_counts = {p: text.count(p) for p in AI_PHRASES if p in text}
    outline_counts = {p: text.count(p) for p in META_OUTLINE_PHRASES if p in text}
    marker_counts = {
        "不是": text.count("不是"),
        "而是": text.count("而是"),
        "真正": text.count("真正"),
        "本质上": text.count("本质上"),
        "这意味着": text.count("这意味着"),
        "换句话说": text.count("换句话说"),
        "首先/其次/最后": sum(
            1 for p in clean_paras
            if p.startswith(("首先", "其次", "最后"))
        ),
    }
    numbered_headings = sum(
        1 for h in headings if re.match(r"^(?:[一二三四五六七八九十]+[、.]|\d+[、.])", h)
    )
    generic_headings = [h for h in headings if any(w in h for w in GENERIC_HEADINGS)]

    score = 100.0
    issues = []

    def add(points: float, kind: str, message: str, fix: str):
        nonlocal score
        score -= points
        issues.append({"type": kind, "severity": "high" if points >= 6 else "medium",
                       "message": message, "fix": fix, "penalty": points})

    if bold_count > 8:
        add(min(20, (bold_count - 8) * 2), "bold_density",
            f"全文有 {bold_count} 处加粗，重点已经失去层级",
            "压到 3—6 处；只保留关键数字、真实转折或一句强判断")
    elif body_chars >= 1200 and pct(bold_count, body_chars) > 0.0025:
        add(4, "bold_density", f"加粗密度偏高（{bold_count} 处）",
            "删除形容词、常规结论和每段末尾的加粗")

    if len(lengths) >= 15 and cv < 0.55 and 50 <= avg_len <= 100:
        add(7, "paragraph_rhythm",
            f"段落平均 {avg_len:.0f} 字，波动系数仅 {cv:.2f}，节奏过于整齐",
            "加入若干一句话短段，也允许完整机制段适当变长；不要像统一尺寸的盒子")
    if long_count:
        add(min(8, long_count * 2), "paragraph_rhythm",
            f"有 {long_count} 个段落超过 220 字",
            "按动作或信息层拆开，优先拆包含多个主体的长段")

    if len(headings) == 5:
        if numbered_headings >= 4:
            add(8, "heading_template",
                "5 个小节中有 4 个以上使用连续编号，模板感明显",
                "去掉“一、二、三”编号；根据内容改成 3—5 个自然小节")
        else:
            add(3, "heading_template", "固定 5 个小节容易形成相同骨架",
                "让结构服从题材，不要为了整齐固定节数")
    if generic_headings:
        add(5, "heading_template",
            "出现目录词小标题：" + "、".join(generic_headings[:3]),
            "改成这篇文章独有的具体事实或判断")

    if marker_counts["不是"] > 5:
        add(min(10, (marker_counts["不是"] - 5) * 1.5), "phrase_repeat",
            f"“不是”出现 {marker_counts['不是']} 次",
            "保留真正需要的否定句，其余改成直接陈述动作或事实")
    if marker_counts["而是"] > 2:
        add(min(6, (marker_counts["而是"] - 2) * 2), "phrase_repeat",
            f"“而是”出现 {marker_counts['而是']} 次，像固定反转句式",
            "“不是 A，而是 B”全文最多保留 1 次")
    for word, limit in (("真正", 1), ("本质上", 1), ("这意味着", 1), ("换句话说", 1)):
        if marker_counts[word] > limit:
            add(min(5, (marker_counts[word] - limit) * 1.5), "phrase_repeat",
                f"“{word}”出现 {marker_counts[word]} 次",
                f"全文最多保留 {limit} 次，其余改成具体因果")
    if marker_counts["首先/其次/最后"] >= 3:
        add(5, "phrase_repeat", "出现机械三段式“首先/其次/最后”",
            "按事实关系自然推进，不用固定连接词给文章编号")

    ai_hits = sum(phrase_counts.values())
    if ai_hits:
        add(min(12, ai_hits * 2), "generic_phrases",
            "出现 AI 常见套话：" + "、".join(f"{k}×{v}" for k, v in phrase_counts.items()),
            "直接删除套话，改成前一句事实自然推出的下一句")

    outline_hits = sum(outline_counts.values())
    if outline_hits:
        add(min(16, outline_hits * 3.5), "outline_voice",
            "出现提纲提示式转场：" + "、".join(
                f"{k}×{v}" for k, v in outline_counts.items()),
            "删掉“先说明白、举个数、反过来看”等写作过程提示，"
            "直接让事实和人物把段落往下推")

    transition_counts = {}
    aphorisms = []
    conclusion_tails = 0
    if clean_paras:
        opening = clean_paras[0]
        bad_openers = ("在当今", "随着", "众所周知", "先说结论", "本文将", "下面我们")
        if opening.startswith(bad_openers):
            add(7, "opening", "开头先讲背景或写作意图",
                "第一段直接写对象、动作、数字、规则或冲突")
        elif opening.startswith(("看懂这一层", "说到底", "归根结底", "其实")):
            add(4, "opening", "开头使用二手总结句，缺少具体事实",
                "先写发生了什么，再把总结放到后面")

        transition_counts = {
            p: sum(x.count(p) for x in clean_paras)
            for p in REPORT_TRANSITIONS
            if any(p in x for x in clean_paras)
        }
        transition_hits = sum(transition_counts.values())
        if transition_hits >= 3:
            add(min(9, (transition_hits - 2) * 1.5), "report_voice",
                "报告式转场偏密：" + "、".join(
                    f"{k}×{v}" for k, v in transition_counts.items()),
                "优先用对象、时间、金额、责任主体和动作变化转场；"
                "只有确有意义时才保留连接词")

        aphorisms = [
            p for p in clean_paras
            if len(p) <= 28 and not re.search(r"\d", p)
        ]
        if len(aphorisms) >= 4 and pct(len(aphorisms), len(clean_paras)) >= 0.10:
            add(4, "aphorism_density",
                f"有 {len(aphorisms)} 个很短的判断段，容易形成格言堆叠",
                "只保留真正独立的事实或转折；把连续判断合并回完整段落，"
                "不要用一句话短段制造节奏")

        lead_words = Counter(
            re.sub(r"^[^\u4e00-\u9fff]+", "", p)[:1]
            for p in clean_paras
            if re.sub(r"^[^\u4e00-\u9fff]+", "", p)
        )
        if lead_words:
            lead, lead_count = lead_words.most_common(1)[0]
            if lead_count >= 7 and pct(lead_count, len(clean_paras)) >= 0.22:
                add(3, "paragraph_openers",
                    f"有 {lead_count} 个段落都以“{lead}”开头，句段入口过于一致",
                    "根据事实变化调整主语和动作，不要机械沿用同一段首")

        conclusion_tails = sum(
            1 for p in clean_paras if p.rstrip("。！？!?").endswith(CONCLUSION_TAILS)
        )
        if conclusion_tails >= 5 and pct(conclusion_tails, len(clean_paras)) >= 0.13:
            add(3, "mechanical_conclusion",
                f"有 {conclusion_tails} 个段落落在同一类判断句上",
                "允许事实段直接结束；删掉不增加新信息的段尾判断")

        ending_scope = clean_paras[-4:]
        tail_cta = any(re.match(
            r"^(?:如果你|当你|要是你|建议你|可以先|不妨|先存|记住|下次)",
            p
        ) for p in ending_scope)
        tail_recap = any(re.match(
            r"^(?:开头|回到开头|最后|回看|总结|说到底)", p
        ) for p in ending_scope)
        if tail_cta or tail_recap:
            ending_name = "行动号召" if tail_cta and not tail_recap else (
                "回扣开头" if tail_recap and not tail_cta else "回扣开头加行动号召"
            )
            add(5 if tail_cta and tail_recap else 3, "cta_tail",
                f"结尾出现模板化{ending_name}",
                "检查这个结尾是否由前文事实自然推出；若没有新增条件，"
                "直接停在最后一个事实、代价或未决边界")

    section_tails = []
    for p in clean_paras:
        if p.startswith(("这意味着", "所以", "因此", "总之", "由此可见", "这说明")):
            section_tails.append(p[:12])
    if len(section_tails) >= 4:
        add(6, "mechanical_conclusion",
            "多个段落都用“所以/这意味着/总之”收尾，形成机械总结",
            "删掉至少一半总结句，让事实本身完成推进")

    question_count = text.count("？") + text.count("?")
    if question_count > 4:
        add(3, "question_spam", f"全文有 {question_count} 个问句，互动痕迹过重",
            "只保留真正需要追问的 1—2 个问题")

    if re.search(r"^(?:你|我们)(?:是不是|有没有)", clean_paras[0] if clean_paras else ""):
        add(3, "opening", "开头像社交平台互动话术",
            "用事实或场景开场，不用强行提问拉互动")

    return {
        "score": round(max(0, score), 1),
        "status": "ok" if score >= 82 else "needs_edit",
        "target": 82,
        "title": data["title"],
        "body_chars": body_chars,
        "paragraphs": len(lengths),
        "avg_paragraph_chars": round(avg_len, 1),
        "paragraph_cv": round(cv, 2),
        "short_paragraphs": short_count,
        "long_paragraphs": long_count,
        "headings": headings,
        "numbered_headings": numbered_headings,
        "bold_count": bold_count,
        "questions": question_count,
        "markers": marker_counts,
        "generic_phrases": phrase_counts,
        "outline_phrases": outline_counts,
        "report_transitions": transition_counts,
        "aphorism_paragraphs": len(aphorisms),
        "conclusion_tail_paragraphs": conclusion_tails,
        "issues": issues,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--article", required=True)
    ap.add_argument("--json-out", default="")
    ap.add_argument("--min-score", type=float, default=82)
    args = ap.parse_args()
    path = Path(args.article)
    if not path.is_file():
        raise SystemExit("article not found: %s" % path)
    result = audit(path)
    result["passed"] = result["score"] >= args.min_score
    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(0 if result["passed"] else 2)


if __name__ == "__main__":
    main()
