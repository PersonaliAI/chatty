"""Comprehensive Phase 0 & Phase 2 Core Security, Crypto, SSRF, Idempotency,
RBAC, Observability, Multi-Tenant Voice, and Worker Hardening Test Suite."""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import logging
import socket
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.testclient import TestClient
import httpx
import pytest

import main
from app.core import config as core_config
from app.core import crypto, deps, health_probes, idempotency, logging_config, metrics, permissions, ssrf
from app.core.app_factory import create_app
from app.core.circuit_breaker import CircuitBreaker, CircuitBreakerOpenError, CircuitState
from app.routers import claim, enterprise, event_types, integrations, onboarding, voice, waha
from app.services.enterprise.event_log_service import EventLogService
from app.services.enterprise.pipeline_service import PipelineService
from app.services.waha.client import WahaClient, validate_waha_endpoint
from app.workers import campaign_scheduler, event_log_worker, job_worker, webhook_worker


# =============================================================================
# 1. Crypto AES-256-GCM, Fail-Closed Secrets & Config Hardening
# =============================================================================


def test_crypto_fails_closed_without_byok_encryption_key(monkeypatch):
    monkeypatch.delenv("BYOK_ENCRYPTION_KEY", raising=False)
    monkeypatch.setenv("NEXT_PUBLIC_SUPABASE_ANON_KEY", "public-anon-should-never-be-used")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "service-role-should-never-be-used")

    with pytest.raises(RuntimeError, match="BYOK_ENCRYPTION_KEY must be set"):
        crypto.encrypt_secret("top-secret-token")


def test_crypto_v2_aes_256_gcm_roundtrip_and_tamper_detection(monkeypatch):
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "enterprise-primary-secret-key-2026")
    monkeypatch.delenv("BYOK_ENCRYPTION_PREVIOUS_KEYS", raising=False)

    plaintext = "oauth-refresh-token-xyz-12345"
    token = crypto.encrypt_secret(plaintext)

    assert token.startswith("v2:")
    assert plaintext not in token
    assert crypto.decrypt_secret(token) == plaintext

    # Tamper with ciphertext byte -> MUST raise ValueError (never pass through!)
    raw = bytearray(base64.urlsafe_b64decode(token[3:].encode("ascii")))
    raw[-1] ^= 0xFF
    tampered = "v2:" + base64.urlsafe_b64encode(bytes(raw)).decode("ascii")
    with pytest.raises(ValueError):
        crypto.decrypt_secret(tampered)

    # Corrupted/truncated v2 token -> MUST raise ValueError
    with pytest.raises(ValueError):
        crypto.decrypt_secret("v2:not-valid-short")


def test_crypto_transparent_fernet_legacy_and_key_rotation(monkeypatch):
    old_fernet_key = Fernet.generate_key().decode("ascii")
    legacy_token = Fernet(old_fernet_key.encode("ascii")).encrypt(b"legacy-oauth-secret").decode("ascii")
    assert legacy_token.startswith("gAAAA")

    # Encrypt a v2 token under an older key as well
    old_v2_key = "old-rotation-key-v2"
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", old_v2_key)
    v2_old_token = crypto.encrypt_secret("rotated-v2-secret")

    # Rotate to a brand new primary key while keeping old keys in PREVIOUS_KEYS
    new_primary = "brand-new-primary-key-2027"
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", new_primary)
    monkeypatch.setenv("BYOK_ENCRYPTION_PREVIOUS_KEYS", f"{old_fernet_key}, {old_v2_key}")

    assert crypto.decrypt_secret(legacy_token) == "legacy-oauth-secret"
    assert crypto.decrypt_secret(v2_old_token) == "rotated-v2-secret"
    # Legacy plaintext still passes through only when neither v2: nor gAAAA prefix exists
    assert crypto.decrypt_secret("plain-unmigrated-value") == "plain-unmigrated-value"

    # Without previous keys, decrypting legacy Fernet or old v2 must raise
    monkeypatch.delenv("BYOK_ENCRYPTION_PREVIOUS_KEYS", raising=False)
    with pytest.raises(ValueError):
        crypto.decrypt_secret(legacy_token)
    with pytest.raises(ValueError):
        crypto.decrypt_secret(v2_old_token)


def test_config_defaults_remove_hardcoded_vendor_emails_origins_and_polar_uuids():
    src = inspect.getsource(core_config)
    assert "personaliai.com@gmail.com" not in src
    assert "damayanthakat@gmail.com" not in src
    assert "chatty-flow-builder--personaliai.us-central1.hosted.app" not in src
    assert "979dfddc-ba2d-4034-8a4a-a2d7be837df0" not in src
    assert "POLAR_PRODUCT_TO_PLAN_JSON" in src
    assert "POLAR_PRODUCT_STARTER" in src


def test_require_function_secret_fails_closed_everywhere(monkeypatch):
    monkeypatch.delenv("FUNCTION_SECRET", raising=False)
    monkeypatch.setattr(core_config, "FUNCTION_SECRET", "")

    with pytest.raises(RuntimeError, match="FUNCTION_SECRET"):
        core_config.require_function_secret()
    with pytest.raises(RuntimeError, match="FUNCTION_SECRET"):
        main._mint_widget_token("bot-1", verified=True)
    with pytest.raises(RuntimeError, match="FUNCTION_SECRET"):
        main._widget_token_verified("a.b.c", "bot-1")
    with pytest.raises(RuntimeError, match="FUNCTION_SECRET"):
        integrations._mint_state("user-1")
    with pytest.raises(RuntimeError, match="FUNCTION_SECRET"):
        integrations._decode_state("a.b.c")
    with pytest.raises(RuntimeError, match="FUNCTION_SECRET"):
        claim._mint_demo_widget_token("bot-1")


def test_integrations_redirect_path_blocks_open_redirects():
    assert integrations._safe_redirect_path("/dashboard?tab=integrations") == "/dashboard?tab=integrations"
    assert integrations._safe_redirect_path("//evil.example/phish") == "/dashboard?tab=integrations"
    assert integrations._safe_redirect_path("https://evil.example/phish") == "/dashboard?tab=integrations"
    assert integrations._safe_redirect_path("javascript:alert(1)") == "/dashboard?tab=integrations"
    assert integrations._safe_redirect_path("/foo\\bar") == "/dashboard?tab=integrations"
    assert integrations._safe_redirect_path("/ok\r\nSet-Cookie: a=b") == "/dashboard?tab=integrations"

    resp = integrations._whatsapp_redirect("https://chatty.personaliai.com", "//evil.example", "connected")
    assert resp.headers["location"].startswith("https://chatty.personaliai.com/dashboard?tab=integrations")


# =============================================================================
# 2. IdempotencyMiddleware Cross-Tenant Isolation, Payload Hash, LRU & Redis
# =============================================================================


def _build_idempotency_test_app():
    test_app = FastAPI()
    test_app.add_middleware(idempotency.IdempotencyMiddleware)
    counter = {"calls": 0}

    @test_app.post("/mutate")
    async def mutate(request: Request):
        counter["calls"] += 1
        data = await request.json()
        auth = request.headers.get("authorization", "anon")
        return {"call": counter["calls"], "auth": auth, "amount": data.get("amount")}

    @test_app.post("/auth-fail")
    async def auth_fail():
        counter["calls"] += 1
        return JSONResponse(status_code=401, content={"detail": f"denied-{counter['calls']}"})

    @test_app.post("/forbidden")
    async def forbidden():
        counter["calls"] += 1
        return JSONResponse(status_code=403, content={"detail": f"forbid-{counter['calls']}"})

    @test_app.post("/sse")
    async def sse():
        counter["calls"] += 1
        call_num = counter["calls"]

        async def _gen():
            yield f"data: stream-{call_num}\n\n"

        return StreamingResponse(_gen(), media_type="text/event-stream")

    return test_app, counter


def test_idempotency_isolates_principals_and_detects_payload_mismatch(monkeypatch):
    store = idempotency.IdempotencyStore(ttl=60)
    monkeypatch.setattr(idempotency, "_global_idempotency_store", store)
    test_app, counter = _build_idempotency_test_app()
    client = TestClient(test_app)

    # Principal A executes request
    r_a1 = client.post(
        "/mutate",
        headers={"Authorization": "Bearer tenant-A", "Idempotency-Key": "shared-key-1"},
        json={"amount": 100},
    )
    assert r_a1.status_code == 200
    assert r_a1.json()["auth"] == "Bearer tenant-A"
    assert r_a1.json()["call"] == 1

    # Principal B with the EXACT SAME Idempotency-Key must NOT get Tenant A's response
    r_b1 = client.post(
        "/mutate",
        headers={"Authorization": "Bearer tenant-B", "Idempotency-Key": "shared-key-1"},
        json={"amount": 100},
    )
    assert r_b1.status_code == 200
    assert r_b1.headers.get("Idempotent-Replayed") is None
    assert r_b1.json()["auth"] == "Bearer tenant-B"
    assert r_b1.json()["call"] == 2

    # Anonymous caller with same Idempotency-Key is also distinct from authenticated callers
    r_anon = client.post(
        "/mutate",
        headers={"Idempotency-Key": "shared-key-1"},
        json={"amount": 100},
    )
    assert r_anon.status_code == 200
    assert r_anon.json()["auth"] == "anon"
    assert r_anon.json()["call"] == 3

    # Principal A retries with SAME payload -> replayed!
    r_a2 = client.post(
        "/mutate",
        headers={"Authorization": "Bearer tenant-A", "Idempotency-Key": "shared-key-1"},
        json={"amount": 100},
    )
    assert r_a2.status_code == 200
    assert r_a2.headers.get("Idempotent-Replayed") == "true"
    assert r_a2.json()["call"] == 1

    # Principal A reuses SAME Idempotency-Key with DIFFERENT payload -> 422!
    r_a_mismatch = client.post(
        "/mutate",
        headers={"Authorization": "Bearer tenant-A", "Idempotency-Key": "shared-key-1"},
        json={"amount": 999},
    )
    assert r_a_mismatch.status_code == 422
    assert counter["calls"] == 3


def test_idempotency_never_caches_401_403_or_sse(monkeypatch):
    store = idempotency.IdempotencyStore(ttl=60)
    monkeypatch.setattr(idempotency, "_global_idempotency_store", store)
    test_app, counter = _build_idempotency_test_app()
    client = TestClient(test_app)

    for path, expected_status in (("/auth-fail", 401), ("/forbidden", 403)):
        r1 = client.post(path, headers={"Idempotency-Key": f"k-{expected_status}"})
        r2 = client.post(path, headers={"Idempotency-Key": f"k-{expected_status}"})
        assert r1.status_code == expected_status
        assert r2.status_code == expected_status
        assert r2.headers.get("Idempotent-Replayed") is None
        assert r1.json() != r2.json()

    s1 = client.post("/sse", headers={"Idempotency-Key": "k-sse"})
    s2 = client.post("/sse", headers={"Idempotency-Key": "k-sse"})
    assert s1.status_code == 200
    assert s2.status_code == 200
    assert s2.headers.get("Idempotent-Replayed") is None
    assert s1.text != s2.text


def test_idempotency_store_lru_eviction_body_cap_and_redis_backing():
    async def _run():
        # LRU cap
        store = idempotency.IdempotencyStore(ttl=60, max_entries=2, max_body_bytes=32, redis_url="")
        assert await store.start("k1") is True
        await store.complete("k1", 200, {}, "ok1")
        assert await store.start("k2") is True
        await store.complete("k2", 200, {}, "ok2")
        # Touch k1 so k2 becomes least-recently-used
        assert (await store.get("k1")).body == "ok1"
        assert await store.start("k3") is True
        await store.complete("k3", 200, {}, "ok3")
        assert await store.get("k2") is None
        assert (await store.get("k1")).body == "ok1"
        assert (await store.get("k3")).body == "ok3"

        # Oversized body (> max_body_bytes) is NOT cached
        assert await store.start("k_big") is True
        await store.complete("k_big", 200, {}, "x" * 100)
        assert await store.get("k_big") is None

        # Optional Redis backing
        kv: dict[str, str] = {}

        class _FakeRedis:
            async def get(self, k):
                return kv.get(k)

            async def set(self, k, v, nx=False, ex=None):
                if nx and k in kv:
                    return None
                kv[k] = v
                return True

            async def delete(self, k):
                kv.pop(k, None)

        rstore = idempotency.IdempotencyStore(ttl=60, redis_client=_FakeRedis())
        assert await rstore.start("rk1", request_hash="abc") is True
        assert await rstore.start("rk1", request_hash="abc") is False
        await rstore.complete("rk1", 201, {"content-type": "application/json"}, '{"ok":true}', request_hash="abc")
        rec = await rstore.get("rk1")
        assert rec is not None and rec.status == "completed" and rec.request_hash == "abc"
        assert "rk1" in kv

    asyncio.run(_run())


# =============================================================================
# 3. SSRF CGNAT, IPv4-Mapped IPv6, Redirect Bypass & WAHA Security
# =============================================================================


def _addrinfo(*ips: str):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)) for ip in ips]


def test_ssrf_blocks_cgnat_and_ipv4_mapped_ipv6():
    for blocked in (
        "100.64.0.1",
        "100.127.255.254",
        "::ffff:100.64.0.1",
        "::ffff:127.0.0.1",
        "::ffff:169.254.169.254",
        "::ffff:10.0.0.1",
    ):
        assert ssrf._is_public_ip(blocked) is False, f"{blocked} must be blocked"

    assert ssrf._is_public_ip("93.184.216.34") is True
    assert ssrf._is_public_ip("2606:2800:220:1:248:1893:25c8:1946") is True


def test_ssrf_request_async_blocks_redirect_to_private_and_strips_cross_host_auth():
    class _FakeResp:
        def __init__(self, status_code: int, headers: dict[str, str] | None = None):
            self.status_code = status_code
            self.headers = httpx.Headers(headers or {})

        async def aclose(self):
            return None

    class _FakeClient:
        def __init__(self, responses):
            self.responses = list(responses)
            self.calls = []

        async def request(self, method, url, **kwargs):
            self.calls.append((method, url, dict(kwargs.get("headers") or {}), kwargs.get("follow_redirects")))
            return self.responses.pop(0)

    def _dns(host, *_args, **_kwargs):
        mapping = {
            "public-a.example": _addrinfo("93.184.216.34"),
            "public-b.example": _addrinfo("93.184.216.35"),
            "metadata.internal": _addrinfo("169.254.169.254"),
            "cgnat.internal": _addrinfo("100.64.0.5"),
        }
        return mapping[host]

    # 1. Redirect to metadata IP must raise UnsafeURLError
    client1 = _FakeClient([_FakeResp(302, {"Location": "http://metadata.internal/latest/meta-data/"})])
    with patch.object(socket, "getaddrinfo", side_effect=_dns):
        with pytest.raises(ssrf.UnsafeURLError, match="non-public"):
            asyncio.run(ssrf.request_async(client1, "GET", "https://public-a.example/start", follow_redirects=True))
    assert client1.calls[0][3] is False  # follow_redirects=False ALWAYS passed to httpx

    # 2. Cross-host redirect to another public IP strips Authorization & Cookie
    client2 = _FakeClient([
        _FakeResp(302, {"Location": "https://public-b.example/target"}),
        _FakeResp(200),
    ])
    with patch.object(socket, "getaddrinfo", side_effect=_dns):
        resp = asyncio.run(
            ssrf.request_async(
                client2,
                "GET",
                "https://public-a.example/start",
                headers={"Authorization": "Bearer secret", "Cookie": "sid=abc", "X-Trace": "keep"},
                follow_redirects=True,
            )
        )
    assert resp.status_code == 200
    assert len(client2.calls) == 2
    second_headers = {k.lower(): v for k, v in client2.calls[1][2].items()}
    assert "authorization" not in second_headers
    assert "cookie" not in second_headers
    assert second_headers.get("x-trace") == "keep"
    assert second_headers.get("host") == "public-b.example"

    # 3. Exceeding max 3 redirect hops raises UnsafeURLError
    client3 = _FakeClient([
        _FakeResp(302, {"Location": "https://public-b.example/hop1"}),
        _FakeResp(302, {"Location": "https://public-a.example/hop2"}),
        _FakeResp(302, {"Location": "https://public-b.example/hop3"}),
        _FakeResp(302, {"Location": "https://public-a.example/hop4"}),
    ])
    with patch.object(socket, "getaddrinfo", side_effect=_dns):
        with pytest.raises(ssrf.UnsafeURLError, match="Too many redirects"):
            asyncio.run(ssrf.request_async(client3, "GET", "https://public-a.example/start", follow_redirects=True))


def test_waha_endpoint_ssrf_encryption_and_fail_closed_webhook(monkeypatch):
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "waha-test-encryption-key-2026")
    monkeypatch.delenv("ALLOW_LOCAL_WAHA", raising=False)

    # localhost blocked by default
    with patch.object(socket, "getaddrinfo", return_value=_addrinfo("127.0.0.1")):
        with pytest.raises(ssrf.UnsafeURLError):
            asyncio.run(validate_waha_endpoint("http://localhost:3000"))

    # ALLOW_LOCAL_WAHA=true permits localhost but STILL blocks cloud metadata
    monkeypatch.setenv("ALLOW_LOCAL_WAHA", "true")
    assert asyncio.run(validate_waha_endpoint("http://localhost:3000/")) == "http://localhost:3000"
    with patch.object(socket, "getaddrinfo", return_value=_addrinfo("169.254.169.254")):
        with pytest.raises(ssrf.UnsafeURLError):
            asyncio.run(validate_waha_endpoint("http://169.254.169.254/latest"))
    monkeypatch.delenv("ALLOW_LOCAL_WAHA", raising=False)

    # WahaClient decrypts v2: encrypted api_key in headers and routes via ssrf.request_async
    enc_key = crypto.encrypt_secret("waha-live-secret")
    wc = WahaClient("https://waha.public.example", api_key=enc_key)
    assert wc._headers()["X-Api-Key"] == "waha-live-secret"

    called_urls = []

    async def _fake_ssrf_req(_client, method, url, **kwargs):
        called_urls.append((method, url, kwargs.get("follow_redirects")))
        return SimpleNamespace(status_code=200, json=lambda: {"id": "m1"}, raise_for_status=lambda: None)

    monkeypatch.setattr(ssrf, "request_async", _fake_ssrf_req)
    res = asyncio.run(wc.send_text("sess-1", "123@c.us", "hello"))
    assert res == {"id": "m1"}
    assert called_urls == [("POST", "https://waha.public.example/api/sendText", False)]

    # Webhook fails closed without x-api-key (401)
    client = TestClient(main.app)
    r_no_key = client.post("/webhook/waha", json={"event": "message", "session": "bot_123", "payload": {}})
    assert r_no_key.status_code == 401

    # Webhook rejects wrong x-api-key (403) and never falls back to unrelated bots (404)
    fake_bot = {
        "id": "bot-waha-1",
        "user_id": "owner-1",
        "whatsapp_provider": "waha",
        "omnichannel_config": {
            "waha": {"session_name": "sess_tenant_a", "api_key": enc_key}
        },
    }

    async def _fake_run_db(_fn):
        return SimpleNamespace(data=[fake_bot])

    monkeypatch.setattr(waha, "run_db", _fake_run_db)
    r_wrong_sess = client.post(
        "/webhook/waha",
        headers={"x-api-key": "waha-live-secret"},
        json={"event": "message", "session": "unknown_session", "payload": {}},
    )
    assert r_wrong_sess.status_code == 404

    r_wrong_key = client.post(
        "/webhook/waha",
        headers={"x-api-key": "wrong-secret"},
        json={"event": "message", "session": "sess_tenant_a", "payload": {}},
    )
    assert r_wrong_key.status_code == 403

    r_valid_ignored = client.post(
        "/webhook/waha",
        headers={"x-api-key": "waha-live-secret"},
        json={"event": "presence", "session": "sess_tenant_a", "payload": {}},
    )
    assert r_valid_ignored.status_code == 200
    assert r_valid_ignored.json()["ignored_event"] == "presence"


# =============================================================================
# 4. Cross-Tenant IDORs, RBAC, Widget CORS, Onboarding DDL & Auth Errors
# =============================================================================


def test_permissions_enforce_owner_only_tabs_before_equivalents_and_exact_email(monkeypatch):
    eq_calls = []
    ilike_calls = []

    class _Query:
        def __init__(self, table_name):
            self.table_name = table_name

        def select(self, *_a):
            return self

        def eq(self, col, val):
            eq_calls.append((self.table_name, col, val))
            return self

        def ilike(self, col, val):
            ilike_calls.append((self.table_name, col, val))
            return self

        def limit(self, _n):
            return self

        def execute(self):
            if self.table_name == "chatty_bots":
                return SimpleNamespace(data=[])  # not owner
            return SimpleNamespace(data=[{"role": "admin", "permissions": ["settings", "byok", "billing"]}])

    fake_sb = SimpleNamespace(table=lambda name: _Query(name))
    monkeypatch.setattr(permissions, "supabase", fake_sb)

    async def _direct(fn):
        return fn()

    monkeypatch.setattr(permissions, "run_db", _direct)

    user = {"auth_user_id": "u-admin", "email": "Admin@Example.com"}

    # Admin CANNOT access OWNER_ONLY_TABS even if settings/byok/billing are present
    assert "settings" not in permissions.TAB_EQUIVALENTS["byok"]
    with pytest.raises(HTTPException) as exc_byok:
        asyncio.run(permissions.verify_bot_permission("bot-1", user, "byok"))
    assert exc_byok.value.status_code == 403

    with pytest.raises(HTTPException) as exc_billing:
        asyncio.run(permissions.verify_bot_permission("bot-1", user, "billing"))
    assert exc_billing.value.status_code == 403

    # Exact lowercase .eq("email", ...) used instead of .ilike
    assert ilike_calls == []
    assert ("chatty_team_members", "email", "admin@example.com") in eq_calls


def test_enterprise_tenant_scoping_and_no_swallowed_403(monkeypatch):
    # 1. move_deal_stage requires bot_id and filters by bot_id
    with pytest.raises(ValueError, match="bot_id"):
        asyncio.run(PipelineService.move_deal_stage("deal-1", "stage-2"))

    eq_filters = []

    class _Table:
        def update(self, _u):
            return self

        def select(self, *_a):
            return self

        def eq(self, k, v):
            eq_filters.append((k, v))
            return self

        def order(self, *_a, **_kw):
            return self

        def limit(self, _n):
            return self

        def execute(self):
            return SimpleNamespace(data=[{"id": "x"}])

    monkeypatch.setattr("app.services.enterprise.pipeline_service.supabase", SimpleNamespace(table=lambda _n: _Table()))
    monkeypatch.setattr("app.services.enterprise.pipeline_service.run_db", AsyncMock(side_effect=lambda fn: fn()))

    ok = asyncio.run(PipelineService.move_deal_stage("deal-1", "stage-2", bot_id="bot-A"))
    assert ok is True
    assert ("id", "deal-1") in eq_filters
    assert ("bot_id", "bot-A") in eq_filters

    # 2. get_kanban_board rejects pipeline_id not belonging to bot_id
    with pytest.raises(HTTPException) as exc_pipe:
        asyncio.run(PipelineService.get_kanban_board("bot-A", pipeline_id="foreign-pipe-id"))
    assert exc_pipe.value.status_code == 404

    # 3. replay_dead_letter requires bot_id and scopes by bot_id + status == 'dead_letter'
    with pytest.raises(ValueError, match="bot_id"):
        asyncio.run(EventLogService.replay_dead_letter("evt-1"))

    dlq_filters = []

    class _DlqTable:
        def update(self, _u):
            return self

        def eq(self, k, v):
            dlq_filters.append((k, v))
            return self

        def execute(self):
            return SimpleNamespace(data=[{"id": "evt-1"}])

    monkeypatch.setattr("app.services.enterprise.event_log_service.supabase", SimpleNamespace(table=lambda _n: _DlqTable()))
    monkeypatch.setattr("app.services.enterprise.event_log_service.run_db", AsyncMock(side_effect=lambda fn: fn()))
    assert asyncio.run(EventLogService.replay_dead_letter("evt-1", bot_id="bot-A")) is True
    assert ("id", "evt-1") in dlq_filters
    assert ("bot_id", "bot-A") in dlq_filters
    assert ("status", "dead_letter") in dlq_filters

    # 4. get_deal_by_session must NOT swallow HTTPException(403)
    monkeypatch.setattr(
        enterprise,
        "verify_bot_permission",
        AsyncMock(side_effect=HTTPException(status_code=403, detail="Unauthorized")),
    )
    with pytest.raises(HTTPException) as exc_403:
        asyncio.run(enterprise.get_deal_by_session("sess-1", bot_id="bot-victim", user={"auth_user_id": "attacker"}))
    assert exc_403.value.status_code == 403


def test_event_types_booking_auth_checkout_scoping_and_filter_active(monkeypatch):
    monkeypatch.setenv("FUNCTION_SECRET", "booking-test-secret-32-bytes-minimum")
    monkeypatch.setattr(core_config, "FUNCTION_SECRET", "booking-test-secret-32-bytes-minimum")

    # 1. filter_active bug fix: non-admin requesting active_only=False still gets active_only=True
    seen_active = []

    async def _fake_list(bot_id, active_only=True):
        seen_active.append(active_only)
        return []

    monkeypatch.setattr(event_types, "_get_bot_or_404", AsyncMock(return_value={"id": "bot-1", "allowed_domains": []}))
    monkeypatch.setattr(event_types, "verify_bot_permission", AsyncMock(side_effect=HTTPException(status_code=403, detail="no")))
    monkeypatch.setattr(event_types.event_service, "list_event_types", _fake_list)

    asyncio.run(event_types.list_bot_event_types("bot-1", active_only=False, user={"auth_user_id": "other"}))
    assert seen_active == [True]

    # 2. Signed booking token mint/verify and cross-meeting rejection
    valid_tok = event_types.mint_booking_token("bot-1", "meet-1", "visitor@acme.com")
    claims = event_types.verify_booking_token(valid_tok, "bot-1", "meet-1")
    assert claims["meeting_id"] == "meet-1"

    with pytest.raises(HTTPException) as exc_wrong_meet:
        event_types.verify_booking_token(valid_tok, "bot-1", "meet-OTHER")
    assert exc_wrong_meet.value.status_code == 403

    # 3. Unauthenticated reschedule/cancel/checkout rejected with 401
    empty_req = Request({"type": "http", "method": "POST", "path": "/api/bots/bot-1/booking/cancel", "headers": [], "query_string": b""})
    with pytest.raises(HTTPException) as exc_unauth:
        asyncio.run(event_types._authorize_booking_mutation(empty_req, "bot-1", "meet-1"))
    assert exc_unauth.value.status_code == 401

    # 4. Redirect URL validator blocks javascript: and untrusted hosts
    with pytest.raises(HTTPException) as exc_js:
        event_types._validate_checkout_redirect_url("javascript:alert(1)", "https://chatty.personaliai.com/ok")
    assert exc_js.value.status_code == 400

    with pytest.raises(HTTPException) as exc_evil:
        event_types._validate_checkout_redirect_url("https://evil.attacker.example/steal", "https://chatty.personaliai.com/ok")
    assert exc_evil.value.status_code == 400

    ok_url = event_types._validate_checkout_redirect_url(
        "https://shop.customer.example/thanks",
        "https://chatty.personaliai.com/ok",
        allowed_domains=["shop.customer.example"],
    )
    assert ok_url == "https://shop.customer.example/thanks"

    # 5. Checkout scopes meeting query by BOTH id and bot_id
    checkout_eqs = []

    class _MeetTable:
        def select(self, *_a):
            return self

        def eq(self, k, v):
            checkout_eqs.append((k, v))
            return self

        def limit(self, _n):
            return self

        def execute(self):
            return SimpleNamespace(data=[{"id": "meet-1", "bot_id": "bot-1", "attendee_email": "v@acme.com"}])

    monkeypatch.setattr(event_types, "supabase", SimpleNamespace(table=lambda _n: _MeetTable()))
    monkeypatch.setattr(event_types, "run_db", AsyncMock(side_effect=lambda fn: fn()))
    monkeypatch.setattr(event_types.event_service, "get_event_type", AsyncMock(return_value={"id": "et-1", "price_cents": 5000}))
    monkeypatch.setattr(event_types.payment_service, "create_checkout_session", AsyncMock(return_value={"checkout_url": "https://checkout.stripe.com/test"}))

    out = asyncio.run(
        event_types.create_booking_checkout_endpoint(
            bot_id="bot-1",
            request=empty_req,
            meeting_id="meet-1",
            event_type_id="et-1",
            success_url=None,
            cancel_url=None,
            booking_token=valid_tok,
        )
    )
    assert out["checkout_url"].startswith("https://")
    assert ("id", "meet-1") in checkout_eqs
    assert ("bot_id", "bot-1") in checkout_eqs


def test_voice_reset_rejects_non_ci_session_and_keepalive_rate_limited(monkeypatch):
    from app.schemas.voice import VoiceResetRequest

    req = Request({
        "type": "http",
        "method": "POST",
        "path": "/api/widget/voice/reset",
        "headers": [],
        "query_string": b"",
        "client": ("203.0.113.55", 1234),
    })

    # Non-ci session ID rejected with 403
    with pytest.raises(HTTPException) as exc:
        asyncio.run(voice.reset_widget_voice_session(VoiceResetRequest(bot_id="bot-1", session_id="legacy-victim-sess"), req))
    assert exc.value.status_code == 403

    # Keepalive invokes check_ip_rate -> returns 429 when rate limited
    monkeypatch.setattr(
        voice._sec,
        "check_ip_rate",
        AsyncMock(side_effect=HTTPException(status_code=429, detail="Too many requests")),
    )
    with pytest.raises(HTTPException) as exc_429:
        asyncio.run(voice.widget_voice_keepalive(req))
    assert exc_429.value.status_code == 429


def test_app_factory_metadata_middleware_order_and_widget_cors():
    test_app = create_app()
    client = TestClient(test_app)

    # 1. OpenAPI metadata: MIT + support@personaliai.com
    schema = client.get("/openapi.json").json()
    assert schema["info"]["contact"]["email"] == "support@personaliai.com"
    assert schema["info"]["license"]["name"] == "MIT"

    # 2. Widget CORS never emits '*' with Allow-Credentials: true
    r_no_origin = client.options("/api/widget/theme")
    assert r_no_origin.status_code == 204
    assert r_no_origin.headers.get("access-control-allow-origin") == "*"
    assert "access-control-allow-credentials" not in r_no_origin.headers

    # Invalid / null / plain-http external origins must NOT get Allow-Credentials: true
    for bad_origin in ("null", "*", "http://attacker.example", "javascript://evil"):
        r_bad = client.options("/api/widget/theme", headers={"Origin": bad_origin})
        assert "access-control-allow-credentials" not in r_bad.headers
        assert r_bad.headers.get("access-control-allow-origin") != bad_origin

    # Valid https origin gets reflected + Allow-Credentials: true
    r_good = client.options("/api/widget/theme", headers={"Origin": "https://customer.example"})
    assert r_good.headers.get("access-control-allow-origin") == "https://customer.example"
    assert r_good.headers.get("access-control-allow-credentials") == "true"


def test_onboarding_has_no_runtime_ddl_or_psycopg2():
    src = inspect.getsource(onboarding)
    assert "ALTER TABLE" not in src.upper()
    assert "psycopg2" not in src
    assert onboarding.add_lead_column("Favorite Color!! 123") == "favorite_color_123"
    assert onboarding.add_lead_column("email") is None
    assert onboarding.add_lead_column("!!!") is None


def test_deps_401_does_not_leak_raw_jwt_exception(monkeypatch):
    monkeypatch.setattr(
        deps._jwks_client,
        "get_signing_key_from_jwt",
        MagicMock(side_effect=RuntimeError("internal-jwks-url-secret-details")),
    )
    with pytest.raises(HTTPException) as exc:
        deps.verify_supabase_jwt("Bearer not.a.real.jwt")
    assert exc.value.status_code == 401
    assert exc.value.detail == "Invalid or expired token"
    assert "internal-jwks-url" not in exc.value.detail


# =============================================================================
# 5. Observability, Health Probes, Metrics, Circuit Breaker & Workers
# =============================================================================


def test_logging_luhn_redaction_and_contextvar_request_id():
    # Luhn-valid Visa/MC test PANs redacted; non-Luhn and Unix ms timestamps preserved
    text = "Card 4111-1111-1111-1111 ok; ts=1732856266000; order=9999888877776661"
    redacted = logging_config.redact_sensitive_text(text)
    assert "4111-1111-1111-1111" not in redacted
    assert "[REDACTED_CARD_NUMBER]" in redacted
    assert "1732856266000" in redacted

    # ContextVar propagates request_id into StructuredJsonFormatter automatically
    fmt = logging_config.StructuredJsonFormatter()
    tok = logging_config.request_id_var.set("req-ctx-42")
    try:
        rec = logging.LogRecord("chatty.test", logging.INFO, __file__, 1, "hello", (), None)
        parsed = json.loads(fmt.format(rec))
        assert parsed["request_id"] == "req-ctx-42"
    finally:
        logging_config.request_id_var.reset(tok)


def test_health_probes_sanitize_errors_and_readyz_returns_503(monkeypatch):
    async def _boom(_fn):
        raise RuntimeError("postgres://user:supersecretpassword@db.internal:5432/prod")

    monkeypatch.setattr(health_probes, "run_db", _boom)
    db_res = asyncio.run(health_probes.check_database_health(timeout_sec=1.0))
    assert db_res["status"] == "unhealthy"
    assert "supersecretpassword" not in db_res["error"]
    assert "RuntimeError" in db_res["error"]

    client = TestClient(main.app)
    r_ready = client.get("/ready")
    r_readyz = client.get("/readyz")
    assert r_ready.status_code == 503
    assert r_readyz.status_code == 503

    # /metrics renders Prometheus format
    r_metrics = client.get("/metrics")
    assert r_metrics.status_code == 200
    assert "text/plain" in r_metrics.headers["content-type"]
    assert "chatty_http_requests_total" in r_metrics.text
    assert "chatty_circuit_breaker_state" in r_metrics.text


def test_circuit_breaker_half_open_single_probe_concurrency_gate():
    async def _run():
        breaker = CircuitBreaker("probe_svc", failure_threshold=1, recovery_timeout=0.05, half_open_successes=1)

        async def _fail():
            raise RuntimeError("down")

        with pytest.raises(RuntimeError):
            await breaker.call(_fail)
        assert breaker.state == CircuitState.OPEN

        await asyncio.sleep(0.06)
        assert breaker.state == CircuitState.HALF_OPEN

        started = asyncio.Event()
        release = asyncio.Event()

        async def _slow_probe():
            started.set()
            await release.wait()
            return "recovered"

        probe_task = asyncio.create_task(breaker.call(_slow_probe))
        await started.wait()

        # Concurrent second call while probe is in flight MUST fast-fail!
        with pytest.raises(CircuitBreakerOpenError):
            await breaker.call(_slow_probe)

        release.set()
        assert await probe_task == "recovered"
        assert breaker.state == CircuitState.CLOSED
        assert breaker._half_open_probe_in_flight is False

    asyncio.run(_run())


def test_event_log_worker_import_and_graceful_shutdown(monkeypatch):
    # Verify broken bot_helpers import is fixed to config_store
    src = inspect.getsource(event_log_worker)
    assert "from app.services.omnichannel.config_store import unpack_omnichannel_bot_row" in src
    assert "bot_helpers" not in src

    # Graceful shutdown via stop_event exits promptly
    stop = asyncio.Event()
    calls = {"n": 0}

    async def _fake_drain(limit=50):
        calls["n"] += 1
        stop.set()
        return {"processed": 0, "succeeded": 0, "failed": 0}

    monkeypatch.setattr(event_log_worker, "drain_event_log", _fake_drain)
    asyncio.run(event_log_worker.run_worker_loop(interval_sec=60.0, stop_event=stop))
    assert calls["n"] == 1


def test_job_worker_bounded_concurrency_and_non_blocking_zset_delayed_requeue():
    class _ZSetRedis:
        def __init__(self, messages):
            self.messages = list(messages)
            self.published = []
            self.acked = []
            self.zset: dict[str, dict[str, float]] = {}

        async def xreadgroup(self, **_kw):
            rows, self.messages = self.messages, []
            return [("chatty:jobs", rows)] if rows else []

        async def xack(self, stream, group, stream_id):
            self.acked.append((stream, group, stream_id))

        async def xadd(self, stream, fields, **_kw):
            self.published.append((stream, fields))
            return "9-0"

        async def zadd(self, key, mapping):
            bucket = self.zset.setdefault(key, {})
            bucket.update(mapping)
            return len(mapping)

        async def zrangebyscore(self, key, _min_s, max_s, start=0, num=10):
            bucket = self.zset.get(key, {})
            due = [m for m, score in sorted(bucket.items(), key=lambda kv: kv[1]) if score <= float(max_s)]
            return due[start : start + num]

        async def zrem(self, key, member):
            bucket = self.zset.get(key, {})
            return 1 if bucket.pop(member, None) is not None else 0

    async def _run():
        # 1. Bounded concurrency (max_concurrency=2 across 5 jobs)
        msgs = [
            (f"1-{i}", {"name": "slow", "payload": json.dumps({"i": i}), "idempotency_key": f"k-{i}"})
            for i in range(5)
        ]
        active = 0
        peak = 0

        async def _slow_handler(_payload):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.03)
            active -= 1

        client1 = _ZSetRedis(msgs)
        worker1 = job_worker.RedisStreamWorker(client1, max_concurrency=2, handlers={"slow": _slow_handler})
        stats1 = await worker1.run_once()
        assert stats1["succeeded"] == 5
        assert peak == 2

        # 2. Non-blocking ZSET delayed requeue (does NOT sleep inline!)
        client2 = _ZSetRedis([
            ("2-0", {"name": "flaky", "payload": "{}", "idempotency_key": "retry-k"}),
        ])
        worker2 = job_worker.RedisStreamWorker(
            client2,
            max_attempts=3,
            retry_backoff_base_seconds=5.0,
            retry_backoff_cap_seconds=30.0,
            handlers={"flaky": lambda _: (_ for _ in ()).throw(RuntimeError("transient"))},
        )
        t0 = time.monotonic()
        stats2 = await worker2.run_once()
        elapsed = time.monotonic() - t0
        assert stats2["retried"] == 1
        assert elapsed < 0.5  # Proves no 5s inline sleep!
        assert len(client2.zset[worker2.delayed_queue_key]) == 1
        assert client2.published == []  # Still in delayed ZSET, not immediately re-added

        # Advance score to past -> promoted on next run_once
        for member in list(client2.zset[worker2.delayed_queue_key].keys()):
            client2.zset[worker2.delayed_queue_key][member] = time.time() - 1.0
        await worker2.run_once()
        assert len(client2.published) == 1
        assert client2.published[0][0] == "chatty:jobs"
        assert client2.published[0][1]["attempts"] == "1"

    asyncio.run(_run())


# =============================================================================
# 6. Unified require_user (OAuth & Single-Bot API Key Isolation) + P2 Hardening
# =============================================================================


def test_require_user_unified_oauth_and_single_bot_api_key_isolation(monkeypatch):
    from app.core import oauth as core_oauth

    def _make_req(method: str, path: str, *, path_params: dict[str, str] | None = None, query: str = "") -> Request:
        scope = {
            "type": "http",
            "method": method,
            "path": path,
            "headers": [],
            "query_string": query.encode("utf-8"),
            "path_params": path_params or {},
        }
        return Request(scope)

    owner_user = {"id": "u-int-1", "auth_user_id": "owner-1", "email": "owner@acme.com"}

    # 1. OAuth access token (chatty_oat_*) with read-only scope: GET succeeds, POST rejected with 403
    oauth_read = {"auth_type": "oauth", "user_id": "owner-1", "scopes": ["read"]}
    monkeypatch.setattr(core_oauth, "resolve_principal", AsyncMock(return_value=oauth_read))
    monkeypatch.setattr(core_oauth, "user_dict_for_principal", AsyncMock(return_value=owner_user))

    res_get = asyncio.run(
        deps.require_user(_make_req("GET", "/api/v1/orgs"), authorization="Bearer chatty_oat_read_only")
    )
    assert res_get["auth_user_id"] == "owner-1"
    assert res_get["auth_type"] == "oauth"

    with pytest.raises(HTTPException) as exc_ro_write:
        asyncio.run(
            deps.require_user(_make_req("POST", "/api/v1/orgs"), authorization="Bearer chatty_oat_read_only")
        )
    assert exc_ro_write.value.status_code == 403

    # 2. Single-bot API key (chatty_sk_*): authorized ONLY for assigned bot-A; blocked on bot-B & org routes
    single_bot_key = {
        "auth_type": "api_key",
        "user_id": "owner-1",
        "bot_id": "bot-A",
        "scopes": ["read", "write"],
    }
    monkeypatch.setattr(core_oauth, "resolve_principal", AsyncMock(return_value=single_bot_key))

    # Allowed on assigned bot-A
    res_bot_a = asyncio.run(
        deps.require_user(
            _make_req("POST", "/api/v1/bots/bot-A/plugins", path_params={"bot_id": "bot-A"}),
            authorization="Bearer chatty_sk_single_bot",
        )
    )
    assert res_bot_a["principal_bot_id"] == "bot-A"
    assert res_bot_a["auth_type"] == "api_key"

    # Rejected (403) on another bot-B
    with pytest.raises(HTTPException) as exc_bot_b:
        asyncio.run(
            deps.require_user(
                _make_req("POST", "/api/v1/bots/bot-B/plugins", path_params={"bot_id": "bot-B"}),
                authorization="Bearer chatty_sk_single_bot",
            )
        )
    assert exc_bot_b.value.status_code == 403

    # Rejected (403) on org-wide / account-wide routes
    with pytest.raises(HTTPException) as exc_orgs:
        asyncio.run(
            deps.require_user(
                _make_req("GET", "/api/v1/orgs"),
                authorization="Bearer chatty_sk_single_bot",
            )
        )
    assert exc_orgs.value.status_code == 403

    # Rejected (403) on non-bot-scoped routes lacking bot_id
    with pytest.raises(HTTPException) as exc_no_bot:
        asyncio.run(
            deps.require_user(
                _make_req("GET", "/api/v1/channels/adapters"),
                authorization="Bearer chatty_sk_single_bot",
            )
        )
    assert exc_no_bot.value.status_code == 403


def test_p2_voice_default_url_waha_non_owner_admin_and_security_txt(monkeypatch):
    from pathlib import Path
    from app.routers.waha import WahaConfigPayload

    # 1. voice.py has NO hardcoded founder Cloud Run URL
    voice_src = inspect.getsource(voice)
    assert "649600841713" not in voice_src
    assert 'os.getenv("VOICE_WORKER_URL", "")' in voice_src

    # 2. waha.save_waha_config passes bot owner's user_id (NOT non-owner admin's auth_user_id)
    captured_save: dict[str, Any] = {}

    async def _fake_update_omni(_sb, bot_id, updates, *, user_id=None, **_kw):
        captured_save["bot_id"] = bot_id
        captured_save["user_id"] = user_id
        captured_save["updates"] = updates
        return {"id": bot_id}

    monkeypatch.setattr(waha, "verify_bot_permission", AsyncMock(return_value="admin"))
    monkeypatch.setattr(waha, "validate_waha_endpoint", AsyncMock(return_value="https://waha.tenant.example"))
    monkeypatch.setattr(
        waha,
        "run_db",
        AsyncMock(return_value=SimpleNamespace(data=[{"user_id": "real-bot-owner-99", "omnichannel_config": {}}])),
    )
    monkeypatch.setattr(waha, "update_bot_omnichannel_safe", _fake_update_omni)

    non_owner_admin = {"auth_user_id": "team-admin-42", "email": "admin@team.example"}
    res = asyncio.run(
        waha.save_waha_config(
            WahaConfigPayload(
                bot_id="bot-waha-admin",
                provider="waha",
                waha_endpoint="https://waha.tenant.example",
                waha_api_key="my-waha-key",
            ),
            user=non_owner_admin,
        )
    )
    assert res["ok"] is True
    assert captured_save["user_id"] == "real-bot-owner-99"
    assert captured_save["user_id"] != non_owner_admin["auth_user_id"]

    # 3. RFC 9116 frontend/public/.well-known/security.txt exists and matches SECURITY.md
    repo_root = Path(__file__).resolve().parents[2]
    sec_txt = repo_root / "frontend" / "public" / ".well-known" / "security.txt"
    assert sec_txt.is_file(), f"Missing RFC 9116 security.txt at {sec_txt}"
    txt = sec_txt.read_text(encoding="utf-8")
    assert "Contact: mailto:security@personaliai.com" in txt
    assert "Contact: https://github.com/PersonaliAI/chatty/security/advisories/new" in txt
    assert "Policy: https://github.com/PersonaliAI/chatty/blob/main/SECURITY.md" in txt
    assert "Canonical: https://chatty.personaliai.com/.well-known/security.txt" in txt
    assert "Expires:" in txt
