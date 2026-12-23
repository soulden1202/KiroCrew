"""App skills on a data home that refuses symlinks (FAT, exFAT on Linux): marked copies."""

from __future__ import annotations

import errno
import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from app_bridges_helpers import app_env_fixture  # noqa: F401
from app_bridges_helpers import _make_app_source

from kiro_crew import platform_compat
from kiro_crew.apps import bridges
from kiro_crew.apps.bridges import _deregister_skills, _register_skills, reconcile_app_skills
from kiro_crew.apps.manager import APP_MANIFEST_FILENAME, install_app
from kiro_crew.apps.manifest import AppManifest, Containment
from kiro_crew.atomic_write import rename_with_retry
from kiro_crew.constants import APP_SKILL_COPY_MARKER
from kiro_crew.dashboard.handlers import prompts, skill_budget
from kiro_crew.skills import SkillsLoader

APP = "test-app"
_make_link = platform_compat.symlink_or_junction  # the real one, before any test patches it


def _refuse_links(monkeypatch: pytest.MonkeyPatch, code: int = errno.EPERM) -> None:
    def refused(_target: str, link: str) -> None:
        raise OSError(code, os.strerror(code), link)

    monkeypatch.setattr(platform_compat, "symlink_or_junction", refused)


@pytest.fixture
def app_root(tmp_path, app_env, monkeypatch) -> Path:
    """The installed app, in a data home that refuses links."""
    install_app(_make_app_source(tmp_path))
    _refuse_links(monkeypatch)
    return app_env["home"] / "apps" / APP


@pytest.fixture
def copy(app_env) -> Path:
    """Where the app's one skill is copied to."""
    return app_env["home"] / "skills" / APP / "my-skill"


def _register(app_root: Path, left_out: list[str] | None = None) -> list[str]:
    manifest = AppManifest.from_json_file(app_root / APP_MANIFEST_FILENAME)
    return _register_skills(APP, manifest, app_root, left_out=left_out)


def _declare(app_root: Path, *skills: str) -> None:
    path = app_root / APP_MANIFEST_FILENAME
    path.write_text(json.dumps({**json.loads(path.read_text()), "skills": list(skills)}))


def _listed(copy: Path) -> dict[str, dict[str, str]]:
    return json.loads((copy.parents[1] / ".app-skill-links.json").read_text())["links"]


def test_a_refused_link_registers_a_marked_copy(app_root, copy) -> None:
    left_out: list[str] = []
    assert _register(app_root, left_out) == [f"{APP}/my-skill"]
    assert left_out == []
    assert not platform_compat.is_link_or_junction(copy)
    assert (copy / "SKILL.md").read_text().startswith("# My Skill")
    assert (copy / APP_SKILL_COPY_MARKER).is_file()
    # One entry only: a second copy would list the skill twice.
    assert not (copy.parents[1] / "my-skill").exists()
    assert _listed(copy) == {f"{APP}/my-skill": {"app": APP}}


def test_reconcile_refreshes_the_copy_and_sweeps_a_dropped_skill(app_root, copy) -> None:
    _register(app_root)
    (app_root / "skills" / "my-skill" / "SKILL.md").write_text("# Second version")
    (copy / "gone.md").write_text("not in the app any more")

    assert reconcile_app_skills(APP) == [f"{APP}/my-skill"]
    assert (copy / "SKILL.md").read_text() == "# Second version"
    assert not (copy / "gone.md").exists()

    rename_with_retry(app_root / "skills" / "my-skill", app_root / "skills" / "renamed")
    _declare(app_root, "skills/renamed")

    assert reconcile_app_skills(APP) == [f"{APP}/renamed"]
    assert [entry.name for entry in copy.parent.iterdir()] == ["renamed"]


def test_a_copy_goes_with_its_source_but_not_with_a_failed_check(
    app_root, copy, monkeypatch
) -> None:
    _register(app_root)
    shutil.rmtree(app_root / "skills" / "my-skill")

    with monkeypatch.context() as patched:
        patched.setattr(bridges, "contained_in_screened_root", lambda *_a: Containment.UNCHECKED)
        assert _register(app_root) == []
    assert copy.is_dir()

    assert reconcile_app_skills(APP) == []
    assert not copy.exists()


def test_deregister_removes_the_copy_and_keeps_an_unmarked_folder(app_root, copy) -> None:
    # "auto" is reserved in the skills root only: the app's own copy of it goes too.
    shutil.copytree(app_root / "skills" / "my-skill", app_root / "skills" / "auto")
    _declare(app_root, "skills/my-skill", "skills/auto")
    assert _register(app_root) == [f"{APP}/my-skill", f"{APP}/auto"]
    (copy.parent / "sops").mkdir()

    assert _deregister_skills(APP) == 1

    assert [entry.name for entry in copy.parent.iterdir()] == ["sops"]
    assert (app_root / "skills" / "my-skill" / "SKILL.md").is_file()
    assert _listed(copy) == {}


def test_a_link_inside_the_skill_is_not_followed(tmp_path, app_root, copy) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private.txt").write_text("not the app's")
    _make_link(outside, app_root / "skills" / "my-skill" / "linked")

    assert _register(app_root) == [f"{APP}/my-skill"]

    assert sorted(entry.name for entry in copy.iterdir()) == [APP_SKILL_COPY_MARKER, "SKILL.md"]


def test_a_copy_that_fails_is_left_out_and_leaves_nothing(app_root, copy, monkeypatch) -> None:
    def full(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(shutil, "copytree", full)
    left_out: list[str] = []

    assert _register(app_root, left_out) == []
    assert left_out == [
        "skill 'skills/my-skill' was not registered: the copy failed (No space left on device)"
    ]
    assert not copy.exists()


def test_another_link_error_is_not_copied_around(app_root, copy, monkeypatch) -> None:
    _refuse_links(monkeypatch, errno.EACCES)
    left_out: list[str] = []
    assert _register(app_root, left_out) == []
    assert "the link failed" in left_out[0]
    assert not copy.exists()


def test_the_copy_is_the_apps_skill_not_the_users(app_root, copy) -> None:
    _register(app_root)
    loader = SkillsLoader(install_builtins=False)
    try:
        # A skill nested in the declared one is the app's too.
        for key in ("my-skill", "my-skill/child"):
            skill_file = copy.parent / key / "SKILL.md"
            row = {"key": f"{APP}/{key}", "path": str(skill_file)}
            assert loader._is_user_authored(row) is False
            assert skill_budget._origin(loader, row["key"], skill_file, None) == "app"
        (copy / APP_SKILL_COPY_MARKER).unlink()
        assert loader._is_user_authored(row) is True
    finally:
        loader.close()


@pytest.mark.asyncio
async def test_the_dashboard_refuses_to_change_a_copy(app_root, copy, monkeypatch) -> None:
    _register(app_root)
    before = (copy / "SKILL.md").read_bytes()
    monkeypatch.setattr(prompts, "is_owner_dashboard_request", lambda _request: True)
    loader = SkillsLoader(install_builtins=False)

    async def body() -> dict[str, str]:
        return {"name": f"{APP}/my-skill/child", "content": "# Mine"}  # the name is POST's

    request = SimpleNamespace(
        match_info={"name": f"{APP}/my-skill"},
        app={"state": SimpleNamespace(context_builder=SimpleNamespace(skills=loader))},
        json=body,
    )
    try:
        detail, create = prompts.api_skill_detail, prompts.api_skills_create
        for request.method, handler in (("PUT", detail), ("DELETE", detail), ("POST", create)):
            response = await handler(request)
            answer = json.loads(response.body)
            assert (response.status, answer["code"]) == (409, "app_skill_copy")
            assert "the app's own folder" in answer["error"]
        assert loader.set_inject_on_trigger(f"{APP}/my-skill", False) is False
    finally:
        loader.close()
    assert (copy / "SKILL.md").read_bytes() == before
    assert not (copy / "child").exists()
