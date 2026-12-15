"""``crew.chat`` on ``POST /v1/conversations`` and ``POST .../archive``: an app opens a
chat the owner sees in the sidebar, drives it one turn at a time, and closes it.

The routes run on ``test_crew_api_grant_turn``'s harness, whose middleware sets what
token auth sets for a verified credential and whose stand-in for ``_run_chat`` writes
rows to the slot a turn runs in.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import Mock

import pytest
from test_crew_api_grant_turn import (  # noqa: F401 -- the autouse fixture registers by import
    AS_OWNER,
    BOT,
    GRANT,
    OTHER_GRANT,
    _as_grant,
    _contract_error,
    _hermetic_home,
)
from test_crew_api_grant_turn import client as _grant_turn_client
from test_crew_api_grant_turn import grants as _grants_fixture
from test_slot_metadata_codec import _read_back, _slot_folds, _state

from kiro_crew.dashboard import crew_api_chat_conversations as work_chats
from kiro_crew.dashboard import create_rate_limit
from kiro_crew.dashboard.crew_api_conversations import CONVERSATIONS_KEY, Caller
from kiro_crew.dashboard.slot_persistence import metadata_codec as codec

client = _grant_turn_client
_base_grants = _grants_fixture

WRITE = "responses:write bots:chat chats:write"
CLAIM = f"local-grant:{GRANT}"
PATH = "/v1/conversations"


@pytest.fixture
def grants(_base_grants) -> Mock:
    """The harness's grant store, which also answers :meth:`grant` for the label."""
    store = _base_grants
    store.grant = Mock(
        side_effect=lambda grant_id: {"grant_id": grant_id, "client_name": "Notely"}
    )
    return store


@pytest.fixture(autouse=True)
def _preview_on(monkeypatch):
    monkeypatch.setattr(work_chats, "_preview_on", lambda: True)
    monkeypatch.setattr(create_rate_limit, "allow_create", lambda verb, key: True)


async def _open(client, chat: Any, scopes: str = WRITE, grant: str = GRANT, **extra: Any):
    body = {"metadata": {}, "crew": {"chat": chat}, **extra}
    response = await client.post(PATH, json=body, headers=_as_grant(grant, scopes))
    return response, await response.json()


async def _turn(client, conversation: str, text: str = "hello", model: str = BOT):
    response = await client.post(
        "/v1/responses",
        json={"model": model, "input": text, "conversation": conversation},
        headers=_as_grant(scopes=WRITE),
    )
    return response, await response.json()


def _slot_of(client, conversation: str) -> Any:
    return client.state._slots.get("resp-g-c-" + conversation.removeprefix("conv_"))


@pytest.mark.asyncio
async def test_an_app_opens_a_chat_its_grant_owns_with_its_name(client) -> None:
    client.state._tags = [{"id": "tag1", "name": "needs-review"}]
    response, body = await _open(
        client, {"title": "  Fix issue 123 ", "folder": "Issue bot", "tags": ["Needs-Review"]}
    )

    assert response.status == 200, body
    assert body["crew"]["chat"] == {
        "title": "Fix issue 123",
        "folder": "Issue bot",
        "tags": ["Needs-Review"],
        "state": "open",
    }
    slot = _slot_of(client, body["id"])
    assert slot is not None
    assert (slot._app, slot.title, slot.tags) == (CLAIM, "Fix issue 123", ["tag1"])
    assert slot._crew_chat_app == {"id": GRANT, "name": "Notely"}
    assert slot.memory_mode == "incognito"
    # Shown in the sidebar: not a request's own session that nobody views.
    assert not getattr(slot, "_dashboard_card_exempt", False)
    (folder,) = [f for f in client.state._folders if f["id"] == slot.folder_id]
    assert (folder["name"], folder["owner_app"]) == ("Issue bot", CLAIM)
    record = client.app[CONVERSATIONS_KEY].load(body["id"], Caller(GRANT))
    assert record["chat"]["slot"] == slot.key
    assert slot.to_dict()["crew_chat_app"] == {"id": GRANT, "name": "Notely"}


@pytest.mark.asyncio
async def test_a_second_chat_uses_the_grants_folder_and_never_the_owners(client) -> None:
    client.state._folders.append({"id": "own1", "name": "Issue bot", "parent_id": ""})
    _r, first = await _open(client, {"folder": "Issue bot"})
    _r, second = await _open(client, {"folder": "issue BOT"})

    one, two = _slot_of(client, first["id"]), _slot_of(client, second["id"])
    assert one.folder_id == two.folder_id != "own1"
    assert [f["id"] for f in client.state._folders if f["name"].casefold() == "issue bot"] == [
        "own1",
        one.folder_id,
    ]


@pytest.mark.asyncio
async def test_with_the_preview_off_crew_chat_is_ignored(client, monkeypatch) -> None:
    monkeypatch.setattr(work_chats, "_preview_on", lambda: False)
    response, body = await _open(client, {"title": "x"})

    assert response.status == 200, body
    assert "chat" not in body["crew"]
    assert _slot_of(client, body["id"]) is None
    assert "chat" not in client.app[CONVERSATIONS_KEY].load(body["id"], Caller(GRANT))


@pytest.mark.parametrize(
    ("chat", "scopes", "status", "code"),
    [
        ({"title": "x"}, "responses:write bots:chat", 403, "insufficient_scope"),
        ("x", WRITE, 400, "invalid_request"),
        ({"title": "x", "model": "y"}, WRITE, 400, "invalid_request"),
        ({"title": "x" * 81}, WRITE, 400, "invalid_request"),
        ({"folder": "a/b"}, WRITE, 400, "invalid_request"),
        ({"folder": ".hidden"}, WRITE, 400, "invalid_request"),
        ({"folder": "a\x07b"}, WRITE, 400, "invalid_request"),
        ({"tags": "x"}, WRITE, 400, "invalid_request"),
        ({"tags": ["nobody-has-this"]}, WRITE, 400, "invalid_request"),
    ],
)
@pytest.mark.asyncio
async def test_a_chat_that_is_refused_leaves_nothing(client, chat, scopes, status, code) -> None:
    before = set(client.state._slots)
    response, body = await _open(client, chat, scopes=scopes)

    _contract_error(response, body, status, code)
    assert set(client.state._slots) == before
    assert client.app[CONVERSATIONS_KEY].listed(Caller(GRANT)) == []


@pytest.mark.asyncio
async def test_the_owner_has_the_dashboard_and_is_refused_crew_chat(client) -> None:
    response = await client.post(PATH, json={"crew": {"chat": {}}}, headers=AS_OWNER)
    _contract_error(response, await response.json(), 400, "invalid_request")


@pytest.mark.asyncio
async def test_opening_chats_is_charged_to_the_grants_session_budget(client, monkeypatch) -> None:
    asked: list[tuple[str, str]] = []

    def _over(verb: str, key: str) -> bool:
        asked.append((verb, key))
        return False

    monkeypatch.setattr(create_rate_limit, "allow_create", _over)
    response, body = await _open(client, {"title": "x"})

    _contract_error(response, body, 429, "rate_limited")
    assert asked == [(create_rate_limit.SESSION_CREATE, CLAIM)]
    assert client.app[CONVERSATIONS_KEY].listed(Caller(GRANT)) == []


@pytest.mark.asyncio
async def test_each_turn_runs_in_the_chat_with_only_its_own_input(client) -> None:
    _r, opened = await _open(client, {"title": "Work"})
    slot = _slot_of(client, opened["id"])

    first, one = await _turn(client, opened["id"], "first question")
    second, two = await _turn(client, opened["id"], "second question")

    assert (first.status, second.status) == (200, 200), (one, two)
    assert [entry["slot"] for entry in client.turn.entered] == [slot, slot]
    # The session holds what came before: no earlier turn is replayed into the prompt.
    assert "first question" not in client.turn.entered[1]["message"]
    assert "second question" in client.turn.entered[1]["message"]
    assert _slot_of(client, opened["id"]) is slot
    record = client.app[CONVERSATIONS_KEY].load(opened["id"], Caller(GRANT))
    assert record["turns"] == [one["id"], two["id"]]


@pytest.mark.asyncio
async def test_a_turn_while_the_chat_runs_one_is_409_and_nothing_queues(client) -> None:
    _r, opened = await _open(client, {"title": "Work"})
    slot = _slot_of(client, opened["id"])
    slot._turn_admission_reserved = True  # the owner typed a message and its turn runs

    response, body = await _turn(client, opened["id"])

    _contract_error(response, body, 409, "response_in_progress")
    assert client.turn.entered == []


@pytest.mark.asyncio
async def test_a_turn_that_names_another_bot_than_the_chat_ran_is_409(client) -> None:
    _r, opened = await _open(client, {"title": "Work"})
    await _turn(client, opened["id"])
    client.grants.bots_a_turn_may_run.side_effect = lambda grant_id, now_is: [BOT, "writer"]

    response, body = await _turn(client, opened["id"], model="writer")

    _contract_error(response, body, 409, "chat_bot_fixed")


@pytest.mark.asyncio
async def test_after_the_owner_closed_the_chat_a_turn_is_409_and_it_reads_closed(client) -> None:
    _r, opened = await _open(client, {"title": "Work"})
    client.state._slots.pop(_slot_of(client, opened["id"]).key)

    response, body = await _turn(client, opened["id"])
    _contract_error(response, body, 409, "chat_closed")
    read = await client.get(f"{PATH}/{opened['id']}", headers=_as_grant(scopes=WRITE + " conversations:read"))
    assert (await read.json())["crew"]["chat"]["state"] == "closed"


@pytest.mark.asyncio
async def test_archive_closes_the_chat_keeps_the_conversation_and_ends_its_turns(
    client, monkeypatch
) -> None:
    closed: list[str] = []

    async def _close_slot(state, slot, name, **_kwargs) -> None:
        closed.append(name)
        state._slots.pop(name, None)

    monkeypatch.setattr("kiro_crew.dashboard.chat_handlers.close_slot", _close_slot)
    _r, opened = await _open(client, {"title": "Work"})
    key = _slot_of(client, opened["id"]).key

    response = await client.post(f"{PATH}/{opened['id']}/archive", headers=_as_grant(scopes=WRITE))
    body = await response.json()

    assert response.status == 200, body
    assert (closed, body["crew"]["chat"]["state"]) == ([key], "archived")
    turn, refused = await _turn(client, opened["id"])
    _contract_error(turn, refused, 409, "chat_archived")
    # Twice is the same answer, and it closes nothing again.
    again = await client.post(f"{PATH}/{opened['id']}/archive", headers=_as_grant(scopes=WRITE))
    assert (again.status, closed) == (200, [key])


@pytest.mark.asyncio
async def test_archive_while_a_turn_runs_is_409_and_leaves_the_chat_open(client) -> None:
    _r, opened = await _open(client, {"title": "Work"})
    _slot_of(client, opened["id"])._turn_admission_reserved = True

    response = await client.post(f"{PATH}/{opened['id']}/archive", headers=_as_grant(scopes=WRITE))

    _contract_error(response, await response.json(), 409, "response_in_progress")
    assert _slot_of(client, opened["id"]) is not None
    record = client.app[CONVERSATIONS_KEY].load(opened["id"], Caller(GRANT))
    assert record["chat"]["archived"] is False


@pytest.mark.asyncio
async def test_archive_is_not_found_for_a_plain_conversation_and_another_grants_chat(
    client,
) -> None:
    plain = await client.post(PATH, json={}, headers=_as_grant(scopes=WRITE))
    _r, theirs = await _open(client, {"title": "x"}, grant=OTHER_GRANT)
    for conversation in ((await plain.json())["id"], theirs["id"]):
        response = await client.post(
            f"{PATH}/{conversation}/archive", headers=_as_grant(scopes=WRITE)
        )
        _contract_error(response, await response.json(), 404, "not_found")
    assert _slot_of(client, theirs["id"]) is not None


@pytest.mark.asyncio
async def test_archive_needs_chats_write(client) -> None:
    _r, opened = await _open(client, {"title": "Work"})
    response = await client.post(
        f"{PATH}/{opened['id']}/archive", headers=_as_grant(scopes="responses:write bots:chat")
    )
    _contract_error(response, await response.json(), 403, "insufficient_scope")
    assert _slot_of(client, opened["id"]) is not None


@pytest.mark.asyncio
async def test_delete_closes_the_chat_before_the_records_go(client, monkeypatch) -> None:
    closed: list[str] = []

    async def _close_slot(state, slot, name, **_kwargs) -> None:
        closed.append(name)
        state._slots.pop(name, None)

    monkeypatch.setattr("kiro_crew.dashboard.chat_handlers.close_slot", _close_slot)
    _r, opened = await _open(client, {"title": "Work"})
    key = _slot_of(client, opened["id"]).key

    response = await client.delete(f"{PATH}/{opened['id']}", headers=_as_grant(scopes=WRITE))

    assert response.status == 200, await response.json()
    assert closed == [key]
    assert client.app[CONVERSATIONS_KEY].load(opened["id"], Caller(GRANT)) is None


@pytest.mark.asyncio
async def test_a_conversation_record_without_a_chat_still_reads(client) -> None:
    response = await client.post(PATH, json={}, headers=_as_grant(scopes=WRITE))
    body = await response.json()
    assert response.status == 200 and "chat" not in body["crew"]
    store = client.app[CONVERSATIONS_KEY]
    assert "chat" not in await asyncio.to_thread(store.load, body["id"], Caller(GRANT))


# ── the label on the metadata line ──────────────────────────────────────────

LABEL = {"id": GRANT, "name": "Notely"}


@pytest.mark.parametrize("purpose", sorted(codec.PURPOSES))
def test_the_label_is_saved_and_read_back_and_a_resume_keeps_the_chat_the_grants(
    purpose, tmp_path, monkeypatch
) -> None:
    state = _state(tmp_path, monkeypatch)
    source = state.get_or_create_slot("resp-g-c-0123", app=CLAIM)
    source._crew_chat_app = dict(LABEL)
    meta = json.loads(json.dumps(codec.encode(source, folds=_slot_folds(source))))
    assert meta["crew_chat_app"] == LABEL
    state._slots.pop(source.key)

    fresh, _applied, _baseline = _read_back(state, meta, purpose, name="resp-g-c-0123")

    assert fresh._crew_chat_app == LABEL
    # A History resume takes no app from the line, except this one: the chat stays
    # the grant's, so its tool calls still wait for the owner.
    assert fresh._app == CLAIM


@pytest.mark.parametrize(
    "line",
    [
        {"app": "", "crew_chat_app": LABEL},
        {"app": f"local-grant:{OTHER_GRANT}", "crew_chat_app": LABEL},
        {"app": CLAIM, "crew_chat_app": {"id": GRANT}},
        {"app": CLAIM, "crew_chat_app": {"id": GRANT, "name": 7}},
        {"app": CLAIM, "crew_chat_app": "Notely"},
    ],
)
def test_a_label_the_gateway_did_not_write_is_not_taken(line, tmp_path, monkeypatch) -> None:
    state = _state(tmp_path, monkeypatch)
    meta = {"_type": "metadata", "created_at": "2026-01-01T00:00:00", **line}

    fresh, _applied, _baseline = _read_back(state, meta, codec.RESUME, name="resp-g-c-0456")

    assert fresh._crew_chat_app is None
    assert fresh._app == ""
