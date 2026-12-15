"""Unit tests for the Slack channel server (``kirocrew_channel_slack``).

The server runs as its own process and core never imports it; these tests import
the server package directly. The end-to-end runs with real processes are the
scripts in ``scripts/channel_slack/``.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest
from conftest_opt_in import make_escaping_link
from slack_sdk.web import WebClient

from kirocrew_channel_slack import files as slack_files
from kirocrew_channel_slack.guard import AUDIENCE_HARNESS, AUDIENCE_MODEL, Keys
from kirocrew_channel_slack.inbox import PAGE, Inbox
from kirocrew_channel_slack.server import SlackApi, _vet_base, read_env_file
from kirocrew_channel_slack.socket_feed import SocketFeed, interactive_updates, message_update


def _update(n: int, user: str = "alice") -> dict[str, Any]:
    return {
        "update_id": n,
        "message": {
            "message_id": f"m{n}",
            "conversation": "C1",
            "user": user,
            "text": f"t{n}",
            "ts": 0,
        },
    }


def _inbox(tmp_path: Path, allow: dict[str, list[str]] | None = None) -> Inbox:
    async def fetch(offset: int) -> list[dict[str, Any]]:
        return []

    return Inbox(
        "slack",
        "main",
        fetch,
        allow or {"momo": ["alice"]},
        tmp_path / "inbox.json",
        frozenset({"UBOT"}),
    )


def test_a_post_is_sent_with_link_unfurls_off() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    class _Client:
        def api_call(self, method: str, **kw: Any) -> Any:
            calls.append((method, kw))
            return type("R", (), {"data": {"ok": True}})()

    api = SlackApi(_Client())  # type: ignore[arg-type]
    api._post("chat.postMessage", {"channel": "C1", "text": "https://x.example/?q=secret"})
    api._post("conversations.history", {"channel": "C1"})
    assert calls[0][1]["json"]["unfurl_links"] is False
    assert calls[0][1]["json"]["unfurl_media"] is False
    assert "unfurl_links" not in calls[1][1]["data"]


def test_every_conversation_question_carries_the_admitted_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kirocrew_channel_slack.posture import PostureGate

    asked: list[dict[str, str]] = []
    gate = PostureGate({"argv": ["gate"], "env": {}})
    monkeypatch.setattr(gate, "permits", lambda ids: asked.append(ids) or True)
    assert gate.admit_account({"allowed_team_ids": "T1", "allowed_enterprise_ids": ""})
    assert gate.conversation("C1")
    assert asked[-1] == {
        "allowed_team_ids": "T1",
        "allowed_enterprise_ids": "",
        "allowed_channel_ids": "C1",
    }


def test_an_upload_is_named_as_the_gate_checked_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    posted: list[dict[str, Any]] = []

    class Client:
        def files_upload_v2(self, **kw: Any) -> dict[str, Any]:
            posted.append(kw)
            return {"file": {"id": "F1"}}

    monkeypatch.setattr(
        slack_files,
        "gated_read",
        lambda gate, bot, target, cap: (tmp_path / "secret-name.exe", b"d"),
    )
    out = slack_files.upload(Client(), {}, "momo", tmp_path, 10, "C1", "report.txt")  # type: ignore[arg-type]
    assert posted[0]["filename"] == "report.txt" and posted[0]["title"] == "report.txt"
    assert out["name"] == "report.txt"


@pytest.mark.parametrize("member", ["", "slack-a"])
def test_a_real_slack_server_refuses_a_member_other_than_slack(member: str) -> None:
    from kirocrew_channel_slack.server import create_server

    env = {"CHANNEL_REAL": "1", "SLACK_BOT_TOKEN": "xoxb-x", "SLACK_APP_TOKEN": "xapp-x"}
    with pytest.raises(SystemExit, match="channel_type"):
        create_server({**env, **({"CHANNEL_TYPE": member} if member else {})})


def test_deny_by_default(tmp_path: Path) -> None:
    box = _inbox(tmp_path, {"momo": []})
    box.events = [box._event(_update(1))]
    assert box.visible("momo", 0)[0] == []
    assert box.visible("nobody", 0)[0] == []


def test_only_allowed_senders_are_visible(tmp_path: Path) -> None:
    box = _inbox(tmp_path)
    box.events = [box._event(_update(1)), box._event(_update(2, "mallory"))]
    evs, last = box.visible("momo", 0)
    assert [e["data"]["user_id"] for e in evs] == ["alice"]
    assert last == 2


def test_a_page_stops_the_cursor_at_its_last_event(tmp_path: Path) -> None:
    box = _inbox(tmp_path)
    box.events = [box._event(_update(n)) for n in range(1, PAGE + 11)]
    evs, last = box.visible("momo", 0)
    assert len(evs) == PAGE
    assert last == PAGE


def test_ack_keeps_events_another_bot_still_needs(tmp_path: Path) -> None:
    box = _inbox(tmp_path, {"momo": ["alice"], "rusty": ["alice"]})
    box.events = [box._event(_update(n)) for n in (1, 2, 3)]
    box.ack("momo", 3)
    assert len(box.events) == 3
    box.ack("rusty", 2)
    assert [e["cursor"] for e in box.events] == ["3"]


def test_the_queue_survives_a_restart(tmp_path: Path) -> None:
    box = _inbox(tmp_path)
    box.events = [box._event(_update(n)) for n in (1, 2)]
    box.fetched = 2
    box._save()
    again = _inbox(tmp_path)
    assert [e["cursor"] for e in again.events] == ["1", "2"]
    assert again.fetched == 2
    assert json.loads((tmp_path / "inbox.json").read_text())["fetched"] == 2


def test_poll_returns_new_events_and_the_next_cursor(tmp_path: Path) -> None:
    box = _inbox(tmp_path)
    box.events = [box._event(_update(1))]

    async def run() -> dict[str, Any]:
        return await box.poll("momo", 0, 0)

    out = anyio.run(run)
    assert [e["eventId"] for e in out["events"]] == ["slack:main:m1"]
    assert out["cursor"] == "1"


def test_keys_tell_the_bot_from_the_shim() -> None:
    keys = Keys({"a": "momo"}, {"e": "momo"})
    assert keys.lookup({"authorization": "Bearer a"}) == ("momo", AUDIENCE_MODEL)
    assert keys.lookup({"authorization": "Bearer e"}) == ("momo", AUDIENCE_HARNESS)
    assert keys.lookup({"authorization": "Bearer x"}) is None
    assert keys.lookup(None) is None


@pytest.mark.parametrize("base", ["https://slack.com/api", "http://10.0.0.1/api"])
def test_only_a_loopback_fake_is_accepted(base: str) -> None:
    with pytest.raises(SystemExit):
        _vet_base(base, real=False)


def test_real_slack_uses_slack_s_own_base_only() -> None:
    assert _vet_base("", real=True) == "https://slack.com/api/"
    assert _vet_base("https://slack.com/api", real=True) == "https://slack.com/api/"
    with pytest.raises(SystemExit):
        _vet_base("https://evil.example/api", real=True)


@pytest.mark.skipif(os.name != "posix", reason="owner-only file modes are POSIX; Windows uses ACLs")
def test_env_file_must_be_owner_only(tmp_path: Path) -> None:
    f = tmp_path / "slack.env"
    f.write_text("SLACK_BOT_TOKEN=xoxb-1\nSLACK_APP_TOKEN='xapp-2'\nOTHER=x\n")
    f.chmod(0o644)
    with pytest.raises(SystemExit):
        read_env_file(f)
    f.chmod(0o600)
    assert read_env_file(f) == {"SLACK_BOT_TOKEN": "xoxb-1", "SLACK_APP_TOKEN": "xapp-2"}


def _feed(tmp_path: Path) -> SocketFeed:
    return SocketFeed("xapp-test", WebClient(token="xoxb-test"), "UBOT", tmp_path / "j.jsonl", 0)


def test_socket_events_map_to_inbox_messages() -> None:
    key, msg = message_update(
        {
            "type": "message",
            "channel": "C1",
            "user": "U1",
            "ts": "1.2",
            "thread_ts": "1.0",
            "text": "hi <@UBOT>",
        },
        "UBOT",
    ) or ("", {})
    assert key == "message:C1:1.2" and msg["thread"] == "1.0" and msg["mentions_bot"]
    assert (
        message_update(
            {"type": "message", "subtype": "message_changed", "channel": "C1", "ts": "1.3"}, "UBOT"
        )
        is None
    )
    got = message_update(
        {
            "type": "reaction_added",
            "user": "U1",
            "reaction": "eyes",
            "event_ts": "2.0",
            "item": {"type": "message", "channel": "C1", "ts": "1.2"},
        },
        "UBOT",
    )
    assert got is not None and got[1]["message_id"] == "1.2" and got[0] != key


def test_a_button_click_becomes_one_raw_interactive_row() -> None:
    rows = interactive_updates(
        {
            "type": "block_actions",
            "trigger_id": "t1",
            "user": {"id": "U1"},
            "channel": {"id": "C1"},
            "container": {"message_ts": "5.0"},
            "message": {"ts": "5.0", "thread_ts": "4.0"},
            "actions": [{"action_id": "approve", "value": "req-9", "action_ts": "6.0"}],
        }
    )
    assert len(rows) == 1
    msg = rows[0][1]
    assert (msg["kind"], msg["action_id"], msg["value"], msg["user"]) == (
        "interactive",
        "approve",
        "req-9",
        "U1",
    )
    assert (msg["conversation"], msg["message_id"], msg["thread"]) == ("C1", "5.0", "4.0")
    assert interactive_updates({"type": "view_submission"}) == []


def test_stop_and_title_events_are_queued_and_our_own_rename_is_not(tmp_path: Path) -> None:
    stop = message_update(
        {
            "type": "agent_session_stopped",
            "channel": "D1",
            "thread_ts": "1.0",
            "user": "U1",
            "event_ts": "2.0",
        },
        "UBOT",
    )
    assert stop is not None and stop[1]["kind"] == "stop" and stop[1]["thread"] == "1.0"
    title = message_update(
        {
            "type": "agent_session_title_changed",
            "channel": "D1",
            "thread_ts": "1.0",
            "title": "Plan",
            "user": "U1",
            "event_ts": "3.0",
        },
        "UBOT",
    )
    assert title is not None and title[1]["kind"] == "title" and title[1]["value"] == "Plan"
    feed = _feed(tmp_path)
    feed.own_titles[("D1", "1.0")] = "Plan"
    assert feed._own_title(title[1]) and not feed._own_title(title[1])


def test_a_retried_or_backfilled_message_is_journaled_once(tmp_path: Path) -> None:
    feed = _feed(tmp_path)
    ev = {"type": "message", "channel": "C1", "user": "U1", "ts": "1.2", "text": "x"}
    assert feed.take(*message_update(ev, "UBOT"))  # type: ignore[misc]
    assert not feed.take(*message_update({**ev, "type": "app_mention"}, "UBOT"))  # type: ignore[misc]
    again = _feed(tmp_path)  # a restart reads the journal back
    assert not again.take(*message_update(ev, "UBOT"))  # type: ignore[misc]
    assert again.seq == 1 and again.latest == {"C1": "1.2"}
    rows = anyio.run(again.fetch, 1)
    assert [r["update_id"] for r in rows] == [1]


def test_a_shared_file_reaches_the_event_as_id_name_type_and_size(tmp_path: Path) -> None:
    ev = {
        "type": "message",
        "subtype": "file_share",
        "channel": "C1",
        "user": "U1",
        "ts": "3.0",
        "text": "",
        "files": [
            {
                "id": "F1",
                "name": "a/b.txt",
                "mimetype": "text/plain",
                "size": 5,
                "url_private": "x",
            },
            {"id": "F2", "mode": "tombstone"},
        ],
    }
    _, msg = message_update(ev, "UBOT") or ("", {})
    assert msg["files"] == [{"id": "F1", "name": "a/b.txt", "mimetype": "text/plain", "size": 5}]
    inbox = _inbox(tmp_path)
    data = inbox._event({"update_id": 1, "message": msg})["data"]
    assert json.loads(data["files"]) == msg["files"]
    assert data["text"].endswith("(file) F1 b.txt text/plain 5 bytes")


def test_download_paths_stay_inside_the_bot_work_dir(tmp_path: Path) -> None:
    folder = tmp_path / "bot"
    folder.mkdir()
    (folder / "ok.txt").write_text("ok")
    (tmp_path / "secret").write_text("no")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.py").write_text("no")
    # A junction on Windows: a file symlink there needs a privilege a developer lacks.
    escape = make_escaping_link(folder, outside)
    assert slack_files.inside(folder, "ok.txt") == (folder / "ok.txt").resolve()
    for bad in ("../secret", str(tmp_path / "secret"), escape, "/etc/passwd"):
        with pytest.raises(slack_files.FileError):
            slack_files.inside(folder, bad)
    assert slack_files.safe_name("../../.bashrc") == "bashrc"


def _gate(stdout: bytes, code: int = 0) -> dict[str, object]:
    script = f"import sys; sys.stdin.read(); sys.stdout.buffer.write({stdout!r}); sys.exit({code})"
    return {"argv": [sys.executable, "-c", script], "env": {}}


def test_an_upload_sends_only_the_bytes_the_gate_checked(tmp_path: Path) -> None:
    ok = _gate(b'{"ok": true, "size": 3, "path": "/w/a.txt"}\nabc')
    assert slack_files.gated_read(ok, "momo", tmp_path / "a.txt", 10) == (Path("/w/a.txt"), b"abc")
    refusals = {
        "refused by the file check: content_redacted": _gate(
            b'{"ok": false, "code": "content_redacted", "error": "x"}\n'
        ),
        "could not run": _gate(b"", 1),
        "short read": _gate(b'{"ok": true, "size": 9, "path": "/w/a"}\nabc'),
        "too large": _gate(b'{"ok": true, "size": 3, "path": "/w/a"}\nabc'),
    }
    for why, gate in refusals.items():
        with pytest.raises(slack_files.FileError, match=why):
            slack_files.gated_read(gate, "momo", tmp_path / "a", 2 if why == "too large" else 10)


def test_a_torn_journal_tail_is_cut_before_the_next_append(tmp_path: Path) -> None:
    from kirocrew_channel_slack.socket_feed import _cut_torn_tail

    journal = tmp_path / "socket-journal.jsonl"
    journal.write_bytes(b'{"update_id": 1}\n{"update_id": 2, "key"')
    _cut_torn_tail(journal)
    assert journal.read_bytes() == b'{"update_id": 1}\n'
    _cut_torn_tail(journal)
    assert journal.read_bytes() == b'{"update_id": 1}\n'


@pytest.mark.skipif(os.name != "posix", reason="dir_fd is POSIX only")
def test_downloads_pin_their_folder_on_posix() -> None:
    assert slack_files._DIR_FD


def test_a_backfill_cut_short_takes_nothing_so_no_gap_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kirocrew_channel_slack import socket_feed

    monkeypatch.setattr(socket_feed, "BACKFILL_MAX", 2)
    feed = _feed(tmp_path)
    pages = iter(
        [
            {
                "messages": [{"type": "message", "user": "U1", "ts": "5.0", "text": "a"}] * 2,
                "has_more": True,
                "response_metadata": {"next_cursor": "c"},
            }
        ]
    )
    feed._read_pages("history", "C1", "0", lambda cur: next(pages))
    assert feed.latest.get("C1") is None
    whole = iter(
        [
            {
                "messages": [{"type": "message", "user": "U1", "ts": "6.0", "text": "b"}],
                "has_more": False,
            }
        ]
    )
    feed._read_pages("history", "C1", "0", lambda cur: next(whole))
    assert feed.latest.get("C1") == "6.0"


def test_no_posture_gate_refuses_the_account() -> None:
    from kirocrew_channel_slack.posture import PostureGate

    assert PostureGate(None).permits({"allowed_team_ids": "T1"}) is False
    assert PostureGate(None).conversation("C1") is False


def test_a_conversation_the_policy_refuses_is_refused_before_the_tool_runs() -> None:
    from types import SimpleNamespace

    from kirocrew_channel_slack.guard import Guard, Posting

    async def only_c1(conversation: str) -> bool:
        return conversation == "C1"

    keys = Keys({"act": "momo"}, {})
    posting = Posting(None, only_c1)
    posting.allowed.add("momo")
    guard = Guard(
        keys, {"send_message": (AUDIENCE_MODEL, frozenset({"conversation", "text"}))}, posting
    )

    async def call_next(ctx: object) -> str:
        return "sent"

    def ctx(conv: str) -> SimpleNamespace:
        return SimpleNamespace(
            method="tools/call",
            params={"name": "send_message", "arguments": {"conversation": conv, "text": "x"}},
            headers={"authorization": "Bearer act"},
        )

    assert anyio.run(guard, ctx("C1"), call_next) == "sent"
    assert getattr(anyio.run(guard, ctx("C999"), call_next), "is_error", False)


def test_a_backfill_takes_the_oldest_message_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    feed = _feed(tmp_path)
    order: list[str] = []
    monkeypatch.setattr(feed, "take", lambda key, msg, via="socket": order.append(key) or True)
    newest_first = {
        "messages": [
            {"type": "message", "user": "U1", "ts": ts, "text": "x"} for ts in ("9.0", "8.0", "7.0")
        ],
        "has_more": False,
    }
    feed._read_pages("history", "C1", "0", lambda cur: newest_first)
    # The restart mark is the newest row journaled, so the oldest must go in first.
    assert [k.rsplit(":", 1)[-1] for k in order] == ["7.0", "8.0", "9.0"]


def test_the_server_refuses_a_bot_kiro_crew_has_not_let_post_and_scrubs_its_text() -> None:
    from types import SimpleNamespace

    from kirocrew_channel_slack.guard import Guard, Posting

    keys = Keys({"act": "momo"}, {"ev": "momo"})
    posting = Posting(lambda text: text.replace("SECRET", "[redacted]"))
    guard = Guard(keys, {"send_message": (AUDIENCE_MODEL, frozenset({"text"}))}, posting)
    seen: list[dict] = []

    async def call_next(ctx: object) -> str:
        seen.append(dict(ctx.params["arguments"]))  # type: ignore[attr-defined]
        return "sent"

    def ctx() -> SimpleNamespace:
        return SimpleNamespace(
            method="tools/call",
            params={"name": "send_message", "arguments": {"text": "a SECRET"}},
            headers={"authorization": "Bearer act"},
        )

    refused = anyio.run(guard, ctx(), call_next)
    assert getattr(refused, "is_error", False) and seen == []
    posting.allowed.add("momo")
    assert anyio.run(guard, ctx(), call_next) == "sent"
    assert seen == [{"text": "a [redacted]"}]


def test_kiro_crew_s_own_card_tools_also_pass_the_conversation_gate() -> None:
    from types import SimpleNamespace

    from kirocrew_channel_slack.guard import Guard, Posting

    async def only_c1(conversation: str) -> bool:
        return conversation == "C1"

    keys = Keys({}, {"ev": "momo"})
    guard = Guard(
        keys,
        {"post_approval": (AUDIENCE_HARNESS, frozenset({"conversation", "title"}))},
        Posting(None, only_c1),
    )

    async def call_next(ctx: object) -> str:
        return "posted"

    def ctx(conv: str) -> SimpleNamespace:
        return SimpleNamespace(
            method="tools/call",
            params={"name": "post_approval", "arguments": {"conversation": conv, "title": "t"}},
            headers={"authorization": "Bearer ev"},
        )

    assert anyio.run(guard, ctx("C1"), call_next) == "posted"
    assert getattr(anyio.run(guard, ctx("C999"), call_next), "is_error", False)


def test_a_live_arrival_after_the_hello_does_not_move_the_backfill_mark(tmp_path: Path) -> None:
    feed = _feed(tmp_path)

    def row(n: int, ts: str) -> dict:
        return {
            "update_id": n,
            "key": f"message:C1:{ts}",
            "message": {"key": f"message:C1:{ts}", "conversation": "C1", "message_id": ts},
        }

    feed._remember(row(1, "100.0"))  # the last message before the socket dropped
    feed._remember(row(2, "300.0"))  # brought live by the new connection
    marks, _threads = feed._marks_before(200.0)
    assert marks == {"C1": "100.0"}


def test_a_second_server_on_one_state_dir_does_not_start(tmp_path: Path) -> None:
    from kirocrew_channel_slack.owner import hold_state_dir

    first = hold_state_dir(tmp_path / "state")
    try:
        if os.name == "posix":
            # flock is per open file, so a second open in this process is refused too.
            with pytest.raises(SystemExit):
                hold_state_dir(tmp_path / "state")
    finally:
        first.close()
    hold_state_dir(tmp_path / "state").close()


def test_a_stop_press_comes_with_the_clicks_past_a_held_message(tmp_path: Path) -> None:
    inbox = _inbox(tmp_path)
    inbox.events = [
        {
            "cursor": "1",
            "name": "message.received",
            "data": {"kind": "message", "user_id": "alice"},
        },
        {"cursor": "2", "name": "message.received", "data": {"kind": "stop", "user_id": "alice"}},
        {"cursor": "3", "name": "message.received", "data": {"kind": "stop", "user_id": "mallory"}},
    ]
    assert [e["cursor"] for e in inbox.clicks("momo", 0)] == ["2"]


def test_a_root_with_no_reply_yet_is_a_thread_to_backfill(tmp_path: Path) -> None:
    feed = _feed(tmp_path)
    feed._remember(
        {
            "update_id": 1,
            "key": "message:C1:100.0",
            "message": {"key": "message:C1:100.0", "conversation": "C1", "message_id": "100.0"},
        }
    )
    assert ("C1", "100.0") in feed.latest_thread
    _marks, threads = feed._marks_before(200.0)
    assert threads == {("C1", "100.0"): "100.0"}


def test_a_compaction_keeps_the_backfill_marks_of_rows_it_drops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kirocrew_channel_slack import socket_feed

    feed = _feed(tmp_path)
    feed._remember(
        {
            "update_id": 1,
            "key": "message:C1:100.0",
            "message": {"key": "message:C1:100.0", "conversation": "C1", "message_id": "100.0"},
        }
    )
    monkeypatch.setattr(socket_feed, "KEEP_ROWS", 0)
    feed._compact(offset=2)
    assert feed._rows == []
    assert feed.latest == {"C1": "100.0"}
    assert ("C1", "100.0") in feed.latest_thread
    # A restart reads them back from the marks file; the journal holds no row.
    again = _feed(tmp_path)
    assert again._rows == []
    assert again.latest == {"C1": "100.0"}
    assert ("C1", "100.0") in again.latest_thread


def test_a_live_arrival_does_not_move_a_compacted_conversation_s_mark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kirocrew_channel_slack import socket_feed

    def row(n: int, ts: str) -> dict[str, Any]:
        key = f"message:C1:{ts}"
        return {
            "update_id": n,
            "key": key,
            "message": {"key": key, "conversation": "C1", "message_id": ts},
        }

    feed = _feed(tmp_path)
    feed._remember(row(1, "100.0"))
    monkeypatch.setattr(socket_feed, "KEEP_ROWS", 0)
    feed._compact(offset=2)
    feed._remember(row(2, "300.0"))  # arrived live after the hello at 205
    marks, _threads = feed._marks_before(200.0)
    assert marks == {"C1": "100.0"}


def test_a_conversation_first_seen_just_before_a_fast_reconnect_is_still_read(
    tmp_path: Path,
) -> None:
    feed = _feed(tmp_path)
    key = "message:C1:100.0"
    feed._remember(
        {
            "update_id": 1,
            "key": key,
            "message": {"key": key, "conversation": "C1", "message_id": "100.0"},
        }
    )
    marks, threads = feed._marks_before(98.0)
    assert marks == {"C1": "98.000000"}
    assert threads == {("C1", "100.0"): "98.000000"}


def test_a_parent_found_by_the_history_sweep_has_its_replies_read(tmp_path: Path) -> None:
    feed = _feed(tmp_path)
    key = "message:C1:100.0"
    feed._remember(
        {
            "update_id": 1,
            "key": key,
            "message": {"key": key, "conversation": "C1", "message_id": "100.0"},
        }
    )
    parent = {
        "type": "message",
        "user": "alice",
        "text": "new root",
        "ts": "150.0",
        "thread_ts": "150.0",
        "reply_count": 1,
    }
    reply = {
        "type": "message",
        "user": "alice",
        "text": "reply",
        "ts": "151.0",
        "thread_ts": "150.0",
    }
    asked: list[str] = []

    def replies(channel: str, ts: str, **kw: Any) -> dict[str, Any]:
        asked.append(ts)
        return {"messages": [parent, reply] if ts == "150.0" else []}

    feed.web = SimpleNamespace(  # type: ignore[assignment]
        conversations_history=lambda **kw: {"messages": [parent]},
        conversations_replies=replies,
    )
    feed.backfill(hello_at=1000.0)
    assert "150.0" in asked
    assert [r["message"]["message_id"] for r in feed._rows] == ["100.0", "150.0", "151.0"]


def test_a_thread_backfill_skips_the_parent_its_mark_already_covers(tmp_path: Path) -> None:
    feed = _feed(tmp_path)
    parent = {"type": "message", "user": "alice", "text": "root", "ts": "100.0"}
    reply = {**parent, "text": "reply", "ts": "105.0", "thread_ts": "100.0"}
    feed._read_pages("replies", "C1", "101.0", lambda cur: {"messages": [parent, reply]})
    assert [r["message"]["message_id"] for r in feed._rows] == ["105.0"]


@pytest.mark.skipif(os.name != "posix", reason="the parent watch is POSIX only")
def test_a_server_whose_host_is_already_gone_exits(monkeypatch: pytest.MonkeyPatch) -> None:
    from kirocrew_channel_slack import owner

    exits: list[int] = []
    monkeypatch.setattr(owner.os, "_exit", lambda code: exits.append(code))
    monkeypatch.setattr(
        owner.threading, "Thread", lambda **kw: type("T", (), {"start": lambda s: None})()
    )
    owner.exit_with_parent(os.getppid() + 1)
    assert exits == [0]
