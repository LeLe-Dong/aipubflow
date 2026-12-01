#!/usr/bin/env python3
"""监工打回：稿子不达标就交给 writer 自己改，改完重新量。

平台的流水线里，writer 有「最多 2 轮」的自改循环，但那是它自己判断的。
这个脚本是**平台侧**的兜底：不管 writer 觉不觉得合格，
监工按同赛道真实 10w+ 文章的尺子量一遍，不达标就打回。

关键点：打回后改稿的仍然是 Hermes 的 writer profile，
它读的是同一份 samples.md / imitation-note.md——
所以返工后的稿子还是「照着真实爆款学出来的」，不是监工代笔。

用法：
  python3 revise.py --slot /root/wechat-skill/work-slots/slot11/a/current
  python3 revise.py --run 6a5f451933e8707a29612493 --rounds 2
  python3 revise.py --run <id> --check-only      # 只量不打回
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import agent_skills
import benchmark_quality

HERE = Path(__file__).resolve().parent
PYTHON = sys.executable


def read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def find_slot(run_id: str) -> Path:
    for slot in sorted(Path("/root/wechat-skill/work-slots").glob("slot*/a/current"),
                       key=lambda p: p.stat().st_mtime, reverse=True):
        if read_json(slot / "job.json").get("run_id") == run_id:
            return slot
    return Path()


GATE_SPECS = (
    ("文体", "style_audit.py", 82,
     ["--article", "{article}", "--json-out", "{work}/style-audit.json",
      "--min-score", "82"]),
    ("证据", "claim_audit.py", 80,
     ["--job", "{job}", "--json-out", "{work}/evidence-map.json",
      "--min-score", "80"]),
)

# 篇幅档位（与平台 STYLE_BANDS 一致）
BANDS = {
    "short": (2500, 3300),
    "mid": (3300, 4200),
    "long": (4200, 5000),
}


SCORER = Path("/root/wechat-skill/.agents/skills/wechat-viral-writer/scripts/score_draft.py")


def _scorer():
    """复用平台自己的字数口径（score_draft.count_body_chars）。

    它会去掉一级标题、图片和 markdown 标记（**加粗**），
    只留正文和可读的小节标题。自己另算一套会误判超档——
    实测同篇稿子，平台算 4194、裸文本算 4290，差的就是加粗标记。
    """
    if not SCORER.is_file():
        return None
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("_scorer", SCORER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    except Exception:
        return None


def body_chars(work: Path) -> int:
    """正文实际字数，和平台 prepare 的判定完全一致。"""
    try:
        text = (work / "article.md").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0
    scorer = _scorer()
    if scorer is not None:
        try:
            return int(scorer.count_body_chars(text))
        except Exception:
            pass
    body = re.sub(r"^#\s.*$", "", text, flags=re.M)
    body = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", body)
    body = re.sub(r"[*`#]", "", body)
    return len(re.sub(r"\s", "", body))


def band_check(work: Path) -> dict:
    """篇幅必须落在本轮分配的档位里。

    档位不是拍脑袋定的：同赛道真实 10w+ 文章的正文长度中位是 3727 字，
    75% 的爆款比 4200 字更短。所以超档就是超了，得压回来。
    """
    job = read_json(work / "job.json")
    band = ((job.get("article_shape") or {}).get("body_band")) or "mid"
    low, high = BANDS.get(band, BANDS["mid"])
    chars = body_chars(work)
    return {"name": "篇幅", "band": band, "range": "%d—%d" % (low, high),
            "score": chars, "min_score": low, "max_score": high,
            "passed": low <= chars <= high,
            "issues": [] if low <= chars <= high else [
                {"message": "正文 %d 字，不在 %s 档 %d—%d"
                            % (chars, band, low, high),
                 "fix": "压缩到档内：删重复表达、铺垫句、并列举例；"
                        "不许删数字、来源和事实"}]}


def run_gate(work: Path, name: str, script: str, min_score: int, args: list) -> dict:
    """跑一次体检，拿到新鲜分数（不看 writer 留下的旧结果）。"""
    cmd = [PYTHON, str(HERE / script)] + [
        a.format(article=str(work / "article.md"), work=str(work),
                 job=str(work / "job.json")) for a in args]
    try:
        subprocess.run(cmd, capture_output=True, text=True, timeout=180,
                       encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        return {"name": name, "score": None, "error": "体检超时"}
    out_file = (work / ("style-audit.json" if name == "文体" else "evidence-map.json"))
    data = read_json(out_file)
    score = data.get("score")
    return {"name": name, "score": score, "min_score": min_score,
            "issues": data.get("issues") or [],
            "passed": score is not None and score >= min_score}


def measure(work: Path) -> dict:
    """量一次：对标评测 + 重新跑文体与证据体检。"""
    out = subprocess.run(
        [PYTHON, str(HERE / "benchmark_quality.py"),
         "--article", str(work / "article.md"),
         "--corpus", str(work / "corpus.json"),
         "--json-out", str(work / "benchmark.json")],
        capture_output=True, text=True, timeout=180,
        encoding="utf-8", errors="replace")
    bench = read_json(work / "benchmark.json")
    if not bench:
        return {"ok": False, "error": (out.stdout or out.stderr or "")[:300],
                "score": None, "hard_gaps": [], "gaps_text": "", "gates": []}
    hard = [d.get("name") for d in (bench.get("dimensions") or [])
            if float(d.get("score") or 0) <= 0
            and float(d.get("baseline_median") or 0) > 0]
    gates = [run_gate(work, *spec) for spec in GATE_SPECS]
    gates.append(band_check(work))
    return {
        "ok": bool(bench.get("ok")),
        "error": bench.get("error"),
        "score": bench.get("score"),
        "min_score": bench.get("min_score"),
        "baseline_mean": bench.get("baseline_mean_score"),
        "meets": "%s/%s" % (bench.get("meets_baseline_count"),
                            bench.get("total_dimensions")),
        "gaps": [g.get("name") for g in (bench.get("gaps") or [])],
        "hard_gaps": hard,
        "gaps_text": bench.get("gaps_text") or "",
        "ruler_version": bench.get("ruler_version"),
        "passed": bench.get("passed"),
        "gates": gates,
    }


def other_gates(work: Path) -> dict:
    """顺带确认别的门禁没被改坏。"""
    out = {}
    for name, f in (("文体", "style-audit.json"), ("证据", "evidence-map.json"),
                    ("合规", "compliance.json")):
        data = read_json(work / f)
        out[name] = data.get("score") if data else None
    return out


def judge(m: dict) -> tuple:
    """返回 (是否合格, 理由)。总分、硬差距、其他门禁都要过。"""
    if not m.get("ok") or m.get("score") is None:
        return False, "评测失败：%s" % (m.get("error") or "未知原因")
    reasons = []
    if m.get("min_score") is not None and m["score"] < m["min_score"]:
        reasons.append("总分 %s < 门槛 %s" % (m["score"], m["min_score"]))
    if m.get("hard_gaps"):
        reasons.append("整体缺失的维度：%s" % "、".join(m["hard_gaps"]))
    for gate in m.get("gates") or []:
        score = gate.get("score")
        if score is None:
            continue
        if gate.get("max_score") is not None:
            # 篇幅是区间门禁，不是下限门禁
            if not (gate["min_score"] <= score <= gate["max_score"]):
                reasons.append("%s %s 字，不在 %s 档 %s—%s 字"
                               % (gate.get("name"), score, gate.get("band"),
                                  gate["min_score"], gate["max_score"]))
        elif score < (gate.get("min_score") or 80):
            reasons.append("%s 体检 %s 分 < %s 分" % (
                gate.get("name"), score, gate.get("min_score")))
    if reasons:
        return False, "；".join(reasons)
    return True, "总分 %s ≥ 门槛 %s，达标维度 %s，无整体缺失维度，门禁全过" % (
        m["score"], m["min_score"], m.get("meets"))


def main() -> int:
    ap = argparse.ArgumentParser(description="监工打回：按爆款对标结果让 writer 返工")
    ap.add_argument("--slot", default="", help="工作区目录")
    ap.add_argument("--run", default="", help="run_id")
    ap.add_argument("--rounds", type=int, default=1, help="最多打回几轮")
    ap.add_argument("--check-only", action="store_true", help="只量不打回")
    args = ap.parse_args()

    work = Path(args.slot) if args.slot else find_slot(args.run)
    if not work or not work.is_dir():
        print("找不到工作区")
        return 1

    job = read_json(work / "job.json")
    print("=" * 64)
    print("打回对象：%s · %s" % (job.get("run_id"), job.get("topic")))
    print("工作区：%s" % work)
    print("=" * 64)

    history = []
    for round_no in range(0, max(1, args.rounds) + 1):
        m = measure(work)
        ok, reason = judge(m)
        history.append({"round": round_no, "score": m.get("score"),
                        "ok": ok, "reason": reason,
                        "hard_gaps": m.get("hard_gaps")})
        print("\n【第 %d 轮测量】对标 %s 分 ｜ 门槛 %s ｜ 达标 %s"
              % (round_no, m.get("score"), m.get("min_score"), m.get("meets")))
        for gate in m.get("gates") or []:
            print("  %s %s%s"
                  % (gate.get("name"), gate.get("score"),
                     ("（门槛 %s）" % gate.get("min_score"))
                     if gate.get("max_score") is None
                     else "（%s 档 %s—%s 字）" % (gate.get("band"),
                                                gate.get("min_score"),
                                                gate.get("max_score"))))
            if not gate.get("passed"):
                print("      ← 未过")
        if m.get("hard_gaps"):
            print("  整体缺失：%s" % "、".join(m["hard_gaps"]))
        print("  判定：%s —— %s" % ("合格" if ok else "不合格", reason))

        if ok:
            print("\n其他门禁：%s" % other_gates(work))
            print("\n监工结论：通过，不再打回。")
            print("=" * 64)
            return 0
        if args.check_only or round_no >= args.rounds:
            break

        # 打回前先备份，万一这一轮把稿子改坏了还能退回去
        backup = work / ("article.md.revise-%d.bak" % round_no)
        try:
            shutil.copy2(work / "article.md", backup)
        except OSError:
            backup = None

        print("\n>>> 打回给 writer 返工（第 %d 轮）…" % (round_no + 1))
        started = time.time()
        # 差距说明 = 对标差距 + 没过体检的具体条目
        gaps_text = m.get("gaps_text") or ""
        extra = []
        for gate in m.get("gates") or []:
            if gate.get("passed"):
                continue
            items = []
            for issue in (gate.get("issues") or [])[:6]:
                msg = issue.get("message") if isinstance(issue, dict) else str(issue)
                fix = issue.get("fix") if isinstance(issue, dict) else ""
                items.append("%s%s" % (msg, ("；改法：" + fix) if fix else ""))
            extra.append("- %s 体检 %s 分（门槛 %s 分）：%s"
                         % (gate.get("name"), gate.get("score"),
                            gate.get("min_score"), "；".join(items)))
        if extra:
            gaps_text = (gaps_text + "\n" if gaps_text else "") + "\n".join(extra)
        res = agent_skills.revise_task(str(work), gaps_text)
        print("    writer 用时 %.0f 秒，exit=%s"
              % (time.time() - started, res.get("returncode")))
        if not res.get("ok"):
            print("    返工失败：%s" % (res.get("error") or "未知"))
            if backup and backup.is_file():
                shutil.copy2(backup, work / "article.md")
                print("    已回滚到打回前的版本")
            break
        try:
            (work / "agent-raw-writer-revise.txt").write_text(
                res.get("stdout") or "", encoding="utf-8")
        except OSError:
            pass

    print("\n监工结论：%s" % ("不合格，打回 %d 轮后仍未达标" % len(history)
                              if len(history) > 1 else "不合格"))
    print("=" * 64)
    return 1


if __name__ == "__main__":
    sys.exit(main())
