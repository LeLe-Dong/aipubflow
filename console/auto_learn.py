#!/usr/bin/env python3
"""每日检查各公众号账号的新范文，并只在通过质量门槛时更新写作记忆。"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import learning_guard

HERE = Path(__file__).resolve().parent
ACCOUNTS = Path("/root/wechat-skill/wechat-accounts.json")
STATUS = HERE / "data" / "auto-learn-status.json"
PYTHON = sys.executable or "/usr/bin/python3"


def read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def atomic_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    tmp.replace(path)


def main() -> int:
    raw = read_json(ACCOUNTS)
    accounts = raw.get("accounts") if isinstance(raw.get("accounts"), dict) else raw
    if not isinstance(accounts, dict):
        print(json.dumps({"ok": False, "error": "账号配置格式错误"},
                         ensure_ascii=False))
        return 1
    results = {}
    ok = True
    for alias, config in accounts.items():
        if not isinstance(config, dict):
            continue
        vertical = str(config.get("vertical") or "pet").strip()
        guard = learning_guard.review(alias)
        cmd = [PYTHON, str(HERE / "train_corpus.py"),
               "--account", alias, "--vertical", vertical, "--check-variants"]
        started = time.time()
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
            payload = {}
            for line in reversed((proc.stdout or "").splitlines()):
                if line.strip().startswith("{"):
                    try:
                        payload = json.loads(line)
                        break
                    except ValueError:
                        continue
            if not payload:
                payload = {
                    "ok": False,
                    "error": ((proc.stdout or "") + (proc.stderr or ""))[-500:],
                }
        except subprocess.TimeoutExpired:
            payload = {"ok": False, "error": "自动学习超时"}
        except Exception as exc:
            payload = {"ok": False, "error": str(exc)[:240]}
        payload["ms"] = int((time.time() - started) * 1000)
        payload["guard"] = guard
        results[alias] = payload
        # 没有新样本属于正常的“不学习”，不是服务失败。
        if ((not payload.get("ok") and not payload.get("skipped"))
                or not guard.get("ok")):
            ok = False
    report = {
        "ok": ok,
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "accounts": results,
    }
    atomic_json(STATUS, report)
    print(json.dumps(report, ensure_ascii=False))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
