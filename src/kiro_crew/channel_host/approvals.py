"""Put a bot session's tool approvals on its chat as buttons, and take the click back.

One :class:`ApprovalRelay` per bot that names ``approvers``. It watches the bot's
session for a tool prompt that waits, asks the channel server to draw a card for
it (``post_approval``, a gateway-only tool called with the bot's events key) and
forgets the card once the prompt ends. A click comes back through the events
shim as an ``approval.response`` event, never as a tool result, so no tool call
is held open while a person decides.

What a click must pass before it answers anything, all on the gateway:

1. the clicker is one of the bot's ``approvers`` (deny by default: no list, no card);
2. an approve is still allowed by the ``channels`` governance policy for this
   server (a deny always passes: refusing the tool is what a deny-all wants);
3. the card's reference names a prompt that still waits: the same request, the
   same permission row, its future not yet settled. That check and the answer are
   one step with no await between them, and the answer goes through the
   decision registry the dashboard uses, so the first answer wins.

A click that fails 1 or 2 leaves the card as it is and tells the clicker
privately. A click on a card whose prompt ended (answered here or elsewhere,
timed out, the turn stopped, or a gateway restart) changes nothing and the card
says so.

The card reference is a random nonce, not the engine's request id: those recur
across sessions and processes.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from kiro_crew.channel_host.mcp_http import ChannelServerError, McpHttpClient

logger = logging.getLogger(__name__)

EVENT_NAME = "approval.response"
#: How often the relay looks for a new or ended prompt.
# shortcut: polls the live approval registry; upgrade to a callback from the
# permission prompt if 0.5 s before the card shows up turns out to matter.
WATCH_SECS = 0.5
#: Ended cards remembered, so a late click on one gets the card's ending again.
ENDED_MAX = 500
CALL_TIMEOUT_SECS = 30.0

NOT_APPROVER_TEXT = "Only this bot's owner can answer this approval. Nothing changed."
POLICY_TEXT = "Approving from this chat is turned off by policy. Nothing changed."
ENDED_TEXT = "This approval is no longer waiting (answered elsewhere, timed out or stopped)."
LATE_TEXT = " A later click changed nothing."
APPROVED_TEXT = "Approved."
DENIED_TEXT = "Denied."


@dataclass(frozen=True)
class Pending:
    """One tool prompt that waits now. ``key`` names it and no other prompt."""

    key: str
    title: str
    reason: str
    arguments: str
    handle: Any = field(default=None, compare=False)
    #: The whole input's length when *arguments* was cut before it got here; 0 reads
    #: as ``len(arguments)``. The card says when it shows less than the whole.
    arguments_length: int = 0


class ApprovalSource:
    """The gateway's tool prompts for one session; the gateway binding overrides both."""

    def pending(self, session_key: str) -> list[Pending]:
        raise NotImplementedError

    def decide(self, session_key: str, item: Pending, allow: bool) -> bool:
        """Answer *item* if it still waits; True when this answer was the one taken.

        Must not await: the caller checks and answers in one step.
        """
        raise NotImplementedError


@dataclass
class _Card:
    pending: Pending
    conversation: str
    message_id: str


class ApprovalRelay:
    def __init__(
        self,
        server: str,
        bot: str,
        session_key: str,
        approvers: tuple[str, ...],
        url: Callable[[], str],
        events_key: str,
        ready: asyncio.Event,
        source: ApprovalSource,
        permitted: Callable[[str], Awaitable[bool]],
    ):
        self.server, self.bot, self.session_key = server, bot, session_key
        self.approvers = frozenset(approvers)
        self.url, self.key, self.ready = url, events_key, ready
        self.source, self.permitted = source, permitted
        #: Where the bot was last spoken to: ``(conversation, thread)``.
        self.place: tuple[str, str] | None = None
        self._cards: dict[str, _Card] = {}
        self._by_key: dict[str, str] = {}
        #: Prompts no card is drawn for (nowhere to post, or the post failed).
        self._skipped: set[str] = set()
        #: nonce -> (the card's last text, who answered it).
        self._ended: OrderedDict[str, tuple[str, str]] = OrderedDict()

    def heard(self, event: dict[str, Any]) -> None:
        """Remember where a delivered message came from; cards go to that thread."""
        d = event.get("data") or {}
        conversation = str(d.get("conversation_id") or "")
        if conversation:
            self.place = (conversation, str(d.get("thread_id") or d.get("message_id") or ""))

    async def _call(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        async with McpHttpClient(self.url(), self.key) as client:
            return await client.call_tool(tool, args, timeout=CALL_TIMEOUT_SECS)

    def _end(self, nonce: str, text: str, by: str = "") -> _Card | None:
        card = self._cards.pop(nonce, None)
        if card is not None:
            self._by_key.pop(card.pending.key, None)
        self._ended[nonce] = (text, by)
        while len(self._ended) > ENDED_MAX:
            self._ended.popitem(last=False)
        return card

    async def _update(self, conversation: str, message_id: str, text: str, by: str = "") -> None:
        try:
            await self._call(
                "update_approval",
                {
                    "conversation": conversation,
                    "message_id": message_id,
                    "text": text,
                    "by_user": by,
                },
            )
        except (ChannelServerError, OSError) as exc:
            logger.info("channel host: %s/%s card update failed (%s)", self.server, self.bot, exc)

    async def _tell(self, d: dict[str, str], text: str) -> None:
        try:
            await self._call(
                "notify_user",
                {
                    "conversation": d["conversation_id"],
                    "user": d["user_id"],
                    "text": text,
                    "thread_id": d.get("thread_id", ""),
                },
            )
        except (ChannelServerError, OSError) as exc:
            logger.info("channel host: %s/%s notice failed (%s)", self.server, self.bot, exc)

    async def _post(self, item: Pending) -> None:
        if self.place is None:
            self._skipped.add(item.key)
            return
        nonce = secrets.token_urlsafe(16)
        conversation, thread = self.place
        # Known before the post: the chat app shows the card before the post call
        # returns, and a click in that gap must find it.
        card = _Card(item, conversation, "")
        self._cards[nonce] = card
        self._by_key[item.key] = nonce
        try:
            out = await self._call(
                "post_approval",
                {
                    "conversation": conversation,
                    "thread_id": thread,
                    "request_id": nonce,
                    "title": item.title,
                    "reason": item.reason,
                    "arguments": item.arguments,
                    "arguments_length": max(item.arguments_length, len(item.arguments)),
                },
            )
        except (ChannelServerError, OSError) as exc:
            # The dashboard still shows the prompt; it is not posted twice.
            logger.warning("channel host: %s/%s card post failed (%s)", self.server, self.bot, exc)
            self._cards.pop(nonce, None)
            self._by_key.pop(item.key, None)
            self._skipped.add(item.key)
            return
        card.message_id = card.message_id or str(out.get("message_id") or "")

    async def sweep(self) -> None:
        """Draw a card for each new prompt; retire the card of each ended one."""
        live = {p.key: p for p in self.source.pending(self.session_key)}
        for nonce, card in list(self._cards.items()):
            if card.pending.key not in live:
                self._end(nonce, ENDED_TEXT)
                await self._update(card.conversation, card.message_id, ENDED_TEXT)
        self._skipped &= set(live)
        for key, item in live.items():
            if key not in self._by_key and key not in self._skipped:
                await self._post(item)

    async def run(self) -> None:
        while True:
            await self.ready.wait()
            try:
                await self.sweep()
            except Exception:  # noqa: BLE001 - one bad sweep must not end the relay
                logger.exception("channel host: %s/%s approval sweep failed", self.server, self.bot)
            await asyncio.sleep(WATCH_SECS)

    async def on_click(self, event: dict[str, Any]) -> str:
        """Act on one ``approval.response`` event; returns what happened, for logs and tests."""
        d = {k: str(v) for k, v in (event.get("data") or {}).items()}
        nonce, user = d.get("request_id", ""), d.get("user_id", "")
        allow = d.get("decision") == "approve"
        card = self._cards.get(nonce)
        if card is None:
            ending, by = self._ended.get(nonce, (ENDED_TEXT, ""))
            await self._update(d["conversation_id"], d["message_id"], ending + LATE_TEXT, by)
            return "late"
        if not card.message_id:
            card.message_id = d["message_id"]  # clicked before the post call returned
        if user not in self.approvers:
            await self._tell(d, NOT_APPROVER_TEXT)
            return "not_approver"
        if allow and not await self.permitted(str(d.get("conversation_id") or "")):
            await self._tell(d, POLICY_TEXT)
            return "policy"
        # From here to the answer nothing awaits: the prompt checked is the prompt answered.
        live = {p.key: p for p in self.source.pending(self.session_key)}
        item = live.get(card.pending.key)
        taken = item is not None and self.source.decide(self.session_key, item, allow)
        if not taken:
            self._end(nonce, ENDED_TEXT)
            await self._update(card.conversation, card.message_id, ENDED_TEXT + LATE_TEXT)
            return "late"
        text = APPROVED_TEXT if allow else DENIED_TEXT
        self._end(nonce, text, user)
        logger.info(
            "channel host: %s/%s approval %s from chat", self.server, self.bot, d.get("decision")
        )
        await self._update(card.conversation, card.message_id, text, user)
        return "approved" if allow else "denied"
