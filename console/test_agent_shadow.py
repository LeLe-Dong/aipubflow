#!/usr/bin/env python3
"""Shadow-copy and acceptance tests for the writer comparison harness."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import agent_shadow


def passing_metrics():
    return {
        "style-audit.json": {"score": 86},
        "evidence-map.json": {"score": 85},
        "visual-audit.json": {"score": 84},
        "benchmark.json": {"score": 83, "min_score": 80},
        "originality.json": {"status": "ok"},
        "image_count": 6,
    }


class AgentShadowTest(unittest.TestCase):
    def test_provider_error_is_extracted_from_events(self):
        with tempfile.TemporaryDirectory() as td:
            events = Path(td) / "events.jsonl"
            events.write_text(
                '{"type":"error","message":"402 Payment Required: '
                'Insufficient Balance"}\n',
                encoding="utf-8")
            error = agent_shadow.execution_error(
                {"events_file": str(events)})
        self.assertIn("Insufficient Balance", error)

    def test_acceptance_rejects_regression(self):
        baseline = passing_metrics()
        current = passing_metrics()
        current["style-audit.json"]["score"] = 70
        verdict = agent_shadow.acceptance(current, baseline)
        self.assertFalse(verdict["ok"])
        self.assertFalse(verdict["text_ok"])
        self.assertTrue(verdict["media_ok"])
        self.assertTrue(any("style-audit" in item for item in verdict["problems"]))

    def test_acceptance_passes_complete_report(self):
        verdict = agent_shadow.acceptance(passing_metrics(), passing_metrics())
        self.assertTrue(verdict["ok"])
        self.assertFalse(verdict["problems"])

    def test_shadow_copy_preserves_source(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / "source"
            source.mkdir()
            (source / "job.json").write_text(
                json.dumps({"run_id": "prod-1", "account": "a"}),
                encoding="utf-8")
            (source / "article.md").write_text("ORIGINAL", encoding="utf-8")
            (source / "benchmark.json").write_text(
                json.dumps({"score": 80}), encoding="utf-8")
            with mock.patch.object(agent_shadow, "SHADOW_ROOT", root / "shadow"):
                shadow, shadow_run = agent_shadow.prepare_shadow(
                    source, "sample-01")
            self.assertEqual(
                (source / "article.md").read_text(encoding="utf-8"), "ORIGINAL")
            self.assertFalse((shadow / "article.md").exists())
            self.assertEqual(
                (shadow / "shadow-baseline" / "article.md").read_text(
                    encoding="utf-8"), "ORIGINAL")
            copied_job = json.loads(
                (shadow / "job.json").read_text(encoding="utf-8"))
            self.assertEqual(copied_job["run_id"], shadow_run)
            self.assertEqual(copied_job["shadow_of"], "prod-1")
            self.assertEqual(copied_job["job_dir"], str(shadow))


if __name__ == "__main__":
    unittest.main()
