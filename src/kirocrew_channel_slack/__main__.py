"""``python -m kirocrew_channel_slack``: serve on loopback until stopped.

A platform wheel carries the Rust build of this server at ``bin/kirocrew-channel-slack``
beside this file (``scripts/kas_platform_wheel.py``). When it is there, this process
becomes it: the same environment, tools, queue and state files, in a few MB instead of
about 70. Where no binary ships (the pure wheel, Windows, a source checkout), or when
``CHANNEL_SLACK_PYTHON=1`` asks for it, the Python server below runs.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

#: Where a platform wheel puts the Rust build, relative to this package.
BUNDLED_BINARY = Path(__file__).resolve().parent / "bin" / "kirocrew-channel-slack"


def bundled_binary() -> Path | None:
    """The Rust build to run in place of this server, or None to run Python."""
    if os.name != "posix" or os.environ.get("CHANNEL_SLACK_PYTHON") == "1":
        return None
    if BUNDLED_BINARY.is_file() and os.access(BUNDLED_BINARY, os.X_OK):
        return BUNDLED_BINARY
    return None


def main() -> None:
    binary = bundled_binary()
    if binary is not None:
        sys.stdout.flush()
        sys.stderr.flush()
        os.execv(binary, [str(binary)])  # never returns on success

    from kirocrew_channel_slack.server import create_server

    port = int(os.environ.get("CHANNEL_PORT", "0"))
    if port <= 0:
        raise SystemExit("CHANNEL_PORT is not set")
    server = create_server(dict(os.environ))
    # The token now lives in the API client only; nothing this process starts inherits it.
    os.environ.pop("SLACK_BOT_TOKEN", None)
    os.environ.pop("SLACK_APP_TOKEN", None)
    server.run("streamable-http", host="127.0.0.1", port=port)


if __name__ == "__main__":
    main()
