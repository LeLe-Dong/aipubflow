#!/usr/bin/env python3
"""监控写作记忆更新后的真实稿件表现；持续退化时自动回滚旧版本。"""
from __future__ import annotations

import argparse
import json
import time
from datetime import datetime
from pathlib import Path

WORK = Path("/root/wechat-skill/work")
SLOTS = Path("/root/wechat-skill/work-slots")
PROFILE_ROOT = WORK
MIN_OUTCOMES = 3
FAILURE_RATE = 2.0 / 3.0


def read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def parse_time(value: str):
    try:
        return datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None


def atomic_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    tmp.replace(path)


def outcome_for(work: Path) -> dict | None:
    job = read_json(work / "job.json")
    if not job or not job.get("run_id"):
        return None
    if job.get("state") not in ("drafted", "pushed", "prepared"):
        return None
    bench = read_json(work / "benchmark.json")
    style = read_json(work / "style-audit.json")
    evidence = read_json(work / "evidence-map.json")
    if not bench or style.get("score") is None:
        return None
    failures = []
    if bench.get("passed") is False:
        failures.append("benchmark")
    if float(style.get("score") or 0) < 82:
        failures.append("style")
    if evidence.get("score") is not None and float(evidence.get("score") or 0) < 80:
        failures.append("evidence")
    return {
        "run_id": job["run_id"],
        "at": job.get("updated_at") or job.get("created_at") or "",
        "benchmark": bench.get("score"),
        "benchmark_passed": bench.get("passed"),
        "style": style.get("score"),
        "evidence": evidence.get("score"),
        "failures": failures,
        "ok": not failures,
    }


def outcomes_since(account: str, activated_at: datetime) -> list:
    dirs = list(SLOTS.glob("slot*/%s/current" % account))
    dirs.append(WORK / account / "current")
    rows = []
    seen = set()
    for work in dirs:
        row = outcome_for(work)
        if not row or row["run_id"] in seen:
            continue
        when = parse_time(row["at"])
        if when is None:
            continue
        # 不同写入来源可能一个带 Z、一个带 +08:00；统一成 UTC 后比较。
        try:
            comparable = when.astimezone(activated_at.tzinfo)
        except ValueError:
            continue
        if comparable < activated_at:
            continue
        seen.add(row["run_id"])
        rows.append(row)
    rows.sort(key=lambda x: x["at"])
    return rows


def latest_previous_profile(profile_path: Path, active: dict) -> tuple[Path | None, dict]:
    candidates = []
    history = profile_path.parent / "profile-history"
    for path in history.glob("profile-*.json"):
        data = read_json(path)
        if not data:
            continue
        try:
            updated = parse_time(data.get("updated_at"))
            current = parse_time(active.get("updated_at"))
        except ValueError:
            continue
        if updated is None or current is None or updated >= current:
            continue
        candidates.append((updated, path, data))
    if not candidates:
        return None, {}
    _, path, data = max(candidates, key=lambda x: x[0])
    return path, data


def review(account: str) -> dict:
    account = "".join(ch for ch in (account or "a").lower()
                      if ch.isalnum() or ch in "_-") or "a"
    profile_path = PROFILE_ROOT / account / "learning" / "profile.json"
    active = read_json(profile_path)
    result = {"ok": True, "account": account, "action": "keep",
              "profile": str(profile_path), "active_policy": active.get("policy_version")}
    if not active:
        result.update(action="bootstrap",
                      reason="账号尚无写作记忆，交给本轮训练建立")
        return result
    activated = parse_time(active.get("updated_at"))
    if activated is None:
        result.update(ok=False, error="写作记忆更新时间不可解析")
        return result
    outcomes = outcomes_since(account, activated)
    recent = outcomes[-MIN_OUTCOMES:]
    result["outcomes"] = outcomes
    result["sample_size"] = len(recent)
    if len(recent) < MIN_OUTCOMES:
        result["reason"] = "更新后完成稿不足 %d 篇，暂不判定" % MIN_OUTCOMES
        return result

    failed = sum(1 for x in recent if not x["ok"])
    rate = failed / float(len(recent))
    result["failure_rate"] = round(rate, 3)
    if rate < FAILURE_RATE:
        result["reason"] = "最近 %d 篇失败率 %.0f%%，未触及回滚线" % (
            len(recent), rate * 100)
        return result

    backup, previous = latest_previous_profile(profile_path, active)
    if not backup or int(previous.get("policy_version") or 1) < 2:
        result["reason"] = "退化比例超线，但没有可安全回滚的 v2 旧版本"
        return result

    stamp = time.strftime("%Y%m%d-%H%M%S")
    bad_copy = profile_path.parent / "profile-history" / (
        "rolled-back-active-%s.json" % stamp)
    atomic_json(bad_copy, active)
    atomic_json(profile_path, previous)
    event = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "account": account,
        "action": "rollback",
        "failed": failed,
        "sample_size": len(recent),
        "failure_rate": rate,
        "restored_from": str(backup),
        "bad_profile_copy": str(bad_copy),
    }
    with (profile_path.parent / "rollback-events.jsonl").open(
            "a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, ensure_ascii=False) + "\n")
    result.update(ok=True, **event)
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description="检查写作记忆是否持续退化并自动回滚")
    ap.add_argument("--account", default="a")
    args = ap.parse_args()
    result = review(args.account)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
