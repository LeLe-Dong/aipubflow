#!/usr/bin/env python3
"""Writing-mode normalization tests."""
from __future__ import annotations

import unittest
from pathlib import Path

import app


class WritingModeTest(unittest.TestCase):
    def payload(self, **extra):
        value = {
            "account": "a",
            "vertical": "pet",
            "topic": "猫狗看病先核对哪些费用",
            "brief": "从挂号、检查、麻醉和复诊四个环节说明账单构成与适用边界。",
            "lane": "brief",
        }
        value.update(extra)
        return value

    def test_default_mode_is_concise_short(self):
        norm = app.normalize_job(self.payload())
        self.assertEqual(norm["writing_mode"], "concise")
        self.assertEqual(norm["style"]["band"], "short")
        self.assertEqual(norm["style"]["mode"], "concise")

    def test_detailed_mode_uses_long_band(self):
        norm = app.normalize_job(self.payload(writing_mode="detailed"))
        self.assertEqual(norm["writing_mode"], "detailed")
        self.assertEqual(norm["style"]["band"], "long")

    def test_brief_mode_uses_500_to_1000_band(self):
        norm = app.normalize_job(self.payload(writing_mode="brief"))
        self.assertEqual(norm["writing_mode"], "brief")
        self.assertEqual(norm["style"]["band"], "brief")
        self.assertEqual(app.WRITING_MODES["brief"]["heading_count"], 2)
        self.assertIn("500—1000 字", app.WRITING_MODES["brief"]["desc"])

    def test_invalid_mode_is_rejected(self):
        norm = app.normalize_job(self.payload(writing_mode="xl"))
        self.assertIn("不支持的内容模式", norm["error"])

    def test_style_mode_is_a_compatible_alias(self):
        norm = app.normalize_job(self.payload(style={
            "mode": "detailed", "structure": "", "theme": ""}))
        self.assertEqual(norm["writing_mode"], "detailed")

    def test_image_policy_is_preserved(self):
        norm = app.normalize_job(self.payload(image_policy={
            "illustration_mode": "code_agent"}))
        self.assertEqual(
            norm["image_policy"]["illustration_mode"], "code_agent")

    def test_writer_prompt_contains_mode_rules(self):
        prompt = app.writer_prompt_for_job(
            Path("/tmp/job"), {"account": "a", "writing_mode": "concise"})
        self.assertIn("本轮内容模式：精简", prompt)
        self.assertIn("使用 3 个 ## 小节", prompt)
        self.assertNotIn("__WRITING_MODE", prompt)
        self.assertNotIn("__SECTION_COUNT__", prompt)


if __name__ == "__main__":
    unittest.main()
