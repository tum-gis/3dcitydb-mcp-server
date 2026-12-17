"""Per-user command queue that lets blocking agent tools drive the 3D viewer.

A viewer tool (``fly_to``, ``camera_zoom`` / ``camera_view`` / ``camera_look``,
``capture_viewer_screenshot``) runs *in the web-UI process* (as a ReAct extra
tool, exactly like the scratchpad tools) and cannot talk to the browser
directly. This module is the meeting point: the tool
``enqueue``s a command and blocks on a ``threading.Event``; the browser tab
(the embedding page's polling loop, see ``app.py``) fetches the next pending
command for its user id, executes it in the Cesium iframe via ``postMessage``,
and posts the acknowledgement back to the ``/viz/ack`` endpoint, which resolves
the event.

Everything here is an in-memory ``dict`` keyed by user id — there is no broker
because the tool and the FastAPI routes run in the *same* process. (The MCP
server is a separate stdio subprocess per call, so the queue deliberately does
NOT live in ``citydb_mcp``; see docs/viewer-screenshots.md.)

Commands are FIFO per user and ack-gated, so a "fly to A, screenshot, fly to
B, screenshot" sequence is genuinely sequential: the next command is only
enqueued after the previous one has been acked (the tool blocks until then).
"""
from __future__ import annotations

import itertools
import threading
import time
from dataclasses import dataclass, field
from typing import Any

# Command types a tab may be asked to execute.
CMD_FLY = "fly"
CMD_ZOOM = "zoom"
CMD_VIEW = "view"
CMD_LOOK = "look"
CMD_SCREENSHOT = "screenshot"
CMD_CLEAR = "clear_highlight"

_STATES_PENDING = "pending"
_STATES_DELIVERED = "delivered"
_STATES_ACKED = "acked"


@dataclass
class _Command:
    cmd_id: str
    user_id: str
    type: str                 # CMD_FLY | CMD_SCREENSHOT
    payload: dict
    event: threading.Event = field(default_factory=threading.Event)
    state: str = _STATES_PENDING
    result: dict = field(default_factory=dict)   # filled by ack()
    created_at: float = field(default_factory=time.monotonic)


class VizCommandQueue:
    """A FIFO, ack-gated command queue per user id."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._queues: dict[str, list[_Command]] = {}
        self._by_id: dict[str, _Command] = {}
        self._seq = itertools.count(1)

    # ── tool side ─────────────────────────────────────────────────────────────

    def enqueue(self, user_id: str, cmd_type: str, payload: dict) -> str:
        """Append a command for ``user_id``; return its id. The caller blocks
        on the command's event (see :meth:`run`) — the id alone is enough to
        acknowledge it from the endpoint."""
        cmd = _Command(cmd_id=f"viz-{next(self._seq)}", user_id=user_id,
                       type=cmd_type, payload=payload)
        with self._lock:
            self._prune(user_id)
            self._queues.setdefault(user_id, []).append(cmd)
            self._by_id[cmd.cmd_id] = cmd
        return cmd.cmd_id

    def wait(self, cmd_id: str, timeout: float) -> dict:
        """Block until the command is acked or ``timeout`` elapses. Returns the
        ack result dict (``{"ok": bool, ...}``) on success, or ``None`` on
        timeout (the browser never answered: tab closed/hidden, Cesium paused)."""
        with self._lock:
            cmd = self._by_id.get(cmd_id)
        if cmd is None:
            return None
        if not cmd.event.wait(timeout):
            return None
        return cmd.result

    def run(self, user_id: str, cmd_type: str, payload: dict, timeout: float) -> dict:
        """Enqueue + wait in one step — the blocking tool path."""
        cmd_id = self.enqueue(user_id, cmd_type, payload)
        result = self.wait(cmd_id, timeout)
        if result is None:
            return {"ok": False, "error": "timeout",
                    "message": f"the 3D viewer did not respond within {int(timeout)} s"}
        return result

    # ── browser side ──────────────────────────────────────────────────────────

    def next_pending(self, user_id: str) -> dict | None:
        """Return the next not-yet-delivered command for ``user_id`` as a plain
        dict (marked delivered), or ``None`` if the queue is empty. A command
        already delivered but not yet acked is not returned again, so the
        browser never re-executes it while waiting for its ack."""
        with self._lock:
            for cmd in self._queues.get(user_id, []):
                if cmd.state == _STATES_PENDING:
                    cmd.state = _STATES_DELIVERED
                    return {
                        "cmd_id": cmd.cmd_id,
                        "type": cmd.type,
                        "payload": cmd.payload,
                    }
            return None

    def payload_of(self, cmd_id: str) -> dict | None:
        """The payload stored when a command was enqueued (e.g. the screenshot
        ``filename``), looked up by id for the ack endpoint. None if unknown."""
        with self._lock:
            cmd = self._by_id.get(cmd_id)
            return dict(cmd.payload) if cmd is not None else None

    def ack(self, cmd_id: str, ok: bool, image: str | None = None,
            message: str | None = None, url: str | None = None) -> bool:
        """Resolve a command from the browser's acknowledgement. ``image`` is a
        data URL (screenshots only); ``url`` is the server path the endpoint
        stored it under (the value the tool reports). Returns False for an
        unknown/duplicate id."""
        with self._lock:
            cmd = self._by_id.get(cmd_id)
            if cmd is None or cmd.state == _STATES_ACKED:
                return False
        result: dict[str, Any] = {"ok": bool(ok)}
        if image:
            result["image"] = image
        if message:
            result["message"] = message
        if url:
            result["url"] = url
        with self._lock:
            if cmd.state == _STATES_ACKED:
                return False
            cmd.result = result
            cmd.state = _STATES_ACKED
        cmd.event.set()
        return True

    # ── housekeeping ──────────────────────────────────────────────────────────

    def _prune(self, user_id: str) -> None:
        """Drop already-acked commands so the per-user list does not grow."""
        q = self._queues.get(user_id)
        if not q:
            return
        kept = [c for c in q if c.state != _STATES_ACKED]
        if len(kept) != len(q):
            self._queues[user_id] = kept
            for c in q:
                if c.state == _STATES_ACKED:
                    self._by_id.pop(c.cmd_id, None)


# One queue for the whole process (the web-UI is a single process in Docker).
QUEUE = VizCommandQueue()
