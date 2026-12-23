"""The startup skill index names the key ``skill_search`` loads, and every file stays reachable.

An agent loads a skill by key through ``skill_search``, or by path when its tools leave
``skill_search`` out (a custom agent without Crew's own MCP server). The index has to
serve both from one row, without repeating the same directory on every line.
"""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

import pytest

from kiro_crew import skill_runtime
from kiro_crew.skills import SkillsLoader

_ROW = re.compile(r"^- \*\*(?P<key>[^*]+)\*\*(?: \([^)]*\))?: .*?(?: -> `(?P<path>[^`]+)`)?$")


def _write(root: Path, key: str, *, name: str | None = None) -> Path:
    path = root / key / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nname: {name or PurePosixPath(key).name}\ndescription: Use for {key}.\n---\nbody of {key}\n",
        encoding="utf-8",
    )
    return path


def _rows(text: str) -> dict[str, str | None]:
    """``{key: own path or None}`` for every row of a rendered index."""
    return {m["key"]: m["path"] for line in text.splitlines() if (m := _ROW.match(line))}


def _root_in(text: str) -> str:
    found = re.search(r"`([^`]+)<key>[/\\\\]SKILL\.md`", text)
    assert found, text
    return found[1]


@pytest.fixture
def loader(tmp_path, opened) -> SkillsLoader:
    skills = tmp_path / "skills"
    for key in ("alpha", "beta", "team/nested"):
        _write(skills, key)
    _write(skills, "folder-name", name="display-name")
    return opened(SkillsLoader(skills_path=skills, install_builtins=False))


def test_every_row_leads_with_a_key_the_reader_accepts(loader):
    rows = _rows(loader.get_context(budget=6000))
    assert set(rows) == {"alpha", "beta", "team/nested", "folder-name"}
    for key in rows:
        assert f"body of {key}" in (loader.read_scoped_skill(key) or "")


def test_every_row_resolves_to_its_file_without_skill_search(loader):
    """An agent with file tools only: the stated root plus the key, or the row's own path."""
    text = loader.get_context(budget=6000)
    root = _root_in(text)
    for key, own in _rows(text).items():
        path = Path(own) if own else Path(root, key, "SKILL.md")
        assert f"body of {key}" in path.read_text(encoding="utf-8")


def test_the_shared_directory_is_written_once(loader, tmp_path):
    assert loader.get_context(budget=6000).count(str(tmp_path / "skills")) == 1


def test_a_display_name_that_differs_from_the_key_is_kept(loader):
    assert "- **folder-name** (display-name): " in loader.get_context(budget=6000)


def test_a_skill_whose_key_the_reader_refuses_keeps_its_own_path(tmp_path, opened):
    skills = tmp_path / "skills"
    dotted = _write(skills, "release-1..2")
    for key in ("alpha", "beta"):
        _write(skills, key)
    loader = opened(SkillsLoader(skills_path=skills, install_builtins=False))
    own = _rows(loader.get_context(budget=6000))
    assert own == {"release-1..2": str(dotted), "alpha": None, "beta": None}
    for key, path in own.items():
        assert (loader.read_scoped_skill(key) is None) == (path is not None)


def test_a_key_two_roots_hold_is_listed_once_for_the_copy_the_reader_opens(
    tmp_path, opened, monkeypatch
):
    """The later root's copy never gets a row, even when that root is the shared one, so no
    row can describe one skill while its key reads another."""
    skills, library = tmp_path / "skills", tmp_path / "library"
    first = _write(skills, "tool")
    for key in ("tool", "one", "two"):
        _write(library, key)
    (library / "tool" / "SKILL.md").write_text(
        "---\nname: tool\ndescription: Another skill.\n---\nother body\n", encoding="utf-8"
    )
    loader = opened(SkillsLoader(skills_path=skills, install_builtins=False))
    monkeypatch.setattr(loader, "_extra_paths", [library])
    loader._invalidate_iter_cache()
    text = loader.get_context(budget=6000)
    assert Path(_root_in(text)) == library
    assert _rows(text) == {"tool": str(first), "one": None, "two": None}
    assert text.count("**tool**") == 1 and "Another skill." not in text
    assert "body of tool" in (loader.read_scoped_skill("tool") or "")


def test_a_mapped_skill_outside_the_shared_root_keeps_its_own_path(loader, tmp_path):
    outside = _write(tmp_path / "elsewhere", "outside")
    text = loader.get_context(
        budget=6000,
        only=[str(tmp_path / "skills" / "*" / "SKILL.md"), str(outside)],
    )
    own = {key: path for key, path in _rows(text).items() if path}
    assert own == {"outside": str(outside)}


def _skill(key: str, path: str, **extra: object) -> dict:
    return {"key": key, "name": key, "description": "d", "path": path, **extra}


def test_a_lone_skill_keeps_its_path_on_the_row(tmp_path):
    skill = _skill("only", str(tmp_path / "only" / "SKILL.md"))
    root = skill_runtime.index_rows.shared_root([skill])
    assert root is None
    assert str(tmp_path) not in skill_runtime.index_rows.header(root)
    assert skill_runtime.index_rows.row(skill, root, str) == f"- **only**: d -> `{skill['path']}`"


def test_a_mapped_catalog_costs_no_more_than_names_and_paths(tmp_path):
    """An agent package maps skills whose keys carry a digest: showing those keys would
    push rows out of a large catalog, and the agent may have no tool that reads them."""
    skills = []
    for n in range(3):
        path = str(tmp_path / "pkg" / f"tool-{n}" / "SKILL.md")
        skills.append({**_skill(f"mapped/{n:016x}/tool-{n}", path), "name": f"tool-{n}"})
    root = skill_runtime.index_rows.shared_root(skills)
    assert root is None
    assert "key='<key>'" not in skill_runtime.index_rows.header(root)
    for skill in skills:
        line = skill_runtime.index_rows.row(skill, root, str)
        assert line == f"- **{skill['name']}**: d -> `{skill['path']}`"


def test_equal_roots_do_not_depend_on_row_order(tmp_path):
    skills = [
        _skill(key, str(tmp_path / root / key / "SKILL.md"))
        for root, key in (("b", "one"), ("a", "two"), ("b", "three"), ("a", "four"))
    ]
    assert skill_runtime.index_rows.shared_root(skills) == str(tmp_path / "a")
    assert skill_runtime.index_rows.shared_root(skills[::-1]) == str(tmp_path / "a")


def test_a_checkout_skill_never_shows_a_path(tmp_path):
    """A direct read of a project file would skip the trust gate."""
    project = str(tmp_path / "checkout")
    skills = [
        _skill(key, str(Path(project, key, "SKILL.md")), confine_root=project)
        for key in ("one", "two")
    ]
    root = skill_runtime.index_rows.shared_root(skills)
    assert root is None
    for skill in skills:
        line = skill_runtime.index_rows.row(skill, root, str)
        assert project not in line
        assert line.endswith(f"-> skill_search(action='read', key='{skill['key']}')")
