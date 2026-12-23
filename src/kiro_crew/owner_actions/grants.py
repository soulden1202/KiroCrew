"""Standing grants: the owner's yes, given once, to one app's owner actions of one kind.

The owner says in a chat "let <app> attach machines matching ``*.lab.example`` without
asking"; the agent proposes an ``owner.grant`` card, and the owner's press on it is
the only way a grant is made (``POST /api/owner-actions/grants`` runs only as that card's
step). A grant names one app and one kind, with a scope, an expiry (30 days by default, 90
at most) and, optionally, how many times it may be used. Default: no grant.

Scopes, per kind (:data:`GRANTABLE`):

* ``host.attach``: ``destination`` glob, matched case-insensitively against both the
  destination as typed and the host name ``ssh -G`` resolved, and optionally
  ``for_app``: the one other app the calling app attaches for (a grant without it covers
  only the calling app's own hosts, one with it only that app's);
* ``host.detach``: ``destination`` glob against the host's destination, and ``clean``:
  whether a detach that also deletes the host-pods folder is covered;
* ``pod_sign_in.set_mode``: ``modes``, the modes it may switch to.

Nothing else may be granted: a forget, a key's removal and a secret always ask. A grant
covers its app's requests from any chat, a sub-agent's and a scheduled run's included:
that is what it is for.

The grants are kept in ``owner-action-grants.json`` under the data home. Each record carries
a keyed MAC under a vault subkey (the vault is hidden in every sandbox mode), so a record
the gateway did not write, or one it wrote and something else edited, is dropped on load.
"""

from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

STORE_NAME = "owner-action-grants.json"
MAC_PURPOSE = "owner-action-grants"
DEFAULT_DAYS = 30
MAX_DAYS = 90
MAX_USES = 1000
MAX_GRANTS = 200
TOO_MANY_GRANTS = "too_many_grants"
_GLOB_MAX = 200
_DAY = 86400.0

#: The kinds a grant may cover, and the scope keys each takes.
GRANTABLE: dict[str, tuple[str, ...]] = {
    "host.attach": ("destination", "for_app"),
    "host.detach": ("destination", "clean", "for_app"),
    "pod_sign_in.set_mode": ("modes",),
}
_MODES = ("host", "api_key", "host_login")
_APP_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}\Z")


class GrantError(ValueError):
    def __init__(self, code: str, error: str) -> None:
        super().__init__(error)
        self.code = code
        self.error = error


def clean_scope(kind: str, scope: Any) -> dict[str, Any]:
    """*scope* for a grant of *kind*, checked and normalized. Raises :class:`GrantError`."""
    keys = GRANTABLE.get(kind)
    if keys is None:
        raise GrantError("not_grantable", f"{kind!r} always asks the owner")
    if not isinstance(scope, dict) or set(scope) - set(keys):
        raise GrantError("invalid_scope", f"a {kind} grant's scope takes {', '.join(keys)}")
    out: dict[str, Any] = {}
    if "destination" in keys:
        glob = scope.get("destination")
        if (
            not isinstance(glob, str)
            or not glob.strip()
            or len(glob) > _GLOB_MAX
            or any(not ch.isprintable() or ch.isspace() for ch in glob)
        ):
            raise GrantError("invalid_scope", "destination must be one glob, such as *.lab.example")
        if glob.strip() in ("*", "*@*"):
            raise GrantError("invalid_scope", "a grant for every machine is not one; name them")
        out["destination"] = glob.strip()
    if "for_app" in keys and "for_app" in scope:
        target = scope.get("for_app")
        if not isinstance(target, str) or not _APP_RE.match(target):
            raise GrantError("invalid_scope", "for_app must name an installed app")
        out["for_app"] = target
    if "clean" in keys:
        clean = scope.get("clean", False)
        if not isinstance(clean, bool):
            raise GrantError("invalid_scope", "clean must be true or false")
        out["clean"] = clean
    if "modes" in keys:
        modes = scope.get("modes")
        if not isinstance(modes, list) or not modes or any(m not in _MODES for m in modes):
            raise GrantError("invalid_scope", "modes must list 'host', 'api_key' or 'host_login'")
        out["modes"] = sorted(set(modes))
    return out


def clean_terms(days: Any, uses: Any) -> tuple[int, Optional[int]]:
    """``(days, uses)``: the expiry in days (1 to 90) and the use count (1 to 1000, or none)."""
    if days is None:
        days = DEFAULT_DAYS
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= MAX_DAYS:
        raise GrantError("invalid_terms", f"days must be 1 to {MAX_DAYS}")
    if uses is not None and (
        isinstance(uses, bool) or not isinstance(uses, int) or not 1 <= uses <= MAX_USES
    ):
        raise GrantError("invalid_terms", f"uses must be 1 to {MAX_USES}, or left out")
    return days, uses


def _glob_hit(glob: str, value: Any) -> bool:
    return isinstance(value, str) and fnmatch.fnmatchcase(value.lower(), glob.lower())


def covers(grant: dict[str, Any], kind: str, args: dict[str, Any], facts: dict[str, Any]) -> bool:
    """Whether *grant* covers one request of *kind* with *args* and resolved *facts*."""
    scope = grant.get("scope") or {}
    if grant.get("kind") != kind:
        return False
    # A grant is for one target: the caller's own hosts, or the one app it names.
    if (scope.get("for_app") or "") != (args.get("for_app") or ""):
        return False
    if kind == "host.attach":
        glob = scope.get("destination", "")
        return _glob_hit(glob, facts.get("destination")) and _glob_hit(glob, facts.get("hostname"))
    if kind == "host.detach":
        if args.get("clean") and scope.get("clean") is not True:
            return False
        return _glob_hit(scope.get("destination", ""), facts.get("destination"))
    if kind == "pod_sign_in.set_mode":
        return args.get("mode") in (scope.get("modes") or ()) and "host_login_allowed" not in args
    return False


def _canonical(rec: dict[str, Any]) -> str:
    return json.dumps({k: v for k, v in rec.items() if k != "mac"}, sort_keys=True)


class GrantStore:
    """The grants, in memory, saved to *path* after every change. Gateway only."""

    def __init__(self, path: Path, key_source: Any = None) -> None:
        self._path = path
        self._key_source = key_source
        self._key: Optional[bytes] = None
        self._grants: Optional[list[dict[str, Any]]] = None
        self.lock = asyncio.Lock()

    def _mac_key(self) -> bytes:
        if self._key is None:
            if self._key_source is not None:
                key = self._key_source()
            else:
                from kiro_crew.secrets import SecretVault

                key = SecretVault(self._path.parent).derive_subkey(MAC_PURPOSE)
            if not isinstance(key, bytes) or len(key) < 16:
                raise ValueError("owner action grant key unavailable")
            self._key = key
        return self._key

    def _mac(self, rec: dict[str, Any]) -> str:
        return hmac.new(
            self._mac_key(), _canonical(rec).encode("utf-8"), hashlib.sha256
        ).hexdigest()

    def _load(self) -> list[dict[str, Any]]:
        if self._grants is not None:
            return self._grants
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raw = []
        if not isinstance(raw, list):
            raise ValueError("expected a list of owner action grants")
        kept: list[dict[str, Any]] = []
        for rec in raw:
            if isinstance(rec, dict) and hmac.compare_digest(
                str(rec.get("mac") or ""), self._mac(rec)
            ):
                kept.append(rec)
            else:
                logger.warning("an owner action grant the gateway did not write was dropped")
        self._grants = kept
        return kept

    def _save(self, grants: list[dict[str, Any]]) -> None:
        from kiro_crew.atomic_write import atomic_write

        atomic_write(
            self._path,
            json.dumps(grants, sort_keys=True, indent=1),
            restrict_to_owner=True,
        )
        self._grants = grants

    def live(self, now: Optional[float] = None) -> list[dict[str, Any]]:
        """The grants not expired and not used up."""
        at = time.time() if now is None else now
        return [
            dict(g) for g in self._load() if g.get("expires_at", 0) > at and g.get("uses_left") != 0
        ]

    def add(
        self, app: str, kind: str, scope: dict[str, Any], days: int, uses: Optional[int]
    ) -> dict[str, Any]:
        """Make one grant. Blocking (writes the store).

        Expired and used-up grants are dropped first; a live grant is never dropped to make
        room, so with :data:`MAX_GRANTS` live grants the new one is refused
        (:class:`GrantError` ``too_many_grants``) and the store is left as it was.
        """
        now = time.time()
        keep = [g for g in self._load() if g.get("expires_at", 0) > now and g.get("uses_left") != 0]
        if len(keep) >= MAX_GRANTS:
            raise GrantError(
                TOO_MANY_GRANTS,
                f"{MAX_GRANTS} standing grants are live; stop one before allowing another",
            )
        rec: dict[str, Any] = {
            "id": "g_" + secrets.token_hex(6),
            "app": app,
            "kind": kind,
            "scope": scope,
            "uses_left": uses,
            "created_at": now,
            "expires_at": now + days * _DAY,
        }
        rec["mac"] = self._mac(rec)
        self._save([*keep, rec])
        return {k: v for k, v in rec.items() if k != "mac"}

    def revoke(self, *, grant_id: str = "", app: str = "", kind: str = "") -> int:
        """Drop the grant *grant_id*, or every grant of *app* and *kind*; how many went."""
        grants = self._load()
        keep = [
            g
            for g in grants
            if not (
                (grant_id and g.get("id") == grant_id)
                or (not grant_id and g.get("app") == app and g.get("kind") == kind)
            )
        ]
        gone = len(grants) - len(keep)
        if gone:
            self._save(keep)
        return gone

    def use(self, grant_id: str) -> bool:
        """Spend one use of *grant_id*; ``False`` when it is gone or used up. Blocking."""
        grants = self._load()
        for index, g in enumerate(grants):
            if g.get("id") == grant_id:
                left = g.get("uses_left")
                if left == 0:
                    return False
                if isinstance(left, int):
                    updated = {**g, "uses_left": left - 1}
                    updated["mac"] = self._mac(updated)
                    keep = grants.copy()
                    keep[index] = updated
                    self._save(keep)
                return True
        return False


def store_for(state: Any) -> GrantStore:
    store = getattr(state, "owner_action_grants", None)
    if not isinstance(store, GrantStore):
        from kiro_crew.config.loader import config_dir

        store = GrantStore(Path(config_dir()) / STORE_NAME)
        state.owner_action_grants = store
    return store


def public(grant: dict[str, Any]) -> dict[str, Any]:
    """A grant as a page or an app reads it."""
    return {
        k: grant.get(k)
        for k in ("id", "app", "kind", "scope", "uses_left", "created_at", "expires_at")
    }


async def grant_decider(state: Any, req: Any, chat: Any) -> str:
    """The request flow's decider: ``grant:<id>`` when a live grant covers *req*, else ``""``."""
    del chat
    if req.kind not in GRANTABLE:
        return ""
    store = store_for(state)
    async with store.lock:
        for grant in await asyncio.to_thread(store.live):
            if grant.get("app") != req.app or not covers(grant, req.kind, req.args, req.facts):
                continue
            if await asyncio.to_thread(store.use, grant["id"]):
                return f"grant:{grant['id']}"
    return ""


__all__ = [
    "DEFAULT_DAYS",
    "GRANTABLE",
    "GrantError",
    "GrantStore",
    "MAX_DAYS",
    "STORE_NAME",
    "TOO_MANY_GRANTS",
    "clean_scope",
    "clean_terms",
    "covers",
    "grant_decider",
    "public",
    "store_for",
]
