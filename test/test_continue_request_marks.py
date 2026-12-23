"""Which request a Continue reads the Dashboard-card and outside marks from.

The prompt that opened the turn decides, in the window and in the saved rows older
than it. A steer is part of the turn above it.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from chat_test_helpers import _make_state

from kiro_crew import history as history_module
from kiro_crew.dashboard import card_send
from kiro_crew.dashboard import chat_handlers as ch
from kiro_crew.dashboard import outside_text, prompt_above
from kiro_crew.dashboard.card_send import CARD_ORIGIN_META_KEY
from kiro_crew.dashboard.chat_persistence import (
    _rehydrate_slot_from_history,
    _save_slot_to_history,
)
from kiro_crew.dashboard.chat_utils import slot_history_key
from kiro_crew.dashboard.deny_override import OUTSIDE_TEXT_META_KEY

_CARD = {CARD_ORIGIN_META_KEY: True}
_OUTSIDE = {OUTSIDE_TEXT_META_KEY: True}
_STEER = {"steer": True, "steerState": "consumed"}
_RETRACTED = {"steer": True, "steerState": "retracted"}
_LOOP = {"role": "nudge", "content": "go on", "meta": {OUTSIDE_TEXT_META_KEY: False}}
_COMPLETION = "[Subagent completion event]\nAgent `a1` (demo) completed\n\nresult"


def _user(meta: dict | None = None, content: str = "do it") -> dict:
    return {"role": "user", "content": content, "meta": dict(meta or {})}


def _holds_request(rows: list[dict]) -> bool:
    return any(row["role"] == "user" and not row["meta"].get("steer") for row in rows)


@pytest.fixture(autouse=True)
def _no_dispatch(monkeypatch):
    monkeypatch.setattr(ch, "_start_next_queued_turn", AsyncMock(return_value=True))
    monkeypatch.setattr(ch, "sel", lambda: MagicMock())


def _chat(tmp_path, rows: list[dict], *, long_turn: bool):
    """A saved chat of *rows*. With *long_turn* a restore keeps only the turn's end."""
    state = _make_state(tmp_path)
    state.owner_id = ""
    slot = state.get_or_create_slot("chat")
    if long_turn:
        split = next((i for i, row in enumerate(rows) if row["meta"].get("steer")), len(rows))
        tools = [
            {"role": "tool", "content": f"read {i}", "meta": {"done": True}} for i in range(600)
        ]
        rows = [*rows[:split], *tools, *rows[split:]]
    for row in rows:
        slot.append(row["role"], row["content"], "msg", meta=dict(row["meta"]))
    slot.append("assistant", "working on it", "msg msg-a")
    assert _save_slot_to_history(state, slot, force=True)
    del state._slots["chat"]
    slot = _rehydrate_slot_from_history(state, "chat")
    assert _holds_request(slot.messages) is not long_turn
    return state, slot


async def _continued(state, slot) -> tuple[bool, bool]:
    """The (card, outside) marks of the entry the owner's own Continue queues."""
    await ch.continue_slot_turn(
        state, slot, directive_user_origin=True, directive_owner_origin=True
    )
    (entry,) = list(slot._queue)
    card = entry["meta"].get(CARD_ORIGIN_META_KEY) is True
    outside = entry["meta"][OUTSIDE_TEXT_META_KEY]
    # A marked continuation never carries the authority of the person who pressed.
    assert bool(entry.get("_directive_user_origin")) is not card
    assert bool(entry.get("_directive_owner_origin")) is not (card or outside)
    return card, outside


@pytest.mark.asyncio
@pytest.mark.parametrize("long_turn", [False, True], ids=["in_window", "older"])
@pytest.mark.parametrize(
    ("rows", "marks"),
    [
        ([_user(_CARD), _user(_STEER)], (True, False)),
        ([_user(_OUTSIDE), _user(_STEER)], (False, True)),
        ([_user(_CARD | _OUTSIDE), _user(_STEER), _user(_STEER)], (True, True)),
        ([_user(_CARD), _user(_RETRACTED)], (True, False)),
        ([_user(_OUTSIDE), _user(_RETRACTED)], (False, True)),
        ([_user(), _user(_STEER)], (False, False)),
        ([_user(), _user(_STEER | _OUTSIDE), _user(_STEER)], (False, True)),
        ([_user(), _user(_STEER | _CARD), _user(_STEER)], (True, False)),
        ([_user(_CARD), _user(), _user(_STEER)], (False, False)),
        ([_user(_CARD), _user(content=_COMPLETION), _user(_STEER)], (True, False)),
        ([_user(_OUTSIDE), _user(content=_COMPLETION), _user(_STEER)], (False, True)),
    ],
    ids=[
        "card",
        "outside",
        "both_several_steers",
        "card_retracted_steer",
        "outside_retracted_steer",
        "owner",
        "steer_ended_the_mode",
        "steer_with_card_mark",
        "owner_after_card",
        "card_then_completion",
        "outside_then_completion",
    ],
)
async def test_the_prompt_that_opened_the_turn_decides(tmp_path, rows, marks, long_turn):
    state, slot = _chat(tmp_path, rows, long_turn=long_turn)
    assert await _continued(state, slot) == marks


def _unreadable(state, slot, monkeypatch) -> None:
    monkeypatch.setattr(
        state.conversation_log,
        "read_messages_chained_page",
        MagicMock(side_effect=OSError("unreadable")),
    )


def _past_the_row_budget(state, slot, monkeypatch) -> None:
    monkeypatch.setattr(prompt_above, "PROMPT_ABOVE_SCAN_ROWS", 10)


def _archived(state, slot, monkeypatch) -> None:
    log, key = state.conversation_log, slot_history_key(slot)
    monkeypatch.setattr(history_module, "_SESSION_MAX_BYTES", 1)
    monkeypatch.setattr(history_module, "_SESSION_KEEP_LINES", 500)
    with log._lock:
        log._maybe_rotate(log._path(key), key)
    live = log.read_messages_chained(key)
    assert not _holds_request(live), "fixture must rotate"
    slot._disk_older_count = max(0, len(live) - len(slot.messages))


@pytest.mark.asyncio
@pytest.mark.parametrize("out_of_reach", [_unreadable, _past_the_row_budget, _archived])
@pytest.mark.parametrize("crew_opened", [False, True], ids=["a_prompts_turn", "a_loops_turn"])
async def test_a_request_out_of_reach_takes_both_limits(
    tmp_path, monkeypatch, out_of_reach, crew_opened
):
    """Unless the window says the crew's own row opened the turn, and in its chat's mode."""
    steer = _user(_STEER)
    rows = [_user(), steer, _LOOP, steer] if crew_opened else [_user(), steer]
    state, slot = _chat(tmp_path, rows, long_turn=True)
    out_of_reach(state, slot, monkeypatch)
    assert await _continued(state, slot) == (not crew_opened, not crew_opened)


@pytest.mark.asyncio
@pytest.mark.parametrize("long_turn", [False, True], ids=["in_window", "older"])
async def test_an_archive_alone_adds_no_limit(tmp_path, monkeypatch, long_turn):
    """The owner's request is still among the live rows, so it answers for its steer."""
    rows = [_user(content=f"earlier {i}") for i in range(20)]
    state, slot = _chat(tmp_path, [*rows, _user(), _user(_STEER)], long_turn=long_turn)
    log, key = state.conversation_log, slot_history_key(slot)
    total = len(log.read_messages_chained(key))
    monkeypatch.setattr(history_module, "_SESSION_MAX_BYTES", log._path(key).stat().st_size - 1)
    monkeypatch.setattr(history_module, "_SESSION_KEEP_LINES", total - 10)
    with log._lock:
        log._maybe_rotate(log._path(key), key)
    live = len(log.read_messages_chained(key))
    assert live == total - 10, "fixture must rotate"
    slot._disk_older_count = max(0, live - len(slot.messages))
    assert await _continued(state, slot) == (False, False)


@pytest.mark.asyncio
async def test_a_loops_turn_keeps_a_limit_the_older_rows_hold(tmp_path):
    rows = [_user(_CARD), _user(_STEER), _LOOP]
    state, slot = _chat(tmp_path, rows, long_turn=True)
    assert await _continued(state, slot) == (True, False)


@pytest.mark.asyncio
async def test_a_chat_no_prompt_opened_stays_as_it_was(tmp_path):
    """A loop's own chat the owner steered: no request to take a limit from."""
    state = _make_state(tmp_path)
    slot = state.get_or_create_slot("chat")
    for row in (_LOOP, _user(_STEER)):
        slot.append(row["role"], row["content"], "msg", meta=dict(row["meta"]))
    assert _save_slot_to_history(state, slot, force=True)
    assert await _continued(state, slot) == (False, False)


def test_both_marks_of_older_rows_come_from_one_request(tmp_path):
    state, slot = _chat(tmp_path, [_user(_OUTSIDE), _user(_CARD), _user(_STEER)], long_turn=True)
    older = (state.conversation_log, slot_history_key(slot), slot._disk_older_count)
    assert card_send.older_request_is_card(*older) is True
    assert outside_text.older_request_is_outside(*older) is False
