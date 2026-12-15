"""A Crew sub-agent that meets a spent usage limit waits for its reset instead of failing.

The rule is :mod:`kiro_crew.usage_limit_pause`; this is its sub-agent half, called
from the turn loop (``run_turn``) for an error the retry ladder does not retry.
The dependency adapter turns a spent limit that names its reset into a retryable
``quota_exhausted`` signal on one scope (``taskq/adapters/acp_provider``) only
while the ``usage_limit_pause`` preview is on; every other error, and that one
with the preview off, is raised again here exactly as before.
"""

from __future__ import annotations

import math
import time
from typing import Any

#: Added to the wait so the reset's staged wake (one probe, then the rest by capacity)
#: does not land the run's execution deadline mid-wake.
_WAKE_SLACK_SECS = 300.0


def _extend_execution_deadline(info: Any, wait_secs: float) -> None:
    """Move the run's execution deadline out by *wait_secs*: time parked is not run time.

    Both deadline readers move together: the ``asyncio.timeout`` around the run
    (``info._exec_timeout``) and ``info.timeout_secs``, which the reaper reads.
    """
    extra = max(0.0, wait_secs) + _WAKE_SLACK_SECS
    current = getattr(info, "timeout_secs", 0)
    if isinstance(current, int) and not isinstance(current, bool) and current > 0:
        info.timeout_secs = current + math.ceil(extra)
    deadline = getattr(info, "_exec_timeout", None)
    if deadline is not None and (when := deadline.when()) is not None:
        deadline.reschedule(when + extra)


async def resend_after_usage_limit(
    run: Any,
    info: Any,
    exc: Exception,
    client: Any,
    output: object,
    full_message: str,
) -> str:
    """Park *info* on the usage-limit scope until the reset; the message to send once woken.

    *run* is the turn loop's coordinator (``run._manager`` is the manager); *output*
    is truthy when the turn already streamed text or ran a turn. Raises *exc* when
    the run does not wait: no dependency coordinator, the error is no spent
    limit with a reset (or the preview is off), the operator's ``agent.acp_failover``
    chain moves this run to another backend (failover wins over the wait), or the
    coordinator could not hold the run. After any output the woken run sends the
    continuation the turn loop sends after a transient error; with none it drops the refused prompt and sends *full_message*
    again, as the dependency wait in the turn loop does.
    """
    from kiro_crew.acp_failover_chain import runtime_hop_verdict
    from kiro_crew.llm_helpers import _discard_failed_prompt
    from kiro_crew.subagent import _TRANSIENT_CONTINUE_MSG
    from kiro_crew.taskq.dependency import KIND_QUOTA_EXHAUSTED, classify_exception
    from kiro_crew.usage_limit_pause import note_hold

    manager = run._manager
    coordinator = await manager.dependency_coordinator_async()
    if coordinator is None:
        raise exc
    signal = classify_exception(exc)
    if signal is None or signal.kind != KIND_QUOTA_EXHAUSTED or signal.terminal:
        raise exc
    if runtime_hop_verdict(info, exc, shutting_down=manager._shutting_down) is not None:
        raise exc
    if signal.retry_at is not None:
        note_hold(signal.retry_at)
        _extend_execution_deadline(info, signal.retry_at - time.time())
    if await manager._yield_for_dependency(info, signal) is not True:
        raise exc
    if output or info.tool_count > 0:
        return _TRANSIENT_CONTINUE_MSG
    await _discard_failed_prompt(client, f"Subagent {info.id}")
    return full_message


__all__ = ["resend_after_usage_limit"]
