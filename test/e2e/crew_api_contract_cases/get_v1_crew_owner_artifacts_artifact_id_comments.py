"""``GET /v1/crew/owner/artifacts/{artifact_id}/comments``: the comments as the dashboard lists them."""

from __future__ import annotations

from typing import Any

from e2e.crew_api_contract_spec import APP, OWNER, Case


def _a_list(body: Any) -> None:
    assert isinstance(body["comments"], list) and body["remote_sync_error"] is None, body


CASES = [
    Case(
        "the owner reads an artifact's comments",
        OWNER,
        200,
        path=lambda gateway: {"artifact_id": gateway.artifact()},
        query={"include_app_comments": "1"},
        check=_a_list,
    ),
    Case(
        "an id no artifact has is not found",
        OWNER,
        404,
        "not_found",
        path={"artifact_id": "no-such-artifact"},
    ),
    Case(
        "an app is refused on an Owner route",
        APP,
        403,
        "owner_only",
        path={"artifact_id": "no-such-artifact"},
    ),
]
