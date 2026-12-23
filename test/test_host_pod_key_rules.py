"""The rules of the pods' Kiro API key on an attached host, one by one.

What is pinned: the two attach sentences (the key one is one sentence of at most 20 words,
and the owner action's card reads the same words the route answers); a pod pack opens
only for its run, its pod and its receive key, never carries an engine key, and a
pods-only bundle saves the pod key alone on a launched host too; the host helper opens a
pack once and deletes the private half first; the key it writes is what the pod's own
reader reads, at 0600; a ``key_wait`` nobody answers ends with ``key_wait_timed_out`` and
no private half; the ``key`` verb carries its pack on standard input and runs only with
the attach lane's files; the patterns on both sides agree; and the removal marks a host
it cannot reach ``key_remove_pending`` with its last error, runs first on the next verb,
and refuses an ``up`` while it fails.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from kiro_crew.apps import host_pods_key as hpk
from kiro_crew.apps import hosts_attach as ha
from kiro_crew.apps import hosts_sdk as hosts
from kiro_crew.cloud import api_key_seal as seal
from kiro_crew.cloud import attach_engine as ae
from kiro_crew.cloud import host_pod_scripts as hps
from kiro_crew.cloud import launch_job as lj
from kiro_crew.cloud import ssh_pod_transport as st
from kiro_crew.platform.interfaces_pods import PodRunResult, PodTransportError
from kiro_crew.testing.synthetic_credentials import synth
from kiro_crew.testing.wait import FALLBACK_TIMEOUT_SECS, default_timeout

if sys.platform == "win32":
    pytest.skip("the attach lane is POSIX", allow_module_level=True)

from kiro_crew.cloud import host_pod_job as job_mod  # noqa: E402 - requires fcntl
from kiro_crew.cloud import host_pod_job_key as job_key  # noqa: E402 - requires fcntl

KEY = "ksk_" + synth(40, seed=31)
RUN = "0123456789abcdef0123456789abcdef"
#: The delivery's own transport, before the ``removal`` fixture replaces it with its lane.
_REAL_TRANSPORT = hpk._transport


def _run(coro: Any) -> Any:
    return asyncio.run(asyncio.wait_for(coro, FALLBACK_TIMEOUT_SECS))


# ── the sentences ──


def test_the_key_sentence_is_one_sentence_of_at_most_twenty_words() -> None:
    text = ae.attach_notice("dev", key=True)
    assert text == (
        "A pod there runs as dev, can read and change that user's files, and receives "
        "the pods' Kiro API key."
    )
    assert len(text.split()) <= 20 and text.count(".") == 1 and text.endswith(".")
    assert ae.attach_notice("dev", key=False) == (
        "A pod there runs as dev and can read and change that user's files."
    )
    assert ae.attach_notice("", key=True).startswith("A pod there runs as the ssh user,")


def test_the_cards_lines_use_the_route_sentence_word_for_word() -> None:
    from kiro_crew.owner_actions import request_kinds as rk

    facts = {"destination": "d", "name": "dev@h", "user": "dev", "host_key_checked": True}
    assert rk._line_attach({**facts, "key": True}, "Fleet").endswith(
        ae.attach_notice("dev", key=True)
    )
    assert rk._line_attach({**facts, "key": False}, "Fleet").endswith(
        ae.attach_notice("dev", key=False)
    )
    args = {"destination": "d", "port": 0, "label": ""}
    assert rk._attach_args(args, {**facts, "key": True}, "fleet")["notice_id"] == (
        ae.ATTACH_KEY_NOTICE_ID
    )
    check = {"label": "lab", "destination": "d", "user": "dev", "key": True}
    assert rk._line_check(check, "Fleet").endswith(ae.attach_notice("dev", key=True))
    assert rk._line_check({"label": "lab", "destination": "d"}, "Fleet") == ""


def test_only_an_acknowledged_check_asks_the_owner() -> None:
    from kiro_crew.owner_actions import request_kinds as rk

    spec = rk.REQUEST_KINDS["host.check"]
    assert spec.question is False and spec.needs_answer({"job_id": "a" * 12}) is False
    assert spec.needs_answer(rk._clean_check({"job_id": "a" * 12, "acknowledged": True}))
    with pytest.raises(rk.BadRequest):
        rk._clean_check({"job_id": "a" * 12, "acknowledged": "yes"})


def test_only_an_answer_to_this_question_acknowledges_a_sentence() -> None:
    from kiro_crew.owner_actions.model import Actor

    answered = ("page", "card", "channel:slack", "mode:trust", "mode:yolo")
    assert all(Actor(via=v, host_owner=True).answered_for_this for v in answered)
    assert not any(Actor(via=v, host_owner=True).answered_for_this for v in ("tool", "grant:g1"))
    # A Shared Crew teammate's answer, or a mode on their turn, is an answer but not the
    # machine owner's.
    assert all(Actor(via=v).answered_here for v in answered)
    assert not any(Actor(via=v).answered_for_this for v in answered)


# ── the pack ──


def test_a_pod_pack_opens_only_for_its_run_its_pod_and_its_receive_key() -> None:
    _private, public = seal.new_receiver()
    text = seal.pod_pack(KEY, "api_key", run=RUN, pod="p1", public=public)
    assert seal.open_pod_pack(text, run=RUN, pod="p1", public=public) == (KEY, "api_key")
    for wrong in ({"run": "f" * 32}, {"pod": "p2"}, {"public": seal.new_receiver()[1]}):
        bound = {"run": RUN, "pod": "p1", "public": public, **wrong}
        with pytest.raises(seal.SealError):
            seal.open_pod_pack(text, **bound)
    engine = json.dumps({**json.loads(text), "kiro_api_key": KEY})
    with pytest.raises(seal.SealError):
        seal.open_pod_pack(engine, run=RUN, pod="p1", public=public)
    with pytest.raises(seal.SealError):
        seal.open_pod_pack(KEY, run=RUN, pod="p1", public=public)


def test_a_pods_only_bundle_saves_the_pod_key_alone(monkeypatch, tmp_path) -> None:
    from kiro_crew import cli_kas_api_key as cli

    saved: dict[str, Any] = {}
    monkeypatch.setattr(cli, "_save", lambda key: saved.setdefault("engine", key) and 0)
    monkeypatch.setattr(
        "kiro_crew.cloud.pod_key_seam.save_pod_key_here",
        lambda key, mode: (saved.setdefault("pod", (key, mode)), ("", ""))[1],
    )
    private, public = seal.new_receiver()
    monkeypatch.setattr(cli, "_take_receive_key", lambda: private)
    sealed = seal.seal(seal.bundle("", KEY, "api_key"), public)
    monkeypatch.setattr(cli, "_read_line", lambda: sealed)
    assert cli._sealed() == 0
    assert saved == {"pod": (KEY, "api_key")}


# ── the host helper and the files the pod reads ──


def _helper(*args: str, stdin: str = "", env: dict | None = None) -> dict:
    done = subprocess.run(
        [sys.executable, str(Path(job_key.__file__).with_name("host_pod_key.py")), *args],
        input=stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=default_timeout(),
        env={**os.environ, **(env or {})},
    )
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_the_helper_opens_a_pack_once_and_deletes_the_private_half_first(tmp_path) -> None:
    folder, crew = tmp_path / "pods" / "p1", tmp_path / "crew"
    made = _helper("receive", str(folder))
    private = folder / job_key.PRIVATE_LEAF
    assert made["ok"] is True and oct(private.stat().st_mode & 0o777) == "0o600"
    pack = seal.seal(
        seal.pod_pack(KEY, "api_key", run=RUN, pod="p1", public=made["public"]), made["public"]
    )
    assert _helper("open", str(folder), "p1", RUN, str(crew), stdin=pack + "\n") == {"ok": True}
    assert not private.exists()
    again = _helper("open", str(folder), "p1", RUN, str(crew), stdin=pack + "\n")
    assert again == {"ok": False, "code": job_key.NOT_WAITING}
    assert KEY in (crew / ".env").read_text(encoding="utf-8")


def test_the_helper_refuses_a_pack_for_another_pod_and_keeps_no_private_half(tmp_path) -> None:
    folder, crew = tmp_path / "pods" / "p1", tmp_path / "crew"
    made = _helper("receive", str(folder))
    pack = seal.seal(
        seal.pod_pack(KEY, "api_key", run=RUN, pod="p2", public=made["public"]), made["public"]
    )
    answer = _helper("open", str(folder), "p1", RUN, str(crew), stdin=pack + "\n")
    assert answer == {"ok": False, "code": job_key.PACK_REFUSED}
    assert not (folder / job_key.PRIVATE_LEAF).exists() and not (crew / ".env").exists()


def test_the_saved_key_is_what_the_pods_own_reader_reads(tmp_path) -> None:
    from kiro_crew.pod import sign_in

    crew = tmp_path / "crew"
    crew.mkdir()
    (crew / ".env").write_text("OTHER=1\nPOD_KIRO_API_KEY=old\n", encoding="utf-8")
    assert job_key.save_key(str(crew), KEY) == ""
    assert (crew / ".env").read_text(encoding="utf-8") == f"OTHER=1\nPOD_KIRO_API_KEY={KEY}\n"
    assert oct((crew / ".env").stat().st_mode & 0o777) == "0o600"
    resolved = sign_in.resolve({}, str(crew))
    assert resolved.mode == "api_key" and resolved.key == KEY
    assert job_key.remove_key(str(crew)) is True
    assert (crew / ".env").read_text(encoding="utf-8") == "OTHER=1\n"
    assert sign_in.resolve({}, str(crew)).key == ""


def test_the_key_is_never_written_through_a_symlink(tmp_path) -> None:
    crew = tmp_path / "crew"
    crew.mkdir()
    outside = tmp_path / "elsewhere"
    outside.write_text("", encoding="utf-8")
    (crew / ".env").symlink_to(outside)
    assert job_key.save_key(str(crew), KEY) == job_key.SAVE_FAILED
    assert outside.read_text(encoding="utf-8") == ""


def test_the_host_key_pattern_is_the_settings_forms(monkeypatch) -> None:
    from kiro_crew.dashboard.handlers.kas_api_key import key_problem

    for key in (KEY, "a" * 8, "a" * 4096, "x#y" * 4, 'q"' * 5, "sp ace-key", "a" * 7, "é" * 9):
        assert bool(job_key.KEY_RE.match(key)) == (key_problem(key) == ""), key


def test_the_patterns_agree_on_both_sides() -> None:
    assert hpk._RUN_RE.pattern == job_key.RUN_RE.pattern == hps.RUN_ID.pattern
    assert hpk._PUBLIC_RE.pattern == job_key.PUBLIC_RE.pattern
    assert hps.PACK.pattern == job_key.PACK_RE.pattern
    assert (
        job_key.ENV_NAME
        == __import__("kiro_crew.config.loader_credentials", fromlist=["x"]).CRED_POD_KIRO_API_KEY
    )
    assert job_mod.PHASE_SECS["key_wait"] <= 120 and "key_wait" in job_mod.LIVE_PHASES
    assert sum(job_mod.PHASE_SECS.values()) < job_mod.JOB_MAX_SECS


# ── the wait ──


@pytest.fixture()
def host_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(job_mod, "ROOT", str(tmp_path / "kirocrew-host-pods"))
    monkeypatch.setenv("KCHP_CONFINE", "1")
    monkeypatch.setenv(job_mod.BACKEND_ENV, "detached")
    monkeypatch.setenv("KCHP_LOGIN_PATH", "")
    return job_mod


def test_a_wait_nobody_answers_ends_timed_out_with_no_private_half(host_job, monkeypatch) -> None:
    monkeypatch.setitem(host_job.PHASE_SECS, "key_wait", 1)
    host_job.write_state("p1", phase="provisioning")
    spent = job_key.wait(host_job, "p1", sys.executable)
    state = host_job.read_state("p1")
    assert spent >= host_job.PHASE_SECS["key_wait"]
    assert state["key_state"] == job_key.NOT_DELIVERED
    assert state["key_error"] == job_key.WAIT_TIMED_OUT
    assert not state["key_public"] and not state["key_run"]
    assert not (Path(host_job.pod_dir("p1")) / job_key.PRIVATE_LEAF).exists()


def test_a_wait_on_a_host_that_is_not_attached_never_starts(host_job, monkeypatch) -> None:
    monkeypatch.delenv("KCHP_CONFINE")
    assert job_key.wait(host_job, "p1", sys.executable) == 0.0
    assert host_job.read_state("p1")["key_error"] == job_key.NOT_CONFINED
    with pytest.raises(host_job.JobError) as refused:
        job_key.remove(host_job)
    assert refused.value.code == job_key.NOT_CONFINED


@pytest.mark.parametrize(
    "state",
    [
        {"phase": "provisioning", "key_run": RUN},
        {"phase": "key_wait", "key_run": "f" * 32},
        {"phase": "key_wait", "key_run": RUN, "key_state": "delivered"},
    ],
)
def test_a_pack_for_no_waiting_run_never_reaches_the_helper(host_job, monkeypatch, state) -> None:
    host_job.write_state("p1", key_python=sys.executable, **state)
    private = Path(host_job.pod_dir("p1")) / job_key.PRIVATE_LEAF
    private.write_bytes(b"x" * 32)
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO("A" * 80 + "\n"))
    with pytest.raises(host_job.JobError) as refused:
        job_key.deliver(host_job, "p1", RUN)
    assert refused.value.code == job_key.NOT_WAITING and private.exists()


def test_a_wait_without_a_usable_python_lets_the_pod_go_up_signed_out(host_job) -> None:
    job_key.wait(host_job, "p1", "")
    assert host_job.read_state("p1")["key_error"] == job_key.PYTHON_UNUSABLE


def test_another_pod_can_receive_during_a_keyed_boot_but_removal_waits(
    host_job, monkeypatch
) -> None:
    crew = job_key.crew_dir(host_job)
    assert job_key.save_key(crew, KEY) == ""
    host_job.write_state("p1", key_state=job_key.DELIVERED)
    host_job.write_state("p2", phase="key_wait", key_run=RUN, key_python=sys.executable)
    folder = host_job.pod_dir("p2")
    public = _helper("receive", folder)["public"]
    pack = seal.seal(seal.pod_pack(KEY, "api_key", run=RUN, pod="p2", public=public), public)
    monkeypatch.setattr(sys, "stdin", io.StringIO(pack + "\n"))
    # Take real independent flock descriptors; a conflict needs no polling in this test.
    lock = job_key._locked
    monkeypatch.setattr(job_key, "_locked", lambda job, *_, **kw: lock(job, 0, **kw))
    with job_key.up_sign_in(host_job, "p1") as mode:
        assert mode == job_key.SIGN_IN_FLAG_KEY
        assert job_key.deliver(host_job, "p2", RUN) == {"key": job_key.DELIVERED}
        with pytest.raises(host_job.JobError) as error:
            job_key.remove(host_job)
        assert error.value.code == job_key.KEY_BUSY and job_key.has_key(crew)
    assert job_key.remove(host_job)["removed"] is True


def test_wait_never_changes_the_delivery_state_without_its_lock(host_job, monkeypatch) -> None:
    @contextlib.contextmanager
    def busy(*_args, **_kwargs):
        yield False

    monkeypatch.setitem(host_job.PHASE_SECS, "key_wait", 0)
    monkeypatch.setattr(job_key, "_locked", busy)
    host_job.write_state("p1", phase="provisioning")
    with pytest.raises(host_job.JobError) as error:
        job_key.wait(host_job, "p1", sys.executable)
    assert error.value.code == job_key.KEY_BUSY
    state = host_job.read_state("p1")
    assert state["key_state"] == "" and state["key_run"] and state["key_public"]
    assert (Path(host_job.pod_dir("p1")) / job_key.PRIVATE_LEAF).is_file()


# ── the verb on the wire ──


def test_the_key_verb_carries_its_pack_on_standard_input_only() -> None:
    pack = "A" * 120
    text = hps.script("key", "p1", RUN, stdin=pack, files=hps.ATTACHED_JOB_FILES)
    last = text.rstrip().splitlines()
    assert last[-3].endswith(f"key p1 {RUN} <<'KCHP_PACK_END'")
    assert last[-2:] == [pack, "KCHP_PACK_END"]
    for refused in (
        lambda: hps.script("key", "p1", RUN, stdin=pack),
        lambda: hps.script("key", "p1", RUN, files=hps.ATTACHED_JOB_FILES),
        lambda: hps.script(
            "key", "p1", RUN, stdin="a\nKCHP_PACK_END", files=hps.ATTACHED_JOB_FILES
        ),
        lambda: hps.script("status", "p1", stdin=pack, files=hps.ATTACHED_JOB_FILES),
        lambda: hps.script("key_remove"),
    ):
        with pytest.raises(hps.ScriptRefused):
            refused()
    assert "host_pod_key.py" not in hps.script("status", "p1")
    assert "host_pod_key.py" in hps.script("status", "p1", files=hps.ATTACHED_JOB_FILES)


# ── the removal ──


class _Lane:
    """A transport whose ``run`` answers ``key_remove`` or cannot reach the host."""

    job_files = hps.ATTACHED_JOB_FILES

    def __init__(self) -> None:
        self.reachable = False
        self.verbs: list[str] = []
        self.status = {"ok": True, "phase": "up", "pod": {"status": "up"}}

    def run(self, script: str, *, timeout_secs: float) -> PodRunResult:
        found = re.search(r'exec "\$KCHO_PY" "\$J" (\S+)', script)
        verb = found.group(1) if found else ""
        self.verbs.append(verb)
        if not self.reachable:
            raise PodTransportError("host_unreachable: the host did not answer")
        answer = {"ok": True, "removed": True} if verb == "key_remove" else {"ok": True}
        if verb == "status":
            answer = dict(self.status)
        return PodRunResult(0, hps.RESULT_MARK + json.dumps(answer) + "\n", "")

    def close_shared(self) -> None:
        pass


@pytest.fixture()
def removal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("KIROCREW_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    rows: list[dict] = []
    monkeypatch.setattr(
        "kiro_crew.sel.sel", lambda: SimpleNamespace(log_api_access=lambda **kw: rows.append(kw))
    )
    monkeypatch.setattr(hosts, "grant_refusal", lambda _app: "")
    lane = _Lane()
    monkeypatch.setattr(
        st, "read_config", lambda *_: st.SshConfig("u", "h.example.test", 22, True, False)
    )
    monkeypatch.setattr(
        "kiro_crew.cloud.pod_key_seam._pod_sign_in",
        lambda: SimpleNamespace(saved_mode=lambda: "host"),
    )
    monkeypatch.setattr(hpk, "_transport", lambda _job: lane)
    monkeypatch.setattr(ae.AttachEngine, "pod_transport", lambda self, **_kw: lane)
    monkeypatch.setattr("kiro_crew.cloud.pod_key_seam.has_pod_key_to_send", lambda: False)
    limits = SimpleNamespace(max_live_per_app=2, lifetime_hours=4, sizes=[], max_attached_per_app=2)
    monkeypatch.setattr(hosts, "_limits", lambda: limits)
    state = SimpleNamespace(
        owner_id="o",
        cloud_launch_sync=True,
        cloud_launch_store=lj.LaunchJobStore(root=tmp_path / "jobs"),
    )

    async def attach() -> Any:
        job = await ha.create(
            state,
            app="app1",
            destination="u@h.example.test",
            port=0,
            label="",
            facts={"user": "u", "hostname": "h.example.test", "resolved_port": 22},
        )
        facts = {"key_delivered": True, "preflight": {"ok": True}, "folder_made": True}
        return await ha.update_facts(state, job.id, facts)

    job = _run(attach())
    return SimpleNamespace(state=state, lane=lane, job=job, rows=rows)


def test_an_unreachable_host_keeps_the_removal_pending_with_its_last_error(removal) -> None:
    outcome = _run(hpk.after_sign_in_change(removal.state))
    assert outcome == {"removed": [], "pending": [removal.job.id]}
    view = hosts.host_view(removal.state.cloud_launch_store.get(removal.job.id))["attach"]
    assert view["key_remove_pending"] is True and view["key_delivered"] is True
    assert view["key_remove_error"].startswith("TransportFailed: host_unreachable")


def test_a_failed_removal_keeps_the_host_pending_whoever_ran_it(removal) -> None:
    error = _run(hpk.remove_on(removal.state, removal.job))
    fresh = removal.state.cloud_launch_store.get(removal.job.id)
    assert error and fresh.attach["key_remove_pending"] is True
    assert fresh.attach["key_remove_error"] == error


def test_first_delivery_rechecks_the_choice_after_recording_the_host(removal, monkeypatch) -> None:
    from kiro_crew.cloud import pod_key_seam

    state, job = removal.state, removal.job
    job.attach.update(key_acknowledged=True, key_delivered=False)
    state.cloud_launch_store.save(job)
    removal.lane.reachable = True
    choice = {"key": KEY}
    monkeypatch.setattr(pod_key_seam, "has_pod_key_to_send", lambda: bool(choice["key"]))
    monkeypatch.setattr(pod_key_seam, "pod_key_to_send", lambda: choice["key"])
    note = ha.update_facts

    async def withdraw_before_write(state, job_id, facts):
        if facts.get("key_sent_at"):
            choice["key"] = ""
            await hpk.after_sign_in_change(state)
        return await note(state, job_id, facts)

    monkeypatch.setattr(ha, "update_facts", withdraw_before_write)
    answer = {"key_run": RUN, "key_public": seal.new_receiver()[1]}
    _run(hpk._send(state, job.id, "p1", removal.lane, answer))
    assert "key" not in removal.lane.verbs


def test_first_contact_recovers_a_withdrawal_without_a_pending_mark(removal) -> None:
    removal.lane.reachable = True
    job = removal.job
    job.app_pods = ["p1"]
    removal.state.cloud_launch_store.save(job)
    assert not job.attach.get("key_remove_pending")
    state = SimpleNamespace(
        owner_id="o", cloud_launch_store=lj.LaunchJobStore(removal.state.cloud_launch_store.root)
    )
    sdk = hosts.AppHostsSDK("app1", http_app={"state": state})
    _run(sdk.pod(job.id, "status", "p1"))
    assert removal.lane.verbs == ["key_remove", "status"]
    assert not hpk.may_hold_key(state.cloud_launch_store.get(job.id))


def test_an_unread_mode_is_not_a_withdrawal(removal, monkeypatch) -> None:
    monkeypatch.setattr("kiro_crew.cloud.pod_key_seam._pod_sign_in", lambda: None)
    sdk = hosts.AppHostsSDK("app1", http_app={"state": removal.state})
    with pytest.raises(hosts.AppHostRefused) as refused:
        _run(sdk.pod(removal.job.id, "restart", "p1"))
    assert refused.value.code == hpk.KEY_REMOVE_FAILED
    assert not removal.lane.verbs
    assert removal.state.cloud_launch_store.get(removal.job.id).attach["key_delivered"]


def test_reenabling_key_mode_does_not_erase_an_interrupted_withdrawal(removal, monkeypatch) -> None:
    from aiohttp import web

    from kiro_crew.cloud import pod_key_seam
    from kiro_crew.dashboard.handlers import pod_sign_in
    from kiro_crew.owner_actions import kinds_pods
    from kiro_crew.owner_actions.model import Actor

    choice = {"key_mode": False}

    async def save_choice(args, caller, *, owner):
        choice["key_mode"] = True
        return web.json_response({"ok": True})

    monkeypatch.setattr(pod_sign_in, "save_choice", save_choice)
    monkeypatch.setattr(
        pod_key_seam,
        "_pod_sign_in",
        lambda: SimpleNamespace(saved_mode=lambda: "api_key" if choice["key_mode"] else "host"),
    )
    monkeypatch.setattr(pod_key_seam, "has_pod_key_to_send", lambda: choice["key_mode"])
    actor = Actor(via="page", host_owner=True)
    status, _ = _run(kinds_pods.set_mode(removal.state, {"mode": "api_key"}, actor))
    assert status == 200
    removal.lane.reachable = True
    job = removal.state.cloud_launch_store.get(removal.job.id)
    assert not _run(hpk.pending_first(removal.state, job))
    assert removal.lane.verbs == ["key_remove"]


@pytest.mark.parametrize("verb", ["up", "restart"])
def test_a_pending_removal_runs_first_and_refuses_to_boot_while_it_fails(removal, verb) -> None:
    _run(hpk.after_sign_in_change(removal.state))
    removal.job = removal.state.cloud_launch_store.get(removal.job.id)
    removal.job.app_pods = ["p1"]
    removal.state.cloud_launch_store.save(removal.job)
    sdk = hosts.AppHostsSDK("app1", http_app={"state": removal.state})
    with pytest.raises(hosts.AppHostRefused) as refused:
        _run(sdk.pod(removal.job.id, verb, "p1", checkout="/x", commit="a" * 40))
    assert refused.value.code == hpk.KEY_REMOVE_FAILED
    assert removal.lane.verbs[-1] == "key_remove"
    removal.lane.reachable = True
    removal.lane.verbs.clear()
    fresh = removal.state.cloud_launch_store.get(removal.job.id)
    fresh.app_pods = ["p1"]
    removal.state.cloud_launch_store.save(fresh)
    _run(sdk.pod(removal.job.id, "status", "p1"))
    assert removal.lane.verbs == ["key_remove", "status"]
    view = hosts.host_view(removal.state.cloud_launch_store.get(removal.job.id))["attach"]
    assert view["key_remove_pending"] is False and view["key_delivered"] is False
    assert view["key_remove_error"] == ""


def test_a_detach_removes_the_key_first_and_says_when_it_could_not(removal) -> None:
    updated, info = _run(ha.detach(removal.state, removal.job))
    assert removal.lane.verbs[0] == "key_remove"
    assert info["key_left"] is True and ha.KEY_LEFT in info["left_behind"]
    assert updated.removed_at


@pytest.mark.parametrize("reachable", [True, False])
def test_removing_an_attached_host_that_holds_the_key_says_whether_it_went(
    removal, reachable
) -> None:
    removal.lane.reachable = reachable
    sdk = hosts.AppHostsSDK("app1", http_app={"state": removal.state})
    view = _run(sdk.remove(removal.job.id))
    assert removal.lane.verbs[0] == "key_remove"
    assert view["removal"] == "detach" and view["key_left"] is (not reachable)
    if reachable:
        assert ha.KEY_REMOVED in view["left_behind"] and ha.KEY_LEFT not in view["left_behind"]
    else:
        assert ha.KEY_LEFT in view["left_behind"] and ha.KEY_REMOVED not in view["left_behind"]
    rows = [r for r in removal.rows if r["operation"] == "hosts.pod.key_remove"]
    assert [r["outcome"] for r in rows] == ["allowed" if reachable else "failure"]


def test_removing_a_host_that_never_held_the_key_says_nothing_of_it(removal) -> None:
    removal.lane.reachable = True
    fresh = removal.state.cloud_launch_store.get(removal.job.id)
    fresh.attach = {**fresh.attach, "key_delivered": False}
    removal.state.cloud_launch_store.save(fresh)
    sdk = hosts.AppHostsSDK("app1", http_app={"state": removal.state})
    view = _run(sdk.remove(removal.job.id))
    assert view["key_left"] is False
    assert ha.KEY_REMOVED not in view["left_behind"] and ha.KEY_LEFT not in view["left_behind"]


@pytest.mark.parametrize(
    "key_state,started", [("", True), ("delivered", False), ("not_delivered", False)]
)
def test_a_status_starts_a_delivery_only_for_a_wait_still_open(
    removal, monkeypatch, key_state, started
) -> None:
    """The host keeps the phase ``key_wait`` a moment after a pack opened; a status read then
    must not start a second delivery (which would send a second pack)."""
    removal.lane.reachable = True
    fresh = removal.state.cloud_launch_store.get(removal.job.id)
    fresh.attach = {**fresh.attach, "key_delivered": False}
    fresh.app_pods = ["p1"]
    removal.state.cloud_launch_store.save(fresh)
    removal.lane.status = {"ok": True, "phase": "key_wait", "key_state": key_state, "pod": {}}
    seen: list[str] = []
    monkeypatch.setattr(hpk, "start_delivery", lambda state, job, name: seen.append(name))
    sdk = hosts.AppHostsSDK("app1", http_app={"state": removal.state})
    _run(sdk.pod(removal.job.id, "status", "p1"))
    assert seen == (["p1"] if started else [])


@pytest.mark.parametrize("key_state,sealed", [("", 1), ("delivered", 0)])
def test_a_delivery_seals_only_for_a_wait_still_open(removal, monkeypatch, key_state, sealed):
    """A status read in flight while the pack opened can start a second delivery: its own
    read finds the wait closed and it seals nothing."""
    removal.lane.reachable = True
    removal.lane.status = {
        "ok": True,
        "phase": "key_wait",
        "key_state": key_state,
        "key_run": RUN,
        "key_public": "A" * 43,
        "pod": {},
    }
    seen: list[dict] = []

    async def _send(state: Any, job_id: str, name: str, transport: Any, answer: dict) -> None:
        seen.append(answer)

    monkeypatch.setattr(hpk, "_send", _send)
    _run(hpk._deliver(removal.state, removal.job.id, "p1"))
    assert len(seen) == sealed


# ── an up of a pod that already runs ──


def test_an_already_running_pod_reports_its_own_delivery_not_the_hosts_key(
    host_job, monkeypatch
) -> None:
    """Pod A booted signed out; pod B's delivery later saved the key on the host."""
    monkeypatch.setattr(host_job, "prepare", lambda: None)
    monkeypatch.setattr(host_job, "unit_active", lambda name: False)
    monkeypatch.setattr(host_job, "already_running", lambda name, commit: {"status": "up"})
    monkeypatch.setattr(job_key, "has_key", lambda crew: True)
    args = ["pa", "a" * 40, "github", "0", "0", "-", hps.REPO_URL, "-", "main", "-"]
    host_job.write_state("pa", phase="up", key_state=job_key.NOT_DELIVERED)
    answer = host_job.start(args)
    assert answer["outcome"] == "already_running"
    assert answer["key_state"] == job_key.NOT_DELIVERED and answer["key_saved"] is True
    host_job.write_state("pa", key_state=job_key.DELIVERED)
    assert host_job.start(args)["key_state"] == job_key.DELIVERED
    monkeypatch.setattr(job_key, "has_key", lambda crew: False)
    assert host_job.start(args)["key_saved"] is False


@pytest.mark.parametrize(
    ("answer", "delivered"),
    [
        ({"key_state": "", "key_saved": True}, False),
        ({"key_state": job_key.NOT_DELIVERED}, False),
        ({"key_state": job_key.DELIVERED, "key_saved": True}, True),
        ({"key_state": job_key.DELIVERED, "key_saved": False}, False),
        ({"key_state": job_key.DELIVERED}, False),
    ],
)
def test_an_already_running_up_says_signed_in_only_for_this_pods_delivery(
    answer, delivered
) -> None:
    from kiro_crew.apps import host_pods_sdk as hp

    carry = hpk.Carry(True, hpk.KEY_PENDING, hpk.KEY_PENDING_NOTE)
    view = hp._up_sign_in(None, None, "pa", carry, "already_running", answer)
    assert view["key_delivered"] is delivered
    assert view["sign_in_code"] == ("" if delivered else hpk.KEY_NOT_CARRIED)


@pytest.mark.parametrize(
    ("answer", "delivered", "note"),
    [
        ({"key_state": job_key.DELIVERED, "key_saved": True}, True, hpk.KEY_DELIVERED_NOTE),
        ({"key_state": job_key.DELIVERED, "key_saved": False}, False, hpk.KEY_WITHDRAWN_NOTE),
        ({"key_state": job_key.DELIVERED}, False, hpk.KEY_WITHDRAWN_NOTE),
        ({"phase": "up", "key_state": "", "key_saved": True}, False, hpk.KEY_NOT_CARRIED_NOTE),
    ],
)
def test_a_status_says_signed_in_only_while_the_host_still_holds_the_key(
    answer, delivered, note
) -> None:
    """``key_state`` is the pod's delivery history; a key withdrawn since (a restart after
    the owner took it off) signs nobody in, as the host's ``pod up`` decides."""
    seen = hpk.status_sign_in(answer)
    assert seen["key_delivered"] is delivered and seen["sign_in_note"] == note
    carry = hpk.Carry(True, hpk.KEY_PENDING, hpk.KEY_PENDING_NOTE)
    from kiro_crew.apps import host_pods_sdk as hp

    if answer.get("key_state") == job_key.DELIVERED:
        view = hp._up_sign_in(None, None, "pa", carry, "already_running", answer)
        assert view["key_delivered"] is delivered and view["sign_in_note"] == note


def test_the_gateways_key_busy_code_is_the_host_jobs() -> None:
    assert hpk.KEY_BUSY == job_key.KEY_BUSY


# ── the recipient at every call of a delivery and a removal ──


def _moved(monkeypatch: pytest.MonkeyPatch, after: int = 0) -> None:
    """The saved destination names another account after *after* reads."""
    seen = {"reads": 0}
    attached = st.SshConfig("u", "h.example.test", 22, True, False)
    moved = st.SshConfig("u", "other.example.test", 22, True, False)

    def read(*_args: Any) -> Any:
        seen["reads"] += 1
        return attached if seen["reads"] <= after else moved

    monkeypatch.setattr(st, "read_config", read)


def test_a_delivery_reads_no_status_once_the_destination_moved(removal, monkeypatch) -> None:
    monkeypatch.setattr(hpk, "_transport", _REAL_TRANSPORT)
    removal.lane.reachable = True
    removal.lane.status = {"ok": True, "phase": "key_wait", "key_state": "", "pod": {}}
    _moved(monkeypatch)
    _run(hpk._deliver(removal.state, removal.job.id, "p1"))
    assert removal.lane.verbs == []


def test_a_removal_sends_nothing_when_the_destination_moves_before_it_runs(
    removal, monkeypatch
) -> None:
    monkeypatch.setattr(hpk, "_transport", _REAL_TRANSPORT)
    removal.lane.reachable = True
    _moved(monkeypatch, after=1)
    error = _run(hpk.remove_on(removal.state, removal.job))
    assert error.startswith(hpk.RECIPIENT_CHANGED + ":") and removal.lane.verbs == []
    fresh = removal.state.cloud_launch_store.get(removal.job.id)
    assert fresh.attach["key_remove_pending"] is True


def test_a_detach_stops_no_pod_once_the_destination_moved(removal, monkeypatch) -> None:
    """The alias moves right after the key went (the removal's reads before and after
    its call); the pods' down then reaches no other account."""
    removal.lane.reachable = True
    fresh = removal.state.cloud_launch_store.get(removal.job.id)
    fresh.app_pods = ["p1"]
    removal.state.cloud_launch_store.save(fresh)
    _moved(monkeypatch, after=2)
    _updated, info = _run(ha.detach(removal.state, fresh))
    assert removal.lane.verbs == ["key_remove"] and info["pods_left"] == ["p1"]
    assert info["left_behind"].startswith(hpk.RECIPIENT_NOTE)


class _BusyOnce(_Lane):
    """A host whose first ``key_remove`` meets a pod boot holding the key lock."""

    def __init__(self) -> None:
        super().__init__()
        self.reachable = True
        self.busy = 1

    def run(self, script: str, *, timeout_secs: float) -> PodRunResult:
        found = re.search(r'exec "\$KCHO_PY" "\$J" (\S+)', script)
        if found and found.group(1) == "key_remove" and self.busy:
            self.busy -= 1
            self.verbs.append("key_remove")
            answer = {"ok": False, "code": job_key.KEY_BUSY, "detail": "a boot holds the lock"}
            return PodRunResult(0, hps.RESULT_MARK + json.dumps(answer) + "\n", "")
        return super().run(script, timeout_secs=timeout_secs)


def test_a_detach_removes_the_key_again_after_the_downs_end_a_boot_holding_it(
    removal, monkeypatch
) -> None:
    lane = _BusyOnce()
    monkeypatch.setattr(hpk, "_transport", lambda _job: lane)
    monkeypatch.setattr(ae.AttachEngine, "pod_transport", lambda self, **_kw: lane)
    fresh = removal.state.cloud_launch_store.get(removal.job.id)
    fresh.app_pods = ["p1"]
    removal.state.cloud_launch_store.save(fresh)
    updated, info = _run(ha.detach(removal.state, fresh))
    assert lane.verbs == ["key_remove", "down", "key_remove"]
    assert info["key_left"] is False and ha.KEY_REMOVED in info["left_behind"]
    assert updated.attach["key_remove_pending"] is False


def test_a_detach_does_not_ask_a_host_that_answered_nothing_twice(removal) -> None:
    fresh = removal.state.cloud_launch_store.get(removal.job.id)
    fresh.app_pods = ["p1"]
    removal.state.cloud_launch_store.save(fresh)
    _updated, info = _run(ha.detach(removal.state, fresh))
    assert removal.lane.verbs == ["key_remove", "down"] and info["key_left"] is True


# ── another attachment of the same account ──


def _second_alias(removal: Any, *, acknowledged: bool) -> Any:
    async def attach() -> Any:
        other = await ha.create(
            removal.state,
            app="app1",
            destination="u@alias.example.test",
            port=0,
            label="",
            facts={"user": "u", "hostname": "h.example.test", "resolved_port": 22},
        )
        return await ha.update_facts(
            removal.state, other.id, {"key_acknowledged": acknowledged, "preflight": {"ok": True}}
        )

    return _run(attach())


@pytest.mark.parametrize("acknowledged", [True, False])
def test_a_detach_leaves_the_key_to_another_attachment_of_the_same_account(
    removal, monkeypatch, acknowledged
) -> None:
    removal.lane.reachable = True
    monkeypatch.setattr("kiro_crew.cloud.pod_key_seam.has_pod_key_to_send", lambda: True)
    other = _second_alias(removal, acknowledged=acknowledged)
    _updated, info = _run(ha.detach(removal.state, removal.job))
    kept = removal.state.cloud_launch_store.get(other.id)
    if acknowledged:
        assert "key_remove" not in removal.lane.verbs and info["key_left"] is True
        assert ha.KEY_KEPT in info["left_behind"] and ha.KEY_REMOVED not in info["left_behind"]
        assert hpk.may_hold_key(kept), "the keeper takes on the removal"
    else:
        assert removal.lane.verbs[0] == "key_remove" and info["key_left"] is False
        assert ha.KEY_KEPT not in info["left_behind"] and not hpk.may_hold_key(kept)


def test_a_detach_removes_the_key_when_pods_no_longer_use_it_even_if_shared(removal) -> None:
    removal.lane.reachable = True
    _second_alias(removal, acknowledged=True)
    _updated, info = _run(ha.detach(removal.state, removal.job))
    assert removal.lane.verbs[0] == "key_remove" and ha.KEY_KEPT not in info["left_behind"]
