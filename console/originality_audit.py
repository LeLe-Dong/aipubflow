#!/usr/bin/env python3
"""检查成稿是否过度复刻学习样本。

学习范文的目标是吸收编辑方法。这里用连续原文重合、样本片段覆盖率和标题相似度
做底线检查；法规、机构名等短公共表达允许少量重合。
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
from pathlib import Path

URL = re.compile(r"https?://\S+", re.I)
MD = re.compile(
    r"(^\s{0,3}#{1,6}\s*|^\s*[>*+-]\s+|^\s*\d+[.)]\s+|"
    r"\*+|`+|!\[[^\]]*\]\([^)]*\))",
    re.M)
PUNCT = re.compile(r"[\s\W_]+", re.UNICODE)
HEADING = re.compile(r"^#\s+(.+)$", re.M)

MAX_SHARED_CHARS = 80
MAX_SHARED_RATIO = 0.025
MAX_TITLE_SIMILARITY = 0.82
MIN_MATCH_SIZE = 16


def read(path: Path, limit: int = 500_000) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[:limit]
    except OSError:
        return ""


def normalize(text: str) -> str:
    text = URL.sub("", text or "")
    text = MD.sub("", text)
    return PUNCT.sub("", text.lower())


def title_of(text: str) -> str:
    match = HEADING.search(text or "")
    return match.group(1).strip() if match else ""


def samples_text(path: Path) -> tuple[str, list[dict]]:
    """解析 corpus.render_samples() 生成的样本包。"""
    raw = read(path)
    if not raw:
        return "", []
    parts = re.split(r"(?m)^## 样本\s+\d+：(.+)$", raw)
    rows = []
    # parts = [前言, 标题1, 正文1, 标题2, 正文2, ...]
    for i in range(1, len(parts), 2):
        title = parts[i].strip()
        body = parts[i + 1] if i + 1 < len(parts) else ""
        body = re.sub(r"(?m)^- 公众号：.*$", "", body)
        body = re.sub(r"(?m)^- 发布：.*$", "", body)
        rows.append({"title": title, "text": body})
    return raw, rows


def longest_match(a: str, b: str) -> tuple[int, str, int, int]:
    matcher = difflib.SequenceMatcher(None, a, b, autojunk=False)
    block = matcher.find_longest_match(0, len(a), 0, len(b))
    return block.size, a[block.a:block.a + block.size], block.a, block.b


def matching_char_ratio(article: str, source: str) -> float:
    """文章中有多少字符落在至少 MIN_MATCH_SIZE 个连续重合片段中。"""
    if not article or not source:
        return 0.0
    matcher = difflib.SequenceMatcher(None, article, source, autojunk=False)
    covered = 0
    for block in matcher.get_matching_blocks():
        if block.size >= MIN_MATCH_SIZE:
            covered += block.size
    return round(covered / max(1, len(article)), 4)


def evaluate(article_path: Path, samples_path: Path) -> dict:
    raw = read(article_path)
    article_title = title_of(raw)
    article = normalize(raw)
    _, samples = samples_text(samples_path)
    if not raw.strip():
        return {"ok": False, "status": "missing_article",
                "error": "article.md 不存在或为空"}
    if not samples:
        return {"ok": True, "status": "skipped", "score": 100,
                "reason": "没有学习样本，不做来源重合检查",
                "max_shared_chars": 0, "shared_ratio": 0.0,
                "title_similarity": 0.0, "matches": []}

    matches = []
    max_shared = 0
    max_ratio = 0.0
    max_title_sim = 0.0
    for index, sample in enumerate(samples, 1):
        source = normalize(sample["text"])
        size, snippet, at_a, _ = longest_match(article, source)
        ratio = matching_char_ratio(article, source)
        title_sim = difflib.SequenceMatcher(
            None, normalize(article_title), normalize(sample["title"]),
            autojunk=False).ratio() if article_title else 0.0
        max_shared = max(max_shared, size)
        max_ratio = max(max_ratio, ratio)
        max_title_sim = max(max_title_sim, title_sim)
        if size >= 24 or ratio > 0:
            matches.append({
                "sample": index,
                "title": sample["title"],
                "max_shared_chars": size,
                "shared_ratio": ratio,
                "title_similarity": round(title_sim, 3),
                "article_offset": at_a,
                "snippet": snippet[:160],
            })

    reasons = []
    if max_shared >= MAX_SHARED_CHARS:
        reasons.append("存在 %d 个连续字符与样本完全相同（上限 %d）"
                       % (max_shared, MAX_SHARED_CHARS))
    if max_ratio > MAX_SHARED_RATIO:
        reasons.append("样本片段覆盖正文 %.1f%%（上限 %.1f%%）"
                       % (max_ratio * 100, MAX_SHARED_RATIO * 100))
    if max_title_sim >= MAX_TITLE_SIMILARITY:
        reasons.append("标题与样本相似度 %.0f%%（上限 %.0f%%）"
                       % (max_title_sim * 100, MAX_TITLE_SIMILARITY * 100))

    score = 100.0
    score -= min(45.0, max(0, max_shared - 24) / 56.0 * 45.0)
    score -= min(45.0, max(0.0, max_ratio - 0.005) / 0.02 * 45.0)
    score -= min(25.0, max(0.0, max_title_sim - 0.60) / 0.22 * 25.0)
    score = round(max(0.0, score), 1)
    return {
        "ok": not reasons,
        "status": "ok" if not reasons else "needs_edit",
        "score": score,
        "max_shared_chars": max_shared,
        "max_shared_limit": MAX_SHARED_CHARS,
        "shared_ratio": max_ratio,
        "shared_ratio_limit": MAX_SHARED_RATIO,
        "title_similarity": round(max_title_sim, 3),
        "title_similarity_limit": MAX_TITLE_SIMILARITY,
        "reasons": reasons,
        "matches": matches[:8],
        "policy": {
            "min_match_size": MIN_MATCH_SIZE,
            "note": "允许法规和机构名等短公共表达；禁止整段照搬范文。",
        },
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="审计成稿是否过度照搬学习样本")
    ap.add_argument("--article", required=True)
    ap.add_argument("--samples", required=True)
    ap.add_argument("--json-out", default="")
    args = ap.parse_args()
    result = evaluate(Path(args.article), Path(args.samples))
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
    print(json.dumps({
        "ok": result.get("ok"),
        "status": result.get("status"),
        "score": result.get("score"),
        "max_shared_chars": result.get("max_shared_chars"),
        "shared_ratio": result.get("shared_ratio"),
        "title_similarity": result.get("title_similarity"),
        "reasons": (result.get("reasons") or
                    ([result["error"]] if result.get("error") else [])),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
