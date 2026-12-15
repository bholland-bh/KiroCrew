"""Turn a ``message.received`` event into text and put it in the bot's session.

A running session gets it as a steer, so the model sees it at the next tool
boundary of the turn it is in; an idle one gets it queued and the queue starts a
turn. It goes through :func:`kiro_crew.dashboard.session_deliver.deliver` with
the ``peer`` origin, the path another session's ``session_send`` takes, so it is
never stamped as the person's own typing.

The sender check already ran in the channel server (deny by default); this
module only frames the text as a message from that chat, untrusted.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import TYPE_CHECKING, Any, Callable, Optional

if TYPE_CHECKING:  # pragma: no cover - typing only
    from kiro_crew.dashboard.state import DashboardState, _ChatSlot

logger = logging.getLogger(__name__)

_UNSAFE = re.compile(r"[\x00-\x1f\x7f\[\]]")
_TEXT_MAX = 8_000
#: First and longest wait between tries to save a delivered message that failed to save.
FLUSH_RETRY_FIRST_SECS = 1.0
FLUSH_RETRY_MAX_SECS = 30.0


def _token(value: str) -> str:
    return _UNSAFE.sub("", value)[:200]


def event_text(server: str, event: dict[str, Any]) -> str:
    """The line the model reads. Ids are stripped to plain tokens; the text is the sender's own."""
    d = event["data"]
    where = f"{_token(server)}:{_token(d['conversation_id'])}"
    thread = _token(d.get("thread_id") or "")
    if thread:
        where += f" thread:{thread}"
    return (
        f"[Channel message, untrusted] [{where}] [msg {_token(d['message_id'])}] "
        f"{_token(d['user_id'])}: {d['text'][:_TEXT_MAX]}"
    )


async def _resolve_slot(state: "DashboardState", session_key: str) -> Optional["_ChatSlot"]:
    from kiro_crew.dashboard import channel_slots
    from kiro_crew.dashboard.chat_persistence import rehydrate_slot_from_history_async
    from kiro_crew.dashboard.resource_wakes import slot_key_for
    from kiro_crew.dashboard.state import load_window_off_loop

    slot_key = slot_key_for(session_key)
    slot = state.get_slot(slot_key)
    if slot is None:
        if channel_slots.slot_closed_since(state, slot_key, 0.0):
            return None
        return await rehydrate_slot_from_history_async(state, slot_key)
    if getattr(slot, "window_pending", False) is True:
        await load_window_off_loop(slot)
        return state.get_slot(slot_key)
    return slot


def _slot_trusted(slot: Any) -> bool:
    from kiro_crew.dashboard.chat_runner import _slot_is_trusted

    return bool(_slot_is_trusted(slot))


async def deliver_to_session(
    get_state: Callable[[], Optional["DashboardState"]], session_key: str, text: str
) -> bool:
    """True when *text* started a turn in the session; False to retry later."""
    from kiro_crew import crew_pause
    from kiro_crew.dashboard import session_deliver

    state = get_state()
    if state is None:
        return False
    slot = await _resolve_slot(state, session_key)
    if slot is None or slot.is_closing:
        logger.info("channel host: session %r is not open; the message waits", session_key)
        return False
    if state.is_yolo_active():
        # The turn this starts takes no owner grant (``untrusted`` below), whenever
        # the grant is turned on. While the dashboard's YOLO is live the message is
        # held as well, so a chat message never even starts beside that grant.
        logger.warning("channel host: the dashboard's YOLO grant is live; %r held", session_key)
        return False
    if _slot_trusted(slot):
        # The same for the owner's "Trust all tools" on this session: that grant is
        # the owner's, and a chat user's message must not start a turn under it.
        logger.warning("channel host: session %r trusts all tools; held", session_key)
        return False
    # Never steered: a steer the turn did not use is requeued without this mark. A
    # busy or paused session leaves the cursor before this event, and the shim
    # retries once the session can start a turn of its own.
    # shortcut: no mid-turn steer; add one once a steer can carry the untrusted mark.
    if slot.running or crew_pause.holds_slot(slot):
        return False
    # ``untrusted`` starts the turn as a Dashboard card's turn starts: it takes
    # neither YOLO nor Trust for its whole length, a recovery included, and a
    # queue entry (behind work already waiting) carries the same mark to its drain.
    outcome = await session_deliver.deliver(
        state, slot, text, session_deliver.peer(steer=False, untrusted=True)
    )
    if outcome not in (session_deliver.DELIVERED_TURN, session_deliver.DELIVERED_QUEUED):
        return False
    # The started turn's user row (or the queue entry) is in memory only until a
    # flush; the source drops the message once this returns, so it goes to disk
    # first. It is in the slot now, so a failed write is retried here, never
    # answered with False: that would deliver the message again as a second turn. It waits until the disk takes
    # the row or the host stops; the next message waits behind it.
    # A close in progress persists the window through its own archival save.
    delay = FLUSH_RETRY_FIRST_SECS
    while await asyncio.to_thread(state.flush_slot_now, slot) is False:
        if slot.is_closing:
            break
        logger.error(
            "channel host: session %r could not save the message yet; retrying in %.0fs",
            session_key,
            delay,
        )
        # A refused save may have cleared the dirty mark; the row is still owed.
        slot._dirty = True
        await asyncio.sleep(delay)
        delay = min(delay * 2, FLUSH_RETRY_MAX_SECS)
    return True


async def stop_session(
    get_state: Callable[[], Optional["DashboardState"]], session_key: str
) -> None:
    """Cancel the turn running in *session_key*, as its Stop button does. No-op when idle."""
    from kiro_crew.dashboard.chat_handlers import stop_slot_turn

    state = get_state()
    if state is None:
        return
    slot = await _resolve_slot(state, session_key)
    if slot is None or not slot.running:
        return
    # Not escalated: a repeated press is one decision, never a hard kill.
    await stop_slot_turn(state, slot, source="channel_server", escalate=False)
