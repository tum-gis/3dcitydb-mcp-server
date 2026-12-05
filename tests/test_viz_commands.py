"""Unit tests for the per-user viewer command queue (viz_commands).

These run without the web-UI process: the queue is pure in-memory state, so we
drive enqueue/wait/ack directly from a thread to simulate the browser ack.
"""
import os
import sys
import threading
import time

import pytest

for _cand in (
    os.path.join(os.path.dirname(__file__), "..", "production"),
    "/app",
):
    if os.path.isdir(os.path.join(_cand, "webui")):
        sys.path.insert(0, _cand)
        break

from webui import viz_commands  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_queue(monkeypatch):
    """Give each test a fresh queue singleton so cross-test state can't leak."""
    q = viz_commands.VizCommandQueue()
    monkeypatch.setattr(viz_commands, "QUEUE", q)
    return q


def _browser_ack(queue, user, ok, **kw):
    """Mimic the browser: poll next_pending (this is what /viz/commands does),
    then ack that command. Returns the acked cmd_id."""
    time.sleep(0.05)
    for _ in range(100):
        cmd = queue.next_pending(user)
        if cmd:
            queue.ack(cmd["cmd_id"], ok=ok, **kw)
            return cmd["cmd_id"]
        time.sleep(0.02)
    return None


def test_roundtrip_ack(_isolated_queue):
    t = threading.Thread(
        target=_browser_ack,
        args=(_isolated_queue, "u", True),
        kwargs={"url": "/screenshots/u/x.jpg"},
    )
    t.start()
    out = _isolated_queue.run("u", viz_commands.CMD_SCREENSHOT, {"filename": "x.jpg"}, 5)
    t.join()
    assert out["ok"] is True
    assert out["url"] == "/screenshots/u/x.jpg"


def test_timeout_when_no_ack(_isolated_queue):
    out = _isolated_queue.run("u", viz_commands.CMD_FLY, {"centroid": {}}, 0.1)
    assert out["ok"] is False
    assert "timeout" in out.get("error", "")


def test_error_message_forwarded(_isolated_queue):
    t = threading.Thread(
        target=_browser_ack,
        args=(_isolated_queue, "u", False),
        kwargs={"message": "3D viewer not active"},
    )
    t.start()
    out = _isolated_queue.run("u", viz_commands.CMD_FLY, {"centroid": {}}, 5)
    t.join()
    assert out["ok"] is False
    assert out["message"] == "3D viewer not active"


def test_fifo_and_not_re_delivered(_isolated_queue):
    a = _isolated_queue.enqueue("u", viz_commands.CMD_FLY, {"centroid": {"n": "a"}})
    b = _isolated_queue.enqueue("u", viz_commands.CMD_FLY, {"centroid": {"n": "b"}})
    first = _isolated_queue.next_pending("u")
    assert first is not None and first["cmd_id"] == a
    # Delivered but not yet acked: next_pending must NOT hand it back.
    again = _isolated_queue.next_pending("u")
    assert again is not None and again["cmd_id"] == b
    # Other user has no pending command.
    assert _isolated_queue.next_pending("someone-else") is None


def test_payload_of(_isolated_queue):
    cid = _isolated_queue.enqueue("u", viz_commands.CMD_SCREENSHOT, {"filename": "t-1.jpg"})
    assert _isolated_queue.payload_of(cid) == {"filename": "t-1.jpg"}
    assert _isolated_queue.payload_of("nope") is None
