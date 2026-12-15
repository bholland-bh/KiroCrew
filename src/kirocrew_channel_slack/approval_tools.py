"""Tool-approval cards: the gateway-only tools that draw them, and what a click becomes.

Kiro Crew's channel host calls these with a bot's events key (the harness
audience), never the model. A card carries Approve and Deny buttons whose value
names the bot and the host's own request reference. A click is NOT answered
here: it becomes one ``approval.response`` event in the inbox queue, beside the
bot's messages, and the host decides whether it counts. Nothing waits on a tool
call while a person thinks.

The click row the feed hands the inbox, the ``interactive`` kind the Socket
Mode receiver journals for a button press (the fake Slack emits the same)::

    {"update_id": N, "message": {"kind": "interactive", "key", "action_id",
     "value", "user", "conversation", "message_id" (the card's ts), "thread", "ts"}}

A row that is not a press of these buttons is left to the inbox's other paths.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from kirocrew_channel_slack.guard import AUDIENCE, AUDIENCE_HARNESS, Keys

EVENT_NAME = "approval.response"
ACTION_APPROVE = "kc_approval_approve"
ACTION_DENY = "kc_approval_deny"
_DECISIONS = {ACTION_APPROVE: "approve", ACTION_DENY: "deny"}
#: Slack's own cap on a section's text is 3,000; these keep a card under it.
TITLE_MAX = 300
REASON_MAX = 500
ARGUMENTS_MAX = 1_500
TEXT_MAX = 1_000
MAX_ID = 200
_USER_ID = re.compile(r"[A-Za-z0-9]{1,40}")


def _escape(text: str) -> str:
    """Plain text for mrkdwn: no links, mentions or ``<!channel>`` can be formed."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _code(text: str) -> str:
    return "```" + _escape(text).replace("```", "'''") + "```"


def card_blocks(
    bot: str,
    request_id: str,
    title: str,
    reason: str,
    arguments: str,
    arguments_length: int = 0,
) -> list[dict[str, Any]]:
    lines = [f"*Approval needed:* {_escape(title[:TITLE_MAX])}"]
    if reason:
        lines.append(f"_{_escape(reason[:REASON_MAX])}_")
    blocks: list[dict[str, Any]] = [
        {"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(lines)}}
    ]
    if arguments:
        blocks.append(
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": _code(arguments[:ARGUMENTS_MAX])},
            }
        )
    total = max(arguments_length, len(arguments))
    shown = min(len(arguments), ARGUMENTS_MAX)
    if total > shown:
        # The approver must know there is more than the card shows.
        blocks.append(
            {
                "type": "context",
                "elements": [
                    {
                        "type": "mrkdwn",
                        "text": f"Cut: showing {shown:,} of {total:,} characters. "
                        "Read the whole call in the dashboard before you approve.",
                    }
                ],
            }
        )

    def button(label: str, action_id: str, style: str) -> dict[str, Any]:
        value = json.dumps({"b": bot, "r": request_id}, separators=(",", ":"))
        return {
            "type": "button",
            "text": {"type": "plain_text", "text": label},
            "action_id": action_id,
            "value": value,
            "style": style,
        }

    blocks.append(
        {
            "type": "actions",
            "elements": [
                button("Approve", ACTION_APPROVE, "primary"),
                button("Deny", ACTION_DENY, "danger"),
            ],
        }
    )
    return blocks


def _clip(value: Any) -> str:
    return str(value if value is not None else "")[:MAX_ID]


def approval_event(channel: str, account: str, update: dict[str, Any]) -> dict[str, Any] | None:
    """The queue event for one click row, or None when the row is not one of our buttons."""
    a = update.get("message") or {}
    if a.get("kind") != "interactive":
        return None
    decision = _DECISIONS.get(str(a.get("action_id", "")))
    try:
        value = json.loads(str(a.get("value") or ""))
    except ValueError:
        return None
    if decision is None or not isinstance(value, dict):
        return None
    bot, request_id = value.get("b"), value.get("r")
    if not isinstance(bot, str) or not isinstance(request_id, str) or not bot or not request_id:
        return None
    try:
        when = float(a.get("ts") or 0)
    except (TypeError, ValueError):
        when = 0.0
    raw_ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when))
    data = {
        "schema": 1,
        "kind": "approval_response",
        "channel_type": channel,
        "account": account,
        "bot": _clip(bot),
        "request_id": _clip(request_id),
        "decision": decision,
        "user_id": _clip(a.get("user")),
        "conversation_id": _clip(a.get("conversation")),
        "message_id": _clip(a.get("message_id")),
        "thread_id": _clip(a.get("thread")),
        "raw_ts": raw_ts,
    }
    return {
        "eventId": f"{channel}:{account}:{_clip(a.get('key') or update['update_id'])}",
        "name": EVENT_NAME,
        "timestamp": raw_ts,
        "data": data,
        "cursor": str(update["update_id"]),
    }


def register(mcp: MCPServer[Any], api: Any, keys: Keys) -> None:
    """Add the three gateway-only approval tools to *mcp*."""
    meta = {AUDIENCE: AUDIENCE_HARNESS}

    def host_bot(ctx: Context) -> str:
        who = keys.lookup(ctx.headers)
        if who is None or who[1] != AUDIENCE_HARNESS:
            raise ToolError("approval cards are drawn by Kiro Crew, not by the model")
        return who[0]

    @mcp.tool(
        meta=meta,
        description="Kiro Crew only: post a tool-approval card with Approve and Deny buttons.",
    )
    async def post_approval(
        ctx: Context,
        conversation: str,
        request_id: str,
        title: str,
        thread_id: str = "",
        reason: str = "",
        arguments: str = "",
        arguments_length: int = 0,
    ) -> dict[str, Any]:
        bot = host_bot(ctx)
        r = await api.web_call(
            "chat.postMessage",
            channel=conversation,
            thread_ts=thread_id or None,
            text=f"Approval needed: {title[:TITLE_MAX]}",
            blocks=card_blocks(bot, request_id, title, reason, arguments, arguments_length),
        )
        return {"message_id": r.get("ts"), "conversation": conversation}

    @mcp.tool(
        meta=meta,
        description="Kiro Crew only: replace an approval card's buttons with what happened.",
    )
    async def update_approval(
        ctx: Context, conversation: str, message_id: str, text: str, by_user: str = ""
    ) -> dict[str, Any]:
        host_bot(ctx)
        line = _escape(text[:TEXT_MAX])
        if _USER_ID.fullmatch(by_user):
            # Only a plain member id becomes a mention, so it cannot carry markup.
            line += f" (<@{by_user}>)"
        await api.web_call(
            "chat.update",
            channel=conversation,
            ts=message_id,
            text=text[:TEXT_MAX],
            blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": line}}],
        )
        return {"ok": True}

    @mcp.tool(
        meta=meta,
        description="Kiro Crew only: tell one person, privately, why their click changed nothing.",
    )
    async def notify_user(
        ctx: Context, conversation: str, user: str, text: str, thread_id: str = ""
    ) -> dict[str, Any]:
        host_bot(ctx)
        await api.web_call(
            "chat.postEphemeral",
            channel=conversation,
            user=user,
            text=text[:TEXT_MAX],
            thread_ts=thread_id or None,
        )
        return {"ok": True}
