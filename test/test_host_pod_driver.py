"""Which pod driver a host uses, the attach preflight, and an attached host's runner.

What is pinned: the host's installed ``kirocrew`` drives pods only when it is able (every
option and verb the job passes, and the runner this host needs, probed by asking it and
never by its version); otherwise the sent checkout's own install (the bootstrap) is used
when a new enough Python is there, and ``none`` otherwise, each with its reason; an
installed driver that fails naming a missing option or runner falls back once, and the
state says so; the bootstrap refuses a sent commit without the runner the host needs; an
attached host's job never runs ``sudo``, so it uses a systemd unit only when lingering is
already on; and the gateway reads the preflight into missing sentences and a driver.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any, Optional

import pytest

from kiro_crew.apps import hosts_attach as ha
from kiro_crew.cloud import host_pod_job as job_mod

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the host job runs on POSIX")

HELP_UP = "usage: kirocrew pod up NAME --checkout DIR --provision --json --no-token"
HELP_POD = "verbs: up status url api token down logs restart"


def _launcher(tmp_path: Path, *, up_help: str = HELP_UP, runners=("unit", "detached")) -> Path:
    """A ``kirocrew`` whose help says *up_help*, and a Python site holding *runners*."""
    site = tmp_path / "site" / "kiro_crew" / "pod"
    site.mkdir(parents=True)
    for init in (site.parent / "__init__.py", site / "__init__.py"):
        init.write_text("", encoding="utf-8")
    for runner in runners:
        (site / f"{runner}.py").write_text("", encoding="utf-8")
    bin_dir = tmp_path / "home" / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    path = bin_dir / "kirocrew"
    body = (
        "import sys\n"
        "a = sys.argv[1:]\n"
        "if a == ['--version']: print('kirocrew 0.1.0'); sys.exit(0)\n"
        f"if a[-1:] == ['--help'] and a[:2] == ['pod', 'up']: print({up_help!r}); sys.exit(0)\n"
        f"if a[-1:] == ['--help']: print({HELP_POD!r}); sys.exit(0)\n"
        "sys.exit(2)\n"
    )
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(0o755)
    return tmp_path / "site"


@pytest.fixture()
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir(exist_ok=True)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv(job_mod.BACKEND_ENV, "detached")
    monkeypatch.setattr(job_mod, "ROOT", str(tmp_path / "home" / "kirocrew-host-pods"))
    monkeypatch.setattr(job_mod, "bootstrap_python", lambda: sys.executable)
    return tmp_path


def _on_host(
    host: Path,
    site: str,
    body: str,
    *,
    python: str = "sys.executable",
    extra_env: Optional[dict] = None,
) -> Any:
    """Run *body* in a child, as the host job would: its own process, the host's HOME.

    The driver probe asks the installed ``kirocrew`` for its help, which this suite's
    service floor refuses in the test process; on a host the job runs in its own process.
    """
    code = (
        textwrap.dedent(f"""
        import json, sys, subprocess
        sys.path.insert(0, {str(Path(job_mod.__file__).parent)!r})
        import host_pod_job as j
        j.ROOT = {str(host / "home" / "kirocrew-host-pods")!r}
        """)
        + (f"j.bootstrap_python = lambda: {python}\n" if python else "")
        + textwrap.dedent(body)
    )
    env = {
        "HOME": str(host / "home"),
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": site,
        job_mod.BACKEND_ENV: "detached",
        "KCHP_LOGIN_PATH": "",
        **(extra_env or {}),
    }
    done = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        cwd=str(host),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,  # flake-ok: a bound on a child that runs three short probes
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


_CHOOSE = "print(json.dumps(j.choose_driver()))\n"


def test_an_able_installed_kirocrew_is_the_driver(host) -> None:
    choice = _on_host(host, str(_launcher(host)), _CHOOSE)
    assert choice["driver"] == "installed" and choice["bin"].endswith("/kirocrew")
    assert "detached runner" in choice["reason"]


def test_an_installed_kirocrew_without_this_hosts_runner_is_not_used(host) -> None:
    choice = _on_host(host, str(_launcher(host, runners=("unit",))), _CHOOSE)
    assert choice["driver"] == "bootstrap" and "no detached runner" in choice["reason"]


def test_an_installed_kirocrew_without_an_option_the_job_passes_is_not_used(host) -> None:
    site = _launcher(host, up_help="usage: kirocrew pod up NAME --checkout DIR --json")
    choice = _on_host(host, str(site), _CHOOSE)
    assert choice["driver"] == "bootstrap" and "--provision, --no-token" in choice["reason"]


def test_no_installed_kirocrew_and_no_python_is_none(host) -> None:
    choice = _on_host(host, "", _CHOOSE, python='""')
    assert choice["driver"] == "none" and "no Kiro Crew is installed" in choice["reason"]
    assert _on_host(host, "", _CHOOSE)["driver"] == "bootstrap"


def test_a_failing_installed_driver_falls_back_once_and_says_so(host) -> None:
    (host / "wt").mkdir()
    body = f"""
    calls = []
    real_run = j.run
    def _run(argv, **kw):
        if argv[1:3] == ["pod", "up"] and argv[3] != "--help":
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 2, "", "error: unrecognized arguments")
        return real_run(argv, **kw)
    j.run = _run
    j.bootstrap = lambda tree, deadline: "/boot/kirocrew"
    j.must = lambda argv, code, **k: '{{"status": "up"}}'
    out = j.up_pod("pod-a", {str(host / "wt")!r}, j.time.monotonic() + 600)
    print(json.dumps({{"out": out, "calls": len(calls), "state": j.read_state("pod-a")}}))
    """
    seen = _on_host(host, str(_launcher(host)), body)
    assert seen["out"] == '{"status": "up"}' and seen["calls"] == 1
    state = seen["state"]
    assert state["driver"] == "bootstrap" and state["driver_bin"] == "/boot/kirocrew"
    assert "could not run this pod (unrecognized arguments)" in state["driver_reason"]


def test_the_bootstrap_refuses_a_commit_without_the_runner_this_host_needs(host) -> None:
    tree = host / "wt"
    (tree / "src" / "kiro_crew" / "pod").mkdir(parents=True)
    with pytest.raises(job_mod.JobError) as caught:
        job_mod.bootstrap(str(tree), job_mod.time.monotonic() + 600)
    assert caught.value.code == "driver_unsupported" and "detached" in caught.value.detail


def test_the_bootstrap_reuses_a_venv_the_checkout_already_has(host) -> None:
    tree = host / "wt"
    (tree / "src" / "kiro_crew" / "pod").mkdir(parents=True)
    (tree / "src" / "kiro_crew" / "pod" / "detached.py").write_text("", encoding="utf-8")
    bin_ = tree / ".venv" / "bin" / "kirocrew"
    bin_.parent.mkdir(parents=True)
    bin_.write_text("#!/bin/sh\n", encoding="utf-8")
    bin_.chmod(0o755)
    assert job_mod.bootstrap(str(tree), job_mod.time.monotonic() + 600) == str(bin_)


# ── an attached host never runs sudo ──


@pytest.mark.parametrize(("linger", "expected"), [(False, "detached"), (True, "systemd")])
def test_an_attached_hosts_job_uses_a_unit_only_where_lingering_is_on(
    tmp_path, monkeypatch, linger, expected
) -> None:
    mark = tmp_path / "systemd"
    mark.mkdir()
    monkeypatch.setattr(job_mod, "SYSTEMD_MARK", str(mark))
    monkeypatch.delenv(job_mod.BACKEND_ENV, raising=False)
    monkeypatch.setenv(job_mod.SUDO_ENV, "no")
    monkeypatch.setattr(job_mod, "_DECIDED", {})
    monkeypatch.setattr(job_mod, "_linger_now", lambda: linger)
    assert job_mod.backend() == expected
    monkeypatch.setenv(job_mod.SUDO_ENV, "")
    assert job_mod.backend() == "systemd"


def test_an_attached_hosts_job_never_runs_sudo_for_lingering(monkeypatch) -> None:
    ran: list[list[str]] = []

    def _run(argv: list, **_k: Any) -> Any:
        ran.append(argv)
        out = "u\n" if argv[0] == "id" else "Linger=no\n"
        return subprocess.CompletedProcess(argv, 0, out, "")

    monkeypatch.setattr(job_mod, "run", _run)
    monkeypatch.setenv(job_mod.SUDO_ENV, "no")
    with pytest.raises(job_mod.JobError) as caught:
        job_mod.ensure_linger()
    assert caught.value.code == "no_linger" and not any(a[0] == "sudo" for a in ran)


# ── the gateway's reading of the preflight ──


def _facts(**over: Any) -> dict:
    base = {
        "platform": "Linux",
        "arch": "x86_64",
        "systemd": False,
        "linger": False,
        "runner": "detached",
        "pod_runner": "detached",
        "git": "git version 2.39.2",
        "python": "3.9",
        "node": "v22.12.0",
        "npm": True,
        "kirocrew": "kirocrew 0.1.0",
        "driver": "bootstrap",
        "driver_reason": "the installed Kiro Crew has no detached runner; the sent checkout is used",
        "egress": True,
        "free_bytes": 40 * 1024**3,
    }
    base.update(over)
    return base


def test_a_ready_host_reads_ok_with_its_driver() -> None:
    seen = ha.read_preflight(_facts())
    assert seen["ok"] and seen["missing"] == [] and seen["driver"] == "bootstrap"
    assert "no detached runner" in seen["driver_reason"] and seen["free_gib"] == 40.0


@pytest.mark.parametrize(
    ("over", "words"),
    [
        ({"platform": "FreeBSD"}, "pods run on Linux and macOS hosts"),
        ({"git": "git version 2.20.1"}, "git 2.25"),
        ({"driver": "none"}, "Python 3.12"),
        ({"node": ""}, "Node.js"),
        ({"free_bytes": 1024**3}, "GiB free"),
    ],
)
def test_each_lack_is_one_sentence(over, words) -> None:
    seen = ha.read_preflight(_facts(**over))
    assert not seen["ok"] and len(seen["missing"]) == 1 and words in seen["missing"][0]


@pytest.mark.parametrize("node", ["v18.19.0", "v20.11.0", "v22.11.0"])
def test_a_node_below_the_dashboards_floor_is_named_with_the_floor(node) -> None:
    seen = ha.read_preflight(_facts(node=node))
    assert not seen["ok"] and seen["missing"] == [
        f"Install Node.js 22.12.0 or newer with npm (this host has {node}): a pod builds its "
        "dashboard there."
    ]


def test_the_host_jobs_node_floor_is_the_gateways() -> None:
    from kiro_crew.cloud import host_pod_job_env
    from kiro_crew.constants import MIN_NODE_VERSION

    assert host_pod_job_env.NODE_MIN == MIN_NODE_VERSION


def test_no_egress_is_a_warning_not_a_refusal() -> None:
    seen = ha.read_preflight(_facts(egress=False))
    assert seen["ok"] and seen["warnings"]


def test_the_probe_verb_is_a_fixed_script() -> None:
    from kiro_crew.cloud import ec2
    from kiro_crew.cloud import host_pod_scripts as hps

    assert (
        hps.script("probe", ec2.PUBLIC_REPO_URL)
        .rstrip()
        .endswith("probe https://github.com/kirodotdev/KiroCrew.git")
    )
    with pytest.raises(hps.ScriptRefused):
        hps.script("probe", "file:///etc")


# ── a host without /proc (macOS) ──


def test_without_proc_a_process_start_comes_from_ps(host: Path) -> None:
    import shutil

    if shutil.which("ps") is None:
        pytest.skip("ps is not on this machine")
    answer = _on_host(
        host,
        "",
        """
        import os
        real_isdir = os.path.isdir
        os.path.isdir = lambda p: False if p == "/proc/self" else real_isdir(p)
        start, state = j._proc_start(os.getpid())
        print(json.dumps({"start": start, "state": state,
                          "again": list(j._proc_start(os.getpid())),
                          "gone": list(j._ps_start(2 ** 22 + 7))}))
        """,
    )
    assert len(answer["start"].split()) == 5 and answer["state"] in ("R", "S")
    assert answer["again"] == [answer["start"], answer["state"]]
    assert answer["gone"] == ["", ""]


# ── the pod runs the way its job does ──


_UNIT_WRITING_POD_UP = """
import os, sys
if os.environ.get("KIROCREW_POD_BACKEND") != "detached":
    units = os.path.join(os.path.expanduser("~"), ".config", "systemd", "user")
    os.makedirs(units, exist_ok=True)
    open(os.path.join(units, "kirocrew-pod@.service"), "w").close()
print('{"status": "up", "port": 1, "health": 200}')
"""


@pytest.mark.parametrize(("linger", "unit"), [(False, False), (True, True)])
def test_a_pod_on_a_host_without_lingering_runs_detached_and_writes_no_unit(
    tmp_path, linger, unit
) -> None:
    """A systemd host reached with no sudo: without lingering the job runs detached, and the
    pod CLI it starts is told to as well, so systemd cannot stop the pod with the last
    session. With lingering on, a unit is allowed for both."""
    mark = tmp_path / "run-systemd-system"
    mark.mkdir()
    (tmp_path / "home").mkdir()
    stub = tmp_path / "pod-cli"
    stub.write_text(f"#!{sys.executable}\n{_UNIT_WRITING_POD_UP}", encoding="utf-8")
    stub.chmod(0o755)
    body = f"""
    j.SYSTEMD_MARK = {str(mark)!r}
    j._linger_now = lambda: {linger}
    out = j.run([{str(stub)!r}, "pod", "up", "x"], timeout=60).stdout
    print(json.dumps({{"backend": j.backend(), "runner": j.pod_runner(),
                       "pod_env": j.env().get(j.BACKEND_ENV, ""), "out": out}}))
    """
    seen = _on_host(tmp_path, "", body, extra_env={job_mod.SUDO_ENV: "no", job_mod.BACKEND_ENV: ""})
    assert seen["backend"] == seen["runner"] == ("systemd" if linger else "detached")
    assert seen["pod_env"] == ("" if linger else "detached")
    units = tmp_path / "home" / ".config" / "systemd" / "user"
    assert units.exists() is unit
