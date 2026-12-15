"""``GET /v1/crew/owner/artifacts``: the library as the dashboard lists it."""

from __future__ import annotations

from typing import Any

from e2e.crew_api_contract_spec import APP, OWNER, Case


def _lists_the_owners_artifact(body: Any) -> None:
    assert any(row["name"] == "Contract notes" for row in body["artifacts"]), body


CASES = [
    Case(
        "the owner reads the library",
        OWNER,
        200,
        before=lambda gateway: gateway.artifact(),
        check=_lists_the_owners_artifact,
    ),
    Case("an app is refused on an Owner route", APP, 403, "owner_only"),
]
