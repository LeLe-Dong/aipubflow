#!/usr/bin/env python3
"""Run the writer role in an isolated shadow copy for backend comparison."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
import uuid
from pathlib import Path

import agent_runner
import app

SHADOW_ROOT = Path("/root/wechat-skill/work-shadow")
REPORT_KEYS = (
    "style-audit.json",
    "evidence-map.json",
    "benchmark.json",
    "originality.json",
    "visual-audit.json",
    "reviewer.log",
    "compliance.json",
)


def read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")


def execution_error(invocation: dict) -> str:
    """Extract the most useful provider/runtime error from Codex JSONL."""
    path = Path(invocation.get("events_file") or "")
    if not path.is_file():
        return ""
    messages = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") not in ("error", "turn.failed"):
            continue
        value = event.get("message") or event.get("error") or ""
        if isinstance(value, dict):
            value = value.get("message") or value
        messages.append(str(value)[:500])
    return messages[-1] if messages else ""


def metrics(path: Path) -> dict:
    out = {}
    for name in REPORT_KEYS:
        data = read_json(path / name)
        if not data:
            continue
        out[name] = {
            key: data.get(key)
            for key in ("status", "ok", "score", "min_score", "reason",
                        "blocking", "total_dimensions", "meets_baseline_count")
            if key in data
        }
    growth = read_json(path / "growth.json")
    if growth:
        out["growth.json"] = {
            "status": growth.get("status"),
            "ok": growth.get("ok"),
            "titles": len(growth.get("titles") or []),
            "cover_lines": len(growth.get("cover_lines") or []),
        }
    cover = read_json(path / "cover" / "cover.json")
    if cover:
        out["cover.json"] = {
            "backend": cover.get("backend"),
            "source": cover.get("source"),
            "ai_generated": cover.get("ai_generated"),
        }
    image_dir = path / "imgs"
    if image_dir.is_dir():
        out["image_count"] = sum(1 for item in image_dir.iterdir()
                                 if item.is_file() and item.suffix.lower()
                                 in (".png", ".jpg", ".jpeg", ".webp"))
    return out


def acceptance(shadow_metrics: dict, baseline_metrics: dict) -> dict:
    """Compare text quality and visual delivery against the Hermes baseline."""
    text_problems = []
    media_problems = []
    comparisons = {}
    thresholds = {
        "style-audit.json": 82,
        "evidence-map.json": 80,
        "visual-audit.json": 80,
    }
    for name, minimum in thresholds.items():
        value = (shadow_metrics.get(name) or {}).get("score")
        if not isinstance(value, (int, float)):
            target = media_problems if name == "visual-audit.json" else text_problems
            target.append("%s 缺少分数" % name)
            continue
        comparisons[name] = {
            "score": value,
            "minimum": minimum,
            "baseline": (baseline_metrics.get(name) or {}).get("score"),
        }
        if value < minimum:
            target = media_problems if name == "visual-audit.json" else text_problems
            target.append("%s %.1f < %d" % (name, value, minimum))
        baseline = (baseline_metrics.get(name) or {}).get("score")
        if isinstance(baseline, (int, float)) and value < baseline:
            target = media_problems if name == "visual-audit.json" else text_problems
            target.append("%s %.1f < 基线 %.1f" % (name, value, baseline))

    benchmark = shadow_metrics.get("benchmark.json") or {}
    score = benchmark.get("score")
    minimum = benchmark.get("min_score")
    if not isinstance(score, (int, float)) or not isinstance(minimum, (int, float)):
        text_problems.append("benchmark.json 缺少分数或门槛")
    else:
        comparisons["benchmark.json"] = {
            "score": score,
            "minimum": minimum,
            "baseline": (baseline_metrics.get("benchmark.json") or {}).get("score"),
        }
        if score < minimum:
            text_problems.append("benchmark %.1f < 门槛 %.1f" % (score, minimum))
        baseline = (baseline_metrics.get("benchmark.json") or {}).get("score")
        if isinstance(baseline, (int, float)) and score < baseline:
            text_problems.append("benchmark %.1f < 基线 %.1f" % (score, baseline))

    originality = (shadow_metrics.get("originality.json") or {}).get("status")
    if originality != "ok":
        text_problems.append("原创性审计未通过：%s" % (originality or "missing"))
    image_count = shadow_metrics.get("image_count")
    if not isinstance(image_count, int) or not 5 <= image_count <= 8:
        media_problems.append("插图数量 %s 不在 5—8" % (
            image_count if image_count is not None else "missing"))
    return {
        "ok": not text_problems and not media_problems,
        "text_ok": not text_problems,
        "media_ok": not media_problems,
        "text_problems": text_problems,
        "media_problems": media_problems,
        "problems": text_problems + media_problems,
        "comparisons": comparisons,
    }


def prepare_shadow(source: Path, label: str) -> tuple[Path, str]:
    source = source.resolve()
    job_path = source if source.is_file() else source / "job.json"
    if not job_path.is_file():
        raise ValueError("没有 job.json：%s" % source)
    source = job_path.parent
    run_id = "shadow-%s-%s" % (
        time.strftime("%Y%m%d-%H%M%S"), uuid.uuid4().hex[:8])
    destination = SHADOW_ROOT / (label or source.name) / run_id
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source, destination, symlinks=True)

    job = read_json(destination / "job.json")
    original_run = job.get("run_id") or ""
    job["run_id"] = run_id
    job["shadow_of"] = original_run
    job["shadow_label"] = label or source.name
    job["job_dir"] = str(destination)
    write_json(destination / "job.json", job)

    baseline = destination / "shadow-baseline"
    baseline.mkdir(exist_ok=True)
    article = destination / "article.md"
    if article.is_file():
        shutil.copy2(article, baseline / "article.md")
        article.unlink()
    for name in REPORT_KEYS:
        old = destination / name
        if old.is_file():
            shutil.copy2(old, baseline / name)
    return destination, run_id


def run_one(source: Path, backend: str, timeout: int, label: str = "") -> dict:
    started = time.time()
    result = {
        "source": str(source.resolve()),
        "label": label or source.name,
        "backend": backend,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "ok": False,
    }
    try:
        shadow, run_id = prepare_shadow(source, result["label"])
    except Exception as exc:
        result["error"] = str(exc)[:300]
        result["elapsed_s"] = round(time.time() - started, 1)
        return result

    result["shadow_dir"] = str(shadow)
    result["shadow_run_id"] = run_id
    baseline = metrics(shadow / "shadow-baseline")
    job = read_json(shadow / "job.json")
    prompt = app.writer_prompt_for_job(shadow, job)

    old_backend = os.environ.get("AGENT_BACKEND_WRITER")
    os.environ["AGENT_BACKEND_WRITER"] = backend
    try:
        run = agent_runner.run(
            "writer", prompt, list(app.EDITORIAL_SKILLS),
            timeout=timeout, cwd="/root", reasoning="medium",
        )
    finally:
        if old_backend is None:
            os.environ.pop("AGENT_BACKEND_WRITER", None)
        else:
            os.environ["AGENT_BACKEND_WRITER"] = old_backend

    shadow_metrics = metrics(shadow) if run.get("ok") else {}
    provider_error = execution_error({
        "events_file": run.get("events_file") or "",
    })
    if run.get("ok"):
        verdict = acceptance(shadow_metrics, baseline)
    else:
        verdict = {
            "ok": False,
            "text_ok": False,
            "media_ok": False,
            "text_problems": ["agent 执行失败"],
            "media_problems": ["agent 执行失败"],
            "problems": ["agent 执行失败"],
            "comparisons": {},
        }
    result.update({
        "ok": bool(run.get("ok")),
        "accepted": bool(run.get("ok")) and verdict["ok"],
        "text_accepted": bool(run.get("ok")) and verdict["text_ok"],
        "media_accepted": bool(run.get("ok")) and verdict["media_ok"],
        "acceptance": verdict,
        "provider_error": provider_error,
        "run": {
            key: run.get(key)
            for key in ("returncode", "ms", "error", "backend", "events_file",
                        "last_message_file", "trace")
            if key in run
        },
        "baseline_metrics": baseline,
        "shadow_metrics": shadow_metrics,
        "elapsed_s": round(time.time() - started, 1),
    })
    report = shadow / "shadow-result.json"
    write_json(report, result)
    result["report"] = str(report)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(
        description="在任务副本中运行 writer 后端，不影响生产工作区")
    parser.add_argument("--job", action="append", required=True,
                        help="历史任务目录或 job.json，可重复传入")
    parser.add_argument("--backend", default="codex", choices=("hermes", "codex"))
    parser.add_argument("--label", default="writer-shadow")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--timeout", type=int, default=2400)
    parser.add_argument("--check-only", action="store_true",
                        help="只检查后端和输入，不复制或调用模型")
    args = parser.parse_args()

    sources = [Path(value) for value in args.job][:max(1, args.limit)]
    for source in sources:
        job_path = source if source.is_file() else source / "job.json"
        if not job_path.is_file():
            print(json.dumps({"ok": False, "error": "缺少 job.json",
                              "source": str(source)}, ensure_ascii=False))
            return 2

    old_backend = os.environ.get("AGENT_BACKEND_WRITER")
    os.environ["AGENT_BACKEND_WRITER"] = args.backend
    try:
        check = agent_runner.preflight("writer")
    finally:
        if old_backend is None:
            os.environ.pop("AGENT_BACKEND_WRITER", None)
        else:
            os.environ["AGENT_BACKEND_WRITER"] = old_backend
    if not check["ok"]:
        print(json.dumps({"ok": False, "preflight": check,
                          "samples": len(sources)}, ensure_ascii=False, indent=2))
        return 1
    if args.check_only:
        print(json.dumps({"ok": True, "preflight": check,
                          "samples": len(sources)}, ensure_ascii=False, indent=2))
        return 0

    results = []
    for index, source in enumerate(sources, 1):
        result = run_one(
            source, args.backend, args.timeout,
            label="%s-%02d" % (args.label, index),
        )
        results.append(result)
        print(json.dumps(result, ensure_ascii=False), flush=True)
        error = (result.get("provider_error") or "") + " " + (
            (result.get("run") or {}).get("error") or "")
        if "Insufficient Balance" in error or "402 Payment Required" in error:
            print(json.dumps({
                "ok": False,
                "stopped": "DeepSeek 余额不足，已停止后续样本",
                "completed_samples": index,
            }, ensure_ascii=False), flush=True)
            break
    summary = {
        "ok": bool(results) and all(item.get("ok") for item in results),
        "samples": len(results),
        "executed": sum(1 for item in results if item.get("ok")),
        "text_accepted": sum(1 for item in results if item.get("text_accepted")),
        "media_accepted": sum(1 for item in results if item.get("media_accepted")),
        "accepted": sum(1 for item in results if item.get("accepted")),
        "failed": sum(1 for item in results if not item.get("ok")),
        "results": [
            {"label": item["label"], "ok": item["ok"],
             "accepted": item.get("accepted"),
             "text_accepted": item.get("text_accepted"),
             "media_accepted": item.get("media_accepted"),
             "elapsed_s": item.get("elapsed_s"), "report": item.get("report")}
            for item in results
        ],
    }
    summary["ok"] = bool(results) and all(
        item.get("accepted") for item in results)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
