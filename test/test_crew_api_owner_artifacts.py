"""``GET /v1/crew/owner/artifacts`` and an artifact's ``/versions`` and ``/comments``.

Each Owner route wraps its ``/api/*`` twin's handler. These tests seed one real artifact
store and one dashboard state, read the twin and the Owner route with the same query,
and hold the two bodies equal, for every filter the dashboard's pages send. They also
pin who is refused: an app credential, and a Shared Crew teammate, whom the dashboard's
own owner gate lets through, and that a refused call reads nothing.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
import test_crew_api_app_credential as kit
import test_crew_api_artifacts as f1
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from chat_test_helpers import _make_state
from test_shared_crew_teammate_owner_access import TEAMMATES, _publish
from token_auth_helpers import clear_nonces  # noqa: F401 -- autouse fixture

from kiro_crew import artifacts as artifacts_mod
from kiro_crew.artifact_store.model import ArtifactComment
from kiro_crew.artifacts import ArtifactStore
from kiro_crew.dashboard import crew_api_owner_artifacts as owner_arts
from kiro_crew.dashboard import route_access
from kiro_crew.dashboard.crew_api_scopes import OWNER, ROUTES
from kiro_crew.dashboard.handlers.artifacts import (
    api_artifact_comments,
    api_artifact_versions,
    api_artifacts_list,
)
from kiro_crew.testing.synthetic_credentials import SAMPLE_SLACK_BOT_TOKEN

audit, clock, store = kit.audit, kit.clock, kit.store

OWNER_ID = "U_HOST_OWNER"
SESSION = "chat-1-1700000000"
#: Every kind a person or an agent can save; the Public routes serve only six.
KINDS = {
    "widget": "<div>w</div>",
    "markdown": "# notes\n\nA plan with a token " + SAMPLE_SLACK_BOT_TOKEN,
    "html": "<p>h</p>",
    "svg": "<svg xmlns='http://www.w3.org/2000/svg'/>",
    "json": '{"a": 1}',
    "text": "plain",
    "webapp": "An app that is not deployed yet",
    "canvas": '{"nodes": [], "edges": []}',
}


@pytest.fixture
def library(tmp_path, monkeypatch) -> dict[str, Any]:
    """One seeded store, made the process default, and the dashboard state beside it."""
    lib = ArtifactStore(tmp_path / "artifacts")
    monkeypatch.setattr(artifacts_mod, "_default_store", lib)
    folder = "fld_one"
    slugs = {}
    for kind, content in KINDS.items():
        slugs[kind] = lib.create(
            name=f"A {kind} one",
            content=content,
            kind=kind,
            tags=["shared", kind],
            session_key=SESSION if kind in ("markdown", "widget") else "",
            source="cron" if kind == "text" else "chat",
        ).slug
    md = slugs["markdown"]
    lib.update(md, content="# notes v2", snapshot=True)
    lib.update(md, content="# notes v3", snapshot=True)
    lib.set_folder(md, folder)
    lib.set_pinned(slugs["widget"], True)
    lib.add_comment(
        md,
        ArtifactComment(
            id="c-root",
            thread_id="c-root",
            author="someone",
            body="Look at this " + SAMPLE_SLACK_BOT_TOKEN,
            anchor_quote="notes",
            anchor_prefix="# ",
            anchor_suffix=" v3",
            anchor_start_offset=2,
            anchor_end_offset=7,
            anchor_version=3,
        ),
    )
    lib.add_comment(
        md,
        ArtifactComment(
            id="c-reply", thread_id="c-root", parent_id="c-root", body="ok", is_agent=True
        ),
    )
    lib.add_comment(
        md, ArtifactComment(id="c-done", thread_id="c-done", body="fixed", status="resolved")
    )
    lib.add_comment(
        md, ArtifactComment(id="c-lost", thread_id="c-lost", body="where", anchor_orphaned=True)
    )
    lib.add_comment(
        md,
        ArtifactComment(
            id="c-app", thread_id="c-app", body="from an app", created_by_grant="grt_x"
        ),
    )
    state = _make_state(tmp_path)
    state.owner_id = OWNER_ID
    return {"store": lib, "state": state, "slugs": slugs, "folder": folder}


def _request(state: Any, path: str, match: dict[str, str] | None = None) -> web.Request:
    app = web.Application()
    app["state"] = state
    request = make_mocked_request("GET", path, app=app, match_info=match or {})
    request["app"] = ""
    request["user"] = OWNER_ID
    return request


async def _body(response: web.StreamResponse) -> tuple[int, Any]:
    assert isinstance(response, web.Response)
    return response.status, json.loads(response.body)


async def _both(
    library: dict[str, Any], twin: Any, owner: Any, path: str, slug: str | None, query: str
) -> tuple[Any, Any]:
    """The twin's body and the Owner route's body for one query, read on one state."""
    suffix = f"?{query}" if query else ""
    state = library["state"]
    api_path = f"/api/artifacts{path.format(slug=slug)}{suffix}"
    v1_path = f"{owner_arts.LIST_PATH}{path.format(slug=slug)}{suffix}"
    s1, legacy = await _body(await twin(_request(state, api_path, {"slug": slug} if slug else {})))
    response = await owner(_request(state, v1_path, {"artifact_id": slug} if slug else {}))
    assert response.headers["X-Request-Id"].startswith("req_")
    assert response.headers["Crew-API-Version"] == "1.0"
    s2, served = await _body(response)
    assert (s1, s2) == (200, 200), (legacy, served)
    return legacy, served


def _library_queries(library: dict[str, Any]) -> list[str]:
    """Every query the dashboard's artifact pages and pickers send to GET /api/artifacts."""
    return [
        "",
        "tag=shared",
        "kind=webapp",
        "kind=canvas",
        "q=markdown",
        "q=notes&content=1",
        "q=notes&content=1&snippet=1",
        "snippet=1",
        "source=cron",
        f"folder={library['folder']}",
        "folder=",
        f"session={SESSION}",
        f"touched_by={SESSION}",
        "chat_folder=no-such-folder",
        "pinned=1",
        "pinned=0",
    ]


# ── the same body as the twin ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_library_is_the_twins_body_for_every_filter_the_pages_send(library) -> None:
    for query in _library_queries(library):
        legacy, served = await _both(
            library, api_artifacts_list, owner_arts.api_owner_artifacts, "", None, query
        )
        assert served == legacy, query
    _, everything = await _both(
        library, api_artifacts_list, owner_arts.api_owner_artifacts, "", None, ""
    )
    # Every kind, the ones the Public routes do not serve included.
    assert {row["kind"] for row in everything["artifacts"]} == set(KINDS)
    md = next(r for r in everything["artifacts"] if r["slug"] == library["slugs"]["markdown"])
    assert (md["folder_id"], md["session_key"]) == (library["folder"], SESSION)


@pytest.mark.asyncio
async def test_the_versions_are_the_twins_body_for_every_kind(library) -> None:
    for kind, slug in library["slugs"].items():
        legacy, served = await _both(
            library,
            api_artifact_versions,
            owner_arts.api_owner_artifact_versions,
            "/{slug}/versions",
            slug,
            "",
        )
        assert served == legacy, kind
    _, md = await _both(
        library,
        api_artifact_versions,
        owner_arts.api_owner_artifact_versions,
        "/{slug}/versions",
        library["slugs"]["markdown"],
        "",
    )
    assert md["versions"] == [1, 2, 3]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query",
    [
        "",
        "include_app_comments=1",
        "exclude_resolved=1",
        "include_app_comments=1&exclude_resolved=1",
    ],
)
async def test_the_comments_are_the_twins_body_for_every_query(library, query) -> None:
    legacy, served = await _both(
        library,
        api_artifact_comments,
        owner_arts.api_owner_artifact_comments,
        "/{slug}/comments",
        library["slugs"]["markdown"],
        query,
    )
    assert served == legacy


@pytest.mark.asyncio
async def test_the_comments_keep_the_twins_redaction_and_fields(library) -> None:
    _, served = await _both(
        library,
        api_artifact_comments,
        owner_arts.api_owner_artifact_comments,
        "/{slug}/comments",
        library["slugs"]["markdown"],
        "include_app_comments=1",
    )
    by_id = {c["id"]: c for c in served["comments"]}
    assert set(by_id) == {"c-root", "c-reply", "c-done", "c-lost", "c-app"}
    assert SAMPLE_SLACK_BOT_TOKEN not in json.dumps(served)
    assert by_id["c-root"]["anchor"]["quote"] == "notes"
    assert by_id["c-lost"]["anchor_orphaned"] is True
    assert by_id["c-app"]["from_app"] is True
    assert by_id["c-reply"]["thread_id"] == "c-root"


# ── errors keep the contract body ────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "owner",
    [owner_arts.api_owner_artifact_versions, owner_arts.api_owner_artifact_comments],
)
async def test_an_id_no_artifact_has_is_404_in_the_contract_body(library, owner) -> None:
    request = _request(library["state"], "/v1/crew/owner/artifacts/nope/x", {"artifact_id": "nope"})
    status, body = await _body(await owner(request))
    assert (status, body["error"]["code"]) == (404, "not_found")
    assert body["error"]["request_id"].startswith("req_")


# ── who is refused ────────────────────────────────────────────────────────────

_ROUTES = [
    (owner_arts.api_owner_artifacts, owner_arts.LIST_PATH, {}),
    (
        owner_arts.api_owner_artifact_versions,
        "/v1/crew/owner/artifacts/x/versions",
        {"artifact_id": "x"},
    ),
    (
        owner_arts.api_owner_artifact_comments,
        "/v1/crew/owner/artifacts/x/comments",
        {"artifact_id": "x"},
    ),
]


@pytest.fixture
def nothing_read(monkeypatch) -> list[str]:
    """Every store read a handler starts; a refused call must start none."""
    reads: list[str] = []

    class _Store:
        def __getattr__(self, name: str) -> Any:
            reads.append(name)
            raise AssertionError(f"a refused call read the store: {name}")

    monkeypatch.setattr(artifacts_mod, "_default_store", _Store())
    return reads


@pytest.mark.asyncio
@pytest.mark.parametrize("who", TEAMMATES)
@pytest.mark.parametrize(("route", "path", "match"), _ROUTES)
async def test_a_shared_crew_teammate_is_refused_and_nothing_is_read(
    tmp_path, monkeypatch, nothing_read, who, route, path, match
) -> None:
    monkeypatch.setenv("KIROCREW_SHARED_CREW_PREVIEW", "1")
    state = _make_state(tmp_path)
    state.owner_id = OWNER_ID
    request = _request(state, path, match)
    _publish(request, who)
    status, body = await _body(await route(request))
    assert (status, body["error"]["code"]) == (403, "owner_only")
    assert nothing_read == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("route", "path", "match"), _ROUTES)
async def test_an_app_credential_is_refused_and_nothing_is_read(
    tmp_path, store, clock, audit, nothing_read, route, path, match
) -> None:
    tokens = kit._grant(store, clock, scope="artifacts:read artifacts:write")
    state = _make_state(tmp_path)
    state.owner_id = OWNER_ID
    request = f1._as_app(_request(state, path, match), store, tokens)
    status, body = await _body(await route(request))
    assert (status, body["error"]["code"]) == (403, "owner_only")
    assert nothing_read == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "path"), [("GET", p) for _r, p, _m in _ROUTES])
async def test_token_auth_refuses_an_app_bearer_before_the_handler(
    store, clock, audit, method, path
) -> None:
    tokens = kit._grant(store, clock, scope="artifacts:read artifacts:write")
    resp, _, ran = await kit._send(
        method=method, path=path, headers=kit._bearer(tokens["access_token"])
    )
    assert (resp.status, ran, kit._error(resp)["code"]) == (403, False, "owner_only")


def test_each_route_is_an_owner_row_with_a_label() -> None:
    for path in (owner_arts.LIST_PATH, owner_arts.VERSIONS_PATH, owner_arts.COMMENTS_PATH):
        assert ROUTES[("GET", path)].api_tier == OWNER
        assert ("GET", path) in route_access.ROUTES
