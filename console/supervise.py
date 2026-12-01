#!/usr/bin/env python3
"""监工报告：一句话说清这一稿到底行不行、是不是真学出来的。

回答四个问题：

1. **有没有学？** 学习样本包在不在，写作 agent 有没有读。
2. **仿照的是不是真文章？** imitation-note.md 里点名的文章，
   是否真的存在于同赛道 10w+ 语料里；说明是否具体到"哪个手法"，
   而不是"学习了爆款写法"这种空话。
3. **够不够爆款水平？** 拿同赛道真实 10w+ 文章当尺子打多少分，
   门槛是多少（爆款自己的平均分），差距在哪几项。
4. **其他门禁过没过？** 文体、证据、合规、视觉。

用法：
  python3 supervise.py --job <job.json>
  python3 supervise.py --run <run_id>
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

VAGUE = re.compile(r"(学习了|参考了|借鉴了|模仿了|学习了爆款|优秀文章|爆款写法|"
                   r"优质文章|优秀公众号|值得学习)")

# 标题和说明文本必须用同一套归一化，否则匹配会漏。
# 实测教训：早期只把标题里的逗号去掉、说明里的逗号留着，
# 《宠物经济，未老先衰》这种真实点名会被判成「没点名」——
# 证明"学过"的那道检查自己错了，比没有检查更糟。
PUNCT = re.compile(r"[\s《》「」“”\"'‘’，。！？：:、（）()【】\[\]·…—\-～~!?,.]+")


def norm(text: str) -> str:
    return PUNCT.sub("", text or "")


def read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def check_learning(work: Path) -> dict:
    """学习过程是否真的发生了。"""
    out = {"ok": False, "notes": [], "problems": []}
    samples = read_text(work / "samples.md")
    out["samples_chars"] = len(samples)
    if len(samples) < 3000:
        out["problems"].append("没有学习样本包（samples.md 缺失或太短），"
                                "写作 agent 无样可学")
    note = read_text(work / "imitation-note.md").strip()
    out["note_chars"] = len(note)
    if not note:
        out["problems"].append("没有 imitation-note.md："
                                "写作 agent 没有留下仿写说明，无法证明它主动学过")
        return out
    if VAGUE.search(note) and len(note) < 200:
        out["problems"].append("仿写说明只有空话（如「学习了爆款写法」），"
                                "没有具体手法")
    corpus = read_json(work / "corpus.json")
    titles = [a.get("title") or "" for a in (corpus.get("articles") or [])]
    flat = norm(note)
    matched = []
    for title in titles:
        stem = norm(title)[:12]
        if stem and stem in flat:
            matched.append(title)
    out["matched_titles"] = matched
    out["notes"] = note.splitlines()[:12]
    if not matched:
        out["problems"].append("仿写说明没有点名任何一篇真实高表现样本，"
                                "无法确认它是照着好文章写的")
    job = read_json(work / "job.json")
    account = re.sub(r"[^a-z0-9_-]+", "",
                     str(job.get("account") or "a").lower()) or "a"
    profile = read_json(
        Path("/root/wechat-skill/work") / account / "learning" / "profile.json")
    policy_version = int(profile.get("policy_version") or 1)
    unique_sources = int(profile.get("unique_reference_count")
                         or profile.get("reference_count") or 0)
    out["profile_policy_version"] = policy_version
    out["unique_sources"] = unique_sources
    if policy_version < 2:
        out["problems"].append("账号写作记忆仍是旧策略，未经 v2 唯一来源验收")
    if unique_sources < 3:
        out["problems"].append("长期记忆只有 %d 个唯一来源，少于最低 3 篇"
                                % unique_sources)
    originality = read_json(work / "originality.json")
    out["originality"] = originality
    if not originality:
        out["problems"].append("没有 originality.json，未做范文重合审计")
    elif not originality.get("ok"):
        out["problems"].append("范文重合审计未通过：%s"
                                % "；".join(originality.get("reasons") or [])[:180])
    out["ok"] = not out["problems"]
    return out


def check_benchmark(work: Path) -> dict:
    bench = read_json(work / "benchmark.json")
    if not bench:
        return {"ok": False, "error": "还没有 benchmark.json（未跑爆款对标评测）"}
    gaps = [g.get("name") for g in (bench.get("gaps") or [])]
    # 硬差距：爆款中位 > 0 而本稿为 0——整个特征没有，不是"低一点"。
    hard = [d.get("name") for d in (bench.get("dimensions") or [])
            if float(d.get("score") or 0) <= 0
            and float(d.get("baseline_median") or 0) > 0]
    return {
        "ok": True,
        "score": bench.get("score"),
        "min_score": bench.get("min_score"),
        "baseline_mean": bench.get("baseline_mean_score"),
        "meets": "%s/%s" % (bench.get("meets_baseline_count"),
                           bench.get("total_dimensions")),
        "gaps": gaps,
        "hard_gaps": hard,
        "ruler_version": bench.get("ruler_version"),
        "baseline_paragraphs": bench.get("baseline_median_paragraphs"),
        "passed": bench.get("passed"),
        "hint": bench.get("gaps_text"),
    }


def check_gates(work: Path) -> dict:
    out = {}
    for name, f in (("文体", "style-audit.json"), ("证据", "evidence-map.json"),
                    ("合规", "compliance.json"), ("视觉", "visual-audit.json")):
        data = read_json(work / f)
        out[name] = data.get("score") if data else None
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="监工报告")
    ap.add_argument("--job", default="")
    ap.add_argument("--run", default="")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    if args.job:
        work = Path(args.job)
        if work.is_file():
            work = work.parent
    else:
        work = None
        for slot in sorted(Path("/root/wechat-skill/work-slots").glob("slot*/a/current"),
                           key=lambda p: p.stat().st_mtime, reverse=True):
            job = read_json(slot / "job.json")
            if job.get("run_id") == args.run:
                work = slot
                break
        if work is None:
            print("找不到该任务的工作区")
            return 1

    job = read_json(work / "job.json")
    article = read_text(work / "article.md")
    title = ""
    for line in article.splitlines():
        if line.startswith("# "):
            title = line[2:].strip()
            break
    learning = check_learning(work)
    bench = check_benchmark(work)
    gates = check_gates(work)

    verdict = []
    if not learning.get("ok"):
        verdict.append("学习环节不成立")
    if bench.get("score") is None:
        verdict.append("未做爆款对标")
    else:
        if bench.get("ruler_version", 0) < 2:
            verdict.append("对标用的是旧尺子（分段规则有缺陷，分数不可信），"
                           "必须用当前版本重跑评测")
        if bench.get("passed") is False:
            verdict.append("未达同赛道 10w+ 平均水平（%s < %s），需返工"
                           % (bench.get("score"), bench.get("min_score")))
        if bench.get("hard_gaps"):
            verdict.append("整体缺失的维度需补齐：%s" % "、".join(bench["hard_gaps"]))
    for name, score in gates.items():
        if score is not None and score < 80:
            verdict.append("%s 体检 %s 分未过" % (name, score))

    report = {
        "run_id": job.get("run_id"),
        "topic": job.get("topic"),
        "title": title,
        "chars": len(re.sub(r"\s", "", article)),
        "learning": learning,
        "benchmark": bench,
        "gates": gates,
        "verdict": verdict or ["可推送"],
    }
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    print("=" * 64)
    print("任务 %s · %s" % (report["run_id"], report["topic"]))
    print("标题：%s" % title)
    print("正文：%d 字" % report["chars"])
    print("=" * 64)
    print("\n【一】学习环节")
    if learning.get("samples_chars"):
        print("  学习样本包：%d 字符（真实高表现全文）" % learning["samples_chars"])
    if learning.get("note_chars"):
        print("  仿写说明：%d 字符" % learning["note_chars"])
        for note in (learning.get("notes") or [])[:6]:
            if note.strip():
                print("    %s" % note.strip()[:100])
    if learning.get("matched_titles"):
        print("  点名的真实样本：")
        for t in learning["matched_titles"]:
            print("    · %s" % t)
    if learning.get("profile_policy_version") is not None:
        print("  长期记忆策略 v%s ｜ 唯一来源 %s 篇"
              % (learning.get("profile_policy_version"),
                 learning.get("unique_sources")))
    originality = learning.get("originality") or {}
    if originality:
        print("  范文重合：%s 分 ｜ 最长重合 %s 字 ｜ 覆盖率 %.1f%%"
              % (originality.get("score"),
                 originality.get("max_shared_chars") or 0,
                 float(originality.get("shared_ratio") or 0) * 100))
    for p in learning.get("problems") or []:
        print("  ✗ %s" % p)
    print("\n【二】爆款对标（同赛道真实 10w+ 文章当尺子）")
    if bench.get("score") is None:
        print("  %s" % bench.get("error"))
    else:
        print("  本稿 %s 分 ｜ 门槛 %s 分（爆款平均 %s）｜ 达标维度 %s"
              % (bench.get("score"), bench.get("min_score"),
                 bench.get("baseline_mean"), bench.get("meets")))
        if bench.get("ruler_version") is not None:
            print("  尺子版本 %s（语料每篇中位 %.0f 段）"
                  % (bench.get("ruler_version"), bench.get("baseline_paragraphs") or 0))
        if bench.get("gaps"):
            print("  差距项：%s" % "、".join(bench["gaps"]))
            if bench.get("hint"):
                for line in bench["hint"].splitlines():
                    print("    %s" % line)
        if bench.get("hard_gaps"):
            print("  ✗ 整体缺失（必须补）：%s" % "、".join(bench["hard_gaps"]))
    print("\n【三】其他门禁")
    print("  " + " ｜ ".join("%s %s" % (k, v if v is not None else "未生成")
                              for k, v in gates.items()))
    print("\n【四】监工结论")
    for v in report["verdict"]:
        print("  · %s" % v)
    print("=" * 64)
    return 0


if __name__ == "__main__":
    sys.exit(main())
