#!/usr/bin/env python3
"""Agent backend adapter tests; no model or network calls."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import agent_runner


class AgentRunnerTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.codex_home = self.root / "codex"
        self.role_root = self.root / "roles"
        self.codex_home.mkdir()
        self.role_root.mkdir()
        self.env = mock.patch.dict(os.environ, {}, clear=True)
        self.env.start()
        self.patches = [
            mock.patch.object(agent_runner, "HERMES", sys.executable),
            mock.patch.object(agent_runner, "CODEX", sys.executable),
            mock.patch.object(agent_runner, "CODEX_HOME", self.codex_home),
            mock.patch.object(agent_runner, "CODEX_ROLE_ROOT", self.role_root),
            mock.patch.object(agent_runner, "EVENT_ROOT", self.root / "events"),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.env.stop()
        self.temp.cleanup()

    def prepare_codex(self, role="writer"):
        (self.codex_home / (role + ".config.toml")).write_text(
            'model = "deepseek-flash"\n', encoding="utf-8")
        (self.codex_home / "deepseek.env").write_text(
            "DEEPSEEK_API_KEY=test-key\n", encoding="utf-8")
        (self.role_root / role).mkdir()

    def test_default_backend_is_fixed_deepseek_codex(self):
        for role in agent_runner.ROLES:
            self.assertEqual(agent_runner.backend_for(role), "codex")
            self.assertEqual(agent_runner.CODEX_MODEL, "deepseek-flash")
        invocation = agent_runner.prepare(
            "writer", "prompt", ["wechat-human-editor"], cwd="/tmp")
        self.assertEqual(invocation["backend"], "codex")
        self.assertIn("deepseek-flash", invocation["cmd"])

    def test_style_coach_uses_codex_backend(self):
        self.assertEqual(agent_runner.backend_for("style_coach"), "codex")
        invocation = agent_runner.prepare(
            "style_coach", "prompt", ["wechat-human-editor"], cwd="/tmp")
        profile_index = invocation["cmd"].index("-p") + 1
        self.assertEqual(invocation["cmd"][profile_index], "style_coach")

    def test_illustrator_defaults_to_codex(self):
        self.assertEqual(agent_runner.backend_for("illustrator"), "codex")

    def test_codex_role_uses_isolated_workspace(self):
        os.environ["AGENT_BACKEND_WRITER"] = "codex"
        self.prepare_codex("writer")
        invocation = agent_runner.prepare(
            "writer", "prompt", ["wechat-human-editor"], cwd="/tmp")
        self.assertEqual(invocation["backend"], "codex")
        self.assertIn("exec", invocation["cmd"])
        self.assertIn("writer", invocation["cmd"])
        self.assertIn("deepseek-flash", invocation["cmd"])
        self.assertEqual(invocation["cwd"], str(self.role_root / "writer"))
        self.assertTrue(invocation["events_file"].parent.is_dir())

    def test_codex_preflight_fails_without_key(self):
        os.environ["AGENT_BACKEND_WRITER"] = "codex"
        (self.codex_home / "writer.config.toml").write_text(
            'model = "deepseek-flash"\n', encoding="utf-8")
        (self.role_root / "writer").mkdir()
        result = agent_runner.preflight("writer")
        self.assertFalse(result["ok"])
        self.assertIn("DEEPSEEK_API_KEY", result["error"])

    def test_invalid_backend_fails_closed(self):
        with mock.patch.object(agent_runner, "DEEPSEEK_ONLY", False):
            os.environ["AGENT_BACKEND_WRITER"] = "gpt"
            with self.assertRaises(ValueError):
                agent_runner.backend_for("writer")

    def test_codex_final_message_is_appended_to_stdout(self):
        final = self.root / "last.txt"
        events = self.root / "events.jsonl"
        events.write_text('{"type":"turn.started"}\n', encoding="utf-8")
        invocation = {
            "role": "writer",
            "backend": "codex",
            "cmd": [sys.executable, "-c", "print('events')"],
            "cwd": str(self.root),
            "env": os.environ.copy(),
            "events_file": events,
            "last_message_file": final,
        }
        # Simulate the Codex process writing its final-message file.
        invocation["cmd"] = [
            sys.executable, "-c",
            "from pathlib import Path; "
            "Path(%r).write_text('FINAL', encoding='utf-8'); print('events')"
            % str(final),
        ]
        result = agent_runner.execute(invocation, timeout=5)
        self.assertTrue(result["ok"])
        self.assertIn("FINAL", result["stdout"])
        self.assertIn("events", events.read_text(encoding="utf-8"))

    def test_codex_trace_checks_skill_events(self):
        os.environ["AGENT_BACKEND_RESEARCHER"] = "codex"
        events = self.root / "events.jsonl"
        events.write_text(
            '{"command":"cd /root/codex-agents/researcher/.agents/skills/'
            'wechat-write && python3 scripts/fetch_gzh_trends.py"}\n',
            encoding="utf-8")
        result = agent_runner.trace(
            "researcher", ["wechat-write"], 0, str(events))
        self.assertTrue(result["ok"])
        self.assertEqual(result["per_skill"]["wechat-write"], 1)

    def test_process_ownership_supports_both_backends(self):
        self.assertTrue(agent_runner.process_belongs(
            "hermes", "/root/.local/bin/hermes -p writer"))
        self.assertTrue(agent_runner.process_belongs(
            "codex", "/usr/local/bin/codex exec -p writer"))
        self.assertFalse(agent_runner.process_belongs(
            "codex", "/root/.local/bin/hermes -p writer"))


if __name__ == "__main__":
    unittest.main()
