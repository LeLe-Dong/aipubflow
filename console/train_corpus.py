#!/usr/bin/env python3
"""用同赛道高表现好文章训练账号的写作记忆。

链路：
  1. corpus.collect()      取同赛道爆款文章正文全文（红狐高表现榜单）
  2. 挑出「值得学」的若干篇   按相关性 / 阅读量 / 正文长度筛掉水货
  3. learn_style.py        把这些正文喂给账号写作记忆，只沉淀编辑方法

为什么不直接把正文塞进提示词：那会变成抄。learn_style.py 只提取结构、节奏、
信息组织和证据用法，prompt 里明确禁止复制句子、标题和作者人设。

默认按账号节流：24 小时内最多训练一次，避免每篇文章都重训一遍。
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import corpus  # noqa: E402
import learning_quality as lq  # noqa: E402

WORK = Path("/root/wechat-skill/work")
DATA = Path("/root/content-console/data/training")
PYTHON = sys.executable or "/usr/bin/python3"
TRAIN_INTERVAL = 24 * 3600
FAILED_ATTEMPT_INTERVAL = 6 * 3600
LEARNING_LOCK_ENV = "CONTENT_CONSOLE_LEARNING_LOCK_HELD"


def account_dir(account: str) -> Path:
    return DATA / account


def due(account: str, force: bool = False) -> bool:
    if force:
        return True
    marker = account_dir(account) / "last-train.json"
    try:
        last = json.loads(marker.read_text(encoding="utf-8")).get("at") or 0
    except (OSError, ValueError):
        return True
    return (time.time() - float(last)) > TRAIN_INTERVAL


def _attempt_path(account: str) -> Path:
    return account_dir(account) / "last-attempt.json"


def _can_attempt(account: str, force: bool = False) -> bool:
    """失败尝试也节流，避免每建一篇任务就重复打外部接口。"""
    if force:
        return True
    try:
        last = float((lq.read_json(_attempt_path(account), {}) or {}).get("at") or 0)
    except (TypeError, ValueError):
        last = 0
    return time.time() - last >= FAILED_ATTEMPT_INTERVAL


def _append_history(path: Path, row: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def _load_input(path: str) -> list:
    if not path:
        return []
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return list(data.get("articles") or []) if isinstance(data, dict) else []


def _query_variants(vertical: str, keywords: str, day: str) -> list:
    """生成少量轮转查询，避免每天永远只看到同一批顶部文章。"""
    base = [x.strip() for x in re.split(r"[,，\s]+", keywords or "") if x.strip()]
    strong, _ = corpus.terms_for(vertical)
    compounds = [x for x in base + strong if len(x) >= 3]
    out = []
    if not compounds:
        return out
    seed = int(hashlib.sha1((vertical + "|" + day).encode("utf-8")).hexdigest()[:8], 16)
    for offset in range(min(4, len(compounds))):
        first = compounds[(seed + offset) % len(compounds)]
        second = compounds[(seed + offset + 3) % len(compounds)]
        query = first if first == second else first + "," + second
        if query not in out:
            out.append(query)
    return out[:2]


def _merge_articles(groups: list) -> list:
    best = {}
    for data in groups:
        for item in (data.get("articles") or []):
            verdict = lq.assess_source(item)
            key = verdict["fingerprint"]
            old = best.get(key)
            if old is None or verdict["quality_score"] > old[0]:
                best[key] = (verdict["quality_score"], item)
    return [x[1] for x in sorted(
        best.values(), key=lambda row: (-row[0], -float(row[1].get("reads") or 0)))]


def _backup_profile(profile_path: Path, stamp: str) -> str:
    if not profile_path.is_file():
        return ""
    try:
        text = profile_path.read_text(encoding="utf-8")
        data = json.loads(text)
        if not isinstance(data, dict):
            return ""
        out = profile_path.parent / "profile-history" / (
            "profile-%s.json" % stamp)
        out.parent.mkdir(parents=True, exist_ok=True)
        lq.atomic_json(out, data)
        for old in sorted(out.parent.glob("profile-*.json"),
                          key=lambda p: p.stat().st_mtime, reverse=True)[12:]:
            try:
                old.unlink()
            except OSError:
                pass
        return str(out)
    except (OSError, ValueError):
        return ""


def main() -> int:
    ap = argparse.ArgumentParser(description="用同赛道好文章训练账号写作记忆")
    ap.add_argument("--account", default="a")
    ap.add_argument("--vertical", default="pet")
    ap.add_argument("--keywords", default="")
    ap.add_argument("--limit", type=int, default=6, help="最多学几篇")
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--force", action="store_true", help="忽略 24 小时节流")
    ap.add_argument("--input-corpus", default="",
                    help="当前任务已抓到的 corpus.json，优先复用")
    ap.add_argument("--check-variants", action="store_true",
                    help="主查询不够时轮转追加两个查询")
    ap.add_argument("--timeout", type=int, default=240)
    args = ap.parse_args()

    account = "".join(ch for ch in (args.account or "a").lower()
                      if ch.isalnum() or ch in "_-") or "a"

    summary = {"ok": False, "account": account, "vertical": args.vertical,
               "skipped": None, "samples": 0, "articles": 0,
               "policy_version": lq.POLICY_VERSION}

    if not due(account, args.force):
        summary["skipped"] = "24 小时内已有成功学习"
        summary["ok"] = True
        print(json.dumps(summary, ensure_ascii=False))
        return 0
    if not _can_attempt(account, args.force):
        summary["skipped"] = "6 小时内已尝试过，未重复请求数据源"
        summary["ok"] = True
        print(json.dumps(summary, ensure_ascii=False))
        return 0

    if not corpus.available():
        summary["error"] = "未配置 REDFOX_API_KEY"
        print(json.dumps(summary, ensure_ascii=False))
        return 0

    stamp = time.strftime("%Y%m%d-%H%M%S")
    attempt = {
        "at": time.time(),
        "at_local": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "account": account,
        "vertical": args.vertical,
        "policy_version": lq.POLICY_VERSION,
    }
    out_dir = account_dir(account)
    out_dir.mkdir(parents=True, exist_ok=True)
    learning_dir = WORK / account / "learning"
    learning_dir.mkdir(parents=True, exist_ok=True)
    lock_path = learning_dir / ".train.lock"
    try:
        lock_file = lock_path.open("a+")
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        summary.update(ok=True, skipped="同一账号已有一个学习任务在运行")
        print(json.dumps(summary, ensure_ascii=False))
        return 0
    except OSError as exc:
        summary["error"] = "无法建立学习锁：%s" % str(exc)[:120]
        print(json.dumps(summary, ensure_ascii=False))
        return 0
    groups = []
    input_articles = _load_input(args.input_corpus)
    if input_articles:
        groups.append({"ok": True, "articles": input_articles})

    data = corpus.collect(args.vertical, args.keywords, args.days, limit=24)
    if data.get("ok"):
        groups.append(data)
    elif not groups:
        summary["error"] = data.get("error") or "取数失败"
        lq.atomic_json(_attempt_path(account), {**attempt, **summary})
        print(json.dumps(summary, ensure_ascii=False))
        return 0

    registry_path = out_dir / "source-registry.json"
    registry = lq.load_registry(registry_path)
    profile_path = WORK / account / "learning" / "profile.json"
    previous = lq.read_json(profile_path, {})
    first_selection = lq.select_training_samples(
        _merge_articles(groups), registry, previous,
        limit=max(1, args.limit),
        allow_policy_upgrade=int(previous.get("policy_version") or 1) < lq.POLICY_VERSION)

    # 主查询没凑够新来源时，轮转两个相关词。成功或失败都只记一次来源尝试。
    if args.check_variants and not first_selection["ok"]:
        for query in _query_variants(args.vertical, args.keywords,
                                     time.strftime("%Y-%m-%d")):
            try:
                extra = corpus.collect(args.vertical, query, args.days, limit=24)
            except Exception:
                continue
            if extra.get("ok"):
                groups.append(extra)

    articles = _merge_articles(groups)
    selection = lq.select_training_samples(
        articles, registry, previous, limit=max(1, args.limit),
        allow_policy_upgrade=int(previous.get("policy_version") or 1) < lq.POLICY_VERSION)
    chosen = selection["samples"]
    summary["articles"] = len(articles)
    summary["samples"] = len(chosen)
    summary["eligible"] = selection["eligible_count"]
    summary["sources"] = selection["source_count"]
    summary["rejected"] = selection["rejected"][:12]
    summary["policy_upgrade"] = selection["policy_upgrade"]
    if not selection["ok"]:
        summary["ok"] = True
        summary["skipped"] = selection["reason"]
        lq.atomic_json(_attempt_path(account), {**attempt, **summary})
        _append_history(out_dir / "training-history.jsonl", {
            **attempt, "result": "skipped", "reason": selection["reason"],
            "eligible": len(articles), "rejected": selection["rejected"][:24],
        })
        print(json.dumps(summary, ensure_ascii=False))
        return 0

    corpus_file = out_dir / ("corpus-%s.json" % stamp)
    payload = [{"name": row["title"], "text": row["item"].get("text") or ""}
               for row in chosen]
    corpus_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    backup = _backup_profile(profile_path, stamp)
    cmd = [PYTHON, str(HERE / "learn_style.py"),
           "--account", account,
           "--references-file", str(corpus_file),
           "--timeout", str(args.timeout)]
    try:
        env = dict(os.environ)
        env[LEARNING_LOCK_ENV] = "1"
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=args.timeout + 60, env=env)
    except subprocess.TimeoutExpired:
        summary["error"] = "训练超时"
        attempt.update({"result": "failed", **summary})
        lq.atomic_json(_attempt_path(account), attempt)
        _append_history(out_dir / "training-history.jsonl", attempt)
        print(json.dumps(summary, ensure_ascii=False))
        return 0

    result = {}
    for line in reversed((proc.stdout or "").splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            result = json.loads(line)
            break
        except ValueError:
            continue
    summary["ok"] = bool(result.get("ok"))
    summary["error"] = result.get("error")
    summary["profile"] = result.get("profile")
    summary["reference_count"] = result.get("reference_count")
    summary["learning_engine"] = result.get("learning_engine")
    summary["samples_used"] = [
        {"name": row["title"], "author": row["author"],
         "reads": row["reads"], "chars": row["chars"],
         "quality_score": row["quality_score"],
         "original": row["original"]} for row in chosen]
    if summary["ok"]:
        profile = lq.read_json(profile_path, {})
        safe, reason = lq.profile_is_safe(profile)
        if not safe:
            summary["ok"] = False
            summary["error"] = "新写作记忆验收失败：" + reason
            if backup:
                try:
                    Path(backup).replace(profile_path)
                except OSError:
                    pass
            lq.atomic_json(_attempt_path(account), {**attempt, **summary})
            print(json.dumps(summary, ensure_ascii=False))
            return 0

        registry = lq.merge_registry(registry, chosen, stamp)
        lq.atomic_json(registry_path, registry)
        summary["reference_count"] = registry["unique_count"]
        profile["policy_version"] = lq.POLICY_VERSION
        profile["unique_reference_count"] = registry["unique_count"]
        profile["reference_count"] = registry["unique_count"]
        profile["reference_names"] = [
            row.get("title") for row in sorted(
                registry["sources"].values(),
                key=lambda x: str(x.get("last_seen") or ""), reverse=True
            )[:20] if row.get("title")
        ]
        profile["learning"] = {
            "policy_version": lq.POLICY_VERSION,
            "last_batch": stamp,
            "new_samples": len(chosen),
            "new_sources": selection["source_count"],
            "unique_sources": registry["unique_count"],
            "previous_profile_backup": backup,
            "quality_floor": lq.MIN_READS,
            "minimum_new_samples": lq.MIN_NEW_ARTICLES,
        }
        lq.atomic_json(profile_path, profile)
        lq.atomic_json(out_dir / "last-train.json", {
            "at": time.time(),
            "samples": len(chosen),
            "corpus_file": str(corpus_file),
            "policy_version": lq.POLICY_VERSION,
            "unique_sources": registry["unique_count"],
        })
        # 留一份人看的语料清单，方便核对「学到的是不是好文章」
        lines = [
            "# 本轮写作学习样本（策略 v%d）" % lq.POLICY_VERSION,
            "",
            "- 合格来源 %d 篇，实际进入学习 %d 篇，覆盖 %d 个公众号"
            % (selection["eligible_count"], len(chosen), selection["source_count"]),
            "- 长期记忆中的唯一来源数：%d" % registry["unique_count"],
            "- 最低阅读量：%s；至少 %d 篇新文章、%d 个来源"
            % (lq.MIN_READS, lq.MIN_NEW_ARTICLES, lq.MIN_NEW_SOURCES),
            "",
        ]
        for i, row in enumerate(chosen, 1):
            lines += [
                "## %d. %s" % (i, row["title"]), "",
                "- 公众号：%s ｜ 阅读：%s ｜ 正文：%d 字 ｜ 质量分：%.1f"
                % (row["author"] or "-", row["reads"], row["chars"],
                   row["quality_score"]),
            ]
            if row["url"]:
                lines.append("- 原文：%s" % row["url"])
            lines.append("")
        (out_dir / ("corpus-%s.md" % stamp)).write_text(
            "\n".join(lines) + "\n", encoding="utf-8")
        attempt.update({"result": "trained", **summary})
        lq.atomic_json(_attempt_path(account), attempt)
        _append_history(out_dir / "training-history.jsonl", attempt)
    else:
        attempt.update({"result": "failed", **summary})
        lq.atomic_json(_attempt_path(account), attempt)
        _append_history(out_dir / "training-history.jsonl", attempt)
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if summary["ok"] else 0


if __name__ == "__main__":
    sys.exit(main())
