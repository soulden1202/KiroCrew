"""Attached hosts: a machine the owner already has, reached over SSH, for one app.

What is pinned: an attach records a host on the attach lane for the app it names, inside
its own limit (``max_attached_per_app``), never twice for one destination; it does not
count against ``max_live_per_app`` and has no lifetime; the app lists it, runs pods on it
through the ssh transport and cannot launch on its lane; removing it detaches (each pod
stopped, the shared connection ended, the record removed) and never deletes the machine;
clean deletes the host pods folder alone, only when every pod stopped, never through a
symlink; and an unreachable host is still forgotten, with what may still run there named.

The host is a folder under ``tmp_path`` reached through a fake ``ssh`` (``fake_ssh.py``)
that runs the remote command with the local ``sh``.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fake_pod_lane import FakeHost
from fake_ssh import calls, install

from kiro_crew.apps import hosts_attach as ha
from kiro_crew.apps import hosts_sdk as hosts
from kiro_crew.cloud import attach_engine as ae
from kiro_crew.cloud import launch_job as lj
from kiro_crew.cloud import ssh_pod_transport as st
from kiro_crew.testing.wait import FALLBACK_TIMEOUT_SECS

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the attach lane is POSIX")

APP = "host-app"
OTHER = "other-app"
DEST = "builder@box.example.test"


class _Rows:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def log_api_access(self, **kwargs: Any) -> None:
        self.rows.append(kwargs)


@pytest.fixture()
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.setenv("KIROCREW_HOME", str(tmp_path / "crew-home"))
    (tmp_path / "crew-home").mkdir()
    host = FakeHost(tmp_path / "host", tmp_path / "unused.git")
    install(tmp_path / "bin")
    log = tmp_path / "ssh.log"
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ.get('PATH', '/usr/bin:/bin')}")
    monkeypatch.setenv("FAKE_SSH_LOG", str(log))
    monkeypatch.setenv("FAKE_SSH_HOME", str(host.home))
    monkeypatch.setenv("KIROCREW_POD_BACKEND", "detached")
    monkeypatch.setenv("PYTHONPATH", str(host.site))
    for name in ("FAKE_SSH_FAIL", "FAKE_SSH_FAIL_SHARED", "FAKE_SSH_G"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(st, "control_path", lambda: "/run/fake-attach/%C")
    sink = _Rows()
    monkeypatch.setattr("kiro_crew.sel.sel", lambda: sink)
    monkeypatch.setattr(hosts, "grant_refusal", lambda _app: "")
    limits = SimpleNamespace(
        max_live_per_app=2, lifetime_hours=4, sizes=["light"], max_attached_per_app=2
    )
    monkeypatch.setattr(hosts, "_limits", lambda: limits)
    state = SimpleNamespace(
        owner_id="owner-1",
        cloud_launch_sync=True,
        cloud_launch_store=lj.LaunchJobStore(root=tmp_path / "launch-jobs"),
    )
    yield SimpleNamespace(state=state, host=host, log=log, limits=limits, rows=sink.rows)
    host.stop_all()


def _run(coro: Any) -> Any:
    return asyncio.run(asyncio.wait_for(coro, FALLBACK_TIMEOUT_SECS))


def _attach(world: Any, app: str = APP, dest: str = DEST, port: int = 0) -> Any:
    return _run(
        ha.create(
            world.state,
            app=app,
            destination=dest,
            port=port,
            label="lab",
            facts={"user": "fakeuser", "hostname": dest},
        )
    )


def test_an_attach_records_a_host_on_the_attach_lane_for_the_app(world) -> None:
    job = _attach(world, port=2222)
    fresh = world.state.cloud_launch_store.get(job.id)
    assert fresh.provider_id == ae.ATTACH_PROVISIONER_ID and fresh.launched_by == APP
    assert fresh.profile == DEST and fresh.status == lj.DONE
    assert hosts.host_view(fresh)["steps"] == []
    assert fresh.region == "" and fresh.expires_at == 0 and fresh.instance_id == ""
    assert fresh.attach["port"] == 2222 and fresh.attach["user"] == "fakeuser"
    assert ae.attach_port(fresh) == 2222
    sdk = hosts.AppHostsSDK(APP, http_app={"state": world.state})
    assert [h["job_id"] for h in _run(sdk.list())] == [job.id]
    other = hosts.AppHostsSDK(OTHER, http_app={"state": world.state})
    assert _run(other.list()) == []


def test_an_attached_host_view_says_detach_and_its_own_facts(world) -> None:
    job = _attach(world, port=2222)
    facts = {
        "hostname": "box.example",
        "host_key_checked": False,
        "via_proxy": True,
        "preflight": {"ok": True, "driver": "bootstrap", "driver_reason": "no pod verbs"},
    }
    fresh = _run(ha.update_facts(world.state, job.id, facts))
    view = hosts.host_view(fresh)
    assert view["removal"] == "detach"
    attach = view["attach"]
    assert attach["port"] == 2222 and attach["remote_user"] == "fakeuser"
    assert attach["hostname"] == "box.example" and attach["via_proxy"] is True
    assert attach["host_key_checked"] is False and attach["attached_at"] > 0
    assert attach["preflight"]["driver"] == "bootstrap"
    assert attach["preflight"]["driver_reason"] == "no pod verbs"
    launched = lj.LaunchJob(id="a" * 12, profile="p", region="r", size_key="light")
    assert hosts.host_view(launched)["removal"] == "delete"
    assert hosts.host_view(launched)["attach"] is False


def test_an_attach_has_its_own_limit_and_never_twice(world) -> None:
    _attach(world)
    with pytest.raises(ha.AttachRefused) as twice:
        _attach(world)
    assert twice.value.code == ha.ALREADY_ATTACHED
    _attach(world, dest="box-two")
    with pytest.raises(ha.AttachRefused) as limit:
        _attach(world, dest="box-three")
    assert limit.value.code == ha.ATTACH_LIMIT_REACHED
    _attach(world, app=OTHER, dest="box-four")


@pytest.mark.parametrize("typed", [DEST, "  builder@BOX.Example.TEST "])
def test_an_address_another_app_has_attached_is_refused_before_anything_is_made(
    world, typed
) -> None:
    _attach(world)
    before = sorted(j.id for j in world.state.cloud_launch_store.list())
    with pytest.raises(ha.AttachRefused) as taken:
        _attach(world, app=OTHER, dest=typed)
    assert taken.value.code == ha.ATTACHED_FOR_ANOTHER_APP and APP in taken.value.detail
    assert sorted(j.id for j in world.state.cloud_launch_store.list()) == before
    # Another port, or the same machine under another alias, is another address.
    _attach(world, app=OTHER, port=2222)
    _attach(world, app=OTHER, dest="another-alias")
    assert ha.address(" Builder@BOX.test ", 0) == ("Builder", "box.test", 0)


def test_no_machine_is_attached_while_the_owners_limits_cannot_be_read(world, monkeypatch) -> None:
    monkeypatch.setattr(hosts, "_limits", lambda: None)
    with pytest.raises(ha.AttachRefused) as unread:
        _attach(world)
    assert unread.value.code == hosts.LIMITS_UNREADABLE
    assert ha.attached_jobs(world.state.cloud_launch_store.list(), APP) == []
    sdk = hosts.AppHostsSDK(APP, http_app={"state": world.state})
    assert _run(sdk.limits())["max_attached_per_app"] == 0


def test_attached_hosts_do_not_count_as_launched_and_have_no_lifetime(world) -> None:
    job = _attach(world)
    sdk = hosts.AppHostsSDK(APP, http_app={"state": world.state})
    limits = _run(sdk.limits())
    assert limits["live"] == 0 and limits["attached"] == 1
    assert limits["max_attached_per_app"] == 2
    assert not hosts.is_live(job, APP)
    assert _run(hosts.expire_hosts(world.state, now=10**12)) == []
    assert not world.state.cloud_launch_store.get(job.id).removed_at


def test_the_lane_is_offered_and_cannot_be_launched(world) -> None:
    sdk = hosts.AppHostsSDK(APP, http_app={"state": world.state})
    assert ae.ATTACH_PROVISIONER_ID in [r["id"] for r in _run(sdk.providers())]
    with pytest.raises(hosts.AppHostRefused) as caught:
        _run(sdk.launch(ae.ATTACH_PROVISIONER_ID, "", "", "light"))
    assert caught.value.code == hosts.ATTACH_ONLY


def test_a_pod_verb_on_an_attached_host_goes_over_ssh(world) -> None:
    job = _attach(world)
    fresh = world.state.cloud_launch_store.get(job.id)
    fresh.app_pods = ["p1"]
    world.state.cloud_launch_store.save(fresh)
    sdk = hosts.AppHostsSDK(APP, http_app={"state": world.state})
    view = _run(sdk.pod(job.id, "status", "p1"))
    assert view["phase"] == "" and view["status"] == "down"
    (argv,) = [argv for argv in calls(world.log) if "-G" not in argv]
    assert argv[argv.index("--") + 1] == DEST


def _with_pod(world: Any) -> Any:
    job = _attach(world)
    fresh = world.state.cloud_launch_store.get(job.id)
    fresh.app_pods = ["p1"]
    world.state.cloud_launch_store.save(fresh)
    (world.host.home / "kirocrew-host-pods" / "pods" / "p1").mkdir(parents=True)
    return fresh


def test_removing_an_attached_host_detaches_it(world) -> None:
    job = _with_pod(world)
    sdk = hosts.AppHostsSDK(APP, http_app={"state": world.state})
    view = _run(sdk.remove(job.id))
    assert view["removed_at"] > 0
    assert view["pods_stopped"] == ["p1"] and "kirocrew-host-pods" in view["left_behind"]
    assert view["pods_left"] == [] and view["cleaned"] is False
    assert not (world.host.home / "kirocrew-host-pods" / "pods" / "p1").exists()
    assert (world.host.home / "kirocrew-host-pods").is_dir()
    seen = calls(world.log)
    assert any("-O" in argv and "exit" in argv for argv in seen)


def test_clean_deletes_the_host_pods_folder_and_nothing_else(world) -> None:
    job = _with_pod(world)
    (world.host.home / "keep.txt").write_text("mine\n", encoding="utf-8")
    _updated, info = _run(ha.detach(world.state, job, clean=True))
    assert info["pods_stopped"] == ["p1"] and info["cleaned"] is True
    assert not (world.host.home / "kirocrew-host-pods").exists()
    assert (world.host.home / "keep.txt").read_text(encoding="utf-8") == "mine\n"
    assert info["left_behind"] == "Nothing this product made is left on the host."


def _unreadable_record(world: Any) -> None:
    root = world.state.cloud_launch_store._root
    root.mkdir(parents=True, exist_ok=True)
    (root / ("f" * 12 + ".json")).write_text("{not json", encoding="utf-8")


def test_an_attach_waits_while_a_launch_record_cannot_be_read(world) -> None:
    _unreadable_record(world)
    with pytest.raises(ha.AttachRefused) as caught:
        _attach(world)
    assert caught.value.code == hosts.LAUNCH_RECORD_UNREADABLE
    assert ha.attached_jobs(world.state.cloud_launch_store.list()) == []


def test_clean_keeps_the_folder_while_a_launch_record_cannot_be_read(world) -> None:
    job = _with_pod(world)
    _unreadable_record(world)
    _updated, info = _run(ha.detach(world.state, job, clean=True))
    assert info["cleaned"] is False and ha.UNREADABLE_TEXT in info["left_behind"]
    assert (world.host.home / "kirocrew-host-pods").is_dir()


@pytest.mark.parametrize("app", [APP, OTHER])
def test_clean_keeps_a_folder_shared_through_another_ssh_alias(world, app, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_SSH_G", "user fakeuser\nhostname box.example.test\nport 2222\n")
    facts = {"user": "fakeuser", "hostname": "box.example.test", "resolved_port": 2222}
    job = _with_pod(world)
    job = _run(ha.update_facts(world.state, job.id, facts))
    other = _run(
        ha.create(
            world.state,
            app=app,
            destination="second-alias",
            label="",
            port=2222,
            facts={**facts, "hostname": "BOX.example.test"},
        )
    )
    other.app_pods = ["p2"]
    world.state.cloud_launch_store.save(other)
    pods = world.host.home / "kirocrew-host-pods" / "pods"
    (pods / "p2").mkdir()

    updated, info = _run(ha.detach(world.state, job, clean=True))
    assert updated.removed_at and info["pods_stopped"] == ["p1"]
    assert not info["cleaned"] and (pods / "p2").is_dir() and not (pods / "p1").exists()
    assert "another attachment" in info["left_behind"]
    assert world.state.cloud_launch_store.get(other.id).app_pods == ["p2"]
    assert any(
        r["operation"] == "hosts.pod.key_remove" and r["outcome"] == "allowed" for r in world.rows
    )
    _, last = _run(ha.detach(world.state, other, clean=True))
    assert last["cleaned"] and not pods.parent.exists()


@pytest.mark.parametrize(
    "different", [{"user": "other"}, {"hostname": "other.test"}, {"resolved_port": 2222}]
)
def test_another_ssh_account_does_not_prevent_clean(world, different) -> None:
    job = _attach(world)
    job = _run(ha.update_facts(world.state, job.id, {"resolved_port": 22}))
    other = _attach(world, app=OTHER, dest="second-alias")
    _run(ha.update_facts(world.state, other.id, {"resolved_port": 22, **different}))
    _, info = _run(ha.detach(world.state, job, clean=True))
    assert info["cleaned"]


def test_detach_stops_a_pod_reserved_after_the_callers_snapshot(world) -> None:
    from kiro_crew.apps import host_pods_sdk as pods

    job = _attach(world)
    assert _run(pods._reserve(world.state, job.id, "p1", hosts._Row("hosts.pod")))
    (world.host.home / "kirocrew-host-pods" / "pods" / "p1").mkdir(parents=True)
    _, info = _run(ha.detach(world.state, job))
    assert info["pods_stopped"] == ["p1"]


def test_detach_closes_pod_admission_before_it_stops_pods(world, monkeypatch) -> None:
    from kiro_crew.apps import host_pods_sdk as pods

    async def reserve_during_detach(state, job_id):
        with pytest.raises(hosts.AppHostRefused) as caught:
            await pods._reserve(state, job_id, "late", hosts._Row("hosts.pod"))
        assert caught.value.code == pods.HOST_NOT_READY

    monkeypatch.setattr(pods, "close_job_forwards", reserve_during_detach)
    updated, _ = _run(ha.detach(world.state, _attach(world)))
    assert updated.removed_at


def test_detach_stops_a_pod_saved_while_it_stopped_the_others(world, monkeypatch) -> None:
    from kiro_crew.cloud import host_pod_transport as tr

    job = _with_pod(world)
    real = tr.run_verb
    downs: list[str] = []

    def down(transport, verb, name, **kwargs):
        downs.append(name)
        if name == "p1":
            # A reservation admitted before the removal mark, saved only now.
            fresh = world.state.cloud_launch_store.get(job.id)
            fresh.app_pods = [*fresh.app_pods, "p2"]
            world.state.cloud_launch_store.save(fresh)
            (world.host.home / "kirocrew-host-pods" / "pods" / "p2").mkdir()
        return real(transport, verb, name, **kwargs)

    monkeypatch.setattr(tr, "run_verb", down)
    _, info = _run(ha.detach(world.state, job))
    assert downs == ["p1", "p2"] and info["pods_stopped"] == ["p1", "p2"]


def test_a_stop_the_host_job_refused_keeps_the_pod_and_its_folder(world, monkeypatch) -> None:
    """The job answers ``down_failed`` unless ``pod down`` said stopped or reclaimed."""
    from kiro_crew.cloud import host_pod_transport as tr

    job = _with_pod(world)

    def down(*_a, **_k):
        raise tr.HostPodError("down_failed", "pod down did not report stopped or reclaimed")

    monkeypatch.setattr(tr, "run_verb", down)
    updated, info = _run(ha.detach(world.state, job, clean=True))
    assert updated.removed_at and info["pods_left"] == ["p1"] and info["pods_stopped"] == []
    assert info["cleaned"] is False
    assert (world.host.home / "kirocrew-host-pods" / "pods" / "p1").is_dir()


@pytest.mark.parametrize("verb", ["up", "status", "restart", "down", "logs", "api", "open"])
def test_repointed_alias_takes_no_remote_pod_operation(world, monkeypatch, verb) -> None:
    from kiro_crew.apps import host_pods_key as key
    from kiro_crew.apps import pods_sdk
    from kiro_crew.cloud import host_pod_bundle as bundle

    job = _with_pod(world)
    _run(ha.update_facts(world.state, job.id, {"preflight": {"ok": True}, "resolved_port": 22}))
    monkeypatch.setenv("FAKE_SSH_G", "user fakeuser\nhostname other.test\nport 22\n")
    monkeypatch.setattr(bundle, "build", lambda *a, **k: bundle.Bundle("github", b"", ""))

    async def owner(*args):
        return ""

    monkeypatch.setattr(pods_sdk, "host_owner_refusal", owner)
    sent = []

    def remote(*args, **kwargs):
        sent.append(True)
        raise AssertionError("sent a pod operation to the new recipient")

    monkeypatch.setattr(st.SshPodTransport, "run", remote)
    monkeypatch.setattr(st.SshPodTransport, "forward", remote)
    sdk = hosts.AppHostsSDK(APP, http_app={"state": world.state})
    if verb == "api":
        call = sdk.pod_api(job.id, "p1", "GET", "/api/health")
    elif verb == "open":
        call = sdk.pod_open(job.id, "p1", request={"owner": True})
    else:
        call = sdk.pod(job.id, verb, "p1", checkout=str(world.host.home), commit="a" * 40)
    with pytest.raises(hosts.AppHostRefused) as caught:
        _run(call)
    assert caught.value.code == key.RECIPIENT_CHANGED
    assert not sent


@pytest.mark.parametrize("operation", ["up", "open"])
def test_detach_drains_an_admitted_pod_operation_before_cleanup(world, monkeypatch, operation):
    from kiro_crew.apps import host_pods_key as key
    from kiro_crew.apps import host_pods_sdk as pods
    from kiro_crew.apps import pods_sdk
    from kiro_crew.cloud import host_pod_bundle as bundle
    from kiro_crew.cloud import host_pod_transport as tr
    from kiro_crew.testing.wait import await_until

    job = _with_pod(world)
    _run(ha.update_facts(world.state, job.id, {"preflight": {"ok": True}}))
    monkeypatch.setattr(bundle, "build", lambda *a, **k: bundle.Bundle("github", b"", ""))
    monkeypatch.setattr(key, "carry", lambda job: key.Carry(False, "", ""))
    sdk = hosts.AppHostsSDK(APP, http_app={"state": world.state})
    history = []
    close = pods.close_job_forwards

    async def flow():
        entered, resume = asyncio.Event(), asyncio.Event()

        async def dispatch(lane, verb, *args, **kwargs):
            if verb in ("url", "start"):
                entered.set()
                await await_until(resume)
                history.append(verb)
            return {"port": 12345, "status": "up"}

        async def drain(state, jid):
            # Resume the admitted dispatch once teardown reaches the drain.
            asyncio.get_running_loop().call_soon(resume.set)
            await close(state, jid)
            history.append("drained")

        async def token(*args):
            return "test-token"

        async def owner(*args):
            return ""

        async def act():
            if operation == "open":
                await sdk.pod_open(job.id, "p1", request={"owner": True})
            else:
                await sdk.pod(job.id, "up", "p1", checkout=str(world.host.home), commit="b" * 40)

        def send(lane, verb, *args, **kwargs):
            history.append(verb)
            return {"ok": True}

        monkeypatch.setattr(pods, "_verb", dispatch)
        monkeypatch.setattr(pods, "_take_token", token)
        monkeypatch.setattr(pods_sdk, "host_owner_refusal", owner)
        monkeypatch.setattr(tr, "open_forward", lambda *args: (object(), 12345))
        monkeypatch.setattr(tr, "close_forward", lambda _: history.append("closed"))
        monkeypatch.setattr(tr, "run_verb", send)
        monkeypatch.setattr(pods, "close_job_forwards", drain)
        task = asyncio.create_task(act())
        try:
            await await_until(entered)
            _, info = await ha.detach(world.state, job)
            assert info["pods_stopped"] == ["p1"]
        finally:
            resume.set()
            if operation == "open":
                # The open resumed after the detach began: it hands out no link.
                with pytest.raises(hosts.AppHostRefused) as refused:
                    await await_until(task)
                assert refused.value.code == pods.HOST_NOT_READY
            else:
                await await_until(task)
        try:
            assert not pods._forwards(world.state)
        finally:
            await close(world.state, job.id)

    _run(flow())
    assert history.index("url" if operation == "open" else "start") < history.index("drained")
    assert history.index("drained") < history.index("down")
    if operation == "open":
        assert history.index("closed") < history.index("drained")


def test_alias_checked_again_before_the_bundle_forward(world, monkeypatch):
    from kiro_crew.apps import host_pods_key as key
    from kiro_crew.cloud import host_pod_bundle as bundle
    from kiro_crew.platform.interfaces_pods import PodRunResult

    job = _with_pod(world)
    _run(ha.update_facts(world.state, job.id, {"preflight": {"ok": True}, "resolved_port": 22}))
    monkeypatch.setattr(key, "carry", lambda _: key.Carry(False, "", ""))
    monkeypatch.setattr(bundle, "build", lambda *a, **k: bundle.Bundle("bundle", b"x", "a" * 64))
    recipient = st.SshConfig("fakeuser", DEST, 22, True, False)
    monkeypatch.setattr(st, "read_config", lambda *_: recipient)
    sent = []

    def start(*args, **kwargs):
        nonlocal recipient
        sent.append("start")
        recipient = recipient._replace(port=2222)
        return PodRunResult(0, 'KCHP-RESULT {"ok":true}\n', "")

    def forward(*args, **kwargs):
        sent.append("forward")
        raise AssertionError("opened a bundle forward to the new recipient")

    monkeypatch.setattr(st.SshPodTransport, "run", start)
    monkeypatch.setattr(st.SshPodTransport, "forward", forward)
    sdk = hosts.AppHostsSDK(APP, http_app={"state": world.state})
    with pytest.raises(hosts.AppHostRefused) as caught:
        _run(sdk.pod(job.id, "up", "p1", checkout=str(world.host.home), commit="b" * 40))
    assert caught.value.code == key.RECIPIENT_CHANGED
    assert sent == ["start"]


def test_clean_refuses_a_symlinked_pods_folder(world, tmp_path) -> None:
    job = _attach(world)
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "precious").write_text("x\n", encoding="utf-8")
    (world.host.home / "kirocrew-host-pods").symlink_to(target)
    _updated, info = _run(ha.detach(world.state, job, clean=True))
    assert info["cleaned"] is False and (target / "precious").exists()


def test_an_unreachable_host_is_still_forgotten_and_says_what_may_run(world, monkeypatch) -> None:
    job = _with_pod(world)
    monkeypatch.setenv("FAKE_SSH_FAIL", "ssh: connect to host box port 22: Connection timed out")
    updated, info = _run(ha.detach(world.state, job, clean=True))
    assert updated.removed_at > 0 and info["pods_left"] == ["p1"] and info["cleaned"] is False
    assert "p1" in info["left_behind"] and ha.recover_down() in info["left_behind"]
    # The host job's own down, with the attach lane's confinement: never the bare CLI,
    # which reaches the machine user's ordinary pods.
    assert "KCHP_CONFINE=1" in info["left_behind"] and "/job-" in info["left_behind"]
    assert "kirocrew pod down" not in info["left_behind"]


# ── the preflight ──


def test_the_preflight_reads_the_host_over_ssh_and_names_its_driver(world) -> None:
    job = _attach(world)
    seen = _run(ha.preflight(world.state, job))
    assert seen["driver"] == "installed" and "detached runner" in seen["driver_reason"]
    assert seen["platform"] in ("Linux", "Darwin") and seen["runner"] == "detached"
    assert isinstance(seen["missing"], list) and seen["checked_at"] > 0


def test_the_preflight_builds_its_script_off_the_event_loop(world, monkeypatch) -> None:
    import threading

    from kiro_crew.cloud import host_pod_scripts as hps

    built = hps.script
    threads: list[bool] = []

    def script(*args: Any, **kwargs: Any) -> str:
        threads.append(threading.current_thread() is threading.main_thread())
        return built(*args, **kwargs)

    monkeypatch.setattr(hps, "script", script)
    seen = _run(ha.preflight(world.state, _attach(world)))
    assert seen["driver"] == "installed" and threads == [False]


def test_a_preflight_that_cannot_connect_names_why(world, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_SSH_FAIL", "Host key verification failed.")
    seen = _run(ha.preflight(world.state, _attach(world)))
    assert seen["ok"] is False and seen["code"] == st.HOST_KEY_UNKNOWN
    assert "known hosts" in seen["missing"][0]


def test_a_windows_host_is_refused_clearly(world, monkeypatch) -> None:
    from kiro_crew.platform.interfaces_pods import PodRunResult

    class _Windows:
        def run(self, script: str, *, timeout_secs: float) -> PodRunResult:
            return PodRunResult(
                1, "", "'exec' is not recognized as an internal or external command"
            )

    monkeypatch.setattr(
        ae, "engine_for_job", lambda job: SimpleNamespace(pod_transport=lambda **k: _Windows())
    )
    seen = _run(ha.preflight(world.state, _attach(world)))
    assert seen["code"] == "platform_unsupported" and "Windows" in seen["missing"][0]


def test_a_preflight_after_the_alias_moved_sends_nothing(world, monkeypatch) -> None:
    from kiro_crew.apps import host_pods_key as key

    job = _attach(world)
    moved = st.SshConfig("fakeuser", "other.example.test", 22, True, False)
    monkeypatch.setattr(st, "read_config", lambda *_: moved)
    seen = _run(ha.preflight(world.state, job))
    assert seen["ok"] is False and seen["reached"] is False
    assert seen["code"] == key.RECIPIENT_CHANGED and calls(world.log) == []


def test_a_preflight_once_the_detach_started_sends_nothing(world) -> None:
    from kiro_crew.apps.hosts_sdk import _mark_requested

    job = _attach(world)
    _run(_mark_requested(world.state, job))
    seen = _run(ha.preflight(world.state, job))
    assert seen["code"] == ha.BEING_DETACHED and calls(world.log) == []


def test_a_detach_cleans_only_after_an_admitted_preflight_ends(world, monkeypatch) -> None:
    import threading

    from kiro_crew.cloud import host_pod_scripts as hps
    from kiro_crew.platform.interfaces_pods import PodRunResult

    seen: list[str] = []
    probing, release = threading.Event(), threading.Event()

    class _Lane:
        def run(self, script: str, *, timeout_secs: float) -> PodRunResult:
            if script == hps.CLEAN_SCRIPT:
                seen.append("clean")
                return PodRunResult(0, 'KCHP-RESULT {"ok": true}\n', "")
            seen.append("probe")
            probing.set()
            release.wait(FALLBACK_TIMEOUT_SECS)
            seen.append("probe done")
            return PodRunResult(0, "", "")

        def close_shared(self) -> None:
            pass

    lane = _Lane()
    monkeypatch.setattr(
        ae, "engine_for_job", lambda job: SimpleNamespace(pod_transport=lambda **k: lane)
    )
    job = _attach(world)

    async def both() -> dict:
        from kiro_crew.apps import host_pods_sdk as pods
        from kiro_crew.testing.wait import async_wait_until

        store = world.state.cloud_launch_store
        check = asyncio.ensure_future(ha.preflight(world.state, job))
        await async_wait_until(probing.is_set)
        assert job.id in pods._attached_calls(world.state).values()
        detach = asyncio.ensure_future(ha.detach(world.state, job, clean=True))
        await async_wait_until(lambda: store.get(job.id).removal_requested_at)
        assert not detach.done()
        release.set()
        await check
        return (await detach)[1]

    info = _run(both())
    assert seen == ["probe", "probe done", "clean"] and info["cleaned"] is True


# ── a host that cannot run pods ──


@pytest.mark.parametrize(
    ("preflight", "can"),
    [
        ({"ok": False, "driver": "none", "missing": ["Install Python 3.12 or newer."]}, False),
        ({}, False),
        ({"ok": True, "driver": "bootstrap", "missing": []}, True),
    ],
)
def test_up_is_refused_before_anything_is_sent_when_the_preflight_failed(
    world, preflight, can
) -> None:
    job = _attach(world)
    fresh = _run(ha.update_facts(world.state, job.id, {"preflight": preflight}))
    assert hosts.host_view(fresh)["can_run_pods"] is can
    if can:
        return
    sdk = hosts.AppHostsSDK(APP, http_app={"state": world.state})
    with pytest.raises(hosts.AppHostRefused) as caught:
        _run(sdk.pod(job.id, "up", "p1", checkout="/nowhere", commit="a" * 40))
    assert caught.value.code == "host_cannot_run_pods"
    assert calls(world.log) == [] and world.state.cloud_launch_store.get(job.id).app_pods == []
    if preflight:
        assert "Python 3.12" in str(caught.value)


def test_a_launched_host_with_a_pod_lane_can_run_pods(world) -> None:
    launched = lj.LaunchJob(id="b" * 12, profile="p", region="r", size_key="light")
    launched.provider_id = "aws_ec2"
    assert hosts.host_view(launched)["can_run_pods"] is True


# ── what a detach says is left ──


def test_removing_an_attached_host_answers_what_stays_on_it(world, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_SSH_FAIL", "ssh: connect to host box port 22: Connection timed out")
    job = _attach(world)
    sdk = hosts.AppHostsSDK(APP, http_app={"state": world.state})
    view = _run(sdk.remove(job.id))
    assert view["removal"] == "detach" and view["removed_at"] > 0
    assert view["left_behind"] == ha.NOTHING_MADE
    assert view["pods_stopped"] == [] and view["pods_left"] == [] and view["cleaned"] is False


def test_a_host_never_reached_says_nothing_is_left(world, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_SSH_FAIL", "ssh: connect to host box port 22: Connection timed out")
    job = _attach(world)
    preflight = _run(ha.preflight(world.state, job))
    assert preflight["reached"] is False
    fresh = _run(ha.update_facts(world.state, job.id, ha.preflight_facts(preflight)))
    _updated, info = _run(ha.detach(world.state, fresh))
    assert info["left_behind"] == ha.NOTHING_MADE and info["pods_left"] == []


def test_a_host_a_preflight_reached_still_names_the_folder(world, monkeypatch) -> None:
    job = _attach(world)
    preflight = _run(ha.preflight(world.state, job))
    assert preflight["reached"] is True
    _run(ha.update_facts(world.state, job.id, ha.preflight_facts(preflight)))
    # A later check that cannot connect does not forget the folder is there.
    monkeypatch.setenv("FAKE_SSH_FAIL", "ssh: connect to host box port 22: Connection timed out")
    later = _run(ha.preflight(world.state, job))
    fresh = _run(ha.update_facts(world.state, job.id, ha.preflight_facts(later)))
    assert ha.folder_made(fresh)
    _updated, info = _run(ha.detach(world.state, fresh))
    assert "kirocrew-host-pods stays on the host" in info["left_behind"]


# ── names ──


@pytest.mark.parametrize(
    ("dest", "user", "port", "label"),
    [
        ("box.example.test", "dev", 0, "dev@box.example.test"),
        ("builder@box.example.test", "", 2222, "builder@box.example.test:2222"),
        ("kc-alias", "", 0, "kc-alias"),
    ],
)
def test_an_attached_host_is_named_by_its_destination_and_user(world, dest, user, port, label):
    job = _run(
        ha.create(world.state, app=APP, destination=dest, port=port, label="", facts={"user": user})
    )
    view = hosts.host_view(world.state.cloud_launch_store.get(job.id))
    assert view["label"] == label
    assert view["attach"]["destination"] == dest and view["attach"]["remote_user"] == user


def test_the_owners_own_label_is_kept(world) -> None:
    view = hosts.host_view(_attach(world))
    assert view["label"] == "lab" and view["attach"]["destination"] == DEST


@pytest.mark.parametrize("code", ["transport_timed_out", "no_answer"])
def test_a_preflight_answer_lost_after_sending_keeps_the_folder_sentence(world, code) -> None:
    job = _attach(world)
    lost = {"ok": False, "reached": False, "code": code, "missing": ["x"]}
    fresh = _run(ha.update_facts(world.state, job.id, ha.preflight_facts(lost)))
    _updated, info = _run(ha.detach(world.state, fresh))
    assert info["left_behind"] != ha.NOTHING_MADE and "kirocrew-host-pods" in info["left_behind"]
