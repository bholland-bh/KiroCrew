"""The ``channel_servers`` section: chat apps served as channel MCP servers.

An owner of the :mod:`kiro_crew.config.sections` facade; it never imports the facade.
The section names no chat app: each server is an operator-named entry, and its
command, environment and bots are data. :mod:`kiro_crew.channel_host` reads it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from kiro_crew.config.fields import _meta


@dataclass
class ChannelServersConfig:
    """Channel MCP servers the gateway runs while their Feature Preview is on.

    The on/off switch is ``dashboard.feature_previews.channel_servers`` (Settings >
    Developer > Feature previews), read at gateway start by
    :func:`kiro_crew.channel_host.boot.start_channel_host`; this section holds only
    what to run.
    """

    servers: dict[str, dict[str, Any]] = field(
        default_factory=dict,
        metadata=_meta(
            "Servers",
            "Server name -> {command, env, account, bots, channel_type}. "
            "channel_type names the chat app for the channels "
            "policy and defaults to the server name; two bots on one app are two "
            "entries with the same channel_type. command is the argv "
            "list that starts the server. env is passed to that process only; a "
            "credential-shaped key (TOKEN, SECRET, PASSWORD, KEY) must be a "
            "secret://NAME reference to a Settings -> Secrets entry, never a "
            "value. bots maps a bot name to {session, allow_senders, approvers}: "
            "session is the session key new messages are delivered to, "
            "allow_senders the chat user ids the bot may hear (none means it hears "
            "no one), approvers the chat user ids whose button click answers the "
            "bot's tool approvals in the chat (none means no card; the dashboard "
            "answers). A bad "
            "entry is skipped with a warning. Takes effect after a restart.",
            restart=True,
            sensitive=True,
        ),
    )


def build_channel_servers_config(data: dict[str, Any]) -> ChannelServersConfig:
    servers = data.get("servers")
    return ChannelServersConfig(
        servers=(
            {str(k): dict(v) for k, v in servers.items() if isinstance(v, dict)}
            if isinstance(servers, dict)
            else {}
        ),
    )
