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

import logging
import re
from typing import TYPE_CHECKING, Any, Callable, Optional

if TYPE_CHECKING:  # pragma: no cover - typing only
    from kiro_crew.dashboard.state import DashboardState, _ChatSlot

logger = logging.getLogger(__name__)

_UNSAFE = re.compile(r"[\x00-\x1f\x7f\[\]]")
_TEXT_MAX = 8_000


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


async def deliver_to_session(
    get_state: Callable[[], Optional["DashboardState"]], session_key: str, text: str
) -> bool:
    """True when the session took *text*: steered into its turn or started a turn."""
    from kiro_crew import crew_pause
    from kiro_crew.dashboard import session_deliver
    from kiro_crew.dashboard.session_control_parts.delivery_containment import containment_meta

    state = get_state()
    if state is None:
        return False
    slot = await _resolve_slot(state, session_key)
    if slot is None or slot.is_closing:
        logger.info("channel host: session %r is not open; the message waits", session_key)
        return False
    if state.is_yolo_active() and state.yolo_reaches(slot):
        # A peer delivery carries no channel provenance, so a dashboard-only YOLO
        # grant would reach the turn this message starts. Hold it instead: a chat
        # message must never run under the dashboard's own grant.
        logger.warning(
            "channel host: session %r runs under the dashboard's YOLO grant; held", session_key
        )
        return False
    if slot.running:
        outcome = await session_deliver.deliver(
            state,
            slot,
            text,
            session_deliver.peer(steer=True),
            admission=containment_meta(state, slot),
        )
        if outcome in (session_deliver.DELIVERED_STEERED, session_deliver.DELIVERED_REQUEUED):
            return True
    # Never queued: a queue entry from a peer delivery carries no channel
    # provenance, so a later drain (after a restart under ``--approval yolo``, say)
    # would run it as a dashboard turn. A busy or paused session leaves the cursor
    # before this event and the shim retries once the session can start a turn.
    # No await sits between this check and the start, so the slot cannot turn busy
    # in between.
    if slot.running or crew_pause.holds_slot(slot):
        return False
    outcome = await session_deliver.deliver(state, slot, text, session_deliver.peer(steer=False))
    return outcome == session_deliver.DELIVERED_TURN
