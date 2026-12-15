"""The desktop agent's six routes: the machine owner alone, on macOS, then the panel's moves.

Every route refuses the Computer Use shim's internal credential, then an app token,
then anyone the owner gate refuses (another dashboard session, a Shared Crew teammate
by path), and answers 404 off macOS. Ask seats the ``[Desktop agent request]`` entry on
the desktop chat and sets the run going; stop, pause and resume move the hold; every
change pushes one state frame to the host owner's sockets. The handlers run behind a
stand-in middleware that publishes the claims ``token_auth`` would, the real owner
predicate decides, and the hold runs on fakes whose poll never starts.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request
from teammate_caller import enable_teammates, publish_teammate

from kiro_crew.computer_use.desktop_agent import hold as hold_mod
from kiro_crew.computer_use.desktop_agent import identity
from kiro_crew.computer_use.types import AppRef
from kiro_crew.computer_use.types_tools import TOOL_CLICK, TOOL_TYPE_TEXT
from kiro_crew.config.section_builders import _build_computer_use_config
from kiro_crew.config.sections_computer_use import ComputerUseDesktopAgentConfig
from kiro_crew.dashboard.chat_utils_slots import effective_session_key
from kiro_crew.dashboard.handlers import computer_use_desktop_agent as mod
from kiro_crew.dashboard.state_parts.chat_slot import _ChatSlot
from kiro_crew.dashboard.state_parts.slot_directory import SlotOrigin, request_slot_origin
from kiro_crew.shared_crew.teammate_access import (
    COMPUTER_USE_DESKTOP_AGENT_PATH_PREFIXES,
    is_owner_only_for_teammates,
)
from kiro_crew.testing.synthetic_credentials import SAMPLE_SLACK_BOT_TOKEN

OWNER = "owner-subject"
BASE = mod.PATH
ROUTES = (
    ("GET", BASE),
    ("POST", f"{BASE}/summon"),
    ("POST", f"{BASE}/ask"),
    ("POST", f"{BASE}/stop"),
    ("POST", f"{BASE}/pause"),
    ("POST", f"{BASE}/resume"),
)
ON = mod.Facts(computer_use_on=True, screenshots=False, mode="plan", speak_replies=True)
OFF = mod.Facts(computer_use_on=False)
STATE_KEYS = {
    "available",
    "reason",
    "screenshots",
    "speak_replies",
    "mode",
    "slot",
    "session_key",
    "run",
}


class _State:
    """The dashboard state the routes read: the owner, the slots, the two pushes."""

    def __init__(self) -> None:
        self.owner_id = OWNER
        self._slots: dict[str, _ChatSlot] = {}
        self.frames: list[dict[str, Any]] = []
        self.slot_pushes = 0
        self.created_origins: list[Any] = []
        self.subagents: Any = None

    def get_or_create_slot(self, name: Any, *, origin: Any = None, **_: Any) -> _ChatSlot:
        self.created_origins.append(origin)
        n = len(self._slots) + 1
        slot = _ChatSlot(f"chat-{n}")
        slot._origin = origin or ""
        slot.created_at = f"2026-12-15T00:00:{n:02d}+00:00"
        self._slots[slot.key] = slot
        return slot

    def push_slots_update(self) -> None:
        self.slot_pushes += 1

    async def deliver_ws_host_owners_frame(self, frame: dict[str, Any]) -> int:
        self.frames.append(frame)
        return 1


class _Idle:
    """No person input for a long while."""

    def __call__(self, _event_type: int) -> float:
        return 1_000.0


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> hold_mod.Hold:
    """The gateway's hold, replaced by one on fakes whose poll thread never runs."""
    fresh = hold_mod.Hold(idle_reader=_Idle(), frontmost=lambda _pid: True, clock=lambda: 50.0)
    monkeypatch.setattr(fresh, "_start_poller_locked", lambda: None)
    monkeypatch.setattr(hold_mod, "_HOLD", fresh)
    yield fresh
    fresh.reset()


@pytest.fixture(autouse=True)
def _quiet_audit(_floor_monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    _floor_monkeypatch.setenv("KIROCREW_HOME", str(tmp_path))
    _floor_monkeypatch.setattr(
        "kiro_crew.sel.sel", lambda: SimpleNamespace(log_api_access=lambda **_: None)
    )


class _Facts:
    def __init__(self) -> None:
        self.facts = ON

    def __call__(self) -> mod.Facts:
        return self.facts


@pytest.fixture
def facts(monkeypatch: pytest.MonkeyPatch) -> _Facts:
    reader = _Facts()
    monkeypatch.setattr(mod, "read_facts", reader)
    return reader


def _claims(request: Any, who: str) -> None:
    if who == "owner":
        request["app"], request["user"], request["is_dashboard_user"] = "", OWNER, True
    elif who == "teammate":
        publish_teammate(request)
    elif who == "app":
        request["app"], request["user"] = "some-app", "app:some-app"
    elif who == "internal":
        request["internal_auth"] = True
        request["app"], request["user"], request["is_dashboard_user"] = "", OWNER, True
    elif who == "other-session":
        request["app"], request["user"], request["is_dashboard_user"] = "", "slack:U0123", True


class _Who:
    def __init__(self, who: str) -> None:
        self.who = who


def _app(who: _Who, state: _State, *, macos: bool = True) -> web.Application:
    @web.middleware
    async def claims(request: web.Request, handler: Any) -> web.StreamResponse:
        _claims(request, who.who)
        return await handler(request)

    app = web.Application(middlewares=[claims])
    app["state"] = state
    app.router.add_get(BASE, mod.api_desktop_agent_read)
    app.router.add_post(f"{BASE}/summon", mod.api_desktop_agent_summon)
    app.router.add_post(f"{BASE}/ask", mod.api_desktop_agent_ask)
    app.router.add_post(f"{BASE}/stop", mod.api_desktop_agent_stop)
    app.router.add_post(f"{BASE}/pause", mod.api_desktop_agent_pause)
    app.router.add_post(f"{BASE}/resume", mod.api_desktop_agent_resume)
    mod.bind_desktop_agent(app, is_macos=lambda: macos)
    return app


class _Panel:
    """One gateway app and its client, with the pushes drained after each call."""

    def __init__(self, client: TestClient, app: web.Application, state: _State, who: _Who):
        self.client = client
        self.app = app
        self.state = state
        self.who = who

    @property
    def agent(self) -> mod.DesktopAgent:
        agent = mod.desktop_agent_for(self.app)
        assert agent is not None
        return agent

    async def drain(self) -> None:
        """Wait for every state push in flight. Waits on the tasks, not the set: a
        finished task leaves the set on a later loop turn."""
        while True:
            pending = [task for task in self.agent._pushes if not task.done()]
            if not pending:
                return
            await asyncio.gather(*pending)

    async def call(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        if method == "GET":
            resp = await self.client.get(path)
        elif body is None:
            resp = await self.client.post(path)
        else:
            resp = await self.client.post(path, json=body)
        payload = await resp.json()
        await self.drain()
        return resp.status, payload


@pytest_asyncio.fixture
async def panel(held, facts) -> Any:
    state = _State()
    who = _Who("owner")
    app = _app(who, state)
    async with TestClient(TestServer(app)) as client:
        yield _Panel(client, app, state, who)


async def _call_as(who: str, method: str, path: str, *, macos: bool = True) -> tuple[int, Any]:
    state = _State()
    async with TestClient(TestServer(_app(_Who(who), state, macos=macos))) as client:
        resp = await (client.get(path) if method == "GET" else client.post(path, json={}))
        return resp.status, await resp.json()


# ── who may call ──


@pytest.mark.parametrize(("method", "path"), ROUTES)
@pytest.mark.asyncio
async def test_the_internal_secret_is_refused(held, facts, method: str, path: str) -> None:
    status, body = await _call_as("internal", method, path)
    assert (status, body["error"]) == (403, "internal_secret_required")
    assert held.snapshot().state == hold_mod.RUN_IDLE


@pytest.mark.parametrize(("method", "path"), ROUTES)
@pytest.mark.asyncio
async def test_an_app_token_is_refused(held, facts, method: str, path: str) -> None:
    status, body = await _call_as("app", method, path)
    assert (status, body["error"]) == (403, "dashboard_user_required")


@pytest.mark.parametrize(("method", "path"), ROUTES)
@pytest.mark.asyncio
async def test_a_caller_with_no_claims_is_refused(held, facts, method: str, path: str) -> None:
    status, body = await _call_as("anon", method, path)
    assert (status, body["error"]) == (403, "dashboard_user_required")


@pytest.mark.parametrize(("method", "path"), ROUTES)
@pytest.mark.asyncio
async def test_another_dashboard_session_is_refused(held, facts, method: str, path: str) -> None:
    status, body = await _call_as("other-session", method, path)
    assert (status, body["code"]) == (403, "owner_only")


@pytest.mark.parametrize(("method", "path"), ROUTES)
@pytest.mark.asyncio
async def test_a_teammate_is_refused(held, facts, monkeypatch, method: str, path: str) -> None:
    enable_teammates(monkeypatch)
    status, body = await _call_as("teammate", method, path)
    assert (status, body["code"]) == (403, "owner_only")
    assert held.snapshot().state == hold_mod.RUN_IDLE


@pytest.mark.asyncio
async def test_the_teammate_row_covers_every_route() -> None:
    assert COMPUTER_USE_DESKTOP_AGENT_PATH_PREFIXES == (BASE,)
    for method, path in ROUTES:
        assert is_owner_only_for_teammates(make_mocked_request(method, path))


@pytest.mark.parametrize(("method", "path"), ROUTES)
@pytest.mark.asyncio
async def test_every_route_answers_404_off_macos(held, facts, method: str, path: str) -> None:
    status, body = await _call_as("owner", method, path, macos=False)
    assert (status, body["error"]) == (404, "not_found")
    assert held.snapshot().state == hold_mod.RUN_IDLE


@pytest.mark.parametrize(("method", "path"), ROUTES)
@pytest.mark.asyncio
async def test_the_owner_is_answered(held, facts, method: str, path: str) -> None:
    status, _body = await _call_as("owner", method, path)
    assert status == 200


# ── the State ──


@pytest.mark.asyncio
async def test_the_state_reads_the_facts_and_the_run(panel: _Panel) -> None:
    status, body = await panel.call("GET", BASE)
    assert status == 200
    assert set(body) == STATE_KEYS
    assert body["available"] is True and body["reason"] == ""
    assert (body["mode"], body["speak_replies"], body["screenshots"]) == ("plan", True, False)
    assert body["run"] == {"state": "idle", "reason": "", "target_app": ""}
    assert (body["slot"], body["session_key"]) == ("", "")


@pytest.mark.asyncio
async def test_the_state_says_computer_use_is_off(panel: _Panel, facts: _Facts) -> None:
    facts.facts = OFF
    _status, body = await panel.call("GET", BASE)
    assert (body["available"], body["reason"]) == (False, mod.REASON_COMPUTER_USE_OFF)


@pytest.mark.asyncio
async def test_the_state_off_macos_says_so() -> None:
    agent = mod.DesktopAgent(_State(), is_macos=lambda: False, hold=hold_mod.Hold())
    body = agent.payload_from(ON)
    assert (body["available"], body["reason"]) == (False, mod.REASON_NOT_MACOS)


# ── ask ──


@pytest.mark.asyncio
async def test_an_ask_while_computer_use_is_off_is_refused(panel: _Panel, facts: _Facts) -> None:
    facts.facts = OFF
    status, body = await panel.call("POST", f"{BASE}/ask", {})
    assert (status, body) == (409, {"error": mod.ERR_COMPUTER_USE_OFF})
    assert panel.state._slots == {}
    assert panel.agent.hold.snapshot().state == hold_mod.RUN_IDLE


@pytest.mark.asyncio
async def test_an_ask_opens_the_desktop_chat_and_seats_the_request(panel: _Panel) -> None:
    status, body = await panel.call("POST", f"{BASE}/ask")
    assert status == 200
    slot = panel.state._slots[body["slot"]]
    assert slot._origin == SlotOrigin.DESKTOP_AGENT
    assert panel.state.created_origins == [SlotOrigin.DESKTOP_AGENT]
    assert body["session_key"] == effective_session_key(slot)
    entries = [e for e in slot._pending_context if e["source"] == mod.CONTEXT_SOURCE]
    assert len(entries) == 1
    assert str(entries[0]["content"]).startswith(mod.DESKTOP_AGENT_REQUEST_PREFIX)
    assert entries[0]["ephemeral"] is True
    assert entries[0]["maxAge"] == mod.CONTEXT_MAX_AGE_SECS
    run = panel.agent.hold.snapshot()
    assert (run.state, run.session_key, run.turn_open) == ("running", body["session_key"], True)
    assert panel.state.slot_pushes == 1
    # The hold's change pushed the State to the host owner's sockets.
    assert panel.state.frames[-1]["type"] == mod.STATE_EVENT
    assert panel.state.frames[-1]["state"]["run"]["state"] == "running"
    assert panel.state.frames[-1]["state"]["slot"] == body["slot"]


@pytest.mark.asyncio
async def test_a_second_ask_reuses_the_chat_and_replaces_its_request(panel: _Panel) -> None:
    _s, first = await panel.call("POST", f"{BASE}/ask")
    panel.agent.hold.turn_ended(first["session_key"])
    status, second = await panel.call("POST", f"{BASE}/ask")
    assert status == 200 and second["slot"] == first["slot"]
    slot = panel.state._slots[first["slot"]]
    assert [e["source"] for e in slot._pending_context] == [mod.CONTEXT_SOURCE]
    assert panel.state.slot_pushes == 1


@pytest.mark.asyncio
async def test_an_ask_keeps_other_context_on_the_chat(panel: _Panel) -> None:
    _s, first = await panel.call("POST", f"{BASE}/ask")
    slot = panel.state._slots[first["slot"]]
    slot._pending_context.append({"content": "note", "source": "other", "injectedAt": 0})
    panel.agent.hold.turn_ended(first["session_key"])
    await panel.call("POST", f"{BASE}/ask")
    assert sorted(e["source"] for e in slot._pending_context) == [mod.CONTEXT_SOURCE, "other"]


@pytest.mark.asyncio
async def test_new_opens_another_chat_and_it_becomes_current(panel: _Panel) -> None:
    _s, first = await panel.call("POST", f"{BASE}/ask")
    status, second = await panel.call("POST", f"{BASE}/ask", {"new": True})
    assert status == 200 and second["slot"] != first["slot"]
    assert panel.agent.current_slot().key == second["slot"]
    _s, state = await panel.call("GET", BASE)
    assert state["slot"] == second["slot"]


@pytest.mark.parametrize("value", ["true", 1, None, [], {}])
@pytest.mark.asyncio
async def test_new_must_be_a_bool(panel: _Panel, value: Any) -> None:
    status, body = await panel.call("POST", f"{BASE}/ask", {"new": value})
    assert (status, body) == (400, {"error": "invalid_new"})
    assert panel.state._slots == {}


@pytest.mark.asyncio
async def test_an_oversized_ask_body_is_refused(panel: _Panel) -> None:
    status, _body = await panel.call("POST", f"{BASE}/ask", {"pad": "x" * 5000})
    assert status == 413
    assert panel.state._slots == {}


@pytest.mark.asyncio
async def test_an_ask_while_the_desktop_turn_runs_is_busy(panel: _Panel) -> None:
    _s, first = await panel.call("POST", f"{BASE}/ask")
    slot = panel.state._slots[first["slot"]]
    pending = asyncio.get_running_loop().create_future()
    slot._task = pending  # type: ignore[assignment]
    try:
        for body in ({}, {"new": True}):
            status, answer = await panel.call("POST", f"{BASE}/ask", body)
            assert (status, answer) == (409, {"error": mod.ERR_BUSY})
        assert list(panel.state._slots) == [first["slot"]]
    finally:
        slot._task = None
        pending.cancel()


@pytest.mark.asyncio
async def test_a_slot_the_registry_refuses_is_busy(panel: _Panel, monkeypatch) -> None:
    def refuse(*_a: Any, **_k: Any) -> Any:
        raise ValueError("still being built")

    monkeypatch.setattr(panel.state, "get_or_create_slot", refuse)
    status, body = await panel.call("POST", f"{BASE}/ask")
    assert (status, body) == (409, {"error": mod.ERR_BUSY})
    assert panel.agent.hold.snapshot().state == hold_mod.RUN_IDLE


# ── summon and the request entry ──


@pytest.mark.asyncio
async def test_summon_keeps_the_front_app_for_the_next_ask(panel: _Panel, monkeypatch) -> None:
    front = mod.FrontApp("Notes", "com.apple.Notes", window_title="Groceries", pid=42)

    async def read() -> mod.FrontApp:
        return front

    monkeypatch.setattr(mod, "_read_front_app", read)
    status, body = await panel.call("POST", f"{BASE}/summon")
    assert (status, body) == (200, {"front_app": {"name": "Notes", "bundle_id": "com.apple.Notes"}})
    _s, asked = await panel.call("POST", f"{BASE}/ask")
    content = str(panel.state._slots[asked["slot"]]._pending_context[0]["content"])
    assert "Front app: Notes" in content
    assert "Front window: Groceries" in content
    assert f"Screen: {mod.SCREEN_TEXT_ONLY}" in content


@pytest.mark.asyncio
async def test_summon_with_nothing_found_answers_null(panel: _Panel, monkeypatch) -> None:
    async def read() -> None:
        return None

    monkeypatch.setattr(mod, "_read_front_app", read)
    status, body = await panel.call("POST", f"{BASE}/summon")
    assert (status, body) == (200, {"front_app": None})
    assert panel.agent.front is None


def test_the_request_entry_names_the_app_window_and_screen_mode() -> None:
    long_title = "w" * 300
    text = mod.request_entry_text(
        mod.FrontApp("Pages", "com.apple.Pages", window_title=f"a\nb {long_title}"),
        screenshots=True,
    )
    lines = text.split("\n")
    assert lines[0] == mod.DESKTOP_AGENT_REQUEST_PREFIX
    assert lines[2] == "Front app: Pages"
    window = lines[3][len("Front window: ") :]
    assert window.startswith("a b ") and len(window) == mod.TITLE_MAX_CHARS
    assert window.endswith("…")
    assert lines[4] == f"Screen: {mod.SCREEN_SCREENSHOTS_ON}"
    assert len(lines) == 5


def test_the_request_entry_with_no_app_says_unknown() -> None:
    text = mod.request_entry_text(None, screenshots=False)
    assert "Front app: unknown" in text and "Front window: unknown" in text


def test_a_credential_in_the_window_title_never_reaches_the_entry() -> None:
    text = mod.request_entry_text(
        mod.FrontApp("Terminal", "com.apple.Terminal", window_title=SAMPLE_SLACK_BOT_TOKEN),
        screenshots=False,
    )
    assert SAMPLE_SLACK_BOT_TOKEN not in text
    assert "Front app: Terminal" in text


def test_a_refused_entry_is_seated_without_the_window_title(monkeypatch) -> None:
    from kiro_crew.dashboard.chat_api import pending_context

    slot = _ChatSlot("chat-9")
    built = pending_context._build_pending_context_entry
    seen: list[str] = []

    def screen(target: Any, text: str, *args: Any) -> Any:
        seen.append(text)
        if "Secret window" in text:
            return None, web.json_response({"code": "context_secret_shaped"}, status=400)
        return built(target, text, *args)

    monkeypatch.setattr(pending_context, "_build_pending_context_entry", screen)
    front = mod.FrontApp("Notes", "com.apple.Notes", window_title="Secret window")
    assert mod._seat_request(slot, front, screenshots=False) is True
    assert len(seen) == 2
    content = str(slot._pending_context[0]["content"])
    assert "Secret window" not in content and "Front window: unknown" in content


# ── stop, pause, resume ──


@pytest.mark.asyncio
async def test_stop_latches_and_stops_the_chats_turn(panel: _Panel, monkeypatch) -> None:
    from kiro_crew.dashboard.chat_api import turn_stop

    _s, asked = await panel.call("POST", f"{BASE}/ask")
    slot = panel.state._slots[asked["slot"]]
    pending = asyncio.get_running_loop().create_future()
    slot._task = pending  # type: ignore[assignment]
    stopped: list[tuple[Any, str]] = []

    async def stop_slot_turn(state: Any, target: Any, **kwargs: Any) -> None:
        stopped.append((target, kwargs["source"]))

    monkeypatch.setattr(turn_stop, "stop_slot_turn", stop_slot_turn)
    try:
        status, body = await panel.call("POST", f"{BASE}/stop")
    finally:
        slot._task = None
        pending.cancel()
    assert status == 200
    assert body["run"] == {"state": "stopped", "reason": hold_mod.REASON_PERSON, "target_app": ""}
    assert stopped == [(slot, "desktop_agent")]
    assert panel.agent.hold.refusal_for(TOOL_CLICK) == hold_mod.REFUSAL_STOPPED
    assert panel.state.frames[-1]["state"]["run"]["state"] == "stopped"


@pytest.mark.asyncio
async def test_stop_with_no_turn_running_closes_the_run(panel: _Panel, monkeypatch) -> None:
    from kiro_crew.dashboard.chat_api import turn_stop

    _s, asked = await panel.call("POST", f"{BASE}/ask")
    calls: list[Any] = []

    async def stop_slot_turn(*args: Any, **kwargs: Any) -> None:
        calls.append(args)

    monkeypatch.setattr(turn_stop, "stop_slot_turn", stop_slot_turn)
    status, body = await panel.call("POST", f"{BASE}/stop")
    assert status == 200 and body["run"]["state"] == "stopped"
    assert calls == []
    run = panel.agent.hold.snapshot()
    assert (run.turn_open, run.session_key) == (False, asked["session_key"])


@pytest.mark.asyncio
async def test_pause_then_resume(panel: _Panel) -> None:
    await panel.call("POST", f"{BASE}/ask")
    _s, paused = await panel.call("POST", f"{BASE}/pause")
    assert paused["run"]["state"] == "paused"
    assert panel.agent.hold.refusal_for(TOOL_TYPE_TEXT) == hold_mod.REFUSAL_PAUSED
    _s, resumed = await panel.call("POST", f"{BASE}/resume")
    assert resumed["run"]["state"] == "running"
    assert panel.agent.hold.refusal_for(TOOL_TYPE_TEXT) is None


@pytest.mark.asyncio
async def test_pause_with_no_run_changes_nothing(panel: _Panel) -> None:
    _s, body = await panel.call("POST", f"{BASE}/pause")
    assert body["run"]["state"] == "idle"
    assert panel.state.frames == []


@pytest.mark.asyncio
async def test_turning_computer_use_off_stops_the_run_and_pushes(panel: _Panel) -> None:
    await panel.call("POST", f"{BASE}/ask")
    mod.computer_use_turned_off()
    await panel.drain()
    run = panel.agent.hold.snapshot()
    assert (run.state, run.reason) == ("stopped", hold_mod.REASON_COMPUTER_USE_OFF)
    assert panel.state.frames[-1]["state"]["run"]["reason"] == hold_mod.REASON_COMPUTER_USE_OFF


@pytest.mark.asyncio
async def test_a_change_from_another_thread_is_pushed_on_the_loop(panel: _Panel) -> None:
    await panel.call("POST", f"{BASE}/ask")
    before = len(panel.state.frames)
    delivered = asyncio.Event()
    deliver = panel.state.deliver_ws_host_owners_frame

    async def recording(frame: dict[str, Any]) -> int:
        delivered.set()
        return await deliver(frame)

    panel.state.deliver_ws_host_owners_frame = recording  # type: ignore[method-assign]
    await asyncio.to_thread(panel.agent.hold.pause, hold_mod.REASON_TAKEOVER)
    await asyncio.wait_for(delivered.wait(), timeout=10)
    await panel.drain()
    assert len(panel.state.frames) == before + 1
    assert panel.state.frames[-1]["state"]["run"]["reason"] == hold_mod.REASON_TAKEOVER


@pytest.mark.asyncio
async def test_a_failing_frame_delivery_never_fails_the_route(panel: _Panel, monkeypatch) -> None:
    async def broken(_frame: Any) -> int:
        raise ConnectionResetError("gone")

    monkeypatch.setattr(panel.state, "deliver_ws_host_owners_frame", broken)
    status, _body = await panel.call("POST", f"{BASE}/ask")
    assert status == 200


# ── the turn end, and the gateway lifecycle ──


@pytest.mark.asyncio
async def test_the_chat_turn_end_closes_the_run(panel: _Panel) -> None:
    from kiro_crew.dashboard.chat_turn import queue_cycle

    _s, asked = await panel.call("POST", f"{BASE}/ask")
    other = _ChatSlot("chat-other")
    queue_cycle._end_desktop_agent_turn(other)
    assert panel.agent.hold.snapshot().state == "running"
    queue_cycle._end_desktop_agent_turn(panel.state._slots[asked["slot"]])
    run = panel.agent.hold.snapshot()
    assert (run.state, run.reason, run.turn_open) == ("idle", hold_mod.REASON_DONE, False)


@pytest.mark.asyncio
async def test_cleanup_drops_the_lookups_and_the_listener(held, facts) -> None:
    app = _app(_Who("owner"), _State())
    async with TestClient(TestServer(app)):
        assert identity._lookups is not None
        assert held._listener is not None
    assert identity._lookups is None
    assert held._listener is None


@pytest.mark.asyncio
async def test_a_state_without_slots_binds_nothing(held) -> None:
    app = web.Application()
    mod.bind_desktop_agent(app, is_macos=lambda: True)
    assert mod.desktop_agent_for(app) is None
    assert identity._lookups is None


# ── the identity lookups ──


def test_the_slot_origin_lookup() -> None:
    state = _State()
    desk = state.get_or_create_slot(None, origin=SlotOrigin.DESKTOP_AGENT)
    plain = state.get_or_create_slot(None, origin=SlotOrigin.USER)
    lookup = mod.slot_origin_lookup(state)
    assert lookup(desk.key) == SlotOrigin.DESKTOP_AGENT
    assert lookup(effective_session_key(desk)) == SlotOrigin.DESKTOP_AGENT
    assert lookup(plain.key) == SlotOrigin.USER
    assert lookup("chat-404") == ""
    assert lookup("subagent:abc") == ""
    assert lookup("slack:123.456") == ""
    assert mod.slot_origin_lookup(SimpleNamespace())(desk.key) is None


def test_the_slot_origin_lookup_answers_unknown_when_it_fails() -> None:
    class _Broken:
        def get(self, _key: str) -> Any:
            raise RuntimeError("boom")

    assert mod.slot_origin_lookup(SimpleNamespace(_slots=_Broken()))("chat-1") is None


def test_the_parent_lookup() -> None:
    direct = SimpleNamespace(parent_session_key="dashboard:chat-1", conversation_key="")
    continued = SimpleNamespace(parent_session_key="subagent:a1", conversation_key="subagent:c9")

    class _Manager:
        all_agents = [direct, continued]

        def get(self, agent_id: str) -> Any:
            return direct if agent_id == "a1" else None

    lookup = mod.parent_lookup(SimpleNamespace(subagents=_Manager()))
    assert lookup("subagent:a1") == "dashboard:chat-1"
    assert lookup("subagent:c9") == "subagent:a1"
    assert lookup("subagent:zz") is None
    assert lookup("dashboard:chat-1") == ""
    assert mod.parent_lookup(SimpleNamespace(subagents=None))("subagent:a1") is None

    class _Broken:
        def get(self, _agent_id: str) -> Any:
            raise RuntimeError("boom")

    assert mod.parent_lookup(SimpleNamespace(subagents=_Broken()))("subagent:a1") is None


def test_no_request_made_slot_takes_the_desktop_agent_origin() -> None:
    """Only the ask route opens a desktop chat: the generic create derives USER or APP."""
    for app_name in ("", "some-app", SlotOrigin.DESKTOP_AGENT):
        for cron in ("", "cron:job-1"):
            assert request_slot_origin(app_name, cron_creator=cron) != SlotOrigin.DESKTOP_AGENT


# ── the front app ──


class _Svc:
    def __init__(self, apps: list[AppRef], front: dict[int, "bool | None"]) -> None:
        self.apps = apps
        self.front = front

    def session_refusal(self) -> None:
        return None

    def list_apps(self) -> list[AppRef]:
        return list(self.apps)

    def frontmost(self, app: AppRef) -> "bool | None":
        return self.front.get(app.pid)

    def anchor_verifier(self) -> None:
        return None


CREW = AppRef(name="Kiro Crew", pid=11, bundle_id="dev.kiro.crew.app", window_title="Kiro Crew")
NOTES = AppRef(name="Notes", pid=12, bundle_id="com.apple.Notes", window_title="Groceries")
MAIL = AppRef(name="Mail", pid=13, bundle_id="com.apple.mail", window_title="Inbox")


@pytest.fixture
def desk(monkeypatch: pytest.MonkeyPatch) -> Any:
    from kiro_crew.computer_use import enable_state, policy, service

    holder = SimpleNamespace(svc=_Svc([], {}), on=True, refused=False)
    monkeypatch.setattr(enable_state, "load_state", lambda: {})
    monkeypatch.setattr(enable_state, "is_enabled", lambda _s=None: holder.on)
    monkeypatch.setattr(
        enable_state, "load_policy_config", lambda _s=None: SimpleNamespace(bot_name="")
    )
    monkeypatch.setattr(service, "get_shared_service", lambda: holder.svc)
    monkeypatch.setattr(
        policy,
        "check_app",
        lambda *_a, **_k: "refused" if holder.refused else None,
    )
    return holder


def test_the_front_app_skips_kiro_crew(desk) -> None:
    desk.svc = _Svc([CREW, NOTES, MAIL], {11: True, 12: False, 13: False})
    front = mod.read_front_app()
    assert front == mod.FrontApp("Notes", "com.apple.Notes", "Groceries", 12)


def test_the_front_app_is_the_frontmost_one(desk) -> None:
    desk.svc = _Svc([CREW, NOTES, MAIL], {11: False, 12: False, 13: True})
    front = mod.read_front_app()
    assert front is not None and front.name == "Mail"


@pytest.mark.parametrize("case", ["off", "nothing", "only_crew", "refused"])
def test_no_front_app(desk, case: str) -> None:
    desk.svc = _Svc([NOTES], {12: True})
    if case == "off":
        desk.on = False
    elif case == "nothing":
        desk.svc = _Svc([], {})
    elif case == "only_crew":
        desk.svc = _Svc([CREW], {11: True})
    else:
        desk.refused = True
    assert mod.read_front_app() is None


def test_a_failing_read_is_no_front_app(desk) -> None:
    class _Broken(_Svc):
        def list_apps(self) -> list[AppRef]:
            raise RuntimeError("boom")

    desk.svc = _Broken([], {})
    assert mod.read_front_app() is None


# ── config ──


@pytest.mark.parametrize(
    ("raw", "mode", "speak"),
    [
        (None, "auto", False),
        ({}, "auto", False),
        ({"mode": " PLAN ", "speak_replies": True}, "plan", True),
        ({"mode": "realtime"}, "realtime", False),
        ({"mode": "fast", "speak_replies": "true"}, "auto", False),
        ({"mode": 3, "speak_replies": 1}, "auto", False),
        ("plan", "auto", False),
    ],
)
def test_the_desktop_agent_section_parses(raw: Any, mode: str, speak: bool) -> None:
    data = {} if raw is None else {"desktop_agent": raw}
    section = _build_computer_use_config(data).desktop_agent
    assert isinstance(section, ComputerUseDesktopAgentConfig)
    assert (section.mode, section.speak_replies) == (mode, speak)


def test_the_facts_read_the_live_config(monkeypatch) -> None:
    from kiro_crew.config import live as config_live

    cfg = SimpleNamespace(
        computer_use=SimpleNamespace(
            desktop_agent=ComputerUseDesktopAgentConfig(mode="plan", speak_replies=True)
        )
    )
    monkeypatch.setattr(config_live, "snapshot", lambda: cfg)
    assert mod._desktop_agent_settings() == ("plan", True)
    monkeypatch.setattr(config_live, "snapshot", lambda: SimpleNamespace(computer_use=None))
    assert mod._desktop_agent_settings() == ("auto", False)
