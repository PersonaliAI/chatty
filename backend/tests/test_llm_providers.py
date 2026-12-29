"""plugins/llm_providers.py (BYOK) tests - verifies the LiteLLM request shape
per provider without hitting a real API. Usage logging is stubbed out since
it talks to Supabase (see test_ai_client.py / test_integration_live.py for
paths that exercise real network calls).

Uses asyncio.run() rather than a pytest-async plugin - the rest of this
suite is plain sync pytest, and this is the only place that needs to await
anything, so a wrapper is simpler than adding a new test dependency."""
import asyncio

import litellm
import pytest

from plugins import ai_client, llm_providers


class _FakeMessage:
    content = "hello from fake"
    tool_calls = None


class _FakeChoice:
    message = _FakeMessage()


class _FakeUsage:
    prompt_tokens = 5
    completion_tokens = 3
    total_tokens = 8


class _FakeResponse:
    choices = [_FakeChoice()]
    usage = _FakeUsage()


@pytest.fixture(autouse=True)
def _stub_litellm_and_logging(monkeypatch):
    captured: dict = {}

    async def fake_acompletion(**kwargs):
        captured["kwargs"] = kwargs
        return _FakeResponse()

    async def fake_log_usage(**kwargs):
        return None

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)
    monkeypatch.setattr(ai_client, "_log_usage", fake_log_usage)
    return captured


def _run(provider, model, captured, **overrides):
    kwargs = dict(
        provider=provider, api_key="sk-fake", model=model,
        system_prompt="You are a helpful bot.",
        history=[{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}],
        user_text="what is your name?",
        bot_id="bot-123", session_id="sess-456",
    )
    kwargs.update(overrides)
    reply = asyncio.run(llm_providers.generate_simple_reply(**kwargs))
    assert reply == "hello from fake"
    return captured["kwargs"]


def test_openai_uses_default_model_and_temperature(_stub_litellm_and_logging):
    kwargs = _run("openai", None, _stub_litellm_and_logging)
    assert kwargs["model"] == "openai/gpt-6.2-sol"
    assert kwargs["temperature"] == 0.2
    assert "base_url" not in kwargs


def test_anthropic_omits_temperature(_stub_litellm_and_logging):
    kwargs = _run("anthropic", None, _stub_litellm_and_logging)
    assert kwargs["model"] == "anthropic/claude-sonnet-5-6"
    assert "temperature" not in kwargs


def test_openrouter_sets_base_url_and_preserves_vendor_slash(_stub_litellm_and_logging):
    kwargs = _run("openrouter", "mistralai/mistral-large", _stub_litellm_and_logging)
    assert kwargs["model"] == "openrouter/mistralai/mistral-large"
    assert kwargs["base_url"] == "https://openrouter.ai/api/v1"


def test_messages_put_system_prompt_first_then_history_then_user_text(_stub_litellm_and_logging):
    kwargs = _run("openai", None, _stub_litellm_and_logging)
    assert kwargs["messages"] == [
        {"role": "system", "content": "You are a helpful bot."},
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
        {"role": "user", "content": "what is your name?"},
    ]


def test_history_entries_with_empty_content_are_dropped(_stub_litellm_and_logging):
    kwargs = _run(
        "openai", None, _stub_litellm_and_logging,
        history=[{"role": "user", "content": ""}, {"role": "user", "content": "  "}, {"role": "user", "content": "real"}],
        user_text="hi",
    )
    assert kwargs["messages"] == [
        {"role": "system", "content": "You are a helpful bot."},
        {"role": "user", "content": "real"},
        {"role": "user", "content": "hi"},
    ]


def test_unknown_provider_raises_before_calling_litellm(_stub_litellm_and_logging):
    with pytest.raises(ValueError, match="Unknown BYOK provider"):
        asyncio.run(llm_providers.generate_simple_reply(
            provider="cohere", api_key="sk-fake", model="command-r",
            system_prompt="sys", history=[], user_text="hi",
        ))
    assert "kwargs" not in _stub_litellm_and_logging


@pytest.mark.parametrize(
    ("provider", "retired_id", "expected_model"),
    [
        ("anthropic", "claude-3-7-sonnet", "anthropic/claude-sonnet-5-6"),
        ("anthropic", "claude-3-5-sonnet", "anthropic/claude-sonnet-5-6"),
        ("anthropic", "claude-3-5-sonnet-latest", "anthropic/claude-sonnet-5-6"),
        ("anthropic", "claude-3-5-haiku", "anthropic/claude-haiku-5-5"),
        ("anthropic", "claude-3-opus", "anthropic/claude-opus-5-6"),
        ("openai", "o1", "openai/gpt-6.3-astra"),
        ("openai", "o3-mini", "openai/gpt-6.2-sol"),
        ("openai", "gpt-5-turbo", "openai/gpt-6.2-sol"),
        ("openai", "gpt-4o", "openai/gpt-6.2-sol"),
        ("openai", "gpt-4o-mini", "openai/gpt-6-luna"),
    ],
)
def test_retired_byok_models_auto_migrate_to_active_successors(
    _stub_litellm_and_logging, provider, retired_id, expected_model
):
    kwargs = _run(provider, retired_id, _stub_litellm_and_logging)
    assert kwargs["model"] == expected_model


def test_bot_model_catalog_contains_no_retired_models():
    from app.routers import bots

    resp = asyncio.run(bots.list_available_models(user={"id": "test-user"}))
    ids = {m["id"] for m in resp["models"]}
    retired_ids = set(llm_providers.RETIRED_MODEL_REPLACEMENTS.keys())
    assert ids.isdisjoint(retired_ids), f"Retired models still in catalog: {ids & retired_ids}"
    assert {"claude-sonnet-5-6", "claude-opus-5-6", "claude-haiku-5-5", "claude-fable-5-2"}.issubset(ids)
    assert {"gpt-6.3-astra", "gpt-6.2-sol", "gpt-6.1-terra", "gpt-6-luna"}.issubset(ids)


def test_widget_brain_byok_failure_fails_closed_without_billing_platform(monkeypatch):
    """When a customer's BYOK call fails, Chatty must NOT silently fall back
    to the platform Google/Vertex account by default (prevents silent cost leak)."""
    from types import SimpleNamespace
    from app.core import config as app_config
    from plugins import widget_brain

    monkeypatch.setattr(app_config, "BYOK_FALLBACK_TO_PLATFORM", False)

    platform_calls = []

    async def fake_platform_stream(**kwargs):
        platform_calls.append(kwargs)
        return {"text": "platform reply", "tool_calls": [], "message": {"role": "assistant", "content": "platform reply"}}

    async def fake_byok_fail(**kwargs):
        raise RuntimeError("404 model_not_found")

    async def fake_list_history(**kwargs):
        return []

    async def fake_run_db(_fn):
        return SimpleNamespace(data=[])

    monkeypatch.setattr(ai_client, "chat_stream", fake_platform_stream)
    monkeypatch.setattr(llm_providers, "generate_chat_completion", fake_byok_fail)
    monkeypatch.setattr(llm_providers, "decrypt_api_key", lambda _enc: "sk-ant-customer")
    monkeypatch.setattr(widget_brain.conversation_repository, "list_history", fake_list_history)
    monkeypatch.setattr(widget_brain, "run_db", fake_run_db)
    monkeypatch.setattr(widget_brain, "_run_plugin_hook_safe", lambda *a, **kw: _async_dict({}))

    streamed = []

    async def on_token(tok: str):
        streamed.append(tok)

    bot = {
        "id": "bot-byok-1",
        "name": "Acme Bot",
        "selected_model": "claude-sonnet-5-6",
        "byok_provider": "anthropic",
        "byok_api_key_encrypted": "enc-key",
    }
    res = asyncio.run(widget_brain.run_widget_assistant(
        bot_id="bot-byok-1",
        owner_user={"id": "owner-1", "auth_user_id": "owner-1", "email": "owner@example.com"},
        bot=bot,
        session_id="sess-1",
        text="Hello?",
        visitor_timezone="UTC",
        on_token=on_token,
    ))

    assert platform_calls == [], "Must not silently bill platform Google/Vertex account when BYOK fails"
    assert "configured AI provider" in res["reply"]
    assert streamed == [res["reply"]]


def test_widget_brain_byok_opt_in_platform_fallback_uses_valid_google_model(monkeypatch):
    """When CHATTY_BYOK_FALLBACK_TO_PLATFORM=true, fallback must call a valid
    Google model (MODEL_NAME), never an invalid 'gemini/<byok_model>' string."""
    from types import SimpleNamespace
    from app.core import config as app_config
    from plugins import widget_brain

    monkeypatch.setattr(app_config, "BYOK_FALLBACK_TO_PLATFORM", True)

    platform_calls = []

    async def fake_platform_stream(**kwargs):
        platform_calls.append(kwargs)
        return {"text": "fallback ok", "tool_calls": [], "message": {"role": "assistant", "content": "fallback ok"}}

    async def fake_byok_fail(**kwargs):
        raise RuntimeError("404 model_not_found")

    async def fake_list_history(**kwargs):
        return []

    async def fake_run_db(_fn):
        return SimpleNamespace(data=[])

    monkeypatch.setattr(ai_client, "chat_stream", fake_platform_stream)
    monkeypatch.setattr(llm_providers, "generate_chat_completion", fake_byok_fail)
    monkeypatch.setattr(llm_providers, "decrypt_api_key", lambda _enc: "sk-ant-customer")
    monkeypatch.setattr(widget_brain.conversation_repository, "list_history", fake_list_history)
    monkeypatch.setattr(widget_brain, "run_db", fake_run_db)
    monkeypatch.setattr(widget_brain, "_run_plugin_hook_safe", lambda *a, **kw: _async_dict({}))

    bot = {
        "id": "bot-byok-2",
        "name": "Acme Bot",
        "selected_model": "claude-sonnet-5-6",
        "byok_provider": "anthropic",
        "byok_api_key_encrypted": "enc-key",
    }
    res = asyncio.run(widget_brain.run_widget_assistant(
        bot_id="bot-byok-2",
        owner_user={"id": "owner-1", "auth_user_id": "owner-1", "email": "owner@example.com"},
        bot=bot,
        session_id="sess-2",
        text="Hello?",
        visitor_timezone="UTC",
    ))

    assert len(platform_calls) == 1
    assert "claude" not in platform_calls[0]["model"].lower()
    assert res["reply"] == "fallback ok"


async def _async_dict(d):
    return d
