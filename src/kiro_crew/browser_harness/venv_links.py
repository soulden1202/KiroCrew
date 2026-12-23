"""Creating a venv on a data home that cannot hold symlinks (FAT, exFAT).

``python -m venv`` links the interpreter and copies it when the link is refused, but on
64-bit POSIX other than macOS it also links ``lib64`` to ``lib`` with no fallback, so it
fails there every time. It leaves a ``lib64`` that already exists alone, so an empty
directory of that name lets the same command finish. The venv stays where it always is,
under a sealed crew-home leaf: anywhere else a sandboxed process could rewrite the
interpreter the gateway runs. A platform library directory that is really ``lib64`` works
too, since ``site`` adds both.

Shared by the Browser Harness installer and the Strands environment job.
"""

from __future__ import annotations

import errno
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path

#: What ``symlink()`` answers where the filesystem has no symlinks. Any other error
#: (a full disk, no write permission) is left for ``venv`` itself to report.
_NO_SYMLINK_ERRNOS = frozenset({errno.EPERM, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP})


def _venv_links_lib64() -> bool:
    """The condition under which the standard library's ``venv`` makes ``lib64`` a link."""
    return sys.maxsize > 2**32 and os.name == "posix" and sys.platform != "darwin"


def _refuses_symlinks(directory: Path) -> bool:
    """Whether *directory*'s filesystem has no symlinks, by trying to make one."""
    try:
        with tempfile.TemporaryDirectory(prefix=".link-probe-", dir=directory) as probe:
            os.symlink("lib", os.path.join(probe, "lib64"))
    except OSError as exc:
        return exc.errno in _NO_SYMLINK_ERRNOS
    return False


def fresh_venv_args(venv: Path) -> list[str]:
    """The ``python -m venv`` options that make *venv* anew; its parent must exist.

    ``["--clear"]``, except where the ``lib64`` link would be refused: there *venv* is
    emptied here and given a plain ``lib64`` directory, which ``--clear`` would delete.
    Like ``--clear``, it keeps *venv* itself, which can be a mount point.
    Raises :class:`OSError` when that cannot be done. Blocking.
    """
    exists = venv.is_dir()
    if not _venv_links_lib64() or not _refuses_symlinks(venv if exists else venv.parent):
        return ["--clear"]
    for entry in list(venv.iterdir()) if exists else ():
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    (venv / "lib64").mkdir(parents=True)
    return []


def copied_python_base_missing(venv: Path) -> bool:
    """Whether a POSIX *venv* holds a COPY of an interpreter whose base Python is gone.

    A linked ``bin/python`` dangles when its base Python is removed; a copy stays a file
    but cannot start. ``pyvenv.cfg`` names the base as ``executable`` (links resolved)
    and its folder as ``home``. Unreadable, or without ``executable``: not missing.
    """
    try:
        # ``lstat``: a regular file here is a copy, and a link is not one.
        if not stat.S_ISREG(os.lstat(venv / "bin" / "python").st_mode):
            return False
        lines = (venv / "pyvenv.cfg").read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError):
        return False
    config = {key.strip(): value.strip() for key, _, value in (ln.partition("=") for ln in lines)}
    base = config.get("executable", "")
    if not base or os.path.isfile(base):
        return False
    # An upgrade in place can move the resolved path while ``home`` still serves it.
    home = config.get("home", "")
    return not (home and os.path.isfile(os.path.join(home, os.path.basename(base))))
