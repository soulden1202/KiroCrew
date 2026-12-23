"""App-owned owner actions: kinds an app performs itself, asked for and answered as core's are.

An app declares such a kind in its manifest's ``ownerActions.own``
(``apps.owner_actions_manifest``): a fixed verb, the object it acts on, a risk class, the
route that does it, the arguments a tool may pass and the facts the card shows. Core
builds the kind's :class:`~kiro_crew.owner_actions.request_kinds.RequestKind` from that
declaration (:func:`app_request_kind`), so the request flow, the card, the channel prompt,
the standing grants and the approval modes treat it as one of core's:

* the arguments are only the declared names, small JSON values;
* the facts come from the app's route, phase ``check``, and are kept to the declared
  names: a string, or a list the card shows as at most 20 names and a count, with a
  digest of the whole list, so a late yes on a list that changed (a file that was not on
  the card) refuses ``facts_changed``;
* the facts also carry :data:`FINGERPRINT`, a digest of the complete values the route
  answered and of the declaration's grant entry (``owner_actions_manifest.entry``): the
  card shows values cut to 120 characters, and a yes is for the declaration it was asked
  under, so a value that changed past the cut, or a declaration the app changed while
  the question stood, refuses ``facts_changed`` too;
* the line is core's: ``<App> asks to <verb words> <object>.``, then the facts;
* the owner's yes calls the route again, phase ``perform``, as the owner
  (:mod:`kiro_crew.apps.owner_action_calls`), for a timely and a late yes alike.

The route's answer to ``perform`` is the action's result: a 2xx body is ``done`` with that
body (at most 4096 bytes kept), any other is ``refused`` with its ``code``.
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any, Optional

from kiro_crew.owner_actions.model import Actor
from kiro_crew.owner_actions.request_kinds import (
    INVALID_ARGUMENT,
    BadRequest,
    RequestKind,
    shown,
)

logger = logging.getLogger(__name__)

Answer = tuple[int, dict[str, Any]]

PHASE_CHECK = "check"
PHASE_PERFORM = "perform"
#: The most bytes a tool's arguments, or a route's kept result, may take.
MAX_ARGS_BYTES = 2048
MAX_RESULT_BYTES = 4096
#: The most names of a list fact the card shows; the rest is a count.
LIST_SHOWN = 20
#: The facts key holding the digest of the complete facts and the declaration. A declared
#: fact name starts with a letter, so it never takes this key.
FINGERPRINT = "_fingerprint"
OPERATION = "owner_action.app_kind"


def _size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, default=str))


def _clean(decl: Any) -> Any:
    def clean(args: dict[str, Any]) -> dict[str, Any]:
        extra = sorted(set(args) - set(decl.args))
        if extra:
            raise BadRequest(INVALID_ARGUMENT, f"unknown argument {extra[0]!r}")
        try:
            out = json.loads(json.dumps(args))
        except (TypeError, ValueError):
            raise BadRequest(INVALID_ARGUMENT, "arguments must be JSON") from None
        if _size(out) > MAX_ARGS_BYTES:
            raise BadRequest(INVALID_ARGUMENT, f"arguments are over {MAX_ARGS_BYTES} bytes")
        return dict(out)

    return clean


def _digest(value: Any) -> str:
    canonical = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8", "surrogatepass")).hexdigest()


def _list_fact(values: list[Any]) -> dict[str, Any]:
    names = sorted(shown(v) for v in values)
    # Over the complete values: two names that read the same once cut still differ here.
    whole = sorted(json.dumps(v, sort_keys=True, ensure_ascii=False, default=str) for v in values)
    return {"names": names[:LIST_SHOWN], "count": len(names), "digest": _digest(whole)[:16]}


def facts_of(decl: Any, body: Any) -> dict[str, Any]:
    """The declared facts of a route's ``check`` answer, each shown or summed up, and the
    :data:`FINGERPRINT` of the complete values under this declaration."""
    from kiro_crew.apps.owner_actions_manifest import entry

    raw = body.get("facts") if isinstance(body, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    out: dict[str, Any] = {}
    for name in decl.facts:
        value = raw.get(name)
        out[name] = _list_fact(value) if isinstance(value, list) else shown(value)
    whole = {name: raw.get(name) for name in decl.facts}
    out[FINGERPRINT] = _digest({"entry": entry(decl.name, decl), "facts": whole})[:32]
    return out


def _fact_words(value: Any) -> str:
    if isinstance(value, dict):
        names, count = list(value.get("names") or []), int(value.get("count") or 0)
        if not count:
            return "none"
        more = count - len(names)
        return ", ".join(names) + (f" and {more} more ({count} in all)" if more > 0 else "")
    return str(value) or "-"


def line_of(decl: Any, facts: dict[str, Any], app_label: str) -> str:
    """Core's sentence for an app kind: the fixed verb's words, the object, the facts."""
    from kiro_crew.apps.owner_actions_manifest import VERBS

    line = f"{app_label} asks to {VERBS[decl.verb]} {decl.object}."
    parts = [f"{name}: {_fact_words(facts.get(name, ''))}" for name in decl.facts]
    return line + (" " + "; ".join(parts) + "." if parts else "")


def _payload(phase: str, kind: str, args: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {"owner_action": {"phase": phase, "kind": kind, "args": args, **extra}}


def _resolve(app: str, decl: Any) -> Any:
    async def resolve(state: Any, args: dict[str, Any], app_name: str) -> dict[str, Any]:
        from kiro_crew.apps.owner_action_calls import call

        del state
        status, body = await call(app_name, decl.route, _payload(PHASE_CHECK, decl.name, args))
        if not 200 <= status < 300:
            code = str(body.get("code") or "app_refused")
            raise BadRequest(code, shown(body.get("error") or "the app refused it"))
        return facts_of(decl, body)

    return resolve


def _line(decl: Any) -> Any:
    def line(facts: dict[str, Any], app_label: str) -> str:
        return line_of(decl, facts, app_label)

    return line


def _perform_args(args: dict[str, Any], facts: dict[str, Any], app: str) -> dict[str, Any]:
    del app
    return {"args": dict(args), "facts": dict(facts)}


def _audit(actor: Actor, app: str, kind: str, outcome: str, error: str = "") -> None:
    try:
        from kiro_crew.sel import sel

        sel().log_api_access(
            caller=actor.caller,
            operation=OPERATION,
            outcome=outcome,
            source="dashboard",
            resources=f"app={app} kind={kind} {actor.audit()}",
            error=error,
        )
    except Exception:  # noqa: BLE001 - the audit never changes the answer
        logger.debug("SEL audit for %s failed", OPERATION, exc_info=True)


def _run(decl: Any) -> Any:
    async def run(state: Any, req: Any, actor: Actor) -> Answer:
        from kiro_crew.apps.owner_action_calls import call

        del state
        payload = _payload(
            PHASE_PERFORM,
            decl.name,
            dict(req.args),
            # What the card showed; the fingerprint is core's own check, not the app's.
            facts={k: v for k, v in req.facts.items() if k != FINGERPRINT},
            request_id=req.id,
            via=actor.via,
        )
        status, body = await call(req.app, decl.route, payload)
        ok = 200 <= status < 300
        _audit(actor, req.app, decl.name, "success" if ok else "denied", "" if ok else str(status))
        if _size(body) > MAX_RESULT_BYTES:
            body = {"ok": ok, "truncated": True}
        return status, body

    return run


def app_request_kind(app: str, name: str) -> Optional[RequestKind]:
    """The request kind of app *app*'s own kind *name*, or ``None``. Blocking (manifest)."""
    from kiro_crew.apps.manager import get_app_manifest
    from kiro_crew.apps.owner_actions_manifest import block_of

    try:
        manifest = get_app_manifest(app)
    except Exception:  # noqa: BLE001 - an unreadable manifest declares nothing
        return None
    decl = block_of(manifest).app_kind(name) if manifest is not None else None
    if decl is None:
        return None
    return RequestKind(
        name,
        _clean(decl),
        _resolve(app, decl),
        _line(decl),
        _perform_args,
        risk=decl.risk,
        run=_run(decl),
    )


__all__ = [
    "FINGERPRINT",
    "LIST_SHOWN",
    "MAX_ARGS_BYTES",
    "OPERATION",
    "PHASE_CHECK",
    "PHASE_PERFORM",
    "app_request_kind",
    "facts_of",
    "line_of",
]
