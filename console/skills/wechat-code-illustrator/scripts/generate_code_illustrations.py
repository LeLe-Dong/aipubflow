#!/usr/bin/env python3
"""Generate 5-8 editorial article illustrations without image models."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

CONSOLE = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(CONSOLE))

import agent_runner  # noqa: E402
import app  # noqa: E402
import image_history  # noqa: E402

W, H = 1080, 810
INK = "#252A31"
MUTED = "#6B7280"
PAPER = "#FBF7EF"
PANEL = "#F2EBDD"
ACCENTS = [
    ("#D95D39", "#F4B59F"),
    ("#3E7C78", "#A8D7CE"),
    ("#3D6FB4", "#AFC9EE"),
    ("#B7791F", "#E8C77B"),
]
FONT_CANDIDATES = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/Library/Fonts/Arial Unicode.ttf",
)
METRIC_RE = re.compile(
    r"\d+(?:\.\d+)?\s*(?:%|％|元|万元|亿元|万|亿|倍|只|家|人|岁|天|小时|分钟|"
    r"公斤|千克|克|毫升|毫克|次|个月)")


def read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def clean(text: str) -> str:
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text or "")
    text = re.sub(r"[*_`#>]", "", text)
    return re.sub(r"\s+", " ", text).strip()


def semantic_tokens(value: str) -> set:
    """Local relevance gate: CJK bigrams plus short ASCII words."""
    text = clean(value).lower()
    tokens = set(re.findall(r"[a-z0-9]{3,}", text))
    for run in re.findall(r"[\u4e00-\u9fff]+", text):
        tokens.update(run[i:i + 2] for i in range(len(run) - 1))
    return tokens


def sentences(text: str) -> list:
    out = []
    for value in re.split(r"(?<=[。！？；])", clean(text)):
        value = value.strip("。！？； ")
        if (10 <= len(value) <= 120
                and not re.match(r"^(图|来源|授权|AI生成|原文对应)[：:]", value)
                and "AI生成示意图" not in value
                and "Pixabay" not in value
                and value not in out):
            out.append(value)
    return out


def font(size: int, bold: bool = False):
    candidates = list(reversed(FONT_CANDIDATES)) if bold else list(FONT_CANDIDATES)
    for value in candidates:
        if not Path(value).is_file():
            continue
        for index in (2, 1, 0):
            try:
                return ImageFont.truetype(value, size=size, index=index)
            except Exception:
                continue
    return ImageFont.load_default()


def wrap_text(draw, text: str, fnt, width: int, max_lines: int = 3) -> list:
    text = clean(text)
    if not text:
        return []
    lines, current = [], ""
    for char in text:
        trial = current + char
        if draw.textlength(trial, font=fnt) <= width or not current:
            current = trial
            continue
        lines.append(current.rstrip())
        current = char.lstrip()
        if len(lines) >= max_lines:
            break
    if current and len(lines) < max_lines:
        lines.append(current.rstrip())
    if len(lines) == max_lines and sum(len(x) for x in lines) < len(text):
        lines[-1] = lines[-1][:-1] + "…"
    return lines


def draw_text(draw, xy, text, fnt, fill, width, max_lines, spacing=8):
    lines = wrap_text(draw, text, fnt, width, max_lines)
    x, y = xy
    for line in lines:
        draw.text((x, y), line, font=fnt, fill=fill)
        y += int(fnt.size * 1.42) + spacing
    return y


def arrow(draw, start, end, color, width=4):
    draw.line((start, end), fill=color, width=width)
    x1, y1 = start
    x2, y2 = end
    if abs(x2 - x1) >= abs(y2 - y1):
        direction = 1 if x2 >= x1 else -1
        draw.polygon([(x2, y2), (x2 - 14 * direction, y2 - 7),
                      (x2 - 14 * direction, y2 + 7)], fill=color)


def choose_kind(heading: str, body: str, index: int) -> str:
    text = heading + " " + body
    if METRIC_RE.search(text) and index % 3 == 0:
        return "number"
    if re.search(r"对比|区别|差异|前后|一边|另一", text):
        return "comparison"
    if re.search(r"步骤|流程|先|然后|最后|申请|办理|检查", text):
        return "process"
    if re.search(r"清单|核对|必须|不得|条件", text):
        return "checklist"
    if re.search(r"时间|周期|阶段|第一年|之后|此前", text):
        return "timeline"
    if re.search(r"成本|价格|投入|收益|代价|平衡", text):
        return "balance"
    if re.search(r"机制|结构|分层|上游|下游", text):
        return "layers"
    return ("summary", "process", "checklist", "comparison")[index % 4]


def make_plan(article: Path, job: dict, target: int) -> list:
    sections = app.article_sections(article)
    slots = app.distribute_image_slots(sections, target)
    if not slots:
        return []
    plan = []
    for index, section in enumerate(slots, 1):
        body = clean(section.get("body") or "")
        parts = sentences(body)
        if not parts:
            parts = [clean(section.get("heading") or "本节内容")]
        offset = max(0, int(section.get("slot") or 1) - 1)
        quote = parts[min(len(parts) - 1, (index + offset) % len(parts))]
        numbered = next((x for x in parts if METRIC_RE.search(x)), "")
        kind = choose_kind(section.get("heading") or "", body, index)
        if kind == "number" and numbered:
            quote = numbered
        bullets = []
        rotated = parts[offset:] + parts[:offset]
        for item in rotated:
            short = item[:46]
            if short not in bullets:
                bullets.append(short)
            if len(bullets) == 3:
                break
        metric_match = METRIC_RE.search(quote)
        plan.append({
            "index": index,
            "heading": section.get("heading") or "",
            "kind": kind,
            "source_quote": quote,
            "headline": ((metric_match.group(0) if metric_match else "")
                         or section.get("heading") or job.get("topic") or "核心判断"),
            "bullets": bullets,
        })
    return plan


def remove_inline_images(article: Path) -> None:
    """Replace prior inline images so AI/legacy assets cannot leak into code mode."""
    text = article.read_text(encoding="utf-8", errors="replace")
    text = re.sub(
        rf"\n?{re.escape(app.IMAGE_SOURCES_BEGIN)}.*?{re.escape(app.IMAGE_SOURCES_END)}\n?",
        "\n", text, flags=re.S)
    lines = []
    skip_caption = False
    for line in text.splitlines():
        if re.match(r"^!\[[^\]]*\]\([^)]*\)\s*$", line.strip()):
            skip_caption = True
            continue
        if skip_caption and line.strip().startswith("图："):
            skip_caption = False
            continue
        skip_caption = False
        lines.append(line)
    article.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")


def _draw_diagram_frame(index: int, item: dict, job: dict, destination: Path):
    accent, soft = ACCENTS[(index - 1) % len(ACCENTS)]
    image = Image.new("RGB", (W, H), PAPER)
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((42, 38, W - 42, H - 38), radius=28,
                           outline="#DDD3C3", width=2)
    draw.ellipse((W - 250, -85, W + 55, 220), fill=soft)
    draw.rounded_rectangle((72, 72, 180, 118), radius=18, fill=accent)
    draw.text((91, 79), f"{index:02d}", font=font(24, True), fill="white")
    title_size = 42 if len(item["heading"]) < 20 else 34
    y = draw_text(draw, (72, 138), item["heading"],
                  font(title_size, True), INK, W - 150, 2)
    draw.line((72, y + 18, W - 72, y + 18), fill="#D8CEBE", width=2)
    kind = item["kind"]
    bullets = item.get("bullets") or [item.get("source_quote") or ""]
    top = max(270, y + 65)

    if kind == "number":
        number = item["headline"]
        draw.text((78, top + 30), number[:18], font=font(116, True), fill=accent)
        draw_text(draw, (82, top + 190), item["source_quote"],
                  font(30), INK, W - 180, 3)
        draw.rounded_rectangle((82, top + 330, W - 160, top + 352),
                               radius=11, fill=soft)
    elif kind == "comparison":
        mid = W // 2
        for left, label, text in ((72, "先看表面", bullets[0]),
                                  (mid + 28, "再看关键", bullets[-1])):
            right = mid - 30 if left < mid else W - 72
            draw.rounded_rectangle((left, top, right, top + 300), radius=24,
                                   fill="white", outline=soft, width=3)
            draw.text((left + 28, top + 26), label,
                      font=font(25, True), fill=accent)
            draw_text(draw, (left + 28, top + 82), text,
                      font(28), INK, right - left - 56, 4)
        draw.ellipse((mid - 28, top + 125, mid + 28, top + 181), fill=accent)
        draw.text((mid - 10, top + 140), "VS", font=font(18, True), fill="white")
    elif kind == "checklist":
        for row, text in enumerate(bullets):
            yy = top + row * 104
            draw.rounded_rectangle((76, yy, W - 76, yy + 82), radius=18,
                                   fill="white", outline="#DED4C5", width=2)
            draw.rounded_rectangle((100, yy + 23, 136, yy + 59), radius=9,
                                   outline=accent, width=4)
            draw.line((108, yy + 43, 120, yy + 54), fill=accent, width=5)
            draw.line((120, yy + 54, 134, yy + 31), fill=accent, width=5)
            draw_text(draw, (160, yy + 20), text, font(27), INK, W - 260, 2)
    elif kind == "timeline":
        line_y = top + 150
        draw.line((110, line_y, W - 110, line_y), fill=accent, width=7)
        for n, text in enumerate(bullets[:3]):
            x = 150 + n * ((W - 300) // 2)
            draw.ellipse((x - 22, line_y - 22, x + 22, line_y + 22),
                         fill=PAPER, outline=accent, width=7)
            draw.text((x - 8, line_y - 14), str(n + 1),
                      font=font(18, True), fill=accent)
            draw_text(draw, (x - 105, line_y + 52), text,
                      font(25), INK, 210, 3)
    elif kind == "balance":
        cx = W // 2
        draw.line((cx, top + 45, cx, top + 300), fill=INK, width=8)
        draw.line((cx - 250, top + 105, cx + 250, top + 105), fill=INK, width=8)
        draw.rounded_rectangle((cx - 270, top + 300, cx + 270, top + 326),
                               radius=12, fill=accent)
        for dx, text in ((-170, bullets[0]), (170, bullets[-1])):
            draw.line((cx + dx, top + 105, cx + dx, top + 185), fill=accent, width=4)
            draw.rounded_rectangle((cx + dx - 90, top + 185, cx + dx + 90, top + 270),
                                   radius=20, fill="white", outline=soft, width=3)
            draw_text(draw, (cx + dx - 72, top + 204), text,
                      font(22), INK, 144, 2)
    elif kind == "layers":
        for row, text in enumerate(bullets[:3]):
            x1 = 120 - row * 20
            y1 = top + 30 + row * 92
            draw.rounded_rectangle((x1, y1, W - x1, y1 + 72), radius=20,
                                   fill="white" if row % 2 == 0 else soft,
                                   outline=accent, width=2)
            draw_text(draw, (x1 + 34, y1 + 17), text,
                      font(25, True), INK, W - 2 * x1 - 68, 1)
    elif kind == "process":
        gap = 34
        box_w = (W - 144 - gap * 2) // 3
        for row, text in enumerate(bullets[:3]):
            x1 = 72 + row * (box_w + gap)
            draw.rounded_rectangle((x1, top + 30, x1 + box_w, top + 272),
                                   radius=22, fill="white", outline=soft, width=3)
            draw.ellipse((x1 + 22, top + 52, x1 + 70, top + 100), fill=accent)
            draw.text((x1 + 37, top + 61), str(row + 1),
                      font=font(20, True), fill="white")
            draw_text(draw, (x1 + 22, top + 122), text,
                      font(25), INK, box_w - 44, 3)
            if row < 2:
                arrow(draw, (x1 + box_w + 6, top + 150),
                      (x1 + box_w + gap - 8, top + 150), accent, 4)
    else:
        draw.rounded_rectangle((94, top + 25, W - 94, top + 305), radius=34,
                               fill="white", outline=soft, width=4)
        draw_text(draw, (132, top + 70), bullets[0],
                  font(35, True), INK, W - 264, 4)
        for row, text in enumerate(bullets[1:3]):
            yy = top + 340 + row * 64
            draw.ellipse((100, yy + 8, 118, yy + 26), fill=accent)
            draw_text(draw, (138, yy), text, font(24), MUTED, W - 240, 1)

    caption = item.get("source_quote") or ""
    draw.rounded_rectangle((72, H - 145, W - 72, H - 70), radius=18,
                           fill=PANEL)
    draw.text((96, H - 126), "原文对应", font=font(18, True), fill=accent)
    draw_text(draw, (96, H - 100), caption, font(22), INK, W - 230, 2)
    draw.text((W - 225, H - 58), "代码绘制 · 非 AI 生图",
              font=font(17), fill=MUTED)
    destination.parent.mkdir(parents=True, exist_ok=True)
    image.save(destination, "PNG", optimize=True)


def _anime_character(draw, cx: int, base: int, accent: str, pose: str):
    ink = "#222631"
    skin, skin_shadow = "#F6D8C8", "#E8B8AA"
    hair, hair_hi = "#263040", "#43536D"
    coat, coat_shadow = "#EEF3F7", "#CBD8E5"
    line = 6

    draw.ellipse((cx - 120, base - 18, cx + 128, base + 24), fill="#DED5C7")
    draw.rounded_rectangle((cx - 62, base - 254, cx + 62, base - 86),
                           radius=42, fill=coat, outline=ink, width=line)
    draw.polygon([(cx - 58, base - 240), (cx - 10, base - 220),
                  (cx - 24, base - 92), (cx - 61, base - 90)],
                 fill=coat_shadow)
    draw.rounded_rectangle((cx - 48, base - 98, cx - 5, base - 10),
                           radius=20, fill="#303645", outline=ink, width=5)
    draw.rounded_rectangle((cx + 7, base - 98, cx + 50, base - 10),
                           radius=20, fill="#303645", outline=ink, width=5)

    if pose == "point":
        draw.line((cx + 48, base - 214, cx + 130, base - 295),
                  fill=ink, width=22)
        draw.ellipse((cx + 114, base - 312, cx + 152, base - 274),
                     fill=skin, outline=ink, width=4)
        draw.line((cx - 48, base - 208, cx - 95, base - 145),
                  fill=ink, width=20)
    elif pose == "think":
        draw.line((cx + 45, base - 210, cx + 92, base - 160),
                  fill=ink, width=20)
        draw.line((cx - 45, base - 210, cx - 20, base - 305),
                  fill=ink, width=20)
        draw.ellipse((cx - 38, base - 326, cx + 2, base - 286),
                     fill=skin, outline=ink, width=4)
    else:
        draw.line((cx + 47, base - 212, cx + 130, base - 180),
                  fill=ink, width=20)
        draw.line((cx - 47, base - 212, cx - 130, base - 180),
                  fill=ink, width=20)
        draw.ellipse((cx + 116, base - 190, cx + 150, base - 156),
                     fill=skin, outline=ink, width=4)
        draw.ellipse((cx - 150, base - 190, cx - 116, base - 156),
                     fill=skin, outline=ink, width=4)

    draw.rounded_rectangle((cx - 24, base - 285, cx + 24, base - 252),
                           radius=12, fill=skin, outline=ink, width=4)
    draw.ellipse((cx - 73, base - 402, cx + 73, base - 256),
                 fill=skin, outline=ink, width=line)
    draw.polygon([(cx - 72, base - 340), (cx - 61, base - 414),
                  (cx - 10, base - 435), (cx + 42, base - 423),
                  (cx + 72, base - 380), (cx + 63, base - 344),
                  (cx + 29, base - 370), (cx + 3, base - 341),
                  (cx - 23, base - 373), (cx - 50, base - 335)],
                 fill=hair, outline=ink)
    draw.polygon([(cx - 54, base - 392), (cx - 18, base - 414),
                  (cx + 23, base - 412), (cx - 4, base - 388)],
                 fill=hair_hi)
    draw.polygon([(cx - 62, base - 324), (cx - 20, base - 335),
                  (cx - 8, base - 286), (cx - 53, base - 286)],
                 fill=hair)

    for dx in (-31, 31):
        draw.ellipse((cx + dx - 21, base - 343, cx + dx + 21, base - 303),
                     fill="white", outline=ink, width=3)
        draw.ellipse((cx + dx - 10, base - 337, cx + dx + 12, base - 307),
                     fill=accent)
        draw.ellipse((cx + dx - 5, base - 333, cx + dx + 2, base - 326),
                     fill="white")
    draw.line((cx - 10, base - 280, cx + 14, base - 279),
              fill=ink, width=4)
    draw.ellipse((cx - 53, base - 290, cx - 36, base - 280),
                 fill="#F0A7A7")
    draw.ellipse((cx + 36, base - 290, cx + 53, base - 280),
                 fill="#F0A7A7")


def _anime_pet(draw, x: int, y: int, accent: str):
    ink = "#222631"
    draw.ellipse((x - 52, y - 48, x + 52, y + 38), fill="#FFF6E8",
                 outline=ink, width=5)
    draw.polygon([(x - 43, y - 32), (x - 35, y - 82), (x - 7, y - 54)],
                 fill="#FFF6E8", outline=ink)
    draw.polygon([(x + 43, y - 32), (x + 35, y - 82), (x + 7, y - 54)],
                 fill="#FFF6E8", outline=ink)
    draw.arc((x + 38, y - 12, x + 110, y + 54), 260, 90,
             fill=ink, width=8)
    for dx in (-18, 18):
        draw.ellipse((x + dx - 7, y - 18, x + dx + 7, y - 4),
                     fill=accent)
    draw.polygon([(x - 5, y + 4), (x + 5, y + 4), (x, y + 12)],
                 fill="#E58E86")


def draw_frame(index: int, item: dict, job: dict, destination: Path):
    """Draw an original anime-inspired scene with local primitives and text."""
    accent, soft = ACCENTS[(index - 1) % len(ACCENTS)]
    image = Image.new("RGB", (W, H), PAPER)
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, W, H), fill="#FFF9EF")
    draw.polygon([(0, 0), (520, 0), (355, H), (0, H)], fill=soft)
    draw.polygon([(690, 0), (W, 0), (W, H), (540, H)],
                 fill="#EEF2F8" if index % 2 else "#F3EEE4")
    visual_words = {
        "process": "流程", "comparison": "对比", "checklist": "核对",
        "number": "关键数字", "timeline": "时间线", "balance": "成本",
        "layers": "结构", "summary": "判断",
    }
    draw.text((645, 190), visual_words.get(item["kind"], "判断"),
              font=font(92, True), fill="#E8E0D4")
    for n in range(7):
        y = 150 + n * 78
        draw.line((590, y, 720, y - 44), fill=soft, width=4)
    for x in range(40, W, 34):
        for y in range(36, H, 34):
            if (x + y) % 68 == 0:
                draw.ellipse((x, y, x + 2, y + 2), fill="#D9D0C2")

    draw.rounded_rectangle((64, 54, 174, 100), radius=18, fill=accent)
    draw.text((83, 61), f"SCENE {index:02d}", font=font(20, True),
              fill="white")
    draw_text(draw, (220, 55), item["heading"], font(36, True),
              INK, W - 300, 2)

    bubble_points = [(78, 172), (648, 160), (668, 424), (610, 448),
                     (632, 482), (558, 448), (82, 458), (64, 410)]
    draw.polygon(bubble_points, fill="white", outline=INK)
    draw.line(bubble_points + [bubble_points[0]], fill=INK, width=4, joint="curve")
    draw.text((100, 190), "这一节，真正要看清的是", font=font(20, True),
              fill=accent)
    scene_text = clean(item["source_quote"])
    if len(scene_text) > 74:
        scene_text = scene_text[:72].rstrip("，。；： ") + "…"
    draw_text(draw, (100, 232), scene_text, font(28),
              INK, 520, 4)

    for i, text in enumerate((item.get("bullets") or [])[:3]):
        y = 505 + i * 74
        draw.rounded_rectangle((70, y, 640, y + 58), radius=22,
                               fill="#FFFFFF", outline=soft, width=3)
        draw.ellipse((92, y + 14, 120, y + 42), fill=accent)
        draw.text((101, y + 17), str(i + 1), font=font(16, True),
                  fill="white")
        draw_text(draw, (139, y + 12), text, font(22), INK, 470, 1)

    pose = "think" if item["kind"] in ("number", "summary") else (
        "point" if item["kind"] in ("process", "timeline") else "balance")
    scale = 0.88 if index % 3 == 0 else 0.96
    layer = Image.new("RGBA", (520, 720), (0, 0, 0, 0))
    layer_draw = ImageDraw.Draw(layer)
    _anime_character(layer_draw, 255, 676, accent, pose)
    _anime_pet(layer_draw, 425, 676, accent)
    layer = layer.resize((int(520 * scale), int(720 * scale)),
                         Image.LANCZOS)
    image.paste(layer, (570, 55), layer)
    for n in range(4):
        y = 180 + n * 92
        draw.line((1040, y, 1100, y - 34), fill=accent, width=4)

    draw.line((70, 742, W - 70, 742), fill=INK, width=3)
    draw.text((72, 756), "原创角色 · 本地代码绘制 · 非 AI 生图",
              font=font(18), fill=MUTED)
    draw.text((W - 250, 756), "二次元编辑插画 / 2D",
              font=font(18, True), fill=accent)
    destination.parent.mkdir(parents=True, exist_ok=True)
    policy = job.get("image_policy") if isinstance(job.get("image_policy"), dict) else {}
    visual_style = str(policy.get("illustration_style") or "").lower()
    if visual_style == "manga" or str(policy.get("illustration_mode") or "") == "code_manga":
        gray = ImageOps.grayscale(image)
        gray = ImageOps.autocontrast(gray)
        gray = gray.point(
            lambda value: 0 if value < 155 else (255 if value > 225 else 112)
        ).convert("RGB")
        dots = Image.new("RGB", (W, H), "white")
        d = ImageDraw.Draw(dots)
        for x in range(0, W, 12):
            for y in range(0, H, 12):
                value = gray.getpixel((x, y))[0]
                if value < 210:
                    radius = 1 if value > 120 else 2
                    d.ellipse((x, y, x + radius * 2, y + radius * 2),
                              fill="#4A4A4A")
        image = Image.blend(gray, dots, 0.08)
    image.save(destination, "PNG", optimize=True)


def adopt_agent_manifest(job_dir: Path, article: Path,
                         target: int) -> tuple[bool, list]:
    """Validate and normalize a Codex illustrator's manifest."""
    manifest_paths = (
        job_dir / "code-illustration-plan.json",
        job_dir / "imgs" / "code-illustration-plan.json",
    )
    manifest = {}
    manifest_path = manifest_paths[0]
    for candidate in manifest_paths:
        value = read_json(candidate)
        if value:
            manifest = value
            manifest_path = candidate
            break
    entries = manifest.get("images") or []
    valid = []
    seen_files, seen_quotes, seen_hashes = set(), set(), set()
    heading_list = app.article_headings(article)
    headings = set(heading_list)
    first_heading = heading_list[0] if heading_list else ""
    article_title = ""
    article_text = article.read_text(encoding="utf-8", errors="replace")
    article_plain = re.sub(r"\s+", "", article_text)
    for line in article_text.splitlines():
        if line.startswith("# "):
            article_title = line[2:].strip()
            break
    for item in entries:
        if not isinstance(item, dict):
            continue
        rel = str(item.get("file") or "")
        if not rel.startswith("imgs/") or (job_dir / rel).suffix.lower() != ".png":
            continue
        heading = str(item.get("heading") or "").strip()
        if heading not in headings and heading == article_title and first_heading:
            item["heading"] = first_heading
            heading = first_heading
        if not (job_dir / rel).is_file() or heading not in headings:
            continue
        quote = re.sub(r"\s+", "", str(item.get("source_quote") or ""))
        if len(quote) < 6 or quote not in article_plain:
            continue
        visual_subject = str(item.get("visual_subject") or "").strip()
        why_relevant = str(item.get("why_relevant") or "").strip()
        if len(visual_subject) < 3 or len(why_relevant) < 8:
            continue
        if not (semantic_tokens(visual_subject + " " + why_relevant)
                & semantic_tokens(heading + " " + quote)):
            continue
        if rel in seen_files or quote in seen_quotes:
            continue
        path = job_dir / rel
        try:
            blob = path.read_bytes()
            with Image.open(path) as image:
                image.verify()
            with Image.open(path) as image:
                width, height = image.size
        except Exception:
            continue
        if width < 900 or height < 600:
            continue
        digest = hashlib.sha256(blob).hexdigest()
        if digest in seen_hashes:
            continue
        seen_files.add(rel)
        seen_quotes.add(quote)
        seen_hashes.add(digest)
        valid.append(item)
    if 5 <= len(valid) <= 8:
        manifest["images"] = valid
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
        return True, valid
    return False, []


def agent_generate(job_path: Path, job_dir: Path, article: Path,
                   target: int, visual_style: str) -> bool:
    target = max(5, min(8, target))
    style_rule = {
        "anime": (
            "使用 painted-anime-film 的原创角色、cel shading、绘景和镜头规则；"
            "画面是完整的二次元叙事场景，不是幻灯片。"
        ),
        "manga": (
            "使用 bb-video 的 manga 规则：黑白墨水、网点、分镜、速度线、"
            "表情与动作，不要做成 PPT。"
        ),
        "editorial": (
            "使用编辑插画/概念场景，允许 baoyu-diagram 或 anatomy 的信息结构，"
            "但必须有具体人物动作或实物场景。"
        ),
        "diagram": "使用 baoyu-diagram 或 anatomy，优先准确表达流程和结构。",
        "pixel": (
            "使用 bb-video 的 pixel 规则：真正的低分辨率网格、有限色板、"
            "硬边像素精灵和整格运动。主体优先商店货架、账单、优惠券、计算器、"
            "交通闸机和公共场馆，不使用任何现有游戏的角色或标志性元素。"
        ),
    }.get(visual_style, "使用原创二次元动漫场景。")
    prompt = f"""为微信公众号文章生成 {target} 张本地代码绘制的正文插图。

文章：{article}
输出目录：{job_dir / 'imgs'}
视觉风格：{style_rule}

必须使用当前角色工作区的本地绘图/动画 skill，不得调用 imagegen、Gemini、
MiniMax 或其他图片生成模型。优先使用 baoyu-diagram；技术机制可用 anatomy；
人物或情绪场景优先用 painted-anime-film 的原创角色、cel shading 和绘景规则；
漫画分镜可用 bb-video 的 manga 规则；需要动态图时使用 diagram-animation、
whiteboard-animation、javascript-animation 或 animate。文章正文最终要使用 PNG。
不要把所有图做成方框卡片；每张至少有一个角色动作、具象场景或明确的视觉叙事。
像素模式使用 bb-video 的 pixel 风格：480×270 逻辑网格、12—20 色、最近邻放大，
禁止柔边、渐变光晕和伪像素滤镜。{target} 张图至少使用三种不同构图：
场景、物件近景、关卡/比价流程。最多两张出现人物，且不要复用同一姿势。
大标题不超过画面 20%，中文标签尽量不超过 8 个字。

输出：
1. {target} 个 `imgs/code-agent-NN.png`
2. `code-illustration-plan.json`：
{{"images":[{{"file":"imgs/code-agent-01.png","heading":"逐字标题",
"alt":"一句说明","source_quote":"逐字原文","kind":"process|comparison|checklist|number|timeline|balance|layers|summary",
"visual_subject":"画面里实际出现的核心主体和动作",
"why_relevant":"这张画面如何对应原文短句",
"caption":"图下说明"}}]}}

不得编造数字、机构、诊断或新闻现场。完成前逐个查看 PNG，确认中文没有裁切、
重叠或错误，图片彼此不重复，并确认 visual_subject 与 why_relevant 能回到
对应小节标题和 source_quote。每张最多两次成图校验；可读且事实准确后立即进入
下一张，不要为细微装饰反复重画。总工具调用控制在 24 次以内。
"""
    old = os.environ.get("AGENT_BACKEND_ILLUSTRATOR")
    os.environ["AGENT_BACKEND_ILLUSTRATOR"] = "codex"
    try:
        run = agent_runner.run(
            "illustrator", prompt,
            ["wechat-code-illustrator", "baoyu-diagram", "anatomy",
             "diagram-animation", "whiteboard-animation",
             "javascript-animation", "animate", "bb-video",
             "painted-anime-film"],
            timeout=900, cwd="/root", reasoning="medium")
    finally:
        if old is None:
            os.environ.pop("AGENT_BACKEND_ILLUSTRATOR", None)
        else:
            os.environ["AGENT_BACKEND_ILLUSTRATOR"] = old
    if not run.get("ok"):
        return False
    accepted, _valid = adopt_agent_manifest(job_dir, article, target)
    return accepted


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--job", required=True)
    parser.add_argument("--agent", action="store_true")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    job_path = Path(args.job).resolve()
    if job_path.is_dir():
        job_path = job_path / "job.json"
    job_dir = job_path.parent
    article = job_dir / "article.md"
    if not article.is_file():
        print(json.dumps({"status": "skipped", "error": "article.md 不存在"},
                         ensure_ascii=False))
        return 0
    remove_inline_images(article)
    job = read_json(job_path)
    policy = job.get("image_policy") if isinstance(job.get("image_policy"), dict) else {}
    visual_style = str(policy.get("illustration_style") or "anime").lower()
    sections = app.article_sections(article)
    chars = len(re.sub(r"\s", "", article.read_text(encoding="utf-8")))
    target = app.desired_image_count(sections, chars)

    if args.agent and agent_generate(job_path, job_dir, article, target,
                                     visual_style):
        manifest = read_json(job_dir / "code-illustration-plan.json")
        entries = manifest.get("images") or []
        for item in entries:
            item["query"] = str(item.get("source_quote") or "")[:120]
            item["reason"] = str(
                item.get("why_relevant") or item.get("kind") or "正文主题场景"
            )[:240]
            item["credit"] = "代码绘制 · Codex Skills"
            item["source"] = "Code Illustration"
            item["author"] = "Codex"
            item["license"] = "original-code-rendered"
            item["ai_provider"] = ""
            item["ai_model"] = ""
            item["content_verdict"] = {"usable": True, "kind": "diagram",
                                       "reason": "本地代码绘制"}
        backend = "code_agent"
    else:
        if args.agent:
            print(json.dumps({
                "status": "error",
                "error": "Codex 插画未生成或未通过 5—8 张内容映射校验",
            }, ensure_ascii=False))
            return 0
        plan = make_plan(article, job, target)
        if len(plan) < 5:
            print(json.dumps({"status": "error", "error": "无法规划 5 张以上插图"},
                             ensure_ascii=False))
            return 0
        history = image_history.ImageHistory().acquire()
        entries = []
        try:
            for index, item in enumerate(plan, 1):
                name = "code-%02d.png" % index
                destination = job_dir / "imgs" / name
                if visual_style == "diagram":
                    _draw_diagram_frame(index, item, job, destination)
                else:
                    draw_frame(index, item, job, destination)
                fp = image_history.fingerprint(destination.read_bytes())
                history.remember(
                    fp, {"id": "code:" + fp["sha256"],
                         "source": "Code Illustration"},
                    job, "imgs/" + name, kind="inline")
                entries.append({
                    "file": "imgs/" + name,
                    "heading": item["heading"],
                    "alt": clean(item["heading"])[:60],
                    "credit": "代码绘制 · 本地渲染",
                    "query": item["source_quote"][:120],
                    "reason": item["kind"],
                    "source": "Code Illustration",
                    "author": "Codex",
                    "license": "original-code-rendered",
                    "content_verdict": {"usable": True, "kind": "diagram",
                                        "reason": "本地代码绘制"},
                    "ai_provider": "",
                    "ai_model": "",
                })
            history.save()
        finally:
            history.close()
        (job_dir / "code-illustration-plan.json").write_text(
            json.dumps({"images": entries, "plan": plan,
                        "backend": "code_local"}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
        backend = "code_local"

    inserted = app.insert_images_at_sections(article, entries)
    result = {
        "status": "completed" if inserted.get("inserted") else "error",
        "backend": backend,
        "visual_style": visual_style,
        "planned": target,
        "generated": len(entries),
        "inserted": inserted.get("inserted", 0),
        "required_range": [5, 8],
        "ai_generated": False,
    }
    (job_dir / "image-map.json").write_text(
        json.dumps({"images": entries, "backend": backend,
                    "visual_style": visual_style,
                    "target_count": target}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    try:
        subprocess.run(
            [app.PYTHON, str(app.PIPELINE / "pipeline_job.py"), "stage",
             "--job", str(job_path), "--name", "illustrations",
             "--status", result["status"],
             "--detail", "backend=%s;style=%s;count=%d;ai_generated=false" %
                         (backend, visual_style, len(entries))],
            capture_output=True, text=True, timeout=30)
    except Exception:
        pass
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
