"""The commits of a local checkout that a host's clone of the checkout's upstream lacks.

``ctx.hosts.pod(..., "up")`` runs a pod of a commit that is usually not pushed
anywhere, so the host cannot fetch it. :func:`build` finds the checkout's upstream
(:func:`upstream`: the remote it tracks, its URL and its default branch, from its own git
config) and packs, in memory, a bundle of ``HEAD --not refs/remotes/<upstream>/<branch>``:
only the commits that branch lacks, which the host fetches from the upstream itself
(``cloud/host_pod_job.py``). When there are none, there is nothing to send and the host
fetches the commit from the upstream. A checkout of the public repository has the public
repository and ``main`` as its upstream, whatever its remote is called.

The bundle is written here, not by ``git bundle create``, so that a partial clone
(``clone --filter=blob:none``) can be shipped with lazy fetching off, as
``git_command_env`` keeps it. :func:`build` writes the v2 bundle header (``# v2 git
bundle``, one ``-<oid>`` line per boundary commit, ``<oid> HEAD``) and packs ``pack-objects
--revs --missing=allow-promisor``. It packs a thin pack first, whose changed files are
deltas against their versions at the boundary, which the host has or fetches from the
public repository while it indexes the pack (``fetch --fix-thin`` in a partial clone). When
the checkout lacks one of those versions, the thin pack fails and :func:`build` packs a
whole pack instead, which carries each changed file whole.
A blob a partial clone lacks is left out only when every promisor remote of the checkout
is its upstream, so the host, itself a partial clone of it, fetches that blob on
checkout; otherwise the call is refused at once (``partial_clone_missing``) with the
command that fetches what is missing.

The checkout is named by the app; every git call runs the trusted ``git``
(``platform_compat.trusted_git_bin``) with ``git_command_env()`` through the sandbox
chokepoint (``sandboxed_spawn_argv``), and the bundle is read from git's stdout with a
cap, so no staged file can be swapped and no oversized pack fills memory.
"""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import subprocess
import threading
import time
from typing import Any, NamedTuple, Optional

from kiro_crew import platform_compat
from kiro_crew.cloud import host_pod_upstream as hpu
from kiro_crew.platform.update_governance import git_command_env

#: The most bytes a bundle may have. The receiver on the host reads it in one stream.
MAX_BUNDLE_BYTES = 64 * 1024 * 1024
#: Seconds all the git calls of one :func:`build` may take together, so ``up`` answers
#: quickly even when a checkout is large or a git call hangs.
BUILD_SECS = 60
#: The most missing objects a ``partial_clone_missing`` remedy names.
_MAX_NAMED_MISSING = 20
#: The most commits sent before that one bundle is cut against.
MAX_SENT_BASES = 8
#: The most boundary commits whose files are checked as delta bases.
_MAX_CHECKED_BOUNDARY = 32
#: The most output a listing call may return.
_LISTING_BYTES = 16 << 20
#: Bounds on what ``fetch_bases`` fetches into the checkout for one up.
MAX_FILL_OBJECTS = 20000
MAX_FILL_BYTES = 512 * 1024 * 1024
FILL_SECS = 180

#: The public repository's path on GitHub, as a remote URL may spell it.
_PUBLIC_PATH = "kirodotdev/kirocrew"
_REMOTE_URL_RE = re.compile(
    r"(?:https://github\.com/|ssh://git@github\.com/|git@github\.com:)([^/]+/[^/]+?)(?:\.git)?/?\Z",
    re.IGNORECASE,
)
_REMOTE_NAME_RE = re.compile(r"[A-Za-z0-9._-]{1,64}\Z")
_COMMIT_RE = re.compile(r"[0-9a-f]{40}\Z")
#: An object id as ``fill`` carries it: SHA-1 (40) or SHA-256 (64) lowercase hex.
_OID_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")


class BundleRefused(Exception):
    """The checkout cannot be shipped; :attr:`code` says why. Nothing was sent."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


class Bundle(NamedTuple):
    """What travels to the host.

    ``mode`` is ``bundle`` (``data`` holds it), ``github`` (public ``main`` has the
    commit) or ``present`` (the host already holds it, from a commit sent before). For a
    bundle, ``pack`` is ``thin`` or ``whole``, ``bases`` the sent commits it was cut
    against, ``missing_bases`` how many delta bases the checkout lacked, and ``note`` the
    sentence that says why a bundle went whole.
    """

    mode: str
    data: bytes
    sha256: str
    pack: str = ""
    bases: tuple = ()
    missing_bases: int = 0
    note: str = ""
    #: The repository and branch the host fetches the rest from (:func:`upstream`).
    upstream_url: str = ""
    branch: str = ""
    #: For a bundle cut against no sent commit: the commit's own first-parent ancestors the
    #: upstream lacks (at most 8, newest first), which the host may keep from a send the
    #: gateway's list does not name. ``start`` names any of them it keeps.
    asks: tuple = ()
    #: The parts of the note's fill command as data (:func:`checked_fill`), or ``None`` when
    #: the note carries no command. Every value came from this gateway's own git reads.
    fill: Optional[dict] = None


def is_public_remote(url: str) -> bool:
    """Whether a remote *url* names the public Kiro Crew repository on GitHub."""
    match = _REMOTE_URL_RE.match(url.strip())
    return match is not None and match.group(1).lower() == _PUBLIC_PATH


def _feed(pipe: Any, data: bytes) -> None:
    try:
        pipe.write(data)
        pipe.close()
    except (OSError, ValueError):
        pass


def _git(
    checkout: str,
    *args: str,
    limit: int = 1 << 20,
    stdin: bytes = b"",
    deadline: Optional[float] = None,
) -> tuple[int, bytes, bytes]:
    """Run one git call in *checkout*; return ``(code, stdout, stderr)``, stdout capped.

    A stdout longer than *limit* stops the call and comes back as *limit* + 1 bytes. A
    call still running at *deadline* (``time.monotonic``) is killed and refused.
    """
    from kiro_crew.bounded_read import bounded_read
    from kiro_crew.sandbox import sandboxed_spawn_argv
    from kiro_crew.sandbox_rlimit import popen_limited

    left = (deadline - time.monotonic()) if deadline is not None else float(BUILD_SECS)
    if left <= 0:
        raise BundleRefused("git_failed", f"git did not finish within {BUILD_SECS} seconds")
    git = platform_compat.trusted_git_bin()
    if not git:
        raise BundleRefused("git_unavailable", "no trusted git on this computer")
    try:
        argv, env, cleanup = sandboxed_spawn_argv([git, *args], "standard", env=git_command_env())
    except RuntimeError as exc:
        raise BundleRefused("git_unavailable", f"the sandbox could not start git ({exc})") from None
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        proc = popen_limited(  # noqa: S603 - fixed argv, sandbox-wrapped
            argv,
            cwd=checkout,
            env=env,
            stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        expired = threading.Event()

        def _expire() -> None:
            expired.set()
            proc.kill()

        timer = threading.Timer(left, _expire)
        timer.daemon = True
        timer.start()
        try:
            assert proc.stdout is not None and proc.stderr is not None
            if stdin:
                # Written from a thread: a reply larger than the pipe holds (cat-file over
                # many ids) would otherwise block both sides until the deadline.
                threading.Thread(target=_feed, args=(proc.stdin, stdin), daemon=True).start()
            out = bounded_read(proc.stdout, limit + 1)
            if len(out) > limit:
                proc.kill()
            err = bounded_read(proc.stderr, 8192)
            proc.wait()
        finally:
            timer.cancel()
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    pipe.close()
        if expired.is_set():
            raise BundleRefused("git_failed", f"git did not finish within {BUILD_SECS} seconds")
        return proc.returncode, out, err
    except OSError as exc:
        raise BundleRefused("git_failed", f"git could not run ({exc.strerror or exc})") from None
    finally:
        if cleanup:
            try:
                os.unlink(cleanup)
            except OSError:
                pass


def _text(checkout: str, *args: str, deadline: Optional[float] = None) -> str:
    code, out, err = _git(checkout, *args, deadline=deadline)
    if code != 0:
        raise BundleRefused("git_failed", err.decode("utf-8", "replace").strip()[-300:])
    return out.decode("utf-8", "replace").strip()


def check_checkout(checkout: str, commit: str, deadline: Optional[float] = None) -> None:
    """Refuse unless *checkout* is a git top-level whose ``HEAD`` is *commit*."""
    if not os.path.isdir(checkout):
        raise BundleRefused("checkout_not_git", "the checkout is not a directory")
    top = _text(checkout, "rev-parse", "--show-toplevel", deadline=deadline)
    if os.path.realpath(top) != os.path.realpath(checkout):
        raise BundleRefused("checkout_not_git", "the path is not the top of a git checkout")
    head = _text(checkout, "rev-parse", "--verify", "HEAD^{commit}", deadline=deadline)
    if head != commit:
        raise BundleRefused("commit_mismatch", "the checkout's HEAD is not that commit")


def _remote_urls(checkout: str, deadline: Optional[float] = None) -> dict[str, str]:
    """``{remote name: url}`` of *checkout*'s remotes with a name of the plain charset."""
    code, out, _err = _git(
        checkout, "config", "--get-regexp", r"^remote\..*\.url$", deadline=deadline
    )
    urls: dict[str, str] = {}
    for line in out.decode("utf-8", "replace").splitlines() if code == 0 else []:
        key, _, url = line.partition(" ")
        name = key[len("remote.") : -len(".url")]
        if _REMOTE_NAME_RE.match(name):
            urls[name] = url.strip()
    return urls


def promisor_remotes(checkout: str, deadline: Optional[float] = None) -> list[str]:
    """The remotes *checkout* lazily fetches from: empty unless it is a partial clone.

    A partial clone names them in ``extensions.partialclone`` and with
    ``remote.<name>.promisor`` set to true.
    """
    names: list[str] = []
    code, out, _err = _git(
        checkout,
        "config",
        "--get-regexp",
        r"^(extensions\.partialclone|remote\..*\.promisor)$",
        deadline=deadline,
    )
    for line in out.decode("utf-8", "replace").splitlines() if code == 0 else []:
        key, _, value = line.partition(" ")
        key, value = key.lower(), value.strip()
        if key == "extensions.partialclone" and value:
            names.append(value)
        elif key.endswith(".promisor") and value.lower() in ("true", "yes", "on", "1"):
            names.append(key[len("remote.") : -len(".promisor")])
    return sorted(set(names))


def _has_ref(checkout: str, ref: str, deadline: Optional[float]) -> bool:
    code, _out, _err = _git(checkout, "rev-parse", "--verify", "--quiet", ref, deadline=deadline)
    return code == 0


def _default_branch(checkout: str, remote: str, deadline: Optional[float]) -> str:
    """*remote*'s default branch as the checkout knows it, or ``""``.

    ``refs/remotes/<remote>/HEAD`` (what a clone records), else ``main``, else the older default name,
    each only when the checkout has fetched it.
    """
    code, out, _err = _git(
        checkout, "symbolic-ref", "--quiet", f"refs/remotes/{remote}/HEAD", deadline=deadline
    )
    prefix = f"refs/remotes/{remote}/"
    named = out.decode("utf-8", "replace").strip() if code == 0 else ""
    candidates = [named[len(prefix) :]] if named.startswith(prefix) else []
    for branch in (*candidates, "main", "master"):  # wokeignore:rule=master
        if hpu.branch_allowed(branch) and _has_ref(checkout, prefix + branch, deadline):
            return branch
    return ""


def _tracked_remote(checkout: str, deadline: Optional[float]) -> str:
    """The remote the checkout's current branch tracks (``branch.<name>.remote``), or ``""``."""
    code, out, _err = _git(
        checkout, "symbolic-ref", "--quiet", "--short", "HEAD", deadline=deadline
    )
    branch = out.decode("utf-8", "replace").strip() if code == 0 else ""
    if not branch:
        return ""
    code, out, _err = _git(
        checkout, "config", "--get", f"branch.{branch}.remote", deadline=deadline
    )
    return out.decode("utf-8", "replace").strip() if code == 0 else ""


def upstream(checkout: str, deadline: Optional[float] = None) -> hpu.Upstream:
    """The remote *checkout* tracks, its URL and its default branch; refused when none fits.

    The one place that decides the upstream. A remote that names the public repository
    (:func:`is_public_remote`) with a fetched ``main`` wins, as the canonical
    ``ec2.PUBLIC_REPO_URL`` and ``main``. Otherwise, in order, the remote the current branch
    tracks, ``origin``, then the others by name: the first whose URL is allowed
    (:func:`host_pod_upstream.allowed`) and whose default branch is fetched. The URL comes
    from the checkout's config alone; it is never shown whole.
    """
    from kiro_crew.cloud import ec2

    urls = _remote_urls(checkout, deadline)
    for name, url in urls.items():
        if is_public_remote(url) and _has_ref(checkout, f"refs/remotes/{name}/main", deadline):
            return hpu.Upstream(name, ec2.PUBLIC_REPO_URL, "main")
    order = [_tracked_remote(checkout, deadline), "origin", *sorted(urls)]
    refused = ""
    for name in dict.fromkeys(n for n in order if n in urls):
        url = urls[name]
        if not hpu.allowed(url):
            refused = refused or name
            continue
        branch = _default_branch(checkout, name, deadline)
        if branch:
            return hpu.Upstream(name, url, branch)
    if refused:
        raise BundleRefused(
            hpu.UPSTREAM_NOT_ALLOWED,
            f"the URL of the checkout's remote {refused!r} is not one a host may fetch from: "
            "use https://host/path with no user or token, ssh://[user@]host/path or "
            "user@host:path",
        )
    raise BundleRefused(
        "no_public_base",
        "the checkout has no upstream remote with a fetched default branch "
        "(https://host/path, ssh://[user@]host/path or user@host:path)",
    )


def public_main(checkout: str, deadline: Optional[float] = None) -> str:
    """The checkout's ``refs/remotes/<upstream>/<branch>``, or a refusal when it has none."""
    return upstream(checkout, deadline).ref


def _is_upstream(url: str, up: hpu.Upstream) -> bool:
    """Whether a remote *url* is the repository *up* names (any spelling of the public one)."""
    from kiro_crew.cloud import ec2

    if up.url == ec2.PUBLIC_REPO_URL:
        return is_public_remote(url)
    return url.strip() == up.url


def _missing_refusal(
    checkout: str, base: str, missing: list[str], promisors: list[str]
) -> BundleRefused:
    remote = promisors[0] if promisors else "origin"
    named = " ".join(missing[:_MAX_NAMED_MISSING])
    more = (
        f" Then try again; {len(missing) - _MAX_NAMED_MISSING} more may need the same."
        if len(missing) > _MAX_NAMED_MISSING
        else ""
    )
    return BundleRefused(
        "partial_clone_missing",
        f"the checkout is a partial clone and lacks {len(missing)} object(s) its commits "
        f"since {base} need, and the remote it fetches them from is not the checkout's "
        f"upstream. Fetch them once: git -C {shlex.quote(os.path.realpath(checkout))} fetch "
        f"--no-tags {shlex.quote(remote)} {named}.{more}",
    )


def _pack(
    checkout: str, excluded: tuple, deadline: float, *, thin: bool
) -> tuple[int, bytes, bytes]:
    """``pack-objects`` of ``HEAD --not <excluded>``; *thin* deltas against the boundary."""
    revs = "HEAD\n--not\n" + "".join(f"{ref}\n" for ref in excluded)
    return _git(
        checkout,
        "pack-objects",
        "--stdout",
        "--revs",
        "--delta-base-offset",
        "--missing=allow-promisor",
        *(["--thin"] if thin else []),
        "-q",
        stdin=revs.encode("ascii"),
        limit=MAX_BUNDLE_BYTES,
        deadline=deadline,
    )


def _sent_here(checkout: str, sent: tuple, deadline: float) -> tuple:
    """The commits of *sent* this checkout has, newest last, at most :data:`MAX_SENT_BASES`."""
    found = []
    for oid in [c for c in sent if isinstance(c, str) and _COMMIT_RE.match(c)][-MAX_SENT_BASES:]:
        code, _out, _err = _git(
            checkout, "rev-parse", "--verify", "--quiet", f"{oid}^{{commit}}", deadline=deadline
        )
        if code == 0 and oid not in found:
            found.append(oid)
    return tuple(found)


class MissingBase(NamedTuple):
    """A file version a thin pack would delta against, absent from a partial clone."""

    oid: str
    path: str
    #: The size of the same file at the commit being sent, the estimate of this one's.
    current_size: int


def missing_bases(checkout: str, boundary: list, commit: str, deadline: float) -> list:
    """Each :class:`MissingBase` of the commits from *boundary* to *commit*.

    A thin pack deltas each file the commits change against that file at the boundary.
    In a partial clone those versions are often absent, and with lazy fetching off the
    pack then fails. Only trees and the sizes of present objects are read (``diff-tree``
    names both versions), so this costs no blob.
    """
    seen: dict[str, tuple[str, str]] = {}
    for edge in boundary[:_MAX_CHECKED_BOUNDARY]:
        code, out, _err = _git(
            checkout,
            "diff-tree",
            "-r",
            "--no-renames",
            "--no-commit-id",
            edge,
            commit,
            limit=_LISTING_BYTES,
            deadline=deadline,
        )
        if code != 0:
            continue
        for line in out.decode("utf-8", "replace").splitlines():
            meta, _, path = line.partition("\t")
            parts = meta.split()
            if len(parts) >= 4 and parts[0][1:3] == "10" and set(parts[2]) != {"0"}:
                seen.setdefault(parts[2], (path, parts[3]))
    if not seen:
        return []
    probe = list(seen) + [new for _path, new in seen.values() if set(new) != {"0"}]
    code, out, _err = _git(
        checkout,
        "cat-file",
        "--batch-check=%(objectname) %(objectsize)",
        stdin="".join(f"{oid}\n" for oid in dict.fromkeys(probe)).encode("ascii"),
        limit=_LISTING_BYTES,
        deadline=deadline,
    )
    sizes: dict[str, int] = {}
    absent: set[str] = set()
    for line in out.decode("ascii", "replace").splitlines():
        oid, _, rest = line.partition(" ")
        if rest == "missing":
            absent.add(oid)
        elif rest.isdigit():
            sizes[oid] = int(rest)
    return [
        MissingBase(oid, path, sizes.get(new, 0))
        for oid, (path, new) in seen.items()
        if oid in absent
    ]


def fill_command(checkout: str, boundary: list, commit: str, remote: str) -> str:
    """One shell command that fetches every :func:`missing_bases` version, whatever the count.

    It lists the earlier versions the same way (``diff-tree`` of each boundary commit
    against *commit*), keeps the ones the clone lacks (``cat-file --batch-check`` with
    lazy fetching off, so the listing itself fetches nothing), and hands their ids to one
    ``git fetch --stdin`` from *remote*, the way git itself fills a partial clone.
    """
    repo = shlex.quote(checkout)
    edges = " ".join(boundary[:_MAX_CHECKED_BOUNDARY])
    return (
        f"for b in {edges}; do git -C {repo} diff-tree -r --no-renames --no-commit-id "
        f'"$b" {commit}; done'
        " | awk '$1 ~ /^:10/ && $3 !~ /^0+$/ {print $3}' | sort -u"
        f" | GIT_NO_LAZY_FETCH=1 git -C {repo} cat-file --batch-check='%(objectname)'"
        " | awk '$2 == \"missing\" {print $1}'"
        f" | git -C {repo} -c fetch.negotiationAlgorithm=noop fetch --no-tags"
        f" --no-write-fetch-head --recurse-submodules=no --filter=blob:none --stdin"
        f" {shlex.quote(remote)}"
    )


def checked_fill(value: Any) -> Optional[dict]:
    """*value* as ``{"checkout", "head", "boundary", "remote"}``, or ``None`` when any part fails.

    ``head`` and each ``boundary`` entry are 40 or 64 lowercase hex characters; ``remote``
    a remote name of the plain charset (``_REMOTE_NAME_RE``, not led by ``-``, which git
    never names a remote and a command would read as an option); ``checkout`` an absolute path
    with no control character. One bad part drops the whole value.
    """
    if not isinstance(value, dict):
        return None
    checkout, head = value.get("checkout"), value.get("head")
    boundary, remote = value.get("boundary"), value.get("remote")
    if not isinstance(checkout, str) or not os.path.isabs(checkout):
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in checkout):
        return None
    if not isinstance(head, str) or not _OID_RE.match(head):
        return None
    if not isinstance(boundary, (list, tuple)) or not boundary:
        return None
    if not all(isinstance(b, str) and _OID_RE.match(b) for b in boundary):
        return None
    if not isinstance(remote, str) or not _REMOTE_NAME_RE.match(remote) or remote[0] == "-":
        return None
    return {"checkout": checkout, "head": head, "boundary": list(boundary), "remote": remote}


def _whole_note(missing: list, command: str, size: int) -> str:
    paths = ", ".join(sorted({m.path for m in missing if m.path})[:3])
    estimate = sum(m.current_size for m in missing)
    return (
        f"sent whole ({size} bytes): this partial clone lacks {len(missing)} earlier file "
        f"version(s) a "
        f"thin bundle deltas against (such as {paths}). Fetching them once, about "
        f"{_mib(estimate)} before compression, makes the next one thin; pass "
        f"fetch_bases=True to up to let it fetch them, or run this in that same clone "
        f"(it names that clone's HEAD): {command}"
    )


def _mib(size: int) -> str:
    return f"{size / (1024 * 1024):.1f} MiB"


def fill_missing(checkout: str, missing: list, url: str) -> str:
    """Fetch *missing* from the upstream at *url*; ``""`` or why it did not.

    Read-only against that repository: only the listed objects are asked for, by id, from
    the URL the checkout's upstream remote names, with no ref written. Bounded by
    :data:`MAX_FILL_OBJECTS`, :data:`MAX_FILL_BYTES` (estimated from the current
    versions) and :data:`FILL_SECS`.
    """
    estimate = sum(m.current_size for m in missing)
    if len(missing) > MAX_FILL_OBJECTS or estimate > MAX_FILL_BYTES:
        return (
            f"not fetched: {len(missing)} version(s), about {_mib(estimate)}, is over the "
            f"{MAX_FILL_OBJECTS} or {_mib(MAX_FILL_BYTES)} an up fetches"
        )
    code, _out, err = _git(
        checkout,
        "-c",
        "fetch.negotiationAlgorithm=noop",
        "fetch",
        "--no-tags",
        "--no-write-fetch-head",
        "--recurse-submodules=no",
        "--quiet",
        "--stdin",
        url,
        stdin="".join(f"{m.oid}\n" for m in missing).encode("ascii"),
        deadline=time.monotonic() + FILL_SECS,
    )
    if code != 0:
        return "not fetched: " + (err.decode("utf-8", "replace").strip()[-200:] or "git failed")
    return ""


def build(checkout: str, commit: str, *, sent: tuple = (), fetch_bases: bool = False) -> Bundle:
    """The bundle that carries *commit* of *checkout* to a host. Blocking.

    *sent* are commits the caller checked the host still holds; the bundle leaves out
    what they reach and is cut thin against them. *fetch_bases* lets a partial clone that
    lacks the earlier versions a thin pack needs fetch them first (:func:`fill_missing`),
    off unless the caller asks. Every git call shares one deadline of :data:`BUILD_SECS`,
    and that fetch has its own (:data:`FILL_SECS`).
    """
    if not _COMMIT_RE.match(commit):
        raise BundleRefused("invalid_argument", "the commit is not 40 lowercase hex digits")
    deadline = time.monotonic() + BUILD_SECS
    check_checkout(checkout, commit, deadline)
    up = upstream(checkout, deadline)
    base = up.ref
    count = _text(checkout, "rev-list", "--count", "HEAD", "--not", base, deadline=deadline)
    if count == "0":
        return Bundle("github", b"", "", upstream_url=up.url, branch=up.branch)
    bases = _sent_here(checkout, tuple(sent), deadline)
    excluded = (base, *bases)
    if bases:
        left = _text(checkout, "rev-list", "--count", "HEAD", "--not", *excluded, deadline=deadline)
        if left == "0":
            return Bundle("present", b"", "", bases=bases, upstream_url=up.url, branch=up.branch)
    promisors = promisor_remotes(checkout, deadline)
    if promisors:
        urls = _remote_urls(checkout, deadline)
        if not all(_is_upstream(urls.get(name, ""), up) for name in promisors):
            listing = _text(
                checkout,
                "rev-list",
                "--objects",
                "--missing=print",
                "HEAD",
                "--not",
                *excluded,
                deadline=deadline,
            )
            missing = [line[1:41] for line in listing.splitlines() if line.startswith("?")]
            if missing:
                raise _missing_refusal(checkout, base, missing, promisors)
    edges = _text(checkout, "rev-list", "--boundary", "HEAD", "--not", *excluded, deadline=deadline)
    boundary = [line[1:] for line in edges.splitlines() if line.startswith("-")]
    if not all(_COMMIT_RE.match(oid) for oid in boundary):
        raise BundleRefused("git_failed", "git named a boundary that is not a commit id")
    absent = missing_bases(checkout, boundary, commit, deadline) if promisors else []
    filled = ""
    if absent and fetch_bases:
        url = _remote_urls(checkout, deadline).get(promisors[0], "")
        filled = fill_missing(checkout, absent, url)
        deadline = time.monotonic() + BUILD_SECS
        if not filled:
            absent = missing_bases(checkout, boundary, commit, deadline)
            filled = "" if not absent else "fetched, but some are still missing"
    kind, note = ("whole", "") if absent else ("thin", "")
    code, pack, err = _pack(checkout, excluded, deadline, thin=not absent)
    if code != 0 and not absent and len(pack) <= MAX_BUNDLE_BYTES:
        # The base check reads trees only; a base it could not foresee is reported too.
        kind = "whole"
        note = (
            "git could not cut a thin bundle here (%s)"
            % (err.decode("utf-8", "replace").strip().splitlines()[-1:] or ["no reason given"])[0][
                -200:
            ]
        )
        code, pack, err = _pack(checkout, excluded, deadline, thin=False)
    header = "".join(
        ["# v2 git bundle\n", *(f"-{oid}\n" for oid in boundary), f"{commit} HEAD\n", "\n"]
    ).encode("ascii")
    if len(pack) + len(header) > MAX_BUNDLE_BYTES:
        raise BundleRefused(
            "bundle_too_large", f"the commits are over {MAX_BUNDLE_BYTES // (1024 * 1024)} MiB"
        )
    if code != 0 or not pack.startswith(b"PACK"):
        raise BundleRefused("git_failed", err.decode("utf-8", "replace").strip()[-300:])
    data = header + pack
    asks: tuple = ()
    if not bases:
        listing = (
            _text(
                checkout,
                "rev-list",
                "--first-parent",
                "--max-count=%d" % MAX_SENT_BASES,
                "HEAD^",
                "--not",
                base,
                deadline=deadline,
            )
            if boundary and _has_ref(checkout, "HEAD^", deadline)
            else ""
        )
        asks = tuple(c for c in listing.split() if _COMMIT_RE.match(c))
    if note:
        note = f"sent whole ({len(data)} bytes): {note}"
    fill = None
    if absent:
        resolved = os.path.realpath(checkout)
        command = fill_command(resolved, boundary, commit, promisors[0])
        note = _whole_note(absent, command, len(data))
        fill = checked_fill(
            {
                "checkout": resolved,
                "head": commit,
                "boundary": boundary[:_MAX_CHECKED_BOUNDARY],
                "remote": promisors[0],
            }
        )
        if filled:
            note = f"fetch_bases {filled}. {note}"
    return Bundle(
        "bundle",
        data,
        hashlib.sha256(data).hexdigest(),
        pack=kind,
        bases=bases,
        missing_bases=len(absent),
        note=note,
        upstream_url=up.url,
        branch=up.branch,
        asks=asks,
        fill=fill,
    )


__all__ = [
    "MAX_BUNDLE_BYTES",
    "MAX_SENT_BASES",
    "Bundle",
    "BundleRefused",
    "build",
    "check_checkout",
    "checked_fill",
    "MissingBase",
    "fill_command",
    "fill_missing",
    "is_public_remote",
    "missing_bases",
    "promisor_remotes",
    "public_main",
    "upstream",
]
