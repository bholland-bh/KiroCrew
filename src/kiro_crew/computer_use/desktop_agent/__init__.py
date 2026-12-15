"""The desktop agent's computer-use half: who a desktop session is, and the hold on its run.

The desktop agent is a chat the owner starts from a small panel over the app they are
using. Its ``computer_*`` calls go through the same chokepoint as any other chat's
(:mod:`kiro_crew.computer_use.tools`); this package adds what differs for it:

* :mod:`.identity`: whether a caller is the desktop chat, or a sub-agent of it, and
  the stricter answer for a caller nothing can place while a desktop turn is live;
* :mod:`.hold`: the latch the person's Stop, Pause and takeover move, and the
  pointer rule;
* :func:`screenshots_withheld`: the screenshot switch. Screenshots are withheld from a
  desktop session unless the keystone ``desktop_agent_screenshots`` leaf is a literal
  ``true``.

Every function here is a thin wrapper that never raises, because each is called from
inside ``_dispatch`` or the observation ceiling, where an exception would become a
generic tool error instead of the answer the caller needs.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Iterator

from kiro_crew.computer_use.desktop_agent import hold, identity
from kiro_crew.computer_use.desktop_agent.identity import is_desktop_session
from kiro_crew.computer_use.types_tools import MUTATING_TOOLS

logger = logging.getLogger(__name__)


def screenshots_withheld(session_key: str) -> bool:
    """Whether screenshots are withheld from *session_key*. Never raises.

    ``True`` for a desktop session while the keystone leaf is anything but ``true``,
    and when the answer cannot be read at all.
    """
    try:
        if not is_desktop_session(session_key):
            return False
        from kiro_crew.computer_use import enable_state

        return not enable_state.desktop_agent_screenshots()
    except Exception:
        logger.debug("desktop agent screenshot check failed", exc_info=True)
        return True


def hold_refusal(tool_name: str) -> "str | None":
    """The hold's refusal for a desktop session's *tool_name*, or ``None``."""
    try:
        return hold.get_hold().refusal_for(tool_name)
    except Exception:
        logger.debug("desktop agent hold read failed", exc_info=True)
        return hold.REFUSAL_STOPPED if tool_name in MUTATING_TOOLS else None


def pointer_refusal() -> "str | None":
    """The pointer rule's refusal for a desktop session's pointer-moving verb, or ``None``."""
    try:
        return hold.get_hold().pointer_refusal()
    except Exception:
        logger.debug("desktop agent pointer rule failed", exc_info=True)
        return hold.REFUSAL_PERSON_ACTIVE


def note_target(name: str, pid: int) -> None:
    """Record the app a desktop session's mutating verb acts on."""
    try:
        hold.get_hold().note_target(name, pid)
    except Exception:
        logger.debug("desktop agent target note failed", exc_info=True)


@contextmanager
def own_input() -> Iterator[None]:
    """Mark a pointer-moving call's button downs and drags as the gateway's own.

    Held around a ``global`` click or drag only, the one kind of call that posts to
    the HID event tap (see :mod:`.hold`).
    """
    with hold.get_hold().own_input():
        yield


__all__ = [
    "hold",
    "hold_refusal",
    "identity",
    "is_desktop_session",
    "note_target",
    "own_input",
    "pointer_refusal",
    "screenshots_withheld",
]
