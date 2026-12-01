"""Comprehensive test suite for `chatty-sdk` (Python Server SDK).

Includes cross-verification proving tokens minted by `chatty_sdk.mint_identity_token`
verify cleanly with PyJWT and match Chatty backend's `contact_identity` contract.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
from pathlib import Path
import sys
import time
from typing import Any, Optional

import jwt
import pytest

# Ensure local sdks/python package is importable directly from repo checkout
SDK_ROOT = Path(__file__).resolve().parents[1]
if str(SDK_ROOT) not in sys.path:
    sys.path.insert(0, str(SDK_ROOT))

from chatty_sdk import (  # noqa: E402
    AsyncChattyClient,
    ChattyAPIError,
    ChattyClient,
    mint_identity_token,
    sign_standard_webhook,
    verify_identity_token,
    verify_webhook_signature,
)
from chatty_sdk.client import _RawResponse  # noqa: E402


def test_mint_identity_token_cross_verifies_with_pyjwt_and_backend_contact_identity():
    bot_id = "11111111-2222-4333-8444-555555555555"
    secret = "chatty-signing-secret-32-bytes-minimum-key"
    now = int(time.time())

    token = mint_identity_token(
        bot_id=bot_id,
        signing_secret=secret,
        user_id="usr_9001",
        email="sara@acme.com",
        name="Sara Connor",
        avatar_url="https://cdn.acme.com/sara.png",
        custom_attributes={"plan": "enterprise", "seats": 100, "vip": True},
        ttl_seconds=240,
        issued_at=now,
    )

    # 1. Cross-verify with PyJWT (the exact library used by Chatty backend)
    pyjwt_claims = jwt.decode(
        token,
        secret,
        algorithms=["HS256"],
        audience=f"chatty:{bot_id}",
        issuer="chatty-customer",
        options={"require": ["sub", "iat", "exp", "aud", "iss"]},
    )
    assert pyjwt_claims["sub"] == "usr_9001"
    assert pyjwt_claims["aud"] == f"chatty:{bot_id}"
    assert pyjwt_claims["iss"] == "chatty-customer"
    assert pyjwt_claims["exp"] - pyjwt_claims["iat"] == 240
    assert pyjwt_claims["profile"]["email"] == "sara@acme.com"
    assert pyjwt_claims["profile"]["avatar_url"] == "https://cdn.acme.com/sara.png"
    assert pyjwt_claims["profile"]["custom_attributes"] == {"plan": "enterprise", "seats": 100, "vip": True}

    # 2. Cross-verify with stdlib verify_identity_token
    stdlib_claims = verify_identity_token(token, secret, bot_id, now=now + 5)
    assert stdlib_claims == pyjwt_claims

    # 3. Cross-verify directly against backend's `app.services.contact_identity.verify_identity` when repo backend is present
    backend_root = SDK_ROOT.parents[1] / "backend"
    if backend_root.is_dir():
        if str(backend_root) not in sys.path:
            sys.path.insert(0, str(backend_root))
        import os

        os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
        os.environ.setdefault("SUPABASE_SECRET_KEY", "sb_secret_test")
        os.environ.setdefault("BYOK_ENCRYPTION_KEY", "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
        try:
            from google import genai as _genai
            _genai.Client = lambda *a, **k: object()
        except Exception:
            pass
        from app.services.contact_identity import verify_identity

        ext_id, profile = verify_identity(token, secret, bot_id)
        assert ext_id == "usr_9001"
        assert profile["email"] == "sara@acme.com"
        assert profile["custom_attributes"]["plan"] == "enterprise"


def test_mint_identity_token_validation_guards():
    with pytest.raises(ValueError):
        mint_identity_token("bot-1", "sec", "u1", ttl_seconds=301)
    with pytest.raises(ValueError):
        mint_identity_token("bot-1", "sec", "u1", ttl_seconds=0)
    with pytest.raises(ValueError):
        mint_identity_token("bot-1", "sec", "u1", avatar_url="http://not-https.example/a.png")
    with pytest.raises(ValueError):
        mint_identity_token("bot-1", "sec", "u1", custom_attributes={"role": "owner"})
    with pytest.raises(ValueError):
        mint_identity_token("bot-1", "sec", "u1", custom_attributes={"nested": {"a": 1}})


def test_verify_webhook_signature_standard_and_legacy():
    secret = "whsec_" + base64.b64encode(b"0123456789abcdef0123456789abcdef").decode("ascii")
    raw_body = b'{"event":"meeting.booked","bot_id":"bot-1","data":{"lead":"jane@acme.com"}}'
    now = 1_760_000_000

    headers = sign_standard_webhook(raw_body, secret, webhook_id="msg_py_1", timestamp=now)
    res_ok = verify_webhook_signature(raw_body, headers, secret, tolerance_seconds=300, now=now + 60)
    assert res_ok.valid is True
    assert bool(res_ok) is True
    assert res_ok.scheme == "standard-webhooks"
    assert res_ok.webhook_id == "msg_py_1"

    # Tampered body rejected
    res_tampered = verify_webhook_signature(raw_body + b"!", headers, secret, now=now + 60)
    assert res_tampered.valid is False
    assert res_tampered.reason == "signature_mismatch"

    # Replay older than tolerance rejected
    res_expired = verify_webhook_signature(raw_body, headers, secret, tolerance_seconds=300, now=now + 301)
    assert res_expired.valid is False
    assert res_expired.reason == "timestamp_outside_replay_window"

    # Legacy X-Chatty-Signature (`sha256=<hex>` and bare `<hex>`)
    legacy_secret = "legacy-secret-key"
    expected_hex = hmac.new(legacy_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()

    res_prefixed = verify_webhook_signature(
        raw_body,
        {"X-Chatty-Signature": f"sha256={expected_hex}"},
        legacy_secret,
    )
    assert res_prefixed.valid is True
    assert res_prefixed.scheme == "legacy-chatty"

    res_bare = verify_webhook_signature(
        raw_body,
        {"x-chatty-signature": expected_hex},
        legacy_secret,
    )
    assert res_bare.valid is True

    res_bad_legacy = verify_webhook_signature(
        raw_body,
        {"X-Chatty-Signature": "sha256=" + ("0" * 64)},
        legacy_secret,
    )
    assert res_bad_legacy.valid is False
    assert res_bad_legacy.reason == "signature_mismatch"


def test_sync_chatty_client_retries_idempotency_and_resources():
    calls: list[dict[str, Any]] = []
    attempts = {"post_bot": 0}

    def fake_transport(method: str, url: str, headers: dict[str, str], body: Optional[bytes], timeout: float) -> _RawResponse:
        calls.append({"method": method, "url": url, "headers": dict(headers), "body": body})
        if method == "POST" and url.endswith("/api/v1/bots"):
            attempts["post_bot"] += 1
            if attempts["post_bot"] == 1:
                return _RawResponse(503, {"retry-after": "0"}, '{"detail":"temporary outage"}')
            return _RawResponse(201, {"x-request-id": "req-py-1"}, '{"id":"bot-py-1","name":"PyBot"}')
        if url.endswith("/api/v1/orgs/org-1/audit/verify"):
            return _RawResponse(200, {}, '{"ok":true,"org_id":"org-1","valid":true,"checked_count":3,"first_broken_index":null,"reason":null}')
        if url.endswith("/api/v1/bad"):
            return _RawResponse(403, {"x-request-id": "req-403"}, '{"detail":"Insufficient scope"}')
        return _RawResponse(200, {}, '{"ok":true,"sources":[],"leads":[],"webhooks":[],"plugins":[],"servers":[]}')

    with ChattyClient(
        api_key="chatty_sk_py_test",
        base_url="https://api.example.test",
        retry_base_seconds=0.005,
        max_retries=2,
        transport=fake_transport,
    ) as client:
        bot = client.bots.create({"name": "PyBot"})
        assert bot["id"] == "bot-py-1"
        assert len(calls) == 2
        assert calls[0]["headers"]["Authorization"] == "Bearer chatty_sk_py_test"
        assert calls[0]["headers"]["Idempotency-Key"] == calls[1]["headers"]["Idempotency-Key"]

        client.knowledge.upload_text("Docs", "Hello world")
        client.knowledge.crawl_url("https://docs.example.test")
        client.knowledge.list()
        client.knowledge.delete("src-1")
        client.leads.list(limit=10, offset=0)
        client.leads.export(bot_id="bot-py-1")
        client.webhooks.list()
        client.webhooks.create("https://hooks.example.test", ["lead.created"])
        client.webhooks.delete("wh-1")
        client.gdpr.export_contact("bot-py-1")
        client.gdpr.erase_contact("bot-py-1", "contact-1")
        client.orgs.list()
        audit = client.orgs.verify_audit_chain("org-1")
        assert audit["valid"] is True
        client.plugins.list("bot-py-1")
        client.plugins.install("bot-py-1", {"id": "acme.p"})
        client.plugins.list_mcp_servers("bot-py-1")
        client.plugins.add_mcp_server("bot-py-1", {"name": "ERP", "url": "https://mcp.example/rpc"})

        with pytest.raises(ChattyAPIError) as exc_info:
            client.request("GET", "/api/v1/bad")
        assert exc_info.value.status_code == 403
        assert exc_info.value.request_id == "req-403"


def test_async_chatty_client_retries_and_resources():
    seen: list[tuple[str, str]] = []
    attempts = {"count": 0}

    async def fake_async_transport(
        method: str,
        url: str,
        headers: dict[str, str],
        body: Optional[bytes],
        timeout: float,
    ) -> _RawResponse:
        seen.append((method, url))
        if url.endswith("/api/v1/bots/bot-1/mcp-servers") and method == "POST":
            attempts["count"] += 1
            if attempts["count"] == 1:
                return _RawResponse(429, {"retry-after": "0"}, '{"detail":"rate limited"}')
            return _RawResponse(201, {}, '{"ok":true,"server":{"id":"srv-async-1"}}')
        return _RawResponse(200, {}, '{"ok":true,"organizations":[{"id":"org-1"}]}')

    async def _run() -> None:
        async with AsyncChattyClient(
            api_key="chatty_sk_async_test",
            base_url="https://api.example.test",
            retry_base_seconds=0.005,
            max_retries=2,
            async_transport=fake_async_transport,
        ) as client:
            orgs = await client.orgs.list()
            assert orgs["organizations"][0]["id"] == "org-1"
            srv = await client.plugins.add_mcp_server(
                "bot-1",
                {"name": "ERP", "url": "https://mcp.example/rpc"},
            )
            assert srv["server"]["id"] == "srv-async-1"
            assert attempts["count"] == 2

    asyncio.run(_run())
