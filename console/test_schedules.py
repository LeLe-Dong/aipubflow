#!/usr/bin/env python3
"""自动排程启动行为回归测试。"""
from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import app


class ScheduleStartTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_data = app.DATA
        app.DATA = Path(self.temp.name)
        app._schedule_launch_threads.clear()
        app.schedule_write("user-1", [{
            "id": "abcdef123456",
            "name": "测试排程",
            "account": "a",
            "vertical": "pet",
            "enabled": True,
            "mode": "interval",
            "interval_hours": 24,
            "daily_time": "09:00",
            "next_run_at": "2026-11-16T09:00:00+08:00",
            "launch_status": "idle",
        }])

    def tearDown(self):
        app.DATA = self.old_data
        app._schedule_launch_threads.clear()
        self.temp.cleanup()

    def test_start_returns_before_background_preparation_finishes(self):
        release = threading.Event()
        called = threading.Event()

        def slow_trigger(uid, item):
            called.set()
            release.wait(2)
            return {"ok": True, "run_id": "run-123", "picked": {"topic": "测试"}}

        with mock.patch.object(app, "schedule_trigger", side_effect=slow_trigger):
            started = time.perf_counter()
            result = app.schedule_start("user-1", "abcdef123456")
            elapsed = time.perf_counter() - started
            self.assertLess(elapsed, 0.5)
            self.assertTrue(result["starting"])
            self.assertTrue(called.wait(1))
            duplicate = app.schedule_start("user-1", "abcdef123456")
            self.assertTrue(duplicate["starting"])
            release.set()
            thread = app._schedule_launch_threads.get(
                ("user-1", "abcdef123456"))
            if thread:
                thread.join(2)

        item = app.schedule_read("user-1")[0]
        self.assertEqual(item["launch_status"], "started")
        self.assertEqual(item["last_run_id"], "run-123")

    def test_background_failure_is_written_to_schedule(self):
        with mock.patch.object(
                app, "schedule_trigger",
                return_value={"ok": False, "error": "选题不足"}):
            app.schedule_start("user-1", "abcdef123456")
            for _ in range(40):
                item = app.schedule_read("user-1")[0]
                if item.get("launch_status") != "starting":
                    break
                time.sleep(0.025)
        self.assertEqual(item["launch_status"], "error")
        self.assertEqual(item["last_error"], "选题不足")


if __name__ == "__main__":
    unittest.main()
