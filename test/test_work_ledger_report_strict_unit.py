"""A worker's report picks the conductor unit it writes into from a strict listing.

A non-strict slot-index read may return a map another caller has not confirmed yet,
and that map can miss the board's unit. The report writes into the unit it picks,
so it must not pick from that map.
"""

from __future__ import annotations

from typing import Any

import pytest
from off_loop_helpers import off_loop
from test_work_ledger_tools import (  # noqa: F401 - the autouse fixtures ride along
    CONDUCTOR_A,
    WORKER_A,
    _clean_slots,
    _isolated_home,
    _open_route,
    _report,
    two_by_two,
)

from kiro_crew.dashboard.handlers import work_ledger as routes


def _create(unit: str, agent: str, slot: str) -> None:
    from kiro_crew.crew_log import KIND_SESSION, CrewLog

    CrewLog.create(KIND_SESSION, unit, owner="owner", agent=agent, slot=slot)


def _append(unit: str, data: dict[str, Any]) -> bool:
    from kiro_crew.crew_log import KIND_SESSION, CrewLog

    CrewLog.open(KIND_SESSION, unit).append("work/recorded", data, src="gateway")
    return True


def _summaries(unit: str, item_id: str) -> list[Any]:
    from kiro_crew.crew_log import KIND_SESSION, CrewLog, projection

    entries = CrewLog.open(KIND_SESSION, unit).iter_from(1, known=projection.KNOWN_TYPES)
    return [entry.data.get("summary") for entry in entries if entry.data.get("item_id") == item_id]


@pytest.mark.asyncio
async def test_a_report_uses_a_strict_conductor_unit_listing(monkeypatch):
    """An unconfirmed map may miss the board unit; a report must not write from it."""
    from kiro_crew.crew_log import projection_readers, store

    ids = await two_by_two()
    conductor_unit = "unit:strict-conductor"
    worker_unit = "unit:strict-worker"
    off_loop(_create, conductor_unit, "lead", CONDUCTOR_A)
    off_loop(_create, worker_unit, "worker", WORKER_A)
    modes: list[bool] = []

    def by_slot(*, strict: bool = False, omit_disproved: bool = False):
        del omit_disproved
        modes.append(strict)
        confirmed = {CONDUCTOR_A: (conductor_unit,), WORKER_A: (worker_unit,)}
        return confirmed if strict else {WORKER_A: (worker_unit,)}

    def for_slot(slot: str, *, strict: bool = False):
        return by_slot(strict=strict).get(slot, ())

    live = {WORKER_A: worker_unit}

    def resolve(sessions: Any, key: str) -> str:
        del sessions
        return live.get(key, "")

    monkeypatch.setattr(store, "session_units_by_slot", by_slot)
    monkeypatch.setattr(store, "session_units_for_slot", for_slot)
    monkeypatch.setattr(projection_readers, "session_units_for_slot", for_slot)
    monkeypatch.setattr(routes, "unit_for_session_key", resolve)
    monkeypatch.setattr(routes.crew_log_emit, "on_work_recorded", _append)

    status, body = await _report(WORKER_A, {"status": "progress", "summary": "strict"})

    assert status == 200, body
    assert off_loop(_summaries, conductor_unit, ids["item_a"]) == ["strict"]
    assert any(modes)
