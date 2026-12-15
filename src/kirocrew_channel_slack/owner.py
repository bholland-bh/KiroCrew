"""One server per state directory, and none outliving the gateway that started it.

Two servers on one state directory would each journal and ack Slack events the
other never sees, and overwrite each other's inbox. So a server holds an exclusive
lock on ``<state dir>/server.lock`` for its whole life and refuses to start while
another holds it; the host retries with back-off. And a server whose parent (the
gateway's channel host) is gone exits, so a gateway killed without its children
leaves none behind to hold that lock.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path
from typing import IO

#: How often the parent is looked for.
PARENT_CHECK_S = 2.0


def hold_state_dir(state_dir: Path) -> IO[bytes]:
    """Take the state directory's lock, or exit when another server holds it.

    The returned file must stay open: closing it (or exiting) releases the lock.
    """
    state_dir.mkdir(parents=True, exist_ok=True)
    fh = open(state_dir / "server.lock", "a+b")  # noqa: SIM115 - held for the process life
    try:
        if sys.platform == "win32":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        raise SystemExit(f"another channel server holds {state_dir}; not starting a second")
    return fh


def exit_with_parent(expected: int | None = None) -> None:
    """Exit once the process that started this one is gone (POSIX: re-parented).

    *expected* is the host's pid (``CHANNEL_HOST_PID``): a server whose parent is
    already someone else (the host died while it started) exits at once, before it
    takes the state-directory lock.
    """
    if sys.platform == "win32":
        # shortcut: Windows keeps the old parent id after the parent dies, so this
        # watch is POSIX only; there the state-dir lock still stops a second writer.
        return
    parent = os.getppid()
    if expected is not None and parent != expected:
        os._exit(0)

    def watch() -> None:
        while True:
            time.sleep(PARENT_CHECK_S)
            if os.getppid() != parent:
                os._exit(0)

    threading.Thread(target=watch, name="parent-watch", daemon=True).start()
