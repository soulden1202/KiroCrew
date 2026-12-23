"""The pods' Kiro API key on a machine attached for an app: when it goes, and when it leaves.

A pod on an attached machine never reads that machine's own sign-in
(``host_pod_job_env.confined``). It signs in with the key saved for pods
(``POD_KIRO_API_KEY``) only when all three hold at the ``up``:

* pods sign in with that key (``pods.sign_in`` is ``api_key``) and a key the Settings form
  accepts is saved (``pod_key_seam.pod_key_to_send``);
* the owner acknowledged, for that host, the attach sentence that says a pod there receives
  the key (``attach_engine.ATTACH_KEY_NOTICE``): an attach, or a ``host.check`` with
  ``acknowledged: true``, made while pods used the key, on a page that echoed that sentence
  or on a card or channel the owner answered (``LaunchJob.attach["key_acknowledged"]``);
* the host is attached (a launched host gets the key with its own sign-in,
  ``cloud/launch_api_key.py``).

Then the ``up`` starts the host job with ``KEY`` set, and :func:`start_delivery` runs on the
gateway: it reads the pod's ``status`` every :data:`POLL_SECS` until the job waits in
``key_wait`` (``host_pod_job_key``), checks the three again, seals a pod pack to the receive
key the host printed (``api_key_seal.pod_pack``, bound to the job's run, the pod and that
key) and sends it with the ``key`` verb on the script's standard input. A wait nobody
answers ends after 90 seconds (``host_pod_job.PHASE_SECS["key_wait"]``) and the pod starts
signed out.

The key leaves every attached host again when pods stop using it: after a pod sign-in
change that leaves no key to send, :func:`remove_everywhere` marks each host that may hold
one ``key_remove_pending`` and runs ``key_remove`` on them at once; a host that cannot be
reached keeps the mark, with its last error, and :func:`pending_first` runs the removal
before anything else on its next pod verb or check (``up`` and ``restart`` are refused
``pod_key_remove_failed`` while it fails). Every detach runs it too
(``hosts_attach.detach``).

The key is never logged, written to a row or put in an answer; the rows
(``hosts.pod.key``, ``hosts.pod.key_remove``) name the job, the pod and the outcome.
Delivery tasks live on the gateway's ``DashboardState``; nothing here holds per-caller state.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, NamedTuple

logger = logging.getLogger(__name__)

#: What an ``up`` and a ``status`` on an attached host say of the pod's sign-in.
KEY_PENDING = "pod_key_pending"
KEY_NOT_CARRIED = "pod_key_not_carried"
KEY_NOT_ACKNOWLEDGED = "pod_key_not_acknowledged"
#: Refused: booting a pod while the host's pending removal of the key still fails.
KEY_REMOVE_FAILED = "pod_key_remove_failed"
MODE_UNREADABLE_NOTE = "Could not read the saved pod sign-in mode."
#: The saved SSH destination cannot be verified as the attached account.
RECIPIENT_CHANGED = "pod_key_recipient_changed"
RECIPIENT_NOTE = (
    "Could not verify the original SSH user, host and port. Restore the attached "
    "destination for key removal; attach a different destination separately."
)
#: The host job's code for a ``key_wait`` that ended without a pack.
KEY_WAIT_TIMED_OUT = "key_wait_timed_out"
#: The host job's refusal of a key verb while another holds the key lock (a pod's boot).
KEY_BUSY = "key_busy"

KEY_NOT_CARRIED_NOTE = (
    "No Kiro API key was carried to this machine, so the pod starts signed out. It never "
    "uses this machine's own Kiro Crew sign-in."
)
KEY_PENDING_NOTE = (
    "The Kiro API key saved for pods goes to this machine, sealed, when the pod is ready "
    "for it; status says whether it arrived. It never uses this machine's own sign-in."
)
KEY_NOT_ACKNOWLEDGED_NOTE = (
    "Pods sign in with the Kiro API key saved for them, but the owner has not read that "
    "this machine receives it, so the pod starts signed out. Ask for host.check with "
    "acknowledged: true: the owner reads that sentence first."
)
KEY_DELIVERED_NOTE = "The pod signs in with the Kiro API key saved for pods."
KEY_WITHDRAWN_NOTE = (
    "The Kiro API key saved for pods was taken off this machine, so the pod runs signed "
    "out. It never uses this machine's own Kiro Crew sign-in."
)

#: Seconds between two ``status`` reads while the host job is not yet waiting.
POLL_SECS = 10.0
#: The longest a delivery watches one ``up`` (the host job's own ``JOB_MAX_SECS``).
DELIVER_SECS = 3600.0
#: The wait core gives the ``key`` and ``key_remove`` verbs.
KEY_VERB_SECS = 60
#: The host job's phases before ``key_wait``; any other phase ends a delivery.
_BEFORE_WAIT = ("starting", "receiving", "fetching", "provisioning")
_RUN_RE = re.compile(r"[0-9a-f]{32}\Z")
_PUBLIC_RE = re.compile(r"[A-Za-z0-9_-]{43}\Z")
#: The host's refusal of a pack for a wait that is closed (``host_pod_job_key``).
_NOT_WAITING = "key_not_waiting"
#: The most characters of a failed removal's error the record keeps.
_ERROR_CHARS = 300


class Carry(NamedTuple):
    """Whether an ``up`` carries the key, and what its answer says (code and note)."""

    send: bool
    code: str
    note: str


def _facts(job: Any) -> dict:
    facts = getattr(job, "attach", None)
    return facts if isinstance(facts, dict) else {}


def saved_key_mode() -> bool | None:
    """Whether the saved mode is ``api_key``, or ``None`` if it cannot be read. Blocking."""
    from kiro_crew.cloud import pod_key_seam

    pods = pod_key_seam._pod_sign_in()
    if pods is None:
        return None
    try:
        return pods.saved_mode() == pod_key_seam.POD_MODE_API_KEY
    except Exception:  # noqa: BLE001 - an unread mode is not a confirmed withdrawal
        return None


def pods_use_key() -> bool:
    return saved_key_mode() is True


def recipient_matches(job: Any) -> bool:
    """Whether the owner's SSH destination still names the attached account. Blocking."""
    from kiro_crew.cloud import attach_engine as ae
    from kiro_crew.cloud import ssh_pod_transport as st
    from kiro_crew.platform.interfaces_pods import PodTransportError

    facts = _facts(job)
    if not facts.get("user") or not facts.get("hostname"):
        return False
    try:
        seen = st.read_config(job.profile, ae.attach_port(job))
    except (OSError, PodTransportError):
        return False
    port = facts.get("resolved_port") or ae.attach_port(job)
    return (
        seen.user == facts["user"]
        and seen.hostname.lower() == facts["hostname"].lower()
        and (not port or seen.port == port)
    )


def carry(job: Any) -> Carry:
    """What an ``up`` on attached host *job* does with the pods' key. Blocking."""
    from kiro_crew.cloud import pod_key_seam

    if not pod_key_seam.has_pod_key_to_send():
        return Carry(False, KEY_NOT_CARRIED, KEY_NOT_CARRIED_NOTE)
    if _facts(job).get("key_acknowledged") is not True:
        return Carry(False, KEY_NOT_ACKNOWLEDGED, KEY_NOT_ACKNOWLEDGED_NOTE)
    if not recipient_matches(job):
        return Carry(False, RECIPIENT_CHANGED, RECIPIENT_NOTE)
    return Carry(True, KEY_PENDING, KEY_PENDING_NOTE)


def status_sign_in(answer: dict) -> dict:
    """``key_delivered``, ``sign_in_code``, ``sign_in_note`` and ``key_error`` of a status.

    ``key_state`` is this pod's delivery history; the pod signs in with the key only while
    the host still holds it (``key_saved``), the rule its ``pod up`` follows
    (``host_pod_job_key.up_sign_in``). A key the owner withdrew after it arrived reads as
    signed out, on a ``status`` and on an ``up`` that left the pod running.
    """
    state = str(answer.get("key_state") or "")
    error = str(answer.get("key_error") or "")
    if state == "delivered" and answer.get("key_saved") is True:
        return {"key_delivered": True, "sign_in_code": "", "sign_in_note": KEY_DELIVERED_NOTE}
    if state == "delivered":
        return {
            "key_delivered": False,
            "sign_in_code": KEY_NOT_CARRIED,
            "sign_in_note": KEY_WITHDRAWN_NOTE,
        }
    if answer.get("phase") == "key_wait":
        return {
            "key_delivered": False,
            "sign_in_code": KEY_PENDING,
            "sign_in_note": KEY_PENDING_NOTE,
        }
    view = {
        "key_delivered": False,
        "sign_in_code": KEY_NOT_CARRIED,
        "sign_in_note": KEY_NOT_CARRIED_NOTE,
    }
    if error:
        view["key_error"] = error if re.fullmatch(r"[a-z_]{1,40}", error) else "key_failed"
    return view


def _audit(job: Any, operation: str, outcome: str, resources: str, error: str = "") -> None:
    try:
        from kiro_crew.sel import sel

        sel().log_api_access(
            caller=f"app:{job.launched_by}",
            operation=operation,
            outcome=outcome,
            source="app_context",
            resources=resources,
            error=error,
        )
    except Exception:  # noqa: BLE001 - the audit never changes the outcome
        logger.debug("SEL audit for %s failed", operation, exc_info=True)


def _transport(job: Any) -> Any:
    """*job*'s lane, checked against the attached account at each call
    (``host_pods_sdk.AttachedTransport``): a delivery and a removal never reach another one."""
    from kiro_crew.apps import host_pods_sdk as pods
    from kiro_crew.cloud import attach_engine

    lane = attach_engine.engine_for_job(job).pod_transport(
        instance_id="", tag="", profile=job.profile, region=""
    )
    return pods.AttachedTransport(job, lane)


async def _fresh(state: Any, job_id: str) -> Any:
    from kiro_crew.apps import hosts_sdk as hs

    store = await hs._hc()._astore(state)
    return await asyncio.to_thread(store.get, job_id)


async def _note(state: Any, job_id: str, facts: dict) -> Any:
    from kiro_crew.apps import hosts_attach as ha

    return await ha.update_facts(state, job_id, facts)


# ── the delivery ──


def _tasks(state: Any) -> dict:
    table = getattr(state, "app_host_pod_key_tasks", None)
    if not isinstance(table, dict):
        table = {}
        state.app_host_pod_key_tasks = table
    return table


def start_delivery(state: Any, job: Any, name: str) -> None:
    """Watch pod *name*'s ``up`` on attached host *job* and hand it the key. On the loop."""
    key = (job.id, name)
    table = _tasks(state)
    old = table.get(key)
    if old is not None and not old.done():
        old.cancel()
    task = asyncio.get_running_loop().create_task(_deliver(state, job.id, name))
    table[key] = task
    task.add_done_callback(lambda done: table.pop(key, None) if table.get(key) is done else None)


def awaits_pack(answer: dict) -> bool:
    """Whether a ``status`` answer is a wait still open for a pack.

    The host keeps the phase ``key_wait`` for up to half a second after a pack opened (its
    wait reads the state twice a second), with ``key_state`` already ``delivered``: that
    is a closed wait, so nothing seals a second pack for it.
    """
    return answer.get("phase") == "key_wait" and not answer.get("key_state")


def delivering(state: Any, job_id: str, name: str) -> bool:
    task = _tasks(state).get((job_id, name))
    return task is not None and not task.done()


def stop_deliveries(state: Any, job_id: str) -> None:
    """Cancel every delivery to host *job_id* (a detach, a removal)."""
    for key, task in list(_tasks(state).items()):
        if key[0] == job_id and not task.done():
            task.cancel()


async def _waiting(transport: Any, name: str) -> dict:
    """The status that says the pod waits for its key, or ``{}`` once it never will (the
    wait ended, or the saved destination names an account other than the attached one)."""
    from kiro_crew.apps import host_pods_sdk as pods
    from kiro_crew.cloud import host_pod_transport as tr

    loop = asyncio.get_running_loop()
    deadline = loop.time() + DELIVER_SECS
    while loop.time() < deadline:
        try:
            answer = await asyncio.to_thread(tr.run_verb, transport, "status", name)
        except pods.RecipientChanged:
            return {}
        except Exception:  # noqa: BLE001 - an unanswered read is tried again
            answer = {"phase": "starting"}
        phase = answer.get("phase")
        if phase == "key_wait":
            return answer if awaits_pack(answer) else {}
        if phase not in _BEFORE_WAIT:
            return {}
        await asyncio.sleep(POLL_SECS)
    return {}


async def _deliver(state: Any, job_id: str, name: str) -> None:
    job = await _fresh(state, job_id)
    if job is None or job.removed_at:
        return
    transport = await asyncio.to_thread(_transport, job)
    # A status read already in flight when the pack opened may still start this delivery;
    # its own read then finds the wait closed, and it seals nothing.
    answer = await _waiting(transport, name)
    if answer:
        await _send(state, job_id, name, transport, answer)


async def _send(state: Any, job_id: str, name: str, transport: Any, answer: dict) -> None:
    """Seal a pack for the wait *answer* names and send it with the ``key`` verb.

    A second send for the same wait (two deliveries that raced) is refused on the host
    (``key_not_waiting``: the first pack's outcome is already recorded under the key lock)
    and changes nothing; its row says ``denied`` with that code.
    """
    from kiro_crew.apps import host_pods_sdk as pods
    from kiro_crew.cloud import api_key_seal as seal
    from kiro_crew.cloud import host_pod_transport as tr
    from kiro_crew.cloud import pod_key_seam

    run, public = str(answer.get("key_run") or ""), str(answer.get("key_public") or "")
    resources = f"job={job_id} pod={name}"
    if not (_RUN_RE.match(run) and _PUBLIC_RE.match(public)):
        return
    job = await _fresh(state, job_id)
    if job is None or job.removed_at:
        return
    if not (await asyncio.to_thread(carry, job)).send:
        _audit(job, "hosts.pod.key", "denied", resources, "not_carried")
        return
    # Publish the possible holder before reading a key we could send. A withdrawal
    # then either sees this host or wins the read below. The host serializes the
    # key verb with removal, which also closes this particular wait.
    job = await _note(state, job_id, {"key_sent_at": time.time()})
    if job is None or job.removed_at or _facts(job).get("key_remove_pending"):
        return
    key = await asyncio.to_thread(pod_key_seam.pod_key_to_send)
    if not key:
        return
    try:
        pack = seal.seal(
            seal.pod_pack(key, pod_key_seam.POD_MODE_API_KEY, run=run, pod=name, public=public),
            public,
        )
    except seal.SealError:
        _audit(job, "hosts.pod.key", "failure", resources, "seal_failed")
        return
    try:
        await asyncio.to_thread(
            tr.run_verb, transport, "key", name, run, stdin=pack, total_wait=KEY_VERB_SECS
        )
    except tr.HostPodError as exc:
        outcome = "denied" if exc.code == _NOT_WAITING else "failure"
        _audit(job, "hosts.pod.key", outcome, resources, exc.code)
        return
    except pods.RecipientChanged:
        _audit(job, "hosts.pod.key", "denied", resources, RECIPIENT_CHANGED)
        return
    except Exception as exc:  # noqa: BLE001 - the pod starts signed out; the row says why
        _audit(job, "hosts.pod.key", "failure", resources, type(exc).__name__)
        return
    await _note(state, job_id, {"key_delivered": True, "key_delivered_at": time.time()})
    _audit(job, "hosts.pod.key", "allowed", resources)


# ── the removal ──


def may_hold_key(job: Any) -> bool:
    facts = _facts(job)
    return bool(
        facts.get("key_delivered") or facts.get("key_sent_at") or facts.get("key_remove_pending")
    )


def _shown_error(exc: BaseException) -> str:
    from kiro_crew.apps import hosts_sdk as hs
    from kiro_crew.cloud import host_pod_transport as tr

    if isinstance(exc, tr.HostPodError):
        text = f"{exc.code}: {exc.detail}" if exc.detail else exc.code
    else:
        text = f"{type(exc).__name__}: {exc}"
    return (hs._redacted(text) or type(exc).__name__)[:_ERROR_CHARS]


async def remove_on(state: Any, job: Any) -> str:
    """Run ``key_remove`` on attached host *job*; ``""`` once gone, else the error, which
    stays on the record with ``key_remove_pending``."""
    from kiro_crew.apps import host_pods_sdk as pods
    from kiro_crew.cloud import host_pod_transport as tr

    stop_deliveries(state, job.id)
    try:
        if not await asyncio.to_thread(recipient_matches, job):
            raise tr.HostPodError(RECIPIENT_CHANGED, RECIPIENT_NOTE)
        transport = await asyncio.to_thread(_transport, job)
        try:
            await asyncio.to_thread(tr.run_verb, transport, "key_remove", total_wait=KEY_VERB_SECS)
        except pods.RecipientChanged:
            raise tr.HostPodError(RECIPIENT_CHANGED, RECIPIENT_NOTE) from None
        # Do not clear the original account's obligation if the alias moved during the call.
        if not await asyncio.to_thread(recipient_matches, job):
            raise tr.HostPodError(RECIPIENT_CHANGED, RECIPIENT_NOTE)
    except Exception as exc:  # noqa: BLE001 - a removal that failed is kept to run again
        error = _shown_error(exc)
        await _note(
            state,
            job.id,
            {"key_remove_pending": True, "key_remove_error": error, "key_remove_at": time.time()},
        )
        _audit(job, "hosts.pod.key_remove", "failure", f"job={job.id}", error.split(":")[0])
        return error
    await _note(
        state,
        job.id,
        {
            "key_delivered": False,
            "key_sent_at": 0,
            "key_remove_pending": False,
            "key_remove_error": "",
            "key_remove_at": time.time(),
        },
    )
    _audit(job, "hosts.pod.key_remove", "allowed", f"job={job.id}")
    return ""


async def pending_first(state: Any, job: Any) -> str:
    """Run *job*'s pending removal before anything else; ``""`` when none is left."""
    if not may_hold_key(job):
        return ""
    # The saved choice survives a gateway stop between committing it and marking hosts.
    if not _facts(job).get("key_remove_pending"):
        mode = await asyncio.to_thread(saved_key_mode)
        if mode is None:
            return MODE_UNREADABLE_NOTE
        if mode:
            return ""
    return await remove_on(state, job)


async def hand_over(state: Any, job: Any) -> str:
    """The id of the standing attachment that keeps the key when *job* detaches, or ``""``.

    ``key_remove`` takes the key off the whole host pods folder, which every attachment
    of the same resolved SSH account uses (``hosts_attach._shares_folder``). While pods
    still sign in with the key and another such attachment acknowledged it, a detach of
    *job* leaves the key for that one, which takes on its removal (``key_sent_at``), so a
    later withdrawal or its own detach takes it off. Decided and recorded under the
    launch lock, the lock a withdrawal marks hosts under.
    """
    from kiro_crew.apps import hosts_attach as ha
    from kiro_crew.cloud import pod_key_seam
    from kiro_crew.dashboard.chat_utils_awaits import drained_to_thread

    if _facts(job).get("key_remove_pending"):
        return ""
    hc = ha._hc()
    store = await hc._astore(state)

    def pick() -> str:
        jobs, unreadable = store.snapshot()
        if unreadable or not pod_key_seam.has_pod_key_to_send():
            return ""
        for other in ha.attached_jobs(jobs):
            facts = _facts(other)
            if (
                other.removal_requested_at
                or not ha._shares_folder(job, other)
                or facts.get("key_acknowledged") is not True
                or facts.get("key_remove_pending")
            ):
                continue
            other.attach = {**facts, "key_sent_at": facts.get("key_sent_at") or time.time()}
            store.save(other)
            return str(other.id)
        return ""

    async with hc._launch_lock(state):
        return await drained_to_thread(pick)


async def mark_for_removal(state: Any) -> list:
    """Persist the obligation before remote I/O or a change that would hide a withdrawal."""
    from kiro_crew.apps import hosts_attach as ha
    from kiro_crew.dashboard.chat_utils_awaits import drained_to_thread

    hc = ha._hc()
    # Attached jobs need no launch recovery. Examining their records makes no remote call.
    store = hc._store(state)

    def mark() -> list:
        jobs = [j for j in ha.attached_jobs(store.list()) if may_hold_key(j)]
        for job in jobs:
            if not _facts(job).get("key_remove_pending"):
                job.attach = {**job.attach, "key_remove_pending": True}
                store.save(job)
        return jobs

    async with hc._launch_lock(state):
        return await drained_to_thread(mark)


async def remove_everywhere(state: Any) -> dict:
    """Take the key off every attached host that may hold one: ``{"removed", "pending"}``."""
    jobs = await mark_for_removal(state)
    errors = await asyncio.gather(*(remove_on(state, j) for j in jobs))
    return {
        "removed": [j.id for j, e in zip(jobs, errors) if not e],
        "pending": [j.id for j, e in zip(jobs, errors) if e],
    }


async def after_sign_in_change(state: Any) -> dict:
    """After a pod sign-in change: the hosts' removal when no key is left to send."""
    from kiro_crew.cloud import pod_key_seam

    if await asyncio.to_thread(pod_key_seam.has_pod_key_to_send):
        return {"removed": [], "pending": []}
    return await remove_everywhere(state)


def view(job: Any) -> dict:
    """The host view's key facts (``hosts_sdk._attach_view``)."""
    facts = _facts(job)
    return {
        "key_acknowledged": facts.get("key_acknowledged") is True,
        "key_delivered": facts.get("key_delivered") is True,
        "key_remove_pending": facts.get("key_remove_pending") is True,
        "key_remove_error": str(facts.get("key_remove_error") or ""),
    }


__all__ = [
    "Carry",
    "KEY_BUSY",
    "KEY_DELIVERED_NOTE",
    "KEY_NOT_ACKNOWLEDGED",
    "KEY_NOT_ACKNOWLEDGED_NOTE",
    "KEY_NOT_CARRIED",
    "KEY_NOT_CARRIED_NOTE",
    "KEY_PENDING",
    "KEY_PENDING_NOTE",
    "KEY_REMOVE_FAILED",
    "KEY_WAIT_TIMED_OUT",
    "KEY_WITHDRAWN_NOTE",
    "MODE_UNREADABLE_NOTE",
    "RECIPIENT_CHANGED",
    "RECIPIENT_NOTE",
    "after_sign_in_change",
    "awaits_pack",
    "carry",
    "delivering",
    "hand_over",
    "mark_for_removal",
    "may_hold_key",
    "pending_first",
    "pods_use_key",
    "recipient_matches",
    "remove_everywhere",
    "remove_on",
    "saved_key_mode",
    "start_delivery",
    "status_sign_in",
    "stop_deliveries",
    "view",
]
