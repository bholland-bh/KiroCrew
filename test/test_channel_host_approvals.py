"""Approval cards for channel-server bots: the relay's checks and the settings field."""

from __future__ import annotations

import asyncio
import sys
from typing import Any

import pytest

from kiro_crew.channel_host import approvals, settings, shim
from kiro_crew.channel_host.approvals import ApprovalRelay, ApprovalSource, Pending


class _Source(ApprovalSource):
    def __init__(self) -> None:
        self.live: dict[str, Pending] = {}
        self.decided: list[tuple[str, bool]] = []

    def pending(self, session_key: str) -> list[Pending]:
        return list(self.live.values())

    def decide(self, session_key: str, item: Pending, allow: bool) -> bool:
        if item.key not in self.live:
            return False
        del self.live[item.key]
        self.decided.append((item.key, allow))
        return True


def _relay(source: _Source, allowed: bool = True) -> tuple[ApprovalRelay, list[tuple[str, dict]]]:
    calls: list[tuple[str, dict]] = []

    async def permitted(server: str) -> bool:
        return allowed

    ready = asyncio.Event()
    ready.set()
    relay = ApprovalRelay(
        "chat", "momo", "dashboard:s", ("U1",), lambda: "http://x", "k", ready, source, permitted
    )

    async def call(tool: str, args: dict[str, Any]) -> dict[str, Any]:
        calls.append((tool, args))
        return {"message_id": "M1"} if tool == "post_approval" else {"ok": True}

    relay._call = call  # type: ignore[method-assign]
    relay.heard({"data": {"conversation_id": "C1", "message_id": "T1"}})
    return relay, calls


def _click(nonce: str, user: str = "U1", decision: str = "approve") -> dict[str, Any]:
    return {
        "data": {
            "request_id": nonce,
            "user_id": user,
            "decision": decision,
            "conversation_id": "C1",
            "message_id": "M1",
            "thread_id": "T1",
        }
    }


async def _carded(source: _Source) -> tuple[ApprovalRelay, list[tuple[str, dict]], str]:
    source.live["k1"] = Pending("k1", "run x", "why", "x --y")
    relay, calls = _relay(source)
    await relay.sweep()
    post = [a for t, a in calls if t == "post_approval"]
    assert len(post) == 1 and post[0]["conversation"] == "C1" and post[0]["thread_id"] == "T1"
    return relay, calls, post[0]["request_id"]


class TestRelay:
    @pytest.mark.asyncio
    async def test_the_approver_answers_once_and_a_second_click_changes_nothing(self) -> None:
        source = _Source()
        relay, calls, nonce = await _carded(source)
        assert await relay.on_click(_click(nonce)) == "approved"
        assert await relay.on_click(_click(nonce, decision="deny")) == "late"
        assert source.decided == [("k1", True)]
        texts = [a["text"] for t, a in calls if t == "update_approval"]
        assert texts == [approvals.APPROVED_TEXT, approvals.APPROVED_TEXT + approvals.LATE_TEXT]

    @pytest.mark.asyncio
    async def test_someone_else_is_told_and_nothing_is_answered(self) -> None:
        source = _Source()
        relay, calls, nonce = await _carded(source)
        assert await relay.on_click(_click(nonce, user="U2")) == "not_approver"
        assert source.decided == [] and "k1" in source.live
        assert [t for t, _ in calls] == ["post_approval", "notify_user"]

    @pytest.mark.asyncio
    async def test_policy_refuses_an_approve_but_not_a_deny(self) -> None:
        source = _Source()
        source.live["k1"] = Pending("k1", "run x", "", "")
        relay, _calls = _relay(source, allowed=False)
        await relay.sweep()
        nonce = next(iter(relay._cards))
        assert await relay.on_click(_click(nonce)) == "policy"
        assert await relay.on_click(_click(nonce, decision="deny")) == "denied"
        assert source.decided == [("k1", False)]

    @pytest.mark.asyncio
    async def test_a_prompt_that_ended_retires_its_card_and_a_late_click_is_ignored(self) -> None:
        source = _Source()
        relay, calls, nonce = await _carded(source)
        source.live.clear()  # timed out, or answered on the dashboard
        await relay.sweep()
        assert calls[-1] == (
            "update_approval",
            {"conversation": "C1", "message_id": "M1", "text": approvals.ENDED_TEXT, "by_user": ""},
        )
        assert await relay.on_click(_click(nonce)) == "late"
        assert source.decided == []

    @pytest.mark.asyncio
    async def test_an_unknown_card_is_ignored(self) -> None:
        relay, _calls = _relay(_Source())
        assert await relay.on_click(_click("never-posted")) == "late"

    @pytest.mark.asyncio
    async def test_no_card_without_a_place_to_post(self) -> None:
        source = _Source()
        source.live["k1"] = Pending("k1", "t", "", "")
        relay, calls = _relay(source)
        relay.place = None
        await relay.sweep()
        await relay.sweep()
        assert calls == []


def test_approvers_default_to_none_and_must_be_user_ids() -> None:
    base = {"command": [sys.executable], "bots": {"momo": {"session": "s"}}}
    spec = settings.parse_server("chat", base)
    assert spec is not None and spec.bots[0].approvers == ()
    spec = settings.parse_server(
        "chat", {**base, "bots": {"momo": {"session": "s", "approvers": ["U1"]}}}
    )
    assert spec is not None and spec.bots[0].approvers == ("U1",)
    bad = settings.parse_server(
        "chat", {**base, "bots": {"momo": {"session": "s", "approvers": "U1"}}}
    )
    assert bad is not None and bad.bots == ()


def test_the_shim_accepts_a_well_formed_click_and_refuses_a_malformed_one() -> None:
    click = {
        "eventId": "chat:a:interactive:1",
        "name": "approval.response",
        "cursor": "3",
        "data": {
            "conversation_id": "C1",
            "message_id": "M1",
            "user_id": "U1",
            "request_id": "n",
            "decision": "approve",
        },
    }
    assert shim.valid_event(click)
    assert not shim.valid_event({**click, "data": {**click["data"], "request_id": 1}})
    assert not shim.valid_event({**click, "name": "approval.other"})


@pytest.mark.asyncio
async def test_a_click_asks_the_policy_with_the_entry_s_channel_type(tmp_path: Any) -> None:
    from kiro_crew.channel_host.host import ChannelHost

    spec = settings.parse_server(
        "chat-b",
        {
            "command": [sys.executable],
            "channel_type": "chat",
            "bots": {"momo": {"session": "s", "approvers": ["U1"]}},
        },
    )
    assert spec is not None
    asked: list[str] = []

    async def permitted(member: str) -> bool:
        asked.append(member)
        return True

    host = ChannelHost([spec], tmp_path, lambda *a: None, lambda env: env, _Source(), permitted)
    assert await host.relays[("chat-b", "momo")].permitted("chat-b") is True
    assert asked == ["chat"]


@pytest.mark.asyncio
async def test_an_approve_from_a_conversation_the_posture_dropped_is_refused(tmp_path: Any) -> None:
    from kiro_crew.channel_host.host import _ask_as

    async def permitted(member: str) -> bool:
        return True

    async def only_c1(member: str, conversation: str) -> bool:
        return conversation == "C1"

    ask = _ask_as(permitted, "chat", only_c1)
    assert await ask("C1") is True
    assert await ask("C9") is False
