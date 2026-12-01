#!/usr/bin/env python3
"""Local code-illustration generator tests."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

import agent_runner
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent /
                       "skills" / "wechat-code-illustrator" / "scripts"))
import generate_code_illustrations as gen


ARTICLE = """# 测试文章

## 医院资质

动物医院需要三名以上执业兽医师，并配备影像设备。许可证上的诊疗范围决定机构能不能完成手术。选择机构时先核对许可证，再看报价和流程。价格只是账单的一部分，资质决定服务边界。

## 食品标签

宠物食品标签应写清原料组成、保证值、净含量、保质期和生产日期。用户需要核对成分与适用对象，不能只根据包装颜色和进口字样判断。标签信息不完整时应先询问来源。

## 费用比较

不同机构的挂号、检查、麻醉和复诊分别计价。比较总价前先拆分项目，再看包含次数和复查条件。只看一个总价容易忽略后续成本，分项比较更容易发现差异。
"""


class CodeIllustratorTest(unittest.TestCase):
    def test_plan_has_five_unique_slots(self):
        with tempfile.TemporaryDirectory() as td:
            article = Path(td) / "article.md"
            article.write_text(ARTICLE, encoding="utf-8")
            plan = gen.make_plan(article, {"topic": "测试"}, 5)
        self.assertEqual(len(plan), 5)
        self.assertTrue(all(item["heading"] for item in plan))
        self.assertEqual(len({item["source_quote"] for item in plan}), 5)

    def test_remove_inline_images(self):
        with tempfile.TemporaryDirectory() as td:
            article = Path(td) / "article.md"
            article.write_text(
                "# 标题\n\n## 节\n\n正文。\n\n![旧图](imgs/old.jpg)\n图：旧图\n",
                encoding="utf-8")
            gen.remove_inline_images(article)
            text = article.read_text(encoding="utf-8")
        self.assertNotIn("imgs/old.jpg", text)
        self.assertNotIn("图：旧图", text)

    def test_local_renderer_produces_fixed_size_png(self):
        with tempfile.TemporaryDirectory() as td:
            destination = Path(td) / "code.png"
            item = {
                "heading": "医院资质怎么核对",
                "kind": "process",
                "headline": "三家",
                "source_quote": "许可证上的诊疗范围决定机构能不能完成手术。",
                "bullets": ["先看许可证", "再看诊疗范围", "最后核对报价"],
            }
            gen.draw_frame(1, item, {"topic": "测试"}, destination)
            with Image.open(destination) as image:
                self.assertEqual(image.size, (1080, 810))

    def test_agent_manifest_maps_article_title_to_first_section(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            article = root / "article.md"
            article.write_text(ARTICLE, encoding="utf-8")
            (root / "imgs").mkdir()
            headings = ["医院资质", "食品标签", "费用比较"]
            quotes = [
                "动物医院需要三名以上执业兽医师，并配备影像设备。",
                "宠物食品标签应写清原料组成、保证值、净含量、保质期和生产日期。",
                "不同机构的挂号、检查、麻醉和复诊分别计价。",
                "许可证上的诊疗范围决定机构能不能完成手术。",
                "标签信息不完整时应先询问来源。",
            ]
            images = []
            for index in range(1, 6):
                file = "imgs/code-agent-%02d.png" % index
                Image.new("RGB", (1080, 810), (index * 20, 80, 120)).save(
                    root / file)
                images.append({
                    "file": file,
                    "heading": "测试文章" if index == 1 else headings[index % 3],
                    "alt": "测试图",
                    "source_quote": quotes[index - 1],
                    "visual_subject": "医院资质与收费流程中的关键材料",
                    "why_relevant": "画面主体对应这篇文章的资质、标签或费用比较内容。",
                    "kind": "process",
                    "caption": "测试",
                })
            (root / "code-illustration-plan.json").write_text(
                json.dumps({"images": images}, ensure_ascii=False),
                encoding="utf-8")
            with mock.patch.object(
                    agent_runner, "run", return_value={"ok": True}):
                accepted = gen.agent_generate(
                    root / "job.json", root, article, 7, "anime")
            manifest = json.loads(
                (root / "code-illustration-plan.json").read_text(
                    encoding="utf-8"))
        self.assertTrue(accepted)
        self.assertEqual(manifest["images"][0]["heading"], "医院资质")

    def test_agent_manifest_rejects_unverified_quotes(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            article = root / "article.md"
            article.write_text(ARTICLE, encoding="utf-8")
            (root / "imgs").mkdir()
            entries = []
            for index in range(1, 6):
                file = "imgs/code-agent-%02d.png" % index
                Image.new("RGB", (1080, 810), "white").save(root / file)
                entries.append({
                    "file": file,
                    "heading": "医院资质",
                    "source_quote": "文章里不存在的引用%d" % index,
                    "visual_subject": "医院资质材料",
                    "why_relevant": "用于验证错误引用必须被拒绝。",
                    "kind": "process",
                })
            (root / "code-illustration-plan.json").write_text(
                json.dumps({"images": entries}, ensure_ascii=False),
                encoding="utf-8")
            accepted, valid = gen.adopt_agent_manifest(root, article, 5)
        self.assertFalse(accepted)
        self.assertEqual(valid, [])


if __name__ == "__main__":
    unittest.main()
