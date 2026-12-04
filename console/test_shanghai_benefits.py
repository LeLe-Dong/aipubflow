#!/usr/bin/env python3
"""上海生活福利垂类回归测试。"""
from __future__ import annotations

import json
import unittest
from pathlib import Path

import app


class ShanghaiBenefitsVerticalTest(unittest.TestCase):
    def test_vertical_is_registered(self):
        info = app.vertical_info("shanghai_benefits")
        self.assertEqual(info["label"], "上海生活福利")
        self.assertIn("上海消费券", info["scope"])
        self.assertEqual(info["default_writing_mode"], "brief")
        self.assertEqual(info["default_illustration_style"], "pixel")
        self.assertEqual(info["illustration_mode"], "hybrid")
        self.assertEqual(app.ILLUSTRATION_STYLES["pixel"], "16位像素插画")
        self.assertGreaterEqual(len(info["categories"]), 6)
        self.assertGreaterEqual(len(info["seeds"]), 10)

    def test_topic_angles_are_shanghai_specific(self):
        candidates = app.vertical_topic_candidates("shanghai_benefits")
        titles = [item["title"] for item in candidates]
        self.assertGreaterEqual(len(titles), 40)
        self.assertTrue(any("截止时间" in title for title in titles))
        self.assertTrue(any("最后实付" in title for title in titles))

    def test_topic_bank_is_valid_and_scoped(self):
        path = Path(app.HERE) / "topic_bank_shanghai_benefits.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        topics = data.get("topics") or []
        self.assertGreaterEqual(len(topics), 15)
        self.assertTrue(all(item.get("category") for item in topics))
        self.assertTrue(any("消费券" in item["title"] for item in topics))

    def test_profile_contains_verification_rules(self):
        profile = app.apply_vertical_profile(
            {}, "上海生活福利", "", "shanghai_benefits")
        rules = profile["writer_instructions"]
        self.assertIn("最后核验时间", rules)
        self.assertIn("有效期", rules)
        self.assertIn("用户投稿只能作为发现线索", rules)
        self.assertIn("允许适度夸大", rules)
        self.assertIn("官方来源链接", rules)
        self.assertIn("5—8 张视觉素材", rules)

    def test_images_cover_local_offer_contexts(self):
        self.assertEqual(
            app.suggest_image_query("上海消费券领取资格", [], "shanghai_benefits"),
            "shanghai government notice document",
        )
        self.assertEqual(
            app.suggest_section_query(
                "上海商场会员日", "结账时怎么叠加", "", "shanghai_benefits"),
            "shopping receipt calculator",
        )
        self.assertTrue(app.VERTICAL_IMAGE_KEYWORDS.get("shanghai_benefits"))
        self.assertTrue(
            app.GENERIC_SECTION_QUERY_POOLS.get("shanghai_benefits"))

    def test_topic_card_requires_fresh_offer_evidence(self):
        card = app.build_topic_card(
            "a", "shanghai_benefits", "上海本周还能领哪些券",
            "- 核对领取入口\n- 核对适用门店", category="消费券与补贴")
        self.assertIn("最后核验时间", " ".join(card["evidence_targets"]))
        self.assertIn("当前仍可", card["why_now"])
        self.assertIn("适度制造紧迫感", card["title_strategy"])

    def test_default_mode_and_editorial_style(self):
        norm = app.normalize_job({
            "account": "a",
            "vertical": "shanghai_benefits",
            "topic": "上海本周还能领哪些消费券",
            "brief": "核对领取入口、资格、有效期、适用门店和实际到手价。",
            "lane": "brief",
        })
        self.assertEqual(norm["writing_mode"], "brief")
        self.assertEqual(norm["style"]["band"], "brief")

    def test_shanghai_mode_cannot_be_overridden_to_longform(self):
        norm = app.normalize_job({
            "account": "a",
            "vertical": "shanghai_benefits",
            "topic": "上海本周还能领哪些消费券",
            "brief": "核对领取入口、资格、有效期、适用门店和实际到手价。",
            "lane": "brief",
            "writing_mode": "detailed",
        })
        self.assertEqual(norm["writing_mode"], "brief")
        self.assertEqual(norm["style"]["band"], "brief")

    def test_displayed_char_count_excludes_title_and_images(self):
        text = (
            "# 上海本周优惠\n\n"
            "## 商超\n\n"
            "会员价 **89元**，满减后到手。\n\n"
            "![收银小票](imgs/receipt.png)\n"
        )
        self.assertEqual(app.article_body_chars(text), len("商超会员价89元，满减后到手。"))


if __name__ == "__main__":
    unittest.main()
