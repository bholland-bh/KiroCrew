"""The desktop agent's hold, its identity check and the idle-time read under them.

``desktop_agent.hold.Hold`` is driven with an injected clock, idle reader and frontmost
probe, so no test reads the real input clock. The FFI read
(``macos_ffi.seconds_since_input``) runs over the shared fake frameworks.
"""

from __future__ import annotations

import threading
from typing import Any

import pytest
from computer_use_snapshot_macos_helpers import fakes_fixture  # noqa: F401 -- requested by name
from test_computer_use_ffi import _Fakes

from kiro_crew import mcp_computer
from kiro_crew.computer_use import desktop_agent, macos_ffi
from kiro_crew.computer_use.desktop_agent import hold as hold_mod
from kiro_crew.computer_use.desktop_agent import identity
from kiro_crew.computer_use.desktop_agent.hold import (
    CG_EVENT_KEY_DOWN,
    CG_EVENT_LEFT_MOUSE_DOWN,
    CG_EVENT_LEFT_MOUSE_DRAGGED,
    CG_EVENT_MOUSE_MOVED,
    CG_EVENT_RIGHT_MOUSE_DOWN,
    CG_EVENT_SCROLL_WHEEL,
    OWN_INPUT_EVENT_TYPES,
    OWN_INPUT_GRACE_SECS,
    POINTER_IDLE_SECS,
    POINTER_RULE_EVENT_TYPES,
    REASON_COMPUTER_USE_OFF,
    REASON_DONE,
    REASON_PERSON,
    REASON_TAKEOVER,
    REFUSAL_PAUSED,
    REFUSAL_PERSON_ACTIVE,
    REFUSAL_POINTER_BUSY,
    REFUSAL_STOPPED,
    RUN_IDLE,
    RUN_PAUSED,
    RUN_RUNNING,
    RUN_STOPPED,
    TAKEOVER_EVENT_TYPES,
    Hold,
)
from kiro_crew.computer_use.types import ComputerUseError
from kiro_crew.computer_use.types_tools import (
    ALL_TOOLS,
    MUTATING_TOOLS,
    READ_ONLY_TOOLS,
    TOOL_END_TURN,
)
from kiro_crew.dashboard.state_parts.slot_directory import SlotOrigin

DESK = "dashboard:chat-1-100"
OTHER = "dashboard:chat-2-100"
NO_INPUT = 3600.0


class Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class Idle:
    """Seconds since each event type, as the person's input clock would answer."""

    def __init__(self) -> None:
        self.by_type: dict[int, float] = {}
        self.error: "Exception | None" = None
        self.asked: list[int] = []

    def __call__(self, event_type: int) -> float:
        self.asked.append(event_type)
        if self.error is not None:
            raise self.error
        return self.by_type.get(event_type, NO_INPUT)


class Front:
    def __init__(self, answer: "bool | None" = True) -> None:
        self.answer: Any = answer

    def __call__(self, pid: int) -> "bool | None":
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture
def parts() -> tuple[Clock, Idle, Front]:
    return Clock(), Idle(), Front()


@pytest.fixture
def held(parts, monkeypatch: pytest.MonkeyPatch) -> Hold:
    """The gateway's hold, replaced by one on fakes whose poll thread never runs."""
    clock, idle, front = parts
    fresh = Hold(idle_reader=idle, frontmost=front, clock=clock)
    monkeypatch.setattr(fresh, "_start_poller_locked", lambda: None)
    monkeypatch.setattr(hold_mod, "_HOLD", fresh)
    yield fresh
    fresh.reset()


def _running_on_target(held: Hold) -> None:
    held.start_run(DESK)
    held.note_target("Calculator", 501)


# ── the latch ──


def test_a_fresh_hold_is_idle_and_refuses_nothing(held: Hold) -> None:
    assert held.snapshot().as_payload() == {"state": RUN_IDLE, "reason": "", "target_app": ""}
    for tool in ALL_TOOLS:
        assert held.refusal_for(tool) is None


def test_an_ask_starts_a_running_run_for_its_session(held: Hold, parts) -> None:
    clock, _, _ = parts
    run = held.start_run(DESK)
    assert (run.state, run.session_key, run.turn_open) == (RUN_RUNNING, DESK, True)
    assert run.started_at == run.resumed_at == clock.now
    assert run.generation == 1
    assert held.start_run(DESK).generation == 2


@pytest.mark.parametrize(
    "move, state, refusal",
    [("stop", RUN_STOPPED, REFUSAL_STOPPED), ("pause", RUN_PAUSED, REFUSAL_PAUSED)],
)
def test_stop_and_pause_refuse_every_mutating_tool_and_no_read(
    held: Hold, move: str, state: str, refusal: str
) -> None:
    held.start_run(DESK)
    getattr(held, move)(REASON_PERSON)
    assert held.snapshot().state == state
    for tool in MUTATING_TOOLS:
        assert held.refusal_for(tool) == refusal
    for tool in (*READ_ONLY_TOOLS, TOOL_END_TURN):
        assert held.refusal_for(tool) is None


def test_pause_moves_only_a_running_run(held: Hold) -> None:
    held.pause()
    assert held.snapshot().state == RUN_IDLE
    held.start_run(DESK)
    held.stop()
    held.pause()
    assert held.snapshot().state == RUN_STOPPED


def test_resume_runs_again_while_the_turn_is_open_and_goes_idle_after(held: Hold, parts) -> None:
    clock, _, _ = parts
    held.start_run(DESK)
    held.pause()
    clock.now += 5
    run = held.resume()
    assert (run.state, run.reason, run.resumed_at) == (RUN_RUNNING, "", clock.now)
    held.pause()
    held.turn_ended(DESK)
    assert held.snapshot().state == RUN_PAUSED
    assert held.resume().state == RUN_IDLE


def test_resume_leaves_a_stopped_run_stopped(held: Hold) -> None:
    held.start_run(DESK)
    held.stop()
    assert held.resume().state == RUN_STOPPED
    assert held.refusal_for("computer_click") == REFUSAL_STOPPED


def test_the_turn_end_makes_a_running_run_done(held: Hold) -> None:
    held.start_run(DESK)
    run = held.turn_ended(DESK)
    assert (run.state, run.reason, run.turn_open) == (RUN_IDLE, REASON_DONE, False)


@pytest.mark.parametrize("move", ["stop", "pause"])
def test_the_turn_end_keeps_a_stopped_or_paused_run(held: Hold, move: str) -> None:
    held.start_run(DESK)
    getattr(held, move)()
    before = held.snapshot().state
    run = held.turn_ended(DESK)
    assert (run.state, run.turn_open) == (before, False)


def test_another_sessions_turn_end_changes_nothing(held: Hold) -> None:
    held.start_run(DESK)
    assert held.turn_ended(OTHER).state == RUN_RUNNING
    held.reset()
    assert held.turn_ended("").state == RUN_IDLE


def test_turning_computer_use_off_stops_a_live_run(held: Hold) -> None:
    held.computer_use_off()
    assert held.snapshot().state == RUN_IDLE
    for move in (None, "pause"):
        held.start_run(DESK)
        if move:
            getattr(held, move)()
        run = held.computer_use_off()
        assert (run.state, run.reason) == (RUN_STOPPED, REASON_COMPUTER_USE_OFF)


def test_the_next_ask_clears_a_stop(held: Hold) -> None:
    held.start_run(DESK)
    held.stop()
    held.start_run(DESK)
    assert held.refusal_for("computer_click") is None


def test_the_listener_hears_each_change_once_and_cannot_break_a_move(held: Hold) -> None:
    heard: list[str] = []
    held.set_listener(lambda run: heard.append(run.state))
    held.start_run(DESK)
    held.pause()
    held.pause()
    held.resume()
    assert heard == [RUN_RUNNING, RUN_PAUSED, RUN_RUNNING]

    def boom(_run: Any) -> None:
        raise RuntimeError("listener")

    held.set_listener(boom)
    assert held.stop().state == RUN_STOPPED


def test_the_run_payload_carries_three_fields(held: Hold) -> None:
    _running_on_target(held)
    assert held.snapshot().as_payload() == {
        "state": RUN_RUNNING,
        "reason": "",
        "target_app": "Calculator",
    }


def test_many_threads_moving_the_latch_leave_it_in_a_known_state(held: Hold) -> None:
    errors: list[BaseException] = []
    start = threading.Barrier(8)

    def churn(n: int) -> None:
        try:
            start.wait(timeout=10)
            for i in range(200):
                (held.start_run, lambda _k: held.pause(), lambda _k: held.resume())[(n + i) % 3](
                    DESK
                )
                held.refusal_for("computer_click")
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=churn, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not errors
    assert all(not thread.is_alive() for thread in threads)
    assert held.snapshot().state in (RUN_RUNNING, RUN_PAUSED)


# ── takeover ──


def test_nothing_pauses_before_a_mutating_verb_names_a_target(held: Hold, parts) -> None:
    clock, idle, _ = parts
    held.start_run(DESK)
    clock.now += 2
    idle.by_type[CG_EVENT_KEY_DOWN] = 0.1
    assert held.poll_once() is False
    assert held.snapshot().state == RUN_RUNNING


@pytest.mark.parametrize("event_type", TAKEOVER_EVENT_TYPES)
def test_a_key_click_or_scroll_after_the_start_pauses_for_takeover(
    held: Hold, parts, event_type: int
) -> None:
    clock, idle, _ = parts
    _running_on_target(held)
    clock.now += 2
    idle.by_type[event_type] = 0.5
    assert held.poll_once() is True
    run = held.snapshot()
    assert (run.state, run.reason) == (RUN_PAUSED, REASON_TAKEOVER)
    assert held.refusal_for("computer_type_text") == REFUSAL_PAUSED


def test_a_mouse_move_never_pauses(held: Hold, parts) -> None:
    clock, idle, _ = parts
    _running_on_target(held)
    clock.now += 2
    idle.by_type[CG_EVENT_MOUSE_MOVED] = 0.1
    assert held.poll_once() is False
    assert CG_EVENT_MOUSE_MOVED not in TAKEOVER_EVENT_TYPES


def test_input_from_before_the_run_does_not_pause(held: Hold, parts) -> None:
    clock, idle, _ = parts
    _running_on_target(held)
    clock.now += 2
    idle.by_type[CG_EVENT_LEFT_MOUSE_DOWN] = 3.0
    assert held.poll_once() is False


def test_input_while_another_app_is_in_front_does_not_pause(held: Hold, parts) -> None:
    clock, idle, front = parts
    front.answer = False
    _running_on_target(held)
    clock.now += 2
    idle.by_type[CG_EVENT_KEY_DOWN] = 0.5
    assert held.poll_once() is False


@pytest.mark.parametrize("answer", [None, RuntimeError("probe"), "yes"])
def test_a_frontmost_answer_it_cannot_read_counts_as_in_front(
    held: Hold, parts, answer: Any
) -> None:
    clock, idle, front = parts
    front.answer = answer
    _running_on_target(held)
    clock.now += 2
    idle.by_type[CG_EVENT_KEY_DOWN] = 0.5
    assert held.poll_once() is True


@pytest.mark.parametrize("bad", [RuntimeError("read"), float("nan"), float("inf"), -1.0])
def test_an_idle_read_that_fails_counts_as_input_now(held: Hold, parts, bad: Any) -> None:
    clock, idle, _ = parts
    _running_on_target(held)
    clock.now += 2
    if isinstance(bad, Exception):
        idle.error = bad
    else:
        idle.by_type[CG_EVENT_SCROLL_WHEEL] = bad
    assert held.poll_once() is True
    assert held.pointer_refusal() == REFUSAL_PERSON_ACTIVE


def test_a_takeover_pause_is_sticky_until_resume(held: Hold, parts) -> None:
    clock, idle, _ = parts
    _running_on_target(held)
    clock.now += 2
    idle.by_type[CG_EVENT_KEY_DOWN] = 0.5
    assert held.poll_once() is True
    idle.by_type.clear()
    assert held.poll_once() is False
    assert held.snapshot().state == RUN_PAUSED
    clock.now += 1
    held.resume()
    # The key press that paused it is older than the resume now.
    idle.by_type[CG_EVENT_KEY_DOWN] = 1.5
    assert held.poll_once() is False
    assert held.snapshot().state == RUN_RUNNING


def test_the_gateways_own_input_never_pauses_the_run(held: Hold, parts) -> None:
    clock, idle, _ = parts
    _running_on_target(held)
    clock.now += 2
    with held.own_input():
        clock.now += 0.1
        idle.by_type[CG_EVENT_LEFT_MOUSE_DOWN] = 0.05
        assert held.poll_once() is False
    clock.now += OWN_INPUT_GRACE_SECS / 2
    idle.by_type[CG_EVENT_LEFT_MOUSE_DOWN] = OWN_INPUT_GRACE_SECS / 2 + 0.05
    assert held.poll_once() is False
    clock.now += 1
    idle.by_type[CG_EVENT_LEFT_MOUSE_DOWN] = 0.2
    assert held.poll_once() is True


@pytest.mark.parametrize("event_type", [CG_EVENT_KEY_DOWN, CG_EVENT_SCROLL_WHEEL])
def test_a_key_down_or_scroll_inside_the_gateways_own_call_still_pauses(
    held: Hold, parts, event_type: int
) -> None:
    clock, idle, _ = parts
    _running_on_target(held)
    clock.now += 2
    with held.own_input():
        clock.now += 0.1
        idle.by_type[event_type] = 0.05
        assert held.poll_once() is True
    assert (held.snapshot().state, held.snapshot().reason) == (RUN_PAUSED, REASON_TAKEOVER)


def test_the_gateways_own_click_stays_its_own_after_many_more_calls(held: Hold, parts) -> None:
    clock, idle, _ = parts
    _running_on_target(held)
    clock.now += 2
    clicked_at = clock.now + 0.05
    with held.own_input():
        clock.now += 0.1
    # Far more own-input windows than any count cap, none of them posting a button
    # down, so the HID idle time still names the gateway's own click.
    for _ in range(40):
        with held.own_input():
            clock.now += 0.5
        idle.by_type[CG_EVENT_LEFT_MOUSE_DOWN] = clock.now - clicked_at
        assert held.poll_once() is False
    assert held.snapshot().state == RUN_RUNNING
    clock.now += 1
    idle.by_type[CG_EVENT_LEFT_MOUSE_DOWN] = 0.1
    assert held.poll_once() is True


def test_a_new_run_drops_own_windows_no_read_can_reach(held: Hold, parts) -> None:
    clock, _, _ = parts
    _running_on_target(held)
    for _ in range(3):
        with held.own_input():
            clock.now += 0.1
    assert len(held._own_windows) == 3
    clock.now += POINTER_IDLE_SECS + OWN_INPUT_GRACE_SECS + 1
    held.start_run(DESK)
    assert held._own_windows == ()


def test_own_windows_after_the_run_start_are_kept_however_old(held: Hold, parts) -> None:
    clock, _, _ = parts
    _running_on_target(held)
    with held.own_input():
        clock.now += 0.1
    clock.now += 60
    with held.own_input():
        clock.now += 0.1
    assert len(held._own_windows) == 2


def test_the_poll_thread_pauses_the_run_and_ends(parts) -> None:
    clock, idle, front = parts
    paused = threading.Event()
    fresh = Hold(idle_reader=idle, frontmost=front, clock=clock, interval=0.001)
    fresh.set_listener(lambda run: paused.set() if run.state == RUN_PAUSED else None)
    try:
        fresh.start_run(DESK)
        thread = fresh.poller_thread()
        assert thread is not None and thread.daemon
        fresh.note_target("Calculator", 501)
        clock.now += 2
        idle.by_type[CG_EVENT_KEY_DOWN] = 0.5
        assert paused.wait(timeout=10)
        thread.join(timeout=10)
        assert not thread.is_alive()
        assert fresh.poller_thread() is None
    finally:
        fresh.reset()


def test_stop_ends_the_poll_thread(parts) -> None:
    clock, idle, front = parts
    fresh = Hold(idle_reader=idle, frontmost=front, clock=clock, interval=0.001)
    try:
        fresh.start_run(DESK)
        thread = fresh.poller_thread()
        assert thread is not None
        fresh.stop()
        thread.join(timeout=10)
        assert not thread.is_alive()
        assert fresh.poller_thread() is None
    finally:
        fresh.reset()


# ── the pointer rule ──


@pytest.mark.parametrize("event_type", POINTER_RULE_EVENT_TYPES)
def test_recent_input_refuses_a_pointer_move(held: Hold, parts, event_type: int) -> None:
    _, idle, _ = parts
    idle.by_type[event_type] = 0.5
    assert held.pointer_refusal() == REFUSAL_PERSON_ACTIVE


def test_input_a_second_old_lets_the_pointer_move(held: Hold, parts) -> None:
    _, idle, _ = parts
    assert held.pointer_refusal() is None
    idle.by_type[CG_EVENT_MOUSE_MOVED] = 1.5
    assert held.pointer_refusal() is None


def test_the_gateways_own_drag_does_not_trip_the_pointer_rule(held: Hold, parts) -> None:
    clock, idle, _ = parts
    with held.own_input():
        clock.now += 0.2
        idle.by_type[CG_EVENT_LEFT_MOUSE_DRAGGED] = 0.1
        idle.by_type[CG_EVENT_LEFT_MOUSE_DOWN] = 0.15
    assert held.pointer_refusal() is None


def test_the_persons_mouse_move_trips_the_pointer_rule_after_an_own_call(held: Hold, parts) -> None:
    clock, idle, _ = parts
    with held.own_input():
        clock.now += 0.2
        idle.by_type[CG_EVENT_MOUSE_MOVED] = 0.1
    assert held.pointer_refusal() == REFUSAL_PERSON_ACTIVE


@pytest.mark.parametrize("event_type", [None, CG_EVENT_RIGHT_MOUSE_DOWN, CG_EVENT_MOUSE_MOVED])
def test_a_pointer_move_is_refused_while_another_pointer_call_is_in_flight(
    held: Hold, parts, event_type: "int | None"
) -> None:
    clock, idle, _ = parts
    with held.own_input():
        clock.now += 0.2
        if event_type is not None:
            idle.by_type[event_type] = 0.1
        assert held.pointer_refusal() == REFUSAL_POINTER_BUSY
    clock.now += POINTER_IDLE_SECS + OWN_INPUT_GRACE_SECS
    idle.by_type.clear()
    assert held.pointer_refusal() is None


def test_the_own_input_types_are_only_the_ones_a_global_gesture_posts() -> None:
    assert CG_EVENT_KEY_DOWN not in OWN_INPUT_EVENT_TYPES
    assert CG_EVENT_SCROLL_WHEEL not in OWN_INPUT_EVENT_TYPES
    assert CG_EVENT_MOUSE_MOVED not in OWN_INPUT_EVENT_TYPES


def test_the_pointer_rule_refuses_when_the_clock_fails(held: Hold, parts) -> None:
    clock, _, _ = parts

    def broken() -> float:
        raise RuntimeError("clock")

    held._clock = broken
    assert held.pointer_refusal() == REFUSAL_PERSON_ACTIVE


# ── the package wrappers ──


def test_the_wrappers_fail_closed_when_the_hold_breaks(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> Hold:
        raise RuntimeError("hold")

    monkeypatch.setattr(hold_mod, "get_hold", broken)
    assert desktop_agent.hold_refusal("computer_click") == REFUSAL_STOPPED
    assert desktop_agent.hold_refusal("computer_get_state") is None
    assert desktop_agent.pointer_refusal() == REFUSAL_PERSON_ACTIVE
    desktop_agent.note_target("Calculator", 1)


def test_screenshots_are_withheld_when_the_check_breaks(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_key: str) -> bool:
        raise RuntimeError("identity")

    monkeypatch.setattr(desktop_agent, "is_desktop_session", broken)
    assert desktop_agent.screenshots_withheld(DESK) is True


# ── identity ──


class Dash:
    """Two lookups over a small slot and sub-agent table."""

    def __init__(self) -> None:
        self.origins: dict[str, "str | None"] = {}
        self.parents: dict[str, "str | None"] = {}
        self.error: "Exception | None" = None

    def origin(self, key: str) -> "str | None":
        if self.error is not None:
            raise self.error
        return self.origins.get(key, "")

    def parent(self, key: str) -> "str | None":
        return self.parents.get(key, "")

    def install(self) -> None:
        identity.install_lookups(slot_origin=self.origin, parent_of=self.parent)


@pytest.fixture
def dash() -> Dash:
    table = Dash()
    table.install()
    return table


def test_the_constants_match_the_dashboard_and_the_shim() -> None:
    assert identity.DESKTOP_AGENT_ORIGIN == SlotOrigin.DESKTOP_AGENT
    assert identity.UNRESOLVED_PREFIX == mcp_computer.UNRESOLVED_SESSION_PREFIX


def test_the_runs_own_session_is_a_desktop_session(held: Hold, dash: Dash) -> None:
    held.start_run(DESK)
    assert identity.is_desktop_session(DESK) is True
    assert identity.is_desktop_session(OTHER) is False


def test_a_slot_of_desktop_origin_is_a_desktop_session(held: Hold, dash: Dash) -> None:
    dash.origins[OTHER] = SlotOrigin.DESKTOP_AGENT
    assert identity.is_desktop_session(OTHER) is True
    dash.origins[OTHER] = SlotOrigin.USER
    assert identity.is_desktop_session(OTHER) is False


def test_a_sub_agent_of_the_desktop_chat_is_a_desktop_session(held: Hold, dash: Dash) -> None:
    dash.origins[DESK] = SlotOrigin.DESKTOP_AGENT
    dash.parents["subagent:b"] = "subagent:a"
    dash.parents["subagent:a"] = DESK
    assert identity.is_desktop_session("subagent:b") is True
    dash.parents["subagent:c"] = OTHER
    assert identity.is_desktop_session("subagent:c") is False


@pytest.mark.parametrize("key", ["", "unresolved:4242"])
def test_a_caller_it_cannot_name_is_desktop_only_while_a_turn_is_live(
    held: Hold, dash: Dash, key: str
) -> None:
    assert identity.is_desktop_session(key) is False
    held.start_run(DESK)
    assert identity.is_desktop_session(key) is True
    held.turn_ended(DESK)
    assert identity.is_desktop_session(key) is False


def test_an_unknown_answer_a_loop_or_a_deep_lineage_reads_as_live(held: Hold, dash: Dash) -> None:
    dash.origins["subagent:x"] = None
    dash.parents["subagent:loop"] = "subagent:loop2"
    dash.parents["subagent:loop2"] = "subagent:loop"
    for n in range(identity.MAX_LINEAGE_DEPTH + 2):
        dash.parents[f"subagent:d{n}"] = f"subagent:d{n + 1}"
    keys = ("subagent:x", "subagent:loop", "subagent:d0")
    assert [identity.is_desktop_session(k) for k in keys] == [False, False, False]
    held.start_run(DESK)
    assert [identity.is_desktop_session(k) for k in keys] == [True, True, True]


def test_a_lookup_that_raises_reads_as_live(held: Hold, dash: Dash) -> None:
    dash.error = RuntimeError("lookup")
    assert identity.is_desktop_session(OTHER) is False
    held.start_run("dashboard:chat-9-1")
    assert identity.is_desktop_session(OTHER) is True


def test_no_lookups_reads_as_live(held: Hold) -> None:
    identity.clear_lookups()
    assert identity.is_desktop_session(OTHER) is False
    held.start_run(DESK)
    assert identity.is_desktop_session(OTHER) is True


# ── the idle-time read ──


@pytest.mark.usefixtures("fresh_darwin_libc_handles")
def test_the_idle_read_asks_the_hid_system_state(fakes: _Fakes) -> None:
    fakes.cg.idle_seconds[CG_EVENT_KEY_DOWN] = 2.5
    assert macos_ffi.seconds_since_input(CG_EVENT_KEY_DOWN) == 2.5
    assert ("CGEventSourceSecondsSinceLastEventType", (1, CG_EVENT_KEY_DOWN)) in fakes.cg.calls


@pytest.mark.usefixtures("fresh_darwin_libc_handles")
@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -0.5])
def test_an_idle_read_that_is_not_a_time_raises(fakes: _Fakes, bad: float) -> None:
    fakes.cg.idle_seconds[CG_EVENT_KEY_DOWN] = bad
    with pytest.raises(ComputerUseError):
        macos_ffi.seconds_since_input(CG_EVENT_KEY_DOWN)
