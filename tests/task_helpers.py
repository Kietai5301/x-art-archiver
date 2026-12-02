from __future__ import annotations

import time


def task_result(client, response, *, timeout: float = 5.0):
    assert response.status_code == 202, response.text
    task_id = response.json()["task_id"]
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snapshot_response = client.get(f"/api/progress/{task_id}")
        assert snapshot_response.status_code == 200, snapshot_response.text
        snapshot = snapshot_response.json()
        if not snapshot["active"]:
            assert snapshot["phase"] not in ("failed", "interrupted"), snapshot
            return snapshot["result"]
        time.sleep(0.01)
    raise AssertionError(f"background task did not finish: {task_id}")
