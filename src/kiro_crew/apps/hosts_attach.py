"""Attach a machine the owner already has for an app, check it, and detach it.

The owner's routes (``dashboard/handlers_hosts_attach.py``) are the only callers that
create an attached host; ``ctx.hosts.remove`` and the owner's detach remove one. The record
is a ``LaunchJob`` on the attach lane (``cloud/attach_engine.py``): ``launched_by`` is the
app it was attached for, ``profile`` the destination, and ``attach`` the port, the remote
user, the owner's acknowledgement, the app whose page asked, and the last preflight.

Detaching never deletes, stops or changes the machine. It first marks the record as
being removed, which closes pod admission, then closes every forward, takes the pods' Kiro
API key off the host when it may hold one (``host_pods_key.remove_on``, before anything
else), runs ``down`` for each pod this product started there (read again after the downs,
so a pod admitted before the mark is stopped too), ends the shared ssh connection and
marks the record removed. It leaves ``~/kirocrew-host-pods`` on the host (the job, the
shared clone and any pod folder a failed ``down`` left) unless the owner also asks to
clean, which deletes that folder only after every ``down`` succeeded and no other
attachment shares the SSH account, and never through a symlink.
"""

from __future__ import annotations

import asyncio
import builtins
import time
from typing import Any, Awaitable, Callable, Optional, TypeVar

from kiro_crew.cloud import attach_engine as ae
from kiro_crew.constants import (
    MIN_NODE_VERSION,
    format_node_version,
    node_version_meets_floor,
    parse_node_version,
)

_T = TypeVar("_T")

#: Refused: the app already has ``app_hosts.max_attached_per_app`` attached hosts.
ATTACH_LIMIT_REACHED = "attach_limit_reached"
#: Refused: this app already has that destination and port attached.
ALREADY_ATTACHED = "already_attached"
#: Refused: another app has that same destination and port attached now.
ATTACHED_FOR_ANOTHER_APP = "attached_for_another_app"
#: The longest an attached host's ``down`` of one pod may take.
DOWN_WAIT_SECS = 300
#: The pods folder an attached host keeps until the owner cleans it.
PODS_FOLDER = "~/kirocrew-host-pods"
#: The sentence a detach adds when it took the pods' key off the host.
KEY_REMOVED = "The pods' Kiro API key was removed from it."
#: The sentence a detach adds when the pods' key could not be taken off the host.
KEY_LEFT = (
    "The pods' Kiro API key may still be on the host, in "
    + PODS_FOLDER
    + "/crew/.env: delete that file there."
)
#: The sentence a detach adds when another attachment of the same account keeps the key.
KEY_KEPT = (
    "The pods' Kiro API key stays on the host for another attachment that uses the same "
    "SSH account; it goes when that one detaches or pods stop using the key."
)


class AttachRefused(Exception):
    """An attach the limits or the records refuse; nothing was created."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def _hc() -> Any:
    from kiro_crew.dashboard import handlers_cloud

    return handlers_cloud


def default_label(destination: str, user: str, port: int) -> str:
    """The label an attached host gets when the owner gave none: ``user@host[:port]``.

    *user* is the remote user ``ssh -G`` resolved, else the destination's own.
    """
    named, _sep, host = destination.rpartition("@")
    from kiro_crew.apps.hosts_sdk import MAX_LABEL_CHARS

    who = user or named
    label = (f"{who}@{host}" if who else host) + (f":{port}" if port else "")
    return label[:MAX_LABEL_CHARS]


def attached_jobs(jobs: list, app: str = "") -> list:
    """The attached hosts of *jobs* that stand, for *app* when given."""
    return [
        j
        for j in jobs
        if ae.is_attached(j) and not j.removed_at and (not app or j.launched_by == app)
    ]


def address(destination: str, port: int) -> tuple[str, str, int]:
    """The address an attach names, as the owner typed it: ``(user, host, port)``.

    Whitespace is dropped and the host compared without case. Two different aliases of
    one machine are two addresses: their resolution is the owner's ssh configuration.
    """
    user, _, host = destination.strip().rpartition("@")
    return user, host.lower(), int(port or 0)


def _same_address(job: Any, destination: str, port: int) -> bool:
    return address(job.profile or "", ae.attach_port(job)) == address(destination, port)


async def create(
    state: Any,
    *,
    app: str,
    destination: str,
    port: int,
    label: str,
    facts: dict,
) -> Any:
    """Record *destination* as a host attached for *app*, inside the owner's limit.

    Counted and created under the launch lock, so two attaches cannot both pass the limit.
    *facts* lands in ``LaunchJob.attach`` beside the port and the time. Raises
    :class:`AttachRefused`.
    """
    from kiro_crew.apps.hosts_sdk import (
        _LIMITS_UNREADABLE_TEXT,
        LAUNCH_RECORD_UNREADABLE,
        LIMITS_UNREADABLE,
        _limits,
    )
    from kiro_crew.cloud import launch_job as lj

    hc = _hc()
    store = await hc._astore(state)
    cfg = await asyncio.to_thread(_limits)
    if cfg is None:
        # The owner's limits are not known: attach nothing, as a launch starts nothing.
        raise AttachRefused(LIMITS_UNREADABLE, _LIMITS_UNREADABLE_TEXT)
    async with hc._launch_lock(state):
        jobs, unreadable = await asyncio.to_thread(store.snapshot)
        if unreadable:
            # An unreadable record may be an attachment: the address and limit checks
            # cannot be completed without it.
            raise AttachRefused(LAUNCH_RECORD_UNREADABLE, UNREADABLE_TEXT)
        every = attached_jobs(jobs)
        standing = [j for j in every if j.launched_by == app]
        if any(_same_address(j, destination, port) for j in standing):
            raise AttachRefused(ALREADY_ATTACHED, "this machine is already attached for the app")
        others = sorted({j.launched_by for j in every if _same_address(j, destination, port)})
        if others:
            raise AttachRefused(
                ATTACHED_FOR_ANOTHER_APP,
                f"{destination} is already attached for {', '.join(others)}; detach it there "
                "first",
            )
        if len(standing) >= cfg.max_attached_per_app:
            raise AttachRefused(
                ATTACH_LIMIT_REACHED,
                f"the app has {len(standing)} attached and the owner allows "
                f"{cfg.max_attached_per_app}",
            )
        job = await asyncio.to_thread(
            lambda: store.create(
                profile=destination,
                region="",
                size_key="",
                provider_id=ae.ATTACH_PROVISIONER_ID,
                launched_by=app,
                label=label or default_label(destination, str(facts.get("user") or ""), port),
            )
        )
        job.region = ""
        job.status = lj.DONE
        job.attach = {**facts, "port": port, "attached_at": time.time()}
        await asyncio.to_thread(store.save, job)
        return job


async def update_facts(state: Any, job_id: str, facts: dict) -> Any:
    """Merge *facts* into a standing attached host's record, under the launch lock."""
    hc = _hc()
    store = await hc._astore(state)
    async with hc._launch_lock(state):
        fresh = await asyncio.to_thread(store.get, job_id)
        if fresh is None or not ae.is_attached(fresh) or fresh.removed_at:
            return fresh
        fresh.attach = {**fresh.attach, **facts}
        await asyncio.to_thread(store.save, fresh)
        return fresh


#: Why an attach or a clean waits while a launch record cannot be read.
UNREADABLE_TEXT = (
    "a launch record cannot be read, so another attachment of this account may be among "
    "them; fix or remove that file, then try again."
)

#: The sentence for a host nothing was ever made on.
NOTHING_MADE = "Nothing was made on the host: this product never reached it."


def folder_made(job: Any) -> bool:
    """Whether anything may have made ``~/kirocrew-host-pods`` on *job*'s host.

    A preflight the host job answered wrote it (``folder_made``, kept once set), and so may
    any ``up`` (a pod or a sent commit on the record).
    """
    facts = getattr(job, "attach", None) or {}
    return bool(facts.get("folder_made") or job.app_pods or job.app_pod_tips)


#: Preflight codes that come after the script was sent: the job may have written its files.
_AFTER_DISPATCH = ("transport_timed_out", "no_answer")


def preflight_facts(preflight: dict) -> dict:
    """What a preflight adds to the record: itself, and ``folder_made`` once the job answered
    or may have (an answer lost after the script was sent)."""
    facts: dict = {"preflight": preflight}
    if preflight.get("reached") is True or preflight.get("code") in _AFTER_DISPATCH:
        facts["folder_made"] = True
    return facts


def recover_down() -> str:
    """What the owner runs on the host to stop an attached pod a detach could not stop.

    The host job's own ``down`` (this gateway's job folder), which uses the pod's driver
    and the attach lane's confined folders; a bare ``kirocrew pod down`` reaches the
    machine user's ordinary pods instead. Blocking: reads the job's files for its digest.
    """
    from kiro_crew.cloud import host_pod_scripts as hps

    job = f"{PODS_FOLDER}/job-{hps.job_digest()}/host_pod_job.py"
    return f"KCHP_CONFINE=1 KCHP_SUDO=no python3 {job} down"


def _shares_folder(job: Any, other: Any) -> bool:
    """Whether *other* uses *job*'s host pods folder: the same resolved SSH account.

    Compares what ``ssh -G`` resolved (user, host name, port), not the typed aliases. A
    port either record does not know may match.
    """
    first, second = job.attach or {}, other.attach or {}
    port = first.get("resolved_port") or ae.attach_port(job)
    other_port = second.get("resolved_port") or ae.attach_port(other)
    return (
        other.id != job.id
        and first.get("user") == second.get("user")
        and str(first.get("hostname") or "").lower() == str(second.get("hostname") or "").lower()
        and (not port or not other_port or port == other_port)
    )


async def _clean_folder(state: Any, job: Any, transport: Any) -> tuple[bool, str]:
    """Return whether the folder was cleaned and, if it was kept for another host, why."""
    from kiro_crew.cloud import host_pod_scripts as hps
    from kiro_crew.cloud import host_pod_transport as tr
    from kiro_crew.dashboard.chat_utils_awaits import drained_to_thread

    hc = _hc()
    store = await hc._astore(state)
    # An attach cannot claim this folder between the check and the remote clean.
    async with hc._launch_lock(state):
        jobs, unreadable = await asyncio.to_thread(store.snapshot)
        if unreadable:
            return False, f"{PODS_FOLDER} stays on the host: {UNREADABLE_TEXT}"
        if any(_shares_folder(job, other) for other in attached_jobs(jobs)):
            return False, f"{PODS_FOLDER} stays on the host because another attachment uses it."
        try:
            result = await drained_to_thread(
                tr.bounded,
                lambda: transport.run(hps.CLEAN_SCRIPT, timeout_secs=120),
                120 + tr.RUN_GRACE_SECS,
                "clean the host pods folder",
            )
            return (tr.parse_result(result.stdout) or {}).get("ok") is True, ""
        except Exception:  # noqa: BLE001 - the detach stands; the answer says not cleaned
            return False, ""


def _left_behind(
    cleaned: bool,
    left: list[str],
    made: bool = True,
    key_left: bool = False,
    key_removed: bool = False,
    clean_note: str = "",
    recover: str = "",
) -> str:
    said = clean_note or _left_behind_pods(cleaned, left, made, recover)
    if key_left and not cleaned:
        return f"{said} {KEY_LEFT}"
    return f"{said} {KEY_REMOVED}" if key_removed and not cleaned else said


def _left_behind_pods(cleaned: bool, left: list[str], made: bool, recover: str = "") -> str:
    if not made and not left:
        return NOTHING_MADE
    if left:
        names = ", ".join(left)
        return (
            f"Pods {names} could not be stopped and may still run on the host; there, run "
            f"{recover or 'the host job down'} <name> for each. {PODS_FOLDER} stays on the host."
        )
    if cleaned:
        return "Nothing this product made is left on the host."
    return f"{PODS_FOLDER} stays on the host: the job, its shared clone and the pods' history."


async def detach(state: Any, job: Any, *, clean: bool = False) -> tuple[Any, dict]:
    """Detach attached host *job*: ``(updated record, {detached, pods_stopped, ...})``.

    Never deletes, stops or changes the machine itself. A host that cannot be reached is
    still forgotten; the answer says what may still run there.
    """
    from kiro_crew.apps import host_pods_key as hpk
    from kiro_crew.apps import host_pods_sdk as pods
    from kiro_crew.apps.host_pods_sdk import close_job_forwards
    from kiro_crew.apps.hosts_sdk import _mark_removed, _mark_requested
    from kiro_crew.cloud import host_pod_transport as tr

    # The same launch lock admits pod reservations. Its fresh record includes earlier ones.
    fresh = await _mark_requested(state, job)
    await close_job_forwards(state, job.id)
    hpk.stop_deliveries(state, job.id)
    if fresh is None or fresh.removed_at:
        return fresh or job, {
            "detached": True,
            "pods_stopped": [],
            "pods_left": [],
            "cleaned": False,
            "key_left": False,
            "left_behind": _left_behind(False, []),
        }
    job = fresh
    made = folder_made(job)
    lane = ae.engine_for_job(job).pod_transport(
        instance_id="", tag="", profile=job.profile, region=""
    )
    # Each down and the clean check the attached account first, as a pod verb does.
    transport = pods.AttachedTransport(job, lane)
    # Every detach takes the key off first, whatever else fails after, unless another
    # attachment of the same account still uses it (``host_pods_key.hand_over``).
    held = hpk.may_hold_key(job)
    keeper = await hpk.hand_over(state, job) if made or held else ""
    key_error = await hpk.remove_on(state, job) if (made or held) and not keeper else ""
    key_left = bool(key_error)
    different_recipient = key_error.startswith(hpk.RECIPIENT_CHANGED + ":")
    if clean and not (made or held):
        different_recipient = not await asyncio.to_thread(hpk.recipient_matches, job)
    stopped: list[str] = []
    left: list[str] = []
    reachable = not different_recipient
    pending = builtins.list(job.app_pods)
    while pending:
        for name in pending:
            if not reachable:
                left.append(name)
                continue
            try:
                await asyncio.to_thread(
                    tr.run_verb, transport, "down", name, total_wait=DOWN_WAIT_SECS
                )
                stopped.append(name)
            except pods.RecipientChanged:
                left.append(name)
                reachable, different_recipient = False, True
            except tr.HostPodError:
                left.append(name)
            except Exception:  # noqa: BLE001 - an unreachable host is still forgotten
                left.append(name)
                reachable = False
        # A pod reserved before the mark but saved after the first read is stopped too.
        again = await _hc()._astore(state)
        latest = await asyncio.to_thread(again.get, job.id)
        seen = set(stopped) | set(left)
        pending = [n for n in (latest.app_pods if latest else []) if n not in seen]
    answered = bool(stopped) or key_error.startswith(hpk.KEY_BUSY)
    if key_error and answered and reachable and not different_recipient:
        # The one removal may have met a pod boot holding the key lock (``key_busy``);
        # the downs above ended those boots, so it runs once more before the record goes.
        # A host that answered nothing is not asked again.
        key_error = await hpk.remove_on(state, job)
        key_left = bool(key_error)
        different_recipient = key_error.startswith(hpk.RECIPIENT_CHANGED + ":")
        reachable = not different_recipient
    cleaned, clean_note = False, ""
    if clean and not left and reachable:
        cleaned, clean_note = await _clean_folder(state, job, transport)
        if not cleaned and not clean_note:
            different_recipient = not await asyncio.to_thread(hpk.recipient_matches, job)
    if not different_recipient:
        await asyncio.to_thread(lane.close_shared)
    recover = await asyncio.to_thread(recover_down) if left else ""
    updated = await _mark_removed(state, job)
    left_behind = _left_behind(
        cleaned, left, made, key_left, held and not key_left and not keeper, clean_note, recover
    )
    if keeper:
        left_behind = f"{left_behind} {KEY_KEPT}"
    if different_recipient:
        left_behind = f"{hpk.RECIPIENT_NOTE} {left_behind}"
    return updated, {
        "detached": True,
        "pods_stopped": stopped,
        "pods_left": left,
        "cleaned": cleaned,
        "key_left": (key_left or bool(keeper)) and not cleaned,
        "left_behind": left_behind,
    }


#: The longest the preflight's one run may take.
PREFLIGHT_SECS = 120
#: The least free disk a pod needs, in bytes.
MIN_FREE_BYTES = 5 * 1024**3
#: The oldest git the host job's partial clone and ``fetch --stdin`` work with.
MIN_GIT = (2, 25)
_WINDOWS_MARKS = ("is not recognized", "MINGW", "MSYS", "CYGWIN", "The system cannot find")
#: The tools the preflight says it found on which ``PATH`` (``host_pod_job_env``): the fixed
#: one a script exports (``non_login``), the user's login one alone (``login``), or neither.
TOOL_NAMES = ("git", "node", "npm", "kirocrew", "python")
_TOOL_ORIGINS = ("non_login", "login", "")


def _tool_paths(value: Any) -> dict:
    seen = value if isinstance(value, dict) else {}
    return {name: seen.get(name) if seen.get(name) in _TOOL_ORIGINS else "" for name in TOOL_NAMES}


def _git_ok(text: str) -> bool:
    import re

    found = re.search(r"(\d+)\.(\d+)", text or "")
    if not found:
        return False
    return (int(found.group(1)), int(found.group(2))) >= MIN_GIT


def read_preflight(facts: dict) -> dict:
    """The preflight answer from the host job's ``probe`` facts: what is missing, and why."""
    missing: list[str] = []
    warnings: list[str] = []
    platform = str(facts.get("platform") or "")
    if platform not in ("Linux", "Darwin"):
        missing.append(f"This host is {platform or 'unknown'}; pods run on Linux and macOS hosts.")
    if not _git_ok(str(facts.get("git") or "")):
        missing.append("Install git 2.25 or newer.")
    driver = str(facts.get("driver") or "none")
    if driver == "none":
        missing.append(
            "Install Python 3.12 or newer, or a Kiro Crew with the pod verbs and the "
            f"{facts.get('pod_runner') or 'pod'} runner."
        )
    node = parse_node_version(str(facts.get("node") or ""))
    if node is None or not node_version_meets_floor(node) or not facts.get("npm"):
        found = f" (this host has {facts.get('node')})" if node and facts.get("npm") else ""
        missing.append(
            f"Install Node.js {format_node_version(MIN_NODE_VERSION)} or newer with npm"
            f"{found}: a pod builds its dashboard there."
        )
    free = facts.get("free_bytes")
    if isinstance(free, int) and not isinstance(free, bool) and free < MIN_FREE_BYTES:
        missing.append(f"This host has {free / 1024**3:.1f} GiB free; a pod needs about 5.")
    if facts.get("egress") is not True:
        warnings.append("This host could not reach the public repository; each up checks its own.")
    return {
        "ok": not missing,
        "reached": True,
        "code": "" if not missing else "host_not_ready",
        "platform": platform,
        "arch": str(facts.get("arch") or ""),
        "systemd": facts.get("systemd") is True,
        "linger": facts.get("linger") is True,
        "runner": str(facts.get("runner") or ""),
        "pod_runner": str(facts.get("pod_runner") or ""),
        "kirocrew": str(facts.get("kirocrew") or ""),
        "driver": driver,
        "driver_reason": str(facts.get("driver_reason") or ""),
        "python": str(facts.get("python") or ""),
        "git": str(facts.get("git") or ""),
        "node": str(facts.get("node") or ""),
        "free_gib": round(free / 1024**3, 1) if isinstance(free, int) else 0.0,
        "egress": facts.get("egress") is True,
        "tool_paths": _tool_paths(facts.get("tool_paths")),
        "missing": missing,
        "warnings": warnings,
        "checked_at": time.time(),
    }


def _refused_preflight(code: str, sentence: str, missing_command: str = "") -> dict:
    return {
        "ok": False,
        "reached": False,
        "code": code,
        "missing_command": missing_command,
        "driver": "",
        "driver_reason": "",
        "missing": [sentence],
        "warnings": [],
        "checked_at": time.time(),
    }


#: A call refused because the host's detach has started; nothing ran on it.
BEING_DETACHED = "host_being_detached"
BEING_DETACHED_NOTE = "The host is being detached; nothing ran on it."


async def on_attached(state: Any, job: Any, body: Callable[[Any], Awaitable[_T]]) -> Optional[_T]:
    """``await body(fresh record)`` as a call to attached host *job*, or ``None`` once its
    detach has started.

    Admitted like a pod verb (``host_pods_sdk.admit_attached_call``), in a task of its own,
    before the removal mark is read again, so a detach waits for it before it cleans.
    """
    from kiro_crew.apps import host_pods_sdk as pods

    async def admitted() -> Optional[_T]:
        pods.admit_attached_call(state, job.id)
        store = await _hc()._astore(state)
        fresh = await asyncio.to_thread(store.get, job.id)
        if fresh is None or fresh.removed_at or fresh.removal_requested_at:
            return None
        return await body(fresh)

    return await asyncio.ensure_future(admitted())


async def preflight(state: Any, job: Any) -> dict:
    """The :func:`probe` of attached host *job*, admitted (:func:`on_attached`)."""
    answer = await on_attached(state, job, probe)
    return answer if answer is not None else _refused_preflight(BEING_DETACHED, BEING_DETACHED_NOTE)


async def probe(job: Any) -> dict:
    """One run on attached host *job*: what it has for pods, and which pod driver it uses.

    Sent only while the owner's SSH destination still names the attached account
    (``host_pods_sdk.AttachedTransport``). Never raises: a host that cannot be reached, or
    that lacks a POSIX shell, or whose destination changed, reads ``ok: false`` with a
    code and one sentence. Callers run it through :func:`on_attached`.
    """
    from kiro_crew.apps import host_pods_key as hpk
    from kiro_crew.apps import host_pods_sdk as pods
    from kiro_crew.cloud import ec2
    from kiro_crew.cloud import host_pod_scripts as hps
    from kiro_crew.cloud import host_pod_transport as tr
    from kiro_crew.cloud.ssh_pod_transport import SENTENCES
    from kiro_crew.platform.interfaces_pods import PodTransportError

    lane = ae.engine_for_job(job).pod_transport(
        instance_id="", tag="", profile=job.profile, region=""
    )
    transport = pods.AttachedTransport(job, lane)

    def run() -> Any:
        # Building the script reads and packs the job files: off the event loop.
        text = hps.script("probe", ec2.PUBLIC_REPO_URL, files=hps.ATTACHED_JOB_FILES)
        return tr.bounded(
            lambda: transport.run(text, timeout_secs=PREFLIGHT_SECS),
            PREFLIGHT_SECS + tr.RUN_GRACE_SECS,
            "run the preflight",
        )

    try:
        result = await asyncio.to_thread(run)
    except pods.RecipientChanged:
        return _refused_preflight(hpk.RECIPIENT_CHANGED, hpk.RECIPIENT_NOTE)
    except tr.TransportTimedOut:
        return _refused_preflight("transport_timed_out", "The host did not answer in time.")
    except PodTransportError as exc:
        code, _sep, said = str(exc).partition(": ")
        sentence = said.strip() or SENTENCES.get(code, str(exc))
        return _refused_preflight(code, sentence, str(getattr(exc, "missing_command", "")))
    answer = tr.parse_result((result.stdout or "")[: tr.OUTPUT_KEPT])
    if answer is None:
        seen = (result.stdout or "") + (result.stderr or "")
        if any(mark in seen for mark in _WINDOWS_MARKS):
            return _refused_preflight(
                "platform_unsupported",
                "Windows hosts are not supported: pods need a POSIX shell on the host.",
            )
        return _refused_preflight("no_answer", "The host gave no answer to the preflight.")
    if answer.get("ok") is not True:
        code = str(answer.get("code") or "host_failed")
        detail = str(answer.get("detail") or "")
        sentence = {
            "no_tools": f"Install what this host lacks ({detail.replace('missing:', '').strip()}).",
            "no_python": "Install Python 3.7 or newer.",
        }.get(code, detail or code)
        return _refused_preflight(code, sentence)
    return read_preflight(answer)


def find(jobs: list, job_id: str) -> Optional[Any]:
    """The standing or removed attached host *job_id* among *jobs*."""
    return next((j for j in jobs if j.id == job_id and ae.is_attached(j)), None)


__all__ = [
    "ALREADY_ATTACHED",
    "ATTACHED_FOR_ANOTHER_APP",
    "ATTACH_LIMIT_REACHED",
    "BEING_DETACHED",
    "PODS_FOLDER",
    "AttachRefused",
    "attached_jobs",
    "create",
    "default_label",
    "detach",
    "find",
    "folder_made",
    "on_attached",
    "preflight",
    "probe",
    "preflight_facts",
    "update_facts",
]
