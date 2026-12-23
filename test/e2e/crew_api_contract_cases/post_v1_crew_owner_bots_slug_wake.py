"""``POST /v1/crew/owner/bots/{slug}/wake``: wake one Bot in its own chat."""

from __future__ import annotations

from e2e.crew_api_contract_spec import APP, OWNER, Case

CASES = [
    Case(
        "a body with a text beside the ref is refused",
        OWNER,
        400,
        "invalid_request",
        path=lambda gateway: {"slug": gateway.owner_bot[0]},
        json={"ref": "msg_1", "text": "do this"},
    ),
    Case(
        "a Bot the owner does not have is not found",
        OWNER,
        404,
        "not_found",
        path={"slug": "no-such-bot"},
        json={"ref": "msg_1"},
    ),
    Case(
        "an app is refused on an Owner route",
        APP,
        403,
        "owner_only",
        path={"slug": "no-such-bot"},
        json={"ref": "msg_1"},
    ),
]
