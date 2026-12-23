"""``ctx.hosts.pod*``: a pod of an app's checkout on a host the app launched (App Kit level 106).

``ctx.hosts`` (``apps/hosts_sdk.py``) lets an app launch and remove its own hosts. This
module adds what an agent needs to check an unfinished change on such a host: start a
pod of a commit there, read it, and let the owner open it. Behind the same grant
(``permissions.hosts``), with the same refusals and one Security Event Log row per call.

* **Only the app's hosts, only its pods.** The job id resolves through
  ``AppHostsSDK._own_job`` (``launched_by``), so the owner's instances and another app's
  hosts answer ``unknown_host``. The instance id, profile and region come from the job.
  The pods an app started are recorded on that job (``LaunchJob.app_pods``, under the
  launch lock); every verb but ``up`` refuses another name (``unknown_pod``).
* **A closed verb list and a fixed argv.** The app picks a verb from :data:`VERBS` and
  names a pod, and for ``up`` a checkout and a commit. Every value is checked before
  anything runs, and the host runs fixed commands built in core
  (``cloud/host_pod_scripts.py``, ``cloud/host_pod_job.py``).
* **Through the lane's transport.** A lane says on its descriptor what its hosts offer
  (``RemoteProvisioner.pod_transport``): nothing (``pods_unsupported``), ``run`` alone, or
  ``run`` and ``forward``. A lane without ``forward`` cannot take a bundle
  (``pod_send_unsupported``) or open a pod (``pod_open_unsupported``). Its engine hands
  out the ``PodTransport`` (``platform/interfaces_pods.py``; ``pod_transport``). Core writes every script and reads every answer, and bounds
  every call into the lane with its own timeout (``transport_timed_out``); whatever a lane
  raises fails the call as ``host_failed`` with the type name on the row. The built-in
  lane's transport is Run Command and Session Manager (``cloud/ec2_pod_transport.py``).
* **The commit travels as bytes.** ``up`` packs the checkout's commits that its upstream's
  default branch lacks (``cloud/host_pod_bundle.py``; the upstream's URL and branch come
  from the checkout's own git config, never from the app, and the host fetches the rest
  from it) and sends them over a port forward to a
  receiver the host's job runs on its loopback (``cloud/host_pod_transport.py``). No
  script carries a byte of it, or any secret.
* **Reads without a credential.** :func:`pod_api` sends GET or HEAD only, refuses the
  routes ``ctx.pods`` refuses, runs the host's own ``kirocrew pod api`` (which spends
  the pod's token on the host and scrubs it), and passes the answer through
  ``redacted_for_app``.
* **The pod-token rule.** :func:`pod_open` hands a sign-in link to the machine owner's
  own dashboard request alone (``pods_sdk.host_owner_refusal``), through a forward on a
  ``127.0.0.1`` port that closes after :data:`FORWARD_SECS`, on :func:`pod_close`, on
  ``down``, and when the host is asked to go (each removal pass closes them; a host that
  is ``removing`` takes no new pod call, and a confirmed removal empties ``app_pods``).
  The token never passes through a script: the host's handout gets only the SHA-256 of
  a one-time secret, and the secret and the token cross a second, short-lived forward
  (``host_pod_transport.fetch_token``).

Rows: ``hosts.pod.up``, ``hosts.pod.status``, ``hosts.pod.restart``, ``hosts.pod.down``,
``hosts.pod.logs``, ``hosts.pod.api``, ``hosts.pod.open`` and ``hosts.pod.close``, as
``app:<name>`` with source ``app_context``, naming the job, the pod and (for ``up``) the
commit, never a token. Open forwards live on the gateway's ``DashboardState``; nothing
here holds per-caller state.
"""

from __future__ import annotations

import asyncio
import atexit
import functools
import hashlib
import logging
import os
import random
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Optional, TypeVar

from kiro_crew.apps import host_pods_key as hpk
from kiro_crew.apps import host_pods_status_cache as status_cache
from kiro_crew.apps import hosts_sdk as hs

if TYPE_CHECKING:
    from kiro_crew.apps.hosts_sdk import AppHostsSDK

_T = TypeVar("_T")
logger = logging.getLogger(__name__)

#: The verbs :func:`pod` runs.
VERBS = ("up", "status", "restart", "down", "logs")
#: The most pods an app may have on one host.
MAX_PODS_PER_HOST = 3
#: The most open forwards an app may hold at once.
MAX_FORWARDS_PER_APP = 4
#: How long a forward :func:`pod_open` opened stays open: the pod token's lifetime.
FORWARD_SECS = 2 * 3600
#: The longest a pod's ``up`` job may stay in one phase on the host before the host job
#: fails it (``cloud/host_pod_job.PHASE_SECS``, its longest entry: ``provisioning``).
MAX_POD_PHASE_SECS = 1800
#: The most log lines :func:`pod` with ``logs`` returns.
MAX_LOG_LINES = 500

#: Refused: a verb not in :data:`VERBS`.
UNKNOWN_VERB = "unknown_verb"
#: Refused: no pod of that name was started on this host by this app.
UNKNOWN_POD = "unknown_pod"
#: Refused: the host is not up yet, or is being removed.
HOST_NOT_READY = "host_not_ready"
#: Refused: the host's lane carries no pods (its descriptor declares no ``pod_transport``).
PODS_UNSUPPORTED = "pods_unsupported"
#: Refused: the ``up`` needs a bundle sent, and the host's lane has no ``forward``.
POD_SEND_UNSUPPORTED = "pod_send_unsupported"
#: Refused: opening needs a ``forward``, and the host's lane has none.
POD_OPEN_UNSUPPORTED = "pod_open_unsupported"
#: Refused: the attached host's last preflight says it cannot run pods (nothing is sent).
HOST_CANNOT_RUN_PODS = "host_cannot_run_pods"
#: Refused: the app already has :data:`MAX_PODS_PER_HOST` pods on this host.
POD_LIMIT_REACHED = "pod_limit_reached"
#: Refused: an ``up`` of this pod is still running, or its forward is already opening.
POD_BUSY = "pod_busy"
#: Refused: the pod is not running, so there is nothing to open.
POD_NOT_UP = "pod_not_up"
#: The one method :func:`pod_api` sends to the pod, for a GET and a HEAD alike.
POD_READ_METHOD = "GET"
#: Refused: the app already holds :data:`MAX_FORWARDS_PER_APP` open forwards.
FORWARD_LIMIT_REACHED = "forward_limit_reached"

#: Keys of the host's ``pod status --json`` a status answer passes on when the host's
#: build prints them (a build may print none of them).
STATUS_PASS_KEYS = ("sign_in", "sign_in_problem", "backend", "not_enforced", "process")
#: What an ``up`` on an attached host says of the pod's sign-in when no key goes with it.
#: The pod there never reads the machine's own sign-in (its home is inside the host pods
#: folder, and an inherited key is dropped: ``host_pod_job_env.confined``); the key saved
#: for pods goes only as ``apps/host_pods_key.py`` says.
KEY_NOT_CARRIED = hpk.KEY_NOT_CARRIED
KEY_NOT_CARRIED_NOTE = hpk.KEY_NOT_CARRIED_NOTE
#: The most characters one passed-on status value may have once encoded.
_MAX_PASSED_CHARS = 4000

#: The host job's own pod name rule (``host_pod_job.NAME_RE``): no name ends in ``-token``.
_NAME_RE = re.compile(r"(?!.*-token\Z)[a-z0-9][a-z0-9-]{0,39}\Z")
_COMMIT_RE = re.compile(r"[0-9a-f]{40}\Z")
#: The job's codes that are refusals (nothing was done), and the code each becomes.
_HOST_REFUSALS = {"pod_busy": POD_BUSY, "invalid_argument": hs.INVALID_ARGUMENT}


#: The host's answers about the commits a bundle was cut against, each named in its detail:
#: ``bases_gone`` it does not keep them, ``bases_pending`` another job there is still
#: bringing them, ``bases_better`` it keeps these, which the bundle was not cut against.
_BASES_CODES = ("bases_gone", "bases_pending", "bases_better", "port_busy")
#: The most times one ``up`` builds and starts again after such an answer.
_MAX_UP_TRIES = 3
#: Seconds the ``start`` call may take: the host waits up to 60 for a pending base.
_START_WAIT_SECS = 150


class _BasesGone(Exception):
    """The host answered about the bundle's bases, or that the port asked for is taken
    (:data:`_BASES_CODES`); nothing started, so the caller tries again."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(code)
        self.code = code
        self.commits = tuple(c for c in detail.split(",") if _COMMIT_RE.match(c))


# ── checks ──


def _pod_name(value: Any, row: hs._Row) -> str:
    from kiro_crew.pod import runtime as rt

    if not isinstance(value, str) or not _NAME_RE.match(value):
        raise hs._refuse(
            row,
            hs.INVALID_ARGUMENT,
            "a pod name is 1 to 40 of a-z, 0-9 and -, and does not end in -token",
        )
    try:
        return rt.validate_new_name(value)
    except rt.PodError:
        raise hs._refuse(row, hs.INVALID_ARGUMENT, "the pod name is not a pod name") from None


def _checkout(value: Any, row: hs._Row) -> str:
    if not isinstance(value, str) or not value or "\x00" in value or not os.path.isabs(value):
        raise hs._refuse(row, hs.INVALID_ARGUMENT, "checkout is not an absolute path")
    return value


def _commit(value: Any, row: hs._Row) -> str:
    if not isinstance(value, str) or not _COMMIT_RE.match(value):
        raise hs._refuse(row, hs.INVALID_ARGUMENT, "commit is not 40 lowercase hex digits")
    return value


def _lines(value: Any, row: hs._Row) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_LOG_LINES:
        raise hs._refuse(row, hs.INVALID_ARGUMENT, f"lines is a whole number 1 to {MAX_LOG_LINES}")
    return value


def lane_pod_parts(provider_id: str) -> tuple[str, ...]:
    """What lane *provider_id*'s descriptor says its hosts offer pods. Blocking (the seam read).

    ``()`` for a lane the deployment does not offer, or one that declares nothing valid.
    """
    from kiro_crew.cloud.attach_engine import ATTACH_REMOTE_PROVISIONER
    from kiro_crew.platform.interfaces_pods import pod_parts
    from kiro_crew.platform.provisioner_listing import offered_provisioners

    if provider_id == ATTACH_REMOTE_PROVISIONER.id:
        return pod_parts(ATTACH_REMOTE_PROVISIONER.pod_transport)
    for lane in offered_provisioners():
        if lane.id == provider_id:
            return pod_parts(getattr(lane, "pod_transport", ()))
    return ()


def pods_offered(parts: tuple[str, ...]) -> Any:
    """What an app reads of *parts*: ``False``, or ``{"send", "open"}``."""
    from kiro_crew.platform.interfaces_pods import POD_FORWARD

    if not parts:
        return False
    return {"send": POD_FORWARD in parts, "open": POD_FORWARD in parts}


def _ready(job: Any, row: hs._Row, parts: tuple[str, ...]) -> None:
    """Refuse unless *job*'s lane carries pods and it is a finished, standing host.

    A host asked to go (``removal_requested_at``) is refused too, before the lane confirms
    it gone: its forwards are closed and no new pod call starts on it.
    """
    from kiro_crew.cloud import launch_job as lj

    if not parts:
        raise hs._refuse(row, PODS_UNSUPPORTED, "this host's lane carries no pods")
    from kiro_crew.cloud.attach_engine import is_attached

    if job.removed_at or job.removal_requested_at:
        raise hs._refuse(row, HOST_NOT_READY, "the host is being removed")
    standing = job.instance_id or (is_attached(job) and job.profile)
    if job.status != lj.DONE or not standing:
        raise hs._refuse(row, HOST_NOT_READY, f"the host is {job.status}")


def can_run_pods(job: Any) -> bool:
    """Whether an ``up`` may be tried on *job*: its lane carries pods, and on an attached host
    the last preflight passed. Blocking (the seam read)."""
    from kiro_crew.cloud.attach_engine import is_attached

    if not lane_pod_parts(job.provider_id):
        return False
    if not is_attached(job):
        return True
    preflight = (getattr(job, "attach", None) or {}).get("preflight")
    return isinstance(preflight, dict) and preflight.get("ok") is True


def _preflight_refusal(job: Any, row: hs._Row) -> None:
    """Refuse an ``up`` on an attached host whose last preflight says it cannot run pods."""
    from kiro_crew.cloud.attach_engine import is_attached

    if not is_attached(job) or can_run_pods(job):
        return
    preflight = (getattr(job, "attach", None) or {}).get("preflight")
    missing = preflight.get("missing") if isinstance(preflight, dict) else None
    said = " ".join(str(m) for m in missing) if isinstance(missing, list) and missing else ""
    raise hs._refuse(
        row,
        HOST_CANNOT_RUN_PODS,
        (said or "The host has not passed a preflight.")
        + " Fix it on the host, then check the host again.",
    )


def _own_pod(job: Any, name: str, row: hs._Row) -> None:
    if name not in job.app_pods:
        raise hs._refuse(row, UNKNOWN_POD)


# ── the job's pod list ──


def _pending_names(state: Any) -> set[tuple[str, str]]:
    """New names whose first up may still roll back its reservation."""
    names = getattr(state, "app_host_pod_pending_names", None)
    if names is None:
        names = state.app_host_pod_pending_names = set()
    return names


async def _reserve(state: Any, job_id: str, name: str, row: hs._Row) -> bool:
    """Record *name* on the job under the launch lock and mark it busy until the up ends;
    return whether the name was new (only a new one is rolled back on failure)."""
    hc = hs._hc()
    store = await hc._astore(state)
    async with hc._launch_lock(state):
        fresh = await asyncio.to_thread(store.get, job_id)
        if fresh is None:
            raise hs._refuse(row, hs.UNKNOWN_HOST)
        if fresh.removed_at or fresh.removal_requested_at:
            # A removal that started after the caller's ready check.
            raise hs._refuse(row, HOST_NOT_READY, "the host is being removed")
        pending = _pending_names(state)
        if (job_id, name) in pending:
            raise hs._refuse(row, POD_BUSY, "an up of this pod is still running")
        if name in fresh.app_pods:
            # A rebuild: a down meanwhile would leave the new commit's pod unowned.
            pending.add((job_id, name))
            return False
        if len(fresh.app_pods) >= MAX_PODS_PER_HOST:
            raise hs._refuse(row, POD_LIMIT_REACHED, f"at most {MAX_PODS_PER_HOST} pods a host")
        fresh.app_pods = [*fresh.app_pods, name]
        await asyncio.to_thread(store.save, fresh)
        pending.add((job_id, name))
        return True


async def _release(state: Any, job_id: str, name: str) -> None:
    """Drop *name* from the job's pod list under the launch lock."""
    hc = hs._hc()
    store = await hc._astore(state)
    async with hc._launch_lock(state):
        fresh = await asyncio.to_thread(store.get, job_id)
        if fresh is not None and name in fresh.app_pods:
            fresh.app_pods = [p for p in fresh.app_pods if p != name]
            await asyncio.to_thread(store.save, fresh)


# ── calls to the host ──


class RecipientChanged(Exception):
    """The next SSH call would address an account other than the one the owner attached."""


class AttachedTransport:
    """Check the saved recipient at each dispatch, including forwards opened after a build.

    Every call to an attached host goes through it: the pod verbs and the preflight."""

    def __init__(self, job: Any, transport: Any) -> None:
        from kiro_crew.cloud import host_pod_scripts

        self.job = job
        self.transport = transport
        self.job_files = getattr(transport, "job_files", host_pod_scripts.JOB_FILES)

    def _recipient(self) -> Any:
        if not hpk.recipient_matches(self.job):
            raise RecipientChanged
        return self.transport

    def run(self, script: str, *, timeout_secs: float) -> Any:
        return self._recipient().run(script, timeout_secs=timeout_secs)

    def forward(self, remote_port: int, *, local_port: int, ready_secs: float) -> Any:
        return self._recipient().forward(remote_port, local_port=local_port, ready_secs=ready_secs)


async def _transport(state: Any, job: Any, row: hs._Row) -> Any:
    """The ``PodTransport`` *job*'s lane hands out for its host; refuse a lane without one."""

    def make() -> Any:
        from kiro_crew.cloud import attach_engine

        attached = attach_engine.is_attached(job)
        if attached:
            engine: Any = attach_engine.engine_for_job(job)
        else:
            engine = hs._hc()._engine(state, job.provider_id)
        factory = getattr(engine, "pod_transport", None)
        if not callable(factory):
            return None
        lane = factory(
            instance_id=job.instance_id, tag=job.tag, profile=job.profile, region=job.region
        )
        return AttachedTransport(job, lane) if attached and lane is not None else lane

    try:
        transport = await asyncio.to_thread(make)
    except Exception as exc:  # noqa: BLE001 - a lane's failure is the call's failure
        raise hs._failed(row, exc) from None
    if transport is None:
        raise hs._refuse(row, PODS_UNSUPPORTED, "this host's lane carries no pods")
    return transport


def _lane_failed(row: hs._Row, exc: BaseException) -> hs.AppHostFailed | hs.AppHostRefused:
    """A call into the lane that failed: core's timeout by its code, else the type name."""
    from kiro_crew.cloud import host_pod_transport as tr

    if isinstance(exc, RecipientChanged):
        return hs._refuse(
            row, hpk.RECIPIENT_CHANGED, "Restore the attached SSH user, host and port."
        )
    if isinstance(exc, tr.TransportTimedOut):
        row.outcome, row.error = "failure", tr.TRANSPORT_TIMED_OUT
        return hs.AppHostFailed(f"{tr.TRANSPORT_TIMED_OUT}: {hs._redacted(str(exc))}")
    return hs._failed(row, exc)


async def _verb(
    transport: Any, verb: str, *args: str, row: hs._Row, wait: int = 90
) -> dict[str, Any]:
    """Run *verb* on the host; map the job's refusals and the lane's failures for the app."""
    from kiro_crew.cloud import host_pod_transport as tr

    try:
        return await asyncio.to_thread(tr.run_verb, transport, verb, *args, total_wait=wait)
    except tr.HostPodError as exc:
        if exc.code in _BASES_CODES:
            raise _BasesGone(exc.code, exc.detail) from None
        refusal = _HOST_REFUSALS.get(exc.code)
        if refusal:
            raise hs._refuse(row, refusal, hs._redacted(exc.detail)) from None
        row.outcome, row.error = "failure", exc.code
        raise hs.AppHostFailed(f"{exc.code}: {hs._redacted(exc.detail)}".rstrip(": ")) from None
    except Exception as exc:  # noqa: BLE001 - whatever the lane raised fails this call
        raise _lane_failed(row, exc) from None


def _resources(job_id: str, name: str, extra: str = "") -> str:
    return f"job={job_id} pod={name}" + (f" {extra}" if extra else "")


def _prepared(row: hs._Row, job_id: Any, name: Any) -> tuple[str, str]:
    """The host id and the pod name, checked, before anything else is read."""
    jid = hs._job_id(job_id, row)
    pod = _pod_name(name, row)
    row.resources = _resources(jid, pod)
    return jid, pod


def _attached_calls(state: Any) -> dict[asyncio.Task[Any], str]:
    """Admitted SDK calls; detach waits for this host's calls before its first cleanup."""
    calls = getattr(state, "app_host_pod_attached_calls", None)
    if calls is None:
        calls = state.app_host_pod_attached_calls = {}
    return calls


def admit_attached_call(state: Any, job_id: str) -> None:
    """Register the running task as a call to attached host *job_id*, before the caller
    reads the removal mark again: a detach either sees the task, and waits for it in
    :func:`close_job_forwards`, or has already shut admission. The task is the call's own."""
    task = asyncio.current_task()
    assert task is not None
    calls = _attached_calls(state)
    if task not in calls:
        calls[task] = job_id
        task.add_done_callback(calls.pop)


async def _host(
    sdk: "AppHostsSDK", row: hs._Row, jid: str, *, boots: bool = False
) -> tuple[Any, Any, Any, Any]:
    """The grant, the gateway state, the app's own ready host, its transport and its parts.

    On an attached host a pending removal of the pods' key runs first
    (``host_pods_key.pending_first``); a verb that boots a pod is refused while it fails.
    """
    from kiro_crew.cloud.attach_engine import is_attached

    await sdk._granted(row)
    state = sdk._state(row)
    job = await sdk._own_job(state, jid, row)
    parts = await asyncio.to_thread(lane_pod_parts, job.provider_id)
    _ready(job, row, parts)
    if is_attached(job):
        # _run_call gives each call its own task.
        admit_attached_call(state, jid)
        store = await hs._hc()._astore(state)
        job = await asyncio.to_thread(store.get, jid)
        if job is None or job.launched_by != sdk.app_name:
            raise hs._refuse(row, hs.UNKNOWN_HOST)
        _ready(job, row, parts)
        error = await hpk.pending_first(state, job)
        if error and boots:
            raise hs._refuse(
                row,
                hpk.KEY_REMOVE_FAILED,
                f"The pods' key could not be removed from this host ({error}); nothing was "
                "started. Check the host, then try again.",
            )
    return state, job, await _transport(state, job, row), parts


async def _run_call(sdk: "AppHostsSDK", row: hs._Row, body: Callable[[], Awaitable[_T]]) -> _T:
    """Run *body*, recording its outcome on *row*, and write the row."""
    from kiro_crew.dashboard.chat_utils_awaits import run_to_completion

    async def audited() -> _T:
        try:
            result = await body()
            row.outcome = "allowed"
            return result
        except (hs.AppHostRefused, hs.AppHostFailed):
            raise
        except Exception as exc:  # noqa: BLE001 - an unforeseen failure is still one row
            raise hs._failed(row, exc) from None
        finally:
            await sdk._finish(row)

    return await run_to_completion(audited())


# ── pod ──


async def pod(
    sdk: "AppHostsSDK",
    job_id: Any,
    verb: Any,
    name: Any,
    *,
    checkout: Any = "",
    commit: Any = "",
    lines: Any = 50,
    fetch_bases: Any = False,
) -> dict[str, Any]:
    """Run *verb* of :data:`VERBS` for pod *name* on host *job_id*; see the module text."""
    shown = verb if isinstance(verb, str) and verb in VERBS else "<invalid>"
    row = hs._Row(f"hosts.pod.{shown}", "job=<invalid>")

    async def body() -> dict[str, Any]:
        if shown == "<invalid>":
            raise hs._refuse(row, UNKNOWN_VERB, f"verbs are {', '.join(VERBS)}")
        jid, pod_name = _prepared(row, job_id, name)
        if verb == "up":
            path, sha = _checkout(checkout, row), _commit(commit, row)
            if not isinstance(fetch_bases, bool):
                raise hs._refuse(row, hs.INVALID_ARGUMENT, "fetch_bases is True or False")
            row.resources = _resources(jid, pod_name, f"commit={sha[:12]}")
            state, job, lane, parts = await _host(sdk, row, jid, boots=True)
            _preflight_refusal(job, row)
            status_cache.forget(state, jid, pod_name)
            try:
                return await _up(
                    state, job, lane, pod_name, path, sha, row, fetch_bases=fetch_bases, parts=parts
                )
            finally:
                status_cache.forget(state, jid, pod_name)
        count = _lines(lines, row) if verb == "logs" else 0
        state, job, lane, _parts = await _host(sdk, row, jid, boots=verb == "restart")
        _own_pod(job, pod_name, row)
        if verb in ("down", "restart") and (jid, pod_name) in _pending_names(state):
            # An up, a down or a restart of this pod still runs: one at a time, so a reply
            # that lands late cannot undo what the next one recorded.
            raise hs._refuse(row, POD_BUSY, "an up or a down of this pod is still running")
        if verb in ("down", "restart") and (sdk.app_name, jid, pod_name) in _opening(state):
            # An open in flight would publish a forward after this down's cleanup.
            raise hs._refuse(row, POD_BUSY, "an open of this pod is still running")
        if verb == "status":
            answer = status_cache.read(state, jid, pod_name)
            if answer is None:
                generation = status_cache.generation(state, jid, pod_name)
                answer = await _verb(lane, "status", pod_name, row=row)
                keep = status_cache.keep_secs(lane, answer)
                status_cache.remember(state, jid, pod_name, answer, keep, observed=generation)
            view = _status_view(jid, pod_name, answer)
            from kiro_crew.cloud.attach_engine import is_attached

            if is_attached(job):
                view.update(hpk.status_sign_in(answer))
                if hpk.awaits_pack(answer) and not hpk.delivering(state, jid, pod_name):
                    # A gateway that restarted while the host waits: watch it again.
                    hpk.start_delivery(state, job, pod_name)
            return view
        if verb in ("restart", "down"):
            # A kept status answer is about the pod before this call changed it.
            status_cache.forget(state, jid, pod_name)
        if verb == "restart":
            busy = _pending_names(state)
            busy.add((jid, pod_name))
            try:
                answer = await _verb(lane, "restart", pod_name, row=row, wait=240)
            finally:
                busy.discard((jid, pod_name))
            status_cache.forget(state, jid, pod_name)
            fields = _pod_fields(_dict(answer.get("pod")))
            if fields["status"] == "up" and fields["health"] != 200:
                fields["status"] = "starting"
            return {"job_id": jid, "name": pod_name, **fields}
        if verb == "logs":
            answer = await _verb(lane, "logs", pod_name, str(count), row=row)
            return {
                "job_id": jid,
                "name": pod_name,
                "pod_log": hs._redacted(str(answer.get("pod_log") or "")),
                "job_log": hs._redacted(str(answer.get("job_log") or "")),
            }
        busy = _pending_names(state)
        busy.add((jid, pod_name))
        try:
            await close_forward(state, sdk.app_name, jid, pod_name)
            answer = await _verb(lane, "down", pod_name, row=row, wait=300)
            status_cache.forget(state, jid, pod_name)
            await _release(state, jid, pod_name)
        finally:
            busy.discard((jid, pod_name))
        return {"job_id": jid, "name": pod_name, "outcome": str(answer.get("outcome") or "")}

    return await _run_call(sdk, row, body)


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _pod_fields(doc: dict[str, Any]) -> dict[str, Any]:
    port = doc.get("port")
    health = doc.get("health")
    return {
        "status": str(doc.get("status") or "down"),
        "port": port if isinstance(port, int) and not isinstance(port, bool) else 0,
        "health": health if isinstance(health, int) and not isinstance(health, bool) else 0,
    }


def _passed(value: Any) -> Any:
    """*value* with every string redacted, or ``None`` when it is not plain JSON or too big."""
    import json

    def scrub(item: Any) -> Any:
        if isinstance(item, str):
            return hs._redacted(item)
        if isinstance(item, list):
            return [scrub(v) for v in item]
        if isinstance(item, dict):
            return {str(k): scrub(v) for k, v in item.items()}
        return item

    try:
        clean = scrub(value)
        size = len(json.dumps(clean))
    except (TypeError, ValueError, RecursionError):
        return None
    return clean if size <= _MAX_PASSED_CHARS else None


def _epoch(value: Any) -> float:
    """*value* as epoch seconds, or ``0.0`` when it is not a finite non-negative number."""
    import math

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return float(value) if math.isfinite(value) and value >= 0 else 0.0


def _status_view(jid: str, name: str, answer: dict[str, Any]) -> dict[str, Any]:
    pod_doc = _dict(answer.get("pod"))
    view = {
        "job_id": jid,
        "name": name,
        "phase": str(answer.get("phase") or ""),
        "commit": str(answer.get("commit") or ""),
        "job_running": answer.get("job_running") is True,
        "error": hs._redacted(str(answer.get("error") or "")),
        "log_tail": hs._redacted(str(answer.get("log_tail") or "")),
        "phase_since": _epoch(answer.get("phase_since")),
        "updated_at": _epoch(answer.get("updated_at")),
        **_pod_fields(pod_doc),
    }
    for key in STATUS_PASS_KEYS:
        if key in pod_doc:
            view[key] = _passed(pod_doc[key])
    return view


async def _remember_sent(
    state: Any, job_id: str, commit: str = "", *, forget: tuple = (), add: tuple = ()
) -> list:
    """Record *commit* and *add* as kept on host *job_id*, drop *forget*; return the list.

    ``LaunchJob.app_pod_tips`` is a hint kept on the gateway; the host's refs are the truth.
    A bundle cut against one of them names it to the host, which refuses ``bases_gone``
    unless it keeps it. Only a commit the host said it does not keep is ever dropped
    (*forget*); one it is still bringing (``bases_pending``) stays.
    """
    from kiro_crew.cloud import host_pod_bundle as hb

    hc = hs._hc()
    store = await hc._astore(state)
    async with hc._launch_lock(state):
        fresh = await asyncio.to_thread(store.get, job_id)
        if fresh is None:
            return []
        new = tuple(c for c in (*add, commit) if c)
        tips = [c for c in fresh.app_pod_tips if c not in new and c not in forget]
        fresh.app_pod_tips = (tips + list(new))[-hb.MAX_SENT_BASES :]
        await asyncio.to_thread(store.save, fresh)
        return list(fresh.app_pod_tips)


async def _up(
    state: Any,
    job: Any,
    lane: Any,
    name: str,
    checkout: str,
    commit: str,
    row: hs._Row,
    *,
    fetch_bases: bool = False,
    parts: tuple[str, ...] = ("run", "forward"),
) -> dict:
    from kiro_crew.cloud import host_pod_bundle as hb
    from kiro_crew.cloud import host_pod_scripts as hps
    from kiro_crew.cloud import host_pod_transport as tr
    from kiro_crew.cloud import host_pod_upstream as hpu
    from kiro_crew.cloud.attach_engine import is_attached
    from kiro_crew.platform.interfaces_pods import POD_FORWARD

    attached = is_attached(job)
    carry = await asyncio.to_thread(hpk.carry, job) if attached else None
    timings: dict[str, float] = {}
    tips = [c for c in job.app_pod_tips if _COMMIT_RE.match(c)]
    skip: set[str] = set()
    added = await _reserve(state, job.id, name, row)
    try:
        port = random.SystemRandom().randint(*tr.RECEIVER_PORTS)
        for attempt in range(1, _MAX_UP_TRIES + 1):
            clock = time.monotonic()
            try:
                bundle = await asyncio.to_thread(
                    functools.partial(
                        hb.build,
                        sent=tuple(c for c in tips if c not in skip),
                        fetch_bases=fetch_bases,
                    ),
                    checkout,
                    commit,
                )
            except hb.BundleRefused as exc:
                raise hs._refuse(row, exc.code, hs._redacted(exc.detail)) from None
            timings["build"] = round(timings.get("build", 0) + time.monotonic() - clock, 1)
            if bundle.mode == "bundle" and POD_FORWARD not in parts:
                raise hs._refuse(
                    row,
                    POD_SEND_UNSUPPORTED,
                    "this host's lane cannot send a bundle: up a commit the host can fetch",
                )
            clock = time.monotonic()
            try:
                # The host checks the commits the bundle was cut against, whether it keeps
                # the commit itself and which of ``asks`` it keeps, all in this one call.
                answer = await _verb(
                    lane,
                    "start",
                    name,
                    commit,
                    "bundle" if bundle.mode == "bundle" else "github",
                    str(port if bundle.mode == "bundle" else 0),
                    str(len(bundle.data)),
                    bundle.sha256 or "-",
                    bundle.upstream_url or hps.REPO_URL,
                    ",".join(bundle.bases) or "-",
                    bundle.branch or "main",
                    ",".join(bundle.asks) or "-",
                    "key" if carry is not None and carry.send else "-",
                    row=row,
                    wait=_START_WAIT_SECS,
                )
            except _BasesGone as exc:
                named = exc.commits or bundle.bases
                if attempt == _MAX_UP_TRIES:
                    row.outcome, row.error = "failure", exc.code
                    raise hs.AppHostFailed(
                        f"{exc.code}: the host could not take what this up was cut against"
                    ) from None
                if exc.code == "port_busy":
                    # The host's receiver port is taken: the next try picks another.
                    port = random.SystemRandom().randint(*tr.RECEIVER_PORTS)
                elif exc.code == "bases_gone":
                    tips = await _remember_sent(state, job.id, forget=tuple(named))
                elif exc.code == "bases_better":
                    tips = await _remember_sent(state, job.id, add=tuple(named))
                    skip.difference_update(named)
                else:
                    skip.update(named)
                continue
            finally:
                timings["start"] = round(timings.get("start", 0) + time.monotonic() - clock, 1)
            break
        outcome = str(answer.get("outcome") or "")
        if outcome != "already_running":
            # The pod is rebuilt or started: an open link to it would reach nothing. A pod
            # left running keeps the owner's open link.
            await close_forward(state, job.launched_by, job.id, name)
        held = outcome == "already_running" or answer.get("mode") == "present"
        if bundle.mode == "bundle" and not held:
            clock = time.monotonic()
            try:
                await asyncio.to_thread(tr.send_bundle, lane, port, bundle.data)
            except Exception as exc:  # noqa: BLE001 - whatever the lane raised fails the up
                raise _lane_failed(row, exc) from None
            timings["send"] = round(time.monotonic() - clock, 1)
            await _remember_sent(state, job.id, commit)
        elif held and bundle.mode == "bundle":
            await _remember_sent(state, job.id, commit)
    except BaseException as exc:
        if added and not (isinstance(exc, hs.AppHostRefused) and exc.code == POD_BUSY):
            await _release(state, job.id, name)
        raise
    finally:
        _pending_names(state).discard((job.id, name))
    mode = "present" if held else bundle.mode
    sent = 0 if held else len(bundle.data)
    fill = hb.checked_fill(bundle.fill) if bundle.mode == "bundle" else None
    logger.info(
        "host pod up job=%s pod=%s mode=%s outcome=%s pack=%s bytes=%d bases=%d timings=%s",
        job.id,
        name,
        mode,
        outcome or "-",
        bundle.pack or "-",
        sent,
        len(bundle.bases),
        timings,
    )
    view = {
        "job_id": job.id,
        "name": name,
        "commit": commit,
        "mode": mode,
        "outcome": outcome or "starting",
        "pack": "" if held else bundle.pack,
        "sent_bytes": sent,
        "cut_against": [] if held else list(bundle.bases),
        "pack_note": "" if held else hs._redacted(bundle.note),
        # The note's command as data, never through the redactor (its masks match every
        # 40-hex object id): only ids and a remote name from this gateway's own git reads.
        **({} if held or fill is None else {"fill": fill}),
        "upstream": hpu.shown(bundle.upstream_url or hps.REPO_URL),
        "branch": bundle.branch or "main",
        "timings": timings,
        "phase": ("fetching" if mode == "bundle" else str(answer.get("phase") or "")),
    }
    if outcome == "rebuilding":
        previous = str(answer.get("previous_commit") or "")
        view["previous_commit"] = previous if _COMMIT_RE.match(previous) else ""
    if outcome == "already_running":
        view.update(_pod_fields(_dict(answer.get("pod"))))
    if carry is not None:
        view.update(_up_sign_in(state, job, name, carry, outcome, answer))
    return view


def _up_sign_in(
    state: Any, job: Any, name: str, carry: "hpk.Carry", outcome: str, answer: dict
) -> dict[str, Any]:
    """What an ``up`` on an attached host says of the pods' key, and its delivery started."""
    if outcome == "already_running":
        # Nothing restarts: the pod runs with what its own wait delivered, read as its
        # ``status`` reads it; another pod's key on the host does not sign this one in,
        # and a key withdrawn since it arrived reads as signed out.
        seen = hpk.status_sign_in(answer)
        if seen["key_delivered"] is True or seen["sign_in_note"] == hpk.KEY_WITHDRAWN_NOTE:
            return {k: seen[k] for k in ("key_delivered", "sign_in_code", "sign_in_note")}
        if carry.send:
            return {
                "key_delivered": False,
                "sign_in_code": hpk.KEY_NOT_CARRIED,
                "sign_in_note": hpk.KEY_NOT_CARRIED_NOTE,
            }
        return {"key_delivered": False, "sign_in_code": carry.code, "sign_in_note": carry.note}
    if carry.send:
        hpk.start_delivery(state, job, name)
    return {"key_delivered": False, "sign_in_code": carry.code, "sign_in_note": carry.note}


# ── the pod's API ──


async def pod_api(
    sdk: "AppHostsSDK", job_id: Any, name: Any, method: Any, path: Any, body: Any = None
) -> dict[str, Any]:
    """One GET or HEAD to pod *name*'s API on host *job_id*: ``{"status", "body"}``."""
    from kiro_crew.apps import pods_sdk
    from kiro_crew.cloud import host_pod_scripts as hps
    from kiro_crew.dashboard.instance_pane_route_class import (
        is_credential_route,
        is_owner_only_read,
    )
    from kiro_crew.pod import runtime as rt

    verb = method if type(method) is str else ""
    row = hs._Row("hosts.pod.api", "job=<invalid>")

    async def call() -> dict[str, Any]:
        jid, pod_name = _prepared(row, job_id, name)
        if verb not in pods_sdk.READ_METHODS:
            raise hs._refuse(row, pods_sdk.WRITE_NOT_ALLOWED)
        if not isinstance(path, str):
            raise hs._refuse(row, hs.INVALID_ARGUMENT, "the path is not a string")
        try:
            normalized = rt.api_path(path)
        except rt.PodError as exc:
            raise hs._refuse(row, hs.INVALID_ARGUMENT, str(exc)) from None
        recorded = normalized.split("?", 1)[0][: pods_sdk.MAX_RECORDED_PATH_CHARS]
        row.resources = _resources(jid, pod_name, f"method={verb} path={recorded}")
        if not hps.API_PATH.match(normalized):
            raise hs._refuse(row, hs.INVALID_ARGUMENT, "the path holds a character not allowed")
        if body is not None:
            raise hs._refuse(row, hs.INVALID_ARGUMENT, "a read carries no body")
        if is_credential_route(verb, normalized) or is_owner_only_read(verb, normalized):
            raise hs._refuse(row, pods_sdk.CREDENTIAL_ROUTE)
        _state, job, lane, _parts = await _host(sdk, row, jid)
        _own_pod(job, pod_name, row)
        # The pod sees GET for either read, as on the local path (``pods_sdk.api``): a
        # handler a GET route serves may take HEAD as its write. A HEAD's body is dropped.
        answer = await _verb(lane, "api", pod_name, POD_READ_METHOD, normalized, row=row)
        status = answer.get("status")
        status = status if isinstance(status, int) and not isinstance(status, bool) else 0
        row.resources = _resources(jid, pod_name, f"method={verb} path={recorded} status={status}")
        from kiro_crew.apps.app_redaction import redacted_for_app

        text = "" if verb == "HEAD" else redacted_for_app(str(answer.get("body") or ""))
        return {"status": status, "body": text}

    return await _run_call(sdk, row, call)


# ── the owner's browser ──


class _Forward:
    """One open forward for the owner's browser, and how it closes."""

    def __init__(self, forward: Any, local_port: int, expires_at: float) -> None:
        self.forward = forward
        self.local_port = local_port
        self.expires_at = expires_at
        self.timer: Optional[asyncio.TimerHandle] = None
        self.at_exit: Callable[[], None] = lambda: _kill(forward)


def _kill(forward: Any) -> None:
    from kiro_crew.cloud import host_pod_transport as tr

    tr.close_forward(forward)


def _forwards(state: Any) -> dict[tuple[str, str, str], _Forward]:
    table = getattr(state, "app_host_pod_forwards", None)
    if not isinstance(table, dict):
        table = {}
        state.app_host_pod_forwards = table
    return table


async def close_forward(
    state: Any, app: str, job_id: str, name: str, *, expected: Optional[_Forward] = None
) -> bool:
    """Close the forward of *app*'s pod *name* on host *job_id*; return whether one was open."""
    key = (app, job_id, name)
    table = _forwards(state)
    if expected is not None and table.get(key) is not expected:
        return False
    entry = table.pop(key, None)
    if entry is None:
        return False
    if entry.timer is not None:
        entry.timer.cancel()
    atexit.unregister(entry.at_exit)
    await asyncio.to_thread(_kill, entry.forward)
    return True


async def close_job_forwards(state: Any, job_id: str) -> None:
    """Drain admitted calls to the attachment, then close all forwards to *job_id*."""
    active = [task for task, jid in _attached_calls(state).items() if jid == job_id]
    if active:
        await asyncio.wait(active)
    for app, jid, name in [key for key in _forwards(state) if key[1] == job_id]:
        await close_forward(state, app, jid, name)


async def pod_open(sdk: "AppHostsSDK", job_id: Any, name: Any, *, request: Any) -> dict[str, Any]:
    """Open pod *name* for the machine owner's own *request*: ``{"url", "local_port", "expires_at"}``."""
    from kiro_crew.apps import pods_sdk
    from kiro_crew.platform.interfaces_pods import POD_FORWARD

    row = hs._Row("hosts.pod.open", "job=<invalid>")
    app = sdk.app_name

    async def call() -> dict[str, Any]:
        jid, pod_name = _prepared(row, job_id, name)
        state, job, lane, parts = await _host(sdk, row, jid)
        _own_pod(job, pod_name, row)
        if POD_FORWARD not in parts:
            raise hs._refuse(row, POD_OPEN_UNSUPPORTED, "this host's lane carries no forwards")
        code = await pods_sdk.host_owner_refusal(request, f"{app}.host_pod_open")
        if code:
            raise hs._refuse(row, code)
        key = (app, jid, pod_name)
        pending = _opening(state)
        if key in pending:
            raise hs._refuse(row, POD_BUSY, "an open of this pod is still running")
        held = {k for k in _forwards(state).keys() | pending if k[0] == app and k != key}
        if len(held) >= MAX_FORWARDS_PER_APP:
            raise hs._refuse(row, FORWARD_LIMIT_REACHED, f"at most {MAX_FORWARDS_PER_APP} open")
        pending.add(key)
        try:
            return await _open(state, key, lane, row)
        finally:
            pending.remove(key)

    return await _run_call(sdk, row, call)


def _opening(state: Any) -> set[tuple[str, str, str]]:
    """``(app, job_id, name)`` of each ``pod_open`` still running."""
    pending = getattr(state, "app_host_pod_opening", None)
    if pending is None:
        pending = state.app_host_pod_opening = set()
    return pending


async def _still_open(state: Any, jid: str, pod_name: str) -> bool:
    """Whether host *jid* still stands and still owns *pod_name*, read afresh."""
    store = await hs._hc()._astore(state)
    fresh = await asyncio.to_thread(store.get, jid)
    return bool(
        fresh is not None
        and not fresh.removed_at
        and not fresh.removal_requested_at
        and pod_name in fresh.app_pods
    )


async def _open(state: Any, key: tuple[str, str, str], lane: Any, row: hs._Row) -> dict[str, Any]:
    from kiro_crew.cloud import host_pod_transport as tr

    app, jid, pod_name = key
    where = await _verb(lane, "url", pod_name, row=row)
    port = where.get("port")
    if where.get("status") != "up" or not isinstance(port, int) or not 0 < port < 65536:
        raise hs._refuse(row, POD_NOT_UP)
    await close_forward(state, app, jid, pod_name)
    try:
        forward, local_port = await asyncio.to_thread(tr.open_forward, lane, port)
    except Exception as exc:  # noqa: BLE001 - whatever the lane raised fails the open
        raise _lane_failed(row, exc) from None
    try:
        token = await _take_token(lane, pod_name, row)
        if not await _still_open(state, jid, pod_name):
            # The host's removal started, or the pod went, while the token was handed out.
            raise hs._refuse(row, HOST_NOT_READY, "the host or the pod went while it opened")
    except BaseException:
        await asyncio.to_thread(_kill, forward)
        raise
    entry = _Forward(forward, local_port, time.time() + FORWARD_SECS)
    _forwards(state)[key] = entry
    atexit.register(entry.at_exit)
    loop = asyncio.get_running_loop()
    entry.timer = loop.call_later(
        FORWARD_SECS,
        lambda: loop.create_task(close_forward(state, *key, expected=entry)),
    )
    row.resources = _resources(jid, pod_name, f"local_port={local_port}")
    return {
        "url": f"http://{tr.LOOPBACK}:{local_port}/?token={token}",
        "local_port": local_port,
        "expires_at": entry.expires_at,
    }


async def _take_token(lane: Any, name: str, row: hs._Row) -> str:
    """The pod's sign-in token, carried by a forward and never by a script.

    The host's handout is started with the SHA-256 of a one-time secret, which is all the
    script (and whatever the lane keeps of it) holds; the secret goes to the handout over
    a forward, and the token comes back on it. The secret lives in this call only.
    """
    from kiro_crew.cloud import host_pod_transport as tr

    secret = secrets.token_hex(32)
    digest = hashlib.sha256(secret.encode("ascii")).hexdigest()
    low, high = tr.HANDOUT_PORTS
    for attempt in range(1, _MAX_UP_TRIES + 1):
        port = random.SystemRandom().randint(low, high)
        try:
            await _verb(lane, "handout", name, str(port), digest, row=row)
            break
        except _BasesGone as exc:
            # Only ``port_busy`` reaches here for a handout: the next try picks another port.
            if attempt == _MAX_UP_TRIES:
                row.outcome, row.error = "failure", exc.code
                raise hs.AppHostFailed(f"{exc.code}: no free handout port on the host") from None
    try:
        return await asyncio.to_thread(tr.fetch_token, lane, port, secret)
    except Exception as exc:  # noqa: BLE001 - whatever the lane raised fails the open
        raise _lane_failed(row, exc) from None


async def pod_close(sdk: "AppHostsSDK", job_id: Any, name: Any) -> dict[str, Any]:
    """Close the forward :func:`pod_open` opened for pod *name*: ``{"closed": bool}``."""
    row = hs._Row("hosts.pod.close", "job=<invalid>")

    async def call() -> dict[str, Any]:
        jid, pod_name = _prepared(row, job_id, name)
        await sdk._granted(row)
        state = sdk._state(row)
        await sdk._own_job(state, jid, row)
        return {"closed": await close_forward(state, sdk.app_name, jid, pod_name)}

    return await _run_call(sdk, row, call)


__all__ = [
    "FORWARD_LIMIT_REACHED",
    "FORWARD_SECS",
    "HOST_CANNOT_RUN_PODS",
    "HOST_NOT_READY",
    "KEY_NOT_CARRIED",
    "KEY_NOT_CARRIED_NOTE",
    "MAX_FORWARDS_PER_APP",
    "MAX_LOG_LINES",
    "MAX_PODS_PER_HOST",
    "MAX_POD_PHASE_SECS",
    "PODS_UNSUPPORTED",
    "POD_OPEN_UNSUPPORTED",
    "POD_SEND_UNSUPPORTED",
    "STATUS_PASS_KEYS",
    "POD_BUSY",
    "POD_LIMIT_REACHED",
    "POD_NOT_UP",
    "UNKNOWN_POD",
    "UNKNOWN_VERB",
    "VERBS",
    "AttachedTransport",
    "RecipientChanged",
    "admit_attached_call",
    "can_run_pods",
    "close_forward",
    "close_job_forwards",
    "lane_pod_parts",
    "pod",
    "pod_api",
    "pod_close",
    "pod_open",
    "pods_offered",
]
