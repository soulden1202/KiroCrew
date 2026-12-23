"""The rows and header of the startup skill index.

Most skills sit under one root as ``<root>/<key>/SKILL.md``. Their rows lead with the KEY,
because the key is what ``skill_search`` loads: a row that shows a name and a file path
makes the model pass the path as the key, get refused, and spend another call on the file.
The header states the root once, so the file stays one call away where ``skill_search`` is
deferred behind a tool search or left out of the agent's tools, and for a skill that
ships scripts.

Any other skill (a package's skill an agent maps, a trusted project's skill) keeps its name
and ends with how to load it. Its key carries a digest that says nothing to the model and
would cost a large mapped catalog rows.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Sequence
from pathlib import Path, PurePosixPath
from typing import Any


def _root_of(skill: dict[str, Any]) -> str | None:
    """The directory *skill*'s key is relative to, or None when its path is not that shape."""
    if skill.get("confine_root"):
        return None
    path = Path(str(skill["path"]))
    key_parts = PurePosixPath(str(skill["key"])).parts
    depth = len(key_parts)
    if path.name != "SKILL.md" or path.parent.parts[-depth:] != key_parts:
        return None
    return str(path.parents[depth])


def shared_root(skills: Sequence[dict[str, Any]]) -> str | None:
    """The root most of *skills* sit under, or None when no two share one."""
    counts = Counter(root for skill in skills if (root := _root_of(skill)) is not None)
    if not counts:
        return None
    # Equal counts fall back to the path, so the header does not depend on row order.
    root, count = min(counts.items(), key=lambda item: (-item[1], item[0]))
    return root if count > 1 else None


def header(root: str | None) -> str:
    """The index's instructions; *root* is what :func:`shared_root` returned."""
    if root is None:
        load = (
            "Rows are `name: when to use it -> how to load it`. Before acting on a request "
            "that matches a row, load it and follow it. "
        )
    else:
        load = (
            "Rows are `key: when to use it`. Before acting on a request that matches a row, "
            "load it and follow it: skill_search(action='read', key='<key>') when that tool is "
            f"already loaded, otherwise read `{Path(root, '<key>', 'SKILL.md')}`. A row that "
            "ends in `-> ...` loads that way instead. "
        )
    return (
        f"## Available Skills\n\n{load}Run scripts from the skill's directory. "
        "skill_search(query) searches full text; skill_search(action='list') pages through all.\n\n"
    )


def row(skill: dict[str, Any], root: str | None, short_desc: Callable[[str], str]) -> str:
    """One index line for *skill*, ending in a load hint where the header does not cover it."""
    key, name = str(skill["key"]), str(skill["name"])
    description = short_desc(skill["description"])
    if root is not None and _root_of(skill) == root:
        shown = "" if name == PurePosixPath(key).name else f" ({name})"
        return f"- **{key}**{shown}: {description}"
    # A checkout's path is never offered: a direct read would skip the trust gate.
    # Spelled as a read: a bare argument is a search, which can miss the skill it names.
    load = (
        f"skill_search(action='read', key={key!r})"
        if skill.get("confine_root")
        else f"`{skill['path']}`"
    )
    return f"- **{name}**: {description} -> {load}"
