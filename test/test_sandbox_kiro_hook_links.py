"""A hook file that links out of the sealed hooks folder, or has a second hard link.

The folder's read-only seal covers its names, not what a link there points to, and
kiro-cli follows the link when it loads a hook, so the file a link reaches outside the
folder is sealed read-only too. A dangling link is logged: it has nothing to seal. A
second hard link's other name cannot be found, so the plan makes the hook file a copy of
its own and logs that. No session is refused.
"""

from __future__ import annotations

import contextlib
import errno
import json
import logging
import os
import socket
import stat
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from kiro_crew import (
    agent,
    platform_compat,
    sandbox,
    sandbox_seals,
    sandbox_seatbelt,
    sandbox_tiers,
    terminal_safe,
)
from kiro_crew.config import config_path
from kiro_crew.deploy.transfer_staging import KEPT_PREFIX
from kiro_crew.sandbox_plan import (
    BACKEND_NAMESPACE,
    BACKEND_SEATBELT,
    SandboxRequest,
    plan_confinement,
)
from kiro_crew.testing.wait import wait_until

_POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="POSIX paths only")
# A hard-linked hook file is copied only where the copy can be swapped in atomically.
_COPIES = pytest.mark.skipif(
    not (sys.platform.startswith("linux") and platform_compat.RENAME_EXCHANGE_AVAILABLE),
    reason="the hook copy is made on Linux with renameat2(RENAME_EXCHANGE) only",
)


@pytest.fixture
def hooks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The default hooks folder under a throwaway home, read where the sandbox reads it."""
    home = (tmp_path / "home").resolve()
    crew = home / ".kiro" / "crew"
    crew.mkdir(parents=True)
    (home / ".kiro" / "hooks").mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("KIRO_HOME", raising=False)
    monkeypatch.setattr(sandbox, "config_dir", lambda: crew)
    monkeypatch.setattr(sandbox, "kiro_agents_dir", lambda: home / ".kiro" / "agents")
    monkeypatch.setattr(agent, "_DEFAULT_KIRO_HOOKS_DIR", home / ".kiro" / "hooks")
    return home / ".kiro" / "hooks"


def _scan(hooks: Path) -> tuple[list[str], list[str]]:
    """The hooks folder's scan with the plan's own walk and rename check."""
    return sandbox._linked_kiro_hook_files(
        [str(hooks)],
        sandbox._resolution_entries,
        lambda link: sandbox._caller_can_rename(link, os.getuid()),
    )


def _linked(hooks: Path) -> list[str]:
    """The files the plan seals for the hooks folder, without the links it guards."""
    return _scan(hooks)[0]


def _namespace_plan() -> object:
    request = SandboxRequest(tier="standard", backend=BACKEND_NAMESPACE)
    return plan_confinement(request, sandbox._live_plan_host(request))


def _plans() -> tuple[object, object, str]:
    ns_request = SandboxRequest(tier="standard", backend=BACKEND_NAMESPACE)
    ns_host = sandbox._live_plan_host(ns_request)
    sb_request = SandboxRequest(tier="standard", backend=BACKEND_SEATBELT)
    profile = sandbox_seatbelt.render_seatbelt_profile(
        plan_confinement(sb_request, sandbox._live_plan_host(sb_request))
    )
    return plan_confinement(ns_request, ns_host), ns_host, profile


@_POSIX_ONLY
@pytest.mark.parametrize("name", ["gate.json", "gate.sh"])
def test_a_hook_file_linked_outside_the_folder_seals_the_file_it_reaches(
    hooks: Path, name: str
) -> None:
    target = hooks.parents[2] / "dotfiles" / name
    target.parent.mkdir()
    target.write_text("{}", encoding="utf-8")
    (hooks / name).symlink_to(target)
    plan, host, profile = _plans()
    assert str(target) in plan.readonly  # Linux seal
    # Its folder cannot be moved aside to free the sealed name for a planted file.
    assert str(target.parent) in host.project_ancestor_guards
    assert f'(deny file-write* (literal "{target}"))' in profile  # Seatbelt seal


@_POSIX_ONLY
def test_a_link_on_the_way_to_the_outside_file_is_pinned(hooks: Path) -> None:
    home = hooks.parents[1]
    real = home / "dotfiles" / "gate.json"
    real.parent.mkdir()
    real.write_text("{}", encoding="utf-8")
    (home / "dl").symlink_to(real.parent)
    (hooks / "gate.json").symlink_to(home / "dl" / "gate.json")
    plan, host, profile = _plans()
    assert str(real) in plan.readonly
    assert str(home / "dl" / "gate.json") in plan.readonly
    assert str(home / "dl") in host.project_ancestor_guards  # cannot be re-pointed
    assert f'(deny file-write* (literal "{home / "dl"}"))' in profile


@_POSIX_ONLY
def test_a_hook_linked_to_dev_null_seals_nothing(hooks: Path) -> None:
    """A device target stays writable: sealing /dev/null would break every sandboxed process."""
    (hooks / "gate.json").symlink_to("/dev/null")
    plan, host, profile = _plans()
    assert "/dev/null" not in plan.readonly
    assert "/dev" not in host.project_ancestor_guards
    assert '"/dev/null"' not in profile
    assert '"/dev"' not in profile


@_POSIX_ONLY
@pytest.mark.parametrize("kind", ["fifo", "socket"])
def test_a_hook_linked_to_a_non_regular_file_seals_nothing(
    hooks: Path, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = hooks.parents[2] / "elsewhere" / "gate.sh"
    target.parent.mkdir()
    listener = None
    if kind == "fifo":
        os.mkfifo(target)
    else:
        monkeypatch.chdir(target.parent)  # a short relative name fits the socket path limit
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(target.name)
    try:
        (hooks / "gate.sh").symlink_to(target)
        plan, _, profile = _plans()
        assert str(target) not in plan.readonly
        assert str(target) not in profile
        assert _linked(hooks) == []
    finally:
        if listener is not None:
            listener.close()


@_POSIX_ONLY
def test_a_relative_hook_link_seals_the_file_it_reaches(hooks: Path) -> None:
    target = hooks.parents[1] / "dotfiles" / "gate.json"
    target.parent.mkdir()
    target.write_text("{}", encoding="utf-8")
    (hooks / "gate.json").symlink_to(os.path.relpath(target, hooks))
    plan, _, profile = _plans()
    assert str(target) in plan.readonly
    assert f'(deny file-write* (literal "{target}"))' in profile


@_POSIX_ONLY
def test_every_link_in_a_chain_to_the_outside_file_is_sealed_or_pinned(hooks: Path) -> None:
    home = hooks.parents[1]
    real = home / "dotfiles" / "gate.json"
    real.parent.mkdir()
    real.write_text("{}", encoding="utf-8")
    first, middle = home / "first.json", home / "middle.json"
    middle.symlink_to(real)
    first.symlink_to(middle)
    (hooks / "gate.json").symlink_to(first)
    plan, host, profile = _plans()
    assert {str(first), str(real)} <= set(plan.readonly)
    assert {str(first), str(middle)} <= set(host.project_ancestor_guards)  # cannot be re-pointed
    for name in (first, middle, real):
        assert f'(deny file-write* (literal "{name}"))' in profile


def _hook_loop(hooks: Path) -> tuple[Path, Path]:
    home = hooks.parents[1]
    one, two = home / "one.json", home / "two.json"
    one.symlink_to(two)
    two.symlink_to(one)
    (hooks / "gate.json").symlink_to(one)
    return one, two


@_POSIX_ONLY
def test_seatbelt_denies_writing_each_name_of_a_looping_hook_link(hooks: Path) -> None:
    """The agent cannot break the loop with a hook of its own at one of its names."""
    one, two = _hook_loop(hooks)
    plan, host, profile = _plans()
    for name in (one, two):
        assert f'(deny file-write* (literal "{name}"))' in profile
        assert str(name) not in plan.readonly  # the namespace launcher cannot open a loop
        assert str(name) in host.project_ancestor_guards  # so it pins the link itself


@_POSIX_ONLY
def test_a_looping_hook_link_warns_and_the_spawn_goes_ahead(
    hooks: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The launcher seals no looping name, so the loop is logged; its links are pinned."""
    _hook_loop(hooks)
    with caplog.at_level(logging.WARNING):
        assert _linked(hooks) == []
        _namespace_plan()
    assert any("loops" in r.getMessage() for r in caplog.records)
    sandbox._materialize_kiro_hooks_dirs()


@_POSIX_ONLY
def test_a_loop_through_the_hook_link_itself_denies_its_outside_name(
    hooks: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """``ln -s`` both ways: the loop resolves back into the folder, and is still caught."""
    outside = hooks.parents[1] / "dotfiles" / "gate.json"
    outside.parent.mkdir()
    (hooks / "gate.json").symlink_to(outside)
    outside.symlink_to(hooks / "gate.json")
    with caplog.at_level(logging.WARNING):
        plan, host, profile = _plans()
    assert f'(deny file-write* (literal "{outside}"))' in profile
    assert str(outside) not in plan.readonly
    assert str(outside) in host.project_ancestor_guards  # Linux: pinned, not sealed
    assert any("loops" in r.getMessage() for r in caplog.records)


@_POSIX_ONLY
def test_a_folder_link_loop_on_the_way_denies_the_folder_link(hooks: Path) -> None:
    loop = hooks.parents[1] / "d"
    loop.symlink_to(loop)
    (hooks / "gate.json").symlink_to(loop / "gate.json")
    plan, host, profile = _plans()
    assert f'(deny file-write* (literal "{loop}"))' in profile
    assert str(loop) not in plan.readonly
    assert str(loop) in host.project_ancestor_guards  # Linux: pinned, not sealed


@_POSIX_ONLY
def test_a_link_on_the_way_to_dev_null_is_denied_and_dev_null_stays_writable(
    hooks: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A hook turned off through a dotfiles link: the link is the agent's way in."""
    middle = hooks.parents[1] / "dotfiles" / "gate.json"
    middle.parent.mkdir()
    middle.symlink_to("/dev/null")
    (hooks / "gate.json").symlink_to(middle)
    with caplog.at_level(logging.WARNING):
        plan, host, profile = _plans()
    assert f'(deny file-write* (literal "{middle}"))' in profile
    assert "/dev/null" not in plan.readonly
    assert '"/dev/null"' not in profile
    # Linux pins the link itself, so binding it never seals /dev/null.
    assert str(middle) in host.project_ancestor_guards
    assert str(middle) not in plan.readonly
    assert any("not a file" in r.getMessage() for r in caplog.records)


@_POSIX_ONLY
def test_a_link_out_and_back_into_the_folder_is_pinned(hooks: Path) -> None:
    home = hooks.parents[1]
    (hooks / "real.json").write_text("{}", encoding="utf-8")
    alias = home / "alias"
    alias.symlink_to(hooks)
    (hooks / "gate.json").symlink_to(alias / "real.json")
    plan, host, profile = _plans()
    assert str(alias) in host.project_ancestor_guards  # cannot be re-pointed
    assert f'(deny file-write* (literal "{alias}"))' in profile


@_POSIX_ONLY
def test_every_link_of_a_relative_hook_chain_is_pinned(hooks: Path) -> None:
    """The ``ln -sr`` and stow form: link text that climbs with ``..`` out of the folder."""
    home = hooks.parents[1]
    real = home / "dotfiles" / "gate.json"
    real.parent.mkdir()
    real.write_text("{}", encoding="utf-8")
    first, middle = home / "first.json", home / "middle.json"
    middle.symlink_to(real)
    first.symlink_to(middle)
    (hooks / "gate.json").symlink_to(os.path.join(os.pardir, os.pardir, "first.json"))
    plan, host, profile = _plans()
    assert str(real) in plan.readonly
    assert {str(first), str(middle)} <= set(host.project_ancestor_guards)  # Linux pins
    for name in (first, middle):
        assert f'(deny file-write* (literal "{name}"))' in profile


def _chain_links(hooks: Path) -> list[str]:
    """The links outside the hooks folder that the plan guards on its hooks' chains."""
    return _scan(hooks)[1]


@_POSIX_ONLY
@pytest.mark.skipif(sys.platform != "win32" and os.geteuid() == 0, reason="root writes anywhere")
def test_a_link_in_a_read_only_folder_its_owner_can_reopen_is_guarded(hooks: Path) -> None:
    """The owner can chmod the folder writable again and replace the link, so it is guarded."""
    dotfiles = hooks.parents[1] / "dotfiles"
    dotfiles.mkdir()
    (hooks / "real.txt").write_text("{}", encoding="utf-8")  # not a name the scan reads
    relay = dotfiles / "relay"
    relay.symlink_to(hooks / "real.txt")
    (hooks / "gate.sh").symlink_to(relay)
    dotfiles.chmod(0o555)
    try:
        assert str(relay) in _chain_links(hooks)
        _, host, profile = _plans()
        assert str(relay) in host.project_ancestor_guards  # Linux: pinned as a link
        assert f'(deny file-write* (literal "{relay}"))' in profile
    finally:
        dotfiles.chmod(0o755)


@_POSIX_ONLY
@pytest.mark.skipif(sys.platform != "win32" and os.geteuid() == 0, reason="root writes anywhere")
def test_a_system_link_the_agent_cannot_replace_is_not_guarded(
    hooks: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A link in a read-only folder someone else owns, like macOS's /tmp, cannot be replaced."""
    locked = hooks.parents[2] / "locked"
    real = hooks.parents[2] / "real"
    real.mkdir()
    (real / "gate.json").write_text("{}", encoding="utf-8")
    locked.mkdir()
    (locked / "tmp").symlink_to(real)
    locked.chmod(0o555)
    try:
        (hooks / "gate.json").symlink_to(locked / "tmp" / "gate.json")
        owner = os.getuid()
        monkeypatch.setattr(os, "getuid", lambda: owner + 1)  # as if root owned the folder
        assert _chain_links(hooks) == []
        assert str(real / "gate.json") in _linked(hooks)  # the file it reaches is sealed
    finally:
        locked.chmod(0o755)


@_POSIX_ONLY
def test_a_hard_linked_file_an_inside_hook_link_reaches_warns(
    hooks: Path, caplog: pytest.LogCaptureFixture
) -> None:
    real = hooks / "real.txt"  # not a name the scan reads itself
    real.write_text("{}", encoding="utf-8")
    os.link(real, hooks.parents[2] / "second-real.txt")
    (hooks / "gate.json").symlink_to(real)
    with caplog.at_level(logging.WARNING):
        assert _linked(hooks) == []
    assert any(
        "another hard link" in r.getMessage() and str(real) in r.getMessage()
        for r in caplog.records
    )


@_POSIX_ONLY
def test_a_chain_that_leaves_and_reenters_the_folder_between_two_inside_ends_is_pinned(
    hooks: Path,
) -> None:
    """Both ends lie inside the folder; the outside link between them is still caught."""
    home = hooks.parents[1]
    inner = hooks / "inner"
    inner.mkdir()
    (inner / "real.json").write_text("{}", encoding="utf-8")
    away = home / "away"
    away.symlink_to(inner)
    (hooks / "sub").symlink_to(away)
    (hooks / "gate.json").symlink_to("sub/real.json")
    plan, host, profile = _plans()
    assert str(away) in host.project_ancestor_guards  # Linux: cannot be re-pointed
    assert f'(deny file-write* (literal "{away}"))' in profile


@_POSIX_ONLY
def test_link_text_that_climbs_after_a_link_seals_where_the_kernel_lands(hooks: Path) -> None:
    home = hooks.parents[1]
    real = home / "dotfiles" / "gate.json"
    (home / "dotfiles" / "sub").mkdir(parents=True)
    real.write_text("{}", encoding="utf-8")
    decoy = home / "gate.json"
    decoy.write_text("{}", encoding="utf-8")
    (home / "dl").symlink_to(home / "dotfiles" / "sub")
    (hooks / "gate.json").symlink_to(f"{home}/dl/../gate.json")
    plan, host, profile = _plans()
    assert str(real) in plan.readonly
    assert str(decoy) not in plan.readonly  # the lexical spelling is not where it lands
    assert f'(deny file-write* (literal "{home / "dl"}"))' in profile
    assert str(home / "dl") in host.project_ancestor_guards  # Linux: the link is pinned


@_POSIX_ONLY
def test_a_folder_a_hook_link_climbs_out_of_is_guarded(hooks: Path) -> None:
    """``~/dotfiles/work/../gate.sh``: swapping ``work`` for a link would redirect the hook."""
    home = hooks.parents[1]
    dotfiles = home / "dotfiles"
    (dotfiles / "work").mkdir(parents=True)
    real = dotfiles / "gate.sh"
    real.write_text("exit 0\n", encoding="utf-8")
    (hooks / "gate.sh").symlink_to(f"{dotfiles}/work/../gate.sh")
    plan, host, profile = _plans()
    assert str(real) in plan.readonly
    assert str(dotfiles / "work") in host.project_ancestor_guards  # Linux: pinned
    assert f'(deny file-write* (literal "{dotfiles / "work"}"))' in profile
    assert str(dotfiles / "work") not in plan.readonly  # the folder itself stays writable
    assert f'(deny file-write* (subpath "{dotfiles / "work"}"))' not in profile


@_POSIX_ONLY
def test_a_hook_link_that_stays_inside_the_folder_guards_nothing_outside(hooks: Path) -> None:
    """The hooks folder's own ancestors are sealed with it, so a link inside adds no guard."""
    (hooks / "real.json").write_text("{}", encoding="utf-8")
    (hooks / "gate.json").symlink_to("real.json")
    assert _scan(hooks) == ([], [], [])


@_POSIX_ONLY
def test_a_hook_linked_into_a_hidden_folder_stays_hidden(hooks: Path) -> None:
    """The seal never re-opens a masked folder: the file stays hidden and read-only."""
    hidden = hooks.parents[1] / ".gnupg"
    target = hidden / "gate.json"
    hidden.mkdir()
    target.write_text("{}", encoding="utf-8")
    (hooks / "gate.json").symlink_to(target)
    plan, _, profile = _plans()
    assert str(target) in plan.readonly
    assert any(m.path == str(hidden) and not m.cancelled for m in plan.masks)
    assert f'(deny file-read* (subpath "{hidden}"))' in profile
    assert f'(deny file-write* (literal "{target}"))' in profile


@_POSIX_ONLY
def test_a_link_inside_the_folder_adds_nothing(hooks: Path) -> None:
    (hooks / "real.json").write_text("{}", encoding="utf-8")
    (hooks / "gate.json").symlink_to(hooks / "real.json")
    assert _linked(hooks) == []


@_POSIX_ONLY
def test_seatbelt_denies_creating_the_missing_target_of_a_dangling_hook_link(
    hooks: Path,
) -> None:
    """The agent cannot fill the link with a hook of its own, as with a missing project MCP file."""
    missing = hooks.parents[2] / "gone" / "gate.json"
    missing.parent.mkdir()
    (hooks / "gate.json").symlink_to(missing)
    _, _, profile = _plans()
    assert f'(deny file-write* (literal "{missing}"))' in profile


@_POSIX_ONLY
def test_a_dangling_hook_link_warns_and_the_spawn_goes_ahead(
    hooks: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The Linux seal binds no absent file, so there the dangling link is only logged."""
    missing = hooks.parents[2] / "gone" / "gate.json"
    missing.parent.mkdir()
    (hooks / "gate.json").symlink_to(missing)
    with caplog.at_level(logging.WARNING):
        _namespace_plan()
    assert any(
        "does not exist" in r.getMessage() and str(missing) in r.getMessage()
        for r in caplog.records
    )
    assert not missing.exists()  # Crew creates nothing in the person's folder
    sandbox._materialize_kiro_hooks_dirs()  # the spawn goes ahead
    assert not missing.exists()


@_POSIX_ONLY
def test_a_hook_link_chain_too_long_to_follow_warns_and_every_plan_builds(
    hooks: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """``os.path.realpath`` recurses once per link, so a long chain must not fail spawns."""
    chain = hooks.parents[2] / "chain"
    chain.mkdir()
    links = 1500
    for hop in range(links):
        (chain / str(hop)).symlink_to(chain / str(hop + 1))
    (hooks / "gate.json").symlink_to(chain / "0")
    with caplog.at_level(logging.WARNING):
        plan, _, _ = _plans()
    # Python 3.12 runs out of stack; a newer realpath follows the chain and the kernel
    # check refuses it. Either way nothing is sealed and the plan builds.
    assert any(
        "too many names" in r.getMessage() or "loops" in r.getMessage() for r in caplog.records
    )
    assert not any(p.startswith(str(chain)) for p in plan.readonly)


@_POSIX_ONLY
def test_a_hook_link_chain_past_the_kernels_hop_limit_seals_nothing(
    hooks: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Past 40 links the kernel stops; a seal on the chain would refuse every spawn."""
    chain = hooks.parents[2] / "chain"
    chain.mkdir()
    end = hooks.parents[2] / "dotfiles" / "gate.json"
    end.parent.mkdir()
    end.write_text("{}", encoding="utf-8")
    links = 50
    for hop in range(links):
        (chain / str(hop)).symlink_to(chain / str(hop + 1) if hop + 1 < links else end)
    (hooks / "gate.json").symlink_to(chain / "0")
    with caplog.at_level(logging.WARNING):
        plan, host, profile = _plans()
    assert any("loops" in r.getMessage() for r in caplog.records)
    assert not any(p.startswith(str(chain)) or p == str(end) for p in plan.readonly)
    # The links the agent could shorten the chain through stay guarded.
    assert str(chain / "1") in host.project_ancestor_guards
    assert f'(deny file-write* (literal "{chain / "1"}"))' in profile


@_POSIX_ONLY
@pytest.mark.parametrize("name", ["gate.json", "gate.sh"])
def test_a_hard_linked_hook_file_warns_and_the_spawn_goes_ahead(
    hooks: Path, name: str, caplog: pytest.LogCaptureFixture
) -> None:
    hook = hooks / name
    hook.write_text("{}", encoding="utf-8")
    os.link(hook, hooks.parents[2] / f"second-{name}")
    with caplog.at_level(logging.WARNING):
        assert _linked(hooks) == []
    assert any(
        "another hard link" in r.getMessage() and str(hook) in r.getMessage()
        for r in caplog.records
    )
    sandbox._materialize_kiro_hooks_dirs()


@_POSIX_ONLY
def test_a_hard_linked_file_a_hook_links_to_warns_and_is_still_sealed(
    hooks: Path, caplog: pytest.LogCaptureFixture
) -> None:
    target = hooks.parents[2] / "dotfiles" / "gate.json"
    target.parent.mkdir()
    target.write_text("{}", encoding="utf-8")
    os.link(target, hooks.parents[2] / "second-gate.json")
    (hooks / "gate.json").symlink_to(target)
    with caplog.at_level(logging.WARNING):
        assert str(target) in _linked(hooks)
    assert any(
        "another hard link" in r.getMessage() and str(target) in r.getMessage()
        for r in caplog.records
    )


def _own_file(sealed: Path, other: Path, before: os.stat_result) -> None:
    """*sealed* is a file of its own with the bytes, mode and times it had; *other* kept
    the old file, so a write through it leaves *sealed* as it is."""
    after = sealed.stat()
    assert after.st_nlink == 1
    assert not os.path.samefile(sealed, other)
    assert os.stat(other).st_ino == before.st_ino
    assert (after.st_mode, after.st_mtime_ns) == (before.st_mode, before.st_mtime_ns)
    assert sealed.read_bytes() == other.read_bytes()
    other.write_text("planted", encoding="utf-8")
    assert sealed.read_text(encoding="utf-8") == '{"hooks": []}'
    assert not [p for p in sealed.parent.iterdir() if p.name.endswith(".tmp")]


@_POSIX_ONLY
@_COPIES
@pytest.mark.parametrize("name", ["gate.json", "gate.sh", "lib.py"])
def test_the_plan_makes_a_hard_linked_hook_file_a_file_of_its_own(
    hooks: Path, name: str, caplog: pytest.LogCaptureFixture
) -> None:
    hook = hooks / name
    hook.write_text('{"hooks": []}', encoding="utf-8")
    hook.chmod(0o750)
    other = hooks.parents[2] / f"second-{name}"
    os.link(hook, other)
    before = hook.stat()
    with caplog.at_level(logging.WARNING, logger="kiro_crew.sandbox"):
        _plans()
    _own_file(hook, other, before)
    assert any(
        "is now a file of its own" in r.getMessage() and str(hook) in r.getMessage()
        for r in caplog.records
    )


@_POSIX_ONLY
def test_a_hard_linked_file_a_hook_links_to_outside_the_folders_keeps_its_names(
    hooks: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Outside the folders sealed whole, the file stays sealed by its name, with the warning."""
    target = hooks.parents[2] / "dotfiles" / "gate.json"
    target.parent.mkdir()
    target.write_text('{"hooks": []}', encoding="utf-8")
    other = hooks.parents[2] / "second-gate.json"
    os.link(target, other)
    (hooks / "gate.json").symlink_to(target)
    before = target.stat()
    with caplog.at_level(logging.WARNING, logger="kiro_crew.sandbox"):
        plan, _host, _profile = _plans()
    assert os.path.samefile(target, other)
    assert (target.stat().st_ino, target.stat().st_nlink) == (before.st_ino, 2)
    assert str(target) in plan.readonly
    assert any(
        "stays writable through that name" in r.getMessage() and str(target) in r.getMessage()
        for r in caplog.records
    )


@_POSIX_ONLY
@_COPIES
def test_the_plan_makes_a_hard_linked_file_in_a_linked_hooks_folder_a_file_of_its_own(
    hooks: Path,
) -> None:
    """``hooks/lib -> ~/dotfiles/lib`` is sealed whole, so a name in it can be replaced."""
    lib = hooks.parents[1] / "dotfiles" / "lib"
    lib.mkdir(parents=True)
    script = lib / "gate.sh"
    script.write_text('{"hooks": []}', encoding="utf-8")
    other = hooks.parents[2] / "second-gate.sh"
    os.link(script, other)
    (hooks / "lib").symlink_to(lib)
    before = script.stat()
    plan, _host, _profile = _plans()
    _own_file(script, other, before)
    assert str(lib) in plan.readonly


@_POSIX_ONLY
@_COPIES
def test_a_hook_link_into_a_linked_hooks_folder_makes_its_file_a_file_of_its_own(
    hooks: Path,
) -> None:
    """``hooks/gate.json -> ~/dotfiles/lib/gate.json`` with ``hooks/lib -> ~/dotfiles/lib``."""
    lib = hooks.parents[1] / "dotfiles" / "lib"
    lib.mkdir(parents=True)
    script = lib / "gate.json"
    script.write_text('{"hooks": []}', encoding="utf-8")
    other = hooks.parents[2] / "second-gate.json"
    os.link(script, other)
    (hooks / "lib").symlink_to(lib)
    (hooks / "gate.json").symlink_to(script)
    before = script.stat()
    _plans()
    _own_file(script, other, before)


@_POSIX_ONLY
@_COPIES
def test_two_names_of_one_file_inside_the_hooks_folder_keep_their_bytes(hooks: Path) -> None:
    (hooks / "a.json").write_text('{"hooks": []}', encoding="utf-8")
    os.link(hooks / "a.json", hooks / "b.json")
    _plans()
    assert (hooks / "a.json").stat().st_nlink == (hooks / "b.json").stat().st_nlink == 1
    assert (hooks / "a.json").read_bytes() == (hooks / "b.json").read_bytes() == b'{"hooks": []}'


@_POSIX_ONLY
@pytest.mark.skipif(sys.platform != "win32" and os.geteuid() == 0, reason="root writes anywhere")
def test_a_hard_linked_hook_file_that_cannot_be_copied_warns_it_stays_writable(
    hooks: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A folder the gateway cannot write keeps the file as it is, and says so."""
    hook = hooks / "gate.json"
    hook.write_text('{"hooks": []}', encoding="utf-8")
    other = hooks.parents[2] / "second-gate.json"
    os.link(hook, other)
    hooks.chmod(0o555)
    try:
        with caplog.at_level(logging.WARNING, logger="kiro_crew.sandbox"):
            _namespace_plan()
    finally:
        hooks.chmod(0o755)
    assert os.path.samefile(hook, other)
    assert any(
        "stays writable through that name" in r.getMessage() and str(hook) in r.getMessage()
        for r in caplog.records
    )
    assert not [p for p in hooks.iterdir() if p.name.endswith(".tmp")]


@_POSIX_ONLY
@_COPIES
@pytest.mark.parametrize("swapped_in", ["one name", "two names", "a symlink"])
def test_a_hook_name_swapped_after_the_read_is_not_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, swapped_in: str
) -> None:
    """The copy goes over the name only while it still holds the file that was read."""
    hook = tmp_path / "gate.json"
    hook.write_text("old", encoding="utf-8")
    os.link(hook, tmp_path / "other.json")
    real_lstat = os.lstat
    swaps: list[str] = []

    def swapped(path: object, *args: object, **kwargs: object) -> os.stat_result:
        if os.fspath(path) == hook.name and kwargs.get("dir_fd") is not None and not swaps:  # type: ignore[arg-type]
            swaps.append(str(hook))
            hook.unlink()
            if swapped_in == "a symlink":
                (tmp_path / "lone.json").write_text("new", encoding="utf-8")
                hook.symlink_to(tmp_path / "lone.json")
            else:
                hook.write_text("new", encoding="utf-8")
            if swapped_in == "two names":
                os.link(hook, tmp_path / "third.json")
        return real_lstat(path, *args, **kwargs)  # type: ignore[arg-type]

    with monkeypatch.context() as mp:
        mp.setattr(os, "lstat", swapped)
        # A swapped-in file with one name (as after another spawn's copy) counts as done;
        # one with a second name still has it, and a symlink is no file of its own. Either
        # way the name keeps what was swapped in.
        assert sandbox_seals._detach_hard_linked_file(str(hook)) is (swapped_in == "one name")
    assert swaps
    assert hook.read_text(encoding="utf-8") == "new"
    assert hook.is_symlink() is (swapped_in == "a symlink")
    names = ["gate.json", "other.json"] + {
        "one name": [],
        "two names": ["third.json"],
        "a symlink": ["lone.json"],
    }[swapped_in]
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(names)


@_POSIX_ONLY
@_COPIES
def test_the_hook_copy_is_written_where_no_sandbox_sees_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hook's folder may be writable from a sandbox, so the copy is never named in it."""
    from kiro_crew.config.paths import data_home
    from kiro_crew.deploy.transfer_staging import STAGING_DIR_LEAF

    folder = tmp_path / "dotfiles"
    folder.mkdir()
    hook = folder / "gate.json"
    hook.write_text("old", encoding="utf-8")
    os.link(hook, folder / "other.json")
    staging = Path(data_home()) / STAGING_DIR_LEAF
    seen: list[tuple[list[str], list[Path]]] = []
    real_write = sandbox_seals._write_hook_copy

    def look(*args: object) -> os.stat_result:
        made = real_write(*args)  # type: ignore[arg-type]
        seen.append((sorted(p.name for p in folder.iterdir()), list(staging.glob("*/copy"))))
        return made

    with monkeypatch.context() as mp:
        mp.setattr(sandbox_seals, "_write_hook_copy", look)
        assert sandbox_seals._detach_hard_linked_file(str(hook)) is True
    # While the copy was written the folder held only its two names; the copy sat in the
    # data home's masked staging directory, which is removed afterwards.
    assert seen == [(["gate.json", "other.json"], seen[0][1])]
    assert len(seen[0][1]) == 1
    assert not list(staging.iterdir())
    assert hook.read_text(encoding="utf-8") == "old"
    assert hook.stat().st_nlink == 1
    assert not os.path.samefile(hook, folder / "other.json")


@_POSIX_ONLY
@_COPIES
def test_hook_copy_staging_is_sweep_exempt_before_the_exchange(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kiro_crew.config.paths import data_home
    from kiro_crew.deploy.transfer_staging import STAGING_DIR_LEAF

    hook, _other, _before = _linked_pair(tmp_path)
    staging = Path(data_home()) / STAGING_DIR_LEAF
    real_exchange = platform_compat.rename_exchange
    names_at_exchange: list[list[str]] = []

    def record_staging(*args: object, **kwargs: object) -> None:
        names_at_exchange.append(os.listdir(staging))
        real_exchange(*args, **kwargs)  # type: ignore[arg-type]

    with monkeypatch.context() as mp:
        mp.setattr(platform_compat, "rename_exchange", record_staging)
        assert sandbox_seals._detach_hard_linked_file(str(hook)) is True
    assert len(names_at_exchange) == 1
    assert len(names_at_exchange[0]) == 1
    assert names_at_exchange[0][0].startswith(f"{KEPT_PREFIX}hook-copy-")
    assert list(staging.iterdir()) == []


@_POSIX_ONLY
@_COPIES
def test_a_hook_with_unmatched_extended_attributes_gets_no_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hook, other, before = _linked_pair(tmp_path)
    real_fstat = os.fstat

    def names(fd: int) -> list[str]:
        info = real_fstat(fd)
        if (info.st_dev, info.st_ino) == (before.st_dev, before.st_ino):
            return ["user.kiro-crew-test"]
        return []

    def value(fd: int, name: str) -> bytes:
        assert name == "user.kiro-crew-test"
        info = real_fstat(fd)
        assert (info.st_dev, info.st_ino) == (before.st_dev, before.st_ino)
        return b"source"

    with monkeypatch.context() as mp:
        mp.setattr(sandbox_seals.os, "listxattr", names)
        mp.setattr(sandbox_seals.os, "getxattr", value)
        assert sandbox_seals._detach_hard_linked_file(str(hook)) is False
    _both_names_kept(tmp_path, hook, other)


@_POSIX_ONLY
@_COPIES
def test_a_hook_whose_inode_flags_the_copy_lacks_gets_no_copy(
    hooks: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    hook = hooks / "gate.json"
    hook.write_text("old", encoding="utf-8")
    other = hooks.parents[2] / "other.json"
    os.link(hook, other)
    before = hook.stat()

    def flags(fd: int) -> int:
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) == (before.st_dev, before.st_ino):
            return sandbox_seals._FS_VERITY_FL
        return 0

    with monkeypatch.context() as mp:
        mp.setattr(sandbox_seals, "_inode_flags", flags)
        with caplog.at_level(logging.WARNING, logger="kiro_crew.sandbox"):
            _namespace_plan()
    assert os.path.samefile(hook, other)
    assert hook.stat().st_ino == before.st_ino
    assert sorted(path.name for path in hooks.iterdir()) == ["gate.json"]
    assert any(
        "stays writable through that name" in record.getMessage() for record in caplog.records
    )


@_POSIX_ONLY
@_COPIES
def test_a_sparse_hook_gets_no_copy(hooks: Path, caplog: pytest.LogCaptureFixture) -> None:
    hook = hooks / "gate.json"
    hook.write_bytes(b"old")
    os.truncate(hook, 1 << 20)
    other = hooks.parents[2] / "other.json"
    os.link(hook, other)
    before = hook.stat()
    fd = os.open(hook, os.O_RDONLY)
    try:
        try:
            hole = os.lseek(fd, 0, os.SEEK_HOLE)
        except OSError as exc:
            pytest.skip(f"the temporary filesystem cannot report holes: {exc}")
        finally:
            os.lseek(fd, 0, os.SEEK_SET)
    finally:
        os.close(fd)
    if hole >= before.st_size:
        pytest.skip("the temporary filesystem reports no hole in the sparse test file")
    with caplog.at_level(logging.WARNING, logger="kiro_crew.sandbox"):
        _namespace_plan()
    assert os.path.samefile(hook, other)
    assert hook.stat().st_ino == before.st_ino
    assert sorted(path.name for path in hooks.iterdir()) == ["gate.json"]
    assert any(
        "stays writable through that name" in record.getMessage() for record in caplog.records
    )


@_POSIX_ONLY
@_COPIES
def test_a_hook_whose_hole_probe_reports_a_hole_gets_no_copy(
    hooks: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    hook = hooks / "gate.json"
    hook.write_text("old", encoding="utf-8")
    other = hooks.parents[2] / "other.json"
    os.link(hook, other)
    before = hook.stat()
    with monkeypatch.context() as mp:
        mp.setattr(sandbox_seals, "_has_hole", lambda fd, size: True)
        with caplog.at_level(logging.WARNING, logger="kiro_crew.sandbox"):
            _namespace_plan()
    assert os.path.samefile(hook, other)
    assert hook.stat().st_ino == before.st_ino
    assert sorted(path.name for path in hooks.iterdir()) == ["gate.json"]
    assert any(
        "stays writable through that name" in record.getMessage() for record in caplog.records
    )


@_POSIX_ONLY
@_COPIES
def test_a_mode_change_during_the_exchange_gives_the_hook_name_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hook, other, before = _linked_pair(tmp_path)
    real_exchange = platform_compat.rename_exchange
    calls: list[str] = []

    def chmod_first(*args: object, **kwargs: object) -> None:
        calls.append("exchange")
        if len(calls) == 1:
            hook.chmod(0o640)
        real_exchange(*args, **kwargs)  # type: ignore[arg-type]

    with monkeypatch.context() as mp:
        mp.setattr(platform_compat, "rename_exchange", chmod_first)
        assert sandbox_seals._detach_hard_linked_file(str(hook)) is False
    assert calls == ["exchange", "exchange"]
    assert os.path.samefile(hook, other)
    assert hook.stat().st_ino == before.st_ino
    assert stat.S_IMODE(hook.stat().st_mode) == 0o640
    assert list(_kept_beside(tmp_path).values()) == ["old"]


@_POSIX_ONLY
@_COPIES
def test_a_hook_on_another_filesystem_than_the_data_home_gets_no_copy(
    hooks: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """``rename(2)`` cannot cross filesystems: the hook keeps both names and the warning."""
    from kiro_crew.config.paths import data_home
    from kiro_crew.deploy import transfer_staging

    hook = hooks / "gate.json"
    hook.write_text("old", encoding="utf-8")
    other = hooks.parent / "other.json"
    os.link(hook, other)
    staging_fds: list[int] = []
    stagings_made: list[str] = []
    copies_opened: list[str] = []
    real_pinned_staging = transfer_staging.pinned_staging
    real_fstat = os.fstat
    real_open = os.open

    @contextlib.contextmanager
    def recorded(prefix: str, **kwargs: object):  # type: ignore[no-untyped-def]
        with real_pinned_staging(prefix, **kwargs) as (stage, stage_fd):  # type: ignore[arg-type]
            # Only while the staging directory is open: its cleanup reuses descriptor numbers.
            stagings_made.append(prefix)
            staging_fds.append(stage_fd)
            try:
                yield stage, stage_fd
            finally:
                staging_fds.clear()

    def elsewhere(fd: int) -> os.stat_result:
        info = real_fstat(fd)
        if fd not in staging_fds:
            return info
        fields = list(info[:10])
        fields[stat.ST_DEV] = info.st_dev + 1
        return os.stat_result(fields)

    def watched_open(name, flags, mode=0o777, *, dir_fd=None):  # type: ignore[no-untyped-def]
        if dir_fd in staging_fds:
            copies_opened.append(os.fspath(name))
        return real_open(name, flags, mode, dir_fd=dir_fd)

    with monkeypatch.context() as mp:
        mp.setattr(transfer_staging, "pinned_staging", recorded)
        mp.setattr(os, "fstat", elsewhere)
        mp.setattr(os, "open", watched_open)
        with caplog.at_level(logging.WARNING, logger="kiro_crew.sandbox"):
            _namespace_plan()
    assert stagings_made == ["hook-copy-"]
    assert copies_opened == []
    assert not list((Path(data_home()) / transfer_staging.STAGING_DIR_LEAF).iterdir())
    assert os.path.samefile(hook, other)
    assert sorted(p.name for p in hooks.iterdir()) == ["gate.json"]
    assert any(
        "stays writable through that name" in r.getMessage() and str(hook) in r.getMessage()
        for r in caplog.records
    )


@_POSIX_ONLY
@_COPIES
def test_a_hook_copy_drops_the_set_id_bits(tmp_path: Path) -> None:
    hook = tmp_path / "gate.sh"
    hook.write_text("#!/bin/sh\n", encoding="utf-8")
    hook.chmod(0o6755)
    os.link(hook, tmp_path / "other.sh")
    assert sandbox_seals._detach_hard_linked_file(str(hook)) is True
    assert stat.S_IMODE(hook.stat().st_mode) == 0o755
    assert hook.stat().st_nlink == 1


@_POSIX_ONLY
@_COPIES
def test_a_gateway_running_as_root_gives_the_copy_the_hooks_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hook, _other, before = _linked_pair(tmp_path)
    owners: list[tuple[int, int]] = []
    with monkeypatch.context() as mp:
        mp.setattr(sandbox_seals.platform_compat, "effective_uid", lambda: 0)
        mp.setattr(sandbox_seals.os, "fchown", lambda fd, uid, gid: owners.append((uid, gid)))
        assert sandbox_seals._detach_hard_linked_file(str(hook)) is True
    assert owners == [(before.st_uid, before.st_gid)]
    assert hook.stat().st_nlink == 1


def _linked_pair(folder: Path) -> tuple[Path, Path, os.stat_result]:
    hook = folder / "gate.json"
    hook.write_text("old", encoding="utf-8")
    other = folder / "other.json"
    os.link(hook, other)
    return hook, other, hook.stat()


def _both_names_kept(folder: Path, hook: Path, other: Path) -> None:
    assert os.path.samefile(hook, other)
    assert hook.read_text(encoding="utf-8") == "old"
    assert sorted(p.name for p in folder.iterdir()) == ["gate.json", "other.json"]


@_POSIX_ONLY
@_COPIES
def test_a_fifo_at_the_hook_name_is_left_without_blocking(tmp_path: Path) -> None:
    fifo = tmp_path / "gate.json"
    os.mkfifo(fifo)
    assert sandbox_seals._detach_hard_linked_file(str(fifo)) is False
    assert stat.S_ISFIFO(fifo.lstat().st_mode)


@_POSIX_ONLY
@_COPIES
def test_a_hook_with_an_access_acl_gets_no_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy would drop the ACL's entries, so the file keeps both names."""
    hook, other, _before = _linked_pair(tmp_path)
    with monkeypatch.context() as mp:
        mp.setattr(sandbox_seals, "_has_access_acl", lambda fd: True)
        assert sandbox_seals._detach_hard_linked_file(str(hook)) is False
    _both_names_kept(tmp_path, hook, other)


@_POSIX_ONLY
@_COPIES
def test_a_staged_copy_with_an_access_acl_is_not_swapped_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hook, other, before = _linked_pair(tmp_path)

    def copy_has_acl(fd: int) -> bool:
        entry = os.fstat(fd)
        return (entry.st_dev, entry.st_ino) != (before.st_dev, before.st_ino)

    with monkeypatch.context() as mp:
        mp.setattr(sandbox_seals, "_has_access_acl", copy_has_acl)
        assert sandbox_seals._detach_hard_linked_file(str(hook)) is False
    _both_names_kept(tmp_path, hook, other)


@_POSIX_ONLY
@_COPIES
def test_a_plain_file_has_no_access_acl(tmp_path: Path) -> None:
    hook = tmp_path / "gate.json"
    hook.write_text("old", encoding="utf-8")
    fd = os.open(hook, os.O_RDONLY)
    try:
        assert sandbox_seals._has_access_acl(fd) is False
    finally:
        os.close(fd)


@_POSIX_ONLY
@_COPIES
def test_a_hook_whose_group_the_copy_cannot_take_gets_no_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy in the gateway's own group would change who may write the hook."""
    hook, other, _before = _linked_pair(tmp_path)
    real_write = sandbox_seals._write_hook_copy

    def in_another_group(*args: object) -> os.stat_result:
        made = real_write(*args)  # type: ignore[arg-type]
        fields = list(made[:10])
        fields[stat.ST_GID] = made.st_gid + 1
        return os.stat_result(fields)

    with monkeypatch.context() as mp:
        mp.setattr(sandbox_seals, "_write_hook_copy", in_another_group)
        assert sandbox_seals._detach_hard_linked_file(str(hook)) is False
    _both_names_kept(tmp_path, hook, other)


@_POSIX_ONLY
@_COPIES
def test_an_edit_in_place_before_the_exchange_keeps_the_editors_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hook, other, before = _linked_pair(tmp_path)
    real_exchange = platform_compat.rename_exchange

    def edited_first(*args: object, **kwargs: object) -> None:
        if not edited_first.done:  # type: ignore[attr-defined]
            edited_first.done = True  # type: ignore[attr-defined]
            hook.write_text("edited", encoding="utf-8")
            os.utime(hook, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
        real_exchange(*args, **kwargs)  # type: ignore[arg-type]

    edited_first.done = False  # type: ignore[attr-defined]
    with monkeypatch.context() as mp:
        mp.setattr(platform_compat, "rename_exchange", edited_first)
        assert sandbox_seals._detach_hard_linked_file(str(hook)) is False
    assert os.path.samefile(hook, other)
    assert hook.read_text(encoding="utf-8") == "edited"
    # The copy held the name until the swap back, so it is kept beside the hook.
    assert list(_kept_beside(tmp_path).values()) == ["old"]


@_POSIX_ONLY
@_COPIES
def test_an_edit_that_puts_back_size_and_mtime_while_copying_keeps_the_editors_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hook, other, before = _linked_pair(tmp_path)
    real_write = sandbox_seals._write_hook_copy
    # The kernel stamps ctime from a coarse clock, so let it pass the hook's stamp first:
    # otherwise the edit below can carry the very ctime the read saw.
    probe = tmp_path / "probe"
    probe.touch()

    def ctime_moved_on() -> bool:
        os.utime(probe)
        return probe.stat().st_ctime_ns > before.st_ctime_ns

    wait_until(ctime_moved_on)

    def edited_while_copying(*args: object, **kwargs: object) -> os.stat_result:
        made = real_write(*args, **kwargs)  # type: ignore[arg-type]
        hook.write_text("new", encoding="utf-8")
        os.utime(hook, ns=(before.st_atime_ns, before.st_mtime_ns))
        return made

    with monkeypatch.context() as mp:
        mp.setattr(sandbox_seals, "_write_hook_copy", edited_while_copying)
        assert sandbox_seals._detach_hard_linked_file(str(hook)) is False
    assert os.path.samefile(hook, other)
    assert hook.read_text(encoding="utf-8") == "new"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["gate.json", "other.json", "probe"]


@_POSIX_ONLY
@_COPIES
def test_an_atomic_save_just_before_the_exchange_keeps_the_saved_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hook, other, _before = _linked_pair(tmp_path)
    real_write = sandbox_seals._write_hook_copy
    real_exchange = platform_compat.rename_exchange
    copies: list[os.stat_result] = []
    saved: list[os.stat_result] = []

    def record_copy(*args: object, **kwargs: object) -> os.stat_result | None:
        made = real_write(*args, **kwargs)  # type: ignore[arg-type]
        if made is not None:
            copies.append(made)
        return made

    def saved_first(*args: object, **kwargs: object) -> None:
        if not saved:
            fresh = tmp_path / ".gate.json.swp"
            fresh.write_text("saved", encoding="utf-8")
            os.replace(fresh, hook)  # rename-ok: an editor's atomic save; Linux-only test
            saved.append(hook.stat())
        real_exchange(*args, **kwargs)  # type: ignore[arg-type]

    with monkeypatch.context() as mp:
        mp.setattr(sandbox_seals, "_write_hook_copy", record_copy)
        mp.setattr(platform_compat, "rename_exchange", saved_first)
        assert sandbox_seals._detach_hard_linked_file(str(hook)) is False
    assert hook.read_text(encoding="utf-8") == "saved"
    assert hook.stat().st_ino == saved[0].st_ino
    assert other.read_text(encoding="utf-8") == "old"
    assert _kept_beside(tmp_path) == {f"gate.json.displaced-by-kiro-crew-{copies[0].st_ino}": "old"}


def _stuck_swap_back(
    monkeypatch: pytest.MonkeyPatch, before_first: Callable[[], None]
) -> list[str]:
    """Run *before_first* just before the first exchange, and refuse the swap back."""
    real_exchange = platform_compat.rename_exchange
    calls: list[str] = []

    def stuck(*args: object, **kwargs: object) -> None:
        calls.append("exchange")
        if len(calls) > 1:
            raise OSError(errno.EBUSY, "the swap back is refused")
        before_first()
        real_exchange(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(platform_compat, "rename_exchange", stuck)
    return calls


def _atomic_save(hook: Path, text: str) -> None:
    fresh = hook.with_name(f".{hook.name}.swp")
    fresh.write_text(text, encoding="utf-8")
    os.replace(fresh, hook)  # rename-ok: an editor's atomic save; Linux-only test


def _kept_beside(folder: Path) -> dict[str, str]:
    return {
        p.name: p.read_text(encoding="utf-8")
        for p in folder.iterdir()
        if p.name.startswith("gate.json.displaced-by-kiro-crew-")
    }


@_POSIX_ONLY
@_COPIES
def test_a_save_that_cannot_be_swapped_back_is_kept_beside_the_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A file saved over the name is never removed with the staging directory."""
    hook, other, _before = _linked_pair(tmp_path)
    saved: list[int] = []

    def save() -> None:
        _atomic_save(hook, "saved")
        saved.append(hook.stat().st_ino)

    with monkeypatch.context() as mp:
        calls = _stuck_swap_back(mp, save)
        with caplog.at_level(logging.WARNING, logger="kiro_crew.sandbox"):
            assert sandbox_seals._detach_hard_linked_file(str(hook)) is False
    assert calls == ["exchange", "exchange"]
    assert _kept_beside(tmp_path) == {f"gate.json.displaced-by-kiro-crew-{saved[0]}": "saved"}
    assert other.read_text(encoding="utf-8") == "old"
    assert "is kept as" in caplog.text


@_POSIX_ONLY
@_COPIES
def test_an_edit_in_place_that_cannot_be_swapped_back_is_kept_beside_the_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file as read but since edited is not thrown away with the staging directory."""
    hook, other, before = _linked_pair(tmp_path)

    def edit() -> None:
        hook.write_text("edited", encoding="utf-8")
        os.utime(hook, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))

    with monkeypatch.context() as mp:
        _stuck_swap_back(mp, edit)
        assert sandbox_seals._detach_hard_linked_file(str(hook)) is False
    assert _kept_beside(tmp_path) == {f"gate.json.displaced-by-kiro-crew-{before.st_ino}": "edited"}
    assert other.read_text(encoding="utf-8") == "edited"


def _kept_staging() -> dict[str, str]:
    from kiro_crew.config.paths import data_home
    from kiro_crew.deploy.transfer_staging import STAGING_DIR_LEAF

    staging = Path(data_home()) / STAGING_DIR_LEAF
    copies = list(staging.glob(f"{KEPT_PREFIX}*/copy"))
    return {str(p.parent): p.read_text(encoding="utf-8") for p in copies}


@_POSIX_ONLY
@_COPIES
def test_a_save_that_can_be_neither_swapped_back_nor_moved_aside_keeps_the_staging_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """With nowhere else to put it, the save stays where it is, and the log names that place."""
    hook, other, _before = _linked_pair(tmp_path)

    def refuse_beside_the_hook(_src: str, _dst: str, **_kwargs: object) -> None:
        raise OSError(errno.EPERM, "the move aside is refused")

    with monkeypatch.context() as mp:
        _stuck_swap_back(mp, lambda: _atomic_save(hook, "saved"))
        mp.setattr(platform_compat, "rename_noreplace", refuse_beside_the_hook)
        with caplog.at_level(logging.WARNING, logger="kiro_crew.sandbox"):
            assert sandbox_seals._detach_hard_linked_file(str(hook)) is False
    kept = _kept_staging()
    assert list(kept.values()) == ["saved"]
    assert all(Path(path).name.startswith(KEPT_PREFIX) for path in kept)
    assert f"{next(iter(kept))} keeps a file saved over {hook}" in caplog.text
    assert hook.read_text(encoding="utf-8") == "old"
    assert other.read_text(encoding="utf-8") == "old"
    assert _kept_beside(tmp_path) == {}


@_POSIX_ONLY
@_COPIES
def test_a_failure_after_the_swap_keeps_the_staging_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hook, _other, _before = _linked_pair(tmp_path)

    def fails(*_args: object, **_kwargs: object) -> bool:
        raise OSError(errno.EIO, "the check after the swap failed")

    with monkeypatch.context() as mp:
        mp.setattr(sandbox_seals, "_settle_exchange", fails)
        assert sandbox_seals._detach_hard_linked_file(str(hook)) is False
    kept = _kept_staging()
    assert list(kept.values()) == ["old"]
    assert all(Path(path).name.startswith(KEPT_PREFIX) for path in kept)


@_POSIX_ONLY
@_COPIES
def test_a_second_kept_save_in_one_folder_keeps_the_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each kept file has a name of its own, so an earlier one never blocks a later one."""
    texts = iter(["first", "second"])
    for _round in range(2):
        hook = tmp_path / "gate.json"
        hook.unlink(missing_ok=True)
        (tmp_path / "other.json").unlink(missing_ok=True)
        hook, _other, _before = _linked_pair(tmp_path)
        text = next(texts)
        with monkeypatch.context() as mp:
            _stuck_swap_back(mp, lambda h=hook, t=text: _atomic_save(h, t))
            assert sandbox_seals._detach_hard_linked_file(str(hook)) is False
    assert sorted(_kept_beside(tmp_path).values()) == ["first", "second"]


@_POSIX_ONLY
def test_a_hard_linked_agent_spec_is_left_as_it_is(
    hooks: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Only the hooks folders' files are copied; the agents tree keeps the warning."""
    agents = hooks.parent / "agents"
    agents.mkdir()
    spec = agents / "mine.json"
    spec.write_text("{}", encoding="utf-8")
    os.link(spec, hooks.parents[2] / "second-mine.json")
    with caplog.at_level(logging.WARNING, logger="kiro_crew.sandbox"):
        _namespace_plan()
    assert spec.stat().st_nlink == 2
    assert any(
        "stays writable through that name" in r.getMessage() and str(spec) in r.getMessage()
        for r in caplog.records
    )


@_POSIX_ONLY
def test_a_linked_file_inside_an_operator_write_exception_keeps_the_exception(
    hooks: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The linked file is sealed on its own; the exception that holds it stays writable."""
    monkeypatch.setattr(sandbox_tiers, "_READONLY_LAYER_CACHE", {}, raising=False)
    monkeypatch.setattr(sandbox_tiers, "_READONLY_LAYER_WARNED", set(), raising=False)
    drive = hooks.parents[2] / "drive"
    mine = drive / "Users" / "me"
    target = mine / "dotfiles" / "gate.sh"
    target.parent.mkdir(parents=True)
    target.write_text("#!/bin/sh\nexit 2\n", encoding="utf-8")
    (hooks / "gate.sh").symlink_to(target)
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "agent": {
                    "sandbox_readonly_paths": [str(drive)],
                    "sandbox_readonly_exceptions": [str(mine)],
                }
            }
        ),
        encoding="utf-8",
    )
    plan = sandbox._spawn_plan(BACKEND_NAMESPACE, "standard")
    assert plan.operator_writable == (os.path.realpath(mine),)
    assert str(target) in plan.readonly


def _dotfiles_lib(hooks: Path) -> Path:
    """A scripts folder outside the hooks folder, as a dotfiles repo keeps it."""
    lib = hooks.parents[1] / "dotfiles" / "lib"
    (lib / "sub").mkdir(parents=True)
    (lib / "gate.sh").write_text("exit 0\n", encoding="utf-8")
    (lib / "sub" / "deeper.py").write_text("pass\n", encoding="utf-8")
    return lib


def _sealed_under(host: object, root: Path) -> list[str]:
    """The names the plan seals for links (``PlanHost.project_mcp_targets``) in *root*."""
    return [
        t for t in host.project_mcp_targets if t == str(root) or t.startswith(f"{root}{os.sep}")
    ]


@_POSIX_ONLY
def test_a_folder_link_seals_every_file_a_hook_command_runs_through_it(hooks: Path) -> None:
    """``hooks/lib -> ~/dotfiles/lib``: a hook command runs ``~/.kiro/hooks/lib/gate.sh``."""
    lib = _dotfiles_lib(hooks)
    (hooks / "lib").symlink_to(lib)
    plan, host, profile = _plans()
    # The whole folder is sealed, so the agent can neither change a script nor add one.
    assert str(lib) in plan.readonly  # Linux seal
    assert f'(deny file-write* (subpath "{lib}"))' in profile  # Seatbelt seal
    # It cannot be moved aside to free the sealed name for a planted folder.
    assert str(lib.parent) in host.project_ancestor_guards


@_POSIX_ONLY
def test_a_folder_link_under_a_subfolder_of_the_hooks_folder_is_followed(hooks: Path) -> None:
    lib = _dotfiles_lib(hooks)
    (hooks / "team").mkdir()
    (hooks / "team" / "lib").symlink_to(lib)
    (hooks / "team" / "gate.sh").symlink_to(lib / "gate.sh")
    plan, host, profile = _plans()
    # The folder is sealed whole, which seals the file the other link reaches in it.
    assert _sealed_under(host, hooks.parents[1]) == [str(lib)]
    assert str(lib) in plan.readonly
    assert f'(deny file-write* (subpath "{lib}"))' in profile


@_POSIX_ONLY
def test_a_link_inside_a_linked_folder_is_followed_and_pinned(hooks: Path) -> None:
    home = hooks.parents[1]
    lib = _dotfiles_lib(hooks)
    shared = home / "shared"
    shared.mkdir()
    (shared / "common.sh").write_text("exit 0\n", encoding="utf-8")
    (lib / "common").symlink_to(shared)
    (hooks / "lib").symlink_to(lib)
    plan, host, profile = _plans()
    assert set(_sealed_under(host, home)) == {str(lib), str(shared)}
    # ``lib/common`` is a name in the sealed ``lib``, so the agent cannot re-point it.
    for folder in (lib, shared):
        assert str(folder) in plan.readonly
        assert f'(deny file-write* (subpath "{folder}"))' in profile


@_POSIX_ONLY
def test_a_file_link_inside_a_linked_folder_seals_the_file_it_reaches(hooks: Path) -> None:
    home = hooks.parents[1]
    lib = _dotfiles_lib(hooks)
    target = home / "elsewhere" / "common.sh"
    target.parent.mkdir()
    target.write_text("exit 0\n", encoding="utf-8")
    (lib / "common.sh").symlink_to(target)
    (hooks / "lib").symlink_to(lib)
    plan, host, profile = _plans()
    assert set(_sealed_under(host, home)) == {str(lib), str(target)}
    assert str(target) in plan.readonly
    assert f'(deny file-write* (literal "{target}"))' in profile


@_POSIX_ONLY
def test_a_folder_link_loop_ends_and_seals_what_it_reaches(hooks: Path) -> None:
    lib = _dotfiles_lib(hooks)
    (lib / "again").symlink_to(lib)
    (lib / "sub" / "up").symlink_to(lib)
    (hooks / "lib").symlink_to(lib)
    plan, host, profile = _plans()
    assert _sealed_under(host, hooks.parents[1]) == [str(lib)]
    # Both loop links are names in the sealed ``lib``, so neither can be re-pointed.
    assert str(lib) in plan.readonly
    assert f'(deny file-write* (subpath "{lib}"))' in profile


@_POSIX_ONLY
def test_a_folder_link_to_a_folder_the_hooks_folder_is_in_is_logged_not_sealed(
    hooks: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Sealing every file under the home would break the person's own sandboxed work."""
    home = hooks.parents[1]
    (home / "notes.txt").write_text("x", encoding="utf-8")
    (hooks / "home").symlink_to(home)
    with caplog.at_level(logging.WARNING):
        plan, host, profile = _plans()
    assert _sealed_under(host, home) == []
    assert str(home) not in plan.readonly
    assert f'(deny file-write* (subpath "{home}"))' not in profile
    assert any(
        "holds a hooks folder" in r.getMessage() and "nothing in it" in r.getMessage()
        for r in caplog.records
    )


@_POSIX_ONLY
def test_a_dangling_folder_link_is_logged_and_its_missing_target_denied(
    hooks: Path, caplog: pytest.LogCaptureFixture
) -> None:
    missing = hooks.parents[1] / "dotfiles" / "gone"
    missing.parent.mkdir()
    (hooks / "lib").symlink_to(missing)
    with caplog.at_level(logging.WARNING):
        _, _, profile = _plans()
    assert f'(deny file-write* (literal "{missing}"))' in profile
    assert any(
        "does not exist" in r.getMessage() and str(missing) in r.getMessage()
        for r in caplog.records
    )
    assert not missing.exists()


@_POSIX_ONLY
def test_a_plain_script_in_a_subfolder_of_the_hooks_folder_adds_nothing(hooks: Path) -> None:
    """The folder's own seal covers it: nothing is listed, so nothing more is sealed."""
    (hooks / "gate.json").write_text("{}", encoding="utf-8")
    _, before, _ = _plans()
    (hooks / "lib").mkdir()
    (hooks / "lib" / "gate.sh").write_text("exit 0\n", encoding="utf-8")
    _, host, _ = _plans()
    assert _sealed_under(host, hooks.parents[1]) == []
    assert host.project_ancestor_guards == before.project_ancestor_guards


@_POSIX_ONLY
def test_a_folder_link_to_a_shared_system_folder_is_logged_not_sealed(
    hooks: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A folder the agent cannot rename, such as ``/tmp``, is every process's to write."""
    shared = hooks.parents[2] / "shared-tmp"
    shared.mkdir()
    (hooks / "tmp").symlink_to(shared)
    can_rename = sandbox._caller_can_rename
    # As if root owned the folder ``shared-tmp`` sits in.
    monkeypatch.setattr(
        sandbox,
        "_caller_can_rename",
        lambda path, uid: path != str(shared) and can_rename(path, uid),
    )
    with caplog.at_level(logging.WARNING):
        plan, host, profile = _plans()
    assert _sealed_under(host, hooks.parents[2]) == []
    assert str(shared) not in plan.readonly
    assert f'(deny file-write* (subpath "{shared}"))' not in profile
    assert any("shared system folder" in r.getMessage() for r in caplog.records)


@_POSIX_ONLY
@pytest.mark.parametrize("reached", ["crew data home", "other hooks folder"])
def test_a_folder_link_to_a_folder_holding_crew_state_is_logged_not_sealed(
    hooks: Path, reached: str, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sealing the crew data home, or a KIRO_HOME holding hooks, would break the session."""
    kiro_home = hooks.parents[1] / "kiro-home"
    (kiro_home / "hooks").mkdir(parents=True)
    # kiro-cli reads the hooks folder beside its agents tree, as under ``KIRO_HOME``.
    monkeypatch.setattr(sandbox, "kiro_agents_dir", lambda: kiro_home / "agents")
    crew = hooks.parent / "crew"
    target = crew if reached == "crew data home" else kiro_home
    (hooks / "c").symlink_to(target)
    with caplog.at_level(logging.WARNING):
        _, host, profile = _plans()
    assert _sealed_under(host, target) == []
    assert f'(deny file-write* (subpath "{target}"))' not in profile
    assert any("crew data home" in r.getMessage() for r in caplog.records)


@_POSIX_ONLY
def test_an_unchanged_dangling_hook_link_warns_once_across_plan_builds(
    hooks: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Every chat, cron and subagent spawn builds a plan; the person reads one warning."""
    missing = hooks.parents[2] / "gone" / "gate.json"
    missing.parent.mkdir()
    (hooks / "gate.json").symlink_to(missing)
    with caplog.at_level(logging.DEBUG, logger="kiro_crew.sandbox"):
        for _ in range(3):
            _namespace_plan()
    said = [r for r in caplog.records if "does not exist" in r.getMessage()]
    assert [r.levelno for r in said] == [logging.WARNING, logging.DEBUG, logging.DEBUG]


@_POSIX_ONLY
def test_a_second_dangling_hook_link_still_warns(
    hooks: Path, caplog: pytest.LogCaptureFixture
) -> None:
    gone = hooks.parents[2] / "gone"
    gone.mkdir()
    (hooks / "a.json").symlink_to(gone / "a.json")
    _namespace_plan()
    (hooks / "b.json").symlink_to(gone / "b.json")
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        _namespace_plan()
    warned = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(str(gone / "b.json") in m for m in warned)
    assert not any(str(gone / "a.json") in m for m in warned)


@_POSIX_ONLY
@pytest.mark.parametrize(
    ("cause", "says"),
    [("missing", "does not exist"), ("loop", "loops"), ("device", "not a file")],
)
def test_a_hook_link_warning_names_its_own_cause(
    hooks: Path, cause: str, says: str, caplog: pytest.LogCaptureFixture
) -> None:
    home = hooks.parents[1]
    end = {"missing": home / "gone.json", "device": Path("/dev/null")}
    if cause == "loop":
        _hook_loop(hooks)
    else:
        middle = home / "dotfiles" / "gate.json"
        middle.parent.mkdir()
        middle.symlink_to(end[cause])
        (hooks / "gate.json").symlink_to(middle)
    with caplog.at_level(logging.WARNING):
        _namespace_plan()
    warned = [r.getMessage() for r in caplog.records if " links to " in r.getMessage()]
    assert warned
    assert all(says in m for m in warned)
    others = {"does not exist", "loops", "not a file"} - {says}
    assert not any(other in m for m in warned for other in others)


@_POSIX_ONLY
def test_a_skipped_hook_link_target_is_not_logged_as_a_project_mcp_file(
    hooks: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (hooks / "gate.json").symlink_to("/dev/null")
    with caplog.at_level(logging.INFO):
        _namespace_plan()
    skipped = [r.getMessage() for r in caplog.records if "skipping" in r.getMessage()]
    assert skipped
    assert not any("project MCP" in m for m in skipped)


@_POSIX_ONLY
def test_a_hook_link_through_a_file_on_the_way_says_so(
    hooks: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """``current/../gate.json`` after ``current`` became a file: the target exists."""
    dotfiles = hooks.parents[1] / "dotfiles"
    dotfiles.mkdir()
    (dotfiles / "current").write_text("not a folder", encoding="utf-8")
    (dotfiles / "gate.json").write_text("{}", encoding="utf-8")
    (hooks / "gate.json").symlink_to(f"{dotfiles}/current/../gate.json")
    with caplog.at_level(logging.WARNING, logger="kiro_crew.sandbox"):
        _namespace_plan()
    warned = [r.getMessage() for r in caplog.records if " links to " in r.getMessage()]
    assert warned
    assert all("not a folder" in m for m in warned)
    assert not any("does not exist" in m for m in warned)


@_POSIX_ONLY
def test_a_hook_link_warning_the_log_level_hid_is_shown_once_it_allows(
    hooks: Path, caplog: pytest.LogCaptureFixture
) -> None:
    missing = hooks.parents[2] / "gone" / "gate.json"
    missing.parent.mkdir()
    (hooks / "gate.json").symlink_to(missing)
    with caplog.at_level(logging.ERROR, logger="kiro_crew.sandbox"):
        _namespace_plan()
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="kiro_crew.sandbox"):
        _namespace_plan()
    assert any(
        r.levelno == logging.WARNING and "does not exist" in r.getMessage() for r in caplog.records
    )


@_POSIX_ONLY
def test_two_links_the_display_cuts_to_one_text_warn_apart(
    hooks: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The log cuts a long path; two targets that share the shown prefix still warn apart."""
    # Cut at 40 characters so short test paths share the shown prefix, as two paths past
    # the real 2,000-character cut do (such a path cannot exist on macOS).
    monkeypatch.setattr(terminal_safe, "_TERMINAL_TEXT_MAX", 40)
    deep = hooks.parents[2] / "dotfiles" / ("d" * 60)
    deep.mkdir(parents=True)
    for name in ("a.json", "b.json"):
        target = deep / name
        target.write_text("{}", encoding="utf-8")
        os.link(target, hooks.parents[2] / f"second-{name}")
        (hooks / name).symlink_to(target)
    with caplog.at_level(logging.WARNING, logger="kiro_crew.sandbox"):
        _namespace_plan()
    hard = [
        r
        for r in caplog.records
        if r.name == "kiro_crew.sandbox" and "another hard link" in r.getMessage()
    ]
    assert len(hard) == 2
    assert hard[0].getMessage() == hard[1].getMessage()  # the display alone cannot tell


def test_the_link_warning_record_keeps_only_the_most_recent(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A link repointed on every update cannot grow the record without bound."""
    with caplog.at_level(logging.WARNING, logger="kiro_crew.sandbox"):
        for n in range(sandbox_seals._LINK_WARNED_MAX + 1):
            sandbox._warn_link_once("%s links to a gone revision", f"/home/me/rev{n}")
        assert len(sandbox_seals._LINK_WARNED) == sandbox_seals._LINK_WARNED_MAX
        caplog.clear()
        sandbox._warn_link_once("%s links to a gone revision", "/home/me/rev0")
    assert [r.levelno for r in caplog.records if r.name == "kiro_crew.sandbox"] == [logging.WARNING]
