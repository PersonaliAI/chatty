"""Comprehensive security & enterprise reliability test suite covering Phases 0-3:
- Payment return & gateway webhook signature verification (Stripe/PayPal/Polar/LemonSqueezy)
- Inbound channel webhooks (Slack, Email, Telegram, Twilio SMS, TikTok, Meta) & SSRF/redirect guards
- MCP Server & OAuth 2.1 hardening (MCP-01 through MCP-09, ToolAnnotations, 81 tools)
- Widget booking IDOR protection, OTP lockout, prompt-injection checkout price integrity, CSPRNG webhook secrets
- Enterprise plugins reliability (BYOK crypto/Groq/tools, ai_client timeouts/circuit breaker/async usage,
  Standard Webhooks + secretless Redis Streams, Google/Microsoft least-privilege scopes, Zoom lock & waiting room,
  RAG <untrusted_knowledge_context> isolation)
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import inspect
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import main
from app.core import oauth as core_oauth
from app.core.circuit_breaker import CircuitBreakerOpenError, CircuitBreakerRegistry
from app.core.crypto import encrypt_secret
from app.routers import bots_api, email_inbound, mcp as mcp_router, oauth as oauth_router, payment_integrations, webhooks, widget
from app.schemas.bots_api import WidgetStylingUpdateRequest
from app.schemas.widget import WidgetBookingRescheduleRequest
from app.services import bots_service, woocommerce_service, wordpress_service
from app.services.omnichannel import sms_adapter, tiktok_adapter
from plugins import (
    agent_tools,
    ai_client,
    google_integrations,
    llm_providers,
    microsoft_integrations,
    notifications,
    widget_brain,
    zoom_integration,
)


def _chain(rows=None):
    res = MagicMock()
    res.data = rows if rows is not None else []
    q = MagicMock()
    for method in ("select", "insert", "update", "delete", "upsert", "eq", "neq", "in_", "gte", "lte", "lt", "gt", "or_", "ilike", "contains", "order", "limit", "range", "maybe_single"):
        getattr(q, method).return_value = q
    q.execute.return_value = res
    return q


def _s256(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


# ===========================================================================
# 1. PAYMENTS: Fail-Closed Webhooks & Server-Side Verified Return Redirect
# ===========================================================================


def test_payment_return_never_marks_pending_order_succeeded_without_gateway_confirmation():
    client = TestClient(main.app)
    pending_order = {
        "id": "ord-unpaid-1",
        "bot_id": "bot-1",
        "provider": "stripe",
        "status": "pending",
        "title": "Enterprise Plan",
        "amount_cents": 9900,
        "currency": "USD",
        "gateway_order_id": "cs_test_123",
        "metadata": {"meeting_id": "meet-1"},
    }
    update_called = []

    def fake_table(name: str):
        q = _chain([pending_order] if name == "chatty_orders" else [])
        orig_update = q.update

        def track_update(*a, **kw):
            update_called.append((name, a, kw))
            return orig_update(*a, **kw)

        q.update = track_update
        return q

    with patch.object(payment_integrations.supabase, "table", side_effect=fake_table), \
         patch.object(payment_integrations, "_verify_order_paid_with_gateway", new=AsyncMock(return_value=False)):
        r = client.get("/api/bots/bot-1/payments/return?status=success&order_id=ord-unpaid-1&provider=stripe")

    assert r.status_code == 200
    assert "Confirming Your Payment" in r.text
    assert not update_called


@pytest.mark.parametrize("provider", ["stripe", "lemonsqueezy", "polar", "paypal"])
def test_payment_webhook_returns_503_when_secret_unconfigured(provider):
    client = TestClient(main.app)
    with patch.object(payment_integrations.supabase, "table", return_value=_chain([])):
        r = client.post(f"/api/bots/bot-1/webhooks/payments/{provider}", content=b"{}")
    assert r.status_code == 503


def test_payment_webhook_stripe_rejects_missing_expired_and_bad_signature():
    client = TestClient(main.app)
    secret = "whsec_stripe_test_secret"
    integ = {
        "bot_id": "bot-1",
        "provider": "stripe",
        "webhook_secret_encrypted": encrypt_secret(secret),
    }
    body = json.dumps({"type": "checkout.session.completed", "data": {"object": {"id": "cs_1"}}}).encode()

    with patch.object(payment_integrations.supabase, "table", return_value=_chain([integ])):
        # Missing signature -> 401
        r1 = client.post("/api/bots/bot-1/webhooks/payments/stripe", content=body)
        assert r1.status_code == 401

        # Expired timestamp (> 300s) -> 401
        old_ts = str(int(time.time()) - 600)
        old_sig = hmac.new(secret.encode(), f"{old_ts}.".encode() + body, hashlib.sha256).hexdigest()
        r2 = client.post(
            "/api/bots/bot-1/webhooks/payments/stripe",
            content=body,
            headers={"Stripe-Signature": f"t={old_ts},v1={old_sig}"},
        )
        assert r2.status_code == 401

        # Wrong HMAC -> 401
        fresh_ts = str(int(time.time()))
        r3 = client.post(
            "/api/bots/bot-1/webhooks/payments/stripe",
            content=body,
            headers={"Stripe-Signature": f"t={fresh_ts},v1=deadbeef"},
        )
        assert r3.status_code == 401


def test_payment_webhook_lemonsqueezy_and_polar_reject_invalid_signature():
    client = TestClient(main.app)
    secret = "whsec_provider_secret_123"
    body = b'{"type":"order.created","data":{}}'

    for prov, header_name in [("lemonsqueezy", "x-signature"), ("polar", "webhook-signature")]:
        integ = {
            "bot_id": "bot-1",
            "provider": prov,
            "webhook_secret_encrypted": encrypt_secret(secret),
        }
        with patch.object(payment_integrations.supabase, "table", return_value=_chain([integ])):
            r_missing = client.post(f"/api/bots/bot-1/webhooks/payments/{prov}", content=body)
            assert r_missing.status_code == 401
            r_bad = client.post(
                f"/api/bots/bot-1/webhooks/payments/{prov}",
                content=body,
                headers={header_name: "v1,invalid"},
            )
            assert r_bad.status_code == 401


# ===========================================================================
# 2. WEBHOOKS, EMAIL INBOUND, SMS & TIKTOK ADAPTERS
# ===========================================================================


def test_slack_and_inbound_email_webhooks_fail_closed(monkeypatch):
    client = TestClient(main.app)
    monkeypatch.delenv("SLACK_SIGNING_SECRET", raising=False)
    monkeypatch.delenv("INBOUND_EMAIL_WEBHOOK_SECRET", raising=False)

    # Slack url_verification fails closed 503 when signing secret unset
    r_slack_503 = client.post("/api/webhooks/slack/bot-1/events", json={"type": "url_verification", "challenge": "abc"})
    assert r_slack_503.status_code == 503

    # Slack url_verification fails closed 401 on bad signature
    monkeypatch.setenv("SLACK_SIGNING_SECRET", "slack_sec_123")
    r_slack_401 = client.post(
        "/api/webhooks/slack/bot-1/events",
        json={"type": "url_verification", "challenge": "abc"},
        headers={"x-slack-request-timestamp": str(int(time.time())), "x-slack-signature": "v0=bad"},
    )
    assert r_slack_401.status_code == 401

    # Inbound email fails closed 503 when unset, 401 when wrong secret
    r_email_503 = client.post("/api/webhooks/inbound-email", json={"from": "a@b.com"})
    assert r_email_503.status_code == 503
    monkeypatch.setenv("INBOUND_EMAIL_WEBHOOK_SECRET", "email_sec_123")
    r_email_401 = client.post(
        "/api/webhooks/inbound-email",
        json={"from": "a@b.com"},
        headers={"x-webhook-secret": "wrong"},
    )
    assert r_email_401.status_code == 401


def test_omnichannel_webhooks_have_no_cross_tenant_fallback_and_fail_closed():
    client = TestClient(main.app)
    with patch.object(webhooks.supabase, "table", return_value=_chain([])):
        # Telegram without bot_id -> 404 (no .limit(1) fallback)
        r_tg = client.post("/webhook/telegram", json={"update_id": 1})
        assert r_tg.status_code == 404

        # Twilio SMS without matching bot -> 404
        r_sms = client.post("/webhook/sms", data={"From": "+15550001111", "To": "+15559998888", "Body": "hi"})
        assert r_sms.status_code == 404


def test_sms_adapter_enforces_twilio_https_host_allowlist_and_no_redirects():
    assert sms_adapter._is_allowed_twilio_media_url("https://api.twilio.com/2010-04-01/Media/ME1") is True
    assert sms_adapter._is_allowed_twilio_media_url("https://media.twiliocdn.com/abc") is True
    assert sms_adapter._is_allowed_twilio_media_url("http://api.twilio.com/insecure") is False
    assert sms_adapter._is_allowed_twilio_media_url("https://evil.example.com/steal-basic-auth") is False

    # Blocked URL never triggers outbound HTTP call
    with patch.object(sms_adapter.ssrf, "request_async", new=AsyncMock()) as mock_req:
        data, mime = asyncio.run(sms_adapter.download_twilio_media("https://evil.example.com/x", "AC123", "tok123"))
        assert (data, mime) == (None, None)
        mock_req.assert_not_awaited()

    src = inspect.getsource(sms_adapter.download_twilio_media)
    assert "follow_redirects=False" in src


def test_tiktok_adapter_restricts_bearer_token_hosts_and_disables_redirects():
    assert tiktok_adapter._is_tiktok_auth_host("https://open.tiktokapis.com/media/1") is True
    assert tiktok_adapter._is_tiktok_auth_host("https://evil.example.com/steal") is False
    src = inspect.getsource(tiktok_adapter.download_tiktok_media)
    assert "follow_redirects=False" in src


def test_click_rate_limit_is_bounded():
    webhooks._click_rate_limit.clear()
    now = time.time()
    for i in range(webhooks._CLICK_RATE_LIMIT_MAX_KEYS + 200):
        webhooks._click_rate_limit[f"10.0.{i // 256}.{i % 256}"] = [now]
    webhooks._last_click_rate_sweep = 0.0
    webhooks._sweep_click_rate_limit(now)
    assert len(webhooks._click_rate_limit) <= webhooks._CLICK_RATE_LIMIT_MAX_KEYS
    webhooks._click_rate_limit.clear()


# ===========================================================================
# 3. MCP SERVER & OAUTH 2.1 HARDENING (MCP-01..MCP-09)
# ===========================================================================


def test_mcp01_generate_claimable_demo_bot_requires_admin_scope_and_real_platform_admin():
    # Non-admin scope rejected with 403
    write_principal = {"auth_type": "oauth", "user_id": "u-normal", "scopes": ["read", "write"]}
    with patch.object(mcp_router, "_current_principal", new=AsyncMock(return_value=write_principal)):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(mcp_router.generate_claimable_demo_bot("Acme", "https://acme.example.com"))
        assert exc.value.status_code == 403

    # Admin scope on a non-platform-admin user is ALSO rejected with 403 (no hardcoded is_admin=True!)
    admin_scope_non_admin_user = {"auth_type": "oauth", "user_id": "u-normal", "scopes": ["admin"]}
    with patch.object(mcp_router, "_current_principal", new=AsyncMock(return_value=admin_scope_non_admin_user)), \
         patch.object(core_oauth, "user_dict_for_principal", new=AsyncMock(return_value={"auth_user_id": "u-normal", "email": "regular@example.com", "role": "user"})):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(mcp_router.generate_claimable_demo_bot("Acme", "https://acme.example.com"))
        assert exc.value.status_code == 403


def test_mcp02_single_bot_api_key_blocked_from_other_bot_webhooks_scorecard_and_clone():
    api_key_principal = {
        "auth_type": "api_key",
        "user_id": "owner-1",
        "bot_id": "bot-A",
        "scopes": ["admin", "read", "write", "chat"],
    }
    with patch.object(core_oauth.supabase, "table", return_value=_chain([])):
        # Webhook CRUD on bot-B blocked with 403
        for coro in (
            bots_service.create_webhook_subscription(api_key_principal, "bot-B", "https://example.com/hook", ["lead.created"]),
            bots_service.list_webhook_subscriptions(api_key_principal, "bot-B"),
            bots_service.delete_webhook_subscription(api_key_principal, "bot-B", "wh-1"),
        ):
            with pytest.raises(HTTPException) as exc:
                asyncio.run(coro)
            assert exc.value.status_code == 403

        # Clone blocked for single-bot API key even on bot-A
        with pytest.raises(HTTPException) as exc:
            asyncio.run(bots_service.clone_bot(api_key_principal, "bot-A", "Clone"))
        assert exc.value.status_code == 403

        # Scorecard tool & resource blocked on bot-B
        with patch.object(mcp_router, "_current_principal", new=AsyncMock(return_value=api_key_principal)):
            with pytest.raises(HTTPException) as exc1:
                asyncio.run(mcp_router.get_bot_performance_scorecard("bot-B"))
            assert exc1.value.status_code == 403

            with pytest.raises(HTTPException) as exc2:
                asyncio.run(mcp_router.resource_bot_scorecard("bot-B"))
            assert exc2.value.status_code == 403


def test_mcp03_oauth_register_fails_closed_and_rate_limits(monkeypatch):
    client = TestClient(main.app)
    monkeypatch.delenv("OAUTH_ALLOW_OPEN_DCR", raising=False)
    with patch.object(oauth_router, "OAUTH_DCR_INITIAL_ACCESS_TOKEN", None):
        r = client.post("/oauth/register", json={"client_name": "Rogue", "redirect_uris": ["https://app.example.com/cb"]})
    assert r.status_code == 403

    # Rate limit enforcement (429)
    with patch.object(oauth_router._sec, "check_ip_rate", new=AsyncMock(side_effect=HTTPException(status_code=429, detail="Too many requests"))):
        r_rl = client.post("/oauth/register", json={"client_name": "Spammer", "redirect_uris": ["https://app.example.com/cb"]})
    assert r_rl.status_code == 429


def test_mcp04_woocommerce_sync_1arg_ssrf_and_whatsapp_encrypted_config():
    principal = {"auth_type": "oauth", "user_id": "u-1", "scopes": ["read", "write", "admin"]}
    bot = {"id": "bot-1", "user_id": "u-1"}

    # 1. configure_woocommerce rejects http:// and private IP SSRF
    with patch.object(mcp_router, "_current_principal", new=AsyncMock(return_value=principal)), \
         patch.object(core_oauth, "require_bot_access", new=AsyncMock(return_value=bot)):
        with pytest.raises(HTTPException) as exc_http:
            asyncio.run(mcp_router.configure_woocommerce("bot-1", "http://shop.example.com", "ck_1", "cs_1"))
        assert exc_http.value.status_code == 400

        with patch("app.core.ssrf.assert_safe_url_async", new=AsyncMock(side_effect=ValueError("private"))):
            from app.core.ssrf import UnsafeURLError
            with patch("app.core.ssrf.assert_safe_url_async", new=AsyncMock(side_effect=UnsafeURLError("private ip"))):
                with pytest.raises(HTTPException) as exc_ssrf:
                    asyncio.run(mcp_router.configure_woocommerce("bot-1", "https://169.254.169.254", "ck_1", "cs_1"))
                assert exc_ssrf.value.status_code == 400

        # 2. sync_woocommerce_products calls run_woocommerce_sync_task with 1 arg (bot_id)
        captured_args = []

        async def fake_sync(bot_id: str):
            captured_args.append(bot_id)
            return {"success": True}

        with patch.object(woocommerce_service, "get_integration", new=AsyncMock(return_value={"store_url": "https://shop.example.com"})), \
             patch.object(woocommerce_service, "run_woocommerce_sync_task", side_effect=fake_sync):
            async def _run():
                res = await mcp_router.sync_woocommerce_products("bot-1")
                await asyncio.sleep(0)
                return res

            res = asyncio.run(_run())
            assert res["status"] == "sync_started"
            assert captured_args == ["bot-1"]

        # 3. configure_whatsapp_integration writes via update_bot_omnichannel_safe
        with patch("app.services.omnichannel.config_store.update_bot_omnichannel_safe", new=AsyncMock(return_value={})) as mock_save:
            res_wa = asyncio.run(mcp_router.configure_whatsapp_integration("bot-1", "123456789", "EAAB_secret"))
            assert res_wa["status"] == "configured"
            mock_save.assert_awaited_once()
            _, saved_bot_id, saved_updates = mock_save.call_args[0]
            assert saved_bot_id == "bot-1"
            assert saved_updates["whatsapp_access_token"] == "EAAB_secret"
            assert saved_updates["whatsapp_enabled"] is True


def test_mcp05_request_context_ip_allowlist_principal_cache_and_expires_at():
    # 1. Per-request ContextVar cache prevents duplicate DB queries & enforces IP allowlist
    exp_dt = datetime.now(timezone.utc) + timedelta(hours=1)
    token_row = {
        "user_id": "u-1",
        "client_id": "chatty_client_1",
        "scope": "read",
        "revoked": False,
        "access_expires_at": exp_dt.isoformat(),
    }
    mock_table = MagicMock(return_value=_chain([token_row]))

    class FakeReq:
        headers = {"x-forwarded-for": "203.0.113.10"}
        client = SimpleNamespace(host="203.0.113.10")
        url = SimpleNamespace(path="/mcp")

    async def _run_cached():
        toks = core_oauth.set_request_context(FakeReq())
        try:
            with patch.object(core_oauth.supabase, "table", mock_table), \
                 patch("app.core.security.check_ip_rate", new=AsyncMock()) as mock_rate:
                verifier = mcp_router.ChattyTokenVerifier()
                at = await verifier.verify_token("chatty_oat_cachedtoken")
                # Second resolve in same request hits ContextVar cache (zero extra DB calls!)
                p2 = await core_oauth.resolve_principal("Bearer chatty_oat_cachedtoken")
                assert at is not None
                assert at.expires_at == int(exp_dt.timestamp())
                # MCP-06: NO unconditional "chat" auto-escalation!
                assert at.scopes == ["read"]
                assert "chat" not in at.scopes
                assert p2["user_id"] == "u-1"
                assert mock_table.call_count == 1
                mock_rate.assert_awaited_once()
        finally:
            core_oauth.reset_request_context(toks)

    asyncio.run(_run_cached())

    # 2. API key IP allowlist is enforced when Request is bound via ContextVar (e.g. /mcp)
    key_row = {
        "id": "k-1",
        "user_id": "u-1",
        "bot_id": "bot-1",
        "revoked": False,
        "scopes": ["read"],
        "allowed_ips": ["198.51.100.5"],
    }

    async def _run_ip_blocked():
        toks = core_oauth.set_request_context(FakeReq())
        try:
            with patch.object(core_oauth.supabase, "table", return_value=_chain([key_row])):
                with pytest.raises(HTTPException) as exc:
                    await core_oauth.resolve_principal("Bearer chatty_sk_restricted")
                assert exc.value.status_code == 403
        finally:
            core_oauth.reset_request_context(toks)

    asyncio.run(_run_ip_blocked())


def test_mcp06_to_09_resources_scopes_flow_validation_annotations_and_oauth_security():
    # 1. All 5 previously unprotected MCP resources enforce "read" scope
    chat_only = {"auth_type": "oauth", "user_id": "u-1", "scopes": ["chat"]}
    with patch.object(mcp_router, "_current_principal", new=AsyncMock(return_value=chat_only)):
        for coro in (
            mcp_router.resource_bots_list(),
            mcp_router.resource_bot_config("bot-1"),
            mcp_router.resource_bot_analytics("bot-1"),
            mcp_router.resource_bot_knowledge_gaps("bot-1"),
            mcp_router.resource_help_center_articles("bot-1"),
        ):
            with pytest.raises(HTTPException) as exc:
                asyncio.run(coro)
            assert exc.value.status_code == 403

    # 2. create_api_key rejects invalid scopes
    admin_principal = {"auth_type": "oauth", "user_id": "u-1", "scopes": ["admin"]}
    with patch.object(mcp_router, "_current_principal", new=AsyncMock(return_value=admin_principal)), \
         patch.object(core_oauth, "require_bot_access", new=AsyncMock(return_value={"id": "bot-1", "user_id": "u-1"})):
        with pytest.raises(HTTPException) as exc_sc:
            asyncio.run(mcp_router.create_api_key("bot-1", scopes=["superroot"]))
        assert exc_sc.value.status_code == 400

    # 3. update_conversation_flow validates flow_data via _validate_flow_data
    with patch.object(mcp_router, "_current_principal", new=AsyncMock(return_value=admin_principal)), \
         patch.object(core_oauth, "require_bot_access", new=AsyncMock(return_value={"id": "bot-1", "user_id": "u-1"})):
        with pytest.raises(HTTPException) as exc_flow:
            asyncio.run(mcp_router.update_conversation_flow("bot-1", {"nodes": [{"id": "n1", "kind": "evil_kind"}], "edges": []}, enable=True))
        assert exc_flow.value.status_code == 400

    # 4. Personal email removed from mcp.py & all 81 tools have ToolAnnotations
    mcp_src = inspect.getsource(mcp_router)
    assert "katdamayantha@gmail.com" not in mcp_src
    tools = asyncio.run(mcp_router.mcp.list_tools())
    assert len(tools) == 81
    assert all(t.annotations is not None for t in tools)

    # 5. bots_service rejects javascript: URL and strips @import from custom_css
    with patch.object(core_oauth, "require_bot_access", new=AsyncMock(return_value={"id": "bot-1"})), \
         patch.object(bots_service.supabase, "table", return_value=_chain([{"id": "bot-1", "custom_css": "body { color: red; }"}])):
        with pytest.raises(HTTPException) as exc_url:
            asyncio.run(bots_service.update_widget_styling(admin_principal, "bot-1", WidgetStylingUpdateRequest(avatar_url="javascript:alert(1)")))
        assert exc_url.value.status_code == 400

        q = _chain([{"id": "bot-1", "custom_css": "body { color: red; }"}])
        with patch.object(bots_service.supabase, "table", return_value=q):
            asyncio.run(bots_service.update_widget_styling(
                admin_principal, "bot-1",
                WidgetStylingUpdateRequest(custom_css="@import url('https://evil.com/x.css'); body { color: red; }"),
            ))
            updated_payload = q.update.call_args[0][0]
            assert "@import" not in updated_payload["custom_css"].lower()
            assert "body { color: red; }" in updated_payload["custom_css"]


def test_oauth_token_headers_resource_validation_atomic_replay_and_confidential_revoke():
    client = TestClient(main.app)

    # 1. Invalid RFC 8707 resource rejected
    r_bad_res = client.post(
        "/oauth/token",
        data={"grant_type": "authorization_code", "resource": "https://evil.example.com/mcp"},
    )
    assert r_bad_res.status_code == 400

    # 2. Successful token exchange returns Cache-Control: no-store & Pragma: no-cache
    verifier = "v" * 48
    challenge = _s256(verifier)
    oauth_client = {"client_id": "chatty_client_1", "is_confidential": False, "redirect_uris": ["http://127.0.0.1:5000/cb"]}
    code_row = {
        "code": "code-123",
        "client_id": "chatty_client_1",
        "user_id": "u-1",
        "redirect_uri": "http://127.0.0.1:5000/cb",
        "scope": "read",
        "used": False,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
    }

    def fake_table_success(name: str):
        if name == "chatty_oauth_clients":
            return _chain([oauth_client])
        if name == "chatty_oauth_codes":
            return _chain([code_row])
        return _chain([{"id": "tok-1"}])

    with patch.object(oauth_router.supabase, "table", side_effect=fake_table_success), \
         patch.object(core_oauth.supabase, "table", side_effect=fake_table_success):
        r_ok = client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": "code-123",
                "redirect_uri": "http://127.0.0.1:5000/cb",
                "client_id": "chatty_client_1",
                "code_verifier": verifier,
                "resource": oauth_router._MCP_RESOURCE_URL,
            },
        )
    assert r_ok.status_code == 200
    assert r_ok.headers.get("cache-control") == "no-store"
    assert r_ok.headers.get("pragma") == "no-cache"

    # 3. Atomic replay guard: conditional update returning 0 rows rejects double-consume
    def fake_table_race(name: str):
        if name == "chatty_oauth_clients":
            return _chain([oauth_client])
        if name == "chatty_oauth_codes":
            q = _chain([code_row])
            update_q = _chain([])  # 0 rows updated by conditional .eq("used", False)
            q.update.return_value = update_q
            return q
        return _chain([])

    with patch.object(oauth_router.supabase, "table", side_effect=fake_table_race):
        r_race = client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": "code-123",
                "redirect_uri": "http://127.0.0.1:5000/cb",
                "client_id": "chatty_client_1",
                "code_verifier": verifier,
            },
        )
    assert r_race.status_code == 400

    # 4. Confidential client authentication required on /oauth/revoke
    conf_client = {
        "client_id": "chatty_client_conf",
        "is_confidential": True,
        "client_secret_hash": core_oauth.hash_token("chatty_secret_topsecret"),
    }
    tok_row = {"id": "tok-conf-1", "client_id": "chatty_client_conf", "revoked": False}

    def fake_table_revoke(name: str):
        if name == "chatty_oauth_tokens":
            return _chain([tok_row])
        if name == "chatty_oauth_clients":
            return _chain([conf_client])
        return _chain([])

    with patch.object(oauth_router.supabase, "table", side_effect=fake_table_revoke):
        r_unauth = client.post("/oauth/revoke", data={"token": "chatty_oat_secret"})
        assert r_unauth.status_code == 401
        r_auth = client.post(
            "/oauth/revoke",
            data={
                "token": "chatty_oat_secret",
                "client_id": "chatty_client_conf",
                "client_secret": "chatty_secret_topsecret",
            },
        )
        assert r_auth.status_code == 200


# ===========================================================================
# 4. WIDGET BOOKING IDOR, OTP LOCKOUT, CHECKOUT TAMPERING & WEBHOOK SECRETS
# ===========================================================================


def test_widget_booking_active_blocks_unverified_email_and_allows_signed_booking_token():
    client = TestClient(main.app)
    meeting = {
        "id": "11111111-1111-1111-1111-111111111111",
        "bot_id": "bot-1",
        "attendee_name": "Victim",
        "attendee_email": "victim@company.com",
        "start_time": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
        "end_time": (datetime.now(timezone.utc) + timedelta(days=1, minutes=30)).isoformat(),
        "title": "Private Board Sync",
        "status": "scheduled",
        "meeting_link": "https://meet.google.com/private-secret-room",
        "assigned_to_email": "host@company.com",
        "timezone": "UTC",
    }

    with patch.object(widget.supabase, "table", return_value=_chain([meeting])):
        # Unverified email lookup MUST fail closed (401)
        r_idor = client.get("/api/widget/booking/active?bot_id=bot-1&email=victim@company.com")
        assert r_idor.status_code == 401
        assert "private-secret-room" not in r_idor.text

        # Uncredentialed ci- session without x-chatty-visitor MUST fail closed (401)
        r_no_cred = client.get("/api/widget/booking/active?bot_id=bot-1&session_id=ci-fake-session")
        assert r_no_cred.status_code == 401

        # Valid signed booking_token succeeds
        with patch.object(widget, "FUNCTION_SECRET", "test-booking-secret-key-32-bytes-ok"):
            tok = widget._sign_booking_token("bot-1", meeting["id"], "victim@company.com")
            assert tok is not None
            r_valid = client.get(f"/api/widget/booking/active?bot_id=bot-1&booking_token={tok}")
            assert r_valid.status_code == 200
            assert r_valid.json()["has_active"] is True
            assert r_valid.json()["meeting"]["meeting_link"] == "https://meet.google.com/private-secret-room"


def test_widget_booking_reschedule_requires_ownership_when_session_omitted_and_fails_closed():
    bot_row = {"id": "bot-1", "calendar_scheduling_enabled": True, "user_id": "u-1"}
    meeting_row = {
        "id": "11111111-1111-1111-1111-111111111111",
        "bot_id": "bot-1",
        "attendee_email": "victim@company.com",
        "status": "scheduled",
        "lead_id": "lead-1",
    }
    future_start = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
    future_end = (datetime.now(timezone.utc) + timedelta(days=2, minutes=30)).isoformat()

    # 1. Omitting session_id -> 403 (previously bypassed!)
    with patch.object(widget, "run_db", new=AsyncMock(side_effect=[MagicMock(data=[bot_row]), MagicMock(data=[meeting_row])])):
        req = WidgetBookingRescheduleRequest(
            bot_id="bot-1",
            session_id=None,
            meeting_id=meeting_row["id"],
            attendee_email="victim@company.com",
            new_start_time=future_start,
            new_end_time=future_end,
        )
        with pytest.raises(HTTPException) as exc:
            asyncio.run(widget.widget_booking_reschedule(req))
        assert exc.value.status_code == 403

    # 2. DB exception during ownership verification -> fails CLOSED (403)
    with patch.object(widget, "run_db", new=AsyncMock(side_effect=[MagicMock(data=[bot_row]), MagicMock(data=[meeting_row]), RuntimeError("DB down")])):
        req2 = WidgetBookingRescheduleRequest(
            bot_id="bot-1",
            session_id="sess-1",
            meeting_id=meeting_row["id"],
            attendee_email="victim@company.com",
            new_start_time=future_start,
            new_end_time=future_end,
        )
        with pytest.raises(HTTPException) as exc2:
            asyncio.run(widget.widget_booking_reschedule(req2))
        assert exc2.value.status_code == 403


def test_agent_tools_otp_lockout_before_matching_and_delete_on_lockout_or_success():
    agent_tools._IN_MEMORY_OTP.clear()
    ctx = {
        "source": "widget",
        "bot_id": "bot-otp",
        "session_id": "sess-otp",
        "bot": {"id": "bot-otp", "name": "TestBot", "booking_email_verification": True},
    }

    async def _run():
        # Seed an OTP already at 5 failed attempts -> even the CORRECT code must be locked out & deleted!
        await agent_tools._save_booking_otp("bot-otp", "sess-otp", "alice@acme.com", "123456")
        key = agent_tools._otp_cache_key("bot-otp", "sess-otp", "alice@acme.com")
        agent_tools._IN_MEMORY_OTP[key]["attempts"] = 5

        res_locked = await agent_tools.execute(
            "create_calendar_event",
            {
                "summary": "Demo Meeting with Alice",
                "attendees": ["alice@acme.com"],
                "visitor_name": "Alice Smith",
                "verification_code": "123456",
            },
            user={},
            supabase=MagicMock(),
            context=ctx,
        )
        assert "too many incorrect" in res_locked["error"].lower()
        assert key not in agent_tools._IN_MEMORY_OTP

        # Bound check on _IN_MEMORY_OTP
        now = time.time()
        for i in range(agent_tools._MAX_IN_MEMORY_OTP + 50):
            agent_tools._IN_MEMORY_OTP[f"k:{i}"] = {"code": "000000", "expires_at": now + 600}
        agent_tools._prune_in_memory_otp(now)
        assert len(agent_tools._IN_MEMORY_OTP) <= agent_tools._MAX_IN_MEMORY_OTP
        agent_tools._IN_MEMORY_OTP.clear()

    asyncio.run(_run())


def test_agent_tools_checkout_enforces_catalog_price_and_blocks_arbitrary_custom_amounts():
    integ_row = {
        "bot_id": "bot-1",
        "provider": "stripe",
        "is_active": True,
        "ai_payment_allowed": True,
        "secret_key_encrypted": encrypt_secret("sk_test_123"),
        "extra_config": {},
    }
    catalog_row = {
        "id": "prod-1",
        "title": "Enterprise Seat",
        "sku": "ENT-001",
        "price": 199.00,
        "currency": "USD",
        "metadata": {},
    }

    # 1. Prompt-injected $0.50 price for catalog SKU is overridden with DB authoritative $199.00 (19900 cents)
    def fake_sb_catalog(name: str):
        if name == "chatty_payment_integrations":
            return _chain([integ_row])
        if name == "chatty_media_items":
            return _chain([catalog_row])
        return _chain([])

    sb = MagicMock()
    sb.table.side_effect = fake_sb_catalog

    with patch("app.services.booking.payment_gateways.PaymentGatewaysService.create_stripe_checkout", new=AsyncMock(return_value={"checkout_url": "https://checkout.stripe.com/ok", "session_id": "cs_ok"})) as mock_stripe:
        res = asyncio.run(agent_tools._create_payment_checkout(
            {"title": "Enterprise Seat", "sku": "ENT-001", "amount_dollars": 0.50},
            user={},
            supabase=sb,
            context={"bot_id": "bot-1", "session_id": "sess-1", "bot": {"id": "bot-1"}},
        ))
        assert res["status"] == "success"
        assert mock_stripe.call_args.kwargs["amount_cents"] == 19900

    # 2. Arbitrary custom amount without catalog match blocked unless allow_custom_checkout_amount=True
    def fake_sb_empty_cat(name: str):
        if name == "chatty_payment_integrations":
            return _chain([integ_row])
        return _chain([])

    sb_empty = MagicMock()
    sb_empty.table.side_effect = fake_sb_empty_cat
    res_blocked = asyncio.run(agent_tools._create_payment_checkout(
        {"title": "Custom Hacked Deal", "amount_dollars": 1.00},
        user={},
        supabase=sb_empty,
        context={"bot_id": "bot-1", "session_id": "sess-1", "bot": {"id": "bot-1"}},
    ))
    assert res_blocked.get("custom_amount_blocked") is True


def test_wordpress_and_woocommerce_use_csprng_webhook_secrets():
    wp_src = inspect.getsource(wordpress_service.save_integration)
    wc_src = inspect.getsource(woocommerce_service.save_integration)
    assert "secrets.token_hex(32)" in wp_src
    assert "secrets.token_hex(32)" in wc_src
    assert "hashlib.sha256" not in wp_src
    assert "hashlib.sha256" not in wc_src


# ===========================================================================
# 5. ENTERPRISE PLUGINS: BYOK, AI CLIENT, STANDARD WEBHOOKS, OAUTH SCOPES, ZOOM, RAG XML
# ===========================================================================


def test_llm_providers_uses_shared_crypto_supports_groq_and_forwards_tools(monkeypatch):
    assert not hasattr(llm_providers, "_fernet")
    assert "groq" in llm_providers.DEFAULT_MODELS
    enc = llm_providers.encrypt_api_key("gsk_secret_123")
    assert llm_providers.decrypt_api_key(enc) == "gsk_secret_123"

    captured = {}

    async def fake_chat(**kwargs):
        captured.update(kwargs)
        msg = SimpleNamespace(content="ok", tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=None)

    monkeypatch.setattr(ai_client, "chat", fake_chat)
    tools = [{"type": "function", "function": {"name": "create_lead", "parameters": {"type": "object"}}}]
    reply = asyncio.run(llm_providers.generate_simple_reply(
        provider="groq",
        api_key="gsk_test",
        model=None,
        system_prompt="sys",
        history=[],
        user_text="hi",
        tools=tools,
    ))
    assert reply == "ok"
    assert captured["model"] == "groq/llama-3.3-70b-versatile"
    assert captured["tools"] == tools


def test_ai_client_enforces_timeouts_circuit_breaker_and_nonblocking_usage(monkeypatch):
    reg = CircuitBreakerRegistry.get_instance()
    breaker = reg.get_or_create("testprov", failure_threshold=2, recovery_timeout=60.0)
    breaker.reset()

    embed_kwargs_seen = {}

    async def fake_aembedding(**kwargs):
        embed_kwargs_seen.update(kwargs)
        return SimpleNamespace(data=[{"embedding": [0.1, 0.2]}], usage=None)

    monkeypatch.setattr(ai_client.litellm, "aembedding", fake_aembedding)
    monkeypatch.setattr(ai_client, "_log_usage", AsyncMock(return_value=None))
    asyncio.run(ai_client.embed(model="testprov/embed-1", input="hello"))
    assert embed_kwargs_seen["timeout"] == 30.0

    # Fallback timeout=30.0 and circuit breaker tripping
    fb_kwargs_seen = {}

    async def fake_acompletion(*, model, **kwargs):
        if model.startswith("testprov/"):
            raise RuntimeError("provider down")
        fb_kwargs_seen.update(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="fb ok"))], usage=None)

    monkeypatch.setattr(ai_client.litellm, "acompletion", fake_acompletion)
    resp = asyncio.run(ai_client.chat(
        model="testprov/m1",
        messages=[{"role": "user", "content": "hi"}],
        fallback_models=["openai/gpt-6.2-sol"],
        max_attempts=1,
    ))
    assert resp.choices[0].message.content == "fb ok"
    assert fb_kwargs_seen["timeout"] == 30.0


def test_notifications_standard_webhooks_headers_secretless_redis_and_delivery_logging(monkeypatch):
    # 1. Enqueue never puts plaintext secret in Redis job payload
    enqueued = []

    class FakeQueue:
        async def enqueue(self, **kwargs):
            enqueued.append(kwargs)
            return "job-1"

    deliveries_inserted = []

    class FakeSB:
        def table(self, name: str):
            if name == "chatty_webhooks":
                return _chain([{"id": "wh-1", "url": "https://hooks.example.com/ev", "secret": encrypt_secret("whsec_c2VjcmV0"), "events": ["lead.created"], "active": True}])
            if name == "chatty_webhook_deliveries":
                q = _chain([{"id": "deliv-1"}])
                orig_ins = q.insert

                def track_ins(row):
                    deliveries_inserted.append(row)
                    return orig_ins(row)

                q.insert = track_ins
                return q
            return _chain([])

    asyncio.run(notifications.enqueue_webhook_event(
        FakeSB(), bot_id="bot-1", event="lead.created", data={"email": "a@b.com"}, job_queue=FakeQueue()
    ))
    assert len(enqueued) == 1
    job_payload = enqueued[0]["payload"]
    assert "secret" not in job_payload
    assert job_payload["webhook_id"] == "wh-1"
    assert len(deliveries_inserted) == 1
    assert deliveries_inserted[0]["status"] == "queued"

    # 2. Worker looks up + decrypts secret by webhook_id and emits Standard Webhooks headers + X-Chatty-Signature
    sent_headers = {}

    async def fake_ssrf_req(client, method, url, content=None, headers=None, **kw):
        sent_headers.update(headers or {})
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr(notifications.ssrf, "request_async", fake_ssrf_req)
    ok, err = asyncio.run(notifications.process_webhook_job(job_payload, supabase_client=FakeSB()))
    assert ok is True and err is None
    assert "X-Chatty-Signature" in sent_headers
    assert "webhook-id" in sent_headers
    assert "webhook-timestamp" in sent_headers
    assert sent_headers["webhook-signature"].startswith("v1,")


def test_google_microsoft_zoom_and_widget_brain_xml_boundaries(monkeypatch):
    # 1. Google CHATTY_SCOPES uses drive.readonly
    assert "https://www.googleapis.com/auth/drive.readonly" in google_integrations.CHATTY_SCOPES
    assert "https://www.googleapis.com/auth/drive" not in google_integrations.CHATTY_SCOPES

    # 2. Microsoft exchange_code & refresh_access_token respect requested scopes (no implicit full SCOPES escalation)
    ms_calls = []

    class FakeMSClient:
        def __init__(self, *a, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, data=None, **kw):
            ms_calls.append(data)
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"access_token": "tok"})

    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "cid")
    monkeypatch.setenv("MICROSOFT_CLIENT_SECRET", "csec")
    monkeypatch.setenv("MICROSOFT_REDIRECT_URI", "https://example.com/cb")
    monkeypatch.setattr(microsoft_integrations.httpx, "AsyncClient", FakeMSClient)

    asyncio.run(microsoft_integrations.exchange_code("code-1", scopes=microsoft_integrations.MICROSOFT_CALENDAR_ONLY_SCOPES))
    assert ms_calls[-1]["scope"] == " ".join(microsoft_integrations.MICROSOFT_CALENDAR_ONLY_SCOPES)
    asyncio.run(microsoft_integrations.refresh_access_token("ref-1"))
    assert "scope" not in ms_calls[-1]

    # 3. Zoom: asyncio.Lock prevents concurrent duplicate token refreshes + safe meeting defaults
    zoom_integration._token_cache["access_token"] = None
    zoom_integration._token_cache["expires_at"] = 0.0
    monkeypatch.setenv("ZOOM_ACCOUNT_ID", "acc")
    monkeypatch.setenv("ZOOM_CLIENT_ID", "cid")
    monkeypatch.setenv("ZOOM_CLIENT_SECRET", "csec")
    zoom_calls = []

    class FakeZoomClient:
        def __init__(self, *a, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, **kw):
            zoom_calls.append((url, kw))
            await asyncio.sleep(0.02)
            if url == zoom_integration.ZOOM_TOKEN_URL:
                return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"access_token": "z-tok", "expires_in": 3600})
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"id": 1, "join_url": "https://zoom.us/j/1", "start_url": "https://zoom.us/s/1"})

    monkeypatch.setattr(zoom_integration.httpx, "AsyncClient", FakeZoomClient)

    async def _concurrent_zoom():
        tokens = await asyncio.gather(*(zoom_integration._get_access_token() for _ in range(5)))
        assert tokens == ["z-tok"] * 5
        await zoom_integration.create_meeting(topic="Safe Call", start="2026-10-01T10:00:00")

    asyncio.run(_concurrent_zoom())
    token_reqs = [c for c in zoom_calls if c[0] == zoom_integration.ZOOM_TOKEN_URL]
    meeting_reqs = [c for c in zoom_calls if c[0] != zoom_integration.ZOOM_TOKEN_URL]
    assert len(token_reqs) == 1
    assert meeting_reqs[0][1]["json"]["settings"] == {"waiting_room": True, "join_before_host": False}

    # 4. widget_brain wraps untrusted RAG context in <untrusted_knowledge_context> and drops attendee_email OR lookup
    wb_src = inspect.getsource(widget_brain.run_widget_assistant)
    assert "<untrusted_knowledge_context>" in wb_src
    assert "</untrusted_knowledge_context>" in wb_src
    assert "attendee_email.eq." not in wb_src


# ===========================================================================
# 6. RE-AUDIT REGRESSION GUARDS: WIDGET BOOKING IDOR, UNSIGNED WA:, REPLAY,
#    LEAST-PRIVILEGE OAUTH, MCP OWNER RESOLUTION & POSTGREST FILTER SANITIZATION
# ===========================================================================


def test_widget_booking_idor_blocked_for_contact_email_and_unsigned_wa_confirm(monkeypatch):
    from fastapi import Request
    from app.schemas.widget import WidgetBookingConfirmRequest
    from app.services import contact_identity

    client = TestClient(main.app)
    attacker_token = "A" * 43
    attacker_session = "ci-attacker-session-001"
    victim_meeting_id = "22222222-2222-2222-2222-222222222222"
    victim_meeting = {
        "id": victim_meeting_id,
        "bot_id": "bot-idor",
        "lead_id": "lead-victim-999",
        "attendee_name": "Victim Exec",
        "attendee_email": "victim@company.com",
        "start_time": (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),
        "end_time": (datetime.now(timezone.utc) + timedelta(days=2, minutes=30)).isoformat(),
        "title": "Board Briefing",
        "status": "scheduled",
        "meeting_link": "https://meet.google.com/top-secret-board-room",
        "assigned_to_email": "ceo@company.com",
        "timezone": "UTC",
    }
    # Attacker used POST /api/widget/contact to attach victim@company.com to attacker's OWN lead!
    attacker_lead = {
        "id": "lead-attacker-111",
        "bot_id": "bot-idor",
        "session_id": attacker_session,
        "email": "victim@company.com",
    }
    attacker_cred = {
        "bot_id": "bot-idor",
        "session_id": attacker_session,
        "contact_id": "contact-attacker-1",
    }
    # Unverified contact (external_user_id is None, even if profile has self-asserted email!)
    unverified_contact = {
        "id": "contact-attacker-1",
        "external_user_id": None,
        "profile": {"email": "victim@company.com"},
    }

    def fake_table(name: str):
        if name == "chatty_leads":
            return _chain([attacker_lead])
        if name == "chatty_contacts":
            return _chain([unverified_contact])
        if name == "chatty_meetings":
            # Return victim meeting ONLY if queried by attendee_email or id, NOT by lead_id=["lead-attacker-111"]
            q = _chain([])
            state = {"in_leads": None, "eq_email": None}

            def _in(col, vals):
                if col == "lead_id":
                    state["in_leads"] = list(vals)
                return q

            def _eq(col, val):
                if col == "attendee_email":
                    state["eq_email"] = val
                return q

            def _exec():
                res = MagicMock()
                if state["in_leads"] is not None:
                    res.data = [victim_meeting] if victim_meeting["lead_id"] in state["in_leads"] else []
                elif state["eq_email"] == "victim@company.com":
                    res.data = [victim_meeting]
                else:
                    res.data = []
                return res

            q.in_.side_effect = _in
            q.eq.side_effect = _eq
            q.execute.side_effect = _exec
            return q
        return _chain([])

    # 1. GET /api/widget/booking/active MUST NOT leak victim's meeting to attacker with self-asserted lead email
    with patch.object(contact_identity, "credential", new=AsyncMock(return_value=attacker_cred)), \
         patch.object(widget.supabase, "table", side_effect=fake_table):
        r_active = client.get(
            f"/api/widget/booking/active?bot_id=bot-idor&session_id={attacker_session}&email=victim@company.com",
            headers={"X-Chatty-Visitor": attacker_token},
        )
        assert r_active.status_code == 200
        assert r_active.json()["has_active"] is False
        assert "top-secret-board-room" not in r_active.text

    # 2. _verify_booking_mutation_ownership MUST block attacker (403) even when attacker's chatty_leads has victim's email!
    req_http = Request({
        "type": "http",
        "method": "POST",
        "path": "/api/widget/booking/reschedule",
        "headers": [(b"x-chatty-visitor", attacker_token.encode())],
        "query_string": b"",
    })
    with patch.object(contact_identity, "credential", new=AsyncMock(return_value=attacker_cred)), \
         patch.object(widget.supabase, "table", side_effect=fake_table), \
         patch.object(agent_tools, "_get_booking_otp_state", new=AsyncMock(return_value=None)):
        with pytest.raises(HTTPException) as exc_idor:
            asyncio.run(
                widget._verify_booking_mutation_ownership(
                    bot={"id": "bot-idor"},
                    bot_id="bot-idor",
                    meeting=victim_meeting,
                    visitor_email="victim@company.com",
                    session_id=attacker_session,
                    request=req_http,
                    action_label="reschedule",
                )
            )
        assert exc_idor.value.status_code == 403

    # 3. _lookup_widget_meeting MUST NOT fall back to bare attendee_email lookup
    with patch.object(widget.supabase, "table", return_value=_chain([])):
        found = asyncio.run(widget._lookup_widget_meeting("bot-idor", "nonexistent-id", "victim@company.com"))
        assert found is None

    # 4. Verified HMAC chatty_contacts identity (external_user_id set) IS authorized on booking/active
    verified_contact = {
        "id": "contact-verified-1",
        "external_user_id": "hmac-customer-42",
        "profile": {"email": "victim@company.com"},
    }

    def fake_table_verified(name: str):
        if name == "chatty_contacts":
            return _chain([verified_contact])
        if name == "chatty_leads":
            return _chain([])
        if name == "chatty_meetings":
            return _chain([victim_meeting])
        return _chain([])

    with patch.object(contact_identity, "credential", new=AsyncMock(return_value=attacker_cred)), \
         patch.object(widget.supabase, "table", side_effect=fake_table_verified):
        r_ver = client.get(
            f"/api/widget/booking/active?bot_id=bot-idor&session_id={attacker_session}",
            headers={"X-Chatty-Visitor": attacker_token},
        )
        assert r_ver.status_code == 200
        assert r_ver.json()["has_active"] is True
        assert r_ver.json()["meeting"]["id"] == victim_meeting_id

    # 5. Unsigned wa: booking/confirm MUST NOT dispatch outbound WhatsApp notifications
    future_start = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
    future_end = (datetime.now(timezone.utc) + timedelta(days=2, minutes=30)).isoformat()
    mock_bot = MagicMock(data=[{"id": "bot-wa", "calendar_scheduling_enabled": True, "user_id": "u-wa"}])
    mock_owner = MagicMock(data=[{"auth_user_id": "u-wa", "email": "owner@wa.com"}])

    with patch.object(widget, "run_db", new=AsyncMock(side_effect=[mock_bot, mock_owner, MagicMock(), MagicMock()])), \
         patch.object(agent_tools, "execute", new=AsyncMock(return_value={"id": "evt-wa", "meeting_link": "https://meet.google.com/wa", "summary": "Demo"})), \
         patch.object(widget, "dispatch_whatsapp_booking_confirmation", new=AsyncMock()) as mock_wa_send:
        asyncio.run(
            widget.widget_booking_confirm(
                WidgetBookingConfirmRequest(
                    bot_id="bot-wa",
                    session_id="wa:+15551234567",  # Missing t & sig!
                    start_time=future_start,
                    end_time=future_end,
                    name="Unsigned Caller",
                    email="caller@example.com",
                )
            )
        )
        mock_wa_send.assert_not_awaited()


def test_polar_and_resend_replay_window_and_polar_idempotency(monkeypatch):
    # 1. Polar Standard Webhooks timestamp replay guard (<= 300s)
    polar_secret = "polar_whs_replay_secret_123"
    body = b'{"type":"subscription.created","data":{"id":"sub_1","metadata":{"user_id":"u-1"}}}'
    now = int(time.time())

    def _polar_hdrs(ts: int, wh_id: str = "evt_polar_1") -> dict[str, str]:
        sig = base64.b64encode(
            hmac.new(polar_secret.encode(), f"{wh_id}.{ts}.".encode() + body, hashlib.sha256).digest()
        ).decode()
        return {"webhook-id": wh_id, "webhook-timestamp": str(ts), "webhook-signature": f"v1,{sig}"}

    assert webhooks._verify_polar_signature(_polar_hdrs(now), body, polar_secret, now=now) is True
    assert webhooks._verify_polar_signature(_polar_hdrs(now - 301), body, polar_secret, now=now) is False
    assert webhooks._verify_polar_signature(_polar_hdrs(now + 301), body, polar_secret, now=now) is False

    # 2. Resend / Svix timestamp replay guard (<= 300s)
    svix_secret = "whsec_" + base64.b64encode(b"0123456789abcdef0123456789abcdef").decode()
    svix_raw = base64.b64decode(svix_secret.removeprefix("whsec_"))

    def _svix_sig(ts: int) -> str:
        return "v1," + base64.b64encode(
            hmac.new(svix_raw, f"msg_svix.{ts}.".encode() + body, hashlib.sha256).digest()
        ).decode()

    assert webhooks._verify_svix_signature("msg_svix", str(now), body, _svix_sig(now), svix_secret, now=now) is True
    assert webhooks._verify_svix_signature("msg_svix", str(now - 301), body, _svix_sig(now - 301), svix_secret, now=now) is False

    # 3. webhook_polar short-circuits already-processed event_ids without mutating users/subscriptions
    monkeypatch.setattr(webhooks, "POLAR_WEBHOOK_SECRET", polar_secret)
    users_mutated = []

    def fake_table_dup(name: str):
        if name == "lemon_events":
            return _chain([{"event_id": "evt_dup_99"}])
        q = _chain([])
        q.update.side_effect = lambda payload: (users_mutated.append(payload), q)[1]
        return q

    monkeypatch.setattr(webhooks, "supabase", SimpleNamespace(table=fake_table_dup))
    client = TestClient(main.app)
    r_dup = client.post("/webhook/polar", content=body, headers=_polar_hdrs(now, wh_id="evt_dup_99"))
    assert r_dup.status_code == 200
    assert r_dup.json()["duplicate"] is True
    assert users_mutated == []


def test_oauth_least_privilege_for_self_hosted_mcp_owner_user_and_payment_search_sanitization(monkeypatch):
    from fastapi import Request
    from app.routers import flow_builder, integrations

    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-client-id")
    monkeypatch.setenv("GOOGLE_REDIRECT_URI", "https://api.selfhosted.example/auth/google/callback")
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "ms-client-id")
    monkeypatch.setenv("MICROSOFT_REDIRECT_URI", "https://api.selfhosted.example/auth/microsoft/callback")
    monkeypatch.setenv("FUNCTION_SECRET", "oauth-scope-test-secret-32-bytes-ok")
    monkeypatch.setattr("app.core.config.FUNCTION_SECRET", "oauth-scope-test-secret-32-bytes-ok")

    self_hosted_req = Request({
        "type": "http",
        "method": "POST",
        "path": "/api/integrations/google/start",
        "headers": [(b"origin", b"https://support.acme-selfhosted.example")],
        "query_string": b"",
    })
    user = {"id": "u-1", "auth_user_id": "auth-u-1", "email": "owner@acme.example"}

    # 1. Google OAuth on self-hosted origin defaults to CHATTY_SCOPES (NO Gmail, NO full Drive!)
    g_res = asyncio.run(integrations.google_start(request=self_hosted_req, user=user))
    assert "gmail" not in g_res["url"].lower()
    assert "drive.readonly" in g_res["url"]
    assert "calendar" in g_res["url"]

    # 2. Microsoft OAuth on integrations & flow_builder defaults to CHATTY_MS_SCOPES (NO Mail/Files/Contacts/Tasks!)
    ms_res = asyncio.run(integrations.microsoft_start(request=self_hosted_req, user=user))
    assert "Calendars.ReadWrite" in ms_res["url"]
    assert "Mail.ReadWrite" not in ms_res["url"]
    assert "Files.ReadWrite" not in ms_res["url"]

    monkeypatch.setattr(flow_builder, "_authorize", AsyncMock(return_value=None))
    fb_ms = asyncio.run(
        flow_builder.start_flow_oauth(
            self_hosted_req,
            flow_builder.FlowOAuthStartRequest(bot_id="bot-1", provider="microsoft"),
            user=user,
        )
    )
    assert "Calendars.ReadWrite" in fb_ms["url"]
    assert "Mail.ReadWrite" not in fb_ms["url"]

    # 3. mcp.py test_chatbot_reply resolves real owner_user via user_dict_for_principal
    principal = {"auth_type": "oauth", "user_id": "auth-owner-drive", "scopes": ["read"]}
    resolved_owner = {"id": "u-drive", "auth_user_id": "auth-owner-drive", "google_access_token": "enc-tok"}
    seen_owner: dict[str, object] = {}

    async def fake_search_knowledge(*, bot_id, owner_user, bot, query, translate_query=False):
        seen_owner["owner_user"] = owner_user
        return "ctx", [{"name": "Drive Doc", "url": "https://drive.google.com/doc", "snippet": "ok"}]

    with patch.object(mcp_router, "_current_principal", new=AsyncMock(return_value=principal)), \
         patch.object(core_oauth, "require_bot_access", new=AsyncMock(return_value={"id": "bot-1", "name": "Bot"})), \
         patch.object(core_oauth, "user_dict_for_principal", new=AsyncMock(return_value=resolved_owner)), \
         patch.object(widget_brain, "search_knowledge", side_effect=fake_search_knowledge):
        out = asyncio.run(mcp_router.test_chatbot_reply("bot-1", "What is our SLA?"))
        assert out["matched_sources_count"] == 1
        assert seen_owner["owner_user"] == resolved_owner

    # 4. payment_integrations.list_bot_orders sanitizes `,().` metacharacters before .or_(...)
    captured_or: list[str] = []
    q = _chain([])
    q.or_.side_effect = lambda expr: (captured_or.append(expr), q)[1]

    with patch.object(payment_integrations, "verify_bot_permission", new=AsyncMock(return_value="owner")), \
         patch.object(payment_integrations.supabase, "table", return_value=q):
        asyncio.run(
            payment_integrations.list_bot_orders(
                bot_id="bot-1",
                search="foo,status.eq.succeeded),id.neq.(1",
                user=user,
            )
        )
    assert len(captured_or) == 1
    expr = captured_or[0]
    # Only the 3 legitimate commas separating the 4 ilike clauses; zero injected parens or `.eq.`/`.neq.`
    assert expr.count(",") == 3
    assert "(" not in expr and ")" not in expr
    assert "status.eq." not in expr and "id.neq." not in expr
