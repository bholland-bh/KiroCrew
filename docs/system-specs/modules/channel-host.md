# Channel host (`channel_host/`): chat apps as channel MCP servers

Issue: [#51389](https://github.com/kirodotdev/KiroCrew/issues/51389). The
built-in channels ([messaging.md](messaging.md)) are unchanged and keep working;
this is a second, opt-in path beside them.

A channel server is a process that serves one chat app account over MCP. It runs
as its own process, never inside the gateway or the core MCP server, and imports
nothing from `kiro_crew`. The host below is generic and names no chat app. What a server must do is the contract on this page: the
`CHANNEL_*` environment the host sets, the per-key tool list, and `events_poll`.

## The Slack server (`kirocrew_channel_slack`)

Kiro Crew ships one channel server in its package: `src/kirocrew_channel_slack/`,
a top-level package beside `kiro_crew` that `kiro_crew` never imports. It runs as
its own process, started by the host from an entry such as
`"command": ["<the gateway's python>", "-m", "kirocrew_channel_slack"]`; its one
added dependency, `mcp==2.3.0`, is in `install_requires`, and Slack's Web API and
Socket Mode come through `slack-sdk`, which core already pins. Its environment is
listed in `server.py`'s docstring: `SLACK_ENV_FILE` (an owner-only file holding
`SLACK_BOT_TOKEN` and `SLACK_APP_TOKEN`, so the gateway config names a path, never a
token), `CHANNEL_REAL=1` for real Slack (Socket Mode inbound, journaled and fsynced
before each ack, history backfilled on connect), `SLACK_REPLY_ONLY`,
`SLACK_SEED_SINCE_S`. Bot token scopes: `chat:write`, `reactions:write`,
`files:read`, `files:write` and the `*:history` scopes; interactivity on for the
approval buttons. Its unit tests are `test/channel_slack/`; the end-to-end runs
against a fake Slack, and the live scripts a person runs against real Slack, are in
`scripts/channel_slack/`.

## What the bot sees

A bot gets a channel's tools only when its agent spec lists the stdio facade for
that server and the server entry names that bot:

```json
"mcpServers": {
  "chat": {
    "command": "<python with kiro_crew>",
    "args": ["-P", "-m", "kiro_crew.channel_host", "connect", "--server", "chat", "--bot", "momo"]
  }
}
```

`connect` (`channel_host/connect.py`) reads the bot's action key from the host's
owner-only key file, `<data home>/channel-host/keys/<server>/<bot>.json` (one per
bot, holding only that bot's key), and relays the
session's MCP traffic to the server through `channel_host/facade_bridge.py`'s
`ChannelBridge`, a `kas_http_bridge.Bridge` that keeps the header in that process and
follows no redirect. On every `tools/call` it asks the two gates the core
`send_message` tool asks, for the bot's own session (both written into the key
file): its `capabilities.messaging` grant and its `channels` member for the entry's
`channel_type`. It boots the platform first so the policy ceiling is read. It answers a denied call with an
error and sending nothing, and it passes every string argument through
`redact_exfiltration_urls_then_credentials`, the scrub the built-in channel posts
get. A bot the entry does not name has no key: `connect` exits 2 with one line and
the session has no such server.

The server filters `tools/list` per bearer key, so a bot lists only model tools
(send, reply in a thread, edit, react, read history, and the like), and its
`instructions` say what its chat app has and has not. A server that moves files
keeps both directions under the `CHANNEL_FILE_MAX_BYTES` cap (20 MB by default):

- **Upload passes file_send's gate.** The host sets `CHANNEL_FILE_GATE` to
  `python -P -m kiro_crew.channel_host gate-file --server <name>` (`channel_host/file_gate.py`,
  with the gateway's `KIROCREW_HOME`, `KIROCREW_WORKSPACE` and `PYTHONPATH`, so a
  gateway whose workspace is set by env judges uploads against its own root). The
  server runs it once per upload; it calls
  `dashboard.handlers.files._gate_upload_file`, the same gate `file_send` uses: the
  outbox or the workspace root only, the descriptor-safe read, the binary MIME
  allowlist and the credential content scans, so a file holding a key is refused.
  Each refusal is in the SEL audit under `tool_kind` `channel_server`, and each pass
  as `approved`. The server uploads the bytes the gate wrote, never a second read.
  The server imports nothing from `kiro_crew`, which is why the gate is a command;
  it gets only the plain environment, never the chat credential. With no
  `CHANNEL_FILE_GATE`, uploads are refused.
- **The account passes the policy's posture.** The host sets `CHANNEL_POSTURE_GATE`
  to `python -P -m kiro_crew.channel_host posture --member <channel_type>`
  (`channel_host/posture_gate.py`). Once the server knows which account its token
  signed in to, it asks with those ids (`{leaf: value}`), and each is checked as
  `governance_permits("channels", "<member>/<leaf>:<value>")`, the policy-only
  `channels.posture` ceiling the built-in Slack checks; an empty id is probed so a
  pinned leaf denies it, and any error answers no. The Slack server asks with
  `allowed_team_ids` and `allowed_enterprise_ids` and does not start on real Slack
  without a yes.
  With `--serve` the gate stays up and answers a line per question: the Slack
  server asks it for every conversation a bot names (`allowed_channel_ids`, the
  leaf the built-in Slack asks on each read and write) before the tool runs, and for
  a file's conversations before a download, each question carrying the admitted
  workspace ids too, so a workspace the policy later revokes refuses every call.
  The server also asks the workspace alone every 30 s and exits after two refusals
  in a row; the host's respawn then meets the refusal at start. The host drops an
  inbound message from a conversation that leaf refuses, as the built-in Slack
  does. The server applies the same check to
  Kiro Crew's own approval-card tools, and a dropped message does not move where
  cards go.
- **Download goes to the bot's work dir.** The host sets `CHANNEL_WORK_DIRS` to each
  bot's session work dir (`config.loader._session_work_dir(<bot session>)`, under the
  workspace root). A server writes a file a person posted under its `received/`
  (created `O_EXCL|O_NOFOLLOW`, path kept inside it), and reads a relative upload
  path from it, so a received file can be sent back through the gate.

`events_poll` is marked `_meta["io.kirocrew/audience"] = "harness"` and is
listed and callable only with the bot's events key, which the host holds and the
bot never sees. A `tools/call` naming an argument the tool does not declare is
refused with the list of arguments it takes; the SDK would otherwise drop the
argument and run the call.

One Slack server owns its state directory: it holds an exclusive lock on
`<state dir>/server.lock` for its life and refuses to start while another holds it
(the host's back-off retries), and on POSIX it exits when its parent, the channel
host, is gone, so a gateway killed without its children leaves no second writer.

## Inbound

```
chat app -> server queue (cursor, sender allow list) --events_poll--> events shim -> session
```

- **Queue.** The server keeps every message it fetched in its state file
  (an inbox file in the folder `CHANNEL_STATE_DIR` names, `<data home>/channel-host/servers/<server>`,
  replaced atomically) until every bot that may
  see it has polled past it. A `kill -9` of the server loses nothing. The
  per-conversation and per-thread backfill marks are saved to `socket-journal.jsonl.marks`
  before a compaction drops the rows behind them, so a restart still re-reads a
  quiet conversation.
- **Sender check.** In the server, per bot, deny by default:
  `bots.<bot>.allow_senders` lists the chat user ids the bot hears. A list over
  500 ids (either `allow_senders` or `approvers`) skips that bot with a warning;
  it is never cut short.
- **Shim.** `channel_host/shim.py`, one per (server, bot), long-polls
  `events_poll` (`{name, cursor, timeoutMs}` in, `{events, cursor, hasMore,
  nextPollMs}` out, the SEP-3415 `events/poll` shape) with a 20 s wait. It stores
  the bot's cursor in `<data home>/channel-host/cursors/<server>.json` only after
  the session took the event, and drops a re-delivered `eventId`. A gateway
  restart resumes from that cursor. When a harness speaks MCP Events the shim is
  the piece to remove; the server interface stays.
- **Delivery.** `channel_host/deliver.py` frames the event as
  `[Channel message, untrusted] [<server>:<conversation> thread:<id>] [msg <id>] <user>: <text>`
  and calls `session_deliver.deliver` with the `peer` origin to start a new turn
  when the session is idle, and saves the slot (`flush_slot_now`) before it
  reports the message taken. `flush_slot_now` returns True only when the window
  is on disk; a save that raised, was refused, or was put off (a guarded save in
  flight) returns False. That save is retried with a growing wait up to 30 s, never
  reported as not taken: the turn has started, and a retry by the shim would start
  a second one. A close in progress ends the retry, since its archival save writes
  the window. The delivery is `peer(steer=False, untrusted=True)`: its turn
  starts as a Dashboard card's turn does (`_card_origin`), taking neither YOLO nor
  Trust for its whole length, a recovery included, however the grant changes
  while it runs. On an idle slot whose queue already holds work, the text queues
  behind it with the card mark (`cardOrigin`), so its drain runs it the same way,
  and that counts as taken. It is never steered into a running turn (an unused
  steer is requeued without the mark); a busy or paused session leaves the cursor
  and the shim retries. A message is held, not delivered, while the `channels`
  policy denies the entry's `channel_type` (asked per message, so a deny needs no
  restart), while a dashboard YOLO grant is live (`is_yolo_active`), and while the
  bot's session trusts all tools (`_slot_is_trusted`). A session that cannot take
  it (closed, no dashboard) leaves the cursor before that event, and the shim
  retries with back-off.

## Tool approvals as chat buttons

A bot whose entry names `bots.<bot>.approvers` (chat user ids) gets its own tool
prompts drawn as a card with Approve and Deny buttons in the chat. With no list
(the default) nothing is drawn and the dashboard alone answers. The built-in
channels' approval cards are not touched.

```
session tool prompt -> relay (approvals.py) --post_approval--> server -> card
click -> server queue (approval.response) --events_poll--> shim -> relay -> pinned resolver
```

- **Card.** `channel_host/approvals.py` keeps one `ApprovalRelay` per such bot. It
  reads the bot session's waiting tool prompts every 0.5 s from the registry the
  Owner approval routes read (`approvals_gateway.py`, over
  `crew_api_approvals.live_approvals`: native prompts only, text already
  redacted) and calls the server's `post_approval` with the bot's events key. The
  card goes to the thread of the last message delivered to the bot; with none
  yet, no card. A deny-rule override prompt gets no card: only the dashboard may
  approve it. The card shows at most 1,500 characters of the call and says so, with
  the whole length, when it shows less. It names the prompt by a random nonce,
  never the engine's request id (those recur). A server that draws cards serves `post_approval`,
  `update_approval` and `notify_user` with `harness` audience: the model neither
  lists nor calls them.
- **Click.** The server turns the press into an `approval.response` event
  (`kind approval_response`, the nonce, `approve` or `deny`, the clicker's id) in
  the same queue as messages, visible to the bot named on the card whoever
  clicked. No tool call waits on a person.
- **Checks, on the gateway.** The clicker must be in `approvers`; an approve must
  pass the `channels` governance gate for the entry's `channel_type` at click time,
  the same member the start gate asks (a deny always passes); the prompt must
  still wait (same request, same permission row, future not settled). The last
  check and the answer are one step with no await, through
  `decisions.resolve_pinned_slot_approval`, so the first answer from any surface
  wins. Deny is `rejected_once`: that call is refused and the turn goes on.
- **Card after.** Answered here: `Approved.` or `Denied.` naming the clicker, no
  buttons. Ended elsewhere (dashboard, timeout, stop): the relay retires the card
  on its next look. A click on an ended card, a second click, or one on a card from
  before a gateway restart changes nothing and the card says so. A refused clicker
  is told privately; the card keeps its buttons.

## Credentials

- An entry's `env` is passed to that server process only. A credential-shaped key
  (`TOKEN`, `SECRET`, `PASSWORD`, `KEY`, `COOKIE`) must be a `secret://NAME`
  reference; `mcp_gateway/secret_uri.resolve_secret_uris` resolves it at spawn
  and the host clears its copy once the child has started. A literal is refused
  and the entry skipped.
- The server holds the line itself, so a bot that reads its action key and calls the
  server without the facade gets no more than through it: it refuses a bot's
  model-tool calls until the host says that bot may post (`set_posting`, a
  `harness` tool the host calls with each bot's events key when the server starts
  and every 30 s, from the bot session's `capabilities.messaging` grant and its
  `channels` member), and it passes every string argument through the same
  `redact_exfiltration_urls_then_credentials` scrub. The Slack server imports that
  scrub from the package it ships in, and a real Slack server without it does not
  start.
- The bot holds only its action key, and each bot's key file holds only its own
  key. A key file holds no chat credential.
  On one uid the bot's own shell can still read the key file and the server's
  `/proc/<pid>/environ`; the OS sandbox is the boundary for that, as for every
  local MCP server.

## Lifecycle

`channel_host/boot.py::start_channel_host` runs at the end of
`_start_channel_transports` and does nothing unless the `channel_servers` Feature
Preview is on (`dashboard.feature_previews.channel_servers`, read through
`edition_locks.preview_on`, so it is always off in an LTS build). It is read at
start only: a switch takes effect after a gateway restart, and its row in Settings >
Developer > Feature previews shows the restart pill. Each server's start is also asked of the `channels` governance
gate (`_channel_transport_permitted`) by its `channel_type` (the entry's name when
unset), so a policy that denies a chat app's channel name denies every entry of
that `channel_type`. Two bots on one chat app are two entries (for example
`<app>-a` and `<app>-b`), each with its own token, process, port, key file, cursor
file and state directory, and both carry the app's `channel_type`. The host
passes that member to the server as `CHANNEL_TYPE`, and the shipped Slack server
refuses to start on real Slack unless it is `slack`, so naming an entry otherwise
cannot move it out from under an administrator's Slack deny or posture. The host starts each server in its
own process group on a free loopback port, writes the key file once it listens
(a failed write reaps the child). Every 30 s it asks the `channels` policy for the
entry's `channel_type` and stops a server whose app is now denied, starting it again
once allowed, so the deny holds on the server itself, not only in the facade. It
respawns it with back-off (1 s doubling to
60 s) when it exits; keys and the port are kept across a respawn, because a running
facade holds the URL it read once. `stop_channel_host`, called from `_shutdown` before the MCP
broker stops, cancels the host, which stops every server
(`platform_compat.terminate_and_reap`) and removes the key files.

## Settings

The on/off switch is the Feature Preview above (default off); the section has no
switch of its own. `channel_servers.servers` is `restart=True`. An entry is `{command, env, account, bots, channel_type}`; `command[0]`
must be an absolute path, names are plain (`[A-Za-z0-9._-]`, at most 64), and a
bad entry is skipped with a warning that names the field, never a value.

## Not built yet

- Streaming replies drawn by the server (a gateway-only render tool) (#51389
  design). Approval cards have no Trust button, no card for background (cron,
  subagent) prompts, and no requester rule (a shared user answering their own
  turn's prompt).
- A destination check (`may_send_to`) before a send: the bot may post to any
  conversation the chat app lets its token post to.

## Tests

`test/test_channel_host.py` (settings, cursor rules, delivery, boot, connect, the
upload gate command) and `test/test_channel_host_approvals.py` (the relay's
checks, `approvers`, the click event shape, the click-time policy member);
`test/channel_slack/` for the Slack server. The `scripts/channel_slack/e2e_*.py`
runs start real processes and are not pytest tests.
