"""The desktop agent at the chokepoint: the hold, the pointer rule and the screenshot switch.

The real dispatcher runs over the shipped fake backend. A desktop session is a session
key the installed slot-origin lookup names as ``desktop_agent``; the hold is one on
injected fakes, so nothing reads the real input clock. The screenshot spool is moved
into the test's own directory, so "no file written" is read off a directory nothing
else writes to.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Iterator

import pytest
from aiohttp.test_utils import TestClient, TestServer
from computer_use_api_helpers import (  # noqa: F401 -- fixtures are requested by name
    _client,
    _reset_ctx,
    home_fixture,
    mock_sel_fixture,
    no_agent_spec_rewrite,
    no_real_probe,
    profiles_dir_fixture,
)

from kiro_crew import mcp_computer
from kiro_crew.computer_use import backend as cu_backend
from kiro_crew.computer_use import enable_state, gate
from kiro_crew.computer_use import index as cu_index
from kiro_crew.computer_use import service as cu_service
from kiro_crew.computer_use import tools
from kiro_crew.computer_use.desktop_agent import hold as hold_mod
from kiro_crew.computer_use.desktop_agent import identity
from kiro_crew.computer_use.desktop_agent.hold import (
    CG_EVENT_KEY_DOWN,
    CG_EVENT_LEFT_MOUSE_DOWN,
    CG_EVENT_MOUSE_MOVED,
    REASON_TAKEOVER,
    REFUSAL_PAUSED,
    REFUSAL_PERSON_ACTIVE,
    REFUSAL_POINTER_BUSY,
    REFUSAL_STOPPED,
    RUN_PAUSED,
    Hold,
)
from kiro_crew.computer_use.types import (
    OBS_SCREENSHOT,
    OBS_SUPPRESSED_DESKTOP_NOTE,
    OBS_SUPPRESSED_NOTE,
    STATE_KEY_DESKTOP_AGENT_SCREENSHOTS,
)
from kiro_crew.dashboard.handlers import computer_use as cu_api
from kiro_crew.dashboard.handlers.computer_use import KeystoneFieldRefused, keystone_patch
from kiro_crew.testing.fake_computer_use import FakeComputerUseBackend

PAYLOAD_SCREENSHOT = gate.PAYLOAD_SCREENSHOT
DESK = "dashboard:chat-1-100"
OTHER = "dashboard:chat-2-100"
FILES = {"app": "Fake Files"}


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Idle:
    def __init__(self) -> None:
        self.by_type: dict[int, float] = {}

    def __call__(self, event_type: int) -> float:
        return self.by_type.get(event_type, 3600.0)


@pytest.fixture
def keystone(home: Path):
    def write(**extra: Any) -> None:
        body = {"enabled": True, **extra}
        (home / "computer_use.json").write_text(json.dumps(body), encoding="utf-8")

    write()
    return write


@pytest.fixture
def fake(keystone, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    shots = tmp_path / "shots"
    shots.mkdir()
    monkeypatch.setattr(cu_service, "_shot_dir", lambda: str(shots))

    def fresh() -> None:
        cu_backend.reset_shared_backend()
        cu_service.reset_shared_service()
        cu_index.reset_shared_index()

    fresh()
    backend = cu_backend.get_shared_backend()
    assert isinstance(backend, FakeComputerUseBackend)
    backend.shots = shots  # type: ignore[attr-defined]
    try:
        yield backend
    finally:
        fresh()


@pytest.fixture
def idle() -> Idle:
    return Idle()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def held(idle: Idle, clock: Clock, monkeypatch: pytest.MonkeyPatch) -> Iterator[Hold]:
    fresh = Hold(idle_reader=idle, frontmost=lambda pid: True, clock=clock)
    monkeypatch.setattr(fresh, "_start_poller_locked", lambda: None)
    monkeypatch.setattr(hold_mod, "_HOLD", fresh)
    identity.install_lookups(
        slot_origin=lambda key: "desktop_agent" if key == DESK else "",
        parent_of=lambda key: "",
    )
    try:
        yield fresh
    finally:
        fresh.reset()
        identity.clear_lookups()


def _calls(backend: Any, name: str) -> list[dict[str, Any]]:
    return [kwargs for method, kwargs in backend.calls if method == name]


def _get_state(key: str) -> str:
    return tools.dispatch_tool("computer_get_state", {**FILES, "screenshot": True}, session_key=key)


# ── the tool surface ──


def test_the_tool_list_is_still_the_eleven_tools() -> None:
    assert [tool["name"] for tool in mcp_computer._tool_definitions()] == [
        "computer_list_apps",
        "computer_launch_app",
        "computer_get_state",
        "computer_click",
        "computer_drag",
        "computer_type_text",
        "computer_press_key",
        "computer_set_value",
        "computer_scroll",
        "computer_perform_action",
        "computer_end_turn",
    ]


# ── the screenshot switch ──


def test_a_desktop_session_gets_no_image_and_no_file(fake, held) -> None:
    text = _get_state(DESK)
    assert _calls(fake, "snapshot")[-1]["want_image"] is False
    assert OBS_SUPPRESSED_DESKTOP_NOTE in text
    assert list(fake.shots.iterdir()) == []
    assert ".jpeg" not in text


def test_another_session_still_gets_its_screenshot(fake, held) -> None:
    text = _get_state(OTHER)
    assert _calls(fake, "snapshot")[-1]["want_image"] is True
    files = list(fake.shots.iterdir())
    assert len(files) == 1
    assert str(files[0]) in text
    assert OBS_SUPPRESSED_DESKTOP_NOTE not in text


def test_the_switch_on_gives_the_desktop_session_its_screenshot(fake, held, keystone) -> None:
    keystone(**{STATE_KEY_DESKTOP_AGENT_SCREENSHOTS: True})
    text = _get_state(DESK)
    assert _calls(fake, "snapshot")[-1]["want_image"] is True
    assert len(list(fake.shots.iterdir())) == 1
    assert OBS_SUPPRESSED_DESKTOP_NOTE not in text


@pytest.mark.parametrize("value", ["true", 1, "yes", None, [True]])
def test_only_a_literal_true_turns_the_switch_on(fake, held, keystone, value: Any) -> None:
    keystone(**{STATE_KEY_DESKTOP_AGENT_SCREENSHOTS: value})
    assert enable_state.desktop_agent_screenshots() is False
    _get_state(DESK)
    assert _calls(fake, "snapshot")[-1]["want_image"] is False
    assert list(fake.shots.iterdir()) == []


def test_the_leaf_reads_off_from_an_unreadable_keystone(home: Path) -> None:
    (home / "computer_use.json").write_text("{not json", encoding="utf-8")
    assert enable_state.desktop_agent_screenshots() is False
    assert enable_state.desktop_agent_screenshots({"desktop_agent_screenshots": True}) is True


def test_the_channels_drop_only_the_screenshot_for_a_desktop_session(fake, held) -> None:
    desk = gate.permitted_observation_channels(session_key=DESK)
    other = gate.permitted_observation_channels(session_key=OTHER)
    assert OBS_SCREENSHOT not in desk
    assert other - desk == {OBS_SCREENSHOT}
    assert gate.withheld_screenshot_note(session_key=DESK) == OBS_SUPPRESSED_DESKTOP_NOTE
    assert gate.withheld_screenshot_note(session_key=OTHER) == OBS_SUPPRESSED_NOTE


def test_a_check_that_cannot_be_made_withholds_the_screenshot(monkeypatch) -> None:
    from kiro_crew.computer_use import desktop_agent

    def broken(_session_key: str) -> bool:
        raise RuntimeError("keystone unreadable")

    monkeypatch.setattr(desktop_agent, "screenshots_withheld", broken)
    assert OBS_SCREENSHOT not in gate.permitted_observation_channels(session_key=OTHER)
    assert gate.withheld_screenshot_note(session_key=OTHER) == OBS_SUPPRESSED_DESKTOP_NOTE


def test_the_ceiling_drops_an_image_that_reached_a_desktop_reply(fake, held) -> None:
    payload = {PAYLOAD_SCREENSHOT: "/tmp/shot.jpeg", "tree": "kept", "screenshot_bytes": 9}
    dropped = gate.apply_observation_ceiling(payload, session_key=DESK)
    assert not dropped.get(PAYLOAD_SCREENSHOT)
    assert not dropped.get("screenshot_bytes")
    assert dropped["tree"] == "kept"
    assert payload[PAYLOAD_SCREENSHOT] == "/tmp/shot.jpeg"
    kept = gate.apply_observation_ceiling(payload, session_key=OTHER)
    assert kept[PAYLOAD_SCREENSHOT] == "/tmp/shot.jpeg"


def test_a_launch_refresh_takes_no_image_for_a_desktop_session(fake, held) -> None:
    out = tools.dispatch_tool("computer_launch_app", {"app": "Fake Draw"}, session_key=DESK)
    assert _calls(fake, "launch_app"), out
    snaps = _calls(fake, "snapshot")
    assert snaps and all(call["want_image"] is False for call in snaps), out
    assert list(fake.shots.iterdir()) == []


@pytest.mark.asyncio
async def test_the_invoke_leg_opens_no_frame_scope_for_a_desktop_session(
    home, mock_sel, held, keystone, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kiro_crew.computer_use import screencast

    seen: dict[str, Any] = {}

    def _fake_dispatch(tool_name, args, *, session_key, agent="", app="", **_kw):
        seen[session_key] = screencast.active_scope()
        return "ok"

    monkeypatch.setattr("kiro_crew.computer_use.tools.dispatch_tool", _fake_dispatch)
    async with _client() as client:
        for key in (DESK, OTHER):
            await client.post(
                "/api/computer-use/invoke",
                json={"tool": "computer_get_state", "args": FILES, "session_key": key},
            )
    assert seen[DESK] is None
    assert seen[OTHER] is not None and seen[OTHER].session_key == OTHER


# ── the hold at the chokepoint ──


@pytest.mark.parametrize("move, refusal", [("stop", REFUSAL_STOPPED), ("pause", REFUSAL_PAUSED)])
def test_a_stopped_or_paused_run_refuses_the_desktop_sessions_clicks(
    fake, held, move: str, refusal: str
) -> None:
    _get_state(DESK)
    held.start_run(DESK)
    getattr(held, move)()
    text = tools.dispatch_tool("computer_click", {**FILES, "element_index": 4}, session_key=DESK)
    assert refusal in text
    assert _calls(fake, "click") == []
    # Reads still answer, and another session is untouched.
    assert "Fake Files" in _get_state(DESK)
    _get_state(OTHER)
    tools.dispatch_tool("computer_click", {**FILES, "element_index": 4}, session_key=OTHER)
    assert len(_calls(fake, "click")) == 1


def test_a_desktop_sessions_click_names_the_target_for_the_takeover_poll(fake, held) -> None:
    _get_state(DESK)
    held.start_run(DESK)
    tools.dispatch_tool("computer_click", {**FILES, "element_index": 4}, session_key=DESK)
    run = held.snapshot()
    assert (run.target_app, run.target_pid) == ("Fake Files", 4101)


def test_the_person_moving_the_mouse_refuses_only_a_pointer_moving_click(
    fake, held, idle: Idle
) -> None:
    _get_state(DESK)
    idle.by_type[CG_EVENT_MOUSE_MOVED] = 0.2
    text = tools.dispatch_tool(
        "computer_click",
        {**FILES, "x": 300, "y": 200, "click_method": "global"},
        session_key=DESK,
    )
    assert REFUSAL_PERSON_ACTIVE in text
    assert _calls(fake, "click") == []
    tools.dispatch_tool("computer_click", {**FILES, "element_index": 4}, session_key=DESK)
    assert len(_calls(fake, "click")) == 1
    _get_state(OTHER)
    tools.dispatch_tool(
        "computer_click",
        {**FILES, "x": 300, "y": 200, "click_method": "global"},
        session_key=OTHER,
    )
    assert len(_calls(fake, "click")) == 2


def test_a_pointer_click_waits_for_a_second_of_quiet(fake, held, idle: Idle) -> None:
    _get_state(DESK)
    idle.by_type[CG_EVENT_MOUSE_MOVED] = 1.5
    tools.dispatch_tool(
        "computer_click",
        {**FILES, "x": 300, "y": 200, "click_method": "global"},
        session_key=DESK,
    )
    assert len(_calls(fake, "click")) == 1


@pytest.mark.parametrize("event_type", [CG_EVENT_KEY_DOWN, CG_EVENT_LEFT_MOUSE_DOWN])
def test_the_person_acting_during_a_typed_text_call_pauses_the_run(
    fake, held, idle: Idle, clock: Clock, monkeypatch: pytest.MonkeyPatch, event_type: int
) -> None:
    """Typed text is posted to the app's pid, so the person's input during it is theirs."""
    _get_state(DESK)
    held.start_run(DESK)
    polled: list[bool] = []
    typed = fake.type_text

    def type_text_while_the_person_acts(*args: Any, **kwargs: Any) -> Any:
        clock.now += 2
        idle.by_type[event_type] = 0.1
        polled.append(held.poll_once())
        return typed(*args, **kwargs)

    monkeypatch.setattr(fake, "type_text", type_text_while_the_person_acts)
    tools.dispatch_tool(
        "computer_type_text", {**FILES, "element_index": 4, "text": "hi"}, session_key=DESK
    )
    assert polled == [True]
    run = held.snapshot()
    assert (run.state, run.reason) == (RUN_PAUSED, REASON_TAKEOVER)


def test_a_desktop_pointer_click_is_refused_while_another_sessions_is_in_flight(
    fake, held, idle: Idle, monkeypatch: pytest.MonkeyPatch
) -> None:
    _get_state(DESK)
    _get_state(OTHER)
    inside, release = threading.Event(), threading.Event()
    clicked = fake.click
    blocked: list[bool] = []

    def click_that_holds_the_first_call(*args: Any, **kwargs: Any) -> Any:
        if not blocked:
            blocked.append(True)
            inside.set()
            assert release.wait(timeout=10)
        return clicked(*args, **kwargs)

    monkeypatch.setattr(fake, "click", click_that_holds_the_first_call)
    global_click = {**FILES, "x": 300, "y": 200, "click_method": "global"}
    other_out: list[str] = []
    other = threading.Thread(
        target=lambda: other_out.append(
            tools.dispatch_tool("computer_click", global_click, session_key=OTHER)
        )
    )
    other.start()
    try:
        assert inside.wait(timeout=10)
        idle.by_type[CG_EVENT_MOUSE_MOVED] = 0.1
        text = tools.dispatch_tool("computer_click", global_click, session_key=DESK)
    finally:
        release.set()
        other.join(timeout=10)
    assert not other.is_alive()
    assert REFUSAL_POINTER_BUSY in text
    assert len(_calls(fake, "click")) == 1 and other_out


# ── the keystone write ──


def test_the_keystone_patch_takes_only_a_json_bool() -> None:
    assert keystone_patch({STATE_KEY_DESKTOP_AGENT_SCREENSHOTS: True}) == {
        STATE_KEY_DESKTOP_AGENT_SCREENSHOTS: True
    }
    assert keystone_patch({STATE_KEY_DESKTOP_AGENT_SCREENSHOTS: False}) == {
        STATE_KEY_DESKTOP_AGENT_SCREENSHOTS: False
    }
    for bad in ("true", 1, None, [True]):
        with pytest.raises(KeystoneFieldRefused) as refused:
            keystone_patch({STATE_KEY_DESKTOP_AGENT_SCREENSHOTS: bad})
        assert refused.value.code == "invalid_field_type"


@pytest.mark.asyncio
async def test_the_owner_turns_screenshots_on_in_the_keystone(home: Path, mock_sel) -> None:
    async with _client() as client:
        body = await (await client.get("/api/computer-use/config")).json()
        assert body["desktop_agent_screenshots"] is False
        resp = await client.put(
            "/api/computer-use/config", json={STATE_KEY_DESKTOP_AGENT_SCREENSHOTS: True}
        )
        body = await resp.json()
    assert resp.status == 200
    assert body["desktop_agent_screenshots"] is True
    stored = json.loads((home / "computer_use.json").read_text(encoding="utf-8"))
    assert stored[STATE_KEY_DESKTOP_AGENT_SCREENSHOTS] is True


@pytest.mark.asyncio
async def test_an_app_token_cannot_turn_screenshots_on(home: Path, mock_sel) -> None:
    from aiohttp import web

    @web.middleware
    async def app_token(request: web.Request, handler: Any) -> web.StreamResponse:
        request["app"], request["user"] = "some-app", "app:some-app"
        return await handler(request)

    app = web.Application(middlewares=[app_token])
    app.router.add_put("/api/computer-use/config", cu_api.api_computer_use_config_save)
    async with TestClient(TestServer(app)) as client:
        resp = await client.put(
            "/api/computer-use/config", json={STATE_KEY_DESKTOP_AGENT_SCREENSHOTS: True}
        )
    assert resp.status == 403
    assert not (home / "computer_use.json").exists()


@pytest.mark.asyncio
async def test_turning_computer_use_off_stops_the_run(
    home: Path, mock_sel, held, keystone, monkeypatch: pytest.MonkeyPatch
) -> None:
    import kiro_crew.dashboard.handlers.sessions as sessions_mod

    async def _no_reset(_request: Any) -> int:
        return 0

    monkeypatch.setattr(sessions_mod, "_reset_all_sessions", _no_reset)
    held.start_run(DESK)
    async with _client() as client:
        resp = await client.put("/api/computer-use/config", json={"enabled": False})
    assert resp.status == 200
    assert (held.snapshot().state, held.snapshot().reason) == ("stopped", "computer_use_off")


@pytest.mark.asyncio
async def test_the_enable_change_reads_the_keystone_off_the_event_loop(
    home: Path, mock_sel, held, keystone, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    import kiro_crew.dashboard.handlers.sessions as sessions_mod

    async def _no_reset(_request: Any) -> int:
        return 0

    on_loop: list[bool] = []
    real_is_enabled = enable_state.is_enabled

    def is_enabled_off_the_loop(*args: Any, **kwargs: Any) -> bool:
        try:
            asyncio.get_running_loop()
            on_loop.append(True)
        except RuntimeError:
            on_loop.append(False)
        return real_is_enabled(*args, **kwargs)

    monkeypatch.setattr(sessions_mod, "_reset_all_sessions", _no_reset)
    monkeypatch.setattr(enable_state, "is_enabled", is_enabled_off_the_loop)
    held.start_run(DESK)
    async with _client() as client:
        resp = await client.put("/api/computer-use/config", json={"enabled": False})
    assert resp.status == 200
    assert held.snapshot().state == "stopped"
    assert on_loop and not any(on_loop)
