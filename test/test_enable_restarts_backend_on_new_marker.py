"""An enable stops the backend that was spawned while the app held no owner-enable marker.

Such a backend has no ``KIROCREW_GATEWAY_ORIGIN``, so its audit rows are written by its own
process and its signing key is readable. The record says so (``started_without_marker``),
whoever wrote the marker since. The enable route stops that backend, bound to the record it
read, and starts the app again: the new spawn reads the marker. A listener the gateway only
adopted, a backend spawned with the marker, and a gateway with no loopback origin are left
alone, and a refused stop keeps the record tracked.
"""

from __future__ import annotations

import contextlib
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer
from apps_routes_coverage_helpers import APP, _install, _make_app, _setup_env

import kiro_crew.apps.backend as backend_mod
import kiro_crew.apps.routes as routes_mod
from kiro_crew.apps.backend_runtime import tracking
from kiro_crew.apps.host_exec_grants import host_exec_granted, revoke_host_exec
from kiro_crew.testing.ids import UNALLOCATABLE_PID

#: What the stop spy was asked to keep tracked on a refusal.
stop_kwargs: list[Any] = []


def _joined(thread: Any) -> None:
    """Join *thread* within a bound and assert it ended: a hang is a failure, not a timeout."""
    from kiro_crew.testing.wait import FALLBACK_TIMEOUT_SECS

    thread.join(FALLBACK_TIMEOUT_SECS)
    assert not thread.is_alive(), "the thread did not exit"


def _spy_lifecycle(
    monkeypatch: pytest.MonkeyPatch, *, stops: bool = True
) -> list[tuple[str, bool, Any]]:
    """Record each backend stop/start: the marker at that moment and the ``_expected`` record."""
    calls: list[tuple[str, bool, Any]] = []
    stop_kwargs.clear()
    # A gateway on the loopback address, so a spawn has an origin to carry.
    monkeypatch.setenv("KIROCREW_BOUND_PORT", "8123")
    monkeypatch.delenv("KIROCREW_BOUND_HOST", raising=False)

    def stop(name: str, *, _expected: Any = None, _retry_if_serving: Any = None) -> bool:
        calls.append(("stop", host_exec_granted(name), _expected))
        stop_kwargs.append(_retry_if_serving)
        return stops

    def start(name: str) -> None:
        calls.append(("start", host_exec_granted(name), None))

    monkeypatch.setattr(backend_mod, "stop_app_backend", stop)
    monkeypatch.setattr(routes_mod, "start_app_backend", start)
    return calls


async def _enable(client: TestClient) -> None:
    resp = await client.post(f"/api/apps/{APP}/enable")
    assert resp.status == 200, await resp.text()


async def _re_enable_without_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: Any
) -> list[tuple[str, bool, Any]]:
    """Enable an app, drop its marker, put *record* in the tracking table, enable again."""
    _setup_env(tmp_path, monkeypatch)
    _install(tmp_path)
    calls = _spy_lifecycle(monkeypatch)
    async with TestClient(TestServer(_make_app(dashboard_user="owner"))) as client:
        await _enable(client)
        # An app enabled before the marker existed: enabled on record, no marker.
        revoke_host_exec(APP)
        assert not host_exec_granted(APP)
        if record is not None:
            monkeypatch.setitem(tracking._processes, APP, record)
        calls.clear()

        await _enable(client)
    return calls


@pytest.mark.asyncio
async def test_re_enable_that_mints_the_marker_stops_the_backend_then_starts_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = tracking.AppProcess(
        app_name=APP,
        port=4321,
        proc=SimpleNamespace(pid=UNALLOCATABLE_PID),  # type: ignore[arg-type]
        started_without_marker=True,
    )
    calls = await _re_enable_without_marker(tmp_path, monkeypatch, record)

    # Stopped bound to the record read, then started with the marker already in place.
    assert [(kind, marker) for kind, marker, _ in calls] == [("stop", True), ("start", True)]
    assert calls[0][2] is record
    assert stop_kwargs and stop_kwargs[0]  # a health path: a refused stop keeps the record


@pytest.mark.asyncio
async def test_a_backend_spawned_with_the_marker_is_not_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)
    _install(tmp_path)
    calls = _spy_lifecycle(monkeypatch)
    async with TestClient(TestServer(_make_app(dashboard_user="owner"))) as client:
        await _enable(client)
        assert host_exec_granted(APP)
        spawned_with_marker = tracking.AppProcess(
            app_name=APP,
            port=4321,
            proc=SimpleNamespace(pid=UNALLOCATABLE_PID),  # type: ignore[arg-type]
            started_without_marker=False,
        )
        monkeypatch.setitem(tracking._processes, APP, spawned_with_marker)
        calls.clear()

        await _enable(client)

    assert [kind for kind, _marker, _ in calls] == ["start"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "record",
    [
        None,
        tracking.AppProcess(
            app_name=APP, port=4321, proc=None, adopted_pids=[4242], started_without_marker=True
        ),
        tracking.AppProcess(app_name=APP, starting=True, started_without_marker=True),
    ],
    ids=["no-record", "adopted-listener", "still-starting"],
)
async def test_a_backend_the_gateway_did_not_start_is_left_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: Any
) -> None:
    calls = await _re_enable_without_marker(tmp_path, monkeypatch, record)

    assert [kind for kind, _marker, _ in calls] == ["start"]


@pytest.mark.asyncio
async def test_no_gateway_origin_means_nothing_is_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A gateway bound to a specific interface gives no origin: a stop would buy nothing."""
    record = tracking.AppProcess(
        app_name=APP,
        port=4321,
        proc=SimpleNamespace(pid=UNALLOCATABLE_PID),  # type: ignore[arg-type]
        started_without_marker=True,
    )
    _setup_env(tmp_path, monkeypatch)
    _install(tmp_path)
    calls = _spy_lifecycle(monkeypatch)
    monkeypatch.setenv("KIROCREW_BOUND_HOST", "10.0.0.5")
    async with TestClient(TestServer(_make_app(dashboard_user="owner"))) as client:
        await _enable(client)
        revoke_host_exec(APP)
        monkeypatch.setitem(tracking._processes, APP, record)
        calls.clear()

        await _enable(client)

    assert [kind for kind, _marker, _ in calls] == ["start"]


@pytest.mark.asyncio
async def test_a_marker_written_by_the_grant_card_still_gets_the_backend_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The marker stands before this enable (the owner's yes on the card wrote it)."""
    from kiro_crew.apps.host_exec_grants import grant_host_exec

    _setup_env(tmp_path, monkeypatch)
    _install(tmp_path)
    calls = _spy_lifecycle(monkeypatch)
    async with TestClient(TestServer(_make_app(dashboard_user="owner"))) as client:
        await _enable(client)
        revoke_host_exec(APP)
        record = tracking.AppProcess(
            app_name=APP,
            port=4321,
            proc=SimpleNamespace(pid=UNALLOCATABLE_PID),  # type: ignore[arg-type]
            started_without_marker=True,
        )
        monkeypatch.setitem(tracking._processes, APP, record)
        assert grant_host_exec(APP)  # the card's write: no restart of its own here
        assert host_exec_granted(APP)
        calls.clear()

        await _enable(client)

    assert [kind for kind, _marker, _ in calls] == ["stop", "start"]
    assert calls[0][2] is record


def _restart_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: Any, *, stops: bool = True
) -> list[tuple[str, Any]]:
    """A granted app whose tracked backend is *record*; the stop and start are spied."""
    from kiro_crew.apps.host_exec_grants import grant_host_exec

    _setup_env(tmp_path, monkeypatch)
    _install(tmp_path)
    monkeypatch.setenv("KIROCREW_BOUND_PORT", "8123")
    monkeypatch.delenv("KIROCREW_BOUND_HOST", raising=False)
    assert grant_host_exec(APP)
    monkeypatch.setitem(tracking._processes, APP, record)
    calls: list[tuple[str, Any]] = []

    def stop(name: str, *, _expected: Any = None, _retry_if_serving: Any = None) -> bool:
        calls.append(("stop", _expected))
        generation = (1, tracking._LIFECYCLE_STOP)
        tracking._stop_transition.value = ((0, tracking._LIFECYCLE_START), generation)
        if stops:
            tracking._processes.pop(name, None)  # the stop took the record, as the real one does
        return stops

    monkeypatch.setattr(backend_mod, "stop_app_backend", stop)
    monkeypatch.setattr(
        backend_mod, "_start_app_backend", lambda name, **kw: calls.append(("start", kw))
    )
    return calls


def _flagged() -> tracking.AppProcess:
    return tracking.AppProcess(
        app_name=APP,
        port=4321,
        proc=SimpleNamespace(pid=UNALLOCATABLE_PID),  # type: ignore[arg-type]
        started_without_marker=True,
    )


def test_the_card_restart_stops_the_flagged_backend_bound_to_its_record_then_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kiro_crew.apps.host_exec_grants import restart_backend_that_predates_marker

    record = _flagged()
    calls = _restart_setup(tmp_path, monkeypatch, record)

    restart_backend_that_predates_marker(APP)

    assert [kind for kind, _ in calls] == ["stop", "start"]
    assert calls[0][1] is record


def test_a_refused_stop_starts_nothing_beside_the_running_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kiro_crew.apps.host_exec_grants import restart_backend_that_predates_marker

    calls = _restart_setup(tmp_path, monkeypatch, _flagged(), stops=False)

    restart_backend_that_predates_marker(APP)

    assert [kind for kind, _ in calls] == ["stop"]


@pytest.mark.parametrize(
    "record",
    [
        tracking.AppProcess(
            app_name=APP, port=4321, proc=None, adopted_pids=[4242], started_without_marker=True
        ),
        tracking.AppProcess(app_name=APP, starting=True, started_without_marker=True),
        tracking.AppProcess(
            app_name=APP,
            port=4321,
            proc=SimpleNamespace(pid=UNALLOCATABLE_PID),  # type: ignore[arg-type]
            started_without_marker=False,
        ),
    ],
    ids=["adopted-listener", "still-starting", "spawned-with-marker"],
)
def test_a_backend_that_needs_no_replacing_is_left_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: Any
) -> None:
    from kiro_crew.apps.host_exec_grants import restart_backend_that_predates_marker

    calls = _restart_setup(tmp_path, monkeypatch, record)

    restart_backend_that_predates_marker(APP)

    assert calls == []


def _published_spawns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *spawned: tracking.AppProcess | None,
    stops: bool = True,
    concurrent_stop: bool = False,
    concurrent_start: bool = False,
) -> list[tuple[str, Any]]:
    """The real ``_start_app_backend``; each spawn body publishes the next of *spawned*.

    The stop spy moves the lifecycle generation the way the real stop does and reports it
    the way the real stop does. With *concurrent_stop* a second stop (a disable) lands right
    after it; with *concurrent_start* a start lands right before it.
    """
    from kiro_crew.apps.host_exec_grants import grant_host_exec

    _setup_env(tmp_path, monkeypatch)
    _install(tmp_path)
    monkeypatch.setenv("KIROCREW_BOUND_PORT", "8123")
    monkeypatch.delenv("KIROCREW_BOUND_HOST", raising=False)
    assert grant_host_exec(APP)  # the owner enabled the app while the first spawn ran
    monkeypatch.setitem(tracking._lifecycle_generation, APP, (3, tracking._LIFECYCLE_START))
    monkeypatch.setattr(
        backend_mod,
        "get_app_manifest",
        lambda _n: SimpleNamespace(
            backend=SimpleNamespace(entryPoint="server.py", healthCheck="/health")
        ),
    )
    queue = list(spawned)
    calls: list[tuple[str, Any]] = []

    def body(name: str, _manifest: Any) -> tracking.AppProcess | None:
        calls.append(("spawn", None))
        record = queue.pop(0)
        if record is not None:  # None: the spawn fails on its bind check
            tracking._processes[name] = record  # published, replacing the STARTING placeholder
        return record

    def stop(name: str, *, _expected: Any = None, _retry_if_serving: Any = None) -> bool:
        calls.append(("stop", _expected))
        if not stops:
            return False
        with tracking._lock:
            if concurrent_start:  # a public start lands just before this stop takes the lock
                tracking._advance_lifecycle_locked(name, tracking._LIFECYCLE_START)
            previous = tracking._lifecycle_generation[name]
            produced = tracking._advance_lifecycle_locked(name, tracking._LIFECYCLE_STOP)
            tracking._stop_transition.value = (previous, produced)
            if concurrent_stop:
                tracking._advance_lifecycle_locked(name, tracking._LIFECYCLE_STOP)
            tracking._processes.pop(name, None)
        return True

    monkeypatch.setattr(backend_mod, "_start_app_backend_body", body)
    monkeypatch.setattr(backend_mod, "stop_app_backend", stop)
    return calls


def _second() -> tracking.AppProcess:
    return tracking.AppProcess(app_name=APP, port=4322, started_without_marker=False)


@pytest.mark.parametrize("entry", ["public_start", "crash_restart", "backstop"])
def test_a_marker_that_appears_during_any_start_replaces_the_published_child_after_a_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    """The public start, the crash restart and the backstop all end in the same stop."""
    first, second = _flagged(), _second()
    calls = _published_spawns(tmp_path, monkeypatch, first, second)
    before = tracking._lifecycle_generation[APP]

    if entry == "public_start":
        result = backend_mod.start_app_backend(APP)
        before = tracking._lifecycle_generation[APP]  # the public start bumped it itself
    elif entry == "crash_restart":
        result = backend_mod._start_app_backend(APP)
    else:
        result = backend_mod._start_app_backend(APP, _untracked_at=before)

    assert [kind for kind, _ in calls] == ["spawn", "stop", "spawn"]
    assert calls[1][1] is first  # bound to the record that was published
    assert result is second
    # The replacement is not a deliberate stop: a caller holding the generation it saw
    # before the start reads no stop in between.
    assert tracking._lifecycle_generation[APP] == before


def test_a_disable_that_lands_after_the_card_stop_wins_over_the_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A concurrent stop moves the generation past this stop's: nothing starts."""
    first = _flagged()
    calls = _published_spawns(tmp_path, monkeypatch, first, _second(), concurrent_stop=True)
    from kiro_crew.apps.host_exec_grants import restart_backend_that_predates_marker

    monkeypatch.setitem(tracking._processes, APP, first)  # published, as the card finds it
    assert restart_backend_that_predates_marker(APP) is None

    assert [kind for kind, _ in calls] == ["stop"]
    assert APP not in tracking._processes
    generation = tracking._lifecycle_generation[APP]
    assert generation == (5, tracking._LIFECYCLE_STOP)  # the disable's stop stands


def test_a_refused_stop_keeps_the_published_child_and_starts_nothing_beside_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _flagged()
    calls = _published_spawns(tmp_path, monkeypatch, first, stops=False)

    result = backend_mod.start_app_backend(APP)

    assert [kind for kind, _ in calls] == ["spawn", "stop"]
    assert result is first
    assert tracking._processes[APP] is first  # kept tracked, so a later stop can retry


def test_a_child_spawned_while_the_marker_was_absent_stays_when_it_is_still_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _flagged()
    calls = _published_spawns(tmp_path, monkeypatch, first)
    revoke_host_exec(APP)

    assert backend_mod.start_app_backend(APP) is first
    assert [kind for kind, _ in calls] == ["spawn"]


def test_a_start_that_lands_just_before_the_stop_does_not_leave_the_app_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The replacement is bound to the generation the stop produced, not to a guess."""
    first, second = _flagged(), _second()
    calls = _published_spawns(tmp_path, monkeypatch, first, second, concurrent_start=True)

    result = backend_mod._start_app_backend(APP)

    assert [kind for kind, _ in calls] == ["spawn", "stop", "spawn"]
    assert result is second
    # Restored to what stood before the stop, the concurrent start's own generation.
    assert tracking._lifecycle_generation[APP] == (4, tracking._LIFECYCLE_START)


def test_a_replacement_that_fails_to_start_is_reported_as_no_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a confirmed stop the old record is gone: its answer must not be returned."""
    first = _flagged()
    calls = _published_spawns(tmp_path, monkeypatch, first, None)

    result = backend_mod._start_app_backend(APP)

    assert [kind for kind, _ in calls] == ["spawn", "stop", "spawn"]
    assert result is None
    assert APP not in tracking._processes


@pytest.mark.asyncio
async def test_a_refused_stop_on_re_enable_starts_nothing_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)
    _install(tmp_path)
    calls = _spy_lifecycle(monkeypatch, stops=False)
    async with TestClient(TestServer(_make_app(dashboard_user="owner"))) as client:
        await _enable(client)
        revoke_host_exec(APP)
        record = _flagged()
        monkeypatch.setitem(tracking._processes, APP, record)
        calls.clear()

        resp = await client.post(f"/api/apps/{APP}/enable")
        body = await resp.json()

    assert [kind for kind, _marker, _ in calls] == ["stop"]  # nothing started beside it
    assert tracking._processes[APP] is record  # kept tracked
    assert "did not stop" in body["backend_refused"]


class _SlowExit:
    """A ``Popen`` stand-in whose exit the test decides: ``wait`` parks until released."""

    pid = UNALLOCATABLE_PID

    def __init__(self, *, exits: bool = True) -> None:
        import threading

        self.waiting = threading.Event()
        self.release = threading.Event()
        self._exits = exits  # False: the root is still alive when ``wait`` returns

    def poll(self) -> int | None:
        return 0 if self._exits and self.release.is_set() else None

    def wait(self, timeout: float | None = None) -> int:
        from kiro_crew.testing.wait import FALLBACK_TIMEOUT_SECS

        self.waiting.set()
        self.release.wait(FALLBACK_TIMEOUT_SECS)
        return 0


def _stop_race(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    serving_after: bool = False,
    root_exits: bool | None = None,
) -> SimpleNamespace:
    """A backend whose stop is parked in its wait, and a start that races it.

    *serving_after*: something still answers the port when the root has exited, so the
    stop is refused (``_retry_if_serving``).
    """
    import threading

    from kiro_crew.apps import host_exec_grants
    from kiro_crew.apps.backend_runtime import termination

    _setup_env(tmp_path, monkeypatch)
    _install(tmp_path)
    monkeypatch.setattr(host_exec_grants, "host_exec_granted", lambda _n: True)
    monkeypatch.setattr(
        backend_mod,
        "get_app_manifest",
        lambda _n: SimpleNamespace(
            backend=SimpleNamespace(entryPoint="server.py", healthCheck="/health")
        ),
    )
    monkeypatch.setattr(backend_mod.platform_compat, "kill_process_tree", lambda *_a: None)
    monkeypatch.setattr(termination, "_signal_backend_tree", lambda *_a, **_k: None)
    monkeypatch.setattr(
        termination, "_health_probe", lambda *_a, **_k: SimpleNamespace(healthy=serving_after)
    )
    proc = _SlowExit(exits=(not serving_after) if root_exits is None else root_exits)
    old = tracking.AppProcess(app_name=APP, port=4321, pid=proc.pid, proc=proc)  # type: ignore[arg-type]
    monkeypatch.setitem(tracking._processes, APP, old)
    events: list[str] = []
    real_lock = tracking.app_lifecycle_lock
    waiting = [0]  # actors parked on the app's lifecycle lock
    guard = threading.Lock()

    @contextlib.contextmanager
    def watched_lock(app_name: str) -> Any:
        with guard:
            waiting[0] += 1
        acquired = False
        try:
            with real_lock(app_name):
                with guard:
                    waiting[0] -= 1
                    acquired = True
                yield
        finally:
            if not acquired:
                with guard:
                    waiting[0] -= 1

    parked = SimpleNamespace(is_set=lambda: waiting[0] >= 1)  # someone waits for the lock

    def body(name: str, _manifest: Any) -> tracking.AppProcess:
        events.append("spawn")
        record = tracking.AppProcess(app_name=name, port=4322)
        tracking._processes[name] = record
        return record

    from kiro_crew.apps.backend_runtime import restart

    for module in (tracking, termination, backend_mod, restart):
        monkeypatch.setattr(module, "app_lifecycle_lock", watched_lock)
    monkeypatch.setattr(backend_mod, "_start_app_backend_body", body)
    results: dict[str, Any] = {}

    def stop() -> None:
        results["stop"] = backend_mod.stop_app_backend(
            APP, _expected=old, _retry_if_serving="/health"
        )

    def start() -> None:
        results["start"] = backend_mod.start_app_backend(APP)

    return SimpleNamespace(
        proc=proc, old=old, events=events, parked=parked, results=results, stop=stop, start=start
    )


def test_a_start_that_races_a_stop_waits_for_the_exit_and_spawns_once_after_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from kiro_crew.testing.wait import wait_until

    race = _stop_race(tmp_path, monkeypatch)
    stopper, starter = threading.Thread(target=race.stop), threading.Thread(target=race.start)
    stopper.start()
    wait_until(race.proc.waiting.is_set)  # the stop is waiting for the exit
    assert tracking._processes[APP].stopping  # the slot is held, not empty
    starter.start()
    wait_until(race.parked.is_set)  # the start found the placeholder and is waiting
    assert race.events == []  # nothing spawned beside the backend that is shutting down

    race.proc.release.set()
    _joined(stopper)
    _joined(starter)

    assert race.results["stop"] is True
    assert race.events == ["spawn"]  # exactly one backend, started after the exit
    assert tracking._processes[APP].port == 4322


def test_a_refused_stop_hands_a_waiting_start_the_old_backend_not_a_second_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from kiro_crew.testing.wait import wait_until

    race = _stop_race(tmp_path, monkeypatch, serving_after=True)
    stopper, starter = threading.Thread(target=race.stop), threading.Thread(target=race.start)
    stopper.start()
    wait_until(race.proc.waiting.is_set)
    starter.start()
    wait_until(race.parked.is_set)

    race.proc.release.set()
    _joined(stopper)
    _joined(starter)

    assert race.results["stop"] is False  # a descendant still serves: refused
    assert tracking._processes[APP] is race.old  # the old record is back, still tracked
    assert race.results["start"] is race.old
    assert race.events == []  # no second backend was spawned


def test_a_second_stop_of_the_same_app_waits_for_the_first_and_finds_nothing_to_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from kiro_crew.testing.wait import wait_until

    race = _stop_race(tmp_path, monkeypatch)
    stopper = threading.Thread(target=race.stop)
    second = threading.Thread(
        target=lambda: race.results.__setitem__("second", backend_mod.stop_app_backend(APP))
    )
    stopper.start()
    wait_until(race.proc.waiting.is_set)
    assert tracking._processes[APP].stopping  # the first stop holds the slot
    second.start()
    wait_until(race.parked.is_set)  # the second stop waits for the first, it does not interleave
    assert "second" not in race.results

    race.proc.release.set()
    _joined(stopper)
    _joined(second)

    assert race.results["stop"] is True
    assert race.results["second"] is False  # nothing was left to stop, and nothing signalled
    assert APP not in tracking._processes


def test_a_disable_stop_that_arrives_during_a_marker_restart_runs_after_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The restart is one operation: the stop waits for all of it, then stops what it started."""
    import threading

    from kiro_crew.apps.host_exec_grants import restart_backend_that_predates_marker
    from kiro_crew.testing.wait import wait_until

    race = _stop_race(tmp_path, monkeypatch)
    race.old.started_without_marker = True
    monkeypatch.setenv("KIROCREW_BOUND_PORT", "8123")
    monkeypatch.delenv("KIROCREW_BOUND_HOST", raising=False)
    _shutdown_flag(monkeypatch, False)
    restarter = threading.Thread(
        target=lambda: race.results.__setitem__(
            "restart", restart_backend_that_predates_marker(APP)
        )
    )
    disable = threading.Thread(
        target=lambda: race.results.__setitem__("disable", backend_mod.stop_app_backend(APP))
    )
    restarter.start()
    wait_until(race.proc.waiting.is_set)  # the restart's stop is waiting for the exit
    disable.start()
    wait_until(race.parked.is_set)
    assert race.events == []  # the disable did not slip in between the stop and the start

    race.proc.release.set()
    _joined(restarter)
    _joined(disable)

    assert race.events == ["spawn"]  # the restart ran to its end first
    assert race.results["restart"] is not None
    assert (
        tracking._lifecycle_generation[APP][1] == tracking._LIFECYCLE_STOP
    )  # disable's stop is last


def test_a_waiter_does_not_report_a_stopping_placeholder_as_a_running_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)
    monkeypatch.setitem(
        tracking._processes, APP, tracking.AppProcess(app_name=APP, port=4321, stopping=True)
    )

    assert tracking._await_inflight_spawn(APP, timeout=0) is None


def test_a_health_watch_outlives_a_stop_that_is_refused_and_ends_with_one_that_is_confirmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    from kiro_crew.apps.backend_runtime import supervision
    from kiro_crew.testing.wait import wait_until

    record = tracking.AppProcess(app_name=APP, port=4321, proc=_SlowExit(exits=False))  # type: ignore[arg-type]
    held = tracking.AppProcess(app_name=APP, port=4321, stopping=True)
    monkeypatch.setitem(tracking._processes, APP, held)  # a stop holds the slot
    sleeps: list[int] = []

    def tick(_secs: float) -> None:
        sleeps.append(1)

    class _Ticking:
        """The module's ``time``, with a ``sleep`` that only counts (no global patch)."""

        sleep = staticmethod(tick)

        def __getattr__(self, name: str) -> Any:
            return getattr(time, name)

    monkeypatch.setattr(supervision, "time", _Ticking())
    watch = threading.Thread(target=supervision._watch_backend_health, args=(record, "/health"))
    watch.start()
    wait_until(lambda: len(sleeps) >= 3)  # swept more than once with the placeholder in place
    assert watch.is_alive()  # the record is not the tracked one, but a stop is deciding

    tracking._processes.pop(APP, None)  # the exit is confirmed: nothing left to watch
    _joined(watch)
    assert not watch.is_alive()


def _pidfile_rows() -> dict[str, Any]:
    from kiro_crew.apps.backend_runtime import pidfile

    return pidfile._read_pidfile()


def _run_the_stop(race: SimpleNamespace) -> None:
    import threading

    from kiro_crew.testing.wait import wait_until

    stopper = threading.Thread(target=race.stop)
    stopper.start()
    wait_until(race.proc.waiting.is_set)
    assert APP in _pidfile_rows()  # the row stays while the exit is awaited
    race.proc.release.set()
    _joined(stopper)


def test_a_refused_stop_keeps_the_pidfile_row_the_stale_sweep_needs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kiro_crew.apps.backend_runtime import pidfile

    race = _stop_race(tmp_path, monkeypatch, serving_after=True)
    pidfile._record_app_pid(APP, race.proc.pid, 4321)
    assert APP in _pidfile_rows()

    _run_the_stop(race)

    assert race.results["stop"] is False  # refused: the survivor is tracked again
    assert tracking._processes[APP] is race.old
    assert APP in _pidfile_rows()  # a gateway crash now still lets the sweep find it


def test_a_confirmed_stop_removes_the_pidfile_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kiro_crew.apps.backend_runtime import pidfile

    race = _stop_race(tmp_path, monkeypatch)
    pidfile._record_app_pid(APP, race.proc.pid, 4321)

    _run_the_stop(race)

    assert race.results["stop"] is True
    assert APP not in _pidfile_rows()


@pytest.mark.parametrize("survives", [True, False], ids=["refused-stop", "confirmed-stop"])
def test_an_enable_that_meets_a_stop_waits_for_its_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, survives: bool
) -> None:
    """A refused stop leaves the old backend: the enable is told REFUSED, not NOT_NEEDED."""
    import threading

    from kiro_crew.apps.host_exec_grants import StopResult, stop_backend_that_predates_marker
    from kiro_crew.testing.wait import wait_until

    race = _stop_race(tmp_path, monkeypatch, serving_after=survives)
    race.old.started_without_marker = True
    monkeypatch.setenv("KIROCREW_BOUND_PORT", "8123")
    monkeypatch.delenv("KIROCREW_BOUND_HOST", raising=False)
    stopper = threading.Thread(target=race.stop)
    enabler = threading.Thread(
        target=lambda: race.results.__setitem__("enable", stop_backend_that_predates_marker(APP))
    )
    stopper.start()
    wait_until(race.proc.waiting.is_set)  # the other stop holds the slot
    enabler.start()
    wait_until(race.parked.is_set)  # the enable's check found the placeholder and waits

    race.proc.release.set()
    _joined(stopper)
    _joined(enabler)

    expected = StopResult.REFUSED if survives else StopResult.NOT_NEEDED
    assert race.results["enable"] is expected
    assert race.events == []  # the check itself starts nothing


def _shutdown_flag(monkeypatch: pytest.MonkeyPatch, begun: bool) -> list[bool]:
    """The gateway's shutdown signal, as a one-element list the test flips."""
    flag = [begun]
    monkeypatch.setattr("kiro_crew.shutdown_event", SimpleNamespace(is_set=lambda: flag[0]))
    return flag


def test_a_restart_does_not_spawn_once_the_gateway_is_shutting_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shutdown sweep skips the STOPPING slot: a replacement would outlive the gateway."""
    from kiro_crew.apps.host_exec_grants import restart_backend_that_predates_marker

    calls = _restart_setup(tmp_path, monkeypatch, _flagged())
    _shutdown_flag(monkeypatch, True)

    assert restart_backend_that_predates_marker(APP) is None

    assert [kind for kind, _ in calls] == ["stop"]  # the old backend stopped, nothing started


def test_a_replacement_published_as_shutdown_begins_is_stopped_exactly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kiro_crew.apps.host_exec_grants import restart_backend_that_predates_marker

    calls = _restart_setup(tmp_path, monkeypatch, _flagged())
    flag = _shutdown_flag(monkeypatch, False)
    replacement = _second()

    def spawn(name: str, **_kw: Any) -> tracking.AppProcess:
        calls.append(("start", None))
        flag[0] = True  # the gateway began shutting down during the spawn
        return replacement

    monkeypatch.setattr(backend_mod, "_start_app_backend", spawn)

    assert restart_backend_that_predates_marker(APP) is None

    assert [kind for kind, _ in calls] == ["stop", "start", "stop"]
    assert calls[2][1] is replacement  # the exact replacement, not whatever holds the slot


def test_a_start_that_waited_for_a_refused_stop_spawns_nothing_beside_the_survivor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The root exited but a worker still serves: the stop is refused, nothing starts over it."""
    import threading

    from kiro_crew.testing.wait import wait_until

    race = _stop_race(tmp_path, monkeypatch, serving_after=True, root_exits=True)
    stopper, starter = threading.Thread(target=race.stop), threading.Thread(target=race.start)
    stopper.start()
    wait_until(race.proc.waiting.is_set)
    starter.start()
    wait_until(race.parked.is_set)

    race.proc.release.set()
    _joined(stopper)
    _joined(starter)

    assert race.results["stop"] is False
    assert race.events == []  # no second backend beside the worker that is still serving
    assert race.results["start"] is race.old  # the restored record, still tracked
    assert race.old.stop_refused
    assert tracking._processes[APP] is race.old


def test_a_public_start_is_cancelled_by_a_stop_that_came_after_it_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A start that waited behind a stop or restart never undoes a newer stop."""
    race = _stop_race(tmp_path, monkeypatch)
    monkeypatch.delitem(tracking._processes, APP)  # nothing tracked: a start would spawn
    with tracking._lock:
        asked = tracking._advance_lifecycle_locked(APP, tracking._LIFECYCLE_START)
        tracking._advance_lifecycle_locked(APP, tracking._LIFECYCLE_STOP)  # a disable after it

    tracking._public_start_generation.set(asked)
    assert backend_mod._start_app_backend(APP) is None

    assert race.events == []  # the stale start spawned nothing
    assert APP not in tracking._processes


def test_a_marker_restart_that_fails_to_start_scrubs_the_retired_http_mcp_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kiro_crew.apps.backend_runtime import registration
    from kiro_crew.apps.host_exec_grants import restart_backend_that_predates_marker

    calls = _restart_setup(tmp_path, monkeypatch, _flagged())
    monkeypatch.setattr(
        registration,
        "_gate_mcp_registration",
        lambda name, port, *, healthy: calls.append(("scrub", (name, port, healthy))) or True,
    )
    _shutdown_flag(monkeypatch, False)

    assert restart_backend_that_predates_marker(APP) is None  # the replacement did not come up

    assert [kind for kind, _ in calls] == ["stop", "scrub", "start"]  # before any successor
    assert calls[1][1] == (APP, 4321, False)  # the HTTP url goes; stdio tools are kept by it


def test_a_refused_marker_stop_leaves_the_mcp_registration_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kiro_crew.apps.backend_runtime import registration
    from kiro_crew.apps.host_exec_grants import restart_backend_that_predates_marker

    calls = _restart_setup(tmp_path, monkeypatch, _flagged(), stops=False)
    monkeypatch.setattr(
        registration, "_gate_mcp_registration", lambda *a, **k: calls.append(("scrub", a))
    )

    assert restart_backend_that_predates_marker(APP) is None

    assert [kind for kind, _ in calls] == ["stop"]  # the backend is still there and registered


def test_a_stopping_placeholder_is_listed_as_stopping_not_running() -> None:
    held = tracking.AppProcess(app_name=APP, port=4321, stopping=True)
    live = tracking.AppProcess(app_name=APP, port=4321, proc=_SlowExit(exits=False))  # type: ignore[arg-type]

    assert held.to_dict()["running"] is False and held.to_dict()["stopping"] is True
    assert held.to_dict()["pid"] == 0
    assert live.to_dict()["running"] is True and live.to_dict()["stopping"] is False
