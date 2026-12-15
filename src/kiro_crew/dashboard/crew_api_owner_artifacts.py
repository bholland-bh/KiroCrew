"""The Owner reads of the artifact library: ``GET /v1/crew/owner/artifacts``,
``GET /v1/crew/owner/artifacts/{artifact_id}/versions`` and
``GET /v1/crew/owner/artifacts/{artifact_id}/comments``.

Each wraps the dashboard's own read the way ``GET /v1/crew/owner/bots`` wraps
``GET /api/members``: the route serves the SAME handler as its ``/api/*`` twin, with the
request's own query string, so a success body is the twin's body byte for byte. That
holds every kind, the origin session, the folder and pin fields and every filter the
dashboard sends, which the Public ``/v1/crew/artifacts`` routes do not serve. The
twins are ``GET /api/artifacts``, ``GET /api/artifacts/{slug}/versions`` and
``GET /api/artifacts/{slug}/comments``; the path's ``artifact_id`` is handed to the
twin as its ``slug``.

The comments read keeps its twin's side effect: for an artifact published to a provider
that serves comments, it fetches the provider's comments and merges them into the local
copy before it lists them, as ``/api`` does.

Who may call: the machine owner alone. :func:`owner_route` refuses an app credential
``403 owner_only``, and each route then asks :func:`_host_owner_refusal`, so a Shared
Crew teammate, whom the dashboard's owner gate lets through, is ``403 owner_only`` too.
Nothing here is wider than what the owner's dashboard already reads from the twin.
"""

from __future__ import annotations

import functools
from typing import Final

from aiohttp import web

from kiro_crew.dashboard.crew_api_grant_requests import _host_owner_refusal
from kiro_crew.dashboard.crew_api_owner import Handler, owner_route
from kiro_crew.dashboard.handlers.artifacts import (
    api_artifact_comments,
    api_artifact_versions,
    api_artifacts_list,
)

LIST_PATH: Final = "/v1/crew/owner/artifacts"
VERSIONS_PATH: Final = "/v1/crew/owner/artifacts/{artifact_id}/versions"
COMMENTS_PATH: Final = "/v1/crew/owner/artifacts/{artifact_id}/comments"

LIST_OPERATION: Final = "crew_api.owner_artifacts.list"
VERSIONS_OPERATION: Final = "crew_api.owner_artifacts.versions.list"
COMMENTS_OPERATION: Final = "crew_api.owner_artifacts.comments.list"


def _host_owner_twin(handler: Handler, operation: str) -> Handler:
    """*handler*, served to the machine owner alone, with ``artifact_id`` as its ``slug``."""

    @functools.wraps(handler)
    async def _served(request: web.Request) -> web.StreamResponse:
        if (denied := await _host_owner_refusal(request, operation)) is not None:
            return denied
        if "artifact_id" in request.match_info:
            request.match_info["slug"] = request.match_info["artifact_id"]
        return await handler(request)

    return _served


def _route(handler: Handler, operation: str) -> Handler:
    return owner_route(_host_owner_twin(handler, operation), operation)


api_owner_artifacts = _route(api_artifacts_list, LIST_OPERATION)
api_owner_artifact_versions = _route(api_artifact_versions, VERSIONS_OPERATION)
api_owner_artifact_comments = _route(api_artifact_comments, COMMENTS_OPERATION)
