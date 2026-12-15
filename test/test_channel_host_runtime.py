"""The channel host's runtime: its CLI, MCP client, server process loop, boot wiring,
gateway approvals, delivery lookups and the bot facade's serve step.

Every child process, gateway call and policy gate is a stand-in; the one real
listener is an aiohttp test server on a loopback port the OS picks.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from kiro_crew.channel_host import boot, deliver, host, settings, shim
from kiro_crew.channel_host.mcp_http import ChannelServerError, McpHttpClient
from kiro_crew.config.loader_config import KiroCrewConfig


def _server(**over: Any) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "command": [sys.executable, "-m", "kirocrew_channel_chat"],
        "env": {"CHAT_BOT_TOKEN": "secret://chat-bot"},
        "account": "bot-main",
        "bots": {"momo": {"session": "dashboard:chat-1-a", "allow_senders": ["U1"]}},
    }
    raw.update(over)
    return raw


def _spec() -> settings.ServerSpec:
    spec = settings.parse_server("chat", _server())
    assert spec is not None
    return spec


def _event(cursor: int, conversation: str = "C1") -> dict[str, Any]:
    return {
        "eventId": f"chat:bot-main:{cursor}",
        "name": "message.received",
        "cursor": str(cursor),
        "data": {
            "channel_type": "chat",
            "conversation_id": conversation,
            "thread_id": "",
            "message_id": f"m{cursor}",
            "user_id": "U1",
            "text": f"hello {cursor}",
        },
    }


class TestCli:
    def test_each_command_reaches_its_entry_point(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import kiro_crew.channel_host.__main__ as cli
        from kiro_crew.channel_host import file_gate, posture_gate

        calls: list[tuple[Any, ...]] = []
        monkeypatch.setattr(cli, "connect", lambda s, b: calls.append(("connect", s, b)) or 3)
        monkeypatch.setattr(
            posture_gate, "main", lambda m, serve: calls.append(("posture", m, serve)) or 4
        )
        monkeypatch.setattr(file_gate, "main", lambda s: calls.append(("gate", s)) or 5)
        assert cli.main(["connect", "--server", "chat", "--bot", "momo"]) == 3
        assert cli.main(["posture", "--member", "chat", "--serve"]) == 4
        assert cli.main(["gate-file", "--server", "chat"]) == 5
        assert calls == [("connect", "chat", "momo"), ("posture", "chat", True), ("gate", "chat")]


class TestGatewayApprovals:
    def _live(self, rid: str, key: str, mid: str, origin: str = "native") -> Any:
        return SimpleNamespace(
            target=(origin, key, mid),
            request_id=rid,
            tool="shell",
            reason="needs a shell",
            arguments="ls",
            arguments_length=0,
            future=SimpleNamespace(done=lambda: False),
        )

    def test_only_the_session_s_own_prompts_are_carded(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from kiro_crew.channel_host.approvals_gateway import GatewayApprovals

        live = [
            self._live("r1", "s", "m1"),
            self._live("r2", "other", "m2"),
            self._live("r3", "s", "m3", origin="cron"),
            self._live("r4", "s", "m4"),
        ]
        monkeypatch.setattr(
            "kiro_crew.dashboard.crew_api_approvals.live_approvals", lambda state: live
        )
        monkeypatch.setattr("kiro_crew.dashboard.resource_wakes.slot_key_for", lambda k: k)
        monkeypatch.setattr(
            "kiro_crew.dashboard.deny_override.is_deny_override_card",
            lambda messages, rid: rid == "r4",
        )
        state = SimpleNamespace(_slots={"s": SimpleNamespace(messages=[])})
        got = GatewayApprovals(lambda: state).pending("s")
        assert [p.key for p in got] == ["s\x00r1\x00m1"]
        assert got[0].arguments_length == 2 and got[0].handle is live[0]
        assert GatewayApprovals(lambda: None).pending("s") == []

    def test_a_click_answers_only_the_prompt_its_card_was_drawn_for(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from kiro_crew.channel_host.approvals import Pending
        from kiro_crew.channel_host.approvals_gateway import GatewayApprovals

        answered: list[dict[str, Any]] = []

        def resolve(state: Any, who: Any, slot: Any, rid: str, future: Any, **kw: Any) -> Any:
            answered.append({"rid": rid, **kw})
            return (200, {})

        monkeypatch.setattr("kiro_crew.shared_crew.decisions.resolve_pinned_slot_approval", resolve)
        live = self._live("r1", "s", "m1")
        slot = SimpleNamespace(
            _approval_futures={"r1": live.future}, approval_instance=lambda rid: "m1"
        )
        state = SimpleNamespace(_slots={"s": slot})
        item = Pending(key="k", title="shell", reason="", arguments="ls", handle=live)
        approvals = GatewayApprovals(lambda: state)
        assert approvals.decide("s", item, allow=False)
        assert answered == [{"rid": "r1", "approved": False, "rejected_once": True}]
        slot._approval_futures = {}
        assert not approvals.decide("s", item, allow=True)
        assert not GatewayApprovals(lambda: None).decide("s", item, allow=True)


def _mcp_app(results: list[Any], seen: list[dict[str, Any]], drained: asyncio.Event) -> Any:
    """A Streamable HTTP MCP stand-in: each ``tools/call`` answers the next of *results*
    (a JSON-RPC body, or an HTTP status). Past the last one it answers 500."""

    async def handle(request: web.Request) -> web.StreamResponse:
        body = await request.json()
        seen.append({"headers": request.headers.copy(), "body": body})
        if "id" not in body:
            return web.Response(status=202)
        if body["method"] == "initialize":
            return web.json_response(
                {"jsonrpc": "2.0", "id": body["id"], "result": {"protocolVersion": "x"}},
                headers={"Mcp-Session-Id": "sess-1"},
            )
        if not results:
            drained.set()
            return web.Response(status=500)
        answer = results.pop(0)
        if isinstance(answer, int):
            return web.Response(status=answer)
        return web.json_response({"jsonrpc": "2.0", "id": body["id"], **answer})

    app = web.Application()
    app.router.add_post("/mcp", handle)
    return app


def _text(value: str) -> dict[str, Any]:
    return {"result": {"content": [{"type": "text", "text": value}]}}


class TestMcpHttpClient:
    @pytest.mark.asyncio
    async def test_a_tool_result_is_read_and_every_failure_raises(self) -> None:
        seen: list[dict[str, Any]] = []
        results: list[Any] = [
            {"result": {"structuredContent": {"a": 1}}},
            _text('{"b": 2}'),
            {"result": {"isError": True, "content": [{"text": "boom"}]}},
            _text("not json"),
            _text("[1]"),
            {"error": {"message": "bad request"}},
            503,
        ]
        async with TestServer(_mcp_app(results, seen, asyncio.Event())) as srv:
            async with McpHttpClient(str(srv.make_url("/mcp")), "k") as client:
                assert await client.call_tool("t", {}, 30) == {"a": 1}
                assert await client.call_tool("t", {}, 30) == {"b": 2}
                for why in ("boom", "not JSON", "not an object", "bad request", "HTTP 503"):
                    with pytest.raises(ChannelServerError, match=why):
                        await client.call_tool("t", {}, 30)
        headers = seen[-1]["headers"]
        assert headers["Authorization"] == "Bearer k"
        assert headers["Mcp-Session-Id"] == "sess-1"
        assert headers["MCP-Protocol-Version"]
        assert seen[1]["body"]["method"] == "notifications/initialized"

    @pytest.mark.asyncio
    async def test_a_failed_handshake_raises_and_closes_the_session(self) -> None:
        async def refuse(request: web.Request) -> web.Response:
            return web.Response(status=401)

        app = web.Application()
        app.router.add_post("/mcp", refuse)
        async with TestServer(app) as srv:
            client = McpHttpClient(str(srv.make_url("/mcp")), "k")
            with pytest.raises(ChannelServerError, match="HTTP 401"):
                await client.__aenter__()
            assert client._session is not None and client._session.closed


class TestShimRun:
    @pytest.mark.asyncio
    async def test_it_polls_holds_asks_for_clicks_and_retries_after_a_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(shim, "RETRY_FIRST_SECS", 0)
        seen: list[dict[str, Any]] = []
        drained = asyncio.Event()
        results: list[Any] = [
            {"result": {"structuredContent": {"events": [_event(1)], "cursor": "1"}}},
            {"result": {"structuredContent": {"events": [_event(2)], "cursor": "2"}}},
            {"result": {"structuredContent": {"events": [], "cursor": "1", "hasMore": False}}},
        ]
        took: list[str] = []

        async def take(event: dict[str, Any]) -> bool:
            took.append(event["eventId"])
            return event["cursor"] == "1"

        async with TestServer(_mcp_app(results, seen, drained)) as srv:
            s = shim.EventsShim(
                "chat",
                "momo",
                lambda: str(srv.make_url("/mcp")),
                "k",
                shim.CursorStore(tmp_path / "c.json"),
                take,
                timeout_ms=0,
            )
            task = asyncio.create_task(s.run())
            try:
                await asyncio.wait_for(drained.wait(), 30)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        assert took == ["chat:bot-main:1", "chat:bot-main:2"]
        assert s.cursor == "1"
        calls = [c["body"]["params"] for c in seen if c["body"].get("method") == "tools/call"]
        assert calls[2]["arguments"]["name"] == "approval.response"


class _Proc:
    def __init__(self, returncode: int | None = None) -> None:
        self.returncode = returncode


class TestServerProcess:
    def test_pinned_policy_files_reach_the_gates_as_absolute_paths(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("KIROCREW_SECURITY_POLICY", "pinned/policy.json")
        monkeypatch.delenv("KIROCREW_ADMISSION_POLICY", raising=False)
        monkeypatch.setattr(
            "kiro_crew.agent.policy_cache_only_env", lambda: {"KIROCREW_POLICY_CACHE_ONLY": "1"}
        )
        env = host._gate_env()
        assert env["KIROCREW_SECURITY_POLICY"] == os.path.abspath("pinned/policy.json")
        assert env["KIROCREW_POLICY_CACHE_ONLY"] == "1"
        assert "KIROCREW_ADMISSION_POLICY" not in env

    @pytest.mark.asyncio
    async def test_a_listening_server_is_found_and_an_exited_one_is_not(self) -> None:
        server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            assert await host._wait_listening(port, _Proc(), 30)
        finally:
            server.close()
            await server.wait_closed()

        class ExitsAfterOneTry:
            tries = 0

            @property
            def returncode(self) -> int | None:
                self.tries += 1
                return None if self.tries == 1 else 1

        assert not await host._wait_listening(port, ExitsAfterOneTry(), 30)  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_a_started_server_publishes_one_key_file_per_bot(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        child = _Proc()

        async def spawn(*args: Any, **kwargs: Any) -> Any:
            return child

        async def listening(*args: Any) -> bool:
            return True

        monkeypatch.setattr(host.asyncio, "create_subprocess_exec", spawn)
        monkeypatch.setattr(host, "_wait_listening", listening)
        server = host.ServerProcess(_spec(), tmp_path, lambda env: {})
        assert await asyncio.wait_for(server._start(), 30) is child
        record = json.loads(host.runtime_file(tmp_path, "chat", "momo").read_text())
        assert record["url"] == server.url_now() and record["key"] == server.action_keys["momo"]
        assert record["session"] == "dashboard:chat-1-a" and server.published

    @pytest.mark.asyncio
    async def test_a_server_that_never_listens_is_reaped_and_gives_up_its_port(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        child = _Proc()
        reaped: list[Any] = []

        async def spawn(*args: Any, **kwargs: Any) -> Any:
            return child

        async def deaf(*args: Any) -> bool:
            return False

        async def reap(self: Any, proc: Any) -> None:
            reaped.append(proc)

        monkeypatch.setattr(host.asyncio, "create_subprocess_exec", spawn)
        monkeypatch.setattr(host, "_wait_listening", deaf)
        monkeypatch.setattr(host.ServerProcess, "_reap", reap)
        server = host.ServerProcess(_spec(), tmp_path, lambda env: {})
        with pytest.raises(OSError, match="did not start"):
            await asyncio.wait_for(server._start(), 30)
        assert reaped == [child] and server.port == 0

    @pytest.mark.asyncio
    async def test_reap_stops_only_a_running_child(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stopped: list[Any] = []

        async def terminate_and_reap(proc: Any, grace: float) -> None:
            stopped.append(proc)

        monkeypatch.setattr("kiro_crew.platform_compat.terminate_and_reap", terminate_and_reap)
        server = host.ServerProcess(_spec(), tmp_path, lambda env: {})
        running, gone = _Proc(), _Proc(0)
        await server._reap(running)  # type: ignore[arg-type]
        await server._reap(gone)  # type: ignore[arg-type]
        assert stopped == [running]

    @pytest.mark.asyncio
    async def test_an_unreachable_server_is_told_nothing_and_the_host_goes_on(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Down:
            def __init__(self, url: str, key: str) -> None:
                pass

            async def __aenter__(self) -> Any:
                raise ChannelServerError("ClientConnectorError")

            async def __aexit__(self, *exc: Any) -> None:
                return None

        monkeypatch.setattr(host, "McpHttpClient", Down)
        await host.ServerProcess(_spec(), tmp_path, lambda env: {})._push_posting()

    @pytest.mark.asyncio
    async def test_a_server_whose_app_is_denied_while_it_runs_is_stopped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(host, "POLICY_RECHECK_SECS", 0)

        async def no_posting(self: Any) -> None:
            return None

        async def reap(self: Any, proc: Any) -> None:
            proc.returncode = -15

        async def denied(member: str) -> bool:
            return False

        class Running(_Proc):
            async def wait(self) -> int:
                await asyncio.Event().wait()
                return 0

        monkeypatch.setattr(host.ServerProcess, "_push_posting", no_posting)
        monkeypatch.setattr(host.ServerProcess, "_reap", reap)
        server = host.ServerProcess(_spec(), tmp_path, lambda env: {}, denied)
        code = await asyncio.wait_for(server._wait_or_denied(Running()), 30)  # type: ignore[arg-type]
        assert code == -15

    @pytest.mark.asyncio
    async def test_run_waits_out_a_deny_retries_a_failed_start_and_cleans_up(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(host, "POLICY_RECHECK_SECS", 0)
        monkeypatch.setattr(host, "RESPAWN_FIRST_SECS", 0)
        answers = [False]
        starts: list[str] = []
        child = _Proc(0)
        parked = asyncio.Event()
        reaped: list[Any] = []

        async def permitted(member: str) -> bool:
            return answers.pop(0) if answers else True

        async def start(self: Any) -> Any:
            starts.append("start")
            if len(starts) == 1:
                raise OSError("port taken")
            return child

        async def wait_or_denied(self: Any, proc: Any) -> int:
            if len(starts) == 2:
                return 0
            parked.set()
            await asyncio.Event().wait()
            return 0

        async def reap(self: Any, proc: Any) -> None:
            reaped.append(proc)

        monkeypatch.setattr(host.ServerProcess, "_start", start)
        monkeypatch.setattr(host.ServerProcess, "_wait_or_denied", wait_or_denied)
        monkeypatch.setattr(host.ServerProcess, "_reap", reap)
        server = host.ServerProcess(_spec(), tmp_path, lambda env: {}, permitted)
        key_file = host.runtime_file(tmp_path, "chat", "momo")
        key_file.parent.mkdir(parents=True)
        key_file.write_text("{}")
        task = asyncio.create_task(server.run())
        try:
            await asyncio.wait_for(parked.wait(), 30)
            assert server.ready.is_set()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert starts == ["start", "start", "start"]
        assert not server.ready.is_set() and not key_file.exists() and reaped == [child]


class TestHost:
    @pytest.mark.asyncio
    async def test_a_click_is_asked_of_the_app_then_of_its_conversation(self) -> None:
        async def yes(member: str) -> bool:
            return True

        async def no(member: str) -> bool:
            return False

        async def only_c1(member: str, conversation: str) -> bool:
            return conversation == "C1"

        assert await host._ask_as(yes, "chat")("C9")
        assert not await host._ask_as(no, "chat", only_c1)("C1")
        assert await host._ask_as(yes, "chat", only_c1)("C1")
        assert not await host._ask_as(yes, "chat", only_c1)("C9")

    @pytest.mark.asyncio
    async def test_each_kind_of_event_is_taken_the_way_it_must_be(self, tmp_path: Path) -> None:
        from kiro_crew.channel_host.approvals import EVENT_NAME as APPROVAL_EVENT

        outcomes: list[Any] = []
        heard: list[Any] = []

        async def deliver_cb(*args: Any) -> Any:
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        h = host.ChannelHost([_spec()], tmp_path, deliver_cb, lambda env: {})
        server = h.servers[0]
        take = h._shim(server, "momo", "dashboard:s").deliver
        assert not await take(_event(1))  # the server is not up yet
        server.ready.set()
        click = {"name": APPROVAL_EVENT, "data": {}}
        assert await take(click)  # no card was drawn for this bot

        clicks: list[Any] = []

        async def on_click(event: dict[str, Any]) -> str:
            clicks.append(event)
            if len(clicks) == 1:
                raise RuntimeError("relay broke")
            return "approved"

        h.relays[("chat", "momo")] = SimpleNamespace(  # type: ignore[assignment]
            on_click=on_click, heard=heard.append
        )
        take = h._shim(server, "momo", "dashboard:s").deliver
        assert await take(click) and await take(click)
        outcomes.extend([RuntimeError("gateway busy"), True])
        assert not await take(_event(2))
        assert await take(_event(3))
        assert [e["cursor"] for e in heard] == ["3"]

    @pytest.mark.asyncio
    async def test_run_starts_each_server_its_shims_and_its_approval_relays(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ran: list[str] = []

        async def server_run(self: Any) -> None:
            ran.append("server")

        async def shim_run(self: Any) -> None:
            ran.append("shim")

        async def relay_run() -> None:
            ran.append("relay")

        async def deliver_cb(*args: Any) -> bool:
            return True

        monkeypatch.setattr(host.ServerProcess, "run", server_run)
        monkeypatch.setattr(host.EventsShim, "run", shim_run)
        h = host.ChannelHost([_spec()], tmp_path / "state", deliver_cb, lambda env: {})
        h.servers[0].ready.set()
        h.relays[("chat", "momo")] = SimpleNamespace(run=relay_run)  # type: ignore[assignment]
        await asyncio.wait_for(h.run(), 30)
        assert sorted(ran) == ["relay", "server", "shim"]
        assert (tmp_path / "state").is_dir()


class TestBootWiring:
    def _orch(self) -> Any:
        cfg = KiroCrewConfig()
        cfg.dashboard.feature_previews = {boot.PREVIEW_NAME: True}
        cfg.channel_servers.servers = {"chat": _server()}
        return SimpleNamespace(_cfg=cfg, _channel_host_task=None, dashboard_state=None)

    @pytest.mark.asyncio
    async def test_the_host_gets_gates_that_ask_the_policy_each_time(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: dict[str, Any] = {}
        release = asyncio.Event()

        class FakeHost:
            def __init__(self, *args: Any) -> None:
                captured["args"] = args

            async def run(self) -> None:
                await release.wait()

        delivered: list[tuple[str, str]] = []
        stopped: list[str] = []

        async def deliver_to_session(get_state: Any, session_key: str, text: str) -> bool:
            delivered.append((session_key, text))
            return True

        async def stop_session(get_state: Any, session_key: str) -> None:
            stopped.append(session_key)

        monkeypatch.setattr("kiro_crew.channel_host.host.ChannelHost", FakeHost)
        monkeypatch.setattr("kiro_crew.config.paths.data_home", lambda: tmp_path)
        monkeypatch.setattr(
            "kiro_crew.mcp_gateway.secret_uri.resolve_secret_uris",
            lambda env, home, subject: ({**env, "resolved": "1"}, []),
        )
        monkeypatch.setattr(
            "kiro_crew.channel_host.posture_gate.conversation_permitted",
            lambda member, conversation: conversation != "Cbad",
        )
        monkeypatch.setattr(deliver, "deliver_to_session", deliver_to_session)
        monkeypatch.setattr(deliver, "stop_session", stop_session)
        monkeypatch.setattr(
            "kiro_crew.mcp_core_parts.governance._vet_messaging_governance", lambda s, k: None
        )
        monkeypatch.setattr(
            "kiro_crew.mcp_core_parts.governance._vet_channel_governance", lambda s, m, k: "no"
        )
        allow = {"chat": True}
        orch = self._orch()
        await boot.start_channel_host(orch, lambda member: allow[member])
        task = orch._channel_host_task
        assert task is not None
        await boot.start_channel_host(orch, lambda member: allow[member])
        assert orch._channel_host_task is task  # already running: not started twice

        specs, root, deliver_cb, resolve_env, _approvals = captured["args"][:5]
        permitted_now, bot_permitted, stop_cb, conversation_ok = captured["args"][5:]
        assert [s.name for s in specs] == ["chat"] and root == tmp_path / boot.STATE_DIRNAME
        assert resolve_env({"A": "b"}) == {"A": "b", "resolved": "1"}
        assert await deliver_cb("chat", "momo", "dashboard:s", _event(1)) is True
        assert await deliver_cb("chat", "momo", "dashboard:s", _event(2, "Cbad")) == host.DROPPED
        await stop_cb("chat", "dashboard:s", "C1")
        await stop_cb("chat", "dashboard:s", "Cbad")
        assert await conversation_ok("chat", "C1") and await permitted_now("chat")
        assert not await bot_permitted("dashboard:s", "chat")
        allow["chat"] = False
        assert await deliver_cb("chat", "momo", "dashboard:s", _event(3)) is False
        await stop_cb("chat", "dashboard:s", "C1")
        assert [k for k, _ in delivered] == ["dashboard:s"] and stopped == ["dashboard:s"]
        release.set()
        await asyncio.wait_for(task, 30)

    @pytest.mark.asyncio
    async def test_a_host_that_fails_is_logged_and_a_running_one_is_stopped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runs: list[str] = []
        parked = asyncio.Event()

        class FakeHost:
            def __init__(self, *args: Any) -> None:
                pass

            async def run(self) -> None:
                runs.append("run")
                if len(runs) == 1:
                    raise RuntimeError("host broke")
                parked.set()
                await asyncio.Event().wait()

        monkeypatch.setattr("kiro_crew.channel_host.host.ChannelHost", FakeHost)
        monkeypatch.setattr("kiro_crew.config.paths.data_home", lambda: tmp_path)
        orch = self._orch()
        await boot.start_channel_host(orch, lambda member: True)
        await asyncio.wait_for(orch._channel_host_task, 30)  # the failure is not raised
        await boot.start_channel_host(orch, lambda member: True)
        running = orch._channel_host_task
        await asyncio.wait_for(parked.wait(), 30)
        await asyncio.wait_for(boot.stop_channel_host(orch), 30)
        assert running.cancelled() and runs == ["run", "run"]


class TestDeliverLookups:
    @pytest.mark.asyncio
    async def test_a_session_is_found_reopened_or_left_closed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reopened = SimpleNamespace(name="reopened")
        loaded: list[Any] = []

        async def rehydrate(state: Any, key: str) -> Any:
            return reopened

        async def load_window(slot: Any) -> None:
            loaded.append(slot)

        closed = {"gone"}
        monkeypatch.setattr("kiro_crew.dashboard.resource_wakes.slot_key_for", lambda k: k)
        monkeypatch.setattr(
            "kiro_crew.dashboard.channel_slots.slot_closed_since",
            lambda state, key, since: key in closed,
        )
        monkeypatch.setattr(
            "kiro_crew.dashboard.chat_persistence.rehydrate_slot_from_history_async", rehydrate
        )
        monkeypatch.setattr("kiro_crew.dashboard.state.load_window_off_loop", load_window)
        pending = SimpleNamespace(window_pending=True)
        live = SimpleNamespace(window_pending=False)
        slots = {"pending": pending, "live": live}
        state = SimpleNamespace(get_slot=slots.get)
        assert await deliver._resolve_slot(state, "gone") is None  # type: ignore[arg-type]
        assert await deliver._resolve_slot(state, "new") is reopened  # type: ignore[arg-type]
        assert await deliver._resolve_slot(state, "pending") is pending  # type: ignore[arg-type]
        assert await deliver._resolve_slot(state, "live") is live  # type: ignore[arg-type]
        assert loaded == [pending]

    @pytest.mark.asyncio
    async def test_stop_cancels_only_a_running_turn(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stopped: list[tuple[Any, dict[str, Any]]] = []

        async def stop_slot_turn(state: Any, slot: Any, **kw: Any) -> None:
            stopped.append((slot, kw))

        slots = {"busy": SimpleNamespace(running=True), "idle": SimpleNamespace(running=False)}

        async def resolve(state: Any, key: str) -> Any:
            return slots.get(key)

        monkeypatch.setattr("kiro_crew.dashboard.chat_handlers.stop_slot_turn", stop_slot_turn)
        monkeypatch.setattr(deliver, "_resolve_slot", resolve)
        state = SimpleNamespace()
        await deliver.stop_session(lambda: None, "busy")
        await deliver.stop_session(lambda: state, "idle")
        await deliver.stop_session(lambda: state, "missing")
        await deliver.stop_session(lambda: state, "busy")
        assert stopped == [(slots["busy"], {"source": "channel_server", "escalate": False})]

    @pytest.mark.asyncio
    async def test_a_close_that_begins_during_a_failed_save_ends_the_retry(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from kiro_crew.dashboard import session_deliver

        async def started(*args: Any, **kw: Any) -> str:
            return session_deliver.DELIVERED_TURN

        slot = SimpleNamespace(running=False, is_closing=False, key="dashboard:s")

        def flush(target: Any) -> bool:
            target.is_closing = True
            return False

        async def resolve(state: Any, key: str) -> Any:
            return slot

        monkeypatch.setattr(session_deliver, "deliver", started)
        monkeypatch.setattr(deliver, "_resolve_slot", resolve)
        state = SimpleNamespace(is_yolo_active=lambda: False, flush_slot_now=flush)
        assert await deliver.deliver_to_session(lambda: state, "dashboard:s", "hi")


class TestUntrustedPeerTurn:
    @pytest.mark.asyncio
    async def test_an_untrusted_peer_text_runs_and_queues_as_a_card_turn(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from kiro_crew.dashboard import session_deliver
        from kiro_crew.dashboard.card_send import CARD_ORIGIN_META_KEY

        runs: list[dict[str, Any]] = []
        metas: list[dict[str, Any]] = []

        async def run_chat(state: Any, slot: Any, prompt: str, **kw: Any) -> None:
            runs.append(kw)

        class Slot:
            _queue: list[Any] = []
            running = False

            def enqueue_or_run_prompt(self, text: str, run: Any, state: Any, **kw: Any) -> bool:
                metas.append(kw["extra_meta"])
                self.started = asyncio.ensure_future(run(state, self, text))
                return True

        monkeypatch.setattr("kiro_crew.dashboard.chat_runner._run_chat", run_chat)
        slot = Slot()
        outcome = await session_deliver.deliver(
            SimpleNamespace(), slot, "hi", session_deliver.peer(steer=False, untrusted=True)  # type: ignore[arg-type]
        )
        await asyncio.wait_for(slot.started, 30)
        assert outcome == session_deliver.DELIVERED_TURN
        assert runs == [{"_sound_automation": True, "_card_origin": True}]
        assert metas[0][CARD_ORIGIN_META_KEY] is True


class TestConnectServe:
    def test_a_valid_key_file_serves_the_bot_s_tools_under_its_own_gates(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from kiro_crew.channel_host import connect

        built: dict[str, Any] = {}

        class FakeBridge:
            def __init__(self, url: str, headers: dict[str, str], **kw: Any) -> None:
                built.update(url=url, headers=headers, **kw)

            def serve(self, stdin: Any) -> int:
                return 0

        asked: list[tuple[str, ...]] = []
        monkeypatch.setattr("kiro_crew.config.paths.config_dir", lambda: tmp_path)
        monkeypatch.setattr("kiro_crew.channel_host.facade_bridge.ChannelBridge", FakeBridge)
        monkeypatch.setattr("kiro_crew.platform.boot_platform", lambda cfg: None)
        monkeypatch.setattr("kiro_crew.config.KiroCrewConfig.load", lambda *a, **k: None)
        monkeypatch.setattr(
            "kiro_crew.mcp_core_parts.governance._vet_messaging_governance",
            lambda s, k: asked.append(("messaging", s)) or None,
        )
        monkeypatch.setattr(
            "kiro_crew.mcp_core_parts.governance._vet_channel_governance",
            lambda s, m, k: asked.append(("channel", s, m)) or None,
        )
        key_file = host.runtime_file(tmp_path / boot.STATE_DIRNAME, "chat", "momo")
        key_file.parent.mkdir(parents=True)
        key_file.write_text(
            json.dumps(
                {
                    "url": "http://127.0.0.1:4100/mcp",
                    "key": "k",
                    "channel_type": "chat",
                    "session": "dashboard:s",
                }
            )
        )
        assert connect.connect("chat", "momo") == 0
        assert built["headers"] == {"Authorization": "Bearer k"}
        assert built["server"] == "channel-chat" and built["permitted"]()
        assert asked == [("messaging", "dashboard:s"), ("channel", "dashboard:s", "chat")]


class TestFileGateRequests:
    @pytest.mark.parametrize("request_body", [b"not json", b"[1]"])
    def test_a_request_that_is_not_an_object_is_refused(self, request_body: bytes) -> None:
        from kiro_crew.channel_host import file_gate

        out = io.BytesIO()
        assert file_gate.run("chat", io.BytesIO(request_body), out) == 0
        assert json.loads(out.getvalue().partition(b"\n")[0])["code"] == "bad_request"

    def test_main_boots_the_platform_before_it_answers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from kiro_crew.channel_host import file_gate

        order: list[str] = []
        monkeypatch.setattr("kiro_crew.config.KiroCrewConfig.load", lambda *a, **k: None)
        monkeypatch.setattr("kiro_crew.platform.boot_platform", lambda cfg: order.append("boot"))
        monkeypatch.setattr(
            file_gate, "run", lambda server, stdin, stdout: order.append(server) or 0
        )
        assert file_gate.main("chat") == 0
        assert order == ["boot", "chat"]
