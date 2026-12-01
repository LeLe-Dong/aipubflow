#!/usr/bin/env python3
"""Gemini/Nano Banana 图像适配器测试，不访问外网。"""
from __future__ import annotations

import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import app


class FakeResponse:
    def __init__(self, payload: dict):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return json.dumps(self.payload).encode("utf-8")


class GeminiImageTest(unittest.TestCase):
    def test_inline_image_is_decoded_and_model_recorded(self):
        blob = b"fake-png-bytes"
        response = FakeResponse({"candidates": [{"content": {"parts": [
            {"inlineData": {"data": base64.b64encode(blob).decode("ascii"),
                            "mimeType": "image/png"}},
        ]}}]})
        with mock.patch.object(app, "gemini_image_key", return_value="test-key"), \
                mock.patch.object(app, "gemini_image_model",
                                  return_value="gemini-3.1-flash-image-preview"), \
                mock.patch.object(app.socket, "create_connection",
                                  return_value=mock.MagicMock()), \
                mock.patch.object(app.urllib.request, "urlopen",
                                  return_value=response):
            result = app.gemini_image_generate("test dog", "4:3")
        self.assertTrue(result["ok"])
        self.assertEqual(result["image"], blob)
        self.assertEqual(result["provider"], "gemini")
        self.assertEqual(result["model"], "gemini-3.1-flash-image-preview")

    def test_auto_provider_falls_back_to_minimax(self):
        class Secrets:
            def get(self, key):
                return {"image_gen_provider": "auto"}.get(key)

        with mock.patch.object(app, "img_secrets", return_value=Secrets()), \
                mock.patch.object(
                    app, "env_value",
                    side_effect=lambda name: "m-key"
                    if name == "MINIMAX_CN_API_KEY" else ""), \
                mock.patch.dict(app.os.environ, {}, clear=True), \
                mock.patch.object(app, "gemini_image_key", return_value="g-key"), \
                mock.patch.object(app, "gemini_image_generate",
                                  return_value={"ok": False, "error": "model missing"}), \
                mock.patch.object(app, "minimax_image_generate",
                                  return_value={"ok": True, "image": b"x",
                                                "model": "image-01"}), \
                mock.patch.object(app.agent_runner, "DEEPSEEK_ONLY", False):
            result = app.ai_image_generate("test", "4:3")
        self.assertTrue(result["ok"])
        self.assertEqual(result["provider"], "minimax")
        self.assertIn("MiniMax", result["credit"])

    def test_provider_without_key_returns_actionable_error(self):
        with mock.patch.object(app, "gemini_image_key", return_value=""), \
                mock.patch.object(app, "env_value", return_value=""):
            result = app.gemini_image_generate("test", "4:3")
        self.assertFalse(result["ok"])
        self.assertIn("GEMINI_API_KEY", result["error"])

    def test_network_failure_opens_fast_circuit(self):
        with tempfile.TemporaryDirectory() as td:
            circuit = Path(td) / "circuit.json"
            with mock.patch.object(app, "gemini_image_key", return_value="test-key"), \
                    mock.patch.object(app, "gemini_api_base",
                                      return_value="https://example.com"), \
                    mock.patch.object(app, "GEMINI_IMAGE_CIRCUIT", circuit), \
                    mock.patch.object(app.socket, "create_connection",
                                      side_effect=OSError("blocked")):
                result = app.gemini_image_generate("test", "4:3")
            self.assertFalse(result["ok"])
            self.assertTrue(result["network_blocked"])
            saved = json.loads(circuit.read_text(encoding="utf-8"))
            self.assertGreater(saved["disabled_until"], 0)


class MiniMaxH3ImageTest(unittest.TestCase):
    def test_reference_images_use_edit_endpoint_and_base64_result(self):
        response = FakeResponse({
            "data": [{"b64_json": base64.b64encode(b"h3-image").decode("ascii")}],
            "output_format": "jpeg",
        })
        with mock.patch.object(
                app, "env_value",
                side_effect=lambda name: "test-key"
                if name == "MINIMAX_CN_API_KEY" else ""), \
                mock.patch.object(app.urllib.request, "urlopen",
                                  return_value=response) as urlopen:
            result = app.minimax_h3_image_generate(
                "同系列手绘插图", "4:3", reference_images=[b"\xff\xd8ref"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["image"], b"h3-image")
        self.assertEqual(result["reference_count"], 1)
        request = urlopen.call_args.args[0]
        payload = json.loads(request.data.decode("utf-8"))
        self.assertIn("/v1/images/edits", request.full_url)
        self.assertEqual(payload["model"], "MiniMax-H3-Image")
        self.assertTrue(payload["images"][0]["image_url"].startswith(
            "data:image/jpeg;base64,"))

    def test_text_generation_uses_generation_endpoint(self):
        response = FakeResponse({
            "data": [{"b64_json": base64.b64encode(b"h3-image").decode("ascii")}],
        })
        with mock.patch.object(
                app, "env_value",
                side_effect=lambda name: "test-key"
                if name == "MINIMAX_CN_API_KEY" else ""), \
                mock.patch.object(app.urllib.request, "urlopen",
                                  return_value=response) as urlopen:
            result = app.minimax_h3_image_generate("一只猫", "4:3")
        self.assertTrue(result["ok"])
        request = urlopen.call_args.args[0]
        self.assertIn("/v1/images/generations", request.full_url)
        self.assertNotIn("images", json.loads(request.data.decode("utf-8")))

    def test_cover_can_disable_prompt_enhancement(self):
        response = FakeResponse({
            "data": [{"b64_json": base64.b64encode(b"h3-image").decode("ascii")}],
        })
        with mock.patch.object(
                app, "env_value",
                side_effect=lambda name: "test-key"
                if name == "MINIMAX_CN_API_KEY" else ""), \
                mock.patch.object(app.urllib.request, "urlopen",
                                  return_value=response) as urlopen:
            result = app.minimax_h3_image_generate(
                "一只猫", "21:9", enhance_prompt=False)
        self.assertTrue(result["ok"])
        payload = json.loads(urlopen.call_args.args[0].data.decode("utf-8"))
        self.assertIs(payload["disable_prompt_enhanced"], True)

    def test_prefer_h3_overrides_saved_minimax_provider(self):
        class Secrets:
            def get(self, key):
                return {"image_gen_provider": "minimax"}.get(key)

        with mock.patch.object(app, "img_secrets", return_value=Secrets()), \
                mock.patch.object(
                    app, "env_value",
                    side_effect=lambda name: "m-key"
                    if name == "MINIMAX_CN_API_KEY" else ""), \
                mock.patch.dict(app.os.environ, {}, clear=True), \
                mock.patch.object(
                    app, "minimax_h3_image_generate",
                    return_value={"ok": True, "image": b"h3",
                                  "model": "MiniMax-H3-Image"}) as h3, \
                mock.patch.object(app.agent_runner, "DEEPSEEK_ONLY", False):
            result = app.ai_image_generate("test", "4:3", prefer_h3=True)
        self.assertTrue(result["ok"])
        self.assertEqual(result["provider"], "h3")
        h3.assert_called_once()

    def test_fixed_deepseek_mode_disables_external_image_models(self):
        with mock.patch.object(app.agent_runner, "DEEPSEEK_ONLY", True):
            result = app.ai_image_generate("test", "4:3")
        self.assertFalse(result["ok"])
        self.assertIn("外部生图已停用", result["error"])


if __name__ == "__main__":
    unittest.main()
