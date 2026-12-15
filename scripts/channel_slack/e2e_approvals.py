"""End-to-end run of tool-approval cards on the fake Slack.

Not a pytest test: it starts real processes (fake Slack, this server, core's
host, events shim and approval relay). The gateway's approval registry is a
stand-in here (:class:`FakeApprovals`) with real futures and an expiry; the
binding to the dashboard's registry (``approvals_gateway.py``) is covered by
unit tests only.

Run as ``e2e_fake_slack.py`` is run, with ``--out <dir>``; it writes
``<dir>/approvals.json`` and exits non-zero when a check fails.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import signal
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
PKG = HERE.parent.parent / "src"
sys.path.insert(0, str(HERE))

from e2e_fake_slack import StdioMcp, human, server_command, wait_until  # noqa: E402
from fake_slack import FakeSlack, fake_request, serve  # noqa: E402

APPROVE, DENY = "kc_approval_approve", "kc_approval_deny"


def post(base: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
    return dict(fake_request(base, path, body))


def slack_log(base: str) -> dict[str, Any]:
    return dict(fake_request(base, "/log"))


def has_buttons(m: dict[str, Any]) -> bool:
    return any(b.get("type") == "actions" for b in m.get("blocks") or [])


async def main(out: Path) -> int:
    from kiro_crew.channel_host.approvals import ApprovalSource, Pending
    from kiro_crew.channel_host.host import ChannelHost, runtime_file, server_dir
    from kiro_crew.channel_host.settings import BotSpec, ServerSpec

    class FakeApprovals(ApprovalSource):
        """The gateway's registry: a future per prompt, gone when settled or expired."""

        def __init__(self) -> None:
            self.items: dict[str, tuple[Pending, asyncio.Future[bool], float]] = {}
            self.decides: dict[str, int] = {}

        def ask(self, key: str, title: str, args: str, ttl: float = 600) -> asyncio.Future[bool]:
            fut: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
            self.items[key] = (Pending(key, title, "why", args), fut, time.monotonic() + ttl)
            return fut

        def pending(self, session_key: str) -> list[Pending]:
            now = time.monotonic()
            for key, (_p, fut, end) in list(self.items.items()):
                if now >= end and not fut.done():
                    fut.cancel()  # the approval window ran out
                if fut.done():
                    del self.items[key]
            return [p for p, _f, _e in self.items.values()]

        def decide(self, session_key: str, item: Pending, allow: bool) -> bool:
            self.decides[item.key] = self.decides.get(item.key, 0) + 1
            entry = self.items.get(item.key)
            if entry is None or entry[1].done():
                return False
            entry[1].set_result(allow)
            return True

    out.mkdir(parents=True, exist_ok=True)
    home = Path(tempfile.mkdtemp(prefix="slack-v2-approvals-"))
    os.environ["KIROCREW_HOME"] = str(home)
    state_root = home / "channel-host"
    token = "xoxb-FAKE-" + secrets.token_hex(8)
    fake = FakeSlack(token)
    srv = serve(fake)
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    spec = ServerSpec(
        name="slack",
        command=server_command(),
        env={
            "SLACK_API_BASE": base + "/api",
            "SLACK_BOT_TOKEN": token,
            "SLACK_BOT_USER_ID": "UBOT",
            "PYTHONPATH": str(PKG),
        },
        account="bot-main",
        bots=(BotSpec("momo", "dashboard:chat-1-momo", ("alice",), ("alice",)),),
    )
    got: list[str] = []

    async def deliver(server: str, bot: str, session: str, event: dict[str, Any]) -> bool:
        got.append(event["data"]["text"])
        return True

    policy = {"approve_allowed": True}

    async def permitted(server: str) -> bool:
        return policy["approve_allowed"]

    source = FakeApprovals()
    host = ChannelHost([spec], state_root, deliver, lambda env: dict(env), source, permitted)
    task = asyncio.create_task(host.run())
    checks: dict[str, Any] = {}
    checks["server_started"] = await wait_until(
        lambda: runtime_file(state_root, "slack", "momo").exists(), 30
    )
    if not checks["server_started"]:
        print(
            (server_dir(state_root, "slack") / "server.log").read_text(errors="replace"),
            file=sys.stderr,
        )
        task.cancel()
        return 1

    # The bot is spoken to in a thread; its cards go to that thread.
    top = human(base, "C-proj", "alice", "hi <@UBOT>, deploy please")
    await wait_until(lambda: len(got) >= 1, 15)

    def card_for(title: str) -> dict[str, Any] | None:
        for m in slack_log(base)["messages"]:
            if m["user"] == "UBOT" and title in (m["text"] or ""):
                return m
        return None

    async def card(title: str) -> dict[str, Any]:
        await wait_until(lambda: card_for(title) is not None, 15)
        m = card_for(title)
        assert m is not None, f"no card for {title}"
        return m

    def click(m: dict[str, Any], user: str, action: str, stale: bool = False) -> dict[str, Any]:
        """*stale*: pressed on the card as first drawn (a screen not yet redrawn)."""
        r = post(
            base,
            "/click",
            {
                "conversation": m["channel"],
                "message_id": m["ts"],
                "user": user,
                "action_id": action,
                "stale": stale,
            },
        )
        assert r.get("ok"), (r, now(m))
        return r

    def now(m: dict[str, Any]) -> dict[str, Any]:
        """The card *m* as Slack holds it now."""
        for cur in slack_log(base)["messages"]:
            if cur["ts"] == m["ts"] and cur["channel"] == m["channel"]:
                return dict(cur)
        return {}

    def card_text(m: dict[str, Any]) -> str:
        return json.dumps(now(m).get("blocks"))

    results: dict[str, Any] = {}

    # 1. Approve.
    f_a = source.ask("A", "run deploy.sh", "./deploy.sh --prod")
    t0 = time.monotonic()
    m_a = await card("run deploy.sh")
    card_ms = round((time.monotonic() - t0) * 1000)
    t1 = time.monotonic()
    click(m_a, "alice", APPROVE)
    await wait_until(lambda: f_a.done(), 15)
    click_ms = round((time.monotonic() - t1) * 1000)
    await wait_until(lambda: "Approved." in card_text(m_a), 10)
    results["approve"] = {
        "tool_got": f_a.result() if f_a.done() and not f_a.cancelled() else None,
        "card_in_thread": m_a["thread_ts"] == top["ts"],
        "card_had_buttons": has_buttons(m_a),
        "card_after": now(m_a).get("text"),
        "buttons_removed": not has_buttons(now(m_a)),
        "names_clicker": "<@alice>" in card_text(m_a),
        "card_ms": card_ms,
        "click_to_answer_ms": click_ms,
    }
    results["approve"]["pass"] = (
        results["approve"]["tool_got"] is True
        and results["approve"]["card_in_thread"]
        and results["approve"]["card_had_buttons"]
        and results["approve"]["buttons_removed"]
    )

    # 2. Deny.
    f_b = source.ask("B", "rm -rf build", "rm -rf build/")
    m_b = await card("rm -rf build")
    click(m_b, "alice", DENY)
    await wait_until(lambda: f_b.done(), 15)
    await wait_until(lambda: "Denied." in card_text(m_b), 10)
    results["deny"] = {
        "tool_got": f_b.result() if f_b.done() and not f_b.cancelled() else None,
        "card_says_denied": "Denied." in card_text(m_b),
    }
    results["deny"]["pass"] = (
        results["deny"]["tool_got"] is False and results["deny"]["card_says_denied"]
    )

    # 3. Wrong person: nothing answered, the card keeps its buttons, mallory is told.
    f_c = source.ask("C", "curl example", "curl https://example.com")
    m_c = await card("curl example")
    click(m_c, "mallory", APPROVE)
    await wait_until(lambda: any(e["user"] == "mallory" for e in slack_log(base)["ephemeral"]), 10)
    await asyncio.sleep(1.0)
    wrong = {
        "answered": f_c.done(),
        "card_keeps_buttons": has_buttons(now(m_c)),
        "mallory_told": [e["text"] for e in slack_log(base)["ephemeral"] if e["user"] == "mallory"],
        "decide_calls": source.decides.get("C", 0),
    }
    click(m_c, "alice", APPROVE)
    await wait_until(lambda: f_c.done(), 15)
    wrong["owner_answers_after"] = f_c.done() and not f_c.cancelled() and f_c.result() is True
    wrong["pass"] = (
        not wrong["answered"]
        and wrong["card_keeps_buttons"]
        and bool(wrong["mallory_told"])
        and wrong["decide_calls"] == 0
        and wrong["owner_answers_after"]
    )
    results["wrong_person"] = wrong

    # 3b. Policy turns approving from chat off: an approve is refused, a deny still works.
    policy["approve_allowed"] = False
    f_p = source.ask("P", "git push", "git push origin main")
    m_p = await card("git push")
    n_eph = len(slack_log(base)["ephemeral"])
    click(m_p, "alice", APPROVE)
    await wait_until(lambda: len(slack_log(base)["ephemeral"]) > n_eph, 10)
    pol = {"approve_refused": not f_p.done()}
    click(m_p, "alice", DENY)
    await wait_until(lambda: f_p.done(), 15)
    pol["deny_taken"] = f_p.done() and not f_p.cancelled() and f_p.result() is False
    pol["pass"] = pol["approve_refused"] and pol["deny_taken"]
    results["policy_blocks_approve"] = pol
    policy["approve_allowed"] = True

    # 4. Double click: two presses back to back; the first one is the answer, once.
    f_d = source.ask("D", "npm publish", "npm publish")
    m_d = await card("npm publish")
    click(m_d, "alice", APPROVE)
    click(m_d, "alice", DENY)
    await wait_until(lambda: f_d.done(), 15)
    await wait_until(lambda: "later click" in card_text(m_d), 10)
    # And a press on an older card that was answered long ago.
    click(m_a, "alice", DENY, stale=True)
    await wait_until(lambda: "later click" in card_text(m_a), 10)
    results["double_click"] = {
        "tool_got": f_d.result() if f_d.done() and not f_d.cancelled() else None,
        "decide_calls": source.decides.get("D", 0),
        "card_after": now(m_d).get("text"),
        "card_says_later_click": "later click" in card_text(m_d),
        "old_card_A_still_approved": f_a.result() is True
        and "Approved." in card_text(m_a)
        and "later click" in card_text(m_a)
        and source.decides.get("A", 0) == 1,
    }
    dc = results["double_click"]
    dc["pass"] = (
        dc["tool_got"] is True
        and dc["decide_calls"] == 1
        and dc["card_says_later_click"]
        and dc["old_card_A_still_approved"]
    )

    # 5. Click after the approval window ran out.
    f_e = source.ask("E", "terraform apply", "terraform apply", ttl=2.0)
    m_e = await card("terraform apply")
    await wait_until(lambda: "no longer waiting" in card_text(m_e), 15)
    timed_out_card = card_text(m_e)
    click(m_e, "alice", APPROVE, stale=True)
    await wait_until(lambda: "later click" in card_text(m_e), 10)
    results["click_after_timeout"] = {
        "tool_got": "cancelled (timed out)" if f_e.cancelled() else f_e.result(),
        "card_updated_at_timeout": "no longer waiting" in timed_out_card,
        "buttons_removed_at_timeout": not has_buttons(now(m_e)),
        "late_click_noted": "later click" in card_text(m_e),
        "decide_calls": source.decides.get("E", 0),
    }
    to = results["click_after_timeout"]
    to["pass"] = (
        f_e.cancelled()
        and to["card_updated_at_timeout"]
        and to["late_click_noted"]
        and to["decide_calls"] == 0
    )

    # 6. Server killed between the card and the click; the click is made while it is down.
    f_r = source.ask("R", "kubectl rollout", "kubectl rollout restart deploy/web")
    m_r = await card("kubectl rollout")
    proc = host.servers[0].proc
    assert proc is not None
    os.kill(proc.pid, signal.SIGKILL)
    await wait_until(lambda: not host.servers[0].ready.is_set(), 10)
    click(m_r, "alice", APPROVE)
    await wait_until(lambda: f_r.done(), 60)
    await wait_until(lambda: "Approved." in card_text(m_r), 20)
    results["server_restart_between_card_and_click"] = {
        "respawned": host.servers[0].proc is not proc,
        "tool_got": f_r.result() if f_r.done() and not f_r.cancelled() else None,
        "card_updated_by_new_server": "Approved." in card_text(m_r),
        "decide_calls": source.decides.get("R", 0),
    }
    sr = results["server_restart_between_card_and_click"]
    sr["pass"] = (
        sr["respawned"]
        and sr["tool_got"] is True
        and sr["card_updated_by_new_server"]
        and sr["decide_calls"] == 1
    )

    # 7. The model never sees the card tools, and cannot call them.
    facade_env = {
        "PATH": os.environ["PATH"],
        "HOME": os.environ.get("HOME", ""),
        "KIROCREW_HOME": str(home),
        "PYTHONPATH": os.environ.get("PYTHONPATH", ""),
    }
    bot = StdioMcp(
        [
            sys.executable,
            "-m",
            "kiro_crew.channel_host",
            "connect",
            "--server",
            "slack",
            "--bot",
            "momo",
        ],
        facade_env,
    )
    await asyncio.to_thread(
        bot.request,
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "e2e", "version": "1"},
        },
    )
    bot.notify("notifications/initialized")
    listed = await asyncio.to_thread(bot.request, "tools/list", {})
    names = sorted(t["name"] for t in (listed.get("result") or {}).get("tools", []))
    forged = await asyncio.to_thread(
        bot.call,
        "post_approval",
        {"conversation": "C-proj", "request_id": "x", "title": "forged"},
    )
    bot.close()
    results["model_cannot_use_card_tools"] = {
        "bot_tools": names,
        "post_approval_refused": not forged[0],
        "pass": not ({"post_approval", "update_approval", "notify_user"} & set(names))
        and not forged[0]
        and card_for("forged") is None,
    }

    # 8. Clicks never reach the session as messages.
    results["clicks_not_delivered_as_messages"] = {
        "delivered": got,
        "pass": got == ["hi <@UBOT>, deploy please"],
    }

    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    srv.shutdown()
    checks["results"] = results
    checks["passed"] = all(r["pass"] for r in results.values())
    (out / "approvals.json").write_text(json.dumps(checks, indent=2, ensure_ascii=False))
    print(json.dumps(checks, indent=2, ensure_ascii=False))
    return 0 if checks["passed"] else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    sys.exit(asyncio.run(main(Path(ap.parse_args().out))))
