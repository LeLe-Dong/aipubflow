#!/usr/bin/env python3
"""封面与正文配图的发布前体检。

只检查可以确定的事实：文件是否存在、比例、来源、是否 AI 生图、图片数量、
小节映射和署名。图片语义是否准确仍由现有视觉模型挑选与人工复核负责。
"""
from __future__ import annotations

import argparse
import json
import re
import struct
from pathlib import Path


MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(([^) ]+)")
H1_RE = re.compile(r"^#\s+(.+?)\s*$", re.MULTILINE)


def read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def png_size(path: Path):
    try:
        raw = path.read_bytes()[:32]
        if raw[:8] != b"\x89PNG\r\n\x1a\n":
            return None
        return struct.unpack(">II", raw[16:24])
    except OSError:
        return None


def desired_image_count(article: str) -> int:
    """与 auto_images 同步：正文按长度决定 5—8 张真实图。"""
    lines = (article or "").splitlines()
    heads = [i for i, line in enumerate(lines) if line.startswith("## ")]
    valid = 0
    for pos, start in enumerate(heads):
        end = heads[pos + 1] if pos + 1 < len(heads) else len(lines)
        body = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ",
                      "\n".join(lines[start + 1:end]))
        if len(re.sub(r"\s", "", body)) >= 60:
            valid += 1
    if valid == 0:
        return 0
    chars = len(re.sub(r"\s", "", article))
    if chars <= 3000:
        return 5
    if chars <= 3800:
        return 6
    if chars <= 4600:
        return 7
    return 8


def audit(job_dir: Path) -> dict:
    job = read_json(job_dir / "job.json")
    vertical = job.get("vertical") or "pet"
    article_path = job_dir / "article.md"
    article = article_path.read_text(encoding="utf-8", errors="replace") if article_path.is_file() else ""
    title_match = H1_RE.search(article)
    article_title = title_match.group(1).strip() if title_match else ""
    image_refs = MD_IMAGE_RE.findall(article)
    cover_path = job_dir / "cover" / "cover.png"
    cover = read_json(job_dir / "cover" / "cover.json")
    image_map = read_json(job_dir / "image-map.json")
    mapped = image_map.get("images") if isinstance(image_map.get("images"), list) else []
    headings = [x[3:].strip() for x in article.splitlines() if x.startswith("## ")]

    score = 100.0
    issues, strengths = [], []

    def penalize(points: int, message: str, fix: str):
        nonlocal score
        score -= points
        issues.append({"penalty": points, "message": message, "fix": fix})

    if not cover_path.is_file():
        score -= 35
        issues.append({"penalty": 35, "message": "封面文件不存在",
                       "fix": "重新运行封面生成"})
    else:
        strengths.append("封面文件存在")
        size = png_size(cover_path)
        if size:
            width, height = size
            ratio = width / height if height else 0
            if abs(ratio - 2.35) > 0.08:
                penalize(12, "封面比例异常（%.2f:1）" % ratio,
                         "按公众号封面 2.35:1 重新裁切")
            else:
                strengths.append("封面比例适合公众号")

    if cover.get("backend") == "handraw_image":
        verdict = cover.get("selected_content_verdict") or {}
        if verdict.get("usable") is True:
            strengths.append("手绘 AI 封面主体验收通过")
        else:
            penalize(30, "手绘封面缺少有效主体验收",
                     "重新生成并确认标题对象可见")
    elif cover.get("ai_generated") is True:
        penalize(50, "封面记录为 AI 生图",
                 "必须替换为真实授权照片")
    elif cover.get("backend") in ("licensed_photo", "pixabay_photo",
                                  "user_provided"):
        strengths.append("封面标注为非 AI 生图")
    elif cover.get("backend") == "code_agent_cover":
        strengths.append("封面为 Codex 原创代码插画")
    elif cover:
        penalize(40, "封面不是真实图库照片",
                 "用授权图库照片生成封面")

    cover_text = (cover.get("cover_line") or "").strip()
    if cover_text:
        if not 4 <= len(cover_text) <= 14:
            penalize(8, "封面短句不在 4—14 字范围",
                     "缩短为手机缩略图能读完的一句钩子")
        else:
            strengths.append("封面短句长度适合手机")
        if article_title and cover_text == article_title:
            penalize(3, "封面短句直接复用完整标题",
                     "封面写一个更短、更明确的第二钩子")
    candidates = cover.get("candidates") if isinstance(cover.get("candidates"), list) else []
    if cover.get("backend") in ("pixabay_photo", "licensed_photo"):
        if len(candidates) >= 3:
            strengths.append("生成了 3 套封面候选")
        else:
            penalize(4, "封面候选不足 3 套",
                     "使用不同封面短句生成三套候选后择优")
        cover_queries = {str(x.get("query") or "").strip().lower()
                         for x in candidates if x.get("query")}
        if len(cover_queries) >= 2:
            strengths.append("封面候选使用多个摄影概念")
        verdict = cover.get("selected_content_verdict") or {}
        if verdict and verdict.get("usable") is not True:
            penalize(25, "封面整图验收未通过",
                     "重新选择画面里真正包含核心对象和动作的照片")
        elif verdict.get("usable") is True:
            strengths.append("封面整图主体验收通过")
        elif cover.get("backend") == "licensed_photo":
            penalize(10, "真实照片封面缺少整图主体验收记录",
                     "重新生成封面并对下载后的完整图片做语义验收")

    count = len(image_refs)
    target_count = desired_image_count(article)
    if count < 5:
        penalize(max(22, (5 - count) * 8),
                 "正文只有 %d 张真实图，少于最低 5 张" % count,
                 "补充真实授权且跨文章不重复的图片；禁止用 AI 图凑数")
    elif count <= 8:
        strengths.append("正文真实图片数量符合 5—8 张（%d 张）" % count)
    else:
        penalize(min(15, (count - 8) * 5),
                 "正文真实配图偏多（%d 张）" % count,
                 "删到 5—8 张，优先保留与不同小节直接对应的图片")

    if mapped:
        bad_map = []
        for item in mapped:
            heading = item.get("heading") or ""
            if heading and headings and heading not in headings:
                bad_map.append(heading)
            if not item.get("query") and not item.get("reason"):
                bad_map.append(item.get("file") or "未命名图片")
            if not item.get("source"):
                bad_map.append(item.get("file") or "未署名图片")
            query = (item.get("query") or "").lower()
            item_vertical = item.get("vertical") or vertical
            if vertical != "pet" and (
                    item_vertical == "pet"
                    or re.search(r"\b(?:pet|dog|cat|puppy|kitten|veterinary)\b", query)):
                bad_map.append((item.get("file") or "图片") + "（跨垂类）")
        if bad_map:
            penalize(min(12, len(bad_map) * 3),
                     "部分图片缺少小节映射、来源或选择依据",
                     "为每张图保留 heading/query/reason/source")
        else:
            strengths.append("正文图片均有小节和来源记录")
        queries = [(item.get("query") or "").strip().lower()
                   for item in mapped if item.get("query")]
        repeats = {q: queries.count(q) for q in set(queries)
                   if q and queries.count(q) > 1}
        if repeats:
            penalize(min(8, sum(v - 1 for v in repeats.values()) * 2),
                     "多个小节重复使用同一图片查询：%s"
                     % "、".join(repeats.keys()),
                     "让每个小节描述不同的可见对象或动作")
        sources = [item.get("source") or "" for item in mapped
                   if item.get("source")]
        if sources:
            strengths.append("图片来源：%s" % "、".join(sorted(set(sources))))
    elif count:
        penalize(8, "正文图片没有生成 image-map.json",
                 "重新运行自动配图，记录图片对应的小节与依据")

    if mapped and count < len(mapped):
        penalize(5, "image-map 记录数量多于正文实际图片",
                 "同步图片文件、正文引用和 image-map")

    return {
        "score": round(max(0, score), 1),
        "status": "ok" if score >= 80 else "needs_edit",
        "target": 80,
        "cover": {
            "exists": cover_path.is_file(),
            "backend": cover.get("backend") or "",
            "ai_generated": cover.get("ai_generated"),
            "line": cover_text,
            "source": cover.get("source") or "",
            "author": cover.get("author") or "",
        },
        "images": {
            "count": count,
            "target_count": target_count,
            "mapped": len(mapped),
            "headings": headings,
            "sources": sorted(set(item.get("source") or ""
                                  for item in mapped if item.get("source"))),
            "queries": [item.get("query") or "" for item in mapped],
        },
        "strengths": strengths,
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
    result = audit(job.parent)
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
