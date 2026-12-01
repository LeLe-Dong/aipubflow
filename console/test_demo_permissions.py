#!/usr/bin/env python3
"""Demo account one-task limit regression tests."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import app


class DemoPermissionTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data_patch = mock.patch.object(app, "DATA", Path(self.temp.name))
        self.data_patch.start()
        self.demo = {"id": "demo-user", "name": "demo", "role": "demo"}

    def tearDown(self):
        self.data_patch.stop()
        self.temp.cleanup()

    def test_demo_can_create_exactly_once(self):
        self.assertTrue(app.demo_status(self.demo)["can_create"])
        app.mark_demo_created(self.demo["id"], "run-one")
        status = app.demo_status(self.demo)
        self.assertFalse(status["can_create"])
        self.assertEqual(status["run_id"], "run-one")

    def test_non_demo_never_uses_demo_limit(self):
        member = {"id": "member-user", "name": "member", "role": "member"}
        self.assertFalse(app.demo_status(member)["can_create"])


if __name__ == "__main__":
    unittest.main()
