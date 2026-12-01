#!/usr/bin/env python3
"""用真实 10w+ 文章当标尺，评测一稿能不能打。

现有的 style_audit / claim_audit / compliance_scan 测的都是**内部规矩**：
文体有没有模板腔、数字有没有出处、有没有违禁词。这些通过了，不等于读者会看。

这个模块换一把尺子：拿同赛道**真实的 10w+ 文章**当参照系，
把稿子和它们放在同一组维度上比——开头钩子、信息密度、数字出处、读者代入、
可转发结论、段落节奏、标题点击力、结尾动作。

评分口径：每个维度拿语料（10w+ 文章）的中位数当基线。
  - 稿子达到或超过基线 → 100 分
  - 不到基线 → 按比例扣
总分 100 = **和同赛道 10w+ 文章的中位水平持平**。

要说清楚的是：阅读量最终由微信分发决定（账号权重、发布时段、首批曝光），
任何发布前的工具都保证不了具体阅读数。这个模块能保证的是——
稿子在"驱动阅读的那些特征"上，不比同赛道爆款差。

用法：
  python3 benchmark_quality.py --job <job.json> --json-out <dir>/benchmark.json --min-score 100
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
from pathlib import Path

import learning_quality

# 数字：百分比、金额、数量、年份、倍数
NUM = re.compile(r"\d+(?:\.\d+)?\s*(?:%|％|万|亿|元|块|年|月|天|个|次|倍|针|剂|岁|小时|分钟|家|款|项|条|倍)?")
PERCENT = re.compile(r"\d+(?:\.\d+)?\s*[%％]")
MONEY = re.compile(r"\d+(?:\.\d+)?\s*(?:万|亿)?\s*(?:元|块)")
YEAR = re.compile(r"(?:19|20)\d{2}\s*年")
# 引用与出处
# 出处信号。要严：通用词（医院、中心、研究所）不算出处，
# 否则「宠物医院」这种词会把「带出处的段落占比」的基线抬到虚高。
CITED = re.compile(r"(《[^》]{2,40}》|据[^，。；、\n]{2,20}(?:数据|报告|统计|白皮书|指引|指南|标准|意见|办法|调查|公告)|"
                   r"(?:数据显示|报告显示|统计显示|公开数据显示|调查显示)|"
                   r"[一-龥]{2,10}(?:部|局|委|协会|学会|基金会|研究所|研究院|白皮书|条例|规定|指引|指南|标准)(?![一-龥]))")
# 读者人称与场景
READER = re.compile(r"(你|你们|咱们|主人|家长|养宠的人|铲屎官)")
SCENE = re.compile(r"(前天|上周|上个月|上周三|那天|一次|家里|出门|带回家|凌晨|半夜|当初)")
PAIN = re.compile(r"(多少钱|贵|踩坑|后悔|白花|冤枉|怎么办|值不值|放心|担心|焦虑|急诊|该不该|值得)")
# 结论句信号
CONCL = re.compile(r"(因此|所以|关键在于|本质上|真正的|说白了|别|一定要|记住|关键不是|"
                    r"不是[^，。]{1,14}而是|结论|归根到底|区别在于)")
# 可执行动作
ACTION = re.compile(r"(清单|步骤|核对|确认|问|索要|带上|保存|记下|先问|去问|查一下|问价|"
                    r"向医生|向机构|要一份|对照)")
# 标题要素：按 10w+ 标题的真实用法来测——
# 爆款标题不写「省钱」这种营销词，写的是人群、趋势和量级。
TITLE_NUM = re.compile(r"[0-9一二三四五六七八九十百千万亿两]")
TITLE_CROWD = re.compile(r"(人们|人|年轻人|家长|主人|铲屎官|打工人|女生|男生|新手|养宠)")
TITLE_TENSION = re.compile(r"(未|正在|越来越|反而|却|竟|别|错|贵|坑|慌|难|小心|警惕|变了|不一样)")


def clean(text: str) -> str:
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text or "")
    text = re.sub(r"^\s*>\s.*$", " ", text, flags=re.M)
    text = re.sub(r"图：.*$", " ", text, flags=re.M)
    return re.sub(r"[#*`>]", "", text)


# 署名行、编辑行、监制行——不是正文内容。
# 红狐抓回来的公众号原文，第一行几乎都是「本文来自微信公众号：某某，作者：某某」。
# 它会白占开头 120 字的窗口，让语料的开头钩子被系统性低估。
BYLINE = re.compile(r"^(本文(来自|首发|转载|来源)|作者|编辑|监制|校对|实习生|排版|"
                    r"图片来源|原标题|题图|声明)[：:｜|\s]")


def paragraphize(text: str, min_len: int = 12) -> list:
    """把正文切成段落。

    微信原文的段间分隔**不统一**：有的用空行，有的用单换行，
    还有的写成「句号 + 空格」（抓取时被压成了一整行）。

    实测教训：最初这里只按空行切，结果 8 篇 10w+ 语料全被当成「1 段」，
    于是「带出处的段落占比」「带数字的段落占比」「可转发结论句占比」
    的基线全变成 100%——一把自己骗自己的尺子，
    稿子被扣分扣的其实是我方分段规则，不是稿子本身。

    所以：**稿子和语料必须走同一个分段函数**，比出来的数才有意义。
    """
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    paras = []
    for line in text.split("\n"):
        line = line.strip()
        if not line or BYLINE.match(line):
            continue
        # 「句号 + 空格」在抓取版正文里代表换段
        for piece in re.split(r"(?<=[。！？；])[ \u3000]+", line):
            piece = piece.strip()
            if len(piece) >= min_len:
                paras.append(piece)
    return paras


def split_article(raw: str, title: str = "") -> dict:
    """切一篇文章。

    title 可以从正文里的「# 标题」行取，也可以由调用方直接传
    （语料的标题在 JSON 的 title 字段里，正文里没有标题行——
    早先没传，导致三个标题维度的基线全是 0）。
    """
    raw = raw or ""
    lines = raw.splitlines()
    if not title:
        for line in lines:
            if line.startswith("# "):
                title = line[2:].strip()
                break
    sections = []
    body_lines = []
    current = None
    for line in lines:
        if line.startswith("## "):
            current = {"title": line[3:].strip(), "lines": []}
            sections.append(current)
            continue
        if current is not None:
            current["lines"].append(line)
        else:
            body_lines.append(line)
    for sec in sections:
        sec["text"] = clean("\n".join(sec["lines"]))
    # 正文 = 全文去掉标题行和小节标题行。
    # 注意不能只取第一个小节之前的内容——那会把大半篇文章漏掉，
    # 统计出来的密度全部失真。
    body = clean("\n".join(l for l in lines if not l.startswith("#")))
    paragraphs = paragraphize(body)
    return {"title": title, "body": body, "sections": sections, "paragraphs": paragraphs}


def metrics(art: dict) -> dict:
    """把一篇文章算成一组可比的指标。"""
    body = art["body"]
    paras = art["paragraphs"]
    chars = max(1, len(re.sub(r"\s", "", body)))
    first = body[:120]
    tail = body[-200:]
    n_para = max(1, len(paras))

    nums = len(NUM.findall(body))
    pcts = len(PERCENT.findall(body))
    money = len(MONEY.findall(body))
    years = len(YEAR.findall(body))
    cited = len(CITED.findall(body))
    reader = len(READER.findall(body))
    scene = len(SCENE.findall(body))
    pain = len(PAIN.findall(body))
    concl_para = sum(1 for p in paras if CONCL.search(p))
    action_tail = 1 if ACTION.search(tail) else 0
    nums_in_para = sum(1 for p in paras if NUM.search(p))
    cited_in_para = sum(1 for p in paras if CITED.search(p))

    # 段落长度节奏：变异系数越大越有起伏，均质段落是 AI 味重灾区
    lens = [len(re.sub(r"\s", "", p)) for p in paras] or [1]
    mean_len = statistics.mean(lens)
    cv = (statistics.pstdev(lens) / mean_len) if mean_len else 0.0

    # 开头钩子：具体信息 + 场景代入
    hook_info = len(NUM.findall(first)) + len(CITED.findall(first))
    hook_scene = len(READER.findall(first)) + len(SCENE.findall(first)) + len(PAIN.findall(first))

    title = art["title"]
    title_crowd = len(TITLE_CROWD.findall(title))
    title_tension = len(TITLE_TENSION.findall(title))
    title_num = len(TITLE_NUM.findall(title))

    return {
        "chars": chars,
        # 每百字的信息点
        "info_density": round((nums + cited) * 100.0 / chars, 2),
        "number_density": round(nums * 100.0 / chars, 2),
        "cited_density": round(cited * 100.0 / chars, 2),
        "money_count": money,
        "percent_count": pcts,
        "year_count": years,
        # 段落级：有多少段带数字 / 带出处
        "numbered_para_ratio": round(nums_in_para * 100.0 / n_para, 1),
        "cited_para_ratio": round(cited_in_para * 100.0 / n_para, 1),
        # 读者代入
        "reader_per_100": round(reader * 100.0 / chars, 2),
        "pain_per_100": round(pain * 100.0 / chars, 2),
        # 可转发
        "concl_para_ratio": round(concl_para * 100.0 / n_para, 1),
        # 节奏
        "para_cv": round(cv, 3),
        "para_count": n_para,
        # 开头
        "hook_info": hook_info,
        "hook_scene": hook_scene,
        # 结尾
        "action_tail": action_tail,
        # 标题
        "title_crowd": title_crowd,
        "title_tension": title_tension,
        "title_num": title_num,
        "title_len": len(title),
    }


# 维度定义：(键, 中文名, 权重, 越大越好?)
DIMENSIONS = [
    ("info_density", "信息增量密度", 18, True),
    ("cited_para_ratio", "带出处的段落占比", 12, True),
    ("numbered_para_ratio", "带数字的段落占比", 10, True),
    ("hook_info", "开头具体信息量", 14, True),
    ("hook_scene", "开头场景代入", 8, True),
    ("reader_per_100", "读者代入频次", 8, True),
    ("pain_per_100", "读者痛点触及", 6, True),
    ("concl_para_ratio", "可转发结论句占比", 10, True),
    ("para_cv", "段落节奏起伏", 6, True),
    ("action_tail", "结尾给出可执行动作", 8, True),
    ("title_crowd", "标题指向具体人群", 7, True),
    ("title_tension", "标题含张力词", 5, True),
    ("title_num", "标题含量级", 4, True),
]


def compare(draft: dict, baseline: list) -> dict:
    """draft 对 baseline（真实 10w+ 文章）逐维度比。"""
    dims = []
    for key, name, weight, higher_better in DIMENSIONS:
        base_values = [b.get(key, 0) for b in baseline]
        base_values = [v for v in base_values if v is not None]
        if not base_values:
            continue
        median = statistics.median(base_values)
        p75 = sorted(base_values)[max(0, int(len(base_values) * 0.75) - 1)]
        positive_rate = sum(1 for v in base_values if v > 0) / float(len(base_values))
        value = draft.get(key, 0)
        if median <= 0:
            # 语料里大多数爆款都没这个特征：它不是「全体达标项」。
            # 这时缺失只按「爆款里有多大比例具备」扣分，不是一刀切 0 分。
            if positive_rate <= 0:
                # 语料里没有一篇具备这个特征——它不是爆款的共性，
                # 不该拿来扣稿子的分，也不该列进差距项。
                ratio = 1.0 if value > 0 else 0.0
                score = 100.0
                meets = True
            else:
                ratio = 1.0 if value > 0 else 0.0
                score = 100.0 if value > 0 else 100.0 * (1 - positive_rate)
                meets = value > 0
        else:
            ratio = value / median
            if not higher_better:
                ratio = 1.0 / ratio if ratio > 0 else 1.0
            score = 100.0 if ratio >= 1.0 else max(0.0, 100.0 * ratio)
            meets = ratio >= 1.0
        dims.append({
            "key": key,
            "name": name,
            "weight": weight,
            "value": value,
            "baseline_median": median,
            "baseline_p75": p75,
            "baseline_positive_rate": round(positive_rate, 2),
            "ratio": round(ratio, 2),
            "score": round(score, 1),
            "meets_baseline": meets,
        })
    total_weight = sum(d["weight"] for d in dims) or 1
    score = sum(d["score"] * d["weight"] for d in dims) / total_weight
    gaps = [d for d in dims if not d["meets_baseline"]]
    gaps.sort(key=lambda d: (d["score"], -d["weight"]))
    return {
        "score": round(score, 1),
        "dimensions": dims,
        "gaps": gaps,
        "meets_baseline_count": sum(1 for d in dims if d["meets_baseline"]),
        "total_dimensions": len(dims),
    }


FIX_HINT = {
    "info_density": "信息点太稀：补具体数字、时间、文件条款或可核对的公开数据，少写概括句",
    "cited_para_ratio": "太多段落没有出处：给关键事实挂上来源（文件名称、机构、公开报告）",
    "numbered_para_ratio": "数字太少：把「很多」「不少」「大部分」换成具体量级和区间",
    "hook_info": "开头太软：前三行给具体对象加具体数字，不要先铺背景",
    "hook_scene": "开头没有读者：直接对读者说话，给一个他刚经历过的场景",
    "reader_per_100": "全文没有对话感：把第三人称转成对读者说话",
    "pain_per_100": "没碰到读者的痛：写清他真正怕什么、花多少、会不会踩坑",
    "concl_para_ratio": "缺少可转发的结论句：每个小节收一句能单独截图的判断",
    "para_cv": "段落节奏太均质：长短句交替，别让每段都一个长度",
    "action_tail": "结尾没有可执行动作：给一个今天就能做的清单或核查步骤",
    "title_crowd": "标题没有指向具体的人：写清是给哪类读者看的",
    "title_tension": "标题平了：加进变化、风险或反常识的判断",
    "title_num": "标题没有量级：把关键数字放进去",
}

# 尺子版本。分段规则或基线算法一改就 +1，
# supervise.py 会检查这个版本——旧尺子出的分不算数。
RULER_VERSION = 2


def render_gaps(result: dict) -> str:
    lines = []
    for gap in result.get("gaps") or []:
        lines.append("- %s（当前 %s，爆款中位 %s）：%s"
                     % (gap["name"], gap["value"], gap["baseline_median"],
                        FIX_HINT.get(gap["key"], "补足这一项")))
    return "\n".join(lines)


def corpus_rows(cdata: dict) -> list:
    """把语料里的每篇 10w+ 文章算成指标。

    标题必须一起给进去：语料的标题在 JSON 的 title 字段里，
    正文里没有标题行。早先漏传，三个标题维度的基线全是 0，
    于是「标题指向具体人群」这类判断完全失灵。
    """
    rows = []
    for item in (cdata.get("articles") or []):
        if not learning_quality.assess_source(item)["accepted"]:
            continue
        text = (item.get("text") or "").strip()
        if len(text) < 800:
            continue
        rows.append(metrics(split_article(text, title=item.get("title") or "")))
    return rows


def evaluate(article_path: Path, corpus_path: Path) -> dict:
    raw = article_path.read_text(encoding="utf-8", errors="replace")
    art = split_article(raw)
    draft = metrics(art)

    baseline = []
    cdata = {}
    try:
        cdata = json.loads(corpus_path.read_text(encoding="utf-8"))
        baseline = corpus_rows(cdata)
    except (OSError, ValueError):
        pass

    if not baseline:
        return {"ok": False, "error": "没有通过质量门槛的同赛道参照语料",
                "score": None, "draft": draft}
    if len(baseline) < 3:
        return {"ok": False,
                "error": "合格参照语料仅 %d 篇，少于最低 3 篇，尺子不可信"
                         % len(baseline),
                "score": None, "draft": draft}

    # 尺子自检：语料被当成一整段的话，所有「段落占比」的基线都会虚高到 100%，
    # 那种分是假的，宁可报错也不能拿来当尺子。
    base_paras = statistics.median([b.get("para_count") or 0 for b in baseline])
    if base_paras < 5:
        return {"ok": False,
                "error": "语料分段异常（每篇中位仅 %.1f 段），尺子不可信，"
                         "拒绝出分——请检查语料正文里的换行是否被规范化"
                         % base_paras,
                "score": None, "draft": draft}

    result = compare(draft, baseline)

    # 自校准门槛：把语料里的每篇爆款也放到这把尺子上量一遍，
    # 取它们自己的平均分当合格线。门槛不写死，跟同赛道爆款的实际水平走。
    baseline_scores = [compare(row, baseline)["score"] for row in baseline]
    baseline_mean = round(sum(baseline_scores) / len(baseline_scores), 1) if baseline_scores else None

    return {
        "ok": True,
        "score": result["score"],
        "ruler_version": RULER_VERSION,
        "baseline_count": len(baseline),
        "baseline_median_paragraphs": base_paras,
        "baseline_mean_score": baseline_mean,
        "baseline_reads": "10w+",
        "meets_baseline_count": result["meets_baseline_count"],
        "total_dimensions": result["total_dimensions"],
        "gaps": result["gaps"],
        "dimensions": result["dimensions"],
        "draft": draft,
        "gaps_text": render_gaps(result),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="用真实 10w+ 文章当标尺评测稿子")
    ap.add_argument("--article", required=True)
    ap.add_argument("--corpus", required=True)
    ap.add_argument("--json-out", default="")
    ap.add_argument("--min-score", type=float, default=None,
                    help="默认用同赛道 10w+ 文章的平均分当门槛")
    args = ap.parse_args()

    result = evaluate(Path(args.article), Path(args.corpus))
    if result.get("score") is not None:
        # 默认门槛 = 同赛道 10w+ 文章自己的平均分
        threshold = args.min_score
        if threshold is None:
            threshold = result.get("baseline_mean_score")
        result["min_score"] = threshold
        result["passed"] = threshold is None or result["score"] >= threshold
        result["status"] = "ok" if result["passed"] else "needs_edit"
    if args.json_out:
        try:
            Path(args.json_out).write_text(
                json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
    print(json.dumps({
        "ok": result.get("ok"),
        "error": result.get("error"),
        "score": result.get("score"),
        "passed": result.get("passed"),
        "min_score": result.get("min_score"),
        "baseline_mean": result.get("baseline_mean_score"),
        "baseline_count": result.get("baseline_count"),
        "meets": "%s/%s" % (result.get("meets_baseline_count"),
                            result.get("total_dimensions")),
        "gaps": [g["name"] for g in (result.get("gaps") or [])],
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
