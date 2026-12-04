#!/usr/bin/env python3
"""优先用真实授权图片生成公众号封面，必要时用 Gemini/MiniMax 生图补充。

构图固定为：真实照片背景 + 深色渐变 + 标题/副标题排版。
照片来自 Pixabay、Openverse、Wikimedia Commons 等；先由模型生成具体英文
搜索词，再从图库候选中选片。没有合格照片时优先调用 Gemini，再回退 MiniMax，
并把 AI 来源写入封面元数据和可见署名；最后才退回文字封面。
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps

sys.path.insert(0, str(Path(__file__).resolve().parent))
import app  # noqa: E402
import agent_runner  # noqa: E402
import image_history  # noqa: E402
from title_audit import rank_cover_lines  # noqa: E402

WIDTH, HEIGHT = 1410, 600
BOLD_FONT = "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"
REGULAR_FONT = "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"
HTML_COVER_DIR = app.ROOT / "optional-skills" / "wechat-html-cover"
HTML_SCRIPTS = HTML_COVER_DIR / "scripts"
sys.path.insert(0, str(HTML_SCRIPTS))
try:
    import build_cover_spec as cover_spec  # noqa: E402
except ImportError:
    cover_spec = None

H1_RE = re.compile(r"^#\s+(.+?)\s*$", re.MULTILINE)
MD_STRIP_RE = re.compile(r"[#*`\[\]()>]")
BAD_TAGS = {
    "ai generated", "ai-generated", "midjourney", "stable diffusion",
    "generated", "generative", "illustration", "cartoon", "clipart",
    "vector", "3d render", "3d-render", "render", "drawing", "painting",
    "digital art",
}


def read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def write_json(path: Path, value: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name("." + path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n",
                         encoding="utf-8")
    temporary.replace(path)


def plain_text(value: str) -> str:
    return MD_STRIP_RE.sub("", value or "").strip()


def semantic_tokens(value: str) -> set:
    """CJK bigrams plus short ASCII words for topic-to-cover relevance."""
    text = plain_text(value).lower()
    for source, target in (
        ("十个人", "10人"), ("十个", "10人"), ("十席", "10席"),
        ("五个人", "5人"), ("五个", "5个"), ("五席", "5席"),
        ("人头", "席位"), ("工位", "席位"), ("年费", "费用"),
        ("收费", "费用"), ("价格", "费用"),
    ):
        text = text.replace(source, target)
    tokens = set(re.findall(r"[a-z0-9]{3,}", text))
    for run in re.findall(r"[\u4e00-\u9fff]+", text):
        tokens.update(run[i:i + 2] for i in range(len(run) - 1))
    return tokens


def article_title(article: Path, fallback: str) -> str:
    try:
        text = article.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return fallback or "封面"
    found = H1_RE.search(text)
    return plain_text(found.group(1)) if found else (fallback or "封面")


def article_lead(article: Path, limit: int = 220) -> str:
    try:
        text = article.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("!["):
            continue
        line = plain_text(line)
        if len(line) >= 12:
            return line[:limit]
    return ""


def account_label(job: dict) -> str:
    account = job.get("account") or ""
    try:
        profiles = json.loads(Path(job["profiles_path"]).read_text(encoding="utf-8"))
        label = (profiles.get("profiles") or {}).get(account, {}).get("label")
        if isinstance(label, str) and label.strip():
            return label.strip()
    except Exception:
        pass
    return account or "内容工作台"


def _model_query(title: str, lead: str) -> str:
    """让文本模型给出一个具体、可搜索的英文画面，不生成图片。"""
    prompt = (
        "给这篇公众号文章选一张真实授权摄影照片做封面背景。\n"
        "标题：%s\n开头：%s\n"
        "只输出一个英文图片搜索词，4-8 个词，具体可见场景；"
        "不要解释，不要中文，不要 AI 生图。"
        % (title, lead[:200])
    )
    try:
        run = agent_runner.run(
            "operator", prompt, [], timeout=90, cwd="/root", reasoning="medium")
        if not run.get("ok"):
            return ""
        raw = (run.get("stdout") or "").strip()
        raw = re.sub(r"[\"'“”‘’`\n\r]", " ", raw)
        raw = re.sub(r"^(query|search query|搜索词)\s*[:：]\s*", "", raw,
                     flags=re.IGNORECASE)
        raw = re.sub(r"\s+", " ", raw).strip(" .。")
        if (2 <= len(raw.split()) <= 10 and len(raw) <= 90
                and not re.search(r"[\u4e00-\u9fff]", raw)):
            return raw
    except Exception:
        pass
    return ""


def _model_cover_queries(title: str, lead: str) -> list:
    """规划三种不同摄影概念，扩大封面主体选择，而不是只押一个搜索词。"""
    prompt = (
        "给公众号文章规划 3 个不同的真实摄影封面背景搜索词。\n"
        "标题：%s\n开头：%s\n"
        "每个查询必须描述画面里真实可见的主体和动作，适合横向公众号封面，"
        "左侧或底部能压标题；三个查询要分别覆盖不同主体/场景，"
        "但不得更换文章明确点出的动物或对象物种；文章讲犬就不得换成猫。"
        "不能只换形容词；不要文字海报、Logo、AI 图、虚构诊断或新闻现场。"
        "每个 4—8 个英文词。只输出 JSON：{\"queries\":[\"...\",\"...\",\"...\"]}"
        % (title, lead[:240])
    )
    try:
        run = agent_runner.run(
            "operator", prompt, [], timeout=120, cwd="/root", reasoning="medium")
        if not run.get("ok"):
            return []
        raw = run.get("stdout") or ""
        parsed = {}
        for hit in re.findall(r"\{.*\}", raw, re.S):
            try:
                candidate = json.loads(hit)
                if isinstance(candidate, dict) and isinstance(
                        candidate.get("queries"), list):
                    parsed = candidate
            except ValueError:
                continue
        queries = []
        for value in parsed.get("queries") or []:
            query = app.clean_image_query(value)
            if query and query.lower() not in {x.lower() for x in queries}:
                queries.append(query)
        return queries[:3]
    except Exception:
        return []


def cover_query(title: str, lead: str, article: Path, vertical: str = "pet") -> str:
    q = _model_query(title, lead)
    if q:
        return q
    text = title + " " + lead
    q = app.suggest_image_query(title, app.article_headings(article),
                                vertical=vertical)
    generic = {
        "pet care", "education learning", "local city business",
        "healthcare medical", "consumer retail", "technology office",
        "shanghai daily life storefront", "business daily life",
    }
    if q and q not in generic:
        return q
    if vertical == "pet" and any(
            k in text for k in ("宠物", "猫", "狗", "犬", "兽医", "驱虫", "绝育")):
        return q or ""
    return ""


def cover_queries(title: str, lead: str, article: Path,
                  vertical: str = "pet") -> list:
    queries = _model_cover_queries(title, lead)
    if len(queries) < 3:
        fallback = cover_query(title, lead, article, vertical=vertical)
        if fallback:
            queries.append(fallback)
    out = []
    for query in queries:
        query = app.clean_image_query(query)
        if query and query.lower() not in {x.lower() for x in out}:
            out.append(query)
    return out[:3]


def _good_photo_items(items: list, query: str) -> list:
    good = []
    for it in items:
        if it.get("auto_use") is False or it.get("requires_permission"):
            continue
        tags = (it.get("tags") or "").lower()
        if any(bad in tags for bad in BAD_TAGS):
            continue
        w, h = int(it.get("width") or 0), int(it.get("height") or 0)
        if not it.get("full") or w < 1200 or h <= 0 or w / h < 1.2:
            continue
        good.append(it)
    ranked = app.rank_images(good, query)
    return [dict(it, _cover_query=query) for it in ranked]


def gather_cover_photos(queries: list, cn_query: str = "",
                        history=None, run_id: str = "") -> tuple[list, list, list]:
    """多个视觉概念并发搜索，按查询轮询合并，防止单个词垄断封面。"""
    buckets, errors, tried = [], [], set()
    if not queries:
        return [], [], []

    def run(query):
        result = app.image_search(query, "", 16, cn_query=cn_query or query,
                                  include_social=False)
        return query, result

    with ThreadPoolExecutor(max_workers=min(3, len(queries))) as pool:
        outputs = list(pool.map(run, queries))
    for query, result in outputs:
        tried.update(result.get("tried") or [])
        if result.get("items"):
            good = _good_photo_items(result.get("items") or [], query)
            if history is not None:
                good = [item for item in good
                        if not history.seen_candidate(item, exclude_run_id=run_id)]
            buckets.append(good[:5])
        elif result.get("error"):
            errors.append("%s: %s" % (query, result["error"]))
    merged, seen = [], set()
    for index in range(max((len(bucket) for bucket in buckets), default=0)):
        for bucket in buckets:
            if index >= len(bucket):
                continue
            item = bucket[index]
            key = item.get("id") or item.get("full")
            if not key or key in seen:
                continue
            seen.add(key)
            merged.append(item)
    return merged[:8], errors[:5], sorted(tried)


def choose_photo(good: list, query: str, title: str, lead: str):
    """从聚合候选中选一张，并把模型选中的照片排到首位。"""
    if not good:
        return None, {}, []
    section = {"topic": title, "heading": title, "body": lead[:260], "query": query}
    info = app.vision_pick(section, good[:6], max_candidates=6)
    if info.get("pick"):
        index = int(info["pick"]) - 1
        if 0 <= index < len(good[:6]):
            selected = good[index]
            ordered = [selected] + [x for x in good if x is not selected]
            return selected, info, ordered
    # 缩略图选择失败不等于照片不合格；先取标签排序首位，后面仍要过整图验收。
    selected = good[0]
    ordered = [selected] + good[1:]
    return selected, {**info, "fallback": "tag_rank"}, ordered


def _font(path: str, size: int):
    return ImageFont.truetype(path, size, index=2)  # Noto Sans CJK SC


def _wrap(draw: ImageDraw.ImageDraw, text: str, font, max_width: int,
          max_lines: int = 2) -> list:
    out, current = [], ""
    for char in text:
        trial = current + char
        if draw.textlength(trial, font=font) <= max_width or not current:
            current = trial
        else:
            out.append(current)
            current = char
            if len(out) >= max_lines:
                break
    if current and len(out) < max_lines:
        out.append(current)
    if out and len(out) == max_lines and len("".join(out)) < len(text):
        last = out[-1]
        while last and draw.textlength(last + "…", font=font) > max_width:
            last = last[:-1]
        out[-1] = last.rstrip("，。；; ") + "…"
    return out


def title_lines(title: str, draw: ImageDraw.ImageDraw) -> list:
    """优先在中文标点处断行，避免把“要紧”这类词拆到两行。"""
    candidates = []
    for index, char in enumerate(title):
        if char not in "，。！？：；":
            continue
        left, right = title[:index + 1].strip(), title[index + 1:].strip()
        if left and right and len(left) <= 18 and len(right) <= 18:
            candidates.append((abs(len(left) - len(right)), [left, right]))
    if candidates:
        return min(candidates, key=lambda item: item[0])[1]
    try:
        return cover_spec.split_title(title)
    except Exception:
        return _wrap(draw, title, _font(BOLD_FONT, 70), 880, 3)


def compose_photo(source: Image.Image, dest: Path, title: str, lead: str,
                  kicker: str, credit: str, variant: int = 0):
    source = ImageOps.exif_transpose(source).convert("RGB")
    centering = ((0.50, 0.45), (0.62, 0.50), (0.38, 0.50))[
        max(0, variant) % 3]
    canvas = ImageOps.fit(source, (WIDTH, HEIGHT), method=Image.LANCZOS,
                          centering=centering).convert("RGBA")

    # 左侧深色渐变保证白字可读，底部渐变托住副标题和署名。
    horizontal = Image.new("L", (WIDTH, HEIGHT), 0)
    hd = ImageDraw.Draw(horizontal)
    for x in range(WIDTH):
        if variant == 2:
            alpha = max(0, int(225 * (x / (WIDTH * 0.45))))
        else:
            alpha = max(0, int(232 * (1 - x / (WIDTH * 0.9))))
        hd.line([(x, 0), (x, HEIGHT)], fill=alpha)
    bottom = Image.new("L", (WIDTH, HEIGHT), 0)
    bd = ImageDraw.Draw(bottom)
    for y in range(HEIGHT):
        ratio = max(0.0, (y - HEIGHT * 0.42) / (HEIGHT * 0.58))
        bd.line([(0, y), (WIDTH, y)], fill=int(175 * ratio ** 1.5))
    overlay = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    overlay.putalpha(ImageChops.lighter(horizontal, bottom))
    canvas = Image.alpha_composite(canvas, overlay)
    draw = ImageDraw.Draw(canvas)

    lines = title_lines(title, draw)
    max_units = max(
        ((cover_spec.render_cover.text_units(line) if cover_spec else len(line))
         for line in lines),
        default=8)
    title_size = max(54, min(82 if len(lines) <= 2 else 68,
                             int(900 / max(1, max_units * 1.12))))
    title_font = _font(BOLD_FONT, title_size)
    kicker_font = _font(REGULAR_FONT, 22)
    lead_font = _font(REGULAR_FONT, 22)
    credit_font = _font(REGULAR_FONT, 14)

    text_x = WIDTH - 72 if variant == 2 else 72
    text_anchor = "ra" if variant == 2 else "la"
    draw.text((text_x, 70), kicker[:28], font=kicker_font,
              fill=(255, 255, 255, 225))
    line_end = WIDTH - 152 if variant == 2 else 152
    draw.line((text_x, 118, line_end, 118), fill=(255, 255, 255, 220), width=3)

    y = 154 if variant != 1 else 305
    for line in lines:
        draw.text((text_x, y), line, font=title_font, fill=(255, 255, 255, 255),
                  anchor=text_anchor,
                  stroke_width=2, stroke_fill=(0, 0, 0, 120))
        y += int(title_size * 1.22)

    lead_lines = _wrap(draw, lead, lead_font, 880, 2)
    sy = min(HEIGHT - 112, y + 18)
    for line in lead_lines:
        draw.text((text_x, sy), line, font=lead_font, anchor=text_anchor,
                  fill=(255, 255, 255, 220),
                  stroke_width=1, stroke_fill=(0, 0, 0, 90))
        sy += 32

    if credit:
        draw.text((WIDTH - 72, HEIGHT - 30), credit, font=credit_font,
                  fill=(255, 255, 255, 185), anchor="ra")
    dest.parent.mkdir(parents=True, exist_ok=True)
    temporary = dest.with_name("." + dest.name + ".tmp")
    canvas.convert("RGB").save(temporary, "PNG", optimize=True)
    temporary.replace(dest)


def handraw_title_lines(draw: ImageDraw.ImageDraw, title: str, font,
                        max_width: int = 630) -> list:
    """按语义断行，避免把“2000元”拆成“2000 / 元”。"""
    text = re.sub(r"\s+", "", title or "")
    if not text:
        return ["封面"]
    if draw.textlength(text, font=font) <= max_width:
        return [text]
    units = ("元", "万", "亿", "%", "％", "年", "天", "月", "日",
             "次", "倍", "只", "家", "人", "篇", "款")
    strong_left = ("与", "和", "跟", "或", "及", "不等于", "意味着",
                   "而不是", "不是", "：", "，", "。")
    strong_right = ("≠", "=", "每次", "一次", "单次", "全年", "每年",
                    "却", "但", "而是", "先从", "先看")
    best = None
    for index in range(1, len(text)):
        left, right = text[:index], text[index:]
        left_width = draw.textlength(left, font=font)
        right_width = draw.textlength(right, font=font)
        if left_width > max_width or right_width > max_width:
            continue
        score = -abs(left_width - right_width) / 20
        if left.endswith(strong_left):
            score += 42
        if right.startswith(strong_right):
            score += 42
        if right.startswith(units) or right.startswith(("于", "个")):
            score -= 120
        if text[index - 1].isdigit() and right[:1] in units:
            score -= 80
        candidate = (score, -index, [left, right])
        if best is None or candidate[:2] > best[:2]:
            best = candidate
    if best and best[0] > -50:
        return best[2]
    return _wrap(draw, text, font, max_width, 3)


def compose_handraw_cover(source: Image.Image, dest: Path, title: str,
                          lead: str, kicker: str,
                          credit_text: str = "AI手绘"):
    canvas = ImageOps.fit(
        ImageOps.exif_transpose(source).convert("RGB"),
        (WIDTH, HEIGHT), method=Image.LANCZOS,
        centering=(0.68, 0.5)).convert("RGBA")
    overlay = Image.new("RGBA", (WIDTH, HEIGHT), (255, 255, 255, 0))
    draw = ImageDraw.Draw(overlay)
    draw.rectangle((0, 0, 770, HEIGHT), fill=(252, 249, 241, 255))
    draw.rectangle((0, 0, 14, HEIGHT), fill=(238, 151, 61, 255))
    draw.line((770, 0, 770, HEIGHT), fill=(38, 41, 44, 40), width=2)
    title_font = _font(BOLD_FONT, 72 if len(title) <= 14 else 66)
    kicker_font = _font(REGULAR_FONT, 22)
    lead_font = _font(REGULAR_FONT, 22)
    credit_font = _font(REGULAR_FONT, 17)
    draw.rounded_rectangle((82, 64, 116, 98), radius=17,
                           fill=(31, 34, 37, 255))
    draw.ellipse((93, 75, 105, 87), fill=(250, 196, 71, 255))
    draw.text((130, 65), kicker[:28], font=kicker_font,
              fill=(60, 65, 70, 255))
    draw.line((82, 120, 694, 120), fill=(40, 44, 49, 65), width=2)
    y = 154
    lines = handraw_title_lines(draw, title, title_font, 630)
    highlight = len(lines) - 1
    for index, line in enumerate(lines):
        width = int(draw.textlength(line, font=title_font))
        if index == highlight:
            draw.rounded_rectangle(
                (80, y + 4, min(716, 98 + width), y + 77),
                radius=7, fill=(249, 207, 92, 235))
        draw.text((88, y), line, font=title_font, fill=(25, 28, 31, 255))
        y += 82
    y += 18
    for line in _wrap(draw, lead, lead_font, 620, 2):
        draw.text((88, y), line, font=lead_font, fill=(70, 75, 81, 255))
        y += 36
    draw.text((WIDTH - 34, HEIGHT - 20), credit_text,
              font=credit_font, fill=(140, 140, 140, 210), anchor="ra")
    final = Image.alpha_composite(canvas, overlay)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name("." + dest.name + ".tmp")
    final.convert("RGB").save(tmp, "PNG", optimize=True)
    tmp.replace(dest)


def record_stage(job_json: Path, backend: str, detail: str):
    try:
        subprocess.run(
            [app.PYTHON, str(app.PIPELINE / "pipeline_job.py"), "stage",
             "--job", str(job_json), "--name", "cover", "--status", "completed",
             "--detail", "backend=%s;%s" % (backend, detail)],
            capture_output=True, text=True, timeout=30)
    except Exception:
        pass


def fallback_cover(job_json: Path, cover_dir: Path):
    """无合适照片时生成无 AI 的文字封面。"""
    try:
        proc = subprocess.run(
            [app.PYTHON, str(app.PIPELINE / "gen_cover_image.py"),
             "--job", str(job_json), "--skip-generate", "--record-stage"],
            capture_output=True, text=True, timeout=180)
        lines = [line for line in (proc.stdout or "").splitlines() if line.strip()]
        result = {}
        for line in reversed(lines):
            try:
                result = json.loads(line)
                break
            except ValueError:
                continue
        if (cover_dir / "cover.png").is_file():
            meta = {
                "backend": result.get("backend") or "html_render",
                "ai_generated": False,
                "source": "HTML/Pillow",
                "title": result.get("title") or "",
                "note": "没有找到合适的真实照片，使用非 AI 文字封面",
            }
            write_json(cover_dir / "cover.json", meta)
            return meta
        return {"status": "error", "error": (proc.stderr or proc.stdout or "")[-200:]}
    except Exception as e:
        return {"status": "error", "error": str(e)[:160]}


def best_body_visual(job_dir: Path, title: str, topic: str,
                     lead: str) -> dict:
    """Pick the inline illustration most semantically tied to the article."""
    candidates = []
    for rel in ("image-map.json", "code-illustration-plan.json",
                "imgs/code-illustration-plan.json"):
        value = read_json(job_dir / rel) or {}
        candidates.extend(value.get("images") or [])
    target = semantic_tokens(title + " " + topic + " " + lead)
    ranked = []
    seen = set()
    for index, item in enumerate(candidates):
        if not isinstance(item, dict):
            continue
        rel = str(item.get("file") or "")
        if rel in seen or not rel.startswith("imgs/"):
            continue
        path = (job_dir / rel).resolve()
        if not path.is_file():
            continue
        try:
            with Image.open(path) as image:
                width, height = image.size
        except Exception:
            continue
        if width < 900 or height < 600:
            continue
        detail = " ".join([
            str(item.get("heading") or ""),
            str(item.get("source_quote") or ""),
            str(item.get("visual_subject") or ""),
            str(item.get("why_relevant") or ""),
        ])
        detail_tokens = semantic_tokens(detail)
        overlap = len(target & detail_tokens)
        if "席位" in target and "席位" in detail_tokens:
            overlap += 3
        if "席位" in target and (
                "不等于" in detail or "付费席位" in detail):
            overlap += 6
        if "费用" in target and "费用" in detail_tokens:
            overlap += 1
        # Prefer earlier, thesis-bearing illustrations when relevance is close;
        # a later detail image must materially outrank them to become the cover.
        ranked.append((overlap - index * 0.75, overlap, -index, item, path))
        seen.add(rel)
    if not ranked:
        return {}
    _score, overlap, _negative_index, item, path = max(
        ranked, key=lambda x: x[:3])
    if overlap < 2:
        return {}
    return dict(item, _path=path, _overlap=overlap)


def cover_from_body_illustration(job_json: Path, job_dir: Path,
                                 title: str, topic: str, lead: str,
                                 kicker: str, cover_candidates: list) -> dict:
    """Compose the cover from a validated, article-specific inline visual."""
    visual = best_body_visual(job_dir, title, topic, lead)
    if not visual:
        return {"status": "skipped", "reason": "没有可关联的正文插画"}
    cover_dir = job_dir / "cover"
    cover_dir.mkdir(parents=True, exist_ok=True)
    selected = cover_candidates[0]
    try:
        with Image.open(visual["_path"]) as source:
            source.load()
            compose_handraw_cover(
                source, cover_dir / "cover.png", selected["text"], lead, kicker,
                credit_text="原创插画")
    except Exception as exc:
        return {"status": "error", "error": str(exc)[:160]}
    meta = {
        "backend": "code_agent_cover",
        "ai_generated": False,
        "illustration_generated": True,
        "source": "Codex 正文原创插画",
        "author": "Codex",
        "license": "original-code-rendered",
        "file": str(Path(visual["file"])),
        "title": title,
        "cover_line": selected["text"] if selected["text"] != title else "",
        "related_heading": visual.get("heading") or "",
        "source_quote": visual.get("source_quote") or "",
        "visual_subject": visual.get("visual_subject") or "",
        "why_relevant": visual.get("why_relevant") or "",
        "relevance_overlap": visual.get("_overlap"),
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    write_json(cover_dir / "cover.json", meta)
    record_stage(job_json, "code_agent_cover",
                 "fallback=linked-inline;overlap=%s" %
                 visual.get("_overlap"))
    return {"status": "completed", **meta,
            "cover": str(cover_dir / "cover.png")}


def adopt_codex_cover(job_dir: Path, article: Path, history,
                      run_id: str) -> tuple[Path | None, dict]:
    """Validate a Codex cover background and its article mapping."""
    cover_dir = job_dir / "cover"
    manifest = read_json(cover_dir / "code-agent-cover.json") or {}
    rel = str(manifest.get("file") or "")
    if rel != "cover/code-agent-bg.png":
        return None, {"error": "Codex 封面清单文件路径不正确"}
    path = (job_dir / rel).resolve()
    if cover_dir.resolve() not in path.parents or not path.is_file():
        return None, {"error": "Codex 封面背景不存在"}
    article_text = article.read_text(encoding="utf-8", errors="replace")
    quote = re.sub(r"\s+", "", str(manifest.get("source_quote") or ""))
    if len(quote) < 6 or quote not in re.sub(r"\s+", "", article_text):
        return None, {"error": "Codex 封面没有绑定逐字原文"}
    if len(str(manifest.get("visual_subject") or "").strip()) < 3:
        return None, {"error": "Codex 封面缺少画面主体"}
    if len(str(manifest.get("why_relevant") or "").strip()) < 8:
        return None, {"error": "Codex 封面缺少内容相关性说明"}
    headings = app.article_headings(article)
    heading = str(manifest.get("heading") or "").strip()
    if headings and heading not in headings:
        return None, {"error": "Codex 封面没有绑定有效正文小节"}
    related = " ".join([
        heading, quote, str(manifest.get("visual_subject") or ""),
        str(manifest.get("why_relevant") or ""),
    ])
    if len(
        semantic_tokens(related)
        & semantic_tokens(article.read_text(encoding="utf-8", errors="replace"))
    ) < 2:
        return None, {"error": "Codex 封面与文章主题关联不足"}
    try:
        blob = path.read_bytes()
        with Image.open(path) as image:
            image.verify()
        with Image.open(path) as image:
            width, height = image.size
    except Exception:
        return None, {"error": "Codex 封面不是有效图片"}
    ratio = width / height if height else 0
    if width < 1600 or height < 640 or abs(ratio - 2.35) > 0.08:
        return None, {"error": "Codex 封面尺寸或比例不合格"}
    duplicate, fingerprint = history.seen_blob(
        blob, exclude_run_id=run_id)
    if duplicate:
        return None, {"error": "Codex 封面与历史文章图片重复"}
    return path, {
        "manifest": manifest,
        "fingerprint": fingerprint,
        "size": [width, height],
    }


def codex_cover_generate(job_json: Path, job_dir: Path, article: Path,
                         job: dict, title: str, lead: str,
                         cover_candidates: list, kicker: str,
                         visual: dict, history, run_id: str) -> dict:
    cover_dir = job_dir / "cover"
    cover_dir.mkdir(parents=True, exist_ok=True)
    scene = []
    if visual.get("metaphor"):
        scene.append("核心视觉隐喻：" + str(visual["metaphor"])[:140])
    if visual.get("action"):
        scene.append("主体动作：" + str(visual["action"])[:140])
    if visual.get("objects"):
        scene.append("可见物件：" + "、".join(
            str(x)[:24] for x in visual["objects"][:4]))
    if visual.get("tension"):
        scene.append("视觉冲突：" + str(visual["tension"])[:140])
    if not scene:
        scene.append("把标题转化为一个具体动作、一个结果和一个可见冲突。")
    linked = best_body_visual(
        job_dir, title, str(job.get("topic") or ""), lead)
    linked_rule = ""
    if linked:
        linked_rule = (
            "\n正文已有一张相关性更高的插画，封面必须延续同一个核心视觉关系："
            "小节=%s；原文=%s；主体动作=%s；相关性=%s。"
            % (linked.get("heading") or "",
               str(linked.get("source_quote") or "")[:140],
               str(linked.get("visual_subject") or "")[:160],
               str(linked.get("why_relevant") or "")[:160])
        )
    policy = job.get("image_policy") if isinstance(job.get("image_policy"), dict) else {}
    visual_style = str(policy.get("illustration_style") or "anime").lower()
    style_rule = {
        "pixel": (
            "使用 bb-video 的正统 16 位像素规则：低分辨率逻辑网格、有限色板、"
            "硬边精灵和最近邻放大。主体用上海商场、超市货架、账单、优惠券、"
            "交通闸机或公共场馆，不照搬现有游戏角色与标志性资产。"
        ),
        "editorial": (
            "使用克制的编辑概念场景，有明确人物动作或实物环境，不能像 PPT。"
        ),
        "manga": "使用黑白漫画墨线、网点、分镜和明确动作，不能像 PPT。",
        "diagram": "使用 baoyu-diagram 或 anatomy，准确表达主题对象和关系。",
    }.get(visual_style, (
        "默认二次元动漫编辑插画：原创角色、cel shading、硬边阴影、绘景、"
        "明确近中远景和镜头关系，不能像 PPT、卡片、流程图模板。"
    ))
    prompt = f"""为微信公众号文章制作一张原创高质量封面插画背景。

文章：{article}
标题：{title}
封面短句：{cover_candidates[0]['text']}
开头：{lead[:240]}
账号：{kicker}

输出：
1. `cover/code-agent-bg.png`，尺寸必须是 1880×800，画幅 2.35:1。
2. `cover/code-agent-cover.json`：
{{"file":"cover/code-agent-bg.png","heading":"逐字小节标题","source_quote":"正文逐字短句",
"visual_subject":"画面实际出现的核心主体和动作",
"why_relevant":"画面如何对应这篇正文","style":"anime|manga|editorial|diagram|pixel"}}

画面要求：
- 必须使用当前角色工作区的本地代码绘图 skill，不得调用任何生图模型。
- 本次视觉风格：{style_rule}
- 只保留一个大主体、一个动作、一个结果或冲突；主体放右侧，
  左侧约 55% 保留低信息留白，供平台叠加中文标题。
- 背景中不得出现任何文字、字母、数字、Logo、水印、文件正文或屏幕文字。
- 不得编造新闻现场、医疗证据、机构名、具体人物经历或正文没有的数字。
- 完成后打开 PNG 自查：比例、清晰度、中文留白、主体动作和文章内容是否一致。

{chr(10).join(scene)}
{linked_rule}
"""
    run = agent_runner.run(
        "illustrator", prompt,
        ["wechat-code-illustrator", "painted-anime-film", "bb-video",
         "baoyu-diagram", "anatomy", "javascript-animation"],
        timeout=900, cwd="/root", reasoning="medium")
    if not run.get("ok"):
        return {"status": "error",
                "error": (run.get("error") or "Codex 封面插画生成失败")[:300]}
    background, info = adopt_codex_cover(job_dir, article, history, run_id)
    if background is None:
        return {"status": "error",
                "error": info.get("error") or "Codex 封面校验失败"}
    image = Image.open(background)
    image.load()
    rendered = []
    for index, candidate in enumerate(cover_candidates[:3], 1):
        path = cover_dir / ("candidate-%d.png" % index)
        compose_handraw_cover(
            image, path, candidate["text"], lead, kicker,
            credit_text="原创插画")
        rendered.append({
            "index": index,
            "line": candidate["text"],
            "score": candidate.get("score"),
            "path": "cover/candidate-%d.png" % index,
        })
    selected = rendered[0] if rendered else None
    if not selected:
        return {"status": "error", "error": "Codex 封面候选生成失败"}
    shutil.copy2(cover_dir / Path(selected["path"]).name,
                 cover_dir / "cover.png")
    fp = info["fingerprint"]
    history.remember(
        fp, {"id": "codex-cover:" + fp["sha256"],
             "source": "Codex 原创插画"},
        job, "cover/code-agent-bg.png",
        kind="cover_background")
    history.save()
    meta = {
        "backend": "code_agent_cover",
        "ai_generated": False,
        "illustration_generated": True,
        "source": "Codex 原创插画",
        "author": "Codex",
        "license": "original-code-rendered",
        "link": "",
        "file": "cover/code-agent-bg.png",
        "title": title,
        "cover_line": selected["line"] if selected["line"] != title else "",
        "cover_score": selected.get("score"),
        "candidates": rendered,
        "selected_candidate": selected["index"],
        "visual_subject": info["manifest"].get("visual_subject") or "",
        "why_relevant": info["manifest"].get("why_relevant") or "",
        "source_quote": info["manifest"].get("source_quote") or "",
        "background_size": info["size"],
        "background_sha256": fp.get("sha256"),
        "background_dhash": fp.get("dhash"),
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    write_json(cover_dir / "cover.json", meta)
    record_stage(job_json, "code_agent_cover",
                 "style=codex-cover;count=%d" % len(rendered))
    return {"status": "completed", **meta,
            "cover": str(cover_dir / "cover.png")}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--job", required=True)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    job_json = Path(args.job).resolve()
    if job_json.is_dir():
        job_json = job_json / "job.json"
    job_dir = job_json.parent
    article = job_dir / "article.md"
    cover_dir = job_dir / "cover"
    cover = cover_dir / "cover.png"
    meta_path = cover_dir / "cover.json"
    if not article.is_file():
        print(json.dumps({"status": "skipped", "reason": "article.md 还不存在"},
                         ensure_ascii=False))
        return 0

    job = read_json(job_json) or {}
    stage_backend = str((((job.get("stages") or {}).get("cover") or {})
                         .get("details") or {}).get("backend") or "").split(";")[0]
    old_meta = read_json(meta_path) or {}
    if cover.is_file() and not args.force:
        old_backend = str(old_meta.get("backend") or stage_backend)
        if agent_runner.DEEPSEEK_ONLY and old_backend != "code_agent_cover":
            backup = cover_dir / ("previous-%d.png" % int(time.time()))
            shutil.move(str(cover), str(backup))
        elif old_backend in ("licensed_photo", "pixabay_photo",
                             "minimax_image", "gemini_image", "handraw_image",
                             "code_agent_cover", "user_provided"):
            print(json.dumps({"status": "skipped", "reason": "已有封面",
                              "backend": old_backend},
                             ensure_ascii=False))
            return 0
        elif not old_backend:
            print(json.dumps({"status": "skipped", "reason": "已有封面",
                              "backend": "user_provided"}, ensure_ascii=False))
            return 0
        else:
            # 旧的 AI/文字封面可以替换，但先留一份备份，避免误删。
            backup = cover_dir / ("previous-%d.png" % int(time.time()))
            shutil.move(str(cover), str(backup))
    elif cover.is_file() and args.force:
        backup = cover_dir / ("previous-%d.png" % int(time.time()))
        shutil.move(str(cover), str(backup))

    run_id = str(job.get("run_id") or "")
    history = image_history.ImageHistory().acquire()
    title = article_title(article, job.get("topic") or "封面")
    lead = article_lead(article)
    kicker = account_label(job)
    growth = read_json(job_dir / "growth.json") or {}
    takeaway = re.sub(r"\s+", " ", str(growth.get("takeaway") or "")).strip()
    if len(takeaway) >= 12:
        lead = takeaway[:72]
    lines = [str(x or "").strip() for x in growth.get("cover_lines") or []]
    visual = growth.get("cover_visual") if isinstance(
        growth.get("cover_visual"), dict) else {}
    lines = [x for x in dict.fromkeys(lines) if 4 <= len(x) <= 14]
    if title not in lines:
        lines.append(title)
    cover_candidates = rank_cover_lines(lines[:4], title)
    if not cover_candidates:
        cover_candidates = [{"text": title, "score": 0, "issues": []}]
    cover_line = cover_candidates[0]["text"] if cover_candidates[0]["text"] != title else ""
    cover_title = cover_line or title
    if cover_title == title and len(cover_title) > 14:
        topic = str(job.get("topic") or "").strip()
        if 4 <= len(topic) <= 14:
            cover_title = topic
    vertical = job.get("vertical") or "pet"
    if agent_runner.DEEPSEEK_ONLY:
        topic = str(job.get("topic") or "")
        linked = cover_from_body_illustration(
            job_json, job_dir, title, topic, lead, kicker, cover_candidates)
        if linked.get("status") == "completed":
            history.close()
            print(json.dumps(linked, ensure_ascii=False))
            return 0
        try:
            result = codex_cover_generate(
                job_json, job_dir, article, job, title, lead,
                cover_candidates, kicker, visual, history, run_id)
        except KeyboardInterrupt:
            result = {
                "status": "error",
                "error": "封面插画生成被中断，改用正文主题插画",
            }
        if result.get("status") != "completed":
            result = cover_from_body_illustration(
                job_json, job_dir, title, topic, lead, kicker,
                cover_candidates)
        history.close()
        print(json.dumps(result, ensure_ascii=False))
        return 0
    mode = str(((job.get("image_policy") or {}).get("illustration_mode"))
               or "handraw").lower()
    if mode == "handraw":
        prompt = (
            "为公众号文章制作一张无字手绘封面背景。"
            "暖白底，略抖动粗黑线，扁平小色块，简洁编辑漫画，少量柿子橙、"
            "鼠尾草绿、浅蓝和黄色。视觉锚点是奶油色橘白猫，圆脸、短尾巴、"
            "浅蓝项圈；主人只画手、手臂或背影。"
            "主体放右侧，左侧约55%保留纯净留白，供后期准确排中文。"
            "主题：" + title[:100] + "。开头：" + lead[:180] + "。"
            "不要任何文字、字母、数字、Logo、水印、纸张纹理、复杂背景或伪造新闻现场。"
            "画幅2.35:1，适合公众号封面。"
        )
        scene_bits = []
        if visual.get("metaphor"):
            scene_bits.append("核心视觉隐喻：" + str(visual["metaphor"])[:120])
        if visual.get("action"):
            scene_bits.append("主体动作：" + str(visual["action"])[:120])
        if visual.get("objects"):
            scene_bits.append("可见物件：" + "、".join(
                str(x)[:24] for x in visual["objects"][:4]))
        if visual.get("tension"):
            scene_bits.append("视觉冲突：" + str(visual["tension"])[:120])
        if not scene_bits:
            scene_bits.append(
                "把封面短句「%s」转化成一个具体动作，不要只画猫坐在桌边。"
                % cover_title)
        prompt += (
            "\n这是编辑主视觉，不是正文信息图。只保留一个大主体、一个动作和一个"
            "能一眼读懂的结果或冲突；使用近景、夸张比例、明确前后景和边缘裁切，"
            "让猫承担推动结果的核心动作。不要平均铺满桌面、文件、计算器和手，"
            "不要画泛化的“猫看资料”场景。\n"
            + "\n".join(scene_bits)
        )
        prompt += (
            "\n硬性动作要求：橘白猫必须用爪子按住、掀开、推开、挡住或拉走关键物件，"
            "直接推动画面结果；不能只是坐着、看着或陪伴。主人最多露出一只手辅助，"
            "不能抢走动作中心。"
            "\n所有单据、屏幕和标牌一律用空白线条、色块或图标表示。"
            "场景描述中出现的数字、英文缩写和引号内容只用于表达关系，"
            "绝不能画成可读文字。"
        )
        generated = app.ai_image_generate(prompt, aspect_ratio="21:9",
                                          timeout=300, prefer_h3=True,
                                          enhance_prompt=False)
        if generated.get("ok"):
            verdict = app.image_content_verdict(
                generated["image"],
                "公众号手绘封面。标题：" + title + "。开头：" + lead[:160] +
                "。允许清晰手绘编辑插图，必须体现标题核心对象。",
                allow_illustration=True)
            duplicate, fingerprint = history.seen_blob(
                generated["image"], exclude_run_id=run_id)
            if verdict.get("usable") is True and not duplicate:
                cover_dir.mkdir(parents=True, exist_ok=True)
                source_path = cover_dir / "source-handraw.jpg"
                image = Image.open(BytesIO(generated["image"]))
                image.load()
                image.convert("RGB").save(source_path, "JPEG", quality=92)
                compose_handraw_cover(image, cover, cover_title, lead, kicker)
                history.remember(
                    fingerprint,
                    {"id": "handraw-cover:" + fingerprint["sha256"],
                     "source": "AI 手绘"},
                    job, "cover/source-handraw.jpg",
                    kind="cover_background")
                history.save()
                history.close()
                meta = {
                    "backend": "handraw_image",
                    "ai_generated": True,
                    "source": "MiniMax %s" % (generated.get("model") or "image"),
                    "author": generated.get("provider") or "AI",
                    "license": "AI-generated",
                    "link": "",
                    "file": "cover/source-handraw.jpg",
                    "title": title,
                    "cover_line": cover_title,
                    "selected_content_verdict": verdict,
                    "credit": "AI 手绘",
                    "created_at": datetime.now().astimezone().isoformat(
                        timespec="seconds"),
                }
                write_json(meta_path, meta)
                record_stage(job_json, "handraw_image",
                             "style=wechat-handraw;ai_generated=true")
                print(json.dumps({"status": "completed", **meta,
                                  "cover": str(cover)}, ensure_ascii=False))
                return 0
    queries = cover_queries(title, lead, article, vertical=vertical)
    pool, search_errors, tried_sources = gather_cover_photos(
        queries, cn_query=title, history=history, run_id=run_id)
    pick, vision_info, ordered = choose_photo(
        pool, queries[0] if queries else "", title, lead)
    query = (pick or {}).get("_cover_query") or (queries[0] if queries else "")
    photo_error = ""
    if search_errors:
        photo_error = "；".join(search_errors)[:300]

    if pick:
        try:
            verified = []
            for item in ordered[:4]:
                item_query = item.get("_cover_query") or query
                try:
                    blob = app.img_get(item.get("full") or "", {}, timeout=45)
                    if len(blob) < 20000:
                        raise RuntimeError("图库图片文件太小")
                    image = Image.open(BytesIO(blob))
                    image.load()
                    verdict = app.image_content_verdict(
                        blob,
                        "公众号封面。标题：%s。开头：%s。摄影查询：%s。"
                        "必须能看见查询所写的核心对象或动作；没有核心对象、"
                        "主体不符或只有无关剪影时必须判为不可用。"
                        % (title, lead[:180], item_query))
                    if verdict.get("usable") is not True:
                        photo_error += "；%s：%s" % (
                            item_query, verdict.get("reason") or "整图验收不通过")
                        continue
                    duplicate, fp = history.seen_blob(
                        blob, exclude_run_id=run_id)
                    if duplicate:
                        photo_error += "；%s：历史文章已使用过同一张图片" % item_query
                        continue
                    verified.append((item, image, blob, verdict, item_query))
                    if len(verified) >= 3:
                        break
                except Exception as item_error:
                    photo_error += "；%s：%s" % (item_query, str(item_error)[:100])
            if not verified:
                raise RuntimeError(photo_error or "没有通过整图验收的封面照片")
            pick, image, blob, selected_verdict, query = verified[0]
            source_path = cover_dir / "source.jpg"
            cover_dir.mkdir(parents=True, exist_ok=True)
            image.convert("RGB").save(source_path, "JPEG", quality=92)
            selected_fp = image_history.fingerprint(source_path.read_bytes())
            history.remember(selected_fp, pick, job, "cover/source.jpg",
                             kind="cover_background")
            history.save()
            source_name = pick.get("source") or "真实图库"
            credit = "图：%s · %s" % (pick.get("author") or source_name, source_name)
            cover_dir.mkdir(parents=True, exist_ok=True)
            rendered = []
            for i, (photo, photo_image, _photo_blob, verdict, photo_query) in enumerate(
                    verified, 1):
                candidate = cover_candidates[min(i - 1, len(cover_candidates) - 1)]
                candidate_path = cover_dir / ("candidate-%d.png" % i)
                photo_credit = "图：%s · %s" % (
                    photo.get("author") or photo.get("source") or "真实图库",
                    photo.get("source") or "真实图库")
                compose_photo(photo_image, candidate_path, candidate["text"], lead,
                              kicker, photo_credit, variant=i - 1)
                rendered.append({
                    "index": i,
                    "line": candidate["text"],
                    "score": candidate.get("score"),
                    "path": "cover/candidate-%d.png" % i,
                    "query": photo_query,
                    "source": photo.get("source") or "",
                    "author": photo.get("author") or "",
                    "content_verdict": verdict,
                })
            selected = rendered[0] if rendered else None
            if not selected:
                raise RuntimeError("没有生成封面候选")
            shutil.copy2(cover_dir / Path(selected["path"]).name, cover)
            cover_line = selected["line"] if selected["line"] != title else ""
            meta = {
                "backend": "licensed_photo",
                "ai_generated": False,
                "source": source_name,
                "author": pick.get("author") or "",
                "license": pick.get("license") or "公开授权",
                "link": pick.get("link") or "",
                "file": "cover/source.jpg",
                "query": query,
                "queries": queries,
                "sources_tried": tried_sources,
                "search_errors": search_errors,
                "title": title,
                "cover_line": cover_line,
                "cover_score": selected.get("score"),
                "candidates": rendered,
                "selected_candidate": selected.get("index"),
                "credit": credit,
                "vision_reason": vision_info.get("reason") or "",
                "visible_subject": vision_info.get("visible_subject") or "",
                "selected_content_verdict": selected_verdict,
                "photo_count": len(verified),
                "background_sha256": selected_fp.get("sha256"),
                "background_dhash": selected_fp.get("dhash"),
                "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            }
            write_json(meta_path, meta)
            record_stage(job_json, "licensed_photo",
                         "source=%s;author=%s;query=%s;cover_line=%s" % (
                             source_name, pick.get("author") or "", query, cover_line))
            print(json.dumps({"status": "completed", **meta,
                              "cover": str(cover)}, ensure_ascii=False))
            history.close()
            return 0
        except Exception as e:
            photo_error = str(e)[:160]

    generated = app.ai_image_generate(
        "为公众号文章《%s》制作封面背景，主题：%s。"
        "编辑式视觉，低饱和、克制、具体、有纸张或摄影材质感；"
        "不要文字、数字、Logo、边框，不伪造新闻现场或具体人物经历。"
        % (title[:100], lead[:260]),
        aspect_ratio="21:9", timeout=150)
    if generated.get("ok"):
        try:
            duplicate, generated_fp = history.seen_blob(
                generated["image"], exclude_run_id=run_id)
            if duplicate:
                raise RuntimeError("AI 封面与历史文章重复")
            image = Image.open(BytesIO(generated["image"]))
            image.load()
            ai_verdict = app.image_content_verdict(
                generated["image"],
                "公众号 AI 封面。标题：%s。开头：%s。"
                "必须看见标题所指的核心对象或动作；纯氛围背景、无核心对象、"
                "伪造新闻现场则不合格。" % (title, lead[:220]),
                allow_illustration=True)
            if ai_verdict.get("usable") is not True:
                raise RuntimeError("Gemini/MiniMax 封面主体验收未通过：%s"
                                   % (ai_verdict.get("reason") or
                                      ai_verdict.get("kind") or "主体不符"))
            cover_dir.mkdir(parents=True, exist_ok=True)
            source_path = cover_dir / "source-ai.jpg"
            image.convert("RGB").save(source_path, "JPEG", quality=92)
            history.remember(generated_fp, {
                "id": "ai-cover:" + generated_fp["sha256"],
                "source": "%s %s" % (ai_provider, ai_model),
            }, job, "cover/source-ai.jpg", kind="cover_background")
            history.save()
            ai_provider = generated.get("provider") or "ai"
            ai_model = generated.get("model") or "image"
            credit = generated.get("credit") or (
                "AI 生成 · %s %s" % (ai_provider, ai_model))
            rendered = []
            for i, candidate in enumerate(cover_candidates[:3], 1):
                candidate_path = cover_dir / ("candidate-%d.png" % i)
                compose_photo(image, candidate_path, candidate["text"], lead,
                              kicker, credit, variant=i - 1)
                rendered.append({
                    "index": i,
                    "line": candidate["text"],
                    "score": candidate.get("score"),
                    "path": "cover/candidate-%d.png" % i,
                })
            selected = rendered[0]
            shutil.copy2(cover_dir / Path(selected["path"]).name, cover)
            cover_line = selected["line"] if selected["line"] != title else ""
            meta = {
                "backend": "%s_image" % ai_provider,
                "ai_generated": True,
                "source": "%s %s" % (ai_provider, ai_model),
                "author": ai_provider,
                "ai_provider": ai_provider,
                "ai_model": ai_model,
                "license": "AI-generated",
                "link": "",
                "file": "cover/source-ai.jpg",
                "query": query,
                "queries": queries,
                "sources_tried": tried_sources,
                "title": title,
                "cover_line": cover_line,
                "cover_score": selected.get("score"),
                "candidates": rendered,
                "selected_candidate": selected.get("index"),
                "credit": credit,
                "selected_content_verdict": ai_verdict,
                "background_sha256": generated_fp.get("sha256"),
                "background_dhash": generated_fp.get("dhash"),
                "photo_error": photo_error,
                "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            }
            write_json(meta_path, meta)
            record_stage(job_json, "%s_image" % ai_provider,
                         "provider=%s;model=%s;ai_generated=true;cover_line=%s"
                         % (ai_provider, ai_model, cover_line))
            print(json.dumps({"status": "completed", **meta,
                              "cover": str(cover)}, ensure_ascii=False))
            history.close()
            return 0
        except Exception as e:
            photo_error = (photo_error + "；生图封面失败：" + str(e)[:120]).strip("；")

    fallback = fallback_cover(job_json, cover_dir)
    history.close()
    if fallback.get("backend"):
        print(json.dumps({"status": "completed", "backend": fallback["backend"],
                          "ai_generated": False, "reason": "没有使用合适的图库照片",
                          "photo_error": photo_error,
                          "cover": str(cover)}, ensure_ascii=False))
        return 0
    print(json.dumps({"status": "error",
                      "error": fallback.get("error") or "封面生成失败",
                      "generation_error": photo_error[-500:]},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
