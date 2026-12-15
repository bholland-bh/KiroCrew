"""``python -m kirocrew_channel_slack``: serve on loopback until stopped."""

from __future__ import annotations

import os

from kirocrew_channel_slack.server import create_server


def main() -> None:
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
