"""The events shim: plain code that polls one channel server for one bot.

It plays the part a harness plays once it speaks MCP Events. It long-polls the
server's ``events_poll`` tool (the SEP-3415 ``events/poll`` shape: ``{name,
cursor, timeoutMs}`` in, ``{events, cursor, hasMore, nextPollMs}`` out) with the
bot's events key, and hands each new event to ``deliver``. No model runs here.

Nothing is lost on a restart of either side:

* the server keeps an event until this bot polls with a later cursor;
* this shim stores the cursor on disk only after ``deliver`` took the event,
  so a crash between the two re-delivers that event once, and ``eventId``
  drops it if this process already delivered it.

A ``deliver`` that answers False (the session cannot take it now) stops the
batch: the cursor stays before that event and the next poll returns it again.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from kiro_crew.atomic_write import atomic_write
from kiro_crew.channel_host.mcp_http import ChannelServerError, McpHttpClient

logger = logging.getLogger(__name__)

POLL_TIMEOUT_MS = 20_000
#: Wait after a failed poll or a refused delivery; doubles to the cap.
RETRY_FIRST_SECS = 0.5
RETRY_CAP_SECS = 30.0
#: Event ids remembered per shim to drop a re-delivery.
SEEN_MAX = 2_000
_EVENT_NAME = "message.received"
#: A click on a tool-approval card (:mod:`kiro_crew.channel_host.approvals`).
_APPROVAL_EVENT = "approval.response"
#: Click pages read per held poll; the rest wait for the next one.
CLICK_PAGES_MAX = 20
_CURSOR = re.compile(r"^[0-9]{1,20}$")

Deliver = Callable[[dict[str, Any]], Awaitable[bool]]


class CursorStore:
    """One owner-only JSON file per server: ``{bot: cursor}``."""

    def __init__(self, path: Path):
        self.path = path

    def load(self, bot: str) -> str:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8")).get(bot, "0")
        except (OSError, ValueError, AttributeError):
            return "0"
        return value if isinstance(value, str) and _CURSOR.fullmatch(value) else "0"

    def save(self, bot: str, cursor: str) -> None:
        try:
            current = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(current, dict):
                current = {}
        except (OSError, ValueError):
            current = {}
        current[bot] = cursor
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(self.path, json.dumps(current), restrict_to_owner=True)


#: The string fields each event kind must carry.
_FIELDS = {
    _EVENT_NAME: ("channel_type", "conversation_id", "message_id", "user_id", "text"),
    _APPROVAL_EVENT: ("conversation_id", "message_id", "user_id", "request_id", "decision"),
}


def valid_event(event: object) -> bool:
    """Shape check on untrusted server output: flat string data, a numeric cursor."""
    if not isinstance(event, dict) or event.get("name") not in _FIELDS:
        return False
    data = event.get("data")
    if not isinstance(data, dict) or not isinstance(event.get("eventId"), str):
        return False
    if not isinstance(event.get("cursor"), str) or not _CURSOR.fullmatch(event["cursor"]):
        return False
    return all(isinstance(data.get(k), str) for k in _FIELDS[event["name"]])


class EventsShim:
    def __init__(
        self,
        server: str,
        bot: str,
        url: Callable[[], str],
        events_key: str,
        cursors: CursorStore,
        deliver: Deliver,
        *,
        timeout_ms: int = POLL_TIMEOUT_MS,
    ):
        self.server, self.bot, self.url, self.key = server, bot, url, events_key
        self.cursors, self.deliver, self.timeout_ms = cursors, deliver, timeout_ms
        self.cursor = cursors.load(bot)
        self._seen: OrderedDict[str, None] = OrderedDict()

    def _remember(self, event_id: str) -> None:
        self._seen[event_id] = None
        while len(self._seen) > SEEN_MAX:
            self._seen.popitem(last=False)

    async def _answer_held_clicks(self, client: Any) -> None:
        """Deliver this bot's approval clicks past a held message, keeping the cursor.

        The prompt a click answers may be what keeps the session from taking the held
        message, so the click must not wait behind it, however many messages sit in
        between: the server answers this query with clicks only and acks nothing.
        """
        # Its own page position, from the held cursor on: the message cursor itself
        # stays put, so nothing before the held message is acked.
        after = self.cursor
        for _ in range(CLICK_PAGES_MAX):
            out = await client.call_tool(
                "events_poll",
                {"name": _APPROVAL_EVENT, "cursor": after, "timeoutMs": 0},
                timeout=30,
            )
            for event in out.get("events") or []:
                if (
                    valid_event(event)
                    and (event["name"] == _APPROVAL_EVENT or event["data"].get("kind") == "stop")
                    and event["eventId"] not in self._seen
                    and await self.deliver(event)
                ):
                    # Remembered, so the replay from the held cursor skips it.
                    self._remember(event["eventId"])
            nxt = out.get("cursor")
            if not out.get("hasMore") or not isinstance(nxt, str) or not _CURSOR.fullmatch(nxt):
                return
            if int(nxt) <= int(after):
                return
            after = nxt

    async def _take(self, out: dict[str, Any]) -> bool:
        """Deliver one page; True when every event in it was taken."""
        for event in out.get("events") or []:
            if not valid_event(event):
                logger.warning(
                    "channel host: %s/%s dropped a malformed event", self.server, self.bot
                )
                continue
            if event["eventId"] in self._seen:
                self.cursor = event["cursor"]
                continue
            if not await self.deliver(event):
                return False
            self._remember(event["eventId"])
            self.cursor = event["cursor"]
            self.cursors.save(self.bot, self.cursor)
        cursor = out.get("cursor")
        if isinstance(cursor, str) and _CURSOR.fullmatch(cursor) and int(cursor) > int(self.cursor):
            # Past events this bot may not see: nothing was delivered for them.
            self.cursor = cursor
            self.cursors.save(self.bot, self.cursor)
        return True

    async def run(self) -> None:
        delay = RETRY_FIRST_SECS
        while True:
            try:
                async with McpHttpClient(self.url(), self.key) as client:
                    while True:
                        out = await client.call_tool(
                            "events_poll",
                            {
                                "name": _EVENT_NAME,
                                "cursor": self.cursor,
                                "timeoutMs": self.timeout_ms,
                            },
                            timeout=self.timeout_ms / 1000 + 30,
                        )
                        if not await self._take(out):
                            # A held message is not a failure: look again soon, so
                            # a click or a Stop press past it is not left waiting
                            # on the growing back-off failed polls use.
                            await self._answer_held_clicks(client)
                            await asyncio.sleep(RETRY_FIRST_SECS)
                            continue
                        delay = RETRY_FIRST_SECS
            except (ChannelServerError, OSError) as exc:
                logger.info(
                    "channel host: %s/%s poll failed (%s); retrying", self.server, self.bot, exc
                )
            await asyncio.sleep(delay)
            delay = min(delay * 2, RETRY_CAP_SECS)
