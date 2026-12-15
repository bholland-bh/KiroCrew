"""A Crew sub-agent that meets a spent 5-hour limit waits for its reset, then goes on.

The rule is ``kiro_crew.usage_limit_pause`` (spec: ``error-handling.md``, "Usage limit
mid-turn"). Driven through the REAL ``SubagentManager.spawn`` run loop with only the
ACP stream faked (the run-loop integration suite's harness): with the preview on, a
limit frame that names its reset makes one refused call, parks the run on the
``provider:usage_limit`` scope with ``retry_at`` at the reset, sends nothing more
until the coordinator's clock passes the reset, and finishes after it. With the
preview off, or with no reset, the run fails on the first call, as on main.
"""

from __future__ import annotations

import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from test_runloop_integration import (
    _complete,
    _drain_posted,
    _fast_coordinator,
    _mock_sessions,
    _ready_manager,
    _row,
    _text,
)
from usage_limit_fakes import kas_402_error

from kiro_crew import usage_limit_pause
from kiro_crew.acp.client import AcpError, _raise_acp_error
from kiro_crew.acp.types import STOP_REASON_END_TURN
from kiro_crew.subagent_manager.usage_limit_park import resend_after_usage_limit
from kiro_crew.taskq import WAITING_DEPENDENCY
from kiro_crew.testing.wait import async_wait_until, await_until

pytestmark = pytest.mark.usefixtures("healthy_host_memory", "close_subagent_managers")

#: A spent window whose sentence names its reset (the parser reads "resets in ...").
FIVE_HOUR_WITH_RESET = "Your 5-hour limit is reached. It resets in 2 hours."
SCOPE = usage_limit_pause.SCOPE


def _limit_error(message: str = FIVE_HOUR_WITH_RESET) -> AcpError:
    with pytest.raises(AcpError) as excinfo:
        _raise_acp_error(kas_402_error(message), backend="kas")
    return excinfo.value


def _preview(monkeypatch, on: bool) -> None:
    monkeypatch.setattr(usage_limit_pause, "usage_limit_pause_on", lambda cfg=None: on)


def _limited_factory(calls: list[str], error: AcpError):
    def factory(msg: str, *a, **kw):
        calls.append(msg)

        async def _gen():
            if len(calls) == 1:
                raise error
            yield _text("done after the reset")
            yield _complete(STOP_REASON_END_TURN)

        return _gen()

    return factory


@pytest.mark.asyncio
async def test_preview_on_the_run_waits_for_the_reset_then_finishes(monkeypatch):
    _preview(monkeypatch, True)
    error = _limit_error()
    reset_at = error.usage_limit_reset_at
    assert error.usage_limit is True and reset_at is not None, "premise: a limit with a reset"
    calls: list[str] = []
    clock = [time.time()]
    mgr = await _ready_manager(_mock_sessions(_limited_factory(calls, error)))
    coordinator = _fast_coordinator(mgr, clock=lambda: clock[0])

    with patch("kiro_crew.subagent.Stats"), patch("kiro_crew.subagent.sel"):
        info = mgr.spawn("do work")
        assert info is not None
        await async_wait_until(
            lambda: coordinator.waiters(SCOPE) == [info.id] and mgr._running_count == 0,
            describe=lambda: f"waiters={coordinator.waiters(SCOPE)}",
        )
        sched = coordinator.schedule(SCOPE)
        assert sched is not None and sched.retry_at == pytest.approx(reset_at)
        assert _row(mgr, info.id).state == WAITING_DEPENDENCY
        # Before the reset nothing goes out, however often the pump runs.
        clock[0] = reset_at - 1
        for _ in range(3):
            mgr._taskq_pump()
            await _drain_posted(mgr)
        assert len(calls) == 1
        assert usage_limit_pause.hold_until(now=reset_at - 1) == pytest.approx(reset_at)
        # Past the reset (and past the one-hour wall-clock budget, which counts
        # from the reset for a spent quota): one probe, and the run finishes.
        clock[0] = reset_at + 1
        mgr._taskq_pump()
        await await_until(mgr._tasks[info.id], what="the run finishes after the reset")

    assert info.outcome == "completed" and info.result == "done after the reset"
    assert len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    [
        pytest.param(FIVE_HOUR_WITH_RESET, id="preview-off"),
        pytest.param("The monthly usage limit has been reached", id="no-reset"),
    ],
)
async def test_without_the_rule_the_run_fails_on_its_first_call(monkeypatch, message):
    _preview(monkeypatch, message != FIVE_HOUR_WITH_RESET)
    error = _limit_error(message)
    calls: list[str] = []
    mgr = await _ready_manager(_mock_sessions(_limited_factory(calls, error)))
    coordinator = _fast_coordinator(mgr)
    with patch("kiro_crew.subagent.Stats"), patch("kiro_crew.subagent.sel"):
        info = mgr.spawn("do work")
        assert info is not None
        await await_until(mgr._tasks[info.id], what="the run ends")

    assert info.outcome == "failed"
    assert len(calls) == 1
    assert coordinator.scopes() == []
    assert usage_limit_pause.hold_until() is None


def _park_args(**overrides: Any) -> dict[str, Any]:
    coordinator = overrides.pop("coordinator", object())
    manager = MagicMock()
    manager._shutting_down = False
    manager._yield_for_dependency = AsyncMock(return_value=True)
    manager.dependency_coordinator_async = AsyncMock(return_value=coordinator)
    args: dict[str, Any] = dict(
        run=MagicMock(_manager=manager),
        info=MagicMock(id="run-1", tool_count=0),
        exc=_limit_error(),
        client=MagicMock(),
        output="",
        full_message="the prompt",
    )
    args.update(overrides)
    return args


@pytest.mark.asyncio
async def test_failover_wins_over_the_wait(monkeypatch):
    _preview(monkeypatch, True)
    args = _park_args()
    with patch("kiro_crew.acp_failover_chain.runtime_hop_verdict", return_value="usage_limit"):
        with pytest.raises(AcpError):
            await resend_after_usage_limit(*args.values())
    args["run"]._manager._yield_for_dependency.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_run_with_output_sends_the_continuation(monkeypatch):
    from kiro_crew.subagent import _TRANSIENT_CONTINUE_MSG

    _preview(monkeypatch, True)
    args = _park_args(output="some text")
    with patch("kiro_crew.acp_failover_chain.runtime_hop_verdict", return_value=None):
        assert await resend_after_usage_limit(*args.values()) == _TRANSIENT_CONTINUE_MSG
    signal = args["run"]._manager._yield_for_dependency.await_args.args[1]
    assert signal.dependency_scope == SCOPE and not signal.terminal


@pytest.mark.asyncio
@pytest.mark.parametrize("coordinator", [None, object()], ids=["no-coordinator", "not-a-limit"])
async def test_anything_else_is_raised_again(monkeypatch, coordinator):
    _preview(monkeypatch, True)
    exc = AcpError("plain failure") if coordinator is not None else _limit_error()
    args = _park_args(exc=exc, coordinator=coordinator)
    with pytest.raises(AcpError):
        await resend_after_usage_limit(*args.values())
    args["run"]._manager._yield_for_dependency.assert_not_awaited()


@pytest.mark.asyncio
async def test_parking_moves_both_execution_deadlines_out(monkeypatch):
    """Time parked is not run time: the ``asyncio.timeout`` around the run and the
    reaper's ``timeout_secs`` both move out by the wait, or a 5-hour wait would be
    cut by the 3-hour execution budget."""
    import asyncio

    from kiro_crew.subagent_manager import usage_limit_park

    _preview(monkeypatch, True)
    exc = _limit_error()
    wait = exc.usage_limit_reset_at - time.time()
    info = MagicMock(id="run-1", tool_count=0)
    info.timeout_secs = 10_800
    args = _park_args(info=info, exc=exc)
    with patch("kiro_crew.acp_failover_chain.runtime_hop_verdict", return_value=None):
        async with asyncio.timeout(10_800) as deadline:
            info._exec_timeout = deadline
            before = deadline.when()
            await resend_after_usage_limit(*args.values())
            moved = deadline.when() - before
    assert moved == pytest.approx(wait + usage_limit_park._WAKE_SLACK_SECS, abs=5)
    assert info.timeout_secs - 10_800 == pytest.approx(moved, abs=5)


@pytest.mark.asyncio
async def test_a_queued_follow_up_outlives_a_long_usage_limit_wait(monkeypatch):
    """The follow-up watcher reads the run's deadline each poll, so a park that moved
    ``timeout_secs`` out does not drop the parent's queued correction at the old one."""
    from types import SimpleNamespace

    from test_spawn_followup import _manager, _patch_continue

    import kiro_crew.subagent as subagent_module
    from kiro_crew.subagent import SubagentInfo

    mgr = _manager()
    info = SubagentInfo(
        id="parked-follow-up", task="t", timeout_secs=60  # flake-ok: the test drives the clock
    )
    mgr._agents[info.id] = info
    info.pending_followups = ["important correction"]
    continues: list[str] = []
    _patch_continue(
        monkeypatch,
        mgr,
        lambda cid, task, **kw: (continues.append(cid), SubagentInfo(id="child", task=task))[1],
    )
    # 361 is past the old deadline (60 + 300); the park moves it out at the first poll.
    ticks = iter((0.0, 100.0, 361.0, 362.0))
    polls = [0]

    async def _poll(_delay: float) -> None:
        polls[0] += 1
        if polls[0] == 1:
            info.timeout_secs += 10_000
        else:
            info.done = True

    monkeypatch.setattr(subagent_module, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    monkeypatch.setattr(subagent_module, "asyncio", SimpleNamespace(sleep=_poll))

    await mgr._deliver_followups(info)

    assert continues == [info.id]
    assert info.pending_followups == []
