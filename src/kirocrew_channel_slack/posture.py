"""Kiro Crew's posture gate kept running, so each bot call can be asked of it.

The host names the gate in ``CHANNEL_POSTURE_GATE``. This server starts it once
with ``--serve`` and asks one JSON line per question: whether the signed-in
workspace may be used, and, per tool call, whether a conversation may. No answer,
a dead gate or anything but ``ok: true`` refuses: the gate fails closed.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
from typing import Any

#: The posture leaf that lists the conversations a channel may use.
CONVERSATION_LEAF = "allowed_channel_ids"
#: Process environment the gate gets; never a token this server holds.
_BASE_ENV = ("PATH", "HOME", "USERPROFILE", "LANG", "LC_ALL", "SYSTEMROOT", "TEMP", "TMP")


class PostureGate:
    def __init__(self, gate: dict[str, Any] | None):
        self.gate = gate
        self._proc: subprocess.Popen[bytes] | None = None
        self._lock = threading.Lock()

    def _start(self) -> subprocess.Popen[bytes]:
        assert self.gate is not None
        return subprocess.Popen(  # noqa: S603 - argv is the host's, never the bot's
            [*self.gate["argv"], "--serve"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={**{k: os.environ[k] for k in _BASE_ENV if k in os.environ}, **self.gate["env"]},
        )

    def permits(self, ids: dict[str, str]) -> bool:
        """Blocking: one question to the gate. Run it off the event loop."""
        if self.gate is None:
            return False
        with self._lock:
            try:
                if self._proc is None or self._proc.poll() is not None:
                    self._proc = self._start()
                assert self._proc.stdin is not None and self._proc.stdout is not None
                self._proc.stdin.write(json.dumps({"ids": ids}).encode() + b"\n")
                self._proc.stdin.flush()
                verdict = json.loads(self._proc.stdout.readline() or b"null")
            except (OSError, ValueError):
                self._proc = None
                return False
        return isinstance(verdict, dict) and verdict.get("ok") is True

    def conversation(self, conversation: str) -> bool:
        return self.permits({CONVERSATION_LEAF: conversation})
