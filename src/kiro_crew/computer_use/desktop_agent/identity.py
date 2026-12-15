"""Whether a computer-use caller is the desktop agent's chat, or a sub-agent of it.

A session is a desktop session when it is:

* the session the hold's current run was started for;
* a dashboard chat whose slot has origin ``desktop_agent``
  (:data:`DESKTOP_AGENT_ORIGIN`);
* a sub-agent whose parent lineage reaches either of those;
* while a desktop turn is live, any caller this module cannot place: an empty key,
  an ``unresolved:`` placeholder the Computer Use shim sends when it could not name
  its caller, a lookup that raised or answered "unknown", a lineage that loops or runs
  deeper than :data:`MAX_LINEAGE_DEPTH`, or lookups that were never installed.

The slot origin and a sub-agent's parent are dashboard state, which this package must
not import. The dashboard installs both lookups at gateway start
(:func:`install_lookups`); until then every question is "cannot tell". The installed
pair is one immutable value swapped in a single assignment, so a reader needs no lock.
:func:`is_desktop_session` never raises.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable

from kiro_crew.computer_use.desktop_agent import hold

logger = logging.getLogger(__name__)

#: The slot origin the desktop agent's ask route creates its chat with. Equal to
#: ``SlotOrigin.DESKTOP_AGENT`` (pinned by a test, since this package cannot import it).
DESKTOP_AGENT_ORIGIN = "desktop_agent"
#: What the Computer Use shim sends in place of a session key it could not resolve.
#: Equal to ``mcp_computer.UNRESOLVED_SESSION_PREFIX`` (pinned by a test).
UNRESOLVED_PREFIX = "unresolved:"
#: How many parent hops a lineage walk follows before it gives up as "cannot tell".
MAX_LINEAGE_DEPTH = 16

#: Session key -> the origin of the dashboard slot it names: ``""`` when the key names
#: no slot (or a slot with no origin), ``None`` when the answer cannot be read.
SlotOriginLookup = Callable[[str], "str | None"]
#: Session key -> the session that spawned it: ``""`` when the key is not a sub-agent's
#: or has no parent, ``None`` when the answer cannot be read.
ParentLookup = Callable[[str], "str | None"]


@dataclass(frozen=True)
class Lookups:
    """The two dashboard lookups the identity walk reads."""

    slot_origin: SlotOriginLookup
    parent_of: ParentLookup


_lookups: "Lookups | None" = None


def install_lookups(*, slot_origin: SlotOriginLookup, parent_of: ParentLookup) -> None:
    """Install the dashboard's lookups. Called once at gateway start."""
    global _lookups
    _lookups = Lookups(slot_origin=slot_origin, parent_of=parent_of)


def clear_lookups() -> None:
    """Drop the installed lookups (gateway teardown and tests)."""
    global _lookups
    _lookups = None


def is_desktop_session(session_key: str) -> bool:
    """Whether *session_key* gets the desktop agent's treatment. Never raises.

    Answers ``True`` whenever it cannot tell while a desktop turn is live, and
    ``False`` when it cannot tell and none is.
    """
    try:
        return _resolve(session_key)
    except Exception:
        logger.debug("desktop agent identity check failed", exc_info=True)
        return _live()


def _live() -> bool:
    """Whether a desktop turn is live, read from the hold; ``True`` when unreadable."""
    try:
        return hold.get_hold().snapshot().turn_open
    except Exception:
        return True


def _resolve(session_key: str) -> bool:
    key = session_key if isinstance(session_key, str) else ""
    run_key = hold.get_hold().snapshot().session_key
    if run_key and key == run_key:
        return True
    if not key or key.startswith(UNRESOLVED_PREFIX):
        return _live()
    lookups = _lookups
    if lookups is None:
        return _live()
    seen: set[str] = set()
    current = key
    for _ in range(MAX_LINEAGE_DEPTH):
        if current in seen:
            return _live()
        seen.add(current)
        if run_key and current == run_key:
            return True
        origin = lookups.slot_origin(current)
        if origin is None:
            return _live()
        if origin == DESKTOP_AGENT_ORIGIN:
            return True
        parent = lookups.parent_of(current)
        if parent is None:
            return _live()
        if not parent:
            return False
        current = parent
    return _live()


__all__ = [
    "DESKTOP_AGENT_ORIGIN",
    "MAX_LINEAGE_DEPTH",
    "UNRESOLVED_PREFIX",
    "Lookups",
    "clear_lookups",
    "install_lookups",
    "is_desktop_session",
]
