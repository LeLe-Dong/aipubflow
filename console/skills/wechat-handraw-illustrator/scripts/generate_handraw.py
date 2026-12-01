#!/usr/bin/env python3
"""Plan and generate 5–8 coherent hand-drawn text-image illustrations."""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from datetime import datetime
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

CONSOLE = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(CONSOLE))

import app  # noqa: E402
import agent_skills  # noqa: E402
import image_history  # noqa: E402

STYLE = (
    "中文公众号手绘科普插图。暖白底，略抖动的粗黑线，扁平小色块，"
    "简洁的编辑漫画表达，大片留白，少量柿子橙、鼠尾草绿、浅蓝和黄色强调。"
    "固定视觉锚点是一只奶油色橘白猫：圆脸、短尾巴、浅蓝项圈，"
    "橙色斑块位置稳定。主人优先只出现手、手臂、背影或局部侧影；"
    "如果出现小全身像，保持短碎发、深灰绿色上衣、深色长裤。"
    "主体集中在画面右侧约60%，左侧约40%保留纯净留白，供后期准确排中文。"
    "不要任何文字、字母、数字、公式、标签、气泡字、Logo、水印。"
    "不要纸张纹理、水彩晕染、复杂透视、贴纸墙、恐怖场景或伪造新闻现场。"
    "画幅4:3，手机缩略图可辨认。"
)
BOLD = "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"
REGULAR = "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"
PUNCT = re.compile(r"[\s\W_]+", re.UNICODE)


def normalized(text: str) -> str:
    return PUNCT.sub("", text or "").lower()


def read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def image_count(article: str, sections: list) -> int:
    chars = len(re.sub(r"\s", "", article))
    if chars <= 3000:
        return 5
    if chars <= 3800:
        return 6
    if chars <= 4600:
        return 7
    return 8


def heading_list(sections: list) -> list:
    return [str(item.get("heading") or "").strip()
            for item in sections if item.get("heading")]


def split_short(text: str, max_chars: int = 11, limit: int = 3) -> list:
    text = re.sub(r"\s+", "", text or "")
    if not text:
        return ["看图"]
    lines = [text[i:i + max_chars] for i in range(0, len(text), max_chars)]
    return lines[:limit]


def sentence(text: str, limit: int = 44) -> str:
    parts = re.split(r"(?<=[。！？；])", text or "")
    value = next((x.strip() for x in parts if len(x.strip()) >= 8), (text or "").strip())
    return value[:limit]


def claims(text: str) -> list:
    out = []
    for raw in re.split(r"(?<=[。！？；])", text or ""):
        value = re.sub(r"[*_`#>]", "", raw).strip()
        value = re.sub(r"\s+", "", value)
        if (value.startswith(("图：", "AI手绘", "本文", "版权"))
                or "AI手绘" in value or "图库" in value):
            continue
        if 8 <= len(value) <= 72 and value not in out:
            out.append(value)
    return out


def headline_from_claim(value: str) -> list:
    clean = re.sub(r"^(那么|不过|但|所以|因此|如果|其中|据|按)", "", value)
    numbers = [x for x in re.findall(r"\d+(?:\.\d+)?%?", clean)
               if not re.fullmatch(r"(?:19|20)\d{2}", x)]
    ratios = [x for x in numbers if x.endswith(("%", "％"))]
    if (len(numbers) >= 2
            and re.search(r"(?:到|至|—|–|-|vs|VS|对比)", clean)):
        return split_short(numbers[0] + "≠" + numbers[-1], 10, 2)
    if ratios:
        key = ratios[0]
        at = clean.find(key)
        prefix = re.split(r"[，。；：]", clean[:at])[-1]
        prefix = re.sub(r"(显示|报道|达到|已达|为|是)$", "", prefix)
        label = (prefix[-4:] + key) if len(prefix) >= 3 else key
        return split_short(label, 10, 2)
    if numbers:
        key = numbers[0]
        at = clean.find(key)
        prefix = re.split(r"[，。；：]", clean[:at])[-1]
        unit = re.match(r"\d+(?:\.\d+)?(%|％|亿|万|元)?", clean[at:])
        suffix = unit.group(0) if unit else key
        label = (prefix[-5:] + suffix) if prefix else suffix
        return split_short(label, 10, 2)
    first = re.split(r"[，：；]", clean)[0]
    return split_short(first or clean, 9, 2)


def heading_lines(value: str) -> list:
    pieces = [x.strip("，。：； ") for x in
              re.split(r"[，。：；]", value or "") if x.strip("，。：； ")]
    if len(pieces) >= 2:
        return [line for piece in pieces[-2:]
                for line in split_short(piece, 10, 1)]
    return split_short(value or "看图", 10, 2)


def compact_clauses(value: str) -> list:
    pieces = [x.strip() for x in re.split(r"[，。；：]", value or "") if x.strip()]
    if not pieces:
        return ["核对原文"]
    return split_short(pieces[0], 16, 2)


def fallback_plan(article: str, sections: list, target: int) -> list:
    valid = [item for item in sections
             if len(item.get("body") or "") >= 80]
    if not valid:
        valid = sections
    if not valid:
        return []
    ordered = sorted(range(len(valid)),
                     key=lambda i: (-len(valid[i].get("body") or ""), i))
    counts = [0] * len(valid)
    for i in range(min(target, len(valid))):
        counts[ordered[i]] = 1
    for i in range(max(0, target - sum(counts))):
        counts[ordered[i % len(ordered)]] += 1
    scenes = [
        "橘白猫和主人局部站在一张简洁流程图旁，突出一个关键选择和后果。",
        "橘白猫检查一张分成两栏的清单，主人手持放大镜核对。",
        "橘白猫坐在一叠单据旁边，主人用手指向其中一个具体项目。",
        "橘白猫和主人局部看一张简化对照卡，两个选项边界清楚。",
        "橘白猫叼来一张小卡片，卡片用图形表示下一步可执行动作。",
        "橘白猫陪伴主人把三个关键事项记进手机备忘录。",
        "橘白猫站在一个简洁的流程箭头旁，主人局部正在核对证据。",
        "橘白猫坐在结论卡旁边，主人收好资料准备执行。",
    ]
    out, index = [], 0
    for section_index, count in enumerate(counts):
        section = valid[section_index]
        body = section.get("body") or ""
        section_claims = claims(body)
        if not section_claims:
            section_claims = [sentence(body, 80)]
        section_claims.sort(
            key=lambda x: (-(
                3 * bool(re.search(r"\d", x))
                + 2 * bool(re.search(r"但是|必须|不得|限制|上限|等待期|比例|复查|许可证|目录|口径", x))
            ), len(x)))
        for slot in range(count):
            quote = section_claims[slot % len(section_claims)]
            heading = section.get("heading") or ""
            headline = (heading_lines(heading) if slot == 0
                        else headline_from_claim(quote))
            out.append({
                "heading": heading,
                "source_quote": quote,
                "headline_lines": headline,
                "caption_lines": compact_clauses(quote),
                "scene": scenes[index % len(scenes)],
                "purpose": "解释本节的关键判断或执行动作",
            })
            index += 1
            if index >= target:
                return out
    return out


def model_plan(article: str, sections: list, target: int) -> list:
    cfg = next((p for p in app.PROVIDERS if p.get("key") == "minimax-cn"), None)
    key = app.env_value(cfg.get("env") or "") if cfg else ""
    if not cfg or not key:
        return []
    headings = heading_list(sections)
    prompt = f"""为公众号文章规划 {target} 张手绘说明图。
heading 只能逐字使用：
{json.dumps(headings, ensure_ascii=False)}

每张只解释一个信息点，优先数字、规则、对比、成本、流程。source_quote 必须
逐字摘自正文。headline_lines 每行不超过 10 个汉字；caption_lines 每行不超过
16 个汉字。scene 只描述可见物件、猫和主人局部，不靠图中文字表达信息。
不要新增事实，不伪造医院现场、诊断、采访、处罚现场或真人证词。
只输出严格 JSON，不要分析过程：
{{"images":[{{"heading":"...","source_quote":"...","headline_lines":["..."],
"caption_lines":["..."],"scene":"...","purpose":"..."}}]}}

文章：
{article[:22000]}
"""
    body = {
        "model": cfg.get("model") or "MiniMax-M3.1-Flash",
        "reasoning_effort": "low",
        "temperature": 0.1,
        "max_tokens": 6000,
        "messages": [{"role": "user", "content": prompt}],
    }
    headers = {"Authorization": "Bearer " + key,
               "Content-Type": "application/json",
               "User-Agent": "ContentConsole/1.0 (+handraw-plan)"}
    headers.update(cfg.get("headers") or {})
    try:
        import urllib.request
        req = urllib.request.Request(
            cfg["base"].rstrip("/") + "/chat/completions",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers=headers)
        response = json.loads(urllib.request.urlopen(req, timeout=60).read() or b"{}")
        message = ((response.get("choices") or [{}])[0].get("message") or {})
        raw = ((message.get("content") or "") + "\n" +
               (message.get("reasoning_content") or ""))
        parsed = agent_skills.extract_json(raw)
        if not parsed:
            return []
        article_flat = normalized(article)
        out = []
        for item in parsed["images"]:
            if not isinstance(item, dict):
                continue
            heading = str(item.get("heading") or "").strip()
            quote = str(item.get("source_quote") or "").strip()
            scene = str(item.get("scene") or "").strip()
            headlines = [str(x).strip() for x in item.get("headline_lines") or []
                         if str(x).strip()][:3]
            captions = [str(x).strip() for x in item.get("caption_lines") or []
                        if str(x).strip()][:2]
            if (heading not in headings or len(quote) < 8
                    or normalized(quote) not in article_flat
                    or len(scene) < 20 or not headlines or not captions):
                continue
            if any(len(re.sub(r"\s", "", line)) > 12 for line in headlines):
                continue
            if any(len(re.sub(r"\s", "", line)) > 18 for line in captions):
                continue
            numeric = set(re.findall(r"\d+(?:\.\d+)?%?", "".join(headlines + captions)))
            source_numeric = set(re.findall(r"\d+(?:\.\d+)?%?", quote))
            if numeric - source_numeric:
                continue
            out.append({
                "heading": heading, "source_quote": quote,
                "headline_lines": headlines, "caption_lines": captions,
                "scene": scene, "purpose": str(item.get("purpose") or "")[:80],
            })
        return out[:target]
    except Exception:
        return []


def wrap(draw, text, font, width, max_lines):
    lines, current = [], ""
    for char in text:
        trial = current + char
        if draw.textlength(trial, font=font) <= width or not current:
            current = trial
        else:
            lines.append(current)
            current = char
            if len(lines) >= max_lines:
                break
    if current and len(lines) < max_lines:
        lines.append(current)
    return lines


def compose(blob: bytes, item: dict, destination: Path) -> None:
    image = Image.open(BytesIO(blob)).convert("RGB")
    image = ImageOps.fit(image, (1080, 810), method=Image.LANCZOS,
                         centering=(0.62, 0.5)).convert("RGBA")
    overlay = Image.new("RGBA", (1080, 810), (255, 255, 255, 0))
    draw = ImageDraw.Draw(overlay)
    draw.rounded_rectangle((51, 58, 505, 512), radius=25,
                           fill=(255, 255, 255, 238))
    headline = ImageFont.truetype(BOLD, 62, index=2)
    caption = ImageFont.truetype(REGULAR, 30, index=2)
    y = 100
    for line in item["headline_lines"]:
        draw.text((86, y), line, font=headline, fill=(27, 30, 34, 255))
        y += 76
    draw.rounded_rectangle((87, y + 12, 410, y + 27), radius=8,
                           fill=(247, 193, 71, 230))
    y += 72
    for line in item["caption_lines"]:
        draw.text((89, y), line, font=caption, fill=(69, 73, 79, 255))
        y += 41
    mark = ImageFont.truetype(REGULAR, 18, index=2)
    draw.text((985, 765), "AI手绘", font=mark, fill=(155, 155, 155, 190),
              anchor="ra")
    Image.alpha_composite(image, overlay).convert("RGB").save(
        destination, "JPEG", quality=92)


def stage(job_path: Path, count: int, status: str, error: str = "") -> None:
    detail = "backend=handraw;count=%d;required=5-8" % count
    if error:
        detail += ";error=" + error[:160]
    try:
        subprocess.run(
            [app.PYTHON, str(app.PIPELINE / "pipeline_job.py"), "stage",
             "--job", str(job_path), "--name", "illustrations",
             "--status", status, "--detail", detail],
            capture_output=True, text=True, timeout=30)
    except Exception:
        pass


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--job", required=True)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    job_path = Path(args.job).resolve()
    if job_path.is_dir():
        job_path = job_path / "job.json"
    job_dir = job_path.parent
    article_path = job_dir / "article.md"
    article = article_path.read_text(encoding="utf-8", errors="replace")
    job = read_json(job_path)
    sections = app.article_sections(article_path)
    target = image_count(article, sections)
    if target < 5:
        print(json.dumps({"status": "error", "error": "无法规划 5 张以上插图"},
                         ensure_ascii=False))
        return 0

    existing_map = read_json(job_dir / "image-map.json")
    existing_count = len(existing_map.get("images") or [])
    if existing_count and not args.force:
        print(json.dumps({"status": "skipped",
                          "reason": "正文已有配图，handraw 模式需显式替换",
                          "images": existing_count}, ensure_ascii=False))
        return 0

    plan = model_plan(article, sections, target)
    if len(plan) < 5:
        plan = fallback_plan(article, sections, target)
    if len(plan) < 5:
        stage(job_path, 0, "failed", "配图规划不足 5 张")
        print(json.dumps({"status": "error", "error": "配图规划不足 5 张"},
                         ensure_ascii=False))
        return 0

    history = image_history.ImageHistory().acquire()
    imgs_dir = job_dir / "imgs"
    entries, results = [], []
    character_reference = None
    reference_model = ""
    for index, item in enumerate(plan, 1):
        prompt = (
            "用途：微信公众号科普正文手绘插图。"
            + STYLE
            + "\n画面：" + item["scene"]
            + "\n只画物件、猫和主人局部，不要出现任何可读文字。"
        )
        if character_reference:
            prompt += (
                "\n参考图定义本系列的橘白猫长相、斑纹、项圈、主人局部、"
                "线稿和配色。保持同一角色与同一画风，但必须换成当前场景。"
            )
        saved = None
        error = ""
        for attempt in range(2):
            result = app.ai_image_generate(
                prompt, "4:3", timeout=300, prefer_h3=True,
                reference_images=[character_reference] if character_reference else None)
            if not result.get("ok"):
                error = result.get("error") or "生图失败"
                continue
            duplicate, fingerprint = history.seen_blob(
                result["image"], exclude_run_id=job.get("run_id") or "")
            if duplicate:
                error = "与历史文章图片重复"
                continue
            verdict = app.image_content_verdict(
                result["image"],
                item["scene"] + " 必须包含橘白猫，允许清晰手绘编辑插图。",
                allow_illustration=True)
            if verdict.get("usable") is not True:
                error = verdict.get("reason") or "主体验收失败"
                continue
            filename = "handraw-%02d.jpg" % index
            destination = imgs_dir / filename
            imgs_dir.mkdir(parents=True, exist_ok=True)
            compose(result["image"], item, destination)
            history.remember(
                image_history.fingerprint(destination.read_bytes()),
                {"id": "handraw:" + fingerprint["sha256"],
                 "source": "AI 手绘"},
                job, "imgs/" + filename, kind="inline")
            saved = (destination, verdict, result)
            if character_reference is None:
                character_reference = result["image"]
                reference_model = result.get("model") or result.get("provider") or ""
            break
        if not saved:
            results.append({"index": index, "ok": False, "error": error})
            continue
        destination, verdict, result = saved
        entry = {
            "file": "imgs/" + destination.name,
            "heading": item["heading"],
            "alt": "".join(item["headline_lines"])[:60],
            "credit": "AI 手绘 · %s %s" % (
                result.get("provider") or "AI", result.get("model") or "image"),
            "query": item["source_quote"][:120],
            "reason": item.get("purpose") or "",
            "source": "AI 手绘",
            "author": result.get("provider") or "AI",
            "license": "AI-generated",
            "content_verdict": verdict,
            "ai_provider": result.get("provider"),
            "ai_model": result.get("model"),
        }
        entries.append(entry)
        results.append({"index": index, "ok": True, "file": entry["file"],
                        "heading": entry["heading"],
                        "reference_model": reference_model,
                        "h3_reference_count": result.get("reference_count", 0)})

    history.save()
    history.close()
    if entries:
        app.insert_images_at_sections(article_path, entries)
        mapping = {
            "images": entries,
            "backend": "handraw",
            "target_count": target,
            "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "plan": plan,
            "results": results,
        }
        (job_dir / "handraw-plan.json").write_text(
            json.dumps(mapping, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
        (job_dir / "image-map.json").write_text(
            json.dumps({"images": entries, "backend": "handraw",
                        "target_count": target},
                       ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
    final_count = len(entries)
    complete = 5 <= final_count <= 8
    job.setdefault("image_policy", {})["inline_max_images"] = 8
    job["image_policy"]["illustration_mode"] = "handraw"
    job_path.write_text(json.dumps(job, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
    stage(job_path, final_count, "completed" if complete else "failed",
          "" if complete else "有效插图不足 5 张")
    print(json.dumps({
        "status": "completed" if complete else "error",
        "backend": "handraw",
        "planned": len(plan),
        "generated": final_count,
        "required_range": [5, 8],
        "results": results,
        "error": None if complete else "有效插图不足 5 张",
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
