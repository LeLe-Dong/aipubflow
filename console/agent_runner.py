#!/usr/bin/env python3
"""Agent runtime adapter for Hermes and Codex CLI.

The content pipeline keeps one stable result contract while the execution engine
can be selected per role. Hermes remains the production default. Codex is an
opt-in backend and uses isolated role workspaces so its skill discovery cannot
mix writer skills into researcher tasks.
"""
from __future__ import annotations

import json
import os
import re
import signal
import sqlite3
import subprocess
import threading
import time
import uuid
from pathlib import Path

HERMES = os.environ.get("HERMES_BIN") or "/root/.local/bin/hermes"
CODEX = os.environ.get("CODEX_BIN") or "/usr/local/bin/codex"
CODEX_HOME = Path(os.environ.get("CODEX_HOME") or "/root/.codex")
CODEX_ROLE_ROOT = Path(os.environ.get("CODEX_ROLE_ROOT") or "/root/codex-agents")
HERMES_MODEL = os.environ.get("HERMES_MODEL") or "deepseek-flash"
HERMES_PROVIDER = os.environ.get("HERMES_PROVIDER") or "deepseek"
CODEX_MODEL = "deepseek-flash"
DEEPSEEK_ONLY = (os.environ.get("DEEPSEEK_ONLY") or "1").strip().lower() not in (
    "0", "false", "off", "no")
PROFILE_ROOT = Path(os.environ.get("HERMES_PROFILE_ROOT") or "/root/.hermes/profiles")
EVENT_ROOT = Path(os.environ.get("AGENT_EVENT_ROOT") or "/root/content-console/logs/agents")
ROLES = ("writer", "researcher", "reviewer", "operator", "style_coach",
         "illustrator")
BACKENDS = ("hermes", "codex")
ROLE_PROFILES = {"style_coach": "writer"}

# Any path below proves that a skill's executable workflow was actually used,
# rather than only appearing in the skill catalog.
SKILL_NEEDLES = {
    "wechat-write": (
        "skills/redfox/wechat-write",
        ".agents/skills/wechat-write",
    ),
    "wechat-10w-hot": (
        "skills/redfox/wechat-10w-hot",
        ".agents/skills/wechat-10w-hot",
    ),
    "wechat-title": (
        "skills/redfox/wechat-title",
        ".agents/skills/wechat-title",
    ),
    "wechat-cover": (
        "skills/redfox/wechat-cover",
        ".agents/skills/wechat-cover",
    ),
    "wechat-prohibited-word": (
        "skills/redfox/wechat-prohibited-word",
        ".agents/skills/wechat-prohibited-word",
    ),
    "wechat-account-analyzer": (
        "skills/redfox/wechat-account-analyzer",
        ".agents/skills/wechat-account-analyzer",
    ),
}


def backend_for(role: str) -> str:
    """Return the configured backend for a role.

    AGENT_BACKEND is the global default. AGENT_BACKEND_<ROLE> overrides it.
    Unknown values fail closed instead of silently selecting a different engine.
    """
    if role not in ROLES:
        raise ValueError("未知 agent role：%s" % role)
    if DEEPSEEK_ONLY:
        return "codex"
    key = "AGENT_BACKEND_" + role.upper()
    default = "codex" if role == "illustrator" else "hermes"
    value = (os.environ.get(key) or os.environ.get("AGENT_BACKEND")
             or default).strip().lower()
    aliases = {"mini": "hermes", "hermes-agent": "hermes", "codex-cli": "codex"}
    value = aliases.get(value, value)
    if value not in BACKENDS:
        raise ValueError("%s=%s 不受支持，只能是 hermes 或 codex" % (key, value))
    return value


def codex_workspace(role: str) -> Path:
    specific = os.environ.get("CODEX_WORKDIR_" + role.upper())
    return Path(specific or CODEX_ROLE_ROOT / role)


def codex_profile(role: str) -> Path:
    return CODEX_HOME / (role + ".config.toml")


def profile_for(role: str) -> str:
    return ROLE_PROFILES.get(role, role)


def deepseek_key_present() -> bool:
    if (os.environ.get("DEEPSEEK_API_KEY") or "").strip():
        return True
    path = CODEX_HOME / "deepseek.env"
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line.startswith("DEEPSEEK_API_KEY="):
                value = line.split("=", 1)[1].strip().strip("\"'")
                return bool(value and "replace-with" not in value)
    except OSError:
        pass
    return False


def preflight(role: str) -> dict:
    backend = backend_for(role)
    out = {
        "ok": True,
        "role": role,
        "backend": backend,
        "error": None,
    }
    if backend == "hermes":
        out["binary"] = HERMES
        out["model"] = HERMES_MODEL
        if not Path(HERMES).is_file():
            out.update(ok=False, error="Hermes 可执行文件不存在：%s" % HERMES)
        return out

    workspace = codex_workspace(role)
    profile = codex_profile(role)
    out.update({
        "binary": CODEX,
        "model": CODEX_MODEL,
        "workspace": str(workspace),
        "profile_file": str(profile),
        "deepseek_key": deepseek_key_present(),
    })
    if not Path(CODEX).is_file():
        out.update(ok=False, error="Codex 可执行文件不存在：%s" % CODEX)
    elif not profile.is_file():
        out.update(ok=False, error="Codex profile 不存在：%s" % profile)
    elif not workspace.is_dir():
        out.update(ok=False, error="Codex role 工作区不存在：%s" % workspace)
    elif not out["deepseek_key"]:
        out.update(ok=False, error="DEEPSEEK_API_KEY 尚未配置")
    return out


def _agent_paths(role: str) -> tuple[Path, Path]:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    run_dir = EVENT_ROOT / role / ("%s-%s" % (stamp, uuid.uuid4().hex[:8]))
    run_dir.mkdir(parents=True, exist_ok=True)
    return run_dir / "events.jsonl", run_dir / "last-message.txt"


def prepare(role: str, prompt: str, skills: list, reasoning: str = "medium",
            cwd: str = "/root", event_root: Path | None = None,
            last_message_path: Path | None = None) -> dict:
    """Build a subprocess invocation without starting it."""
    backend = backend_for(role)
    env = os.environ.copy()
    env.setdefault("PYTHONUNBUFFERED", "1")
    if backend == "hermes":
        cmd = [
            HERMES, "-p", profile_for(role),
            "--provider", HERMES_PROVIDER,
            "--model", HERMES_MODEL,
            "--reasoning", reasoning,
            "--skills", ",".join(skills or []),
            "-z", prompt,
        ]
        return {
            "role": role,
            "backend": backend,
            "cmd": cmd,
            "cwd": cwd,
            "env": env,
            "events_file": None,
            "last_message_file": None,
        }

    if event_root:
        run_dir = Path(event_root)
        run_dir.mkdir(parents=True, exist_ok=True)
        events_file = run_dir / "events.jsonl"
        default_last = run_dir / "last-message.txt"
    else:
        events_file, default_last = _agent_paths(role)
    last_file = Path(last_message_path) if last_message_path else default_last
    last_file.parent.mkdir(parents=True, exist_ok=True)
    selected = ", ".join(skills or [])
    contract = (
        "本次只允许使用当前角色工作区预装的 skill。"
        + ("优先技能：%s。" % selected if selected else "")
        + "不要读取或套用其他角色目录下的 skill；不要修改 /root/content-console "
          "下的代码；只写入任务目录或 prompt 明确指定的产物。\n\n"
    )
    cmd = [
        CODEX, "exec",
        "-p", role,
        "-m", CODEX_MODEL,
        "-C", str(codex_workspace(role)),
        "--dangerously-bypass-approvals-and-sandbox",
        "--skip-git-repo-check",
        "--json",
        "-o", str(last_file),
        contract + prompt,
    ]
    return {
        "role": role,
        "backend": backend,
        "cmd": cmd,
        "cwd": str(codex_workspace(role)),
        "env": env,
        "events_file": events_file,
        "last_message_file": last_file,
    }


def launch(invocation: dict, stdout) -> subprocess.Popen:
    """Start an invocation in its own process group."""
    return subprocess.Popen(
        invocation["cmd"],
        stdout=stdout,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        text=True,
        cwd=invocation["cwd"],
        env=invocation["env"],
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )


def _provider_error(events_file: str | None) -> str:
    path = Path(events_file) if events_file else None
    if not path or not path.is_file():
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


def execute(invocation: dict, timeout: int) -> dict:
    """Run an invocation to completion and keep the existing result contract."""
    started = time.time()
    try:
        proc = launch(invocation, subprocess.PIPE)
    except Exception as exc:
        return {
            "ok": False,
            "error": str(exc)[:240],
            "ms": int((time.time() - started) * 1000),
            "backend": invocation["backend"],
        }
    captured = []
    reader_error = []

    def capture_stdout():
        events_file = invocation.get("events_file")
        try:
            if events_file:
                events = open(events_file, "ab")
            else:
                events = None
            try:
                for line in iter(proc.stdout.readline, ""):
                    captured.append(line)
                    if events is not None:
                        events.write(line.encode("utf-8", "replace"))
                        events.flush()
            finally:
                if events is not None:
                    events.close()
        except Exception as exc:
            reader_error.append(str(exc)[:160])
        finally:
            try:
                proc.stdout.close()
            except Exception:
                pass

    reader = None
    if proc.stdout is not None:
        reader = threading.Thread(target=capture_stdout, daemon=True)
        reader.start()
    timed_out = False
    try:
        proc.wait(timeout=timeout)
        returncode = proc.returncode
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            proc.wait()
        returncode = -signal.SIGTERM
    except Exception as exc:
        return {
            "ok": False,
            "error": str(exc)[:240],
            "ms": int((time.time() - started) * 1000),
            "backend": invocation["backend"],
        }

    if reader is not None:
        reader.join(timeout=10)
    stdout = "".join(captured)
    if reader_error:
        invocation = dict(invocation)
        invocation["capture_error"] = reader_error[0]
    if invocation["backend"] == "codex" and invocation.get("last_message_file"):
        try:
            final = Path(invocation["last_message_file"]).read_text(
                encoding="utf-8", errors="replace").strip()
        except OSError:
            final = ""
        if final:
            # JSON-producing callers parse from the start of stdout. Put the
            # final answer first so JSONL runtime events cannot be mistaken for
            # the role's structured result.
            stdout = final + "\n\n<AGENT_EVENTS>\n" + stdout + "\n</AGENT_EVENTS>\n"
    error = None
    if timed_out:
        error = "agent 超时（%d 秒）" % timeout
    elif returncode != 0:
        error = "agent 退出码 %d" % returncode
    elif not stdout.strip():
        error = "agent 没有输出"
    result = {
        "ok": error is None,
        "returncode": returncode,
        "stdout": stdout[-30_000:],
        "ms": int((time.time() - started) * 1000),
        "backend": invocation["backend"],
        "error": error,
    }
    if invocation.get("events_file"):
        result["events_file"] = str(invocation["events_file"])
    if invocation.get("last_message_file"):
        result["last_message_file"] = str(invocation["last_message_file"])
    provider_error = _provider_error(invocation.get("events_file"))
    if provider_error:
        result["provider_error"] = provider_error
    if invocation.get("capture_error"):
        result["capture_error"] = invocation["capture_error"]
    return result


def _hermes_trace(role: str, since: float, skills: list) -> dict:
    db_path = PROFILE_ROOT / profile_for(role) / "state.db"
    if not db_path.is_file():
        return {"ok": False, "backend": "hermes", "error": "会话库不存在",
                "hit_count": 0}
    needles = [(name, needle) for name in skills
               for needle in SKILL_NEEDLES.get(name, ())]
    if not needles:
        return {"ok": True, "backend": "hermes", "hit_count": 0,
                "hits": [], "checked": 0}
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True, timeout=15)
        try:
            rows = conn.execute(
                "select id, role, tool_name, tool_calls, content, timestamp "
                "from messages where timestamp >= ? order by id", (since,)).fetchall()
        finally:
            conn.close()
    except Exception as exc:
        return {"ok": False, "backend": "hermes", "error": str(exc)[:160],
                "hit_count": 0}
    hits, per_skill = [], {}
    for mid, message_role, tool_name, tool_calls, content, ts in rows:
        blob = (tool_calls or "") + "\n" + (content or "")
        for name, needle in needles:
            if needle in blob:
                per_skill[name] = per_skill.get(name, 0) + 1
                hits.append({
                    "skill": name, "message_id": mid, "role": message_role,
                    "tool": tool_name, "at": ts,
                })
    return {
        "ok": True, "backend": "hermes", "checked": len(rows),
        "hit_count": len(hits), "per_skill": per_skill, "hits": hits[:20],
    }


def _codex_trace(events_file: str | None, skills: list) -> dict:
    if not events_file:
        return {"ok": False, "backend": "codex", "error": "没有事件日志",
                "hit_count": 0}
    path = Path(events_file)
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return {"ok": False, "backend": "codex", "error": str(exc)[:160],
                "hit_count": 0}
    hits, per_skill = [], {}
    for line_no, line in enumerate(text.splitlines(), 1):
        for name in skills:
            needles = SKILL_NEEDLES.get(name, ())
            if any(needle in line for needle in needles):
                per_skill[name] = per_skill.get(name, 0) + 1
                hits.append({"skill": name, "line": line_no})
    return {
        "ok": True, "backend": "codex", "checked": len(text.splitlines()),
        "hit_count": len(hits), "per_skill": per_skill, "hits": hits[:20],
    }


def skill_trace(invocation: dict, skills: list, since: float) -> dict:
    if invocation["backend"] == "hermes":
        return _hermes_trace(invocation["role"], since, skills)
    return _codex_trace(invocation.get("events_file"), skills)


def trace(role: str, skills: list, since: float,
          events_file: str | None = None) -> dict:
    """Inspect the most recent backend evidence for a role."""
    backend = backend_for(role)
    if backend == "hermes":
        return _hermes_trace(role, since, skills)
    return _codex_trace(events_file, skills)


def run(role: str, prompt: str, skills: list, timeout: int = 300,
        cwd: str = "/root", reasoning: str = "medium") -> dict:
    """Run one role and return the common result used by agent_skills.py."""
    check = preflight(role)
    if not check["ok"]:
        return {
            "ok": False,
            "error": check["error"],
            "profile": role,
            "skills": skills,
            "backend": check["backend"],
            "preflight": check,
        }
    invocation = prepare(role, prompt, skills, reasoning=reasoning, cwd=cwd)
    started = time.time()
    result = execute(invocation, timeout)
    result.update({
        "profile": role,
        "skills": list(skills),
        "trace": skill_trace(invocation, skills, started - 5),
    })
    return result


def process_belongs(backend: str, cmdline: str) -> bool:
    text = cmdline or ""
    if backend == "hermes":
        return "hermes" in text and "-p" in text
    return "codex" in text and " exec" in (" " + text)


def status() -> dict:
    roles = {}
    for role in ROLES:
        try:
            roles[role] = preflight(role)
        except Exception as exc:
            roles[role] = {"ok": False, "backend": "invalid",
                           "error": str(exc)[:200]}
    return {
        "default_backend": (os.environ.get("AGENT_BACKEND") or "codex").lower(),
        "roles": roles,
        "codex_binary": CODEX,
        "codex_model": CODEX_MODEL,
        "deepseek_key": deepseek_key_present(),
    }


def sanitize_role(role: str) -> str:
    """Keep role names safe when used in file names."""
    return re.sub(r"[^a-z0-9_-]+", "-", (role or "").lower()).strip("-")
