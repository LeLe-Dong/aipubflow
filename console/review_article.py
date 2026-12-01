#!/usr/bin/env python3
"""独立终审：一次 1M 上下文调用，修订正文并做事实完整性验收。"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

import agent_runner

SKILLS = Path("/root/content-console/skills")
NUM_RE = re.compile(
    r"(?<![\w.])\d[\d,.]*\s*(?:亿|万|千|百|元|块|%|％|倍|年|月|天|小时|分钟|秒|"
    r"只|家|人|次|针|岁|公里|米|篇|款|份|成|折|分|点)?")
IMG_RE = re.compile(r"!\[[^\]]*\]\([^)]+\)")


def read(path: Path, limit: int = 200_000) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[:limit]
    except OSError:
        return ""


def extract_json(text: str):
    raw = (text or "").strip()
    raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.I)
    raw = re.sub(r"\s*```$", "", raw)
    try:
        return json.loads(raw)
    except Exception:
        pass
    start, end = raw.find("{"), raw.rfind("}")
    if start >= 0 and end > start:
        try:
            return json.loads(raw[start:end + 1])
        except Exception:
            return None
    return None


def facts_complete(before: str, after: str) -> tuple[bool, str]:
    if not after.lstrip().startswith("# "):
        return False, "修订稿缺少一级标题"
    before_nums = set(NUM_RE.findall(before))
    after_nums = set(NUM_RE.findall(after))
    missing_nums = sorted(before_nums - after_nums)
    if missing_nums:
        return False, "修订稿丢失数字：" + "、".join(missing_nums[:8])
    before_imgs = set(IMG_RE.findall(before))
    after_imgs = set(IMG_RE.findall(after))
    if before_imgs != after_imgs:
        return False, "修订稿改动或丢失了图片引用"
    before_chars = len(re.sub(r"\s+", "", before))
    after_chars = len(re.sub(r"\s+", "", after))
    if before_chars and not (0.78 <= after_chars / before_chars <= 1.28):
        return False, "修订稿篇幅变化过大：%d → %d" % (before_chars, after_chars)
    return True, ""


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--job", required=True)
    # This runs inside the writer's Codex command session. Keep it safely below
    # the command-session timeout: review is optional and must never strand the
    # entire article pipeline when the reviewer hangs.
    parser.add_argument("--timeout", type=int, default=120)
    args = parser.parse_args()

    job_path = Path(args.job).resolve()
    job_json = job_path if job_path.is_file() else job_path / "job.json"
    work = job_json.parent
    try:
        job_data = json.loads(read(job_json, 80_000) or "{}")
    except Exception:
        job_data = {}
    account = re.sub(r"[^a-z0-9_-]+", "",
                     (job_data.get("account") or "a").lower()) or "a"
    learning = read(
        Path("/root/wechat-skill/work") / account / "learning" / "profile.json",
        20_000)
    article_path = work / "article.md"
    draft = read(article_path, 90_000)
    if not draft.strip():
        print(json.dumps({"status": "skipped", "reason": "article.md 不存在"},
                         ensure_ascii=False))
        return 0
    brief = read(work / "user-brief.md", 30_000)
    research = read(work / "research.md", 90_000)
    editor_skill = read(SKILLS / "wechat-human-editor/SKILL.md", 20_000)
    voice_rules = read(
        SKILLS / "wechat-human-editor/references/voice-boundaries.md", 15_000)
    plain_rules = read(SKILLS / "shuorenhua/SKILL.md", 15_000)
    style = read(Path("/root/content-console/EDITORIAL_STYLE.md"), 25_000)
    prompt = f"""你是独立终审编辑。重新判断这篇公众号文章是否值得发布，并给出修订稿。

必须遵守：
- 保持原有全部数字、日期、机构、适用人群、条件、否定关系、图片引用和图注。
- 不新增研究、数据、引语、案例、采访、亲历、现场或群体意见。
- 标题承诺必须由正文兑现；删除无法核实的数字或改成定性表达。
- 消除报告腔、提纲提示、连续格言短段、机械总结、回扣开头和强行号召。
- 允许事实段只交代事实；让具体对象、金额、规则、责任主体推动转场。
- 只做有明确收益的修改，不为显示工作量而重写。

只输出严格 JSON，不要 Markdown 代码围栏，不要额外说明：
{{"article_markdown":"完整修订稿，保留 Markdown 标题、图片和图注",
  "review_notes":["不超过8条，每条直接说明发现和修复"]}}

<编辑技能>
{editor_skill}
</编辑技能>
<事实边界>
{voice_rules}
</事实边界>
<保真编辑>
{plain_rules}
</保真编辑>
<编辑规范>
{style}
</编辑规范>
<brief>
{brief}
</brief>
<research>
{research or "没有平台资料卡。不得新增资料卡以外的关键数字。"}
</research>
<账号长期写作记忆>
{learning or "暂无。按通用编辑规范审阅。"}
</账号长期写作记忆>
<draft>
{draft}
</draft>
"""
    started = time.time()
    try:
        run = agent_runner.run(
            "reviewer", prompt, ["wechat-prohibited-word"],
            timeout=args.timeout, reasoning="medium")
    except Exception as exc:
        result = {
            "status": "failed",
            "error": str(exc)[:240],
            "elapsed_s": round(time.time() - started, 1),
            "timeout_s": args.timeout,
        }
        (work / "reviewer.log").write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if not run.get("ok"):
        result = {
            "status": "failed",
            "error": (run.get("error") or "终审执行失败")[:240],
            "elapsed_s": round(time.time() - started, 1),
            "timeout_s": args.timeout,
        }
        (work / "reviewer.log").write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False))
        return 0
    data = extract_json(run.get("stdout") or "")
    revised = (data or {}).get("article_markdown") or ""
    notes = (data or {}).get("review_notes") or []
    ok, reason = facts_complete(draft, revised)
    elapsed = round(time.time() - started, 1)
    if not ok:
        result = {
            "status": "rejected",
            "reason": reason,
            "elapsed_s": elapsed,
            "article_chars": len(re.sub(r"\s+", "", draft)),
        }
    else:
        article_path.write_text(revised.rstrip() + "\n", encoding="utf-8")
        note_lines = ["# 独立审稿记录", ""]
        note_lines.extend("- " + str(x).strip() for x in notes[:8] if str(x).strip())
        (work / "reviewer-notes.md").write_text(
            "\n".join(note_lines).rstrip() + "\n", encoding="utf-8")
        result = {
            "status": "completed",
            "elapsed_s": elapsed,
            "article_chars": len(re.sub(r"\s+", "", revised)),
            "notes": len(notes),
        }
    (work / "reviewer.log").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
