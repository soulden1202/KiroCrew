"""Paths hidden from the setup steps of an app backend: install, build and probe.

An npm install, a pip source build and the interpreter probe run app-controlled code
before the backend starts. That code needs neither the gateway's secret files nor the
audit signing key (``trust/sel_hmac.key``): a backend with the gateway route writes its
rows through the gateway, and a backend without it signs in its own process later, never
in a setup step. So every setup step hides the key, whether or not the backend will have
the route.
"""

from __future__ import annotations

from kiro_crew.sandbox_tiers import app_backend_secret_mask_targets
from kiro_crew.sel import sel_hmac_key_path


def app_setup_mask_targets() -> tuple[str, ...]:
    """The gateway secret files and the audit signing key, as ``extra_hidden_dirs``."""
    return (*app_backend_secret_mask_targets(), str(sel_hmac_key_path()))
