"""On a WSL host the kept profile answer is the newest /mnt/c/Users listing's.

A check that publishes after a later listing was published answers with that later one, so
a slow check never puts back a profile's old folder, and a users folder that went missing
leaves no profile from before for a later failed listing to fall back on.
"""

from __future__ import annotations

import errno
import os
import sys
import threading
from pathlib import Path

import pytest
from test_wsl_windows_profile_floor import _wsl_profile

from kiro_crew import security
from kiro_crew.security import paths as security_paths
from kiro_crew.testing.wait import FALLBACK_TIMEOUT_SECS

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="WSL paths are POSIX")


@pytest.mark.parametrize(
    "newer_first",
    [
        pytest.param(True, id="newer-publishes-first"),
        pytest.param(False, id="older-publishes-first"),
    ],
)
def test_the_newest_listing_s_answer_is_kept_whichever_check_publishes_last(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, newer_first: bool
) -> None:
    users = _wsl_profile(monkeypatch, tmp_path).parent
    old, new = tmp_path / "D" / "alice", tmp_path / "E" / "alice"
    old.mkdir(parents=True)
    new.mkdir(parents=True)
    link = users / "alice"
    os.symlink(old, link)
    real = security_paths._wsl_users_folders
    entered, gate = threading.Event(), threading.Event()

    def _first_held() -> dict[str, frozenset[int] | None]:
        if not entered.is_set():  # the bounded check's read; the inline check's runs at once
            entered.set()
            assert gate.wait(FALLBACK_TIMEOUT_SECS)
        return real()

    monkeypatch.setattr(security_paths, "_wsl_users_folders", _first_held, raising=False)
    monkeypatch.setattr(
        security_paths,
        "_PATH_RESOLVE_REBUILD_TIMEOUT_SECS",
        3600.0,  # flake-ok: never waited on; it only has to outlast the bounded join
    )
    leaf = os.path.realpath(new / ".aws" / "credentials")
    bounded: list[str | None] = []
    checker = threading.Thread(target=lambda: bounded.append(security.sensitive_path_refusal(leaf)))
    try:
        checker.start()
        assert entered.wait(FALLBACK_TIMEOUT_SECS)
        # The check sets both slots under this lock before it waits on either.
        with security_paths._WSL_LISTING_LOCK:
            listing = security_paths._wsl_listing[(str(users), None)][0]
        listing.result(FALLBACK_TIMEOUT_SECS)  # its listing still sees the old folder
        link.unlink()
        os.symlink(new, link)
        if not newer_first:
            gate.set()
            checker.join(FALLBACK_TIMEOUT_SECS)
        assert security.is_sensitive_resolved_path(leaf) is True  # lists the new folder
    finally:
        gate.set()
        if checker.ident is not None:
            checker.join(FALLBACK_TIMEOUT_SECS)
    assert not checker.is_alive()
    kept = security_paths._wsl_answered[0]
    assert kept is not None
    assert (str(link), os.path.realpath(new)) in kept[1][0]
    assert (str(link), os.path.realpath(old)) not in kept[1][0]
    (answer,) = bounded
    if newer_first:  # the newer answer it found published decides it
        assert answer is not None and not security.is_unverifiable_path_refusal(answer)
    else:  # it answered before the profile moved
        assert answer is None


def test_a_users_folder_that_went_missing_gives_no_old_profile_to_a_later_failed_listing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    profile = _wsl_profile(monkeypatch, tmp_path)
    users = profile.parent
    assert (str(profile), str(profile)) in security_paths._wsl_windows_profiles()[0]
    away = users.rename(tmp_path / "Away")  # rename-ok: the test takes the folder away
    assert security_paths._wsl_windows_profiles()[0] == ()
    away.rename(users)  # rename-ok: the test puts the folder back
    listed = security_paths._profiles_under

    def _fails(folder: str, devs: frozenset[int] | None) -> tuple[tuple[str, str], ...]:
        if folder == str(users):  # a remount whose folder cannot be listed
            raise OSError(errno.EIO, "Input/output error", folder)
        return listed(folder, devs)

    monkeypatch.setattr(security_paths, "_profiles_under", _fails, raising=False)
    # Its last listing is the empty one, not the profiles from before it went missing.
    assert security_paths._wsl_windows_profiles()[0] == ()
