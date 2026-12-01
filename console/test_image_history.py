#!/usr/bin/env python3
"""跨文章图片去重回归测试。"""
from __future__ import annotations

import json
import tempfile
import unittest
from io import BytesIO
from pathlib import Path

from PIL import Image

import auto_images
from image_history import ImageHistory


def jpeg(color=(120, 80, 40), size=(1200, 800)) -> bytes:
    image = Image.new("RGB", size, color)
    out = BytesIO()
    image.save(out, "JPEG", quality=88)
    return out.getvalue()


class ImageHistoryTest(unittest.TestCase):
    def test_same_photo_resized_or_reencoded_is_duplicate(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            config = root / "history.json"
            config.write_text(json.dumps({"version": 3, "items": []}),
                              encoding="utf-8")
            history = ImageHistory(config, root / "lock").acquire()
            self.addCleanup(history.close)
            source = jpeg(size=(1200, 800))
            duplicate, fp = history.seen_blob(source)
            self.assertFalse(duplicate)
            history.remember(fp, {"id": "pixabay:1", "source": "Pixabay"},
                             {"account": "a", "run_id": "r1"}, "imgs/1.jpg")
            second = jpeg(size=(600, 400))
            duplicate, _ = history.seen_blob(second)
            self.assertTrue(duplicate)

    def test_source_id_and_canonical_url_are_deduplicated(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            config = root / "history.json"
            config.write_text(json.dumps({"version": 3, "items": []}),
                              encoding="utf-8")
            history = ImageHistory(config, root / "lock").acquire()
            self.addCleanup(history.close)
            fp = {"sha256": "a" * 64, "dhash": "0" * 256}
            item = {"id": "cc0cn:dog", "full": "https://img.example/dog.jpg!w500.jpg",
                    "source": "CC0.cn"}
            history.remember(fp, item, {"account": "a", "run_id": "r1"}, "imgs/a.jpg")
            self.assertTrue(history.seen_candidate({
                "id": "cc0cn:dog",
                "full": "https://img.example/other.jpg",
            }))
            self.assertTrue(history.seen_candidate({
                "id": "other",
                "full": "https://img.example/dog.jpg",
            }))

    def test_existing_article_image_from_another_run_is_removed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            imgs = root / "imgs"
            imgs.mkdir()
            blob = jpeg()
            (imgs / "same.jpg").write_bytes(blob)
            (root / "article.md").write_text(
                "# 标题\n\n## 小节\n\n![](imgs/same.jpg)\n\n正文",
                encoding="utf-8")
            (root / "job.json").write_text(json.dumps({
                "run_id": "current", "account": "a", "topic": "测试",
            }), encoding="utf-8")
            (root / "image-map.json").write_text(json.dumps({"images": [{
                "file": "imgs/same.jpg", "heading": "小节",
                "query": "dog", "source": "Pixabay",
                "content_verdict": {"usable": True},
            }]}), encoding="utf-8")
            config = root / "history.json"
            config.write_text(json.dumps({"version": 3, "items": []}),
                              encoding="utf-8")
            history = ImageHistory(config, root / "lock").acquire()
            self.addCleanup(history.close)
            _duplicate, fp = history.seen_blob(blob)
            history.remember(fp, {"id": "pixabay:same"}, {
                "run_id": "old", "account": "a"}, "imgs/old.jpg")
            result = auto_images.repair_existing_images(
                root / "article.md", root, history=history)
            self.assertEqual(result["removed"], 1)
            self.assertNotIn("same.jpg",
                             (root / "article.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
