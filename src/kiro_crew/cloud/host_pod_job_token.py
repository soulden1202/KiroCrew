"""The pod's sign-in token on a host, over a port forward only: ``handout`` and ``serve``.

One of the host job's files (``host_pod_scripts.JOB_FILES``), so it imports only the
standard library. Its functions take the job module (``host_pod_job``) as ``j``, as
``host_pod_job_probe`` does; the job's ``handout`` and ``serve`` verbs call them.

``handout NAME PORT DIGEST`` starts ``serve`` as the job ``kchp-NAME-token`` and waits
until it listens on ``127.0.0.1:PORT``. ``serve`` hands the pod's token, minted only then,
to the one connection that sends a secret whose SHA-256 is ``DIGEST``. Only the digest is
in the script; the secret and the token cross the forward alone, and nothing is printed.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import socket
import time
from typing import Any


def handout(j: Any, name: str, port: str, digest: str) -> dict:
    """Start ``serve`` and wait until it listens."""
    j.check(j.SHA_RE, digest, "digest")
    if not 1024 <= int(port) <= 65535:
        raise j.JobError("invalid_argument", "port")
    j.prepare()
    tunit = j.token_unit(name)
    j.stop_job(tunit, name)
    j.reset_job(tunit, name)
    j.port_free(int(port))
    marker = os.path.join(j.pod_dir(name), "handout.json")
    j.write_json(marker, {"phase": "starting"})
    j.launch(tunit, name, j.HANDOUT_SECS + 30, ["serve", name, port, digest])
    for _ in range(60):
        phase = j.read_json(marker).get("phase", "")
        if phase == "listening":
            return {"phase": phase}
        if phase == "failed":
            raise j.JobError("handout_failed", str(j.read_json(marker).get("error", "")))
        time.sleep(0.5)
    raise j.JobError("handout_failed", "the token handout did not start listening")


def _secret_line(conn: socket.socket) -> bytes:
    got = b""
    while b"\n" not in got and len(got) < 160:
        chunk = conn.recv(160 - len(got))
        if not chunk:
            break
        got += chunk
    return got.split(b"\n", 1)[0].strip()


def serve(j: Any, name: str, port: int, digest: str) -> dict:
    """Hand the pod's token to the one connection that proves it holds the secret."""
    marker = os.path.join(j.pod_dir(name), "handout.json")
    deadline = time.monotonic() + j.HANDOUT_SECS
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        try:
            srv.bind(("127.0.0.1", port))
        except OSError:
            raise j.JobError("port_busy", str(port)) from None
        srv.listen(4)
        j.write_json(marker, {"phase": "listening"})
        while time.monotonic() < deadline:
            srv.settimeout(max(0.1, deadline - time.monotonic()))
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                break
            with conn:
                conn.settimeout(10)
                try:
                    secret = _secret_line(conn)
                except OSError:
                    continue
                proof = hashlib.sha256(secret).hexdigest()
                if not secret or not hmac.compare_digest(proof, digest):
                    continue
                # Minted only now, for the caller that proved it, and never printed.
                out = j.must(
                    [j.pod_bin(name), "pod", "token", name, "--ttl", j.TOKEN_TTL],
                    "token_failed",
                    pod=True,
                )
                token = out.strip().splitlines()[-1] if out.strip() else ""
                if not j.TOKEN_RE.match(token):
                    raise j.JobError("token_failed", "the pod printed no token")
                conn.sendall(token.encode("ascii") + b"\n")
                j.write_json(marker, {"phase": "handed"})
                return {"handed": True}
        raise j.JobError("no_taker", "no one took the token within %d seconds" % j.HANDOUT_SECS)
    except j.JobError as exc:
        j.write_json(marker, {"phase": "failed", "error": exc.code})
        raise
    finally:
        srv.close()


__all__ = ["handout", "serve"]
