"""Gateway-held, sandbox-sealed enablement grants for apps that run code OUTSIDE the sandbox.

An app that runs code outside the agent sandbox (Dev Fleet's "pod" execs worktree
code on the host) must not be enable-able from inside the jail. The
``apps/<name>/installed.json`` enablement record cannot carry that authorization: it
lives under the agent-writable, renamable ``apps/<name>`` directory, so a sandboxed
shell can rename the directory aside (the read-only bind moves with the renamed
directory on the namespace launcher, see ``sandbox_argv`` "a renamed parent carries
the read-only mount with it"), recreate the path, and write ``enabled: true`` into a
fresh, unmasked file. A gateway reading that record would start a pod outside the
sandbox -- the exact containment boundary the gate exists to hold.

This module keeps the authorization as a marker under a TOP-LEVEL crew-home directory
(``host-exec-grants/``) the sandbox seals read-only and pre-creates, which -- as a
direct crew-home child -- is the pattern the sandbox does not let an agent rename
around (``aws-control-staging``, ``quarantined-clones``), unlike a leaf nested under
``apps/``.

The marker is written ONLY outside the sandbox, from actions no app token reaches: an
enable (``enable_app``, from the owner's dashboard, the host CLI or a default install),
an owner registration (``register_external_app``; dashboard-token-auth, "Who can
mint one") and the owner's own yes on the grant card an app raises for an install
enabled before the grant existed (``apps/host_exec_grant_card.py``, reached as
``ctx.lifecycle.request_host_exec_grant`` for the app's own name). A forged
``installed.json`` alone (for example on the boot re-registration of a builtin) never
mints it. It is revoked on every write that disables the app and on
uninstall, so a disabled app can never keep one.

These functions are generic -- they act on whatever app name they are handed and know
no specific app id, so core (`sandbox_leaves`, `manager_records`, `manager_uninstall`)
stays app-agnostic. Every app gets the marker on its owner's enable, and it is read as
the owner's enable for any app: by an app's own gate through
``ctx.lifecycle.host_exec_granted`` (Dev Fleet's pod gate among them), the app-token
exchange and scope check (``dashboard/token_auth_tokens.py``,
``dashboard/token_auth_app_scope.py``) and the core-route grant seam
(``apps/core_route_grants.py``).
"""

from __future__ import annotations

import enum
import logging
from typing import TYPE_CHECKING

from kiro_crew.apps.manifest_names import KEBAB_RE
from kiro_crew.atomic_write import fsync_dir
from kiro_crew.config.paths import config_dir

if TYPE_CHECKING:
    from kiro_crew.apps.backend_runtime.tracking import AppProcess

logger = logging.getLogger(__name__)

#: Top-level crew-home directory holding one empty marker file per app the owner has
#: enabled through the authenticated enable path, and each app's own
#: ``<app>.record.json`` (``sealed_record_sdk``). Sealed read-only in the sandbox and
#: pre-created so it exists (and is a mount point) before any spawn. Mirrored by name
#: in ``sandbox_leaves._CREW_READONLY_LEAVES`` / ``_CREW_CHILD_READABLE_LEAVES`` and
#: ``sandbox_precreate._CREW_PRECREATE_READONLY_DIR_LEAVES``.
GRANTS_LEAF = "host-exec-grants"


def _is_app_name(name: object) -> bool:
    """Whether *name* has the grammar every app name has: kebab case
    (``manifest_names.KEBAB_RE``), so no dot, no separator and no upper case. Only the
    grammar, not the reserved names ``app_name_error`` also refuses, so an app installed
    under a name reserved later keeps its grant. Every function here asks it before a
    path is built, so no other file in the folder, an app's dotted ``<app>.record.json``
    among them, is ever written, removed or read as a grant.
    """
    return isinstance(name, str) and KEBAB_RE.fullmatch(name) is not None


def _grant_path(name: str):
    return config_dir() / GRANTS_LEAF / name


def grant_host_exec(name: str) -> bool:
    """Record, from the unsandboxed gateway, that *name* is owner-enabled to run
    outside the sandbox. Call ONLY from an enable, an owner registration or the owner's
    yes on an app's grant card (above).
    A write failure is logged, never raised, and
    returns False so the caller can report it; every reader fails CLOSED on a
    missing grant. A name that is not an app name is refused the same way, logged and
    answered False with nothing written.
    """
    if not _is_app_name(name):
        logger.warning("refused a host-exec grant for %r: not an app name", name)
        return False
    try:
        path = _grant_path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
    except OSError:
        logger.warning("could not record host-exec grant for %r", name, exc_info=True)
        return False
    return True


def revoke_host_exec(name: str) -> bool:
    """Remove *name*'s grant. Safe to call for any app on any write that disables it
    and on uninstall: a no-op when no grant exists.

    ``False`` when the marker is still there (it could not be removed), so a caller that
    reports an uninstall or a disable says so instead of reporting success. Never raises.
    A name that is not an app name holds no grant (``host_exec_granted`` answers False for
    it), so it is the no-grant no-op: nothing is removed and the answer is True. A removal
    is synced to disk before this returns; a sync the disk refuses is logged, and the
    removal stands.
    """
    if not _is_app_name(name):
        return True
    try:
        path = _grant_path(name)
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        logger.warning("could not revoke host-exec grant for %r", name, exc_info=True)
        return False
    else:
        fsync_dir(path.parent, best_effort=True)
    return True


def host_exec_granted(name: str) -> bool:
    """Whether the gateway recorded an owner-authenticated grant for *name*.

    The pod gate's authority. Unforgeable from the sandbox: the grant directory is
    sealed read-only and cannot be renamed around, and the marker is written only on an
    enable, an owner registration or the owner's yes on an app's grant card. A forged
    ``installed.json`` alone never produces one.

    A name that is not an app name (``_is_app_name``) is never granted.
    """
    if not _is_app_name(name):
        return False
    try:
        return _grant_path(name).is_file()
    except OSError:
        return False


class StopResult(enum.Enum):
    """What ``stop_backend_that_predates_marker`` did."""

    NOT_NEEDED = "not_needed"  # nothing of this gateway's own, spawned without the marker
    STOPPED = "stopped"  # confirmed: the record is gone
    REFUSED = "refused"  # the stop was refused: the record is still tracked


def stop_backend_that_predates_marker(name: str) -> StopResult:
    """Stop the backend this gateway started while the app held no owner-enable marker.

    That backend was spawned without the gateway origin (``started_without_marker``), so its
    audit rows go through its own writer and its signing key is readable; the next start
    reads the marker and comes up with the route and the key masked. Whoever wrote the
    marker since, the flag on the record says how the backend was spawned. The stop is bound
    to the record read here, so a record a concurrent start put in its place is never
    signalled, and it keeps the record tracked when it is refused, so no second backend
    starts beside the first. A listener the gateway only adopted, no record, a spawn still
    starting, and a gateway with no loopback origin are left as they are.

    Blocking: run it on a worker thread, and never under the app's record lock.
    """
    from kiro_crew.apps.backend import stop_app_backend
    from kiro_crew.apps.backend_runtime.tracking import app_lifecycle_lock, get_app_process
    from kiro_crew.apps.gateway_origin import loopback_gateway_origin
    from kiro_crew.apps.manager import get_app_manifest

    # Under the app's lifecycle lock: a stop or restart already in progress finishes first
    # (the slot is then empty, or the old record is back), and this reads what it left.
    with app_lifecycle_lock(name):
        record = get_app_process(name)
        if (
            record is None
            or record.proc is None
            or not record.started_without_marker
            or not host_exec_granted(name)
            or not loopback_gateway_origin()
        ):
            return StopResult.NOT_NEEDED
        manifest = get_app_manifest(name)
        health_path = manifest.backend.healthCheck if manifest else "/health"
        stopped = stop_app_backend(name, _expected=record, _retry_if_serving=health_path)
        if not stopped:
            return StopResult.REFUSED
        _scrub_retired_mcp_url(name, record.port)
        return StopResult.STOPPED


def _scrub_retired_mcp_url(name: str, port: int) -> None:
    """After a confirmed retirement, drop the dead HTTP MCP url the old backend registered.

    The replacement registers its own once it is healthy; if it never comes up (it exits
    during its first checks), nothing else would revisit the old entry and every session
    would connect to a port no one serves. This is the health watch's own demotion scrub
    (``_gate_mcp_registration(..., healthy=False)``): it pops the HTTP entry and keeps the
    app's stdio servers. Run under the registration lock, and only while nothing has
    published into the slot since: a successor's own registration is never touched.
    """
    from kiro_crew.apps.backend_runtime.registration import _gate_mcp_registration
    from kiro_crew.apps.backend_runtime.tracking import _health_reconcile_lock, _lock, _processes

    with _health_reconcile_lock:
        with _lock:
            if _processes.get(name) is not None:
                return
        _gate_mcp_registration(name, port, healthy=False)


def restart_backend_that_predates_marker(name: str) -> AppProcess | None:
    """Replace the backend that was spawned before *name* held its marker.

    Stops it (see ``stop_backend_that_predates_marker``) and starts the app again, so the
    new spawn reads the marker; returns the new record, or None when nothing started. The
    start is bound to the lifecycle generation this very stop produced (the stop reports it
    from under the lock that records it): a stop that lands after it, a disable or an
    uninstall, changes the generation, and then nothing starts. The marker is read again
    too. A stop that was not needed or was refused starts nothing. A failure is logged: the
    marker stands and the backend restarts on the next start. Blocking: run it on a worker
    thread, after the record lock is released.
    """
    from kiro_crew.apps.backend_runtime.tracking import (
        _lifecycle_generation,
        _lock,
        _stop_transition,
        app_lifecycle_lock,
    )

    _stop_transition.value = None
    try:
        # One operation: the stop to its confirmed exit and the replacement's start run under
        # the app's lifecycle lock, so no enable, crash restart, backstop or disable of this
        # app interleaves with them; each waits and then reads the state this leaves.
        with app_lifecycle_lock(name):
            if stop_backend_that_predates_marker(name) is not StopResult.STOPPED:
                return None
            transition = getattr(_stop_transition, "value", None)  # this thread's stop only
            if transition is None or not host_exec_granted(name):
                return None
            previous, ours = transition
            from kiro_crew import shutdown_event
            from kiro_crew.apps.backend import _start_app_backend, stop_app_backend

            try:
                # The final shutdown sweep waits for this lock: a replacement started now
                # would be stopped right after, but not before it served. Checked before the
                # spawn and again after it is published, as the crash restart does.
                if shutdown_event.is_set():
                    return None
                replacement = _start_app_backend(name, _untracked_at=ours)
                if replacement is not None and shutdown_event.is_set():
                    stop_app_backend(name, _expected=replacement)  # that exact replacement
                    return None
                return replacement
            finally:
                # This stop was not a deliberate one: a caller holding the generation it saw
                # before must not read it as a stop.
                with _lock:
                    if _lifecycle_generation.get(name) == ours:
                        _lifecycle_generation[name] = previous
    except Exception:  # noqa: BLE001 - the marker is written; the backend restarts later
        logger.warning("could not restart the backend of %r after its marker", name, exc_info=True)
    return None
