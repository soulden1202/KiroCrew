"""The credit cap one ``POST /v1/responses`` request asked for (``crew.max_credits``).

A soft cap on the request's own turns: its first one, the continuations a Stop hook or a
refused tool call asks of it, and the second ``json_schema`` attempt. The engine reports
what a prompt cost only when that prompt ends, so a running prompt is never cut: the cap
decides whether the request may send its *next* one. One gate decides it, where a turn is
admitted (:func:`refuse_spent`). Nobody else's queue entry is dropped for it.

A capped request is not retried after an error (:func:`ends_on_error`): each recovery the
runner has asks first, and gives up with the error instead.

Every other turn on the session is handled and billed as it is without a cap, and is not
counted: a person's message, a scheduled job, another session's send, and what the
request led to and hears of later (a sub-agent's report, a workflow's result, a monitor's
or a resource's wake). The cap is therefore no limit on what a request costs in total.
"""

from __future__ import annotations

import logging
from typing import Any, Final

from kiro_crew.credit_math import add_credits, credits_reached, single_attempt
from kiro_crew.dashboard.gateway_notice import (
    GATEWAY_NOTICE_TURN_FAILED_BEFORE_START,
    gateway_notice_meta,
)
from kiro_crew.llm_helpers import good_amount

logger = logging.getLogger(__name__)

#: ``incomplete_details.reason`` of a request its cap kept from sending its next prompt.
BUDGET_EXCEEDED: Final = "budget_exceeded"

#: Why a capped turn is refused on an engine that would let it spend without end.
NEEDS_CREDITS: Final = (
    "crew.max_credits needs an engine that reports credits, and this agent's does not"
)

#: Process-local key on a queued continuation of the capped request's own turn.
_OWN_CONTINUATION_KEY: Final = "_credit_cap_own_continuation"


def begin(slot: Any, cap: float | None) -> None:
    """Hold *cap* on *slot* for the request about to run there; ``None`` is no cap."""
    slot._max_credits = cap
    slot._request_credits = 0.0
    slot._credit_stopped = False
    slot._request_replied = False
    slot._request_error = None


def counts(slot: Any, started_by_request: bool, entries: tuple[dict[str, Any], ...]) -> bool:
    """Whether a turn starting on *slot* is the capped request's own.

    It is when the request starts it (*started_by_request*), or when every queue entry it
    was drained from is a continuation the request's own turn queued
    (:func:`mark_continuation`). One the owner edited in the queue is the owner's message.
    """
    if getattr(slot, "_max_credits", None) is None:
        return False
    return started_by_request or (
        bool(entries)
        and all(e.get(_OWN_CONTINUATION_KEY) and not (e.get("edit_rev") or 0) > 0 for e in entries)
    )


def note_billed(turn: Any, credits: float) -> None:
    """Add what *turn* was billed to its request's spend, when the turn counts."""
    if getattr(turn, "_counts_to_cap", False) and good_amount(credits):
        turn.slot._request_credits = add_credits(turn.slot._request_credits, credits)


def mark_continuation(turn: Any, queue_id: str) -> None:
    """Mark the entry *queue_id* that *turn* queued as the request's own, when *turn* is.

    Whether the request has replied by then is kept for :func:`note_unanswered`.
    """
    if not getattr(turn, "_counts_to_cap", False):
        return
    if turn._reply_flushed or turn._turn_flushed_visible_text:
        turn.slot._request_replied = True
    for item in turn.slot._queue:
        if item.get("id") == queue_id:
            item[_OWN_CONTINUATION_KEY] = True


def reached(slot: Any) -> bool:
    """Whether the request on *slot* has spent its cap; never, when it has none."""
    cap = getattr(slot, "_max_credits", None)
    return cap is not None and credits_reached(slot._request_credits, cap)


def ends_on_error(turn: Any) -> bool:
    """Whether *turn* ends on its first error: it is a capped request's own.

    Asked at the front of every recovery that would send the request again, before a
    notice, a wait, a rewind, a model swap or a queue entry. A session the error broke is
    still reset, and a conversation the engine refuses is still discarded.
    """
    own = getattr(turn, "_counts_to_cap", False) is True
    return own and single_attempt(turn.slot._max_credits)


def note_unanswered(turn: Any) -> None:
    """Fail the request of *turn*, whose last row says that no closing reply came.

    A capped turn is not asked again for its reply, so one that said nothing at all failed.
    One that said something before its last tool call has answered, so has a request whose
    earlier turn replied, and a ``json_schema`` turn is asked once more for its result.
    """
    from kiro_crew.dashboard.crew_api_structured_output import turn_of  # circular import

    replied = turn._turn_flushed_visible_text or turn.slot._request_replied
    if ends_on_error(turn) and not replied and turn_of(turn.slot) is None:
        turn.slot._request_error = turn.slot.messages[-1]["content"]


def is_no_failure(slot: Any, row: dict[str, Any]) -> bool:
    """Whether *row* is the card of a tool call the gateway declined, in a capped request.

    It says why that call did not run. Without a cap the turn is continued after it, and
    the reply that follows clears it.
    """
    from kiro_crew.dashboard.chat_utils import HOST_DECLINE_CAUSE_META_KEY  # circular import

    return slot._max_credits is not None and HOST_DECLINE_CAUSE_META_KEY in (row.get("meta") or {})


def _failure(turn: Any) -> str | None:
    """The error the rows *turn* wrote so far end it on, read as its answer reads them."""
    # circular imports: both reach back to the turn runner.
    from kiro_crew.dashboard.openai_compat import _TurnOutcome
    from kiro_crew.dashboard.state import row_mid

    start = getattr(turn, "_turn_start_mid", "")  # unset on a turn that sent no prompt
    outcome = _TurnOutcome()
    for row in turn.slot.messages:
        if start and row_mid(row) == start:
            outcome = _TurnOutcome()  # the rows up to here are earlier turns'
        elif not is_no_failure(turn.slot, row):
            outcome.observe(row)
    return outcome.reason


def note_ended(turn: Any) -> None:
    """Keep the error *turn* ended on as its request's answer, before the queue moves on.

    A message that waited behind it runs next in the same cycle, and its reply is not the
    request's.
    """
    if ends_on_error(turn) and turn.slot._request_error is None:
        turn.slot._request_error = _failure(turn)


def refuse_spent(turn: Any) -> bool:
    """Whether *turn* may not send its prompt: the one gate every turn of a request passes.

    Asked at admission, before the turn takes a session. A request that failed keeps its
    error as the answer; one that spent the cap is ``budget_exceeded``.
    """
    if not ends_on_error(turn):
        return False
    slot = turn.slot
    if slot._request_error is None and reached(slot):
        slot._credit_stopped = True
    return slot._request_error is not None or slot._credit_stopped


def refuse_claimed(turn: Any, provider: Any) -> bool:
    """Whether the engine that serves *turn* reports no credits; True when refused.

    The request was let in on the engine its settings named, and the owner can change that
    before a turn of it holds its session. Each of its turns is judged on *provider*, the
    session it is about to prompt, and a refused one sends nothing. A ``json_schema``
    result an earlier attempt handed in is whole, so it is given and nothing failed.
    """
    if not getattr(turn, "_counts_to_cap", False):
        return False
    # circular import: the structured output module reaches back to the turn runner.
    from kiro_crew.apps.agent_launch import provider_bills_credits
    from kiro_crew.dashboard.crew_api_structured_output import turn_of

    if provider_bills_credits(provider):
        return False
    logger.warning("A capped turn on %s was given an engine without credits", turn.slot.key)
    data = turn_of(turn.slot)
    if data is not None and data.result is not None:
        turn.slot._credit_stopped = True
    else:
        turn.slot._request_error = NEEDS_CREDITS
        meta = gateway_notice_meta(GATEWAY_NOTICE_TURN_FAILED_BEFORE_START)
        turn.slot.append("error", NEEDS_CREDITS, "msg msg-err", meta=meta)
    return True
