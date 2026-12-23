"""The host side of ``ctx.hosts.pod*``: ``cloud/host_pod_job.py`` and the bundle it takes.

What is pinned, each from a run on a real launched host:

* the job turns lingering on whenever ``Linger`` is not ``yes``, even when a bus already
  exists (the Run Command's own login makes one), checks it afterwards, and fails
  ``no_linger`` when it cannot;
* a phase that is not final reads ``failed`` once its unit is gone or its deadline has
  passed, and a job systemd stops writes ``failed`` itself;
* the documents ``kirocrew pod`` prints are read whole, the indented ``pod api``
  envelope included, and the answer line fits what a Run Command keeps;
* the pod's token leaves the host only to the connection that proves the one-time
  secret, over the forward, and is never printed;
* a partial-clone checkout ships without lazy fetching, or is refused at once.

Nothing here runs on a real host: ``run`` is replaced by a recorder where a command
would run, and the receiver, the handout and git run for real on loopback and in
``tmp_path``.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import pytest
from host_pod_git_helpers import git as _git
from host_pod_git_helpers import git_env

from kiro_crew.cloud import host_pod_bundle as hb
from kiro_crew.cloud import host_pod_job as job_mod
from kiro_crew.cloud import host_pod_transport as tr
from kiro_crew.pod import cli as pod_cli
from kiro_crew.testing.wait import FALLBACK_TIMEOUT_SECS, default_timeout, wait_until

POD = "fix-login"
PUBLIC_URL = "https://github.com/kirodotdev/KiroCrew.git"
POD_TOKEN = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJwb2QifQ.c2lnbmF0dXJlLXRlc3Qtb25seQ"


class _Commands:
    """Stands in for ``host_pod_job.run``: answers by argv prefix, records every call."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.rules: list[tuple[tuple[str, ...], Callable[[list[str]], tuple[int, str, str]]]] = []

    def on(self, prefix: tuple[str, ...], answer: Any) -> None:
        handler = answer if callable(answer) else (lambda _argv, a=answer: a)
        self.rules.insert(0, (prefix, handler))

    def __call__(
        self, argv: list, *, timeout: float = 600, cwd: str = "", pod: bool = False
    ) -> Any:
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        for prefix, handler in self.rules:
            if tuple(argv[: len(prefix)]) == prefix:
                rc, out, err = handler(argv)
                return subprocess.CompletedProcess(argv, rc, out, err)
        return subprocess.CompletedProcess(argv, 0, "", "")

    def ran(self, *prefix: str) -> bool:
        return any(tuple(c[: len(prefix)]) == prefix for c in self.calls)


@pytest.fixture(autouse=True)
def _systemd_host(_floor_monkeypatch: pytest.MonkeyPatch) -> None:
    """These pin the systemd runner, whatever the machine running them was booted with."""
    _floor_monkeypatch.setenv(job_mod.BACKEND_ENV, "systemd")


@pytest.fixture()
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Commands:
    commands = _Commands()
    runtime = tmp_path / "run-user"
    runtime.mkdir()
    (runtime / "bus").write_text("", encoding="utf-8")
    real_env = job_mod.env

    def _env() -> dict:
        out = real_env()
        out["XDG_RUNTIME_DIR"] = str(runtime)
        return out

    monkeypatch.setattr(job_mod, "ROOT", str(tmp_path / "hostroot"))
    monkeypatch.setattr(job_mod, "env", _env)
    monkeypatch.setattr(job_mod, "run", commands)
    monkeypatch.setattr(job_mod, "kirocrew", lambda: "/home/u/.local/bin/kirocrew")
    commands.on(("id", "-un"), (0, "ec2-user\n", ""))
    return commands


# ── F1: lingering decides, not a bus ──


def _time_with_sleep(sleep):
    """The host job's own ``time`` binding with *sleep* replaced; the stdlib module stays."""
    import time as stdlib_time

    names = {n: getattr(stdlib_time, n) for n in dir(stdlib_time) if not n.startswith("__")}
    names["sleep"] = sleep
    return SimpleNamespace(**names)


def test_lingering_is_turned_on_although_a_bus_already_exists(host) -> None:
    linger = {"value": "no"}
    host.on(("loginctl", "show-user"), lambda _a: (0, f"Linger={linger['value']}\n", ""))

    def _enable(_argv: list[str]) -> tuple[int, str, str]:
        linger["value"] = "yes"
        return 0, "", ""

    host.on(("sudo", "-n", "loginctl", "enable-linger"), _enable)
    job_mod.user_bus()
    assert host.ran("sudo", "-n", "loginctl", "enable-linger", "ec2-user")
    assert host.calls[-1][:3] == ["loginctl", "show-user", "ec2-user"]


def test_lingering_already_on_needs_no_sudo(host) -> None:
    host.on(("loginctl", "show-user"), (0, "Linger=yes\n", ""))
    job_mod.user_bus()
    assert not host.ran("sudo")


@pytest.mark.parametrize("enable", [(1, "", "sudo: a password is required"), (0, "", "")])
def test_lingering_that_cannot_be_turned_on_is_a_named_failure(host, enable) -> None:
    host.on(("loginctl", "show-user"), (0, "Linger=no\n", ""))
    host.on(("sudo",), enable)
    with pytest.raises(job_mod.JobError) as caught:
        job_mod.user_bus()
    assert caught.value.code == "no_linger"
    assert "sudo loginctl enable-linger ec2-user" in caught.value.detail


def test_start_never_starts_the_unit_without_lingering(host) -> None:
    host.on(("loginctl", "show-user"), (0, "Linger=no\n", ""))
    host.on(("sudo",), (1, "", "no"))
    with pytest.raises(job_mod.JobError):
        job_mod.start([POD, "a" * 40, "github", "0", "0", "-", PUBLIC_URL, "-", "main", "-"])
    assert not host.ran("systemd-run")


def test_a_unit_on_an_attached_host_carries_the_attach_controls(host, monkeypatch) -> None:
    """The user manager's environment has no ``KCHP_CONFINE``: the unit gets it by name."""
    from kiro_crew.cloud import host_pod_job_env as job_env

    monkeypatch.setenv(job_env.CONFINE_ENV, "1")
    monkeypatch.setenv(job_env.SUDO_ENV, "no")
    monkeypatch.setenv("KIRO_API_KEY", "not-for-the-unit")
    job_mod.systemd_run("kchp-" + POD, 60, ["run", POD])
    argv = next(c for c in host.calls if c[0] == "systemd-run")
    assert "--setenv=%s=1" % job_env.CONFINE_ENV in argv
    assert "--setenv=%s=no" % job_env.SUDO_ENV in argv
    assert any(a.startswith("--setenv=%s=" % job_env.LOGIN_PATH_ENV) for a in argv)
    assert not any("KIRO_API_KEY" in a for a in argv)


def _unit(
    host: _Commands,
    active: str,
    result: str = "signal",
    status: str = "15",
    *,
    pid: str = "",
    exited_mono: str = "0",
) -> None:
    pid = pid or ("4242" if active == "active" else "0")
    show = (
        f"LoadState=loaded\nActiveState={active}\nResult={result}\nExecMainStatus={status}\n"
        f"MainPID={pid}\nExecMainExitTimestampMonotonic={exited_mono}\n"
    )
    host.on(("systemctl", "--user", "show"), (0, show, ""))
    host.on(("journalctl",), (0, "Stopping kchp-fix-login.service...\n", ""))


def test_a_job_that_is_gone_reads_failed_with_what_is_known(host) -> None:
    job_mod.write_state(POD, phase="fetching", commit="a" * 40)
    _unit(host, "inactive")
    seen = job_mod.status(POD)
    assert seen["phase"] == "failed" and seen["job_running"] is False
    assert seen["error"].startswith("job_gone:") and "fetching" in seen["error"]
    assert "result signal" in seen["error"] and "Stopping" in seen["log_tail"]
    assert job_mod.read_state(POD)["phase"] == "failed"


@pytest.mark.parametrize("active", ["active", "deactivating"])
def test_a_killed_job_reads_failed_in_the_same_read(host, active) -> None:
    """The job's process is gone while the unit still stops what it started."""
    job_mod.write_state(POD, phase="provisioning")
    _unit(host, active, result="success", status="9", pid="0")
    seen = job_mod.status(POD)
    assert seen["phase"] == "failed" and seen["job_running"] is False
    assert seen["error"].startswith("job_gone:") and "provisioning" in seen["error"]
    assert host.ran("systemctl", "--user", "stop", "kchp-" + POD)


def test_a_failed_jobs_phase_began_when_its_process_exited(host) -> None:
    job_mod.write_state(POD, phase="fetching")
    state = job_mod.read_state(POD)
    state["phase_at"] = time.time() - 100
    job_mod.write_json(os.path.join(job_mod.pod_dir(POD), "state.json"), state)
    exited = time.monotonic() - 50
    _unit(host, "inactive", exited_mono=str(int(exited * 1e6)))
    seen = job_mod.status(POD)
    assert seen["phase"] == "failed"
    assert abs((time.time() - seen["phase_since"]) - 50) < 5
    assert seen["updated_at"] >= seen["phase_since"] + 45


def test_a_failed_job_with_no_exit_time_is_dated_when_it_was_found(host) -> None:
    job_mod.write_state(POD, phase="fetching")
    before = time.time()
    _unit(host, "inactive")
    assert job_mod.status(POD)["phase_since"] >= before


def test_reload_noise_is_left_out_of_the_job_log(host) -> None:
    noise = (
        "Dec 21 host systemd[1]: Failed to open /run/user/1000/systemd/transient/kchp-x.service\n"
    )
    host.on(("journalctl",), (0, "kept line\n" + noise * 3, ""))
    assert job_mod.journal(POD, 20) == "kept line\n"


def test_a_running_phase_within_its_deadline_is_left_alone(host) -> None:
    job_mod.write_state(POD, phase="provisioning")
    _unit(host, "active")
    assert job_mod.status(POD)["phase"] == "provisioning"
    assert not host.ran("systemctl", "--user", "stop")


def test_a_phase_past_its_deadline_is_stopped_and_failed(host) -> None:
    job_mod.write_state(POD, phase="provisioning")
    state = job_mod.read_state(POD)
    state["phase_at"] = time.time() - job_mod.PHASE_SECS["provisioning"] - 5
    job_mod.write_json(os.path.join(job_mod.pod_dir(POD), "state.json"), state)
    _unit(host, "active")
    seen = job_mod.status(POD)
    assert seen["phase"] == "failed" and seen["error"].startswith("phase_timed_out:")
    assert host.ran("systemctl", "--user", "stop", "kchp-" + POD)


def test_a_fresh_start_has_a_grace_before_its_unit_exists(host) -> None:
    job_mod.write_state(POD, phase="starting")
    _unit(host, "inactive", result="success", status="0")
    assert job_mod.status(POD)["phase"] == "starting"


def test_a_job_systemd_stops_writes_failed_itself(host, monkeypatch) -> None:
    installed: dict[str, Any] = {}
    monkeypatch.setattr(job_mod.signal, "signal", lambda sig, fn: installed.update({sig: fn}))

    def _receive(*_a: Any) -> str:
        installed[job_mod.signal.SIGTERM](15, None)
        return ""

    monkeypatch.setattr(job_mod, "receive", _receive)
    with pytest.raises(job_mod.JobError):
        job_mod.run_job(
            [POD, "a" * 40, "bundle", "47123", "10", "b" * 64, PUBLIC_URL, "-", "main", "-"]
        )
    state = job_mod.read_state(POD)
    assert state["phase"] == "failed" and state["error"].startswith("job_stopped:")


# ── F3: the documents the host's CLI prints ──


def test_the_indented_api_envelope_is_read_whole(host) -> None:
    body = {"text": "line one\n}\n{not json", "nested": {"a": [1, {"b": "{"}]}}
    printed = pod_cli._api_envelope(POD, "GET", "/api/health", 200, True, body) + "\n"
    assert "\n" in printed.strip()
    host.on(("/home/u/.local/bin/kirocrew", "pod", "api"), (0, printed, ""))
    answer = job_mod.api(POD, "GET", "/api/health")
    assert answer["status"] == 200 and json.loads(answer["body"]) == body


def test_a_text_body_and_an_error_status_come_through(host) -> None:
    printed = pod_cli._api_envelope(POD, "GET", "/api/x", 404, False, "no\n{such}\nroute")
    host.on(("/home/u/.local/bin/kirocrew", "pod", "api"), (1, printed + "\n", ""))
    assert job_mod.api(POD, "GET", "/api/x") == {"status": 404, "body": "no\n{such}\nroute"}


def test_an_answer_too_big_for_a_run_command_is_refused(host) -> None:
    printed = pod_cli._api_envelope(POD, "GET", "/api/x", 200, True, "x" * 30000)
    host.on(("/home/u/.local/bin/kirocrew", "pod", "api"), (0, printed, ""))
    with pytest.raises(job_mod.JobError) as caught:
        job_mod.api(POD, "GET", "/api/x")
    assert caught.value.code == "answer_too_large"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"name": "a", "status": "up"}\n', {"name": "a", "status": "up"}),
        ('provisioning...\n{not json\n{"status": "up", "port": 1}\n', {"status": "up", "port": 1}),
        (
            '{\n  "status": 200,\n  "body": {\n    "x": 1\n  }\n}\ntrailing\n',
            {"status": 200, "body": {"x": 1}},
        ),
        ('{"a": 1}\n{"b": 2}\n', {"b": 2}),
        ("no document\n", {}),
        ("", {}),
    ],
)
def test_the_last_document_is_found_in_either_shape(text, expected) -> None:
    assert job_mod.last_document(text) == expected


# ── F8: what a remote pod reports ──


def test_status_passes_the_sign_in_keys_by_name(host) -> None:
    job_mod.write_state(POD, phase="up", commit="a" * 40)
    doc = {"status": "up", "port": 6123, "health": 200, "sign_in": "api_key", "home": "/h"}
    host.on(("/home/u/.local/bin/kirocrew", "pod", "status"), (0, json.dumps(doc) + "\n", ""))
    _unit(host, "inactive", result="success", status="0")
    seen = job_mod.status(POD)
    assert seen["pod"] == {"status": "up", "port": 6123, "health": 200, "sign_in": "api_key"}


def test_restart_waits_for_health(host, monkeypatch) -> None:
    monkeypatch.setattr(
        job_mod, "time", _time_with_sleep(lambda _s: None)
    )  # flake-ok: removes a wait
    host.on(("loginctl", "show-user"), (0, "Linger=yes\n", ""))
    host.on(
        ("/home/u/.local/bin/kirocrew", "pod", "restart"),
        (0, '{"status": "up", "port": 6123}\n', ""),
    )
    answers = iter([0, 0, 200])

    def _status(_argv: list[str]) -> tuple[int, str, str]:
        return 0, json.dumps({"status": "up", "health": next(answers)}) + "\n", ""

    host.on(("/home/u/.local/bin/kirocrew", "pod", "status"), _status)
    assert job_mod.restart(POD) == {"pod": {"status": "up", "port": 6123, "health": 200}}


def test_logs_carry_the_pods_own_log(host) -> None:
    host.on(("/home/u/.local/bin/kirocrew", "pod", "logs"), (0, "", ""))
    host.on(
        ("/home/u/.local/bin/kirocrew", "pod", "logs", POD, "-n", "20", "--json"),
        (0, json.dumps({"name": POD, "lines": 20, "log": "gateway ready\n"}) + "\n", ""),
    )
    host.on(("journalctl",), (0, "job line\n", ""))
    assert job_mod.logs(POD, 20) == {"pod_log": "gateway ready\n", "job_log": "job line\n"}


def test_logs_fall_back_to_the_text_form(host) -> None:
    host.on(("/home/u/.local/bin/kirocrew", "pod", "logs"), (0, "text form\n", ""))
    host.on(
        ("/home/u/.local/bin/kirocrew", "pod", "logs", POD, "-n", "5", "--json"),
        (0, json.dumps({"name": POD, "log": ""}) + "\n", ""),
    )
    assert job_mod.logs(POD, 5)["pod_log"] == "text form\n"


def test_the_answer_line_fits_what_a_run_command_keeps(capsys) -> None:
    job_mod.emit({"ok": True, "pod_log": "p" * 40000, "job_log": "j" * 9000 + "END"})
    line = capsys.readouterr().out.strip()
    assert len(line) <= job_mod.OUTPUT_BUDGET + len(job_mod.MARK)
    payload = json.loads(line[len(job_mod.MARK) :])
    assert payload["job_log"].endswith("END")


@pytest.mark.parametrize("outcome", ["stopped", "reclaimed"])
def test_down_resets_both_units_and_removes_the_worktree_and_state(host, outcome) -> None:
    job_mod.write_state(POD, phase="up")
    tree = Path(job_mod.ROOT) / "wt" / POD
    tree.mkdir(parents=True)
    host.on((job_mod.pod_bin(POD), "pod", "down"), (0, json.dumps({"outcome": outcome}), ""))
    assert job_mod.down(POD)["outcome"] == outcome
    for each in ("kchp-" + POD, "kchp-" + POD + "-token"):
        assert host.ran("systemctl", "--user", "reset-failed", each)
    assert not tree.exists() and not Path(job_mod.pod_dir(POD)).exists()


@pytest.mark.parametrize(
    ("rc", "document"),
    [
        (1, {"outcome": "failed", "error": "stop refused"}),
        (1, {"outcome": "stopped"}),
        (0, {"outcome": "handed_over"}),
        (0, {}),
    ],
)
def test_unconfirmed_down_preserves_the_worktree_and_state(host, rc, document) -> None:
    job_mod.write_state(POD, phase="up")
    tree = Path(job_mod.ROOT) / "wt" / POD
    tree.mkdir(parents=True)
    host.on((job_mod.pod_bin(POD), "pod", "down"), (rc, json.dumps(document), ""))
    with pytest.raises(job_mod.JobError) as caught:
        job_mod.down(POD)
    assert caught.value.code == "down_failed"
    assert tree.is_dir() and job_mod.read_state(POD)["phase"] == "up"


# ── F4: the pod's token crosses the forward alone ──


def _serve(tmp_path: Path, monkeypatch, secret: str) -> tuple[int, threading.Thread, dict]:
    monkeypatch.setattr(job_mod, "ROOT", str(tmp_path / "hostroot"))
    monkeypatch.setattr(job_mod, "HANDOUT_SECS", default_timeout())
    mints: list[list[str]] = []

    def _must(argv: list, code: str, **_k: Any) -> str:
        mints.append([str(a) for a in argv])
        return POD_TOKEN + "\n"

    monkeypatch.setattr(job_mod, "must", _must)
    monkeypatch.setattr(job_mod, "kirocrew", lambda: "kirocrew")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    out: dict[str, Any] = {"mints": mints}
    digest = hashlib.sha256(secret.encode()).hexdigest()

    def _go() -> None:
        try:
            out["answer"] = job_mod.serve(POD, port, digest)
        except job_mod.JobError as exc:
            out["error"] = exc.code

    thread = threading.Thread(target=_go, daemon=True)
    thread.start()
    marker = os.path.join(job_mod.pod_dir(POD), "handout.json")
    wait_until(lambda: job_mod.read_json(marker).get("phase") == "listening")
    return port, thread, out


def test_the_handout_gives_the_token_only_for_the_secret(tmp_path, monkeypatch, capsys) -> None:
    secret = "ab" * 32
    port, thread, out = _serve(tmp_path, monkeypatch, secret)
    with socket.create_connection(("127.0.0.1", port)) as wrong:
        wrong.sendall(b"cd" * 32 + b"\n")
        wrong.settimeout(5)
        assert wrong.recv(100) == b""
    assert out["mints"] == []
    monkeypatch.setattr(tr, "open_forward", lambda *a: (_Proc(), port))
    monkeypatch.setattr(tr, "close_forward", lambda _p: None)
    assert tr.fetch_token(None, port, secret) == POD_TOKEN
    thread.join(FALLBACK_TIMEOUT_SECS)
    assert out["answer"] == {"handed": True} and len(out["mints"]) == 1
    assert out["mints"][0][1:4] == ["pod", "token", POD]
    assert POD_TOKEN not in capsys.readouterr().out


class _Proc:
    def poll(self) -> Any:
        return None

    def alive(self) -> bool:
        return True


def test_no_verb_prints_or_takes_a_token(host) -> None:
    from kiro_crew.cloud import host_pod_scripts as hps

    assert "token" not in hps.VERBS and "serve" not in hps.VERBS
    with pytest.raises(hps.ScriptRefused):
        hps.script("handout", POD, "48200", "not-a-digest")
    with pytest.raises(job_mod.JobError):
        job_mod.dispatch("token", [POD])


# ── F6: a partial-clone checkout ──


@pytest.fixture()
def partial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, str]:
    """A partial clone whose new commit sits on a branch it fetched without blobs."""
    import kiro_crew.sandbox as sandbox

    monkeypatch.setattr(
        sandbox, "sandboxed_spawn_argv", lambda argv, mode, env=None: (argv, dict(env or {}), None)
    )
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    text = "".join(f"line {i}\n" for i in range(3000))
    (seed / "f.txt").write_text(text, encoding="utf-8")
    _git(seed, "add", "f.txt")
    _git(seed, "commit", "-q", "-m", "A")
    _git(seed, "checkout", "-q", "-b", "pr")
    (seed / "f.txt").write_text(text.replace("line 5\n", "line five\n"), encoding="utf-8")
    _git(seed, "commit", "-q", "-am", "P1")
    _git(seed, "checkout", "-q", "main")
    public = tmp_path / "public.git"
    _git(tmp_path, "clone", "-q", "--bare", str(seed), str(public))
    _git(public, "config", "uploadpack.allowfilter", "true")
    _git(public, "config", "uploadpack.allowanysha1inwant", "true")
    work = tmp_path / "work"
    _git(tmp_path, "clone", "-q", "--filter=blob:none", f"file://{public}", str(work))
    _git(work, "fetch", "-q", "origin", "pr:refs/remotes/origin/pr")
    tip = _git(work, "rev-parse", "origin/pr", lazy=False)
    (tmp_path / "g.txt").write_text("new file\n", encoding="utf-8")
    blob = _git(work, "hash-object", "-w", str(tmp_path / "g.txt"), lazy=False)
    listing = _git(work, "ls-tree", tip, lazy=False) + f"\n100644 blob {blob}\tg.txt\n"
    tree = subprocess.run(
        ["git", "mktree", "--missing"],
        cwd=work,
        input=listing,
        capture_output=True,
        timeout=FALLBACK_TIMEOUT_SECS,
        text=True,
        encoding="utf-8",
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
    ).stdout.strip()
    head = _git(work, "commit-tree", tree, "-p", tip, "-m", "C", lazy=False)
    _git(work, "update-ref", "refs/heads/feat", head, lazy=False)
    _git(work, "symbolic-ref", "HEAD", "refs/heads/feat", lazy=False)
    _git(work, "remote", "set-url", "origin", PUBLIC_URL, lazy=False)
    return work, public, head


def test_a_partial_clone_of_the_public_repo_ships_without_lazy_fetching(partial, tmp_path) -> None:
    work, public, head = partial
    assert hb.promisor_remotes(str(work)) == ["origin"]
    bundle = hb.build(str(work), head)
    assert bundle.mode == "bundle" and bundle.data.startswith(b"# v2 git bundle\n")
    path = tmp_path / "in.bundle"
    path.write_bytes(bundle.data)
    host_repo = tmp_path / "host-repo"
    _git(
        tmp_path,
        "clone",
        "-q",
        "--filter=blob:none",
        "--no-checkout",
        f"file://{public}",
        str(host_repo),
    )
    assert job_mod.prerequisites(str(path)) == [_git(work, "rev-parse", "origin/main", lazy=False)]
    _git(host_repo, "fetch", "-q", str(path), "HEAD")
    assert _git(host_repo, "rev-parse", "FETCH_HEAD") == head
    tree = tmp_path / "wt"
    _git(host_repo, "worktree", "add", "-q", "--detach", str(tree), head)
    assert "line five" in (tree / "f.txt").read_text(encoding="utf-8")
    assert (tree / "g.txt").read_text(encoding="utf-8") == "new file\n"


def test_a_partial_clone_of_another_remote_is_refused_with_the_command(partial) -> None:
    work, public, head = partial
    _git(work, "remote", "set-url", "origin", f"file://{public}", lazy=False)
    _git(work, "remote", "add", "upstream", PUBLIC_URL, lazy=False)
    _git(work, "update-ref", "refs/remotes/upstream/main", "refs/remotes/origin/main", lazy=False)
    with pytest.raises(hb.BundleRefused) as caught:
        hb.build(str(work), head)
    assert caught.value.code == "partial_clone_missing"
    assert f"git -C {work} fetch --no-tags origin " in caught.value.detail


def test_a_git_call_past_the_build_deadline_is_killed_and_refused(partial) -> None:
    work, _public, _head = partial
    with pytest.raises(hb.BundleRefused) as caught:
        past = time.monotonic() - 1
        hb._git(str(work), "status", deadline=past)  # flake-ok: a deadline already past, no wait
    assert caught.value.code == "git_failed" and "did not finish" in caught.value.detail


def test_status_carries_when_the_phase_began_and_moves_with_it(host) -> None:
    job_mod.write_state(POD, phase="fetching")
    first = job_mod.read_state(POD)
    _unit(host, "active")
    seen = job_mod.status(POD)
    assert seen["phase_since"] == first["phase_at"] and seen["updated_at"] >= first["phase_at"]
    job_mod.write_state(POD, error="")
    assert job_mod.status(POD)["phase_since"] == first["phase_at"]
    job_mod.write_state(POD, phase="provisioning")
    assert job_mod.status(POD)["phase_since"] == job_mod.read_state(POD)["phase_at"]


def test_a_new_start_resets_when_the_phase_began(host, monkeypatch) -> None:
    job_mod.write_state(POD, phase="starting")
    stale = job_mod.read_state(POD)
    stale["phase_at"] = 1.0
    job_mod.write_json(os.path.join(job_mod.pod_dir(POD), "state.json"), stale)
    host.on(("loginctl", "show-user"), (0, "Linger=yes\n", ""))
    _unit(host, "inactive", result="success", status="0")
    seen: dict[str, float] = {}

    def _unit_started(*_a: Any) -> None:
        seen["phase_at"] = job_mod.read_state(POD)["phase_at"]
        job_mod.write_state(POD, phase="receiving")

    monkeypatch.setattr(job_mod, "systemd_run", _unit_started)
    job_mod.start([POD, "a" * 40, "github", "0", "0", "-", PUBLIC_URL, "-", "main", "-"])
    assert seen["phase_at"] > 1.0


def test_a_long_branch_from_a_blobless_clone_ships_as_deltas(tmp_path, monkeypatch) -> None:
    """A small commit on a long unpushed branch ships as a small bundle the host checks out.

    The branch edits one line of a large file in each commit. Shipped whole, the bundle
    would carry that file at least once (its compressed size); as deltas against the
    boundary it carries a few hundred bytes a commit.
    """
    import zlib

    import kiro_crew.sandbox as sandbox

    monkeypatch.setattr(
        sandbox, "sandboxed_spawn_argv", lambda argv, mode, env=None: (argv, dict(env or {}), None)
    )
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    big = "".join(f"line {i} {hashlib.sha256(str(i).encode()).hexdigest()}\n" for i in range(6000))
    (seed / "big.txt").write_text(big, encoding="utf-8")
    _git(seed, "add", "big.txt")
    _git(seed, "commit", "-q", "-m", "A")
    public = tmp_path / "public.git"
    _git(tmp_path, "clone", "-q", "--bare", str(seed), str(public))
    _git(public, "config", "uploadpack.allowfilter", "true")
    _git(public, "config", "uploadpack.allowanysha1inwant", "true")
    work = tmp_path / "work"
    _git(tmp_path, "clone", "-q", "--filter=blob:none", f"file://{public}", str(work))
    _git(work, "checkout", "-q", "-b", "long")
    text = big
    for i in range(12):
        text = text.replace(f"line {i * 400} ", f"edited {i * 400} ")
        (work / "big.txt").write_text(text, encoding="utf-8")
        _git(work, "commit", "-q", "-am", f"step {i}")
    (work / "small.txt").write_text("the commit under test\n", encoding="utf-8")
    _git(work, "add", "small.txt")
    _git(work, "commit", "-q", "-m", "small")
    _git(work, "remote", "set-url", "origin", PUBLIC_URL)
    head = _git(work, "rev-parse", "HEAD")
    bundle = hb.build(str(work), head)
    whole = len(zlib.compress(big.encode()))
    assert len(bundle.data) < whole / 10, (len(bundle.data), whole)
    path = tmp_path / "in.bundle"
    path.write_bytes(bundle.data)
    host_repo = tmp_path / "host-repo"
    _git(
        tmp_path,
        "clone",
        "-q",
        "--filter=blob:none",
        "--no-checkout",
        f"file://{public}",
        str(host_repo),
    )
    _git(host_repo, "fetch", "-q", str(path), "HEAD")
    tree = tmp_path / "wt"
    _git(host_repo, "worktree", "add", "-q", "--detach", str(tree), head)
    assert (tree / "big.txt").read_text(encoding="utf-8") == text
    assert (tree / "small.txt").exists()


def test_a_checkout_without_the_base_blob_ships_a_whole_pack(partial, tmp_path) -> None:
    """A thin pack needs the boundary's blob; without it the bundle is packed whole."""
    work, public, _head = partial
    base = _git(work, "rev-parse", "origin/main", lazy=False)
    bare = tmp_path / "bare-work"
    _git(
        tmp_path,
        "clone",
        "-q",
        "--filter=blob:none",
        "--no-checkout",
        f"file://{public}",
        str(bare),
    )
    edited = tmp_path / "f-edited.txt"
    edited.write_text("".join(f"line {i}\n" for i in range(3000)) + "tail\n", encoding="utf-8")
    blob = _git(bare, "hash-object", "-w", str(edited), lazy=False)
    tree = subprocess.run(
        ["git", "mktree", "--missing"],
        cwd=bare,
        input=f"100644 blob {blob}\tf.txt\n",
        capture_output=True,
        timeout=FALLBACK_TIMEOUT_SECS,
        text=True,
        encoding="utf-8",
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
    ).stdout.strip()
    head = _git(bare, "commit-tree", tree, "-p", base, "-m", "edit", lazy=False)
    _git(bare, "update-ref", "refs/heads/edit", head, lazy=False)
    _git(bare, "symbolic-ref", "HEAD", "refs/heads/edit", lazy=False)
    _git(bare, "remote", "set-url", "origin", PUBLIC_URL, lazy=False)
    _git(bare, "config", "core.bare", "false", lazy=False)
    bundle = hb.build(str(bare), head)
    path = tmp_path / "whole.bundle"
    path.write_bytes(bundle.data)
    host_repo = tmp_path / "host-whole"
    _git(
        tmp_path,
        "clone",
        "-q",
        "--filter=blob:none",
        "--no-checkout",
        f"file://{public}",
        str(host_repo),
    )
    _git(host_repo, "fetch", "-q", str(path), "HEAD")
    wt = tmp_path / "wt-whole"
    _git(host_repo, "worktree", "add", "-q", "--detach", str(wt), head)
    assert (wt / "f.txt").read_text(encoding="utf-8").endswith("tail\n")


# ── bundles after the first: cut against what the host already holds ──


def _hash(work: Path, text: str, tmp_path: Path) -> str:
    src = tmp_path / "blob.txt"
    src.write_text(text, encoding="utf-8")
    return _git(work, "hash-object", "-w", str(src), lazy=False)


def _commit(work: Path, parent: str, files: dict[str, str], tmp_path: Path, msg: str) -> str:
    listing = "".join(
        f"100644 blob {_hash(work, text, tmp_path)}\t{name}\n" for name, text in files.items()
    )
    tree = subprocess.run(
        ["git", "mktree", "--missing"],
        cwd=work,
        input=listing,
        capture_output=True,
        timeout=FALLBACK_TIMEOUT_SECS,
        text=True,
        encoding="utf-8",
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
    ).stdout.strip()
    return _git(work, "commit-tree", tree, "-p", parent, "-m", msg, lazy=False)


@pytest.fixture()
def unpublished(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A blob-less clone with a long unpublished branch and none of main's file versions.

    The shape of a checkout of an integration branch: many commits beyond public main,
    each rewriting a large file, in a partial clone that never checked out main.
    """
    import kiro_crew.sandbox as sandbox

    monkeypatch.setattr(
        sandbox, "sandboxed_spawn_argv", lambda argv, mode, env=None: (argv, dict(env or {}), None)
    )
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    big = "".join(f"line {i} {hashlib.sha256(str(i).encode()).hexdigest()}\n" for i in range(8000))
    (seed / "big.txt").write_text(big, encoding="utf-8")
    _git(seed, "add", "big.txt")
    _git(seed, "commit", "-q", "-m", "main")
    public = tmp_path / "public.git"
    _git(tmp_path, "clone", "-q", "--bare", str(seed), str(public))
    _git(public, "config", "uploadpack.allowfilter", "true")
    _git(public, "config", "uploadpack.allowanysha1inwant", "true")
    work = tmp_path / "work"
    _git(
        tmp_path,
        "clone",
        "-q",
        "--filter=blob:none",
        "--no-checkout",
        f"file://{public}",
        str(work),
    )
    _git(work, "remote", "set-url", "origin", PUBLIC_URL, lazy=False)
    _git(work, "config", "core.bare", "false", lazy=False)
    tip = _git(work, "rev-parse", "origin/main", lazy=False)
    text = big
    for i in range(10):
        text = text.replace(f"line {i * 500} ", f"edited {i * 500} ")
        tip = _commit(work, tip, {"big.txt": text}, tmp_path, f"step {i}")
    first = tip
    second = _commit(work, first, {"big.txt": text, "small.txt": "one more\n"}, tmp_path, "small")

    def head(oid: str) -> None:
        _git(work, "update-ref", "refs/heads/feat", oid, lazy=False)
        _git(work, "symbolic-ref", "HEAD", "refs/heads/feat", lazy=False)

    return {"work": work, "public": public, "first": first, "second": second, "head": head}


def test_a_first_bundle_without_its_bases_says_so_and_goes_whole(unpublished) -> None:
    u = unpublished
    u["head"](u["first"])
    bundle = hb.build(str(u["work"]), u["first"])
    assert bundle.mode == "bundle" and bundle.pack == "whole" and bundle.missing_bases == 1
    assert "lacks 1 earlier file version" in bundle.note and "big.txt" in bundle.note
    assert (
        f"sent whole ({len(bundle.data)} bytes)" in bundle.note
        and "fetch_bases=True" in bundle.note
    )


def test_a_whole_bundle_carries_its_fill_command_as_data(unpublished) -> None:
    """The note's command and the ``fill`` data name the same ids, read from git here."""
    u = unpublished
    u["head"](u["first"])
    bundle = hb.build(str(u["work"]), u["first"])
    fill = bundle.fill
    assert fill is not None and fill["head"] == u["first"] and fill["remote"] == "origin"
    assert fill["checkout"] == os.path.realpath(str(u["work"]))
    main = _git(u["work"], "rev-parse", "origin/main", lazy=False)
    assert fill["boundary"] == [main]
    for oid in (*fill["boundary"], fill["head"]):
        assert oid in bundle.note
    assert f"git -C {fill['checkout']} " in bundle.note


def test_a_thin_or_present_bundle_carries_no_fill(unpublished) -> None:
    u = unpublished
    u["head"](u["first"])
    hb.build(str(u["work"]), u["first"])
    u["head"](u["second"])
    assert hb.build(str(u["work"]), u["second"], sent=(u["first"],)).fill is None
    u["head"](u["first"])
    assert hb.build(str(u["work"]), u["first"], sent=(u["first"],)).fill is None


@pytest.mark.parametrize(
    "bad",
    [
        {"boundary": ["not-a-commit-id"]},
        {"boundary": ["A" * 40]},
        {"boundary": []},
        {"head": "a" * 39},
        {"remote": "-oops"},
        {"remote": "a b"},
        {"checkout": "relative/path"},
        {"checkout": "/tmp/a\nb"},
    ],
)
def test_one_bad_part_drops_the_whole_fill(bad) -> None:
    good = {"checkout": "/w", "head": "a" * 40, "boundary": ["b" * 40, "c" * 64], "remote": "o"}
    assert hb.checked_fill(good) == good
    assert hb.checked_fill({**good, **bad}) is None


def test_a_bundle_after_the_first_is_cut_against_it(unpublished, tmp_path) -> None:
    u = unpublished
    u["head"](u["first"])
    first = hb.build(str(u["work"]), u["first"])
    u["head"](u["second"])
    second = hb.build(str(u["work"]), u["second"], sent=(u["first"], "f" * 40))
    assert second.bases == (u["first"],) and second.pack == "thin" and second.note == ""
    assert len(second.data) < len(first.data) / 50, (len(second.data), len(first.data))
    host_repo = tmp_path / "host"
    _git(
        tmp_path,
        "clone",
        "-q",
        "--filter=blob:none",
        "--no-checkout",
        f"file://{u['public']}",
        str(host_repo),
    )
    for n, bundle in enumerate((first, second)):
        path = tmp_path / f"b{n}.bundle"
        path.write_bytes(bundle.data)
        _git(host_repo, "fetch", "-q", str(path), "HEAD")
    tree = tmp_path / "wt"
    _git(host_repo, "worktree", "add", "-q", "--detach", str(tree), u["second"])
    assert (tree / "small.txt").read_text(encoding="utf-8") == "one more\n"
    assert (tree / "big.txt").read_text(encoding="utf-8").count("edited ") == 10


def test_a_commit_the_host_already_holds_needs_no_bundle(unpublished) -> None:
    u = unpublished
    u["head"](u["first"])
    assert hb.build(str(u["work"]), u["first"], sent=(u["first"],)) == hb.Bundle(
        "present", b"", "", bases=(u["first"],), upstream_url=PUBLIC_URL, branch="main"
    )


def test_start_refuses_bases_the_host_does_not_keep(tmp_path, monkeypatch) -> None:
    """A bundle cut against a commit sent before starts only where that commit is kept."""
    monkeypatch.setattr(job_mod, "ROOT", str(tmp_path / "hostroot"))
    repo = tmp_path / "hostroot" / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "a")
    kept = _git(repo, "rev-parse", "HEAD")
    git = shutil.which("git") or "git"
    assert job_mod.claimed_missing(kept) == ([kept], [])
    job_mod.keep(git, str(repo), kept)
    assert job_mod.claimed_missing(f"{kept},{'e' * 40}") == (["e" * 40], [])
    assert job_mod.claimed_missing("-") == ([], []) and job_mod.mode_present(git, str(repo), kept)
    with pytest.raises(job_mod.JobError) as caught:
        job_mod.start(
            [POD, "a" * 40, "bundle", "47123", "10", "b" * 64, PUBLIC_URL, "e" * 40, "main", "-"]
        )
    assert caught.value.code == "bases_gone" and caught.value.detail == "e" * 40
    with pytest.raises(job_mod.JobError):
        job_mod.claimed_missing("not-a-commit")


# ── filling the versions a thin bundle needs ──


@pytest.fixture()
def many_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A blob-less clone whose commit changes more files than any note lists.

    The checkout's public remote is the public URL, rewritten to a local stand-in with
    ``url.<base>.insteadOf`` in the checkout's own config, so a fetch from it stays here.
    """
    import kiro_crew.sandbox as sandbox

    monkeypatch.setattr(
        sandbox, "sandboxed_spawn_argv", lambda argv, mode, env=None: (argv, dict(env or {}), None)
    )
    count = hb._MAX_NAMED_MISSING + 15
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    texts = {
        f"f{i}.txt": "".join(f"{i} {n} " * 20 + "\n" for n in range(400)) for i in range(count)
    }
    for name, text in texts.items():
        (seed / name).write_text(text, encoding="utf-8")
    _git(seed, "add", ".")
    _git(seed, "commit", "-q", "-m", "main")
    public = tmp_path / "public.git"
    _git(tmp_path, "clone", "-q", "--bare", str(seed), str(public))
    _git(public, "config", "uploadpack.allowfilter", "true")
    _git(public, "config", "uploadpack.allowanysha1inwant", "true")
    work = tmp_path / "work"
    _git(
        tmp_path,
        "clone",
        "-q",
        "--filter=blob:none",
        "--no-checkout",
        f"file://{public}",
        str(work),
    )
    _git(work, "config", "core.bare", "false", lazy=False)
    _git(work, "remote", "set-url", "origin", PUBLIC_URL, lazy=False)
    _git(work, "config", f"url.file://{public}.insteadOf", PUBLIC_URL, lazy=False)
    base = _git(work, "rev-parse", "origin/main", lazy=False)
    edited = {name: text.replace(" 7 ", " seven ", 1) for name, text in texts.items()}
    head = _commit(work, base, edited, tmp_path, "edit every file")
    _git(work, "update-ref", "refs/heads/feat", head, lazy=False)
    _git(work, "symbolic-ref", "HEAD", "refs/heads/feat", lazy=False)
    return {"work": work, "head": head, "count": count}


def _note_command(note: str) -> str:
    assert "run this in that same clone (it names that clone's HEAD)" in note
    return note.split("HEAD): ", 1)[1]


def test_the_notes_one_command_fetches_every_missing_version(many_missing) -> None:
    m = many_missing
    first = hb.build(str(m["work"]), m["head"])
    assert first.pack == "whole" and first.missing_bases == m["count"] > hb._MAX_NAMED_MISSING
    assert (
        f"lacks {m['count']} earlier file version(s)" in first.note and " MiB before" in first.note
    )
    done = subprocess.run(
        ["bash", "-c", "set -o pipefail; " + _note_command(first.note)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=git_env(),
        timeout=FALLBACK_TIMEOUT_SECS,
    )
    assert done.returncode == 0, done.stderr
    second = hb.build(str(m["work"]), m["head"])
    assert second.pack == "thin" and second.missing_bases == 0 and second.note == ""
    assert len(second.data) < len(first.data) / 5, (len(second.data), len(first.data))


def test_fetch_bases_fills_the_versions_and_sends_thin(many_missing) -> None:
    m = many_missing
    bundle = hb.build(str(m["work"]), m["head"], fetch_bases=True)
    assert bundle.pack == "thin" and bundle.missing_bases == 0 and bundle.note == ""
    assert hb.build(str(m["work"]), m["head"]).pack == "thin"


def test_fetch_bases_stays_inside_its_caps(many_missing, monkeypatch) -> None:
    m = many_missing
    monkeypatch.setattr(hb, "MAX_FILL_OBJECTS", 3)
    bundle = hb.build(str(m["work"]), m["head"], fetch_bases=True)
    assert bundle.pack == "whole" and bundle.note.startswith("fetch_bases not fetched:")
    assert "is over the 3" in bundle.note


def test_a_key_wait_just_past_its_deadline_is_left_to_the_workers_cleanup(host) -> None:
    job_mod.write_state(POD, phase="key_wait")
    state = job_mod.read_state(POD)
    state["phase_at"] = time.time() - job_mod.PHASE_SECS["key_wait"] - 5
    job_mod.write_json(os.path.join(job_mod.pod_dir(POD), "state.json"), state)
    _unit(host, "active")
    assert job_mod.status(POD)["phase"] == "key_wait"
    assert not host.ran("systemctl", "--user", "stop")


def test_a_pod_name_ending_in_token_is_refused_so_units_cannot_collide() -> None:
    assert job_mod.NAME_RE.match("demo") and job_mod.NAME_RE.match("token-demo")
    assert not job_mod.NAME_RE.match("demo-token")
    assert job_mod.token_unit("demo") != job_mod.unit("demo-tokens")


def test_without_proc_the_start_comes_from_ps_and_none_signals_nothing(
    tmp_path, monkeypatch
) -> None:
    import subprocess

    monkeypatch.setattr(job_mod, "ROOT", str(tmp_path / "hostroot"))
    monkeypatch.setattr(job_mod.os.path, "isdir", lambda p: p != "/proc/self")
    monkeypatch.setattr(job_mod.os, "access", lambda p, mode: p == job_mod._PS_PATHS[0])
    answers = {"out": "Tue Dec 23 10:00:00 2026 Ss\n"}

    def _ps(argv, **_k):
        assert argv[0] == job_mod._PS_PATHS[0] and argv[1:3] == ["-o", "lstart="]
        return subprocess.CompletedProcess(argv, 0, answers["out"], "")

    monkeypatch.setattr(job_mod.subprocess, "run", _ps)
    assert job_mod._proc_start(4242) == ("Tue Dec 23 10:00:00 2026", "S")
    answers["out"] = ""
    assert job_mod._proc_start(4242) == ("", "")
    proc_file = Path(job_mod._files("kchp-" + POD, POD)[0])
    proc_file.parent.mkdir(parents=True, exist_ok=True)
    proc_file.write_text(json.dumps({"pid": os.getpid(), "start": ""}), encoding="utf-8")
    assert job_mod._detached_pid("kchp-" + POD, POD) == 0


def test_a_rebuild_keeps_the_running_pods_checkout_when_its_stop_fails(host, monkeypatch) -> None:
    tree = Path(job_mod.ROOT) / "wt" / POD
    tree.mkdir(parents=True)
    (tree / "kept").write_text("x", encoding="utf-8")
    monkeypatch.setattr(job_mod, "receive", lambda *_a: "")
    monkeypatch.setattr(job_mod, "fetch", lambda *_a: str(Path(job_mod.ROOT) / "repo"))
    checked: list[str] = []
    monkeypatch.setattr(job_mod, "checkout", lambda *a: checked.append("checkout") or str(tree))
    host.on(
        (job_mod.kirocrew(), "pod", "down"),
        (1, json.dumps({"outcome": "failed", "error": "stop refused"}), ""),
    )
    with pytest.raises(job_mod.JobError) as caught:
        job_mod.run_job(
            [POD, "a" * 40, "bundle", "47123", "10", "b" * 64, PUBLIC_URL, "-", "main", "-"]
        )
    assert caught.value.code == "down_failed" and checked == []
    assert (tree / "kept").is_file()


def _job_args() -> list:
    return [POD, "a" * 40, "bundle", "47123", "10", "b" * 64, PUBLIC_URL, "-", "main", "-"]


def _record_job(monkeypatch, order: list) -> None:
    import contextlib

    @contextlib.contextmanager
    def _lock(_deadline):
        order.append("lock")
        yield
        order.append("unlock")

    monkeypatch.setattr(job_mod, "repo_lock", _lock)
    monkeypatch.setattr(job_mod, "receive", lambda *_a: "")
    monkeypatch.setattr(job_mod, "fetch", lambda *_a: order.append("fetch") or "repo")
    monkeypatch.setattr(job_mod, "checkout", lambda *_a: order.append("checkout") or "tree")
    monkeypatch.setattr(job_mod, "up_pod", lambda *_a, **_k: order.append("up") or "{}")


def test_a_first_up_stops_no_pod_of_that_name(host, monkeypatch) -> None:
    order: list = []
    _record_job(monkeypatch, order)
    host.on((job_mod.kirocrew(), "pod", "down"), (0, json.dumps({"outcome": "stopped"}), ""))
    job_mod.run_job(_job_args())
    assert not host.ran(job_mod.kirocrew(), "pod", "down")
    assert order == ["lock", "fetch", "checkout", "unlock", "up"]


def test_a_rebuild_stops_its_pod_then_fetches_and_checks_out_under_one_lock(
    host, monkeypatch
) -> None:
    (Path(job_mod.ROOT) / "wt" / POD).mkdir(parents=True)
    order: list = []
    _record_job(monkeypatch, order)
    host.on((job_mod.kirocrew(), "pod", "down"), (0, json.dumps({"outcome": "stopped"}), ""))
    job_mod.run_job(_job_args())
    assert host.ran(job_mod.kirocrew(), "pod", "down")
    assert order == ["lock", "fetch", "checkout", "unlock", "up"]


def test_a_kept_commit_still_points_origin_at_this_ups_upstream(tmp_path, monkeypatch) -> None:
    import subprocess

    monkeypatch.setattr(job_mod, "ROOT", str(tmp_path / "hostroot"))
    (tmp_path / "hostroot" / "repo" / ".git").mkdir(parents=True)
    ran: list = []
    monkeypatch.setattr(
        job_mod,
        "run",
        lambda argv, **_k: subprocess.CompletedProcess(argv, 0, "https://example.test/other\n", ""),
    )
    monkeypatch.setattr(job_mod, "must", lambda argv, *_a, **_k: ran.append(argv[3:]) or "")
    monkeypatch.setattr(job_mod, "mode_present", lambda *_a: True)
    job_mod.fetch(PUBLIC_URL, "a" * 40, "", time.monotonic() + 60, "main", POD)
    assert ["remote", "set-url", "origin", PUBLIC_URL] in ran


def test_the_shown_fetch_command_keeps_a_path_with_a_space_whole(tmp_path) -> None:
    import shlex

    checkout = tmp_path / "My Projects" / "repo"
    checkout.mkdir(parents=True)
    refused = hb._missing_refusal(str(checkout), "a" * 12, ["b" * 40], ["my remote"])
    command = str(refused).split("Fetch them once: ", 1)[1].split(".", 1)[0]
    words = shlex.split(command)
    assert words[:3] == ["git", "-C", os.path.realpath(checkout)]
    assert words[3:6] == ["fetch", "--no-tags", "my remote"]


def test_a_rebuild_stops_its_pod_with_the_driver_its_up_chose(host, monkeypatch, tmp_path) -> None:
    """A pod a bootstrapped driver started is stopped by that driver, not the installed one."""
    (Path(job_mod.ROOT) / "wt" / POD).mkdir(parents=True)
    chosen = tmp_path / "venv" / "bin" / "kirocrew"
    chosen.parent.mkdir(parents=True)
    chosen.write_text("#!/bin/sh\n", encoding="utf-8")
    chosen.chmod(0o755)
    job_mod.write_state(POD, driver_bin=str(chosen))
    order: list = []
    _record_job(monkeypatch, order)
    host.on((str(chosen), "pod", "down"), (0, json.dumps({"outcome": "stopped"}), ""))
    job_mod.run_job(_job_args())
    assert host.ran(str(chosen), "pod", "down")
    assert not host.ran(job_mod.kirocrew(), "pod", "down")
    assert order == ["lock", "fetch", "checkout", "unlock", "up"]
