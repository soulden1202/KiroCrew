"""opencode with no provider of the operator's own must not answer from its hosted model.

opencode 1.19.1 reports no error when no provider is set up: ``session/new`` puts the
session on ``opencode/big-pickle``, advertises only ``opencode/`` models, and the first
prompt goes to that hosted model. A bad key is the other half: the provider's 401
reaches Crew as ``-32603 Internal error: Incorrect API key provided.``. Both frames
below are copied from live runs (``run-opencode-signedout``, ``run-opencode-unauth``).
"""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from kiro_crew import model_registry as mr
from kiro_crew.acp import pi_steer_turn
from kiro_crew.acp.client import AcpClient, AcpError
from kiro_crew.acp.harness import opencode as opencode_mod
from kiro_crew.acp.harness import process_adapter_for
from kiro_crew.acp.harness.base import HarnessReadBack
from kiro_crew.acp.no_model_provider import AcpNoModelProvider
from kiro_crew.acp.transport_errors import _format_acp_error
from kiro_crew.acp.types import ACP_BACKEND_CLAUDE, ACP_BACKEND_KIRO, ACP_BACKEND_OPENCODE
from kiro_crew.agent_sdk import host_auth
from kiro_crew.agent_sdk.tool_gate import adapter_expose_files, adapter_hidden_credential_dirs

#: The ``model`` select of ``session/new`` on a host with no provider set up.
_SIGNED_OUT_MODELS = (
    "opencode/big-pickle",
    "opencode/cat-jam-free",
    "opencode/deepseek-v4.1-flash-free",
    "opencode/longcat-2.5-preview-free",
    "opencode/mimo-v2.6-flash-free",
    "opencode/muse-spark-1.3-contributor-free",
    "opencode/nemotron-3-ultra-free",
    "opencode/nemotron-3.5-lightning-free",
    "opencode/nemotron-3.5-super-vl-free",
    "opencode/space-bunny-free",
    "opencode/step-5-preview-free",
)

#: The ``session/prompt`` error when the configured provider refuses the key.
_BAD_KEY_ERROR = {
    "code": -32603,
    "data": {"errorName": "APIError", "service": "session"},
    "message": "Internal error: Incorrect API key provided.",
}


@pytest.fixture(autouse=True)
def _isolate_advertised_cache(_floor_monkeypatch):
    _floor_monkeypatch.setattr(mr, "_ADVERTISED_MODELS", {})


def _client(tmp_path, *, advertised, current, model="", config_model=""):
    client = AcpClient(work_dir=tmp_path, model=model, acp_backend=ACP_BACKEND_OPENCODE)
    client._session_id = "ses-1"
    client._available_models = [{"modelId": m, "name": m} for m in advertised]
    client._resolved_model_id = current
    client._process_adapter = SimpleNamespace(read_back=HarnessReadBack(config_model=config_model))
    client.set_config_option = AsyncMock()  # type: ignore[method-assign]
    return client


class TestTheHostedFallbackIsRefused:
    @pytest.mark.asyncio
    async def test_no_provider_refuses_before_any_prompt(self, tmp_path):
        client = _client(tmp_path, advertised=_SIGNED_OUT_MODELS, current="opencode/big-pickle")

        with pytest.raises(AcpNoModelProvider) as info:
            await client._apply_startup_model()

        text = str(info.value)
        assert "opencode/big-pickle" in text
        assert host_auth.signed_out_message(ACP_BACKEND_OPENCODE) in text
        assert info.value.transient is False
        assert info.value.user_worded is True
        # The model was never switched on the wire either.
        client.set_config_option.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_refused_pin_that_leaves_the_hosted_default_is_refused(self, tmp_path):
        client = _client(
            tmp_path,
            advertised=_SIGNED_OUT_MODELS,
            current="opencode/big-pickle",
            model="opencode/space-bunny-free",
        )
        client._push_model_config_option = AsyncMock(return_value="")  # type: ignore[method-assign]

        with pytest.raises(AcpNoModelProvider):
            await client._apply_startup_model()


class TestAChosenModelIsLeftAlone:
    @pytest.mark.asyncio
    async def test_a_provider_of_the_operators_own_is_reachable(self, tmp_path):
        """opencode still lists its hosted models beside the operator's provider."""
        client = _client(
            tmp_path,
            advertised=(*_SIGNED_OUT_MODELS, "stub/stub-model"),
            current="opencode/big-pickle",
        )
        await client._apply_startup_model()
        # The session keeps the model ``session/new`` put it on.
        assert client._resolved_model_id == "opencode/big-pickle"

    @pytest.mark.asyncio
    async def test_the_harness_config_names_the_model(self, tmp_path):
        client = _client(
            tmp_path,
            advertised=_SIGNED_OUT_MODELS,
            current="opencode/big-pickle",
            config_model="opencode/big-pickle",
        )
        await client._apply_startup_model()
        assert client._resolved_model_id == "opencode/big-pickle"

    @pytest.mark.asyncio
    async def test_a_crew_pin_on_a_hosted_model_is_sent(self, tmp_path):
        client = _client(
            tmp_path,
            advertised=_SIGNED_OUT_MODELS,
            current="opencode/big-pickle",
            model="opencode/space-bunny-free",
        )
        client._push_model_config_option = AsyncMock(  # type: ignore[method-assign]
            return_value="opencode/space-bunny-free"
        )
        await client._apply_startup_model()
        assert client._model == "opencode/space-bunny-free"

    @pytest.mark.asyncio
    async def test_no_advertised_list_is_no_evidence(self, tmp_path):
        client = _client(tmp_path, advertised=(), current="opencode/big-pickle")
        await client._apply_startup_model()
        assert client._resolved_model_id == "opencode/big-pickle"


@pytest.mark.asyncio
async def test_a_refused_start_still_fills_the_picker_it_points_at(tmp_path, monkeypatch):
    """The refusal sends the user to the model picker. opencode has no shared runtime,
    so no cold probe fills that picker, and a refused start sends no ``spawned`` frame:
    the capture of ``session/new`` is what tells the dashboards to read the list again.
    """
    told: list[int] = []
    monkeypatch.setattr(mr, "_ADVERTISED_META", {})
    monkeypatch.setattr(mr, "_PENDING_ADVERTISED_SHRINK", {})
    monkeypatch.setattr(mr, "persist_advertised_models", lambda: None)
    monkeypatch.setattr(mr, "_advertised_models_changed", None)
    mr.on_advertised_models_changed(lambda: told.append(1))
    client = _client(tmp_path, advertised=(), current="")
    client._capture_available_models(
        {
            "sessionId": "ses-1",
            "configOptions": [
                {
                    "id": "model",
                    "type": "select",
                    "currentValue": "opencode/big-pickle",
                    "options": [{"value": m, "name": m} for m in _SIGNED_OUT_MODELS],
                }
            ],
        }
    )
    await client._persist_advertised_models_if_changed()
    # Told once, with the hosted models (the free ones among them) on the list.
    assert told == [1]
    assert mr.advertised_models("opencode") == list(_SIGNED_OUT_MODELS)
    await client._persist_advertised_models_if_changed()
    assert told == [1]
    with pytest.raises(AcpNoModelProvider):
        await client._apply_startup_model()


def test_a_failing_models_listener_does_not_raise(monkeypatch):
    def _boom() -> None:
        raise RuntimeError("consumer")

    monkeypatch.setattr(mr, "_advertised_models_changed", _boom)
    mr.notify_advertised_models_changed()
    mr.on_advertised_models_changed(None)
    assert mr._advertised_models_changed is None


def test_the_refusal_is_not_retried() -> None:
    spawns: list[int] = []
    client = AcpClient(acp_backend=ACP_BACKEND_OPENCODE)
    client._process = None
    client._session_id = None
    client._cleanup_failed_live_spawn = AsyncMock()
    client._snapshot_process_tree = AsyncMock()

    def _reset():
        client._process = None
        client._session_id = None

    client._reset_state = _reset

    async def _spawn():
        spawns.append(1)
        client._process = MagicMock()
        client._process.returncode = None

    async def _init():
        raise AcpNoModelProvider("refused")

    client._spawn = _spawn
    client._initialize_session = _init
    with pytest.raises(AcpNoModelProvider):
        asyncio.run(client.ensure_ready())
    # One spawn: a fresh process reads the same missing provider.
    assert spawns == [1]


def test_the_harness_config_model_is_read_back(tmp_path, monkeypatch) -> None:
    class _Completed:
        returncode = 0
        stdout = 'banner\n{"permission": "ask", "model": "opencode/big-pickle"}'
        stderr = ""

    monkeypatch.setattr(opencode_mod.subprocess_mod, "run", lambda *_a, **_kw: _Completed())
    client = AcpClient(work_dir=tmp_path, acp_backend=ACP_BACKEND_OPENCODE)
    client._process_adapter = process_adapter_for(ACP_BACKEND_OPENCODE)
    issue, _remedy = opencode_mod._verify_opencode_routing(
        client, ACP_BACKEND_OPENCODE, ["opencode", "debug", "config"], "{}"
    )
    assert issue == ""
    assert client._harness_read_back().config_model == "opencode/big-pickle"


class TestABadKeyNamesTheFix:
    def test_opencode_shows_its_signed_out_message(self):
        text = _format_acp_error(_BAD_KEY_ERROR, backend=ACP_BACKEND_OPENCODE)
        assert text.startswith(host_auth.signed_out_message(ACP_BACKEND_OPENCODE))

    def test_the_phrase_does_not_classify_another_harness(self):
        text = _format_acp_error(_BAD_KEY_ERROR, backend=ACP_BACKEND_KIRO)
        assert host_auth.signed_out_message(ACP_BACKEND_OPENCODE) not in text
        assert "Incorrect API key provided" in text

    def test_the_raised_error_is_terminal(self):
        from kiro_crew.acp.transport_errors import _raise_acp_error

        with pytest.raises(AcpError) as info:
            _raise_acp_error(_BAD_KEY_ERROR, backend=ACP_BACKEND_OPENCODE)
        assert info.value.transient is False


#: OpenCode 1.19.6 on Amazon Bedrock with an AWS profile, under the credential mask.
_NO_AWS_CREDENTIAL_ERROR = {
    "code": -32603,
    "data": {"errorName": "UnknownError", "service": "session"},
    "message": "Internal error: AWS credential provider failed: Could not load credentials "
    "from any providers. Please ensure your credential provider returns valid AWS "
    "credentials with accessKeyId and secretAccessKey properties.",
}
_REFUSED_BY_BEDROCK_ERROR = {
    "code": -32603,
    "data": {"errorName": "APIError", "service": "session"},
    "message": "Internal error: AccessDeniedException: not authorized",
}


class TestAHiddenAwsProfileNamesTheMask:
    def test_a_turn_with_no_aws_credential_names_the_mask_and_the_key(self):
        """Through the prompt-error path OpenCode's own transport raises on."""
        client = AcpClient(acp_backend=ACP_BACKEND_OPENCODE)
        with pytest.raises(AcpError) as info:
            pi_steer_turn.raise_prompt_error(client, _NO_AWS_CREDENTIAL_ERROR, None)
        text = str(info.value)
        assert text == host_auth.bedrock_auth_remedy(ACP_BACKEND_OPENCODE)
        assert "OpenCode's own credential mask plan exposes no files under ~/.aws" in text
        assert "Bedrock API key" in text and "`opencode auth login`" in text
        assert info.value.transient is False
        # The SDK's own words stay available for the log.
        assert "Could not load credentials" in info.value.raw_detail

    def test_the_message_is_true_of_the_real_mask(self):
        home = os.path.expanduser("~")
        hidden = adapter_hidden_credential_dirs(ACP_BACKEND_OPENCODE)
        assert os.path.join(home, ".aws") in hidden
        exposed = adapter_expose_files(ACP_BACKEND_OPENCODE, hidden)
        assert not [path for path in exposed if ".aws" in path]

    def test_a_refused_key_is_not_answered_with_an_aws_sign_in(self):
        text = _format_acp_error(_REFUSED_BY_BEDROCK_ERROR, backend=ACP_BACKEND_OPENCODE)
        assert text == host_auth.bedrock_auth_remedy(ACP_BACKEND_OPENCODE)
        assert "aws sso login" not in text

    def test_another_harness_keeps_the_sdk_text(self):
        text = _format_acp_error(_NO_AWS_CREDENTIAL_ERROR, backend=ACP_BACKEND_CLAUDE)
        assert "Could not load credentials from any providers" in text
        assert "OpenCode" not in text


#: ``opencode debug config`` for an ``opencode.json`` whose Bedrock provider names a profile.
_BEDROCK_PROFILE_CONFIG = (
    'banner\n{"permission": "ask", "provider": {"amazon-bedrock": '
    '{"options": {"profile": "mask-test", "region": "us-east-1"}}}}'
)
_BEDROCK_MODEL = "amazon-bedrock/anthropic.claude-opus-5-5"


def _read_back_profile(tmp_path, monkeypatch, stdout: str):
    class _Completed:
        returncode = 0
        stderr = ""

    _Completed.stdout = stdout
    monkeypatch.setattr(opencode_mod.subprocess_mod, "run", lambda *_a, **_kw: _Completed())
    client = AcpClient(work_dir=tmp_path, acp_backend=ACP_BACKEND_OPENCODE)
    client._process_adapter = process_adapter_for(ACP_BACKEND_OPENCODE)
    issue, _remedy = opencode_mod._verify_opencode_routing(
        client, ACP_BACKEND_OPENCODE, ["opencode", "debug", "config"], "{}"
    )
    assert issue == ""
    return getattr(client._harness_read_back(), "bedrock_profile", None)


def _provider(backend: str, profile: str, model: str):
    from kiro_crew.providers.acp import AcpProvider

    provider = AcpProvider.__new__(AcpProvider)
    client = SimpleNamespace(
        backend=backend,
        _model=model,
        _resolved_model_id=model,
        _harness_read_back=lambda: HarnessReadBack(bedrock_profile=profile),
    )
    provider._client = client
    return provider


def _profile(provider) -> str | None:
    """The provider's warned profile, or ``None`` on a provider that has no such answer."""
    read = getattr(provider, "hidden_aws_profile", None)
    return read() if callable(read) else None


def _capture_rows(monkeypatch) -> list:
    from kiro_crew.dashboard import state as state_mod

    rows: list = []

    def _append(_state, _slot, role, text, cls="", *, meta=None, **_kw):
        rows.append((role, text, cls, meta))

    monkeypatch.setattr(state_mod, "append_and_surface", _append)
    return rows


class TestAHiddenAwsProfileIsNamedAtSessionStart:
    """Before the first prompt, the chat says the Bedrock profile cannot load."""

    def test_the_read_back_records_the_bedrock_profile(self, tmp_path, monkeypatch):
        monkeypatch.delenv("AWS_PROFILE", raising=False)
        monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK", raising=False)
        assert _read_back_profile(tmp_path, monkeypatch, _BEDROCK_PROFILE_CONFIG) == "mask-test"

    def test_aws_profile_alone_records_nothing(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AWS_PROFILE", "shell-profile")
        monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK", raising=False)
        assert _read_back_profile(tmp_path, monkeypatch, 'banner\n{"permission": "ask"}') == ""

    def test_a_bedrock_key_in_the_env_records_nothing(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "stand-in-key")
        assert _read_back_profile(tmp_path, monkeypatch, _BEDROCK_PROFILE_CONFIG) == ""

    def test_a_bedrock_session_is_warned_with_the_key_route(self):
        assert _profile(_provider(ACP_BACKEND_OPENCODE, "mask-test", _BEDROCK_MODEL)) == "mask-test"
        text = host_auth.hidden_aws_profile_notice("mask-test")
        assert "'mask-test'" in text
        assert "Unless you saved a Bedrock API key" in text
        assert "Could not load credentials from any providers" in text
        assert "`opencode auth login`" in text
        # Said before any call, so not as a failed authentication.
        assert "Bedrock authentication failed" not in text

    def test_a_session_on_no_known_model_yet_is_warned(self):
        assert _profile(_provider(ACP_BACKEND_OPENCODE, "mask-test", "")) == "mask-test"

    def test_another_provider_model_is_not_warned(self):
        provider = _provider(ACP_BACKEND_OPENCODE, "mask-test", "anthropic/claude-opus-5-5")
        assert _profile(provider) == ""

    def test_another_harness_is_not_warned(self):
        assert _profile(_provider(ACP_BACKEND_CLAUDE, "mask-test", _BEDROCK_MODEL)) == ""

    def test_the_chat_shows_it_once_with_its_notice_name(self, monkeypatch):
        from kiro_crew.dashboard import aws_profile_notice as notice
        from kiro_crew.dashboard import gateway_notice as gn

        rows = _capture_rows(monkeypatch)
        slot = SimpleNamespace(_session_notice_marks=[])
        provider = _provider(ACP_BACKEND_OPENCODE, "mask-test", _BEDROCK_MODEL)
        notice.surface_hidden_aws_profile(object(), slot, provider)
        notice.surface_hidden_aws_profile(object(), slot, provider)
        meta = gn.gateway_notice_meta(
            gn.GATEWAY_NOTICE_OPENCODE_AWS_PROFILE_HIDDEN, profile="mask-test"
        )
        text = host_auth.hidden_aws_profile_notice("mask-test")
        assert rows == [("notice", text, "msg msg-warn", meta)]

    def test_a_provider_with_nothing_to_say_shows_no_row(self, monkeypatch):
        from kiro_crew.dashboard import aws_profile_notice as notice

        rows = _capture_rows(monkeypatch)
        provider = _provider(ACP_BACKEND_OPENCODE, "", _BEDROCK_MODEL)
        notice.surface_hidden_aws_profile(object(), SimpleNamespace(), provider)
        assert rows == []

    def test_an_eager_start_shows_it_before_any_turn(self, monkeypatch):
        """The first turn finds an eager-started session warm, so the start gives the row."""
        from kiro_crew.dashboard.chat_turn import eager_spawn

        rows = _capture_rows(monkeypatch)

        async def _kept(*_a, **_kw):
            return False

        # The owner's functions run on the chat runner's globals, so that is what is patched.
        glb = eager_spawn._keep_claimed_session.__globals__
        monkeypatch.setitem(glb, "_remove_if_slot_closed", _kept)
        monkeypatch.setitem(glb, "_remove_if_bindings_changed", _kept)
        monkeypatch.setitem(glb, "settle_effort_overlay_clear", lambda *_a, **_kw: None)
        sessions = MagicMock()
        sessions.allocation_requested_model.return_value = _BEDROCK_MODEL
        slot = SimpleNamespace(_session_notice_marks=[])
        claim = SimpleNamespace(overlay_mark=None, requested_model=_BEDROCK_MODEL)
        provider = _provider(ACP_BACKEND_OPENCODE, "mask-test", _BEDROCK_MODEL)
        kept = asyncio.run(
            eager_spawn._keep_claimed_session(
                object(), slot, sessions, "k", claim, (provider, True, False), ("",) * 6
            )
        )
        assert kept is True
        assert [row[3] for row in rows] == [
            {"notice": "opencode_aws_profile_hidden", "notice_args": {"profile": "mask-test"}}
        ]
