"""Inbound queue with a cursor, shaped like SEP-3415 ``events/poll``.

The platform feed is read by one task (:meth:`Inbox.run`). Every message
becomes one ``message.received`` event whose cursor is the platform's own
update number, so a cursor survives a restart of this process.

Durability: a message the feed handed over is written to the state file
before any caller can see it, and stays there until every bot that may see it
has acked past it (a poll with a later cursor is the ack). A ``kill -9`` at any
point loses nothing and the state file is replaced atomically, so a crash in
mid-write never leaves half a file. Measured in the channels-as-MCP experiment
(``RESULTS.md`` (f)): a cursor alone lost 1 message per kill at 1,000 msg/s; the
durable queue lost 0.

Sender check: a bot sees only events whose sender is on that bot's allow list.
The list is deny by default: a bot with no list sees nothing. ``"*"`` on the
list lets every person through (the bot's own posts are still dropped).
A click on an
approval card (``approval.response``, see :mod:`approval_tools`) is the one
exception: it goes to the bot named on the card whoever clicked, because Kiro
Crew decides who may answer an approval and tells a refused clicker why.
"""

from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import anyio

from kirocrew_channel_slack.approval_tools import EVENT_NAME as APPROVAL_EVENT
from kirocrew_channel_slack.approval_tools import approval_event
from kirocrew_channel_slack.files import file_rows, files_line

#: The longest a poll may wait, whatever the caller asks.
MAX_TIMEOUT_MS = 60_000
#: Events returned by one poll; the cursor then stops at the last one returned.
PAGE = 50
#: Size caps on what a platform message may put in an event.
MAX_TEXT = 8_000
MAX_ID = 200
#: Events kept for bots that have not acked them yet; the oldest go first past it.
MAX_PENDING = 10_000

#: ``fetch(offset)`` returns platform updates with ``update_id >= offset``. It may
#: block while the platform has nothing new.
Fetch = Callable[[int], Awaitable[list[dict[str, Any]]]]


def _clip(value: Any, limit: int) -> str:
    return str(value if value is not None else "")[:limit]


class Inbox:
    def __init__(
        self,
        channel: str,
        account: str,
        fetch: Fetch,
        allow: dict[str, list[str]],
        state_file: Path | None,
        own_user_ids: frozenset[str] = frozenset(),
        log: Callable[..., None] = lambda event, /, **kw: None,
        on_event: Callable[[dict[str, Any]], None] = lambda event: None,
    ):
        self.channel, self.account, self.fetch = channel, account, fetch
        self.allow = {bot: frozenset(users) for bot, users in allow.items()}
        self.state_file = state_file
        self.own = own_user_ids
        self.log = log
        self.on_event = on_event
        self.changed = anyio.Event()
        st: dict[str, Any] = {}
        if state_file and state_file.exists():
            st = json.loads(state_file.read_text(encoding="utf-8"))
        self.acked: dict[str, int] = {b: int(c) for b, c in (st.get("acked") or {}).items()}
        self.events: list[dict[str, Any]] = list(st.get("pending") or [])
        self.fetched = int(st.get("fetched", 0))

    async def run(self) -> None:
        self.log("inbox_start", fetched=self.fetched, pending=len(self.events))
        while True:
            ups = await self.fetch(self.fetched + 1)
            added = False
            for u in ups:
                uid = int(u["update_id"])
                if uid <= self.fetched:
                    continue
                self.fetched = uid
                m = u.get("message") or {}
                click = approval_event(self.channel, self.account, u)
                if click is not None:
                    # One of our approval buttons: never delivered as a message too.
                    self.events.append(click)
                    added = True
                    continue
                if str(m.get("user", "")) in self.own:
                    continue  # the bot's own post echoed back
                event = self._event(u)
                self.events.append(event)
                self.on_event(event)
                added = True
            if len(self.events) > MAX_PENDING:
                # A bot that never polls must not grow the queue without end.
                dropped = len(self.events) - MAX_PENDING
                self.events = self.events[dropped:]
                self.log("queue_overflow", dropped=dropped)
            if ups:
                # Written before anyone can see the events: the feed may already
                # have forgotten them (Telegram-style confirm-on-fetch).
                self._save()
            if added:
                self.changed.set()
                self.changed = anyio.Event()
            if not ups:
                await anyio.sleep(0.05)

    def _event(self, u: dict[str, Any]) -> dict[str, Any]:
        m = u["message"]
        files = file_rows(m.get("files"))
        file_text = files_line(files)
        data = {
            "schema": 1,
            "channel_type": self.channel,
            "account": self.account,
            "user_id": _clip(m.get("user"), MAX_ID),
            "conversation_id": _clip(m.get("conversation"), MAX_ID),
            "thread_id": _clip(m.get("thread"), MAX_ID),
            "message_id": _clip(m.get("message_id"), MAX_ID),
            # Files the person attached show as "(file) <id> <name> <type> <size> bytes"
            # lines under the text; download_file fetches one by id.
            "text": _clip(m.get("text"), MAX_TEXT - len(file_text)) + file_text,
            # JSON list of {id, name, mimetype, size}; data stays flat strings.
            "files": json.dumps(files),
            "is_mention": "true" if m.get("mentions_bot") else "false",
            # message, reaction, interactive (a button click), stop (Slack's Stop
            # button on an agent session) or title (a person renamed the session).
            "kind": _clip(m.get("kind") or "message", MAX_ID),
            "action_id": _clip(m.get("action_id"), MAX_ID),
            "value": _clip(m.get("value"), MAX_TEXT),
            "person_origin": "true",
            "sender_is_bot": "false",
            "raw_ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(m.get("ts") or 0))),
        }
        # A reaction names the message it is on, so its own key keeps its eventId apart.
        event_key = _clip(m.get("key") or data["message_id"], MAX_ID)
        return {
            "eventId": f"{self.channel}:{self.account}:{event_key}",
            "name": "message.received",
            "timestamp": data["raw_ts"],
            "data": data,
            "cursor": str(u["update_id"]),
        }

    def ack(self, bot: str, cursor: int) -> None:
        """*bot* has every event up to *cursor*; drop what no bot still needs."""
        if cursor <= self.acked.get(bot, 0):
            return
        self.acked[bot] = cursor
        floor = min(self.acked.get(b, 0) for b in self.allow) if self.allow else cursor
        self.events = [e for e in self.events if int(e["cursor"]) > floor]
        self._save()

    def _save(self) -> None:
        if not self.state_file:
            return
        st = {"fetched": self.fetched, "acked": self.acked, "pending": self.events}
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(st), encoding="utf-8")
        from kiro_crew.atomic_write import replace_with_retry

        replace_with_retry(tmp, self.state_file)

    def visible(self, bot: str, after: int) -> tuple[list[dict[str, Any]], int]:
        """Events after *after* this bot may see, and the cursor of the last one looked at."""
        allowed = self.allow.get(bot, frozenset())
        out: list[dict[str, Any]] = []
        last = after
        for e in self.events:
            c = int(e["cursor"])
            if c <= after:
                continue
            if e["name"] == APPROVAL_EVENT:
                # A click goes to the bot whose card it was, whoever clicked: the
                # host decides who may answer, and tells a refused clicker why.
                seen = e["data"]["bot"] == bot
            else:
                seen = "*" in allowed or e["data"]["user_id"] in allowed
            if seen:
                if len(out) == PAGE:
                    break  # the cursor must stop at the last event returned
                out.append(e)
            else:
                self.log("dropped_sender", bot=bot, eventId=e["eventId"])
            last = c
        return out, last

    def clicks(self, bot: str, after: int) -> list[dict[str, Any]]:
        """This bot's approval clicks after *after* (paged by the caller's own cursor)."""
        return self._clicks(bot, after)

    def _clicks(self, bot: str, after: int) -> list[dict[str, Any]]:
        """Approval clicks on this bot's cards, and Stop presses from people it hears.

        Both answer the turn that is running, so neither may wait behind a message
        that waits for that turn to end.
        """
        allowed = self.allow.get(bot, frozenset())

        def control(e: dict[str, Any]) -> bool:
            if e["name"] == APPROVAL_EVENT:
                return bool(e["data"].get("bot") == bot)
            return e["data"].get("kind") == "stop" and (
                "*" in allowed or e["data"].get("user_id") in allowed
            )

        out = [e for e in self.events if int(e["cursor"]) > after and control(e)]
        return out[:PAGE]

    async def poll(self, bot: str, cursor: int, timeout_s: float) -> dict[str, Any]:
        self.ack(bot, cursor)
        end = time.monotonic() + timeout_s
        while True:
            evs, last = self.visible(bot, cursor)
            left = end - time.monotonic()
            if evs or left <= 0:
                break
            with anyio.move_on_after(left):
                await self.changed.wait()
            cursor = max(cursor, last)
        more = len(evs) == PAGE and self.visible(bot, last)[0] != []
        return {"events": evs, "cursor": str(max(last, cursor)), "hasMore": more, "nextPollMs": 0}
