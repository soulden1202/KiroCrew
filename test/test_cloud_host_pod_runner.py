"""How the host pod job keeps running on a host, and what its script needs there.

What is pinned: the host picks the runner (systemd when it was booted with it, a detached
process otherwise, either one forced by ``KIROCREW_POD_BACKEND``); a detached job is a real
process in a session of its own whose liveness, output and exit the job reads back, which a
stop ends, and which stops itself at its own deadline; and the script refuses ``no_tools``
when the host lacks ``base64``, ``gunzip`` or ``git`` and ``no_python`` when it has no
Python 3.7 or later, running nothing in either case.

These start real processes on this machine under ``tmp_path`` and never a shell from an app.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from kiro_crew.cloud import host_pod_job as job_mod
from kiro_crew.cloud import host_pod_scripts as hps
from kiro_crew.cloud import host_python
from kiro_crew.testing.wait import default_timeout, wait_until

POD = "fix-login"
COMMIT = "a" * 40
PUBLIC_URL = "https://github.com/kirodotdev/KiroCrew.git"

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the host job runs on POSIX")


@pytest.fixture()
def detached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A host home under *tmp_path*, with the detached runner forced for this process and
    every job it starts (they read ``HOME`` and the backend from their environment)."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv(job_mod.BACKEND_ENV, "detached")
    monkeypatch.delenv(job_mod.UNIT_ENV, raising=False)
    root = home / "kirocrew-host-pods"
    monkeypatch.setattr(job_mod, "ROOT", str(root))
    return root


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _launch_receiver(max_secs: int, *, listening: bool = True) -> None:
    """Start ``run`` detached, waiting for a bundle that never comes."""
    body = [
        "run",
        POD,
        COMMIT,
        "bundle",
        str(_free_port()),
        "10",
        "b" * 64,
        PUBLIC_URL,
        "-",
        "main",
        "-",
    ]
    job_mod.launch(job_mod.unit(POD), POD, max_secs, body)
    if listening:
        wait_until(lambda: job_mod.read_state(POD).get("phase") == "receiving")


# ── the host decides ──


@pytest.mark.parametrize(
    ("forced", "marker", "expected"),
    [
        ("", True, "systemd"),
        ("", False, "detached"),
        ("detached", True, "detached"),
        ("systemd", False, "systemd"),
        ("auto", False, "detached"),
    ],
)
def test_the_host_picks_the_runner(tmp_path, monkeypatch, forced, marker, expected) -> None:
    mark = tmp_path / "run-systemd-system"
    if marker:
        mark.mkdir()
    monkeypatch.setattr(job_mod, "SYSTEMD_MARK", str(mark))
    monkeypatch.setenv(job_mod.BACKEND_ENV, forced)
    assert job_mod.backend() == expected


def test_a_detached_host_needs_no_lingering(detached, monkeypatch) -> None:
    def _no_linger() -> None:
        raise AssertionError("lingering is a systemd host's concern")

    monkeypatch.setattr(job_mod, "ensure_linger", _no_linger)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    job_mod.prepare()
    assert detached.is_dir()
    assert "XDG_RUNTIME_DIR" not in job_mod.env()


# ── a detached job ──


def test_a_detached_job_runs_reads_alive_and_stops(detached) -> None:
    _launch_receiver(job_mod.JOB_MAX_SECS)
    info = job_mod.job_info(POD)
    assert info["ActiveState"] == "active" and info["MainPID"] != "0"
    pid = int(info["MainPID"])
    assert os.getsid(pid) == pid, "the job leads a session of its own"
    assert job_mod.unit_active(POD)
    with pytest.raises(job_mod.JobError) as busy:
        job_mod.start([POD, COMMIT, "bundle", "1", "10", "b" * 64, PUBLIC_URL, "-", "main", "-"])
    assert busy.value.code == "pod_busy"
    job_mod.stop_job(job_mod.unit(POD), POD)
    wait_until(lambda: job_mod.job_info(POD)["ActiveState"] != "active")
    ended = job_mod.job_info(POD)
    assert ended["MainPID"] == "0" and ended["ExecMainStatus"] == "1"
    state = job_mod.read_state(POD)
    assert state["phase"] == "failed" and state["error"].startswith("job_stopped")
    assert job_mod.ended_at(ended, 10**10) < 10**10
    assert "KCHP-RESULT" in job_mod.job_log(POD, 20)


def test_a_detached_job_stops_itself_at_its_deadline(detached) -> None:
    _launch_receiver(1, listening=False)  # flake-ok: the job's own deadline is what fires
    wait_until(lambda: job_mod.read_state(POD).get("phase") == "failed")
    assert "reached its deadline" in job_mod.read_state(POD)["error"]
    wait_until(lambda: not job_mod.unit_active(POD))


def test_a_dead_job_with_no_exit_record_reads_gone_in_one_status(detached) -> None:
    _launch_receiver(job_mod.JOB_MAX_SECS)
    pid = int(job_mod.job_info(POD)["MainPID"])
    os.killpg(pid, 9)
    wait_until(lambda: not job_mod.unit_active(POD))
    view = job_mod.status(POD)
    assert view["phase"] == "failed" and view["error"].startswith("job_gone")
    assert view["job_running"] is False


def test_a_pid_that_is_not_the_jobs_process_reads_dead(detached) -> None:
    job_mod.prepare()
    proc_file = job_mod._files(job_mod.unit(POD), POD)[0]
    job_mod.write_json(proc_file, {"pid": os.getpid(), "start": "not-this-process"})
    assert job_mod.job_info(POD)["MainPID"] == "0"
    assert job_mod.job_info("other")["LoadState"] == "not-found"


def test_down_stops_and_forgets_a_detached_job(detached, monkeypatch) -> None:
    _launch_receiver(job_mod.JOB_MAX_SECS)
    monkeypatch.setattr(job_mod, "kirocrew", lambda: "/bin/true")
    # What ``kirocrew pod down --json`` prints when nothing runs under the name.
    monkeypatch.setattr(job_mod, "must", lambda *a, **k: '{"outcome": "reclaimed"}\n')
    monkeypatch.setattr(job_mod, "pod_json", lambda *a, **k: {"outcome": "reclaimed"})
    job_mod.down(POD)
    assert not job_mod.unit_active(POD)
    assert not Path(job_mod.pod_dir(POD)).exists()


# ── what the script needs on the host ──


def _shell_with(tmp_path: Path, tools: tuple[str, ...]) -> tuple[Path, dict]:
    """A ``bin`` holding only *tools* (links to this machine's), and an env that uses it."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in tools:
        found = shutil.which(tool)
        if found is None:
            pytest.skip(f"{tool} is not on this machine")
        (bin_dir / tool).symlink_to(found)
    home = tmp_path / "shell-home"
    home.mkdir()
    return bin_dir, {"HOME": str(home), "PATH": str(bin_dir)}


def _run_script(tmp_path: Path, text: str, bin_dir: Path, env: dict) -> tuple[int, dict]:
    pinned = text.replace(
        'export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"', f'export PATH="{bin_dir}"'
    )
    done = subprocess.run(
        ["/bin/sh", "-c", pinned],
        env=env,
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=default_timeout(),
    )
    line = [x for x in done.stdout.splitlines() if x.startswith(hps.RESULT_MARK)]
    return done.returncode, json.loads(line[-1][len(hps.RESULT_MARK) :]) if line else {}


def test_a_host_without_git_is_refused_no_tools_with_nothing_run(tmp_path) -> None:
    bin_dir, env = _shell_with(tmp_path, ("base64", "gunzip"))
    code, answer = _run_script(tmp_path, hps.script("status", POD), bin_dir, env)
    assert code == hps.NO_TOOLS_EXIT and answer["code"] == hps.NO_TOOLS
    assert answer["ok"] is False and answer["detail"] == "missing: git"
    assert not (Path(env["HOME"]) / "kirocrew-host-pods").exists()


def test_a_base64_that_takes_only_capital_d_still_writes_the_job(tmp_path) -> None:
    """An older macOS ``base64`` decodes with ``-D`` and refuses ``-d``."""
    real = shutil.which("base64")
    if real is None:
        pytest.skip("base64 is not on this machine")
    tools = ("gunzip", "gzip", "git", "mkdir", "mv", "rm", "python3")
    bin_dir, env = _shell_with(tmp_path, tools)
    old_mac = bin_dir / "base64"
    old_mac.write_text(
        "#!/bin/sh\n"
        'case "$1" in -d) echo "base64: invalid option -- d" >&2; exit 64;; '
        f'-D) exec {real} -d;; esac\nexec {real} "$@"\n',
        encoding="utf-8",
    )
    old_mac.chmod(0o755)
    _run_script(tmp_path, hps.script("status", POD), bin_dir, env)
    [folder] = (Path(env["HOME"]) / "kirocrew-host-pods").glob("job-*")
    for name in hps.JOB_FILES:
        shipped = Path(job_mod.__file__).with_name(name).read_text(encoding="utf-8")
        assert (folder / name).read_text(encoding="utf-8") == shipped


def test_a_host_without_python_is_refused_no_python_with_nothing_run(tmp_path) -> None:
    bin_dir, env = _shell_with(tmp_path, ("base64", "gunzip", "git"))
    code, answer = _run_script(tmp_path, hps.script("status", POD), bin_dir, env)
    assert code == host_python.NO_PYTHON_EXIT and answer["code"] == host_python.NO_PYTHON
    assert not (Path(env["HOME"]) / "kirocrew-host-pods").exists()


def test_the_interpreter_of_the_hosts_kirocrew_runs_the_job(tmp_path) -> None:
    bin_dir, env = _shell_with(
        tmp_path, ("base64", "gunzip", "gzip", "git", "head", "dirname", "mkdir", "mv")
    )
    venv = tmp_path / "venv" / "bin"
    venv.mkdir(parents=True)
    (venv / "python3").symlink_to(sys.executable)
    launcher = bin_dir / "kirocrew"
    launcher.write_text(f"#!{venv / 'python3'}\nprint('kirocrew')\n", encoding="utf-8")
    launcher.chmod(0o755)
    code, answer = _run_script(tmp_path, hps.script("status", POD), bin_dir, env)
    assert code == 0 and answer["ok"] is True and answer["phase"] == ""


def test_the_job_python_floor_is_the_jobs_own() -> None:
    source = Path(job_mod.__file__).read_text(encoding="utf-8")
    assert "from __future__ import annotations" in source and hps.JOB_PYTHON == (3, 7)
    assert "sys.version_info >= (3, 7)" in hps.script("status", POD)
    hasher = hashlib.sha256()
    for name in hps.JOB_FILES:
        hasher.update(name.encode() + b"\0" + Path(job_mod.__file__).with_name(name).read_bytes())
    assert f'K="$D/job-{hasher.hexdigest()[:12]}"' in hps.script("status", POD)


def test_the_job_runs_from_its_folder_with_its_sibling_and_nothing_left_half_written(
    tmp_path,
) -> None:
    """The script writes the job and its sibling into one folder, the job last, and the job
    imports the sibling from there (it never imports Kiro Crew on the host)."""
    tools = ("base64", "gunzip", "gzip", "git", "mkdir", "mv", "rm", "python3")
    bin_dir, env = _shell_with(tmp_path, tools)
    env["KCHP_LOGIN_PATH"] = ""
    code, answer = _run_script(tmp_path, hps.script("status", POD), bin_dir, env)
    assert code == 0 and answer["ok"] is True, answer
    root = Path(env["HOME"]) / "kirocrew-host-pods"
    assert sorted(p.name for p in root.iterdir()) == ["job-" + hps.job_digest()]
    assert sorted(p.name for p in (root / ("job-" + hps.job_digest())).glob("*.py")) == sorted(
        hps.JOB_FILES
    )
    again, answer = _run_script(tmp_path, hps.script("status", POD), bin_dir, env)
    assert again == 0 and answer["ok"] is True
