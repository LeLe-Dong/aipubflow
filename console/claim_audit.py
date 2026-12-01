#!/usr/bin/env python3
"""抽取正文中的数字论断和附近来源，生成发布前证据表。

它不验证来源内容是否支持结论，只回答“这条数字有没有写出处”。
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path


NUM_RE = re.compile(
    r"\d[\d,.]*\s*(?:亿|万|千|百|元|块|%|％|倍|年|月|天|小时|分钟|秒|"
    r"只|家|人|次|针|岁|公里|米|篇|款|份|成|折|分|点)")
SOURCE_RE = re.compile(
    r"(?:新华社|人民日报|央视|界面新闻|第一财经|财新|澎湃|经济观察报|"
    r"统计公报|统计数据|白皮书|指南|规范|条例|办法|年报|财报|"
    r"《[^》]{2,48}报告[^》]*》|同一份报告|这份报告|该报告|"
    r"系统综述|筛查方案|建议方案|这份方案|"
    r"(?:肺癌|结直肠癌|宫颈癌|乳腺癌)方案|"
    r"国家统计局|国家卫生健康委|卫健委|医保局|教育部|"
    r"美国预防服务工作组|乳腺癌筛查监测联盟|美国国家癌症研究所|"
    r"WHO|FDA|AAHA|AVMA|WSAVA|公开数据|公开价格|公开条款|数据库)")


def clean(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def audit(article: Path) -> dict:
    text = article.read_text(encoding="utf-8", errors="replace")
    lines = [x.strip() for x in text.splitlines()]
    paragraphs = [x for x in lines if x and not x.startswith(("#", "!["))]
    claims = []
    for index, para in enumerate(paragraphs):
        if para.startswith(("本文引用", "参考资料", "资料来源", "数据来源")):
            continue
        numbers = list(dict.fromkeys(NUM_RE.findall(para)))
        if not numbers:
            continue
        context = para
        if index + 1 < len(paragraphs) and paragraphs[index + 1].startswith(
                ("来源：", "资料来源：", "数据来源：")):
            context += " " + paragraphs[index + 1]
        source_match = SOURCE_RE.search(context)
        if not source_match and any(x in para for x in (
                "同一份", "同一篇", "前述", "这份", "该份", "这个数字",
                "它的意思", "那次调整")):
            for previous in reversed(paragraphs[max(0, index - 8):index]):
                source_match = SOURCE_RE.search(previous)
                if source_match:
                    break
        source = clean(source_match.group(0)) if source_match else ""
        illustrative = any(x in para for x in ("假设", "示意计算", "举例说明"))
        if illustrative:
            status = "illustrative"
            source = source or "示意计算"
        else:
            status = "sourced" if source else "needs_source"
        claims.append({
            "paragraph": index + 1,
            "excerpt": clean(para)[:240],
            "numbers": numbers[:8],
            "source": source,
            "status": status,
        })

    unsourced = sum(1 for x in claims if x["status"] == "needs_source")
    sourced = sum(1 for x in claims if x["status"] == "sourced")
    illustrative = sum(1 for x in claims if x["status"] == "illustrative")
    score = 100.0
    issues = []
    if claims:
        ratio = unsourced / len(claims)
        score -= min(70, ratio * 70)
        if unsourced:
            issues.append({
                "type": "unsourced_numbers",
                "message": "%d/%d 条数字论断附近没有写出处" % (unsourced, len(claims)),
                "fix": "补公开来源、改定性表达，或删掉无法核实的数字",
            })
    else:
        issues.append({
            "type": "no_number_claims",
            "message": "正文没有检测到数字论断",
            "fix": "如果主题需要数据支撑，补可核验数字；纯叙事文章可以忽略",
        })
        score -= 3

    return {
        "score": round(max(0, score), 1),
        "status": "ok" if score >= 80 else "needs_source",
        "target": 80,
        "total_claims": len(claims),
        "unsourced": unsourced,
        "sourced": sourced,
        "illustrative": illustrative,
        "claims": claims,
        "issues": issues,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--job", required=True)
    ap.add_argument("--json-out", default="")
    ap.add_argument("--min-score", type=float, default=80)
    args = ap.parse_args()
    job = Path(args.job).resolve()
    if job.is_dir():
        job = job / "job.json"
    article = job.parent / "article.md"
    if not article.is_file():
        raise SystemExit("article.md not found")
    result = audit(article)
    result["passed"] = result["score"] >= args.min_score
    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["passed"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
