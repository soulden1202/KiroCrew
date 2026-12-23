"""What the host job reads of the host itself: the attach preflight's ``probe`` verb, and
which boot this is (a pod that was up before the host restarted reads ``failed``).

Shipped beside ``cloud/host_pod_job.py`` and imported by it on the host, like
``host_pod_job_env``: stdlib only, Python 3.7 or later. Each function takes the job
module as its first argument and reads every helper from it at call time.
"""

from __future__ import annotations

import os
import platform
import shutil
import sys
from typing import Any


def probe(j: Any, repo_url: str) -> dict:
    """What an attach's preflight reads of this host, in one answer.

    *j* is the job module, so every helper is read from it at call time.
    """
    j.check(j.REPO_RE, repo_url, "repo")
    j.job_env.refresh(j.ROOT)
    git = j.job_env.which("git", j.ROOT)
    version = j.run([git, "--version"], timeout=30).stdout.strip() if git else ""
    node = j.job_env.best_node(j.ROOT)
    npm = os.path.join(os.path.dirname(node), "npm") if node else ""
    npm = npm if npm and os.access(npm, os.X_OK) else j.job_env.which("npm", j.ROOT)
    node_version = j.run([node, "--version"], timeout=30).stdout.strip() if node else ""
    launcher = j.installed_kirocrew()
    installed_version = ""
    if launcher:
        installed_version = j.run([launcher, "--version"], timeout=60, pod=True).stdout.strip()[
            -80:
        ]
    try:
        egress = bool(git) and (
            j.run([git, "ls-remote", "--exit-code", repo_url, "HEAD"], timeout=20).returncode == 0
        )
    except j.JobError:  # a timeout is no egress, a warning, as a refused connection is
        egress = False
    try:
        free = shutil.disk_usage(os.path.expanduser("~")).free
    except OSError:
        free = 0
    systemd = os.path.isdir(j.SYSTEMD_MARK)
    driver = j.choose_driver()
    python = j.bootstrap_python()
    found = {"git": git, "node": node, "npm": npm, "kirocrew": launcher, "python": python}
    return {
        "tool_paths": {k: j.job_env.origin(v, j.ROOT) for k, v in found.items()},
        "platform": platform.system(),
        "arch": platform.machine(),
        "systemd": systemd,
        "linger": j._linger_now() if systemd else False,
        "runner": j.backend(),
        "pod_runner": j.pod_runner(),
        "git": version[-60:],
        "python": "%d.%d" % sys.version_info[:2],
        "bootstrap_python": bool(python),
        "node": node_version[-30:],
        "npm": bool(npm),
        "kirocrew": installed_version,
        "driver": driver["driver"],
        "driver_reason": driver["reason"],
        "egress": egress,
        "free_bytes": int(free),
    }


#: Where Linux says which boot this is; it changes on every boot.
BOOT_ID_FILE = "/proc/sys/kernel/random/boot_id"


def boot_id() -> str:
    """This boot's id, or ``""`` where the host cannot say (no ``/proc``)."""
    try:
        with open(BOOT_ID_FILE, encoding="ascii", errors="replace") as fh:
            return fh.read(64).strip()
    except OSError:
        return ""


def gone_since_up(j: Any, name: str, state: dict, pod: dict) -> dict:
    """*state*, written ``failed`` when it says ``up`` and the pod says it is not.

    One state, not ``up`` beside a pod that is down: ``host_restarted`` when the boot id
    differs from the one recorded at ``up``, else ``pod_stopped``.
    """
    if state.get("phase") != "up" or not pod or pod.get("status") == "up":
        return state
    was, now = str(state.get("boot_id") or ""), j.boot_id()
    if was and now and was != now:
        error = "host_restarted: the host restarted since the pod went up; up it again"
    else:
        error = "pod_stopped: the pod is no longer running; up it again"
    j.write_state(name, phase="failed", error=error, log_tail=j.job_log(name, 20)[-j.TAIL :])
    return j.read_state(name)


__all__ = ["BOOT_ID_FILE", "boot_id", "gone_since_up", "probe"]
