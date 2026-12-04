#!/usr/bin/env python3
"""Task status recovery regression tests."""
from __future__ import annotations

import app


def job(**stage_overrides):
    stages = {
        "discover": {"status": "completed"},
        "write": {"status": "completed"},
        "humanize": {"status": "completed"},
        "illustrations": {"status": "completed"},
        "format": {"status": "pending"},
        "cover": {"status": "completed"},
        "draft": {"status": "pending"},
    }
    for name, status in stage_overrides.items():
        stages[name]["status"] = status
    return {"state": "running", "preparation": {"status": "completed"},
            "lane": "brief", "stages": stages}


def test_completed_writer_becomes_ready_after_recovery():
    assert app.job_state(job(), alive=False) == "ready"


def test_pending_writer_remains_running_while_process_alive():
    assert app.job_state(job(write="running"), alive=True) == "running"


def test_prepare_retry_pending_format_does_not_leave_failed_state():
    value = job(format="pending")
    assert app.job_state(value, alive=False) == "ready"


if __name__ == "__main__":
    test_completed_writer_becomes_ready_after_recovery()
    test_pending_writer_remains_running_while_process_alive()
    test_prepare_retry_pending_format_does_not_leave_failed_state()
    print("job-state-ok")
