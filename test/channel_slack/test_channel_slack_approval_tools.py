"""Approval cards: the click row parser and the card's escaping."""

from __future__ import annotations

import json

from kirocrew_channel_slack.approval_tools import (
    ACTION_APPROVE,
    ACTION_DENY,
    ARGUMENTS_MAX,
    EVENT_NAME,
    approval_event,
    card_blocks,
)


def _row(action_id: str = ACTION_APPROVE, value: object = None, **over: object) -> dict:
    msg = {
        "kind": "interactive",
        "key": "interactive:1.000001:U1",
        "action_id": action_id,
        "value": json.dumps({"b": "momo", "r": "nonce1"}) if value is None else value,
        "user": "U1",
        "conversation": "C1",
        "message_id": "1.000002",
        "thread": "1.000000",
        "ts": 1.0,
    }
    msg.update(over)
    return {"update_id": 7, "message": msg}


def test_a_click_becomes_one_approval_event_naming_bot_nonce_and_clicker() -> None:
    ev = approval_event("slack", "acct", _row())
    assert ev is not None
    assert ev["name"] == EVENT_NAME and ev["cursor"] == "7"
    assert ev["eventId"] == "slack:acct:interactive:1.000001:U1"
    d = ev["data"]
    assert (d["kind"], d["bot"], d["request_id"], d["decision"], d["user_id"]) == (
        "approval_response",
        "momo",
        "nonce1",
        "approve",
        "U1",
    )
    assert approval_event("slack", "acct", _row(ACTION_DENY))["data"]["decision"] == "deny"  # type: ignore[index]


def test_a_click_on_another_button_or_a_bad_value_is_dropped() -> None:
    assert approval_event("slack", "acct", _row("some_other_button")) is None
    assert approval_event("slack", "acct", _row(kind="message")) is None
    assert approval_event("slack", "acct", _row(value="not json")) is None
    assert approval_event("slack", "acct", _row(value=json.dumps({"b": "momo"}))) is None


def test_the_card_cannot_form_a_mention_or_close_its_code_block() -> None:
    blocks = card_blocks("momo", "n", "<!channel> hi", "", "a```b")
    text = json.dumps(blocks)
    assert "<!channel>" not in text and "&lt;!channel&gt;" in text
    assert blocks[1]["text"]["text"].count("```") == 2
    values = [json.loads(e["value"]) for e in blocks[-1]["elements"]]
    assert values == [{"b": "momo", "r": "n"}] * 2


def test_a_card_says_when_it_shows_less_than_the_whole_call() -> None:
    whole = card_blocks("momo", "n", "run", "", "x" * 10, arguments_length=5_000)
    cut = [b for b in whole if b["type"] == "context"]
    assert cut and "10 of 5,000 characters" in cut[0]["elements"][0]["text"]
    long = card_blocks("momo", "n", "run", "", "y" * (ARGUMENTS_MAX + 9))
    assert any(b["type"] == "context" for b in long)
    short = card_blocks("momo", "n", "run", "", "z" * 10)
    assert not any(b["type"] == "context" for b in short)
