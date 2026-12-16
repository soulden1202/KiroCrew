"""A spec hook's own agent's ``task`` profile replaces the surface for a sealed ``user``
spec's hook and only narrows any other; a hook no agent owns follows the surface."""

from __future__ import annotations

import dataclasses
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from governance_chokepoints_helpers import _isolate  # noqa: F401 (autouse)
from governance_chokepoints_helpers import _install

import kiro_crew.hook_event_governance as heg_mod
import kiro_crew.hooks as hooks_mod
import kiro_crew.sandbox_wrap as sandbox_wrap_mod
from conftest import requires_symlinks
from kiro_crew import platform_compat, sandbox
from kiro_crew.acp import kas_target_hooks as kth
from kiro_crew.acp import kas_wire
from kiro_crew.acp.kas_target_hooks import declared_hooks
from kiro_crew.agent_discovery_parts import dir_revision
from kiro_crew.agent_sdk.spec_hooks import _convert, _user_dir_origin, crew_fired_spec_hooks
from kiro_crew.agent_sdk.turn_pre_tool_block import _joined
from kiro_crew.config import paths
from kiro_crew.hooks import (
    HOOK_EVENT_PRE_TOOL_USE,
    HOOK_EVENT_USER_PROMPT_SUBMIT,
    ScriptHook,
    ScriptHookResult,
    ScriptHookStore,
    run_script_hook,
)
from kiro_crew.platform import governance_profiles as gp
from kiro_crew.session import HEARTBEAT_KEY

_real_user_specs_sealed = getattr(heg_mod, "user_specs_sealed", None)
_real_wrap_argv = sandbox_wrap_mod.wrap_argv
_real_configured_sandbox = getattr(heg_mod, "_configured_sandbox", None)
_real_hook_origin = getattr(heg_mod, "hook_origin", None)

_AGENT = "guarded"
_CRON_KEY = "cron:job"

#: What a task profile names to refuse a hook its surface lets run, per check.
_NARROWING = {"capability": {"enabled": False}} | {
    row: {"enabled": True, "scopes": {row: {"mode": "allow", "allow": [item]}}}
    for row, item in (("events", "Stop"), ("hooks", "other/PreToolUse/1"), ("commands", "x"))
}


@pytest.fixture(autouse=True)
def _quiet(_floor_monkeypatch: pytest.MonkeyPatch) -> None:
    _floor_monkeypatch.setattr("kiro_crew.edition.EDITION", "oss")
    _install(None)
    # A CI runner may have no namespace sandbox; the spawn path is still the
    # sandboxed one (``sandboxed_spawn_argv_async``), only its wrapping is a pass-through.
    _floor_monkeypatch.setattr("kiro_crew.sandbox.wrap_argv", lambda argv, **k: (list(argv), None))
    _floor_monkeypatch.setattr("kiro_crew.sandbox.cgroup_scope_argv", lambda argv: list(argv))
    _floor_monkeypatch.setattr(hooks_mod, "get_global_hook_store", lambda: None)
    # The widening tests judge a host whose sandbox seals the kiro agents tree; the
    # unsealed host has tests of its own below.
    _floor_monkeypatch.setattr(heg_mod, "user_specs_sealed", lambda: True, raising=False)
    _floor_monkeypatch.setattr(heg_mod, "hook_origin", lambda h: h.spec_origin, raising=False)


def _profile(name: str, bind_type: str, bind_id: str, script_hooks: dict, row: str = "") -> None:
    assert gp._PROFILES_DIR is not None
    caps = {row or "script_hooks": script_hooks}
    doc = {"name": name, "bind": {"type": bind_type, "id": bind_id}, "capabilities": caps}
    (gp._PROFILES_DIR / f"{name}.json").write_text(json.dumps(doc), encoding="utf-8")
    gp.reset_store()


def _surface(script_hooks: dict, surface: str = "cron") -> None:
    _profile(surface, "surface", surface, script_hooks)


def _task(script_hooks: dict, agent: str = _AGENT) -> None:
    _profile(f"task-{agent}", "task", agent, script_hooks)


def _spec_hook(
    agent: str = _AGENT, command: str = "exit 0", origin: str = "user", event: str = "preToolUse"
) -> ScriptHook:
    (hook,) = _convert(agent, {"hooks": {event: [{"command": command}]}})[0]
    return dataclasses.replace(hook, spec_origin=origin)


async def _runs(hook: ScriptHook, key: str = _CRON_KEY) -> bool:
    result = await run_script_hook(hook, "", {"session_key": key})
    assert result.refused or result.exit_code == 0, result
    return not result.refused


@pytest.mark.asyncio
@pytest.mark.parametrize("twin", ["agent", "file"])
async def test_a_copy_folded_into_a_hook_can_still_refuse_it(monkeypatch, twin: str) -> None:
    _surface({"enabled": twin == "agent"})
    _task({"enabled": True})
    _task({"enabled": False}, agent="other")
    copy = _spec_hook(agent="other", origin="user" if twin == "agent" else "user_file")
    (kept,), rows = _joined([_spec_hook()], [copy]), _rows(monkeypatch)
    assert await _runs(_spec_hook()) and not await _runs(kept)
    denied = {r["tool_name"] for r in rows if r["outcome"] == "denied"}
    assert denied == {f"run_script_hook:{copy.name}"}
    allow = {"mode": "allow", "allow": [heg_mod.hook_policy_name(kept)]}
    _surface({"enabled": True, "scopes": {"hooks": allow}})
    _task_without_the_row(), _task_without_the_row("other")  # the surface alone decides
    assert await _runs(kept)


def test_a_spec_hook_belongs_to_its_agent_and_nothing_else_does() -> None:
    assert heg_mod.hook_agent(_spec_hook()) == _AGENT
    assert heg_mod.hook_agent(_spec_hook(origin="project")) == _AGENT
    assert heg_mod.hook_agent(_spec_hook(agent="ns:agent")) == "ns:agent"
    spoofed = ScriptHook(id=f"spec:{_AGENT}:PreToolUse:0", name="x", command="exit 0")
    assert heg_mod.hook_agent(spoofed) == ""
    for kind in ("user", "project"):
        assert (
            heg_mod.hook_agent(_spec_hook(agent=f"{kind}file:guard", origin=f"{kind}_file")) == ""
        )


@pytest.mark.asyncio
async def test_a_user_spec_hook_runs_and_a_project_spec_hook_of_the_same_agent_does_not() -> None:
    _surface({"enabled": False})
    _task({"enabled": True})
    user, project = _spec_hook(origin="user"), _spec_hook(origin="project")
    assert (user.id, project.id) == (f"spec:{_AGENT}:PreToolUse:0",) * 2
    assert await _runs(user)
    assert not await _runs(project)


@pytest.mark.asyncio
async def test_the_agents_profile_lets_its_hook_run_where_no_profile_resolves_deny_all() -> None:
    _task({"enabled": True})
    assert await _runs(_spec_hook(), key=HEARTBEAT_KEY)
    assert not await _runs(_spec_hook(agent="other"), key=HEARTBEAT_KEY)
    assert not await _runs(_spec_hook(origin="project"), key=HEARTBEAT_KEY)


def _task_without_the_row(agent: str = _AGENT) -> None:
    _profile(f"task-{agent}", "task", agent, {"enabled": False}, row="spawn")


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["user", "project"])
@pytest.mark.parametrize("surface_on", [True, False, None], ids=["on", "off", "deny-all"])
async def test_an_agents_profile_that_omits_the_row_leaves_the_surface_deciding(
    surface_on: "bool | None", origin: str
) -> None:
    if surface_on is not None:
        _surface({"enabled": surface_on})
    _task_without_the_row()
    key = _CRON_KEY if surface_on is not None else HEARTBEAT_KEY
    assert await _runs(_spec_hook(origin=origin), key=key) is bool(surface_on)


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["user", "project"])
@pytest.mark.parametrize("check", sorted(_NARROWING))
async def test_an_agents_profile_that_omits_the_row_keeps_the_surfaces_lists(
    check: str, origin: str
) -> None:
    _task_without_the_row()
    _surface({"enabled": True})
    assert await _runs(_spec_hook(origin=origin))
    _surface(_NARROWING[check])
    assert not await _runs(_spec_hook(origin=origin))


@pytest.mark.parametrize("origin", ["user", "project"])
@pytest.mark.parametrize("check", ["hooks", "commands"])
def test_an_agents_profile_that_omits_the_row_keeps_the_surfaces_lists_unaudited(
    check: str, origin: str
) -> None:
    _task_without_the_row()
    hook = _spec_hook(origin=origin)
    _surface({"enabled": True})
    assert heg_mod.hook_refusal_without_audit(_CRON_KEY, hook, _AGENT) is None
    _surface(_NARROWING[check])
    assert heg_mod.hook_refusal_without_audit(_CRON_KEY, hook, _AGENT)


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["user", "project"])
@pytest.mark.parametrize("ceiling", ["policy", "lts"])
async def test_a_policy_or_an_lts_build_outranks_the_agents_profile(
    _floor_monkeypatch: pytest.MonkeyPatch, ceiling: str, origin: str
) -> None:
    if ceiling == "lts":
        _floor_monkeypatch.setattr("kiro_crew.edition.EDITION", "lts")
    else:
        off = {"script_hooks": {"enabled": False}}
        _install({"version": 1, "boot": {"fail_closed": True}, "capabilities": off})
    _surface({"enabled": True})
    _task({"enabled": True})
    assert not await _runs(_spec_hook(origin=origin))


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["run", "kas"])
@pytest.mark.parametrize("origin", ["user", "project"])
@pytest.mark.parametrize("check", sorted(_NARROWING))
async def test_the_agents_profile_refuses_a_hook_its_surface_lets_run(
    monkeypatch, check: str, origin: str, path: str
) -> None:
    _surface({"enabled": True})
    hook = _spec_hook(origin=origin)
    assert await _ran(path, monkeypatch, None, hook)
    _task(_NARROWING[check])
    assert not await _ran(path, monkeypatch, None, hook)


@pytest.mark.asyncio
@pytest.mark.parametrize("surface_on", [True, False])
async def test_with_no_profile_for_the_agent_the_surface_decides(surface_on: bool) -> None:
    _surface({"enabled": surface_on})
    _task({"enabled": not surface_on}, agent="someone-else")
    assert await _runs(_spec_hook()) is surface_on


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["", "user_file", "project_file"])
async def test_a_hook_no_agent_owns_is_judged_by_the_surface(monkeypatch, origin: str) -> None:
    _surface({"enabled": False})
    _task({"enabled": True})
    _task({"enabled": True}, agent="kirocrew")
    assert not await _runs(dataclasses.replace(_spec_hook(), spec_origin=origin))
    stored = ScriptHook("abc", "page", HOOK_EVENT_PRE_TOOL_USE, command="true", spec_origin=origin)
    assert not await _kas_executes(monkeypatch, stored)


def _rows(monkeypatch: pytest.MonkeyPatch) -> "list[dict]":
    rows: list[dict] = []
    sink = SimpleNamespace(log_governance_decision=lambda **k: rows.append(k))
    monkeypatch.setattr("kiro_crew.sel.sel", lambda: sink)
    monkeypatch.setattr(hooks_mod, "sel", lambda: sink)
    return rows


@pytest.mark.asyncio
@pytest.mark.parametrize("check", ["hooks", "commands"])
@pytest.mark.parametrize("decider", ["task", "surface"])
async def test_a_refusal_row_names_the_agent(monkeypatch, decider: str, check: str) -> None:
    rows = _rows(monkeypatch)
    _surface(_NARROWING[check] if decider == "surface" else {"enabled": True})
    _task(_NARROWING[check]) if decider == "task" else _task_without_the_row()
    assert not await _runs(_spec_hook())
    assert rows and {row["agent"] for row in rows} == {_AGENT}


async def _skills_load(tmp_path, origin: str = "user") -> bool:
    event, hook_id = HOOK_EVENT_USER_PROMPT_SUBMIT, f"spec:{_AGENT}:UserPromptSubmit:0"
    hook = ScriptHook(hook_id, "loader", event, skills=["plain"], spec_origin=origin)
    results = await ScriptHookStore(tmp_path).fire(
        event, "hi", session_key=_CRON_KEY, extra_hooks=[hook]
    )
    return [r.stdout for r in results] == ["Load skills: $plain"]


@pytest.mark.asyncio
async def test_a_skills_only_allow_row_names_the_agent(tmp_path, monkeypatch) -> None:
    rows = _rows(monkeypatch)
    _surface({"enabled": True})
    assert await _skills_load(tmp_path)
    skills = [r for r in rows if str(r.get("tool_name", "")).startswith("skills_only_hook:")]
    allowed = [r for r in skills if r.get("outcome") == "allowed"]
    assert allowed and {row["agent"] for row in allowed} == {_AGENT}


@pytest.mark.asyncio
@pytest.mark.parametrize("check", ["capability", "events", "hooks"])
async def test_a_skills_only_hook_is_narrowed_by_its_agents_profile(tmp_path, check: str) -> None:
    _surface({"enabled": True})
    assert await _skills_load(tmp_path)
    _task(_NARROWING[check])
    assert not await _skills_load(tmp_path)


async def _kas_executes(monkeypatch: pytest.MonkeyPatch, hook: ScriptHook) -> bool:
    ran: list[str] = []

    async def fake_run(hook, context="", hook_event=None, **_kw):
        ran.append(hook.command)
        return ScriptHookResult(hook_id=hook.id, hook_name=hook.name, event=hook.event, exit_code=0)

    monkeypatch.setattr(kas_wire, "_resolve_listed_hook", lambda *a: hook)
    monkeypatch.setattr(kas_wire, "_audit_execute", lambda *a, **k: None)
    monkeypatch.setattr(kas_wire, "_record_run", lambda *a: None)
    monkeypatch.setattr(hooks_mod, "run_script_hook", fake_run)
    try:
        await kas_wire.hooks_execute(
            {"hookId": "crew:script:x", "userPrompt": "{}"},
            session_key=_CRON_KEY,
            agent="kirocrew",
            listed=kas_wire.ListedHookStore(),
        )
    except kas_wire.HookExecuteRefused:
        assert ran == []
        return False
    assert ran == [hook.command]
    return True


@pytest.mark.asyncio
async def test_a_heartbeat_agents_profile_does_not_turn_on_its_hook_file_guards(
    monkeypatch,
) -> None:
    # The heartbeat gate fires only hook files, which belong to no agent, so a task
    # profile on the heartbeat agent decides neither the pre-check nor their spawn.
    from test_heartbeat_turn_spec_gate import _AGENT as HEARTBEAT_AGENT
    from test_heartbeat_turn_spec_gate import _guard_hook, _run_task, _Session

    import kiro_crew.sel as sel_mod
    from kiro_crew.agent_sdk import spec_hooks
    from kiro_crew.agent_sdk.backends import ACP_BACKEND_KAS

    asked: list[str] = []
    file_guard = dataclasses.replace(
        _guard_hook(), id="spec:userfile:guard:PreToolUse:0", spec_origin="user_file"
    )

    async def one_guard(provider, agent, **_kw):
        asked.append(agent)
        return spec_hooks.TurnSpecHooks([file_guard], "/w", False, True)

    monkeypatch.setattr(sel_mod, "sel", MagicMock)
    monkeypatch.setattr(hooks_mod, "sel", MagicMock)
    monkeypatch.setattr(spec_hooks, "turn_spec_hooks", one_guard)
    _task({"enabled": True}, agent=HEARTBEAT_AGENT)
    session = _Session(ACP_BACKEND_KAS)
    await _run_task(session)
    assert asked == []
    assert (session.rejected, session.approved) == ([], ["rq1"])


@pytest.mark.parametrize("target_events", [None, ["Stop"]])
def test_a_parents_entry_covers_a_target_only_where_the_targets_profile_allows_its_event(
    target_events: "list[str] | None",
) -> None:
    _surface({"enabled": True}, surface="subagent")
    _task({"enabled": True}, agent="lead")
    scopes = {} if target_events is None else {"events": {"mode": "allow", "allow": target_events}}
    _task({"enabled": True, "scopes": scopes})
    spec = {"hooks": {"preToolUse": [{"command": "true"}]}}
    lead = declared_hooks("lead", spec, origin="user", session_key="subagent:run")
    target = declared_hooks(_AGENT, spec, origin="user", session_key="subagent:run")
    assert kth.hooks_left_out(target, lead[0]) == (
        kth.RUN if target_events is None else kth.NOT_FIRED
    )


def _reload_after_the_pick(monkeypatch: pytest.MonkeyPatch, replacement) -> None:
    """Swap the live store's snapshot for one written by *replacement*, right after
    ``heg_mod.deciding_agents`` picks, as a reload landing between pick and ask would."""
    pick = heg_mod.deciding_agents

    def pick_then_reload(agent: str, spec_origin: str = "") -> "tuple[str, ...]":
        picked = pick(agent, spec_origin)
        _swap_live_snapshot(replacement)
        return picked

    monkeypatch.setattr(heg_mod, "deciding_agents", pick_then_reload)


@pytest.mark.parametrize("check", ["events", "commands"])
def test_a_hook_is_picked_and_judged_by_one_profile_snapshot(
    monkeypatch: pytest.MonkeyPatch, check: str
) -> None:
    _surface({"enabled": False})
    _task(_NARROWING[check])
    hook = _spec_hook()
    gp._store().resolved()
    _reload_after_the_pick(monkeypatch, _task_without_the_row)
    if check == "events":
        assert heg_mod.event_refusal(_CRON_KEY, hook.event, _AGENT, "user")
    else:
        assert heg_mod.hook_refusal(_CRON_KEY, hook, None, _AGENT)


def _swap_live_snapshot(replacement) -> None:
    """Publish *replacement*'s profiles into the live store, as a reload would."""
    live = gp._store()
    replacement()
    fresh = gp.ProfileStore()
    assert fresh.resolved()
    live._snap = fresh.snapshot()
    gp._STORE = live


#: A profile that refuses the hook by name only, and one that refuses its event only.
_NAME_REFUSED = _NARROWING["hooks"]
_EVENT_REFUSED = _NARROWING["events"]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["run", "skills-only", "kas"])
async def test_a_reload_between_the_event_and_name_checks_does_not_let_a_hook_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path, path: str
) -> None:
    _surface({"enabled": True})
    _task(_NAME_REFUSED)
    gp._store().resolved()
    check_event = heg_mod.event_refusal

    def event_then_reload(*args, **kwargs):
        refusal = check_event(*args, **kwargs)
        _swap_live_snapshot(lambda: _task(_EVENT_REFUSED))
        return refusal

    monkeypatch.setattr(heg_mod, "event_refusal", event_then_reload)
    assert not await _ran(path, monkeypatch, tmp_path)


def test_a_store_unloaded_at_a_decisions_first_check_stays_unloaded_for_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    denied = hooks_mod._script_hooks_capability_denied
    _surface({"enabled": True})
    _task({"enabled": True})
    assert denied(_CRON_KEY, _AGENT, "user") is None
    loaded = gp.ProfileStore.resolved
    unloaded_once = [True]

    def resolved(self) -> bool:
        if unloaded_once:
            return not unloaded_once.pop()
        return loaded(self)

    monkeypatch.setattr(gp.ProfileStore, "resolved", resolved)
    decision = heg_mod.HookDecision()
    assert decision.ask(denied, _CRON_KEY, _AGENT, "user")
    assert decision.ask(denied, _CRON_KEY, _AGENT, "user")
    assert denied(_CRON_KEY, _AGENT, "user") is None


@pytest.mark.parametrize("name", ["Linked.JSON", "Linked.Md", "linked.json"])
def test_a_spec_linked_in_under_any_case_keeps_its_hooks_from_widening(
    tmp_path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    agents = tmp_path / "agents"
    agents.mkdir()
    monkeypatch.setattr(paths, "kiro_agents_dir", lambda: agents)
    (agents / "Plain.JSON").write_text("{}")
    assert _user_dir_origin(agents) == "user"
    # A stubbed link status, so the test needs no host privilege to make a symlink.
    (agents / name).write_text("{}")
    is_symlink = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda p: p.name == name or is_symlink(p))
    _task({"enabled": True})
    assert heg_mod.deciding_agents(_AGENT, "user") == (_AGENT,)
    origin = _user_dir_origin(agents)
    assert origin == "project"
    assert heg_mod.deciding_agents(_AGENT, origin) == ("", _AGENT)


def _unsealed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("kiro_crew.hook_event_governance.user_specs_sealed", lambda: False)


async def _ran(path: str, monkeypatch, tmp_path=None, hook: "ScriptHook | None" = None) -> bool:
    hook = hook or _spec_hook()
    if path == "run":
        return await _runs(hook)
    if path == "skills-only":
        return await _skills_load(tmp_path, hook.spec_origin)
    if path == "kas":
        return await _kas_executes(monkeypatch, hook)
    return bool(kth._policy_permitted(hook, "subagent:run"))


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["run", "skills-only", "kas", "projection"])
async def test_a_user_spec_an_agent_could_write_cannot_widen_its_hooks(
    tmp_path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    _surface({"enabled": False}, surface="subagent" if path == "projection" else "cron")
    _task({"enabled": True})
    assert heg_mod.deciding_agents(_AGENT, "user") == (_AGENT,)
    _unsealed(monkeypatch)
    assert heg_mod.deciding_agents(_AGENT, "user") == ("", _AGENT)
    assert not await _ran(path, monkeypatch, tmp_path)


@pytest.mark.asyncio
async def test_an_unsealed_host_still_lets_both_profiles_run_a_user_spec_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _surface({"enabled": True})
    _task({"enabled": True})
    assert await _runs(_spec_hook(origin="project"))
    _unsealed(monkeypatch)
    assert await _runs(_spec_hook())
    _task({"enabled": False})
    assert not await _runs(_spec_hook())


@pytest.mark.parametrize(
    ("windows", "mode", "backend", "sealed"),
    [
        (False, "standard", "namespace", True),
        (False, "strict", "sandbox-exec", True),
        (True, "standard", "namespace", False),
        (False, "off", "namespace", False),
        (False, "standard", "none", False),
    ],
)
def test_only_kiro_crews_own_sandbox_seals_user_specs(
    monkeypatch: pytest.MonkeyPatch, windows: bool, mode: str, backend: str, sealed: bool
) -> None:
    _agents(monkeypatch)
    monkeypatch.setattr(platform_compat, "IS_WINDOWS", windows)
    monkeypatch.setattr(heg_mod, "_configured_sandbox", lambda: mode)
    monkeypatch.setattr(sandbox, "effective_sandbox_mode", lambda m: m)
    monkeypatch.setattr(sandbox, "detect_backend", lambda m: "none" if m == "off" else backend)
    assert _real_user_specs_sealed() is sealed


def _agents(monkeypatch: pytest.MonkeyPatch) -> Path:
    agents = sandbox_wrap_mod._seal_record().parent / "agents"
    agents.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(paths, "kiro_agents_dir", lambda: agents)
    return agents


def _sealed_host(monkeypatch: pytest.MonkeyPatch) -> None:
    _agents(monkeypatch)
    monkeypatch.setattr(platform_compat, "IS_WINDOWS", False)
    monkeypatch.setattr(heg_mod, "_configured_sandbox", lambda: "standard")
    monkeypatch.setattr(sandbox, "effective_sandbox_mode", lambda m: m)
    monkeypatch.setattr(sandbox, "detect_backend", lambda m: "namespace")
    assert _real_user_specs_sealed() is True


def test_a_seal_that_cannot_be_read_does_not_widen(monkeypatch: pytest.MonkeyPatch) -> None:
    _sealed_host(monkeypatch)
    monkeypatch.setattr(sandbox, "detect_backend", lambda *_: {}["x"])
    assert _real_user_specs_sealed() is False
    _sealed_host(monkeypatch)
    monkeypatch.setattr(heg_mod, "_configured_sandbox", lambda: {}["x"])
    assert _real_user_specs_sealed() is False


@pytest.mark.parametrize("bad", [("config.json", "{"), ("config.local.json", "{")])
def test_a_setting_a_load_fell_back_on_does_not_seal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bad: "tuple[str, str]"
) -> None:
    _sealed_host(monkeypatch)
    monkeypatch.setattr(heg_mod, "_configured_sandbox", _real_configured_sandbox)
    monkeypatch.setenv("KIROCREW_HOME", str(tmp_path))
    (tmp_path / "config.json").write_text(json.dumps({"agent": {"sandbox": "standard"}}))
    assert _real_user_specs_sealed() is True
    (tmp_path / bad[0]).write_text(bad[1])
    assert _real_user_specs_sealed() is False


@pytest.mark.skipif(sys.platform == "win32", reason="Windows writes no marker")
def test_only_a_spec_saved_since_this_process_sealed_is_trusted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _sealed_host(monkeypatch)
    spec, marker = _agents(monkeypatch) / "a.json", sandbox_wrap_mod._seal_record()
    spec.write_text("{}")
    ctime = spec.lstat().st_ctime
    monkeypatch.setattr(sandbox_wrap_mod, "_seal_began", ctime)  # saved before it started
    assert _real_user_specs_sealed() is False
    monkeypatch.setattr(sandbox_wrap_mod, "_seal_began", ctime - 1)
    assert _real_user_specs_sealed() is True
    _real_wrap_argv(["true"], mode="off")
    assert _real_user_specs_sealed() is False
    monkeypatch.setattr(sandbox_wrap_mod, "_unsealed_spawn", False)  # a restart, or
    monkeypatch.setattr(sandbox_wrap_mod, "_seal_began", ctime - 1)  # another process
    assert _real_user_specs_sealed() is False
    assert marker.exists()
    marker.unlink()
    assert _real_user_specs_sealed() is False  # until a restart
    monkeypatch.setattr(sandbox_wrap_mod, "_seal_began", ctime - 1)
    assert _real_user_specs_sealed() is True


@requires_symlinks
@pytest.mark.skipif(sys.platform == "win32", reason="Windows writes no marker")
@pytest.mark.parametrize("dangling", [False, True])
def test_the_marker_is_never_written_through_a_link(tmp_path: Path, dangling: bool) -> None:
    (linked := tmp_path / "target").write_text("kept")
    (record := sandbox_wrap_mod._seal_record()).parent.mkdir(parents=True, exist_ok=True)
    record.symlink_to(tmp_path / "gone" if dangling else linked)
    sandbox_wrap_mod._note_unsealed_spawn()
    assert (linked.read_text(), (tmp_path / "gone").exists()) == ("kept", False)
    assert sandbox_wrap_mod.sealed_since() is None


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_an_unsealed_spawn_starts_and_unseals_where_no_marker_can_be_written(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, platform: str
) -> None:
    record = sandbox_wrap_mod._seal_record()
    monkeypatch.setattr(sys, "platform", platform)
    if platform == "win32":
        monkeypatch.delattr(sandbox_wrap_mod.os, "O_NOFOLLOW", raising=False)
    else:
        (tmp_path / "file").write_text("")  # its child can never be created, even by root
        monkeypatch.setattr(sandbox_wrap_mod, "_seal_record", lambda: tmp_path / "file" / "seal")
        record = sandbox_wrap_mod._seal_record()
    assert _real_wrap_argv(["true"], mode="off")[0][-1] == "true"
    assert (sandbox_wrap_mod.sealed_since(), record.exists()) == (None, False)


def test_a_hook_widens_only_from_the_revision_on_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform_compat, "IS_WINDOWS", False)  # a host that pins, then Windows
    spec = _agents(monkeypatch) / f"{_AGENT}.json"
    spec.write_text(json.dumps({"name": _AGENT, "hooks": {"preToolUse": [{"command": "true"}]}}))
    (hook,), _, _ = crew_fired_spec_hooks(_AGENT)
    assert (hook.spec_origin, _real_hook_origin(hook)) == ("user", "user")
    assert [_real_hook_origin(_spec_hook(origin=o)) for o in ("user", "project")] == ["", "project"]
    monkeypatch.setattr(dir_revision, "_AGENTS_DIR_RACY_WINDOW_NS", 0)  # the window passes
    assert _real_hook_origin(hook) == "user"
    entries, generation = hook.spec_revision
    forged = (tuple(e[:-1] + (b"other bytes",) for e in entries), generation)
    assert _real_hook_origin(dataclasses.replace(hook, spec_revision=forged)) == ""
    (hook,), _, _ = crew_fired_spec_hooks(_AGENT)  # pinned on metadata alone
    spec.write_text('{"hooks": {}}')
    assert _real_hook_origin(hook) == ""
    monkeypatch.setattr(platform_compat, "IS_WINDOWS", True)  # never widens, so never walks
    spec.write_text(json.dumps({"name": _AGENT, "hooks": {"preToolUse": [{"command": "true"}]}}))
    (hook,), _, _ = crew_fired_spec_hooks(_AGENT)
    monkeypatch.setattr("kiro_crew.agent_discovery.fresh_agents_dir_revision", pytest.fail)
    assert (hook.spec_revision, _real_hook_origin(hook)) == (None, "")


@pytest.mark.skipif(sys.platform == "win32", reason="no named pipes")
@pytest.mark.parametrize("pipe", [True, False])
def test_a_revision_never_reads_a_pipe_or_an_oversized_spec(monkeypatch, pipe: bool) -> None:
    monkeypatch.setattr(dir_revision, "_AGENTS_DIR_RACY_WINDOW_NS", 10**18)  # every entry young
    spec, odd = (agents := _agents(monkeypatch)) / f"{_AGENT}.json", agents / "odd.json"
    spec.write_text(json.dumps({"name": _AGENT, "hooks": {"preToolUse": [{"command": "true"}]}}))
    if pipe:
        os.mkfifo(odd)
    else:
        odd.write_bytes(b" " * (dir_revision._AGENTS_DIR_RACY_MAX_DIGEST_BYTES + 1))
    (hook,), _, _ = crew_fired_spec_hooks(_AGENT)
    assert hook.spec_revision is None and _real_hook_origin(hook) == ""


def test_a_refused_spawn_leaves_the_host_sealed(monkeypatch: pytest.MonkeyPatch) -> None:
    _sealed_host(monkeypatch)
    monkeypatch.setattr(sandbox, "detect_backend", lambda *_a, **_k: "none")
    monkeypatch.setattr(sandbox, "enclosing_sandbox_tier", lambda *_a, **_k: None)
    monkeypatch.setattr(sandbox, "_allow_unsandboxed_exec", lambda: False)
    with pytest.raises(sandbox_wrap_mod.SandboxUnavailableError):
        _real_wrap_argv(["true"], mode="standard")
    assert sandbox_wrap_mod.sealed_since() is not None


def test_the_projection_judges_a_user_spec_by_the_revision_it_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(platform_compat, "IS_WINDOWS", False)  # a host that pins, then Windows
    monkeypatch.setattr(heg_mod, "hook_origin", _real_hook_origin)
    (_agents(monkeypatch) / "lead.json").write_text("{}")
    _surface({"enabled": False}, "subagent")
    _task({"enabled": True}, agent="lead")
    spec = {"hooks": {"preToolUse": [{"command": "true"}]}}
    (record,), _ = declared_hooks("lead", spec, origin="user", session_key="subagent:run")
    assert record["policy_permitted"] is True
    monkeypatch.setattr(platform_compat, "IS_WINDOWS", True)  # never widens, so never walks
    monkeypatch.setattr("kiro_crew.agent_discovery.fresh_agents_dir_revision", pytest.fail)
    assert (
        declared_hooks("lead", spec, origin="user", session_key="subagent:run")[0][0][
            "policy_permitted"
        ]
        is False
    )


def test_a_reload_inside_the_projection_does_not_change_a_records_event_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stop_only = {"events": {"mode": "allow", "allow": ["Stop"]}}
    _surface({"enabled": True, "scopes": stop_only}, "subagent")
    gp._store().resolved()
    permitted = kth._policy_permitted

    def permitted_then_reload(*args, **kwargs):
        _swap_live_snapshot(lambda: _task({"enabled": True, "scopes": stop_only}, agent="lead"))
        return permitted(*args, **kwargs)

    monkeypatch.setattr(kth, "_policy_permitted", permitted_then_reload)
    spec = {"hooks": {"preToolUse": [{"command": "true"}]}}
    (record,), _ = kth.declared_hooks("lead", spec, origin="user", session_key="subagent:run")
    assert record["policy_permitted"] is True
    assert record["surface_event"] is False


@pytest.mark.asyncio
async def test_a_kas_execute_request_the_runner_refuses_is_a_refusal_not_a_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _surface({"enabled": True})
    hook = _spec_hook(command="true")
    outcomes: list[str] = []
    recorded: list[str] = []

    async def refused_run(hook, context="", hook_event=None, **_kw):
        error = "Blocked by governance policy: reloaded"
        return ScriptHookResult(
            hook.id, hook.name, hook.event, exit_code=2, refused=True, error=error
        )

    monkeypatch.setattr(kas_wire, "_resolve_listed_hook", lambda *a: hook)
    monkeypatch.setattr(kas_wire, "_audit_execute", lambda *a, **k: outcomes.append(a[3]))
    monkeypatch.setattr(kas_wire, "_record_run", lambda h: recorded.append(h.id))
    monkeypatch.setattr(hooks_mod, "run_script_hook", refused_run)
    with pytest.raises(kas_wire.HookExecuteRefused, match="reloaded"):
        await kas_wire.hooks_execute(
            {"hookId": "crew:script:x", "userPrompt": "{}"},
            session_key=_CRON_KEY,
            agent="kirocrew",
            listed=kas_wire.ListedHookStore(),
        )
    assert outcomes == ["approved", "refused"]
    assert recorded == [hook.id]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("commands", "runs"),
    [(None, True), (["exit 0"], True), (["exit *"], False), (["something else"], False)],
    ids=["no-list", "exact", "glob", "other"],
)
async def test_a_user_spec_hooks_command_is_judged_by_the_agents_profile_alone(
    commands: "list[str] | None", runs: bool
) -> None:
    _surface({"enabled": False})
    scopes = {} if commands is None else {"commands": {"mode": "allow", "allow": commands}}
    _task({"enabled": True, "scopes": scopes})
    assert await _runs(_spec_hook()) is runs


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["run", "skills-only", "kas", "projection"])
@pytest.mark.parametrize("origin", ["user", "project"])
async def test_the_agents_profile_widens_any_command_of_a_user_spec_hook_only(
    tmp_path, monkeypatch: pytest.MonkeyPatch, path: str, origin: str
) -> None:
    _surface({"enabled": False}, surface="subagent" if path == "projection" else "cron")
    _task({"enabled": True})
    hook = _spec_hook(command="echo widened", origin=origin)
    assert await _ran(path, monkeypatch, tmp_path, hook) is (origin == "user")


@pytest.mark.parametrize("task_profile", [False, True])
def test_a_parent_the_surface_refuses_covers_a_target_only_with_no_task_profile(
    task_profile: bool,
) -> None:
    stop_only = {"events": {"mode": "allow", "allow": ["Stop"]}}
    _surface({"enabled": True, "scopes": stop_only}, "subagent")
    if task_profile:
        _task({"enabled": True})
    spec = {"hooks": {"preToolUse": [{"command": "true", "matcher": "fs_write"}]}}
    lead = declared_hooks("lead", spec, origin="user", session_key="subagent:run")
    target = declared_hooks(_AGENT, spec, origin="user", session_key="subagent:run")
    assert kth.hooks_left_out(target, lead[0]) == (kth.NOT_FIRED if task_profile else kth.RUN)
    _surface({"enabled": True}, "subagent")
    lead = declared_hooks("lead", spec, origin="user", session_key="subagent:run")
    assert kth.hooks_left_out(target, lead[0]) == kth.RUN
