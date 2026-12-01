#!/usr/bin/env python3
"""Style-coach routing tests without model calls."""
from __future__ import annotations

import os
import contextlib
import json
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import agent_runner
import learn_style


class StyleCoachTest(unittest.TestCase):
    def test_auto_always_uses_fixed_deepseek_codex(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(learn_style.resolve_backend("auto"), "codex")

    def test_legacy_backend_override_still_resolves_to_codex(self):
        with mock.patch.dict(os.environ, {
                "AGENT_BACKEND_STYLE_COACH": "codex"}, clear=True):
            self.assertEqual(learn_style.resolve_backend("auto"), "codex")

    def test_agent_result_is_parsed_and_env_restored(self):
        response = {
            "ok": True,
            "stdout": '{"voice_summary":"具体、克制、以规则和边界解释问题。",'
                      '"do":["写清对象"],"mode_rules":{"concise":["三节"],'
                      '"detailed":["五节"]},"viral_patterns":[{"pattern":"代价开场"}]}',
        }
        with mock.patch.dict(os.environ, {"AGENT_BACKEND_STYLE_COACH": "hermes"},
                             clear=True), \
                mock.patch.object(agent_runner, "run", return_value=response) as run:
            learned = learn_style.call_agent("prompt", 30, "codex")
            self.assertEqual(os.environ["AGENT_BACKEND_STYLE_COACH"], "hermes")
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0], "style_coach")
        self.assertEqual(learned["voice_summary"][:2], "具体")

    def test_codex_reference_learning_writes_mode_profile(self):
        learned = {
            "voice_summary": "具体克制地解释规则、成本和适用边界，避免空泛判断。",
            "do": ["先写清对象和问题"],
            "avoid": ["不复制范文句子"],
            "title_rules": ["标题写清人群和代价"],
            "structure_rules": ["用事实推动段落"],
            "evidence_rules": ["关键数字带来源"],
            "image_rules": ["真实图片优先"],
            "mode_rules": {
                "concise": ["只写三个核心小节"],
                "detailed": ["展开机制、对比和反例"],
            },
            "viral_patterns": [{
                "pattern": "开头先呈现具体代价",
                "why": "读者可以立刻判断相关性",
                "guard": "不得复制案例或虚构代价",
            }],
            "experiment": "只验证精简版是否降低重复结论",
        }
        reference = "宠物医疗费用需要按项目核对，公开规则和账单信息必须写清来源。" * 100
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with mock.patch.object(learn_style, "WORK", root), \
                    mock.patch.object(learn_style, "call_agent", return_value=learned), \
                    mock.patch.dict(os.environ, {
                        "CONTENT_CONSOLE_LEARNING_LOCK_HELD": "1"}, clear=True), \
                    mock.patch.object(sys, "argv", [
                        "learn_style.py", "--account", "pet",
                        "--reference-name", "高表现样本",
                        "--reference-text", reference,
                        "--backend", "codex",
                    ]):
                with contextlib.redirect_stdout(io.StringIO()):
                    code = learn_style.main()
            profile = json.loads(
                (root / "pet" / "learning" / "profile.json").read_text(
                    encoding="utf-8"))
        self.assertEqual(code, 0)
        self.assertEqual(profile["learning_engine"], "codex")
        self.assertTrue(profile["mode_rules"]["concise"])


if __name__ == "__main__":
    unittest.main()
