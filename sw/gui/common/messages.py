"""The workspace's one message log: few, relevant lines from every device.

Any device, from any thread, posts what a person should know about: a
connection going up or down, a problem, a command received from the
dashboard, a parameter changed, a test launched or stopped. Never one line per
packet: those stay in each device's own terminal::

    from ..common import messages
    messages.post("Gateway", "dashboard connected")
    messages.post("HEEPidermis", "build failed", level="error")

The workspace drains them (``drain``) and shows them, always visible.
Identical consecutive lines from one source are shown once.
"""

from __future__ import annotations

import queue
import re
import threading
import time

LEVELS = ("info", "warning", "error")
_queue: "queue.Queue[tuple[float, str, str, str]]" = queue.Queue()
_last = {}
_lock = threading.Lock()


def post(source: str, text: str, level: str = "info") -> None:
    """Queue one message; ``level`` is info, warning or error."""
    text = " ".join(str(text).split())
    if not text:
        return
    # Devices also report plain status strings without an explicit severity.
    if re.search(r"\b(error|failed|failure|cannot|could not|disconnected|disconnect|connection lost)\b", text, re.IGNORECASE):
        level = "error"
    elif level == "info" and re.search(r"\b(warning|warn|skipped|timeout|timed out)\b", text, re.IGNORECASE):
        level = "warning"
    with _lock:
        if _last.get(source) == text:
            return
        _last[source] = text
    _queue.put((time.time(), source, text, level if level in LEVELS else "info"))


def drain(limit: int = 200):
    """The messages posted since the last call, oldest first."""
    out = []
    while len(out) < limit:
        try:
            out.append(_queue.get_nowait())
        except queue.Empty:
            break
    return out
