"""The hold on the desktop agent's run: one latch, the takeover poll, the pointer rule.

**The latch.** One per gateway (the owner's), in one of four states:

* ``idle``: no run. Nothing is refused.
* ``running``: an ask started a run (:meth:`Hold.start_run`). Nothing is refused, and
  the takeover poll runs.
* ``paused``: the person paused it, or took the target app back (reason
  ``takeover``). Every mutating verb is refused with :data:`REFUSAL_PAUSED` until
  Resume; reads still answer.
* ``stopped``: the person stopped it, or Computer Use was turned off. Every mutating
  verb is refused with :data:`REFUSAL_STOPPED` until the next ask.

When the run's chat turn ends (:meth:`Hold.turn_ended`) a running run goes back to
``idle`` with reason ``done``; a paused or stopped one keeps its state.

**The takeover poll.** While the latch is ``running``, a daemon thread reads
``CGEventSourceSecondsSinceLastEventType`` on the HID system state every
:data:`POLL_INTERVAL_SECS`, once per type in :data:`TAKEOVER_EVENT_TYPES` (key down,
the three mouse-button downs, scroll wheel). It never reads the any-event type, and
mouse moves never pause. Input newer than both the run's start and the last Resume,
while the target app (the app of the last mutating verb) is frontmost, pauses the run
with reason ``takeover``; the pause is sticky. A frontmost answer of ``None`` counts as
frontmost, and a read that fails counts as input made now. Before any mutating verb
has named a target, nothing pauses. The thread stops when the latch leaves
``running``, so nothing polls while idle.

**The pointer rule.** A desktop session's verb whose resolved method moves the
pointer is refused while any of the person's input, mouse moves included
(:data:`POINTER_RULE_EVENT_TYPES`), is under :data:`POINTER_IDLE_SECS` old, and while
another pointer-moving call, of any session, is still in flight
(:data:`REFUSAL_POINTER_BUSY`). A failed read refuses.

**The gateway's own input.** A ``global`` click or drag posts real events to the HID
event tap, so its own button downs and drags show in the same idle times. Every
session's pointer-moving call, and only such a call, runs inside
:meth:`Hold.own_input`. A button down or a drag (:data:`OWN_INPUT_EVENT_TYPES`) that
falls inside such a window, or within :data:`OWN_INPUT_GRACE_SECS` after it, is the
gateway's, so it does not pause the run. A key down, a scroll and a mouse move are
never posted to the HID tap, so they always count as the person's. A finished window
is kept while a read can still need it (:meth:`Hold._kept_windows_locked`), however
many calls came after it, because an idle time names the last event of its type
however old that event is.

Writes are lock-guarded; reads take a frozen :class:`RunState` swapped in one
assignment, so they need no lock. Listeners are called outside the lock. No public
method raises. The idle reader, the frontmost probe and the clock are injected, so
tests drive it without a Mac.
"""

from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Callable, Iterator

from kiro_crew.computer_use.types_tools import MUTATING_TOOLS

logger = logging.getLogger(__name__)

RUN_IDLE = "idle"
RUN_RUNNING = "running"
RUN_PAUSED = "paused"
RUN_STOPPED = "stopped"
RUN_STATES: tuple[str, ...] = (RUN_IDLE, RUN_RUNNING, RUN_PAUSED, RUN_STOPPED)

REASON_NONE = ""
REASON_PERSON = "person"
REASON_TAKEOVER = "takeover"
REASON_COMPUTER_USE_OFF = "computer_use_off"
REASON_DONE = "done"
RUN_REASONS: tuple[str, ...] = (
    REASON_NONE,
    REASON_PERSON,
    REASON_TAKEOVER,
    REASON_COMPUTER_USE_OFF,
    REASON_DONE,
)

REFUSAL_STOPPED = "Stopped by the person."
REFUSAL_PAUSED = "Paused by the person."
REFUSAL_PERSON_ACTIVE = (
    "The person is using the mouse or keyboard, so this pointer-moving call was not "
    "sent. Use the accessibility or app_post method, or try again in a moment."
)
REFUSAL_POINTER_BUSY = (
    "Another call is moving the pointer, so this pointer-moving call was not sent. "
    "Use the accessibility or app_post method, or try again in a moment."
)

# ``CGEventType`` values (CoreGraphics ``CGEventTypes.h``).
CG_EVENT_LEFT_MOUSE_DOWN = 1
CG_EVENT_RIGHT_MOUSE_DOWN = 3
CG_EVENT_MOUSE_MOVED = 5
CG_EVENT_LEFT_MOUSE_DRAGGED = 6
CG_EVENT_RIGHT_MOUSE_DRAGGED = 7
CG_EVENT_KEY_DOWN = 10
CG_EVENT_SCROLL_WHEEL = 22
CG_EVENT_OTHER_MOUSE_DOWN = 25
CG_EVENT_OTHER_MOUSE_DRAGGED = 27

#: What pauses a run: the person pressing a key, a mouse button, or scrolling.
TAKEOVER_EVENT_TYPES: tuple[int, ...] = (
    CG_EVENT_KEY_DOWN,
    CG_EVENT_LEFT_MOUSE_DOWN,
    CG_EVENT_RIGHT_MOUSE_DOWN,
    CG_EVENT_OTHER_MOUSE_DOWN,
    CG_EVENT_SCROLL_WHEEL,
)
#: What refuses a pointer-moving verb: all of the above, and the mouse moving.
POINTER_RULE_EVENT_TYPES: tuple[int, ...] = TAKEOVER_EVENT_TYPES + (
    CG_EVENT_MOUSE_MOVED,
    CG_EVENT_LEFT_MOUSE_DRAGGED,
    CG_EVENT_RIGHT_MOUSE_DRAGGED,
    CG_EVENT_OTHER_MOUSE_DRAGGED,
)
#: What a ``global`` click or drag posts to the HID event tap, so the only types an
#: own-input window can claim: the three button downs and the three drags.
OWN_INPUT_EVENT_TYPES: frozenset[int] = frozenset(
    {
        CG_EVENT_LEFT_MOUSE_DOWN,
        CG_EVENT_RIGHT_MOUSE_DOWN,
        CG_EVENT_OTHER_MOUSE_DOWN,
        CG_EVENT_LEFT_MOUSE_DRAGGED,
        CG_EVENT_RIGHT_MOUSE_DRAGGED,
        CG_EVENT_OTHER_MOUSE_DRAGGED,
    }
)

POLL_INTERVAL_SECS = 0.075
POINTER_IDLE_SECS = 1.0
OWN_INPUT_GRACE_SECS = 0.25

IdleReader = Callable[[int], float]
FrontmostProbe = Callable[[int], "bool | None"]
Clock = Callable[[], float]


@dataclass(frozen=True)
class RunState:
    """One immutable reading of the latch."""

    state: str = RUN_IDLE
    reason: str = REASON_NONE
    target_app: str = ""
    target_pid: int = 0
    #: The session the run was started for.
    session_key: str = ""
    #: Whether the run's chat turn is still open: set by an ask, cleared at turn end.
    turn_open: bool = False
    started_at: float = 0.0
    resumed_at: float = 0.0
    #: Bumped by every ask and every Resume, so a poll that read an older run cannot
    #: pause a newer one.
    generation: int = 0

    def as_payload(self) -> dict[str, str]:
        """The ``run`` object of the routes' ``State``."""
        return {"state": self.state, "reason": self.reason, "target_app": self.target_app}


def _read_idle(event_type: int) -> float:
    from kiro_crew.computer_use import macos_ffi

    return macos_ffi.seconds_since_input(event_type)


def _probe_frontmost(pid: int) -> "bool | None":
    from kiro_crew.computer_use import apps_macos

    return apps_macos.is_frontmost(pid)


class Hold:
    """The latch, its listeners, the takeover poller and the own-input windows."""

    def __init__(
        self,
        *,
        idle_reader: "IdleReader | None" = None,
        frontmost: "FrontmostProbe | None" = None,
        clock: "Clock | None" = None,
        interval: float = POLL_INTERVAL_SECS,
    ) -> None:
        self._idle_reader: IdleReader = idle_reader or _read_idle
        self._frontmost: FrontmostProbe = frontmost or _probe_frontmost
        self._clock: Clock = clock or time.monotonic
        self._interval = interval
        self._lock = threading.Lock()
        self._state = RunState()
        self._listener: "Callable[[RunState], None] | None" = None
        self._poll_stop: "threading.Event | None" = None
        self._poll_thread: "threading.Thread | None" = None
        #: Finished own-input windows, ``(start, end)`` with the grace added.
        self._own_windows: tuple[tuple[float, float], ...] = ()
        #: Start times of own-input windows still open, keyed by a per-call token.
        self._own_open: dict[object, float] = {}

    # ── reads ──

    def snapshot(self) -> RunState:
        """The current latch. Lock-free."""
        return self._state

    def refusal_for(self, tool_name: str) -> "str | None":
        """The latch's refusal for *tool_name*, or ``None``. Reads always answer."""
        if tool_name not in MUTATING_TOOLS:
            return None
        state = self._state.state
        if state == RUN_STOPPED:
            return REFUSAL_STOPPED
        if state == RUN_PAUSED:
            return REFUSAL_PAUSED
        return None

    def pointer_refusal(self) -> "str | None":
        """:data:`REFUSAL_PERSON_ACTIVE` while the person's input is under a second old.

        :data:`REFUSAL_POINTER_BUSY` while another pointer-moving call is in flight:
        its window would claim the person's button downs and drags as its own.
        """
        try:
            if self._own_open:
                return REFUSAL_POINTER_BUSY
            now = self._clock()
            newest = self._newest_person_input(POINTER_RULE_EVENT_TYPES, now)
            if newest is not None and now - newest < POINTER_IDLE_SECS:
                return REFUSAL_PERSON_ACTIVE
            return None
        except Exception:
            logger.debug("desktop agent pointer rule read failed", exc_info=True)
            return REFUSAL_PERSON_ACTIVE

    # ── transitions ──

    def set_listener(self, listener: "Callable[[RunState], None] | None") -> None:
        """Call *listener* with the new :class:`RunState` after every change."""
        self._listener = listener

    def start_run(self, session_key: str) -> RunState:
        """An ask: the run is ``running`` for *session_key*, and the poll starts."""
        now = self._now()
        with self._lock:
            before = self._state
            self._state = RunState(
                state=RUN_RUNNING,
                session_key=str(session_key or ""),
                turn_open=True,
                started_at=now,
                resumed_at=now,
                generation=before.generation + 1,
            )
            after = self._state
            self._own_windows = self._kept_windows_locked(now)
            self._start_poller_locked()
        return self._changed(before, after)

    def stop(self, reason: str = REASON_PERSON) -> RunState:
        """Stop the run: every mutating verb is refused until the next ask."""
        with self._lock:
            before = self._state
            self._state = replace(before, state=RUN_STOPPED, reason=reason)
            after = self._state
            self._stop_poller_locked()
        return self._changed(before, after)

    def pause(self, reason: str = REASON_PERSON) -> RunState:
        """Pause a running run. Any other state is left as it is."""
        with self._lock:
            before = self._state
            if before.state == RUN_RUNNING:
                self._state = replace(before, state=RUN_PAUSED, reason=reason)
                self._stop_poller_locked()
            after = self._state
        return self._changed(before, after)

    def resume(self) -> RunState:
        """Resume a paused run: running while its turn is open, else idle."""
        now = self._now()
        with self._lock:
            before = self._state
            if before.state == RUN_PAUSED:
                if before.turn_open:
                    self._state = replace(
                        before,
                        state=RUN_RUNNING,
                        reason=REASON_NONE,
                        resumed_at=now,
                        generation=before.generation + 1,
                    )
                    self._own_windows = self._kept_windows_locked(now)
                    self._start_poller_locked()
                else:
                    self._state = replace(before, state=RUN_IDLE, reason=REASON_NONE)
            after = self._state
        return self._changed(before, after)

    def turn_ended(self, session_key: str) -> RunState:
        """The run's chat turn ended: a running run is done; paused or stopped stay."""
        with self._lock:
            before = self._state
            if not before.session_key or session_key != before.session_key:
                return before
            if before.state == RUN_RUNNING:
                self._state = replace(before, state=RUN_IDLE, reason=REASON_DONE, turn_open=False)
                self._stop_poller_locked()
            else:
                self._state = replace(before, turn_open=False)
            after = self._state
        return self._changed(before, after)

    def computer_use_off(self) -> RunState:
        """Computer Use was turned off: a running or paused run is stopped."""
        with self._lock:
            before = self._state
            if before.state in (RUN_RUNNING, RUN_PAUSED):
                self._state = replace(before, state=RUN_STOPPED, reason=REASON_COMPUTER_USE_OFF)
                self._stop_poller_locked()
            after = self._state
        return self._changed(before, after)

    def note_target(self, name: str, pid: int) -> RunState:
        """Record the app a desktop session's mutating verb is about to act on."""
        with self._lock:
            before = self._state
            self._state = replace(before, target_app=str(name or ""), target_pid=int(pid or 0))
            after = self._state
        return self._changed(before, after)

    def reset(self) -> None:
        """Back to a fresh idle latch with no listener and no poller (tests, teardown)."""
        with self._lock:
            self._stop_poller_locked()
            self._state = RunState()
            self._own_windows = ()
            self._own_open = {}
        self._listener = None

    # ── the gateway's own input ──

    @contextmanager
    def own_input(self) -> Iterator[None]:
        """Mark the button downs and drags made inside this block as the gateway's own.

        For a call that posts to the HID event tap (a ``global`` click or drag) only:
        a window held around any other call would claim the person's clicks.
        """
        token = object()
        try:
            start = self._clock()
            with self._lock:
                self._own_open = {**self._own_open, token: start}
        except Exception:
            logger.debug("desktop agent own-input mark failed", exc_info=True)
            start = None
        try:
            yield
        finally:
            if start is not None:
                self._close_own_window(token, start)

    def _close_own_window(self, token: object, start: float) -> None:
        try:
            now = self._clock()
            with self._lock:
                still_open = dict(self._own_open)
                still_open.pop(token, None)
                self._own_open = still_open
                kept = self._kept_windows_locked(now)
                self._own_windows = kept + ((start, now + OWN_INPUT_GRACE_SECS),)
        except Exception:
            logger.debug("desktop agent own-input close failed", exc_info=True)

    def _kept_windows_locked(self, now: float) -> tuple[tuple[float, float], ...]:
        """The finished own-input windows a read can still need, by time, not by count.

        The pointer rule reads input under :data:`POINTER_IDLE_SECS` old, and the
        takeover poll reads input newer than the running run's start and last Resume,
        and every later run starts after *now*. A window that ended before both can
        hold no event either read counts, so it goes; any other window stays.
        """
        floor = now - POINTER_IDLE_SECS
        run = self._state
        if run.state == RUN_RUNNING:
            floor = min(floor, max(run.started_at, run.resumed_at))
        return tuple(window for window in self._own_windows if window[1] >= floor)

    def _is_own(self, event_type: int, at: float) -> bool:
        if event_type not in OWN_INPUT_EVENT_TYPES:
            return False
        if any(start <= at <= end for start, end in self._own_windows):
            return True
        return any(start <= at for start in self._own_open.values())

    # ── the takeover poll ──

    def poll_once(self) -> bool:
        """One takeover check. ``True`` when it paused the run. Never raises."""
        try:
            return self._poll_once()
        except Exception:
            logger.debug("desktop agent takeover poll failed", exc_info=True)
            return False

    def _poll_once(self) -> bool:
        seen = self._state
        if seen.state != RUN_RUNNING or not (seen.target_app or seen.target_pid):
            return False
        now = self._clock()
        newest = self._newest_person_input(TAKEOVER_EVENT_TYPES, now)
        if newest is None or newest <= max(seen.started_at, seen.resumed_at):
            return False
        if self._target_frontmost(seen.target_pid) is False:
            return False
        with self._lock:
            before = self._state
            if before.state != RUN_RUNNING or before.generation != seen.generation:
                return False
            self._state = replace(before, state=RUN_PAUSED, reason=REASON_TAKEOVER)
            after = self._state
            self._stop_poller_locked()
        self._changed(before, after)
        return True

    def _target_frontmost(self, pid: int) -> "bool | None":
        if pid <= 0:
            return None
        try:
            answer = self._frontmost(pid)
        except Exception:
            return None
        return answer if isinstance(answer, bool) else None

    def _newest_person_input(self, types: tuple[int, ...], now: float) -> "float | None":
        """When the person's newest input of *types* happened, or ``None`` for none.

        A read that raises or answers anything but a finite, non-negative number of
        seconds counts as input made *now*. A button down or drag inside an own-input
        window is the gateway's, not the person's.
        """
        newest: "float | None" = None
        for event_type in types:
            try:
                idle = float(self._idle_reader(event_type))
            except Exception:
                return now
            if idle != idle or idle in (float("inf"), float("-inf")) or idle < 0:
                return now
            at = now - idle
            if self._is_own(event_type, at):
                continue
            if newest is None or at > newest:
                newest = at
        return newest

    def _start_poller_locked(self) -> None:
        self._stop_poller_locked()
        stop = threading.Event()
        thread = threading.Thread(
            target=self._poll_loop,
            args=(stop,),
            name="desktop-agent-takeover",
            daemon=True,
        )
        self._poll_stop, self._poll_thread = stop, thread
        try:
            thread.start()
        except Exception:
            logger.debug("desktop agent takeover poller did not start", exc_info=True)
            self._poll_stop, self._poll_thread = None, None

    def _stop_poller_locked(self) -> None:
        if self._poll_stop is not None:
            self._poll_stop.set()
        self._poll_stop, self._poll_thread = None, None

    def poller_thread(self) -> "threading.Thread | None":
        """The running poll thread, or ``None`` when nothing polls."""
        return self._poll_thread

    def _poll_loop(self, stop: threading.Event) -> None:
        while not stop.wait(self._interval):
            if self.poll_once():
                return

    # ── helpers ──

    def _now(self) -> float:
        try:
            return self._clock()
        except Exception:
            return time.monotonic()

    def _changed(self, before: RunState, after: RunState) -> RunState:
        if after.as_payload() == before.as_payload() and after.session_key == before.session_key:
            return after
        listener = self._listener
        if listener is not None:
            try:
                listener(after)
            except Exception:
                logger.debug("desktop agent hold listener failed", exc_info=True)
        return after


_HOLD = Hold()


def get_hold() -> Hold:
    """The gateway's one hold."""
    return _HOLD


__all__ = [
    "OWN_INPUT_EVENT_TYPES",
    "POINTER_IDLE_SECS",
    "POINTER_RULE_EVENT_TYPES",
    "POLL_INTERVAL_SECS",
    "REASON_COMPUTER_USE_OFF",
    "REASON_DONE",
    "REASON_NONE",
    "REASON_PERSON",
    "REASON_TAKEOVER",
    "REFUSAL_PAUSED",
    "REFUSAL_PERSON_ACTIVE",
    "REFUSAL_POINTER_BUSY",
    "REFUSAL_STOPPED",
    "RUN_IDLE",
    "RUN_PAUSED",
    "RUN_REASONS",
    "RUN_RUNNING",
    "RUN_STATES",
    "RUN_STOPPED",
    "TAKEOVER_EVENT_TYPES",
    "Hold",
    "RunState",
    "get_hold",
]
