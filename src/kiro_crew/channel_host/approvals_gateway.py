"""The gateway's side of :class:`~kiro_crew.channel_host.approvals.ApprovalSource`.

It reads the same live registry the Owner approval routes read
(:func:`kiro_crew.dashboard.crew_api_approvals.live_approvals`: a chat turn's own
tool prompts, their text redacted when the gateway stored them) and answers
through the same pinned resolver, so a click settles the one request its card
was drawn for and the first answer wins over the dashboard's.

Only a session's own tool prompts are carded, and never a deny-rule override card,
which only the dashboard may approve. A background request (cron,
subagent, task run) stays with the dashboard, and so does an MCP elicitation.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from kiro_crew.channel_host.approvals import ApprovalSource, Pending


class GatewayApprovals(ApprovalSource):
    def __init__(self, get_state: Callable[[], Any]):
        self.get_state = get_state

    def pending(self, session_key: str) -> list[Pending]:
        from kiro_crew.dashboard.crew_api_approvals import live_approvals
        from kiro_crew.dashboard.deny_override import is_deny_override_card
        from kiro_crew.dashboard.resource_wakes import slot_key_for

        state = self.get_state()
        if state is None:
            return []
        slot_key = slot_key_for(session_key)
        out = []
        slot = state._slots.get(slot_key)
        for a in live_approvals(state):
            origin, key, mid = a.target
            if origin != "native" or key != slot_key:
                continue
            if slot is not None and is_deny_override_card(slot.messages, a.request_id):
                # Overriding a deny rule is the dashboard's alone (the Owner route
                # answers approval_requires_dashboard), so no chat card is drawn.
                continue
            out.append(
                Pending(
                    key=f"{key}\x00{a.request_id}\x00{mid}",
                    title=a.tool,
                    reason=a.reason,
                    arguments=a.arguments,
                    handle=a,
                    arguments_length=a.arguments_length or len(a.arguments),
                )
            )
        return out

    def decide(self, session_key: str, item: Pending, allow: bool) -> bool:
        from kiro_crew.shared_crew import decisions

        state = self.get_state()
        live = item.handle
        _origin, slot_key, mid = live.target
        slot = state._slots.get(slot_key) if state is not None else None
        future = slot._approval_futures.get(live.request_id) if slot is not None else None
        if (
            slot is None
            or future is None
            or future is not live.future
            or future.done()
            or slot.approval_instance(live.request_id) != mid
        ):
            return False
        # A deny refuses this one call and lets the turn go on, as the Owner route's does.
        reply = decisions.resolve_pinned_slot_approval(
            state, None, slot, live.request_id, future, approved=allow, rejected_once=not allow
        )
        return reply is not None and reply[0] == 200
