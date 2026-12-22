"""A ``POST /v1/responses`` turn with ``crew.max_credits`` is sent once: no recovery resends it.

Each case is one thing the chat runner recovers from on its own. With no cap the second
prompt goes out as it always has. With one, the first failure ends the turn: no retry is
announced, waited for or queued, and the answer carries the error and what was billed.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from test_crew_api_response_usage import (  # noqa: F401 -- fixture
    TRANSIENT,
    _completes,
    _Stats,
    engine,
)
from test_crew_api_responses import ASK, _ask, _hermetic_home, client  # noqa: F401 -- fixtures
from test_crew_api_turn_credit_cap import _hook_asks

from kiro_crew.acp.client import (
    AcpAuthRequired,
    AcpError,
    AcpProcessDied,
    AcpPromptBusy,
)
from kiro_crew.acp.session_handle_runtime_contract import AcpRequestTimeout
from kiro_crew.acp.transport_errors import AcpConversationBindingMismatch
from kiro_crew.acp.types import (
    STOP_REASON_COMPACTION_FAILED,
    STOP_REASON_END_TURN,
    STOP_REASON_REFUSAL,
    STOP_REASON_STALE_RECOVER,
    STOP_REASON_TOOL_STALL,
    TurnUsage,
)
from kiro_crew.agent_sdk.backends import ACP_BACKEND_KAS
from kiro_crew.config import KiroCrewConfig
from kiro_crew.dashboard import chat_runner
from kiro_crew.dashboard import crew_api_responses as responses
from kiro_crew.dashboard import turn_credit_cap
from kiro_crew.dashboard.chat_utils import HOST_DECLINE_CAUSE_META_KEY, TRANSIENT_RETRY_KIND
from kiro_crew.dashboard.gateway_notice import GATEWAY_NOTICE_META_KEY
from kiro_crew.dashboard.state import _ChatSlot
from kiro_crew.llm_helpers import TRANSIENT_RETRIES, PromptBusyExhaustedError
from kiro_crew.providers.base import (
    EVENT_COMPACTION_STATUS,
    EVENT_COMPLETE,
    EVENT_TEXT_CHUNK,
    EVENT_TOOL_CALL,
    LLMEvent,
)
from kiro_crew.recovery.ladder import InfraError

ONE = TurnUsage(credits=1.0)
CAPPED = {**ASK, "crew": {"max_credits": 100}}


@pytest.fixture(autouse=True)
def backend(_floor_monkeypatch):
    configured = AsyncMock(return_value=ACP_BACKEND_KAS)
    _floor_monkeypatch.setattr(responses, "_configured_backend_for_slot", configured)


def _slot_of(client: Any) -> Any:  # noqa: F811
    (slot,) = [s for key, s in client.state._slots.items() if key.startswith("resp-")]
    return slot


def _error(**facts: Any) -> AcpError:
    exc = AcpError("Prompt error: refused", transient=facts.pop("transient", False))
    for name, value in facts.items():
        setattr(exc, name, value)
    return exc


def _text(text: str) -> LLMEvent:
    return LLMEvent(kind=EVENT_TEXT_CHUNK, text=text)


def _end(reason: str = STOP_REASON_END_TURN, **facts: Any) -> LLMEvent:
    return LLMEvent(kind=EVENT_COMPLETE, stop_reason=reason, usage=ONE, **facts)


@dataclass(frozen=True)
class Recovery:
    """What the first prompt yields, then raises, and how a capped turn's answer ends."""

    name: str
    events: tuple[LLMEvent, ...] = ()
    raises: Callable[[], BaseException] | None = None
    status: str = "failed"
    #: Set on the slot, and on the engine, as the prompt runs.
    on_slot: tuple[tuple[str, Any], ...] = ()
    on_engine: tuple[tuple[str, Any], ...] = ()
    #: The conversation is still discarded, so the next message starts a fresh one.
    discards: bool = False


RECOVERIES = [
    Recovery("transient before a token", raises=lambda: AcpError(TRANSIENT)),
    Recovery(
        "fallback model",
        raises=lambda: AcpError(TRANSIENT),
        on_slot=(("_transient_5xx_retries", TRANSIENT_RETRIES),),
    ),
    Recovery("request timeout", raises=lambda: AcpRequestTimeout("session/new timed out")),
    Recovery("transient after output", (_text("Half. "),), lambda: AcpError(TRANSIENT)),
    Recovery(
        "fallback model after output",
        (_text("Half. "),),
        lambda: _error(transient=True, model_unavailable=True),
        on_slot=(("_posttoken_retry_used", True),),
    ),
    Recovery(
        "model access",
        raises=lambda: _error(rejected_model="m1", advertised=["m2"], unentitled=True),
    ),
    Recovery("process died", raises=lambda: AcpProcessDied("ACP process exited (code=1)")),
    Recovery("pipe death", raises=lambda: AcpError("ACP process exited (code=1)")),
    Recovery("prompt busy", raises=lambda: AcpPromptBusy("still working")),
    Recovery("prompt busy exhausted", raises=lambda: PromptBusyExhaustedError("busy")),
    Recovery("session not found", raises=lambda: AcpError("Session not found")),
    Recovery(
        "thinking binding",
        raises=lambda: AcpConversationBindingMismatch("Prompt error: bound elsewhere"),
        discards=True,
    ),
    Recovery(
        "image history",
        raises=lambda: _error(image_format_unsupported=True),
        discards=True,
    ),
    Recovery("stalled turn", (_end(STOP_REASON_STALE_RECOVER),)),
    Recovery("stalled tool", (_end(STOP_REASON_TOOL_STALL),)),
    Recovery(
        "compaction failed",
        (_end(STOP_REASON_COMPACTION_FAILED),),
        on_engine=(("last_compaction_transient", True),),
    ),
    Recovery("error stop reason", (_end("error: process exited"),)),
    Recovery("empty reply", (_end(),)),
    Recovery("empty reply again", (_end(),), on_slot=(("_empty_response_retries", 1),)),
    Recovery(
        "compacted and stopped",
        (
            LLMEvent(kind=EVENT_COMPACTION_STATUS, text="started"),
            LLMEvent(kind=EVENT_COMPACTION_STATUS, text="completed"),
            _end(),
        ),
    ),
    Recovery(
        "budget banner",
        (
            _text("Three issues."),
            LLMEvent(kind=EVENT_TOOL_CALL, title="read_file", tool_kind="read", tool_call_id="t1"),
            _text("You have 8154 weighted tokens left"),
            _end(),
        ),
        status="completed",
    ),
    Recovery("refusal", (_text("I can't help."), _end(STOP_REASON_REFUSAL))),
    Recovery(
        "gateway capacity",
        (_text("The tool was busy."), _end()),
        status="completed",
        on_engine=(("last_infra_error", InfraError("capacity", 1.0)),),
    ),
    Recovery("promise only", (_text("I'll do that now."), _end()), status="completed"),
]


@pytest.fixture
def seams(client, engine, monkeypatch):  # noqa: F811
    """What a recovery does before the resend: waits, rewinds, swaps and queue entries."""
    did = SimpleNamespace(
        waited=AsyncMock(),
        rewound=AsyncMock(),
        swapped=AsyncMock(return_value="m2"),
        queued=[],
        slot=None,
    )
    insert = _ChatSlot.queue_insert

    def _insert(slot: Any, index: int, content: str, **kwargs: Any) -> Any:
        did.queued.append(content)
        did.slot = slot
        return insert(slot, index, content, **kwargs)

    monkeypatch.setattr(_ChatSlot, "queue_insert", _insert)
    monkeypatch.setattr(chat_runner, "_recovery_delay", did.waited)
    monkeypatch.setattr(chat_runner, "_discard_unanswered_attempt", did.rewound)
    monkeypatch.setattr(chat_runner, "_fallback_swap_for_turn", did.swapped)
    monkeypatch.setattr(chat_runner, "_agent_fallback_chain", lambda: ("m2",))
    monkeypatch.setattr(chat_runner, "_resolve_refusal_fallback_target", lambda *_a: "m2")
    monkeypatch.setattr(chat_runner, "_refusal_fallback_swap", did.swapped)
    monkeypatch.setattr(chat_runner, "transient_retry_delay", lambda *_a: 0.0)
    engine.set_model = AsyncMock()
    engine.last_infra_error = engine.last_compaction_transient = None
    client.state.sessions.discard_conversation = AsyncMock()
    client.state.sessions.consume_first_turn_history_owed = MagicMock()
    return did


def _plays(client: Any, engine: Any, seams: Any, case: Recovery) -> Any:  # noqa: F811
    async def play():
        slot = seams.slot = _slot_of(client)
        for name, value in case.on_slot:
            setattr(slot, name, value)
        for name, value in case.on_engine:
            setattr(engine, name, value)
        engine.last_prompt_stats = _Stats(ONE)
        for event in case.events:
            yield event
        if case.raises is not None:
            raise case.raises()

    async def answers():
        engine.last_infra_error = engine.last_compaction_transient = None
        async for event in _completes(engine, ONE)():
            yield event

    return [play, answers]


def _notices(slot: Any) -> list[str]:
    """The rows that say the turn is being tried again."""
    rows = [m for m in slot.messages if m.get("role") in ("error", "notice")]
    return [
        str(row["content"])
        for row in rows
        if (row.get("meta") or {}).get("kind") == TRANSIENT_RETRY_KIND
        or "ing once" in str(row["content"])
        or "retrying" in str(row["content"])
        or "continuing" in str(row["content"])
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", RECOVERIES, ids=lambda case: case.name)
async def test_a_capped_turn_is_sent_once(client, engine, seams, case) -> None:  # noqa: F811
    engine.plays = _plays(client, engine, seams, case)
    _response, body = await _ask(client, CAPPED)
    slot = seams.slot
    assert len(engine.plays) == 1, "the request was sent again"
    assert (seams.queued, slot._queue, _notices(slot)) == ([], [], [])
    for did in (seams.waited, seams.rewound, seams.swapped, engine.set_model):
        did.assert_not_awaited()
    assert body["status"] == case.status, json.dumps(body)
    assert body["usage"] == {"credits": 1.0}
    assert body["incomplete_details"] is None
    assert bool((body["error"] or {}).get("message")) is (case.status == "failed")
    assert client.state.sessions.discard_conversation.await_count == int(case.discards)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", RECOVERIES, ids=lambda case: case.name)
async def test_a_turn_with_no_cap_is_sent_again(client, engine, seams, case) -> None:  # noqa: F811
    engine.plays = _plays(client, engine, seams, case)
    _response, body = await _ask(client)
    assert engine.plays == [] and len(seams.queued) == 1
    assert body["status"] == "completed", json.dumps(body)
    assert body["usage"] == {"credits": 2.0}


@pytest.mark.asyncio
@pytest.mark.parametrize("cap", [1, 2])
async def test_a_failure_at_the_cap_announces_and_waits_for_no_retry(
    client, engine, seams, cap  # noqa: F811
) -> None:
    """At its cap or under it, the answer is the failure, never ``budget_exceeded``."""
    engine.plays = _plays(client, engine, seams, RECOVERIES[0])
    _response, body = await _ask(client, {**ASK, "crew": {"max_credits": cap}})
    assert (body["status"], body["incomplete_details"]) == ("failed", None), json.dumps(body)
    assert "Internal server error" in body["error"]["message"]
    assert _notices(seams.slot) == [] and seams.waited.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("capped", [True, False])
async def test_a_sign_in_that_ran_out_keeps_the_owners_words(
    client, engine, seams, capped  # noqa: F811
) -> None:
    async def play():
        seams.slot = _slot_of(client)
        seams.slot.queue_append("typed by the owner")
        engine.last_prompt_stats = _Stats(ONE)
        raise AcpAuthRequired("Sign in again")
        yield  # an async generator

    engine.plays = [play]
    _response, body = await _ask(client, CAPPED if capped else ASK)
    assert (body["status"], body["usage"]) == ("failed", {"credits": 1.0}), json.dumps(body)
    assert "Sign in again" in body["error"]["message"]
    assert [item["content"] for item in seams.slot._queue] == ["typed by the owner"]


@pytest.mark.asyncio
@pytest.mark.parametrize("answers", [True, False], ids=["canary answers", "canary fails"])
async def test_a_conversation_the_engine_keeps_refusing_is_replaced_and_not_resent(
    client, engine, seams, monkeypatch, answers  # noqa: F811
) -> None:
    """It takes the failed prompts two whole ladders take, one per capped request."""
    canary = AsyncMock(return_value="OK" if answers else "")
    monkeypatch.setattr(chat_runner, "run_bg_oneliner", canary)
    engine.served_model = "m1"
    discard = client.state.sessions.discard_conversation
    tries = 2 * (TRANSIENT_RETRIES + 1)
    slot = client.state.get_or_create_slot("resp-refused")
    for nth in range(1, tries + 1):
        turn_credit_cap.begin(slot, 100.0)
        engine.plays = _plays(client, engine, seams, RECOVERIES[0])
        await chat_runner._run_chat(client.state, slot, f"ask {nth}", _capped_request=True)
        assert len(engine.plays) == 1 and slot._queue == [] and _notices(slot) == []
        assert canary.await_count == (1 if nth == tries else 0)
        assert slot.messages[-1]["role"] in ("error", "done", "status")
    assert discard.await_count == int(answers)


# ── what is no retry after an error ──────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(("cap", "runs"), [(1, False), (1.5, True)])
@pytest.mark.parametrize("asked_by", ["stop hook", "refused tool"])
async def test_a_continuation_is_decided_by_the_cap_before_it_is_sent(
    client, engine, seams, monkeypatch, cap, runs, asked_by  # noqa: F811
) -> None:
    if asked_by == "stop hook":
        _hook_asks(monkeypatch, 1)
    else:
        owed = [[("shell", "the owner said no")]]
        monkeypatch.setattr(
            chat_runner, "_owed_refusal_reasons", lambda _turn: owed.pop() if owed else []
        )
    engine.plays = [_completes(engine, ONE), _completes(engine, ONE)]
    _response, body = await _ask(client, {**ASK, "crew": {"max_credits": cap}})
    assert (len(engine.plays), len(seams.queued)) == (0 if runs else 1, 1)
    assert seams.slot._queue == []
    assert body["status"] == ("completed" if runs else "incomplete"), json.dumps(body)
    assert body["incomplete_details"] == (None if runs else {"reason": "budget_exceeded"})
    assert body["usage"] == {"credits": 2.0 if runs else 1.0}


@pytest.mark.asyncio
@pytest.mark.parametrize("cap", [2, None])
async def test_the_second_of_two_continuations_is_not_sent_once_the_first_spent_the_cap(
    client, engine, seams, monkeypatch, cap  # noqa: F811
) -> None:
    """Both are queued by one Stop, before the first is billed; the owner's words still run."""
    _hook_asks(monkeypatch, 1, hooks=2)

    async def spends():
        _slot_of(client).queue_append("typed by the owner")
        async for event in _completes(engine, ONE)():
            yield event

    engine.plays = [_completes(engine, ONE), spends, *[_completes(engine, ONE)] * 2]
    _response, body = await _ask(client, {**ASK, "crew": {"max_credits": cap}} if cap else ASK)
    slot = seams.slot
    assert (len(engine.plays), len(seams.queued), slot._queue) == (1 if cap else 0, 2, [])
    assert body["status"] == ("incomplete" if cap else "completed"), json.dumps(body)
    assert body["incomplete_details"] == ({"reason": "budget_exceeded"} if cap else None)
    assert "typed by the owner" in [m["content"] for m in slot.messages if m["role"] == "user"]


@pytest.mark.asyncio
@pytest.mark.parametrize("capped", [True, False])
async def test_a_hook_limit_reached_with_the_cap_is_no_budget_stop(
    client, engine, seams, monkeypatch, capped  # noqa: F811
) -> None:
    """The limit stops the turn, so nothing is left to send and its card stays."""
    _hook_asks(monkeypatch, 2)
    config = KiroCrewConfig.load()
    config.agent.max_stop_hook_nudges = 1
    monkeypatch.setattr(KiroCrewConfig, "load", lambda *_a, **_k: config)
    engine.plays = [_completes(engine, ONE)] * 3
    _response, body = await _ask(client, {**ASK, "crew": {"max_credits": 2}} if capped else ASK)
    assert (len(engine.plays), len(seams.queued)) == (1, 1)
    assert (body["status"], body["incomplete_details"]) == ("completed", None), json.dumps(body)
    said = [str(m["content"]) for m in seams.slot.messages]
    assert len([text for text in said if "max_stop_hook_nudges = 1" in text]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cap", [1, None])
async def test_a_continuation_asked_after_a_compaction_is_not_sent_past_the_cap(
    client, engine, seams, monkeypatch, cap  # noqa: F811
) -> None:
    _hook_asks(monkeypatch, 1)

    async def compacts():
        engine.last_prompt_stats = _Stats(ONE)
        yield LLMEvent(kind=EVENT_COMPACTION_STATUS, text="started")
        yield LLMEvent(kind=EVENT_COMPACTION_STATUS, text="completed")
        yield _text("All done.")
        yield _end()

    engine.plays = [compacts, _completes(engine, ONE)]
    _response, body = await _ask(client, {**ASK, "crew": {"max_credits": cap}} if cap else ASK)
    assert (len(engine.plays), len(seams.queued)) == (1 if cap else 0, 1)
    assert body["status"] == ("incomplete" if cap else "completed"), json.dumps(body)


def _token_roles() -> dict[str, str]:
    """The row role each notice token means something on, from the page's own table."""
    page = Path(__file__).resolve().parents[1] / "website/src/pages/chat/gatewayNotice.ts"
    found = re.findall(r"^  (\w+): \{ role: '(\w+)'", page.read_text(encoding="utf-8"), re.M)
    assert found
    return dict(found)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", RECOVERIES, ids=lambda case: case.name)
async def test_every_status_row_of_a_capped_turn_has_its_translation(
    client, engine, seams, case  # noqa: F811
) -> None:
    """The page translates a row by its notice token, and only in the role the token names."""
    engine.plays = _plays(client, engine, seams, case)
    await _ask(client, CAPPED)
    roles = _token_roles()
    for row in seams.slot.messages:
        token = (row.get("meta") or {}).get(GATEWAY_NOTICE_META_KEY)
        assert token is None or roles[token] == row["role"], row


@pytest.mark.asyncio
async def test_the_refusal_of_an_engine_without_credits_has_its_translation(
    client, engine, seams, monkeypatch  # noqa: F811
) -> None:
    _hook_asks(monkeypatch, 1)

    async def changes():
        engine.capabilities = None
        async for event in _completes(engine, ONE)():
            yield event

    engine.plays = [changes, _completes(engine, ONE)]
    _response, body = await _ask(client, CAPPED)
    assert "reports credits" in body["error"]["message"]
    (row,) = [m for m in seams.slot.messages if m["role"] == "error"]
    assert _token_roles()[row["meta"][GATEWAY_NOTICE_META_KEY]] == "error"


@pytest.mark.asyncio
@pytest.mark.parametrize("cap", [1, 100])
@pytest.mark.parametrize("failure", ["refusal", "empty reply", "compacted and stopped"])
async def test_a_hook_does_not_continue_a_turn_that_failed(
    client, engine, seams, monkeypatch, failure, cap  # noqa: F811
) -> None:
    """The first failure is the answer: at the cap it is no ``budget_exceeded``."""
    _hook_asks(monkeypatch, 1)
    case = next(case for case in RECOVERIES if case.name == failure)
    engine.plays = _plays(client, engine, seams, case)
    _response, body = await _ask(client, {**ASK, "crew": {"max_credits": cap}})
    assert (len(engine.plays), seams.slot._queue) == (1, [])
    assert (body["status"], body["incomplete_details"]) == ("failed", None), json.dumps(body)
    assert body["error"]["message"] and body["usage"] == {"credits": 1.0}


@pytest.mark.asyncio
async def test_an_empty_continuation_keeps_the_reply_already_given(
    client, engine, seams, monkeypatch  # noqa: F811
) -> None:
    _hook_asks(monkeypatch, 1)
    empty = next(case for case in RECOVERIES if case.name == "empty reply")

    async def replies():
        engine.last_prompt_stats = _Stats(ONE)
        yield _text("All done.")
        yield _end()

    engine.plays = [replies, *_plays(client, engine, seams, empty)]
    _response, body = await _ask(client, CAPPED)
    assert len(engine.plays) == 1 and len(seams.queued) == 1
    assert (body["status"], body["usage"]) == ("completed", {"credits": 2.0}), json.dumps(body)
    assert "All done." in json.dumps(body["output"])


@pytest.mark.asyncio
async def test_a_reply_given_before_a_compaction_is_kept(
    client, engine, seams  # noqa: F811
) -> None:
    async def compacts():
        engine.last_prompt_stats = _Stats(ONE)
        yield _text("All done.")
        yield LLMEvent(kind=EVENT_COMPACTION_STATUS, text="started")
        yield LLMEvent(kind=EVENT_COMPACTION_STATUS, text="completed")
        yield _end()

    engine.plays = [compacts, _completes(engine, ONE)]
    _response, body = await _ask(client, CAPPED)
    assert (len(engine.plays), seams.queued) == (1, [])
    assert (body["status"], body["usage"]) == ("completed", {"credits": 1.0}), json.dumps(body)
    assert "All done." in json.dumps(body["output"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name", ["transient before a token", "refusal", "empty reply", "compacted and stopped"]
)
async def test_a_reply_to_a_waiting_message_does_not_hide_the_failure(
    client, engine, seams, name  # noqa: F811
) -> None:
    """The owner's message runs next, and the request is still answered with its error."""
    case = next(case for case in RECOVERIES if case.name == name)
    fails, _ = _plays(client, engine, seams, case)

    async def play():
        _slot_of(client).queue_append("typed by the owner")
        async for event in fails():
            yield event

    async def replies():
        engine.last_prompt_stats = _Stats(ONE)
        yield _text("An answer for the owner.")
        yield _end()

    engine.plays = [play, replies]
    _response, body = await _ask(client, CAPPED)
    assert engine.plays == [] and seams.slot._queue == []
    assert body["status"] == "failed" and body["error"]["message"], json.dumps(body)
    assert "An answer for the owner." not in json.dumps(body)


@pytest.mark.asyncio
@pytest.mark.parametrize("told", [True, False], ids=["continued", "ends there"])
async def test_a_declined_tool_call_is_no_failure_of_the_turn(
    client, engine, seams, monkeypatch, told  # noqa: F811
) -> None:
    """The approval nobody answered leaves a card, and the reply before it is kept."""
    owed = [[("shell", "nobody answered")]] if told else []
    monkeypatch.setattr(
        chat_runner, "_owed_refusal_reasons", lambda _turn: owed.pop() if owed else []
    )

    async def declined():
        engine.last_prompt_stats = _Stats(ONE)
        meta = {HOST_DECLINE_CAUSE_META_KEY: "approval_timeout"}
        yield _text("Running it.")
        yield LLMEvent(kind=EVENT_TOOL_CALL, title="shell", tool_kind="execute", tool_call_id="t1")
        _slot_of(client).append("error", "The approval timed out", "msg msg-err", meta=meta)
        yield _end()

    engine.plays = [declined, _completes(engine, ONE)]
    _response, body = await _ask(client, CAPPED)
    assert (len(engine.plays), len(seams.queued)) == ((0, 1) if told else (1, 0))
    assert body["status"] == "completed", json.dumps(body)
    assert body["usage"] == {"credits": 2.0 if told else 1.0}
    assert "Running it." in json.dumps(body["output"])


@pytest.mark.asyncio
async def test_a_failure_of_an_earlier_turn_does_not_stop_a_continuation(
    client, engine, seams, monkeypatch  # noqa: F811
) -> None:
    _hook_asks(monkeypatch, 1)
    slot = client.state.get_or_create_slot("resp-again")
    slot.append("error", "an earlier turn failed", "msg msg-err")
    turn_credit_cap.begin(slot, 100.0)
    engine.plays = [_completes(engine, ONE), _completes(engine, ONE)]
    await chat_runner._run_chat(client.state, slot, "ask", _capped_request=True)
    assert len(seams.queued) == 1


@pytest.mark.asyncio
async def test_a_continuation_that_fails_is_not_sent_again(
    client, engine, seams, monkeypatch  # noqa: F811
) -> None:
    _hook_asks(monkeypatch, 1)
    engine.plays = [_completes(engine, ONE), *_plays(client, engine, seams, RECOVERIES[0])]
    _response, body = await _ask(client, CAPPED)
    assert len(engine.plays) == 1 and len(seams.queued) == 1
    assert (body["status"], body["usage"]) == ("failed", {"credits": 2.0}), json.dumps(body)
