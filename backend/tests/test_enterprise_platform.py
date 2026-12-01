"""Comprehensive unit & integration tests for Chatty's Enterprise Platform:

1. Hybrid Vector + BM25 RAG Engine (`app.services.hybrid_rag`)
2. Enterprise Multi-Tenant IAM, RBAC, SSO/SAML/OIDC, SCIM 2.0 & Hash-Chained Audit
   (`app.services.enterprise_iam`, `app.routers.enterprise_iam`)
3. Enterprise Plugin & Extensibility Platform (`app.services.plugin_platform`,
   `app.routers.plugin_platform`):
   - Versioned `chatty-plugin.json` manifest validation
   - External Streamable HTTP MCP JSON-RPC 2.0 client + allowlist enforcement
   - Pluggable `ChannelRegistry` + `GenericWebhookChannelAdapter` + Standard Webhooks HMAC
   - Out-of-process Lifecycle Hook Runner (`before_incoming_message`,
     `before_outgoing_message` redaction, timeout isolation)
   - External Knowledge Base (RAG) API (`query_external_kb`)
4. Exported OpenAPI 3.1 + AsyncAPI 3.0 contracts and Enterprise SQL migration.
"""

from __future__ import annotations

import asyncio
import base64
import copy
from datetime import datetime, timezone
import json
from pathlib import Path
import time
from types import SimpleNamespace
from typing import Any, Optional
import uuid

from fastapi import HTTPException
from fastapi.testclient import TestClient
import httpx
from pydantic import ValidationError
import pytest
import yaml

import main
from app.core import ssrf
from app.core.circuit_breaker import CircuitBreakerRegistry
from app.core.crypto import decrypt_secret, encrypt_secret
from app.core.deps import require_user
from app.routers import enterprise_iam as iam_router
from app.routers import plugin_platform as plugin_router
from app.services import enterprise_iam as iam
from app.services import hybrid_rag
from app.services.plugin_platform import (
    ChannelAdapter,
    ChannelRegistry,
    ExternalMCPError,
    ExternalMCPServerConfig,
    ExternalMCPToolNotAllowedError,
    GenericWebhookChannelAdapter,
    HookExecutionError,
    PluginManifest,
    call_tool,
    dispatch_hook,
    list_tools,
    mcp_tools_to_llm_declarations,
    query_external_kb,
    sign_standard_webhook_headers,
    validate_plugin_manifest,
    verify_standard_webhook_signature,
)


# ---------------------------------------------------------------------------
# Minimal In-Memory Supabase Stub for Offline Enterprise Platform Tests
# ---------------------------------------------------------------------------


class _FakeResult:
    def __init__(self, data: list[dict[str, Any]]):
        self.data = data


class _FakeQuery:
    def __init__(self, db: "_FakeSupabase", table_name: str):
        self._db = db
        self._table = table_name
        self._op = "select"
        self._payload: Any = None
        self._on_conflict: Optional[str] = None
        self._filters: list[tuple[str, str, Any]] = []
        self._order_by: Optional[tuple[str, bool]] = None
        self._limit: Optional[int] = None

    def select(self, *_args: Any, **_kwargs: Any) -> "_FakeQuery":
        self._op = "select"
        return self

    def insert(self, payload: Any) -> "_FakeQuery":
        self._op = "insert"
        self._payload = payload
        return self

    def upsert(self, payload: Any, on_conflict: Optional[str] = None) -> "_FakeQuery":
        self._op = "upsert"
        self._payload = payload
        self._on_conflict = on_conflict
        return self

    def update(self, payload: dict[str, Any]) -> "_FakeQuery":
        self._op = "update"
        self._payload = payload
        return self

    def delete(self) -> "_FakeQuery":
        self._op = "delete"
        return self

    def eq(self, col: str, val: Any) -> "_FakeQuery":
        self._filters.append(("eq", col, val))
        return self

    def in_(self, col: str, vals: list[Any]) -> "_FakeQuery":
        self._filters.append(("in", col, list(vals)))
        return self

    def is_(self, col: str, val: Any) -> "_FakeQuery":
        self._filters.append(("is", col, val))
        return self

    def contains(self, col: str, val: Any) -> "_FakeQuery":
        self._filters.append(("contains", col, val))
        return self

    def order(self, col: str, desc: bool = False) -> "_FakeQuery":
        self._order_by = (col, desc)
        return self

    def limit(self, n: int) -> "_FakeQuery":
        self._limit = n
        return self

    def _matches(self, row: dict[str, Any]) -> bool:
        for op, col, val in self._filters:
            actual = row.get(col)
            if op == "eq":
                if actual != val:
                    return False
            elif op == "in":
                if actual not in val:
                    return False
            elif op == "is":
                if val == "null" and actual is not None:
                    return False
                if val == "not.null" and actual is None:
                    return False
            elif op == "contains":
                if not isinstance(actual, list):
                    return False
                if not all(item in actual for item in val):
                    return False
        return True

    def execute(self) -> _FakeResult:
        rows = self._db.tables.setdefault(self._table, [])
        now_iso = datetime.now(timezone.utc).isoformat()

        if self._op == "insert":
            items = self._payload if isinstance(self._payload, list) else [self._payload]
            inserted: list[dict[str, Any]] = []
            for raw in items:
                row = copy.deepcopy(raw)
                if self._table == "chatty_audit_chain":
                    self._db.audit_seq += 1
                    row.setdefault("seq", self._db.audit_seq)
                else:
                    row.setdefault("id", str(uuid.uuid4()))
                row.setdefault("created_at", now_iso)
                rows.append(row)
                inserted.append(copy.deepcopy(row))
            return _FakeResult(inserted)

        if self._op == "upsert":
            items = self._payload if isinstance(self._payload, list) else [self._payload]
            conflict_cols = [c.strip() for c in (self._on_conflict or "").split(",") if c.strip()]
            saved: list[dict[str, Any]] = []
            for raw in items:
                row = copy.deepcopy(raw)
                existing_idx = None
                if conflict_cols:
                    for idx, cur in enumerate(rows):
                        if all(cur.get(c) == row.get(c) for c in conflict_cols):
                            existing_idx = idx
                            break
                if existing_idx is not None:
                    rows[existing_idx].update(row)
                    saved.append(copy.deepcopy(rows[existing_idx]))
                else:
                    row.setdefault("id", str(uuid.uuid4()))
                    row.setdefault("created_at", now_iso)
                    rows.append(row)
                    saved.append(copy.deepcopy(row))
            return _FakeResult(saved)

        if self._op == "update":
            updated: list[dict[str, Any]] = []
            for cur in rows:
                if self._matches(cur):
                    cur.update(copy.deepcopy(self._payload))
                    updated.append(copy.deepcopy(cur))
            return _FakeResult(updated)

        if self._op == "delete":
            kept: list[dict[str, Any]] = []
            deleted: list[dict[str, Any]] = []
            for cur in rows:
                if self._matches(cur):
                    deleted.append(copy.deepcopy(cur))
                else:
                    kept.append(cur)
            self._db.tables[self._table] = kept
            return _FakeResult(deleted)

        # select
        matched = [copy.deepcopy(r) for r in rows if self._matches(r)]
        if self._order_by:
            col, desc = self._order_by
            matched.sort(key=lambda r: (r.get(col) is None, r.get(col)), reverse=desc)
        if self._limit is not None:
            matched = matched[: self._limit]
        return _FakeResult(matched)


class _FakeRpcCall:
    def __init__(self, fn):
        self._fn = fn

    def execute(self) -> _FakeResult:
        data = self._fn()
        return _FakeResult(data)


class _FakeSupabase:
    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {}
        self.rpc_handlers: dict[str, Any] = {}
        self.audit_seq = 0

    def table(self, name: str) -> _FakeQuery:
        return _FakeQuery(self, name)

    def rpc(self, name: str, params: dict[str, Any]) -> _FakeRpcCall:
        handler = self.rpc_handlers.get(name)
        if handler is None:
            raise RuntimeError(f"RPC {name} not registered")
        return _FakeRpcCall(lambda: handler(params))


def _patch_supabase(monkeypatch: pytest.MonkeyPatch, fake_db: _FakeSupabase) -> None:
    monkeypatch.setattr(hybrid_rag, "supabase", fake_db)
    monkeypatch.setattr(iam, "supabase", fake_db)
    monkeypatch.setattr(iam_router, "supabase", fake_db)
    monkeypatch.setattr(plugin_router, "supabase", fake_db)


def _reset_circuit_breakers() -> None:
    CircuitBreakerRegistry._instance = None


@pytest.fixture(autouse=True)
def _clean_breakers():
    _reset_circuit_breakers()
    yield
    _reset_circuit_breakers()
    main.app.dependency_overrides.clear()


# ===========================================================================
# 1. Hybrid Vector + BM25 RAG Engine Tests
# ===========================================================================


def test_chunk_text_bounds_overlap_and_edge_cases():
    assert hybrid_rag.chunk_text("") == []
    assert hybrid_rag.chunk_text("   \r\n\t ") == []
    assert hybrid_rag.chunk_text("short text", chunk_size=100, overlap=20) == ["short text"]

    paragraphs = [
        f"Paragraph {i}. Enterprise retrieval supports hybrid vector embeddings and BM25 lexical scoring."
        for i in range(1, 18)
    ]
    doc = "\n\n".join(paragraphs)
    chunks = hybrid_rag.chunk_text(doc, chunk_size=260, overlap=60)
    assert len(chunks) >= 4
    # Strictly respect chunk_size bound on every chunk
    assert all(len(c) <= 260 for c in chunks)
    # Consecutive chunks should share overlapping content from boundary context
    overlap_found = False
    for prev, nxt in zip(chunks, chunks[1:]):
        prev_words = set(prev.split()[-10:])
        nxt_words = set(nxt.split()[:12])
        if prev_words & nxt_words:
            overlap_found = True
            break
    assert overlap_found, "Expected overlapping boundary tokens between consecutive chunks"

    # Degenerate inputs (no whitespace, overlap >= chunk_size) still make monotonic progress
    dense = "a" * 125
    dense_chunks = hybrid_rag.chunk_text(dense, chunk_size=40, overlap=999)
    assert len(dense_chunks) >= 3
    assert all(1 <= len(c) <= 40 for c in dense_chunks)


def test_fuse_rrf_ranking_and_deduplication():
    vector_hits = [
        {"id": "c-vec-only", "content": "Vector only doc", "vector_similarity": 0.94, "metadata": {"name": "Vec"}},
        {"id": "c-both", "content": "Hybrid winner doc", "vector_similarity": 0.89, "metadata": {"name": "Both"}},
        {"id": "c-vec-low", "content": "Lower vector doc", "vector_similarity": 0.70},
    ]
    lexical_hits = [
        {"id": "c-both", "content": "Hybrid winner doc", "lexical_rank": 0.91, "source_id": "src-both"},
        {"id": "c-lex-only", "content": "Lexical only doc", "lexical_rank": 0.88, "metadata": {"name": "Lex"}},
    ]

    fused = hybrid_rag.fuse_rrf(vector_hits, lexical_hits, k=60, top_k=3)
    assert len(fused) == 3
    # c-both appears in both rankings (1/62 + 1/61) so it MUST beat single-source #1 hits (1/61)
    assert fused[0]["id"] == "c-both"
    expected_both_rrf = round((1.0 / 62.0) + (1.0 / 61.0), 8)
    assert fused[0]["rrf_score"] == expected_both_rrf
    # Fields missing from vector side are merged from lexical side without duplication
    assert fused[0]["source_id"] == "src-both"
    assert fused[0]["vector_similarity"] == 0.89
    assert fused[0]["lexical_rank"] == 0.91
    assert len({item["id"] for item in fused}) == 3

    # Deduplication by (source_id, chunk_index) when id is absent
    v2 = [{"source_id": "s1", "chunk_index": 0, "content": "Alpha", "similarity": 0.8}]
    l2 = [{"source_id": "s1", "chunk_index": 0, "content": "Alpha", "bm25_score": 2.5}]
    fused2 = hybrid_rag.fuse_rrf(v2, l2, k=60, top_k=5)
    assert len(fused2) == 1
    assert fused2[0]["rrf_score"] == round(2.0 / 61.0, 8)


def test_search_hybrid_rpc_and_lexical_fallback(monkeypatch: pytest.MonkeyPatch):
    fake_db = _FakeSupabase()
    _patch_supabase(monkeypatch, fake_db)

    async def fake_embed(texts, *, is_query, bot_id=None):
        return [[0.01] * hybrid_rag.EMBED_DIMENSIONS for _ in texts]

    monkeypatch.setattr(hybrid_rag, "_embed_texts", fake_embed)

    captured_rpc: list[dict[str, Any]] = []

    def rpc_handler(params: dict[str, Any]) -> list[dict[str, Any]]:
        captured_rpc.append(params)
        return [
            {
                "id": "chunk-1",
                "bot_id": params["p_bot_id"],
                "source_id": "src-1",
                "chunk_index": 0,
                "content": "SCIM 2.0 bearer tokens use constant-time SHA-256 verification.",
                "metadata": {"name": "Security Architecture", "type": "text"},
                "vector_similarity": 0.91,
                "lexical_rank": 0.77,
                "rrf_score": 0.0325,
            }
        ]

    fake_db.rpc_handlers["match_source_chunks_hybrid"] = rpc_handler

    # 1. Primary RPC path
    hits = asyncio.run(hybrid_rag.search_hybrid("bot-rag-1", "SCIM bearer token verification", top_k=4))
    assert len(hits) == 1
    assert hits[0]["id"] == "chunk-1"
    assert captured_rpc[0]["p_bot_id"] == "bot-rag-1"
    assert captured_rpc[0]["p_match_count"] == 4
    assert len(captured_rpc[0]["p_query_embedding"]) == hybrid_rag.EMBED_DIMENSIONS

    ctx, refs = hybrid_rag.format_hybrid_chunks(hits)
    assert "Security Architecture" in ctx
    assert len(refs) == 1
    assert 0.0 <= refs[0]["confidence"] <= 1.0

    # 2. Fallback path when RPC fails / is unmigrated -> bounded BM25 lexical fallback
    def failing_rpc(_params: dict[str, Any]):
        raise RuntimeError("function match_source_chunks_hybrid does not exist")

    fake_db.rpc_handlers["match_source_chunks_hybrid"] = failing_rpc
    fallback_sources = [
        {
            "id": "src-a",
            "name": "Billing Policy",
            "type": "text",
            "content": "Enterprise plans include annual invoicing and dedicated account managers.",
        },
        {
            "id": "src-b",
            "name": "Webhook Security",
            "type": "text",
            "content": "Standard Webhooks use HMAC-SHA256 v1 base64 signatures with a 300 second replay window.",
        },
    ]
    fb_hits = asyncio.run(
        hybrid_rag.search_hybrid(
            "bot-rag-1",
            "Standard Webhooks HMAC replay window",
            top_k=3,
            fallback_sources=fallback_sources,
        )
    )
    assert len(fb_hits) >= 1
    assert "HMAC-SHA256" in fb_hits[0]["content"]
    assert fb_hits[0]["rrf_score"] > 0


# ===========================================================================
# 2. Enterprise IAM, Hash-Chained Audit, RBAC, SSO & SCIM 2.0 Tests
# ===========================================================================


def test_audit_hash_chain_valid_and_tamper_detection():
    assert iam.verify_audit_chain([]) == {
        "valid": True,
        "checked_count": 0,
        "first_broken_index": None,
        "reason": None,
    }

    entries: list[dict[str, Any]] = []
    prev = iam.GENESIS_HASH
    for i in range(4):
        row = {
            "seq": i + 1,
            "org_id": "org-1",
            "bot_id": None,
            "actor_id": f"user-{i}",
            "action": f"event.{i}",
            "resource_type": "organization",
            "resource_id": "org-1",
            "payload": {"step": i, "ok": True},
            "prev_hash": prev,
            "created_at": f"2026-11-30T00:00:0{i}+00:00",
        }
        row["entry_hash"] = iam.compute_audit_entry_hash(prev, row)
        prev = row["entry_hash"]
        entries.append(row)

    ok_res = iam.verify_audit_chain(entries)
    assert ok_res == {
        "valid": True,
        "checked_count": 4,
        "first_broken_index": None,
        "reason": None,
    }

    # Tamper payload at index 2 -> detected at exact index 2
    tampered_payload = copy.deepcopy(entries)
    tampered_payload[2]["payload"]["step"] = 999
    res_payload = iam.verify_audit_chain(tampered_payload)
    assert res_payload["valid"] is False
    assert res_payload["first_broken_index"] == 2
    assert res_payload["reason"] == "entry_hash_mismatch"

    # Tamper prev_hash at index 1 -> detected at exact index 1
    tampered_prev = copy.deepcopy(entries)
    tampered_prev[1]["prev_hash"] = "f" * 64
    res_prev = iam.verify_audit_chain(tampered_prev)
    assert res_prev["valid"] is False
    assert res_prev["first_broken_index"] == 1
    assert res_prev["reason"] == "prev_hash_mismatch"


def test_org_crud_rbac_sso_discovery_and_encrypted_secrets(monkeypatch: pytest.MonkeyPatch):
    fake_db = _FakeSupabase()
    _patch_supabase(monkeypatch, fake_db)

    async def allow_safe_url(url: str) -> None:
        if "169.254.169.254" in url or "127.0.0.1" in url:
            raise ssrf.UnsafeURLError("Blocked private IP")

    monkeypatch.setattr(ssrf, "assert_safe_url_async", allow_safe_url)

    owner_user = {"auth_user_id": "owner-1", "email": "owner@acme.com", "name": "Alice Owner"}
    viewer_user = {"auth_user_id": "viewer-1", "email": "viewer@acme.com", "name": "Bob Viewer"}

    current_user = {"u": owner_user}
    main.app.dependency_overrides[require_user] = lambda: current_user["u"]
    client = TestClient(main.app)

    # Create organization as owner (self-service MUST force plan="free" even if caller requests "enterprise")
    r_org = client.post(
        "/api/v1/orgs",
        json={"name": "Acme Corp", "slug": "acme-corp", "plan": "enterprise"},
    )
    assert r_org.status_code == 201, r_org.text
    org_obj = r_org.json()["organization"]
    org_id = org_obj["id"]
    assert org_obj["plan"] == "free"

    # Platform superadmin can create an organization with an explicit non-free plan
    current_user["u"] = {"auth_user_id": "sa-1", "email": "sa@platform.example", "role": "superadmin"}
    r_sa_org = client.post(
        "/api/v1/orgs",
        json={"name": "Super Enterprise", "slug": "super-enterprise", "plan": "enterprise"},
    )
    assert r_sa_org.status_code == 201, r_sa_org.text
    assert r_sa_org.json()["organization"]["plan"] == "enterprise"
    current_user["u"] = owner_user

    # Add a viewer member
    r_mem = client.post(
        f"/api/v1/orgs/{org_id}/members",
        json={"email": "viewer@acme.com", "role": "viewer", "user_id": "viewer-1"},
    )
    assert r_mem.status_code == 201

    # Switch to viewer -> allowed to read org & verify audit, FORBIDDEN (403) to add members or create SSO
    current_user["u"] = viewer_user
    assert client.get(f"/api/v1/orgs/{org_id}").status_code == 200
    assert client.post(
        f"/api/v1/orgs/{org_id}/members",
        json={"email": "intruder@acme.com", "role": "admin"},
    ).status_code == 403
    assert client.post(
        f"/api/v1/orgs/{org_id}/sso",
        json={
            "protocol": "oidc",
            "issuer_url": "https://idp.acme.com",
            "client_id": "cid",
            "claimed_domains": ["acme.com"],
        },
    ).status_code == 403

    # Switch back to owner -> create OIDC SSO connection with client_secret
    current_user["u"] = owner_user
    # Non-HTTPS issuer_url must be rejected (400)
    r_bad_sso = client.post(
        f"/api/v1/orgs/{org_id}/sso",
        json={
            "protocol": "oidc",
            "issuer_url": "http://insecure-idp.acme.com",
            "client_id": "cid",
            "claimed_domains": ["acme.com"],
        },
    )
    assert r_bad_sso.status_code == 400

    raw_client_secret = "oidc-super-secret-value-999"
    r_sso = client.post(
        f"/api/v1/orgs/{org_id}/sso",
        json={
            "protocol": "oidc",
            "display_name": "Okta Enterprise",
            "issuer_url": "https://idp.acme.com/oauth2/default",
            "client_id": "okta-client-123",
            "client_secret": raw_client_secret,
            "verified_domains": ["Acme.com"],
            "enforced": True,
        },
    )
    assert r_sso.status_code == 201, r_sso.text
    conn = r_sso.json()["connection"]
    assert conn["has_client_secret"] is True
    assert "client_secret_encrypted" not in conn
    # Anti-domain-squatting: domains land in claimed_domains ONLY; verified_domains stays empty until DNS TXT verified!
    assert conn["claimed_domains"] == ["acme.com"]
    assert conn["verified_domains"] == []
    ver_token = conn["domain_verification_token"]
    assert ver_token.startswith("chatty-sso-verify=")

    # Stored secret in DB must be AES-256-GCM encrypted (never plaintext) and decrypt cleanly
    stored_sso = fake_db.tables["chatty_sso_connections"][0]
    assert stored_sso["client_secret_encrypted"] != raw_client_secret
    assert decrypt_secret(stored_sso["client_secret_encrypted"]) == raw_client_secret

    # Before DNS TXT verification, public SSO discovery MUST NOT return the unverified domain!
    r_disc_unverified = client.get("/api/v1/sso/discover", params={"email": "eng@ACME.com"})
    assert r_disc_unverified.status_code == 200
    assert r_disc_unverified.json()["sso_available"] is False

    # Verification fails when DNS TXT does not carry the expected token
    async def _dns_empty(_domain: str) -> list[str]:
        return ["v=spf1 include:_spf.example.com ~all"]

    monkeypatch.setattr(iam, "lookup_dns_txt_records", _dns_empty)
    r_ver_fail = client.post(
        f"/api/v1/orgs/{org_id}/sso/{conn['id']}/verify-domain",
        json={"domain": "acme.com"},
    )
    assert r_ver_fail.status_code == 400

    # Verification succeeds when DNS TXT matches `domain_verification_token`
    async def _dns_valid(_domain: str) -> list[str]:
        return [ver_token]

    monkeypatch.setattr(iam, "lookup_dns_txt_records", _dns_valid)
    r_ver_ok = client.post(
        f"/api/v1/orgs/{org_id}/sso/{conn['id']}/verify-domain",
        json={"domain": "Acme.com"},
    )
    assert r_ver_ok.status_code == 200, r_ver_ok.text
    assert r_ver_ok.json()["verified"] is True
    assert r_ver_ok.json()["connection"]["verified_domains"] == ["acme.com"]

    # Public SSO domain discovery NOW matches verified domain and returns False for unknown domain
    r_disc = client.get("/api/v1/sso/discover", params={"email": "eng@ACME.com"})
    assert r_disc.status_code == 200
    assert r_disc.json()["sso_available"] is True
    assert r_disc.json()["enforced"] is True
    assert r_disc.json()["protocol"] == "oidc"
    assert r_disc.json()["org_id"] == org_id

    r_disc_none = client.get("/api/v1/sso/discover", params={"email": "someone@other.org"})
    assert r_disc_none.status_code == 200
    assert r_disc_none.json()["sso_available"] is False

    # A second organization CANNOT steal/verify an already-verified domain (409 Conflict)
    other_owner = {"auth_user_id": "owner-2", "email": "owner@rival.com"}
    current_user["u"] = other_owner
    rival_org_id = client.post(
        "/api/v1/orgs",
        json={"name": "Rival Org", "slug": "rival-org"},
    ).json()["organization"]["id"]
    rival_conn = client.post(
        f"/api/v1/orgs/{rival_org_id}/sso",
        json={
            "protocol": "oidc",
            "issuer_url": "https://idp.rival.com",
            "client_id": "rival-cid",
            "claimed_domains": ["acme.com"],
        },
    ).json()["connection"]
    rival_tok = rival_conn["domain_verification_token"]

    async def _dns_rival(_domain: str) -> list[str]:
        return [rival_tok]

    monkeypatch.setattr(iam, "lookup_dns_txt_records", _dns_rival)
    r_conflict = client.post(
        f"/api/v1/orgs/{rival_org_id}/sso/{rival_conn['id']}/verify-domain",
        json={"domain": "acme.com"},
    )
    assert r_conflict.status_code == 409

    # Hash-chained audit log recorded org.created, org.member_upserted, sso.connection_created, sso.domain_verified
    current_user["u"] = owner_user
    r_verify = client.get(f"/api/v1/orgs/{org_id}/audit/verify")
    assert r_verify.status_code == 200
    v_body = r_verify.json()
    assert v_body["valid"] is True
    assert v_body["checked_count"] == 4
    assert v_body["first_broken_index"] is None


def test_iam_owner_escalation_and_last_owner_protection(monkeypatch: pytest.MonkeyPatch):
    fake_db = _FakeSupabase()
    _patch_supabase(monkeypatch, fake_db)

    owner_user = {"auth_user_id": "owner-priv", "email": "owner@priv.example"}
    admin_user = {"auth_user_id": "admin-priv", "email": "admin@priv.example"}
    current_user = {"u": owner_user}
    main.app.dependency_overrides[require_user] = lambda: current_user["u"]
    client = TestClient(main.app)

    org_id = client.post(
        "/api/v1/orgs",
        json={"name": "Priv Corp", "slug": "priv-corp"},
    ).json()["organization"]["id"]

    owner_member_id = fake_db.tables["chatty_organization_members"][0]["id"]

    # Owner adds an admin and a regular member
    r_adm = client.post(
        f"/api/v1/orgs/{org_id}/members",
        json={"email": "admin@priv.example", "role": "admin", "user_id": "admin-priv"},
    )
    assert r_adm.status_code == 201
    admin_member_id = r_adm.json()["member"]["id"]

    r_mem = client.post(
        f"/api/v1/orgs/{org_id}/members",
        json={"email": "member@priv.example", "role": "member", "user_id": "member-priv"},
    )
    assert r_mem.status_code == 201
    regular_member_id = r_mem.json()["member"]["id"]

    # Switch to org admin -> CANNOT invite owner, promote self/member to owner, demote owner, or delete owner!
    current_user["u"] = admin_user
    assert client.post(
        f"/api/v1/orgs/{org_id}/members",
        json={"email": "puppet@priv.example", "role": "owner"},
    ).status_code == 403
    assert client.patch(
        f"/api/v1/orgs/{org_id}/members/{admin_member_id}",
        json={"role": "owner"},
    ).status_code == 403
    assert client.patch(
        f"/api/v1/orgs/{org_id}/members/{regular_member_id}",
        json={"role": "owner"},
    ).status_code == 403
    assert client.patch(
        f"/api/v1/orgs/{org_id}/members/{owner_member_id}",
        json={"role": "viewer"},
    ).status_code == 403
    assert client.delete(
        f"/api/v1/orgs/{org_id}/members/{owner_member_id}",
    ).status_code == 403

    # Switch back to owner -> CANNOT demote, deactivate, or remove the LAST active owner!
    current_user["u"] = owner_user
    assert client.patch(
        f"/api/v1/orgs/{org_id}/members/{owner_member_id}",
        json={"role": "admin"},
    ).status_code == 400
    assert client.patch(
        f"/api/v1/orgs/{org_id}/members/{owner_member_id}",
        json={"active": False},
    ).status_code == 400
    assert client.delete(
        f"/api/v1/orgs/{org_id}/members/{owner_member_id}",
    ).status_code == 400

    # Owner CAN promote admin to second owner, and then safely demote one owner
    assert client.patch(
        f"/api/v1/orgs/{org_id}/members/{admin_member_id}",
        json={"role": "owner"},
    ).status_code == 200
    assert client.patch(
        f"/api/v1/orgs/{org_id}/members/{admin_member_id}",
        json={"role": "admin"},
    ).status_code == 200


def test_audit_canonical_timestamp_invariance_and_optimistic_retry(monkeypatch: pytest.MonkeyPatch):
    # 1. PostgreSQL timestamptz fractional-zero trimming invariance
    base_entry = {
        "org_id": "org-ts",
        "bot_id": None,
        "actor_id": "actor-1",
        "action": "sso.domain_verified",
        "resource_type": "sso_connection",
        "resource_id": "conn-1",
        "payload": {"domain": "acme.com"},
        "prev_hash": iam.GENESIS_HASH,
    }
    variants_780 = [
        "2026-11-30T12:34:56.780Z",
        "2026-11-30T12:34:56.78+00:00",
        "2026-11-30 12:34:56.78+00",
        "2026-11-30T12:34:56.780000+00:00",
        "2026-11-30T12:34:56.780999+00:00",
        "2026-11-30T18:04:56.780+05:30",
    ]
    hashes_780 = {
        iam.compute_audit_entry_hash(iam.GENESIS_HASH, {**base_entry, "created_at": ts})
        for ts in variants_780
    }
    assert len(hashes_780) == 1
    assert iam.normalize_audit_timestamp(variants_780[1]) == "2026-11-30T12:34:56.780Z"

    # Zero-millisecond trimming (".000Z" vs "+00:00")
    h_zero_ms = iam.compute_audit_entry_hash(
        iam.GENESIS_HASH, {**base_entry, "created_at": "2026-11-30T12:34:56.000Z"}
    )
    h_trimmed = iam.compute_audit_entry_hash(
        iam.GENESIS_HASH, {**base_entry, "created_at": "2026-11-30T12:34:56+00:00"}
    )
    assert h_zero_ms == h_trimmed
    # verify_audit_chain succeeds when DB returns Postgres-trimmed timestamptz
    verify_res = iam.verify_audit_chain([
        {**base_entry, "created_at": "2026-11-30 12:34:56+00", "entry_hash": h_zero_ms},
    ])
    assert verify_res["valid"] is True

    # 2. Optimistic retry on PG 23505 sequence contention
    fake_db = _FakeSupabase()
    _patch_supabase(monkeypatch, fake_db)
    # Seed initial entry
    first = asyncio.run(
        iam.append_chained_audit_event(
            org_id="org-retry",
            action="org.created",
            resource_type="organization",
            resource_id="org-retry",
            actor_id="u-1",
        )
    )

    # Simulate a concurrent writer landing between read and insert on attempt 1 -> PG 23505 unique_violation
    orig_execute = _FakeQuery.execute
    state = {"bumped": False}

    def contended_execute(self: _FakeQuery) -> _FakeResult:
        if self._table == "chatty_audit_chain" and self._op == "insert" and not state["bumped"]:
            state["bumped"] = True
            # Concurrent writer inserts a valid entry chained to `first`
            competing = {
                "seq": fake_db.audit_seq + 1,
                "org_id": "org-retry",
                "bot_id": None,
                "actor_id": "u-concurrent",
                "action": "org.concurrent",
                "resource_type": "organization",
                "resource_id": "org-retry",
                "payload": {},
                "prev_hash": first["entry_hash"],
                "created_at": "2026-11-30T12:35:00.000Z",
            }
            competing["entry_hash"] = iam.compute_audit_entry_hash(first["entry_hash"], competing)
            fake_db.audit_seq += 1
            fake_db.tables["chatty_audit_chain"].append(competing)
            raise RuntimeError("duplicate key value violates unique constraint uq_chatty_audit_chain_org_prev_hash (23505)")
        return orig_execute(self)

    monkeypatch.setattr(_FakeQuery, "execute", contended_execute)
    second = asyncio.run(
        iam.append_chained_audit_event(
            org_id="org-retry",
            action="org.after_retry",
            resource_type="organization",
            resource_id="org-retry",
            actor_id="u-2",
        )
    )
    assert state["bumped"] is True
    # Chain must remain 100% linear and valid across all 3 entries (initial, concurrent, retried)
    chain_check = iam.verify_audit_chain(fake_db.tables["chatty_audit_chain"])
    assert chain_check["valid"] is True
    assert chain_check["checked_count"] == 3
    assert second["prev_hash"] == fake_db.tables["chatty_audit_chain"][1]["entry_hash"]


def test_scim_v2_auth_service_provider_config_provision_and_deprovision(monkeypatch: pytest.MonkeyPatch):
    fake_db = _FakeSupabase()
    _patch_supabase(monkeypatch, fake_db)

    owner_user = {"auth_user_id": "owner-scim", "email": "owner@scimcorp.com"}
    main.app.dependency_overrides[require_user] = lambda: owner_user
    client = TestClient(main.app)

    org_id = client.post(
        "/api/v1/orgs",
        json={"name": "SCIM Corp", "slug": "scim-corp"},
    ).json()["organization"]["id"]

    # 1. ServiceProviderConfig discovery (RFC 7643)
    r_spc = client.get("/scim/v2/ServiceProviderConfig")
    assert r_spc.status_code == 200
    assert "application/scim+json" in r_spc.headers["content-type"]
    spc = r_spc.json()
    assert iam.SCIM_SPC_SCHEMA in spc["schemas"]
    assert spc["patch"]["supported"] is True

    # 2. Mint SCIM bearer token (only SHA-256 hash stored)
    r_tok = client.post(
        f"/api/v1/orgs/{org_id}/scim/tokens",
        json={"name": "Okta SCIM Connector"},
    )
    assert r_tok.status_code == 201
    assert r_tok.headers.get("cache-control") == "no-store"
    raw_token = r_tok.json()["scim_token"]["token"]
    token_id = r_tok.json()["scim_token"]["id"]
    assert raw_token.startswith("scim_live_")
    stored_tok = fake_db.tables["chatty_scim_tokens"][0]
    assert stored_tok["token_hash"] == iam.hash_scim_token(raw_token)
    assert "token" not in stored_tok

    # 3. Missing / invalid bearer token -> 401
    assert client.get("/scim/v2/Users").status_code == 401
    assert client.get(
        "/scim/v2/Users",
        headers={"Authorization": "Bearer scim_live_wrong_token"},
    ).status_code == 401

    auth_headers = {"Authorization": f"Bearer {raw_token}"}

    # 4. Provision user via POST /scim/v2/Users
    r_create = client.post(
        "/scim/v2/Users",
        headers=auth_headers,
        json={
            "schemas": [iam.SCIM_USER_SCHEMA],
            "externalId": "okta-u-42",
            "userName": "jane.doe@scimcorp.com",
            "name": {"givenName": "Jane", "familyName": "Doe"},
            "emails": [{"value": "jane.doe@scimcorp.com", "type": "work", "primary": True}],
            "roles": [{"value": "admin", "primary": True}],
            "active": True,
        },
    )
    assert r_create.status_code == 201, r_create.text
    assert "application/scim+json" in r_create.headers["content-type"]
    scim_user = r_create.json()
    scim_user_id = scim_user["id"]
    assert scim_user["userName"] == "jane.doe@scimcorp.com"
    assert scim_user["externalId"] == "okta-u-42"
    assert scim_user["active"] is True

    # 5. Filter query via GET /scim/v2/Users?filter=...
    r_list = client.get(
        "/scim/v2/Users",
        headers=auth_headers,
        params={"filter": 'userName eq "jane.doe@scimcorp.com"'},
    )
    assert r_list.status_code == 200
    assert r_list.json()["totalResults"] == 1
    assert r_list.json()["Resources"][0]["id"] == scim_user_id

    # 6. Deprovision user via RFC 7644 PATCH /scim/v2/Users/{id}
    r_patch = client.patch(
        f"/scim/v2/Users/{scim_user_id}",
        headers=auth_headers,
        json={
            "schemas": [iam.SCIM_PATCH_SCHEMA],
            "Operations": [{"op": "replace", "path": "active", "value": False}],
        },
    )
    assert r_patch.status_code == 200
    assert r_patch.json()["active"] is False

    # 7. Revoke SCIM token -> subsequent SCIM calls fail with 401
    r_rev = client.delete(f"/api/v1/orgs/{org_id}/scim/tokens/{token_id}")
    assert r_rev.status_code == 200
    assert client.get("/scim/v2/Users", headers=auth_headers).status_code == 401

    # Audit chain integrity remains 100% valid across all org + SCIM events
    verify_res = client.get(f"/api/v1/orgs/{org_id}/audit/verify").json()
    assert verify_res["valid"] is True
    assert verify_res["checked_count"] >= 4


# ===========================================================================
# 3. Plugin Platform Tests (Manifest, External MCP, Channels, Hooks, Ext KB)
# ===========================================================================


def _sample_manifest() -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "id": "acme.pii-guard",
        "version": "1.2.3",
        "name": "Acme PII Redactor",
        "description": "Redacts sensitive tokens and queries external enterprise KB.",
        "runtime": "http_webhook",
        "endpoint_url": "https://plugins.acme.example/chatty",
        "scopes": ["messages:read", "messages:write", "kb:query"],
        "tools": [
            {
                "name": "lookup_ticket",
                "description": "Lookup Jira ticket status",
                "input_schema": {
                    "type": "object",
                    "properties": {"ticket_id": {"type": "string"}},
                    "required": ["ticket_id"],
                },
            }
        ],
        "hooks": [
            {
                "event": "before_incoming_message",
                "path": "/hooks/incoming",
                "timeout_ms": 2000,
                "failure_policy": "fail_open",
            },
            {
                "event": "before_outgoing_message",
                "path": "/hooks/outgoing",
                "timeout_ms": 2000,
                "failure_policy": "fail_closed",
            },
        ],
        "channels": [
            {
                "slug": "acme_chat",
                "name": "Acme Internal Chat",
                "outbound_url": "https://plugins.acme.example/channels/outbound",
                "capabilities": {"text": True, "attachments": True},
            }
        ],
        "external_kb": {
            "endpoint_url": "https://kb.acme.example/v1/retrieve",
            "timeout_ms": 3000,
            "max_results": 5,
        },
    }


def test_plugin_manifest_validation_enforces_https_semver_scopes_and_hooks():
    manifest = validate_plugin_manifest(_sample_manifest())
    assert isinstance(manifest, PluginManifest)
    assert manifest.id == "acme.pii-guard"
    assert manifest.resolve_hook_url(manifest.hooks[0]) == "https://plugins.acme.example/chatty/hooks/incoming"

    # Rejects plaintext HTTP endpoint_url
    bad_http = _sample_manifest()
    bad_http["endpoint_url"] = "http://plugins.acme.example/chatty"
    with pytest.raises(ValidationError):
        validate_plugin_manifest(bad_http)

    # Rejects HTTP hook URL
    bad_hook_http = _sample_manifest()
    bad_hook_http["hooks"][0]["url"] = "http://plugins.acme.example/hook"
    with pytest.raises(ValidationError):
        validate_plugin_manifest(bad_hook_http)

    # Rejects invalid SemVer
    for bad_ver in ("1.0", "v1.2.3", "latest", "1.2.3.4"):
        bad = _sample_manifest()
        bad["version"] = bad_ver
        with pytest.raises(ValidationError):
            validate_plugin_manifest(bad)

    # Rejects unknown scopes
    bad_scope = _sample_manifest()
    bad_scope["scopes"] = ["messages:read", "root:superuser"]
    with pytest.raises(ValidationError):
        validate_plugin_manifest(bad_scope)

    # Rejects unknown hook event
    bad_hook_event = _sample_manifest()
    bad_hook_event["hooks"][0]["event"] = "after_database_drop"
    with pytest.raises(ValidationError):
        validate_plugin_manifest(bad_hook_event)

    # Rejects duplicate tool names
    dup_tools = _sample_manifest()
    dup_tools["tools"].append(copy.deepcopy(dup_tools["tools"][0]))
    with pytest.raises(ValidationError):
        validate_plugin_manifest(dup_tools)


def test_external_mcp_client_list_call_ssrf_and_allowlist(monkeypatch: pytest.MonkeyPatch):
    captured_requests: list[dict[str, Any]] = []

    async def fake_ssrf_request(client, method, url, **kwargs):
        captured_requests.append({"method": method, "url": url, "kwargs": kwargs})
        body = kwargs["json"]
        req_id = body["id"]
        if body["method"] == "tools/list":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "tools": [
                            {
                                "name": "search_orders",
                                "description": "Search orders by email",
                                "inputSchema": {"type": "object", "properties": {"email": {"type": "string"}}},
                            },
                            {
                                "name": "delete_database",
                                "description": "Dangerous tool not in allowlist",
                                "inputSchema": {"type": "object", "properties": {}},
                            },
                        ]
                    },
                },
            )
        if body["method"] == "tools/call":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": "Order #1001 is Shipped"}],
                        "isError": False,
                    },
                },
            )
        raise AssertionError(f"Unexpected MCP method: {body['method']}")

    monkeypatch.setattr(ssrf, "request_async", fake_ssrf_request)

    server = ExternalMCPServerConfig(
        id="srv-1",
        bot_id="bot-1",
        name="Shopify ERP",
        url="https://mcp.erp.example/mcp",
        auth_type="bearer",
        auth_secret_encrypted=encrypt_secret("mcp-secret-token-xyz"),
        allowed_tools=["search_orders"],
    )

    tools = asyncio.run(list_tools(server))
    # Only allowlisted tool is returned!
    assert [t["name"] for t in tools] == ["search_orders"]
    assert captured_requests[0]["kwargs"]["follow_redirects"] is False
    assert captured_requests[0]["kwargs"]["headers"]["Authorization"] == "Bearer mcp-secret-token-xyz"

    # LLM declarations are safely namespaced
    decls, dispatch = mcp_tools_to_llm_declarations(server, tools)
    assert len(decls) == 1
    fn_name = decls[0]["function"]["name"]
    assert fn_name.startswith("mcp_shopify_erp__")
    assert dispatch[fn_name] == (server, "search_orders")

    # Calling allowlisted tool succeeds
    res = asyncio.run(call_tool(server, "search_orders", {"email": "buyer@example.com"}))
    assert res["content"][0]["text"] == "Order #1001 is Shipped"

    # Calling disallowed tool MUST raise ExternalMCPToolNotAllowedError BEFORE any network request
    before_count = len(captured_requests)
    with pytest.raises(ExternalMCPToolNotAllowedError):
        asyncio.run(call_tool(server, "delete_database", {}))
    assert len(captured_requests) == before_count

    # Non-HTTPS URL rejected with UnsafeURLError
    insecure_srv = ExternalMCPServerConfig(
        id="srv-bad",
        bot_id="bot-1",
        name="Bad",
        url="http://internal.local/mcp",
    )
    with pytest.raises(ssrf.UnsafeURLError):
        asyncio.run(list_tools(insecure_srv))


def test_channel_registry_and_generic_webhook_adapter_hmac_and_replay(monkeypatch: pytest.MonkeyPatch):
    raw_secret = "whsec_" + base64.b64encode(b"0123456789abcdef0123456789abcdef").decode("ascii")
    adapter = GenericWebhookChannelAdapter(
        channel_id="chan-1",
        slug="acme_desk",
        bot_id="bot-chan-1",
        name="Acme Desk",
        outbound_webhook_url="https://desk.acme.example/outbound",
        signing_secret_encrypted=encrypt_secret(raw_secret),
    )
    assert isinstance(adapter, ChannelAdapter)

    registry = ChannelRegistry()
    registry.register("acme_desk", adapter)
    assert registry.get("acme_desk") is adapter
    assert registry.list_metadata()[0]["slug"] == "acme_desk"
    with pytest.raises(TypeError):
        registry.register("invalid", object())  # type: ignore[arg-type]
    registry.unregister("acme_desk")
    assert registry.get("acme_desk") is None

    # Standard Webhooks HMAC signing + verification + replay guard (<= 300s)
    now = int(time.time())
    body = json.dumps({"sender_id": "u-99", "text": "Hello from custom channel"}).encode("utf-8")
    headers = sign_standard_webhook_headers(raw_secret, body, timestamp=now)

    assert adapter.verify_inbound(headers, body, now=now) == (True, "ok")

    # Tampered payload fails
    ok, reason = adapter.verify_inbound(headers, body + b" ", now=now)
    assert ok is False
    assert reason == "signature_mismatch"

    # Expired timestamp (> 300s) fails replay check
    old_headers = sign_standard_webhook_headers(raw_secret, body, timestamp=now - 301)
    ok_old, reason_old = adapter.verify_inbound(old_headers, body, now=now)
    assert ok_old is False
    assert reason_old == "timestamp_outside_replay_window"

    # Boundary timestamp (exactly 300s) is accepted
    edge_headers = sign_standard_webhook_headers(raw_secret, body, timestamp=now - 300)
    assert adapter.verify_inbound(edge_headers, body, now=now) == (True, "ok")

    # Inbound HTTP endpoint rejects invalid signature (401) and accepts valid signed payload (200)
    fake_db = _FakeSupabase()
    _patch_supabase(monkeypatch, fake_db)
    fake_db.tables["chatty_custom_channels"] = [
        {
            "id": "chan-1",
            "slug": "acme_desk",
            "bot_id": "bot-chan-1",
            "name": "Acme Desk",
            "outbound_webhook_url": "https://desk.acme.example/outbound",
            "signing_secret_encrypted": encrypt_secret(raw_secret),
            "capabilities": {"text": True},
            "enabled": True,
        }
    ]
    fake_db.tables["chatty_installed_plugins"] = []

    client = TestClient(main.app)
    r_bad = client.post(
        "/api/v1/channels/chan-1/inbound",
        content=body,
        headers={"Content-Type": "application/json", **old_headers},
    )
    assert r_bad.status_code == 401

    r_ok = client.post(
        "/api/v1/channels/chan-1/inbound",
        content=body,
        headers={"Content-Type": "application/json", **headers},
    )
    assert r_ok.status_code == 200, r_ok.text
    assert r_ok.json()["accepted"] is True
    assert r_ok.json()["message"]["sender_id"] == "u-99"
    assert r_ok.json()["message"]["channel"] == "acme_desk"

    # Outbound delivery signs with Standard Webhooks headers over ssrf.request_async
    sent_outbound: list[dict[str, Any]] = []

    async def fake_outbound(client_obj, method, url, **kwargs):
        sent_outbound.append({"url": url, "headers": kwargs["headers"], "content": kwargs["content"]})
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(ssrf, "request_async", fake_outbound)
    delivery = asyncio.run(adapter.send_outbound("u-99", "Hi back!"))
    assert delivery["delivered"] is True
    assert verify_standard_webhook_signature(
        raw_secret,
        sent_outbound[0]["headers"],
        sent_outbound[0]["content"],
    ) == (True, "ok")


def test_lifecycle_hook_runner_incoming_outgoing_redaction_and_timeout_isolation(
    monkeypatch: pytest.MonkeyPatch,
):
    raw_secret = "whsec_" + base64.b64encode(b"fedcba9876543210fedcba9876543210").decode("ascii")
    manifest = _sample_manifest()
    plugin_row = {
        "plugin_id": manifest["id"],
        "enabled": True,
        "manifest": manifest,
        "signing_secret_encrypted": encrypt_secret(raw_secret),
    }

    seen_calls: list[dict[str, Any]] = []

    async def fake_hook_http(client_obj, method, url, **kwargs):
        seen_calls.append({"url": url, "headers": kwargs["headers"], "content": kwargs["content"]})
        # Verify hook call carries valid Standard Webhooks signature
        assert verify_standard_webhook_signature(raw_secret, kwargs["headers"], kwargs["content"]) == (True, "ok")
        envelope = json.loads(kwargs["content"].decode("utf-8"))
        if envelope["event"] == "before_incoming_message":
            return httpx.Response(
                200,
                json={
                    "payload": {
                        "text": envelope["payload"]["text"].strip().lower(),
                        "tags": ["normalized"],
                        "forbidden_key": "must_be_ignored",
                    }
                },
            )
        if envelope["event"] == "before_outgoing_message":
            redacted = envelope["payload"]["reply"].replace("123-45-6789", "[REDACTED-SSN]")
            return httpx.Response(200, json={"reply": redacted})
        return httpx.Response(200, json={})

    monkeypatch.setattr(ssrf, "request_async", fake_hook_http)

    # 1. before_incoming_message mutates allowed keys and ignores disallowed keys
    inc_res = asyncio.run(
        dispatch_hook(
            "bot-hook-1",
            "before_incoming_message",
            {"text": "  HELLO WORLD  ", "metadata": {}},
            plugins=[plugin_row],
        )
    )
    assert inc_res.ok is True
    assert inc_res.blocked is False
    assert inc_res.payload["text"] == "hello world"
    assert inc_res.payload["tags"] == ["normalized"]
    assert "forbidden_key" not in inc_res.payload
    assert inc_res.executed_plugins == ["acme.pii-guard"]

    # 2. before_outgoing_message redacts PII from assistant reply
    out_res = asyncio.run(
        dispatch_hook(
            "bot-hook-1",
            "before_outgoing_message",
            {"reply": "Your SSN on file is 123-45-6789."},
            plugins=[plugin_row],
        )
    )
    assert out_res.payload["reply"] == "Your SSN on file is [REDACTED-SSN]."

    # 3. Timeout isolation: fail_open swallows timeout and records error; fail_closed raises HookExecutionError
    async def timeout_http(client_obj, method, url, **kwargs):
        raise httpx.ReadTimeout("Hook timed out after 2s")

    monkeypatch.setattr(ssrf, "request_async", timeout_http)

    # before_incoming_message is configured fail_open in _sample_manifest()
    open_res = asyncio.run(
        dispatch_hook(
            "bot-hook-1",
            "before_incoming_message",
            {"text": "keep original text"},
            plugins=[plugin_row],
        )
    )
    assert open_res.ok is True
    assert open_res.blocked is False
    assert open_res.payload["text"] == "keep original text"
    assert len(open_res.errors) == 1
    assert open_res.errors[0]["plugin_id"] == "acme.pii-guard"

    # before_outgoing_message is configured fail_closed in _sample_manifest()
    with pytest.raises(HookExecutionError):
        asyncio.run(
            dispatch_hook(
                "bot-hook-1",
                "before_outgoing_message",
                {"reply": "sensitive reply"},
                plugins=[plugin_row],
            )
        )


def test_query_external_kb_normalizes_citations_and_blocks_http(monkeypatch: pytest.MonkeyPatch):
    captured: list[dict[str, Any]] = []

    async def fake_kb_http(client_obj, method, url, **kwargs):
        captured.append({"url": url, "headers": kwargs["headers"], "json": kwargs["json"]})
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "Enterprise SLA",
                        "content": "99.99% uptime SLA for Enterprise workspaces.",
                        "url": "https://docs.acme.example/sla",
                        "score": 0.94,
                    },
                    {
                        "title": "Empty passage skipped",
                        "content": "   ",
                        "score": 0.99,
                    },
                    {
                        "name": "SOC2 Compliance",
                        "passage": "Hash-chained audit logs preserve tamper evidence.",
                        "score": 1.4,  # clamped to 1.0
                    },
                ]
            },
        )

    monkeypatch.setattr(ssrf, "request_async", fake_kb_http)

    citations = asyncio.run(
        query_external_kb(
            "https://kb.acme.example/v1/retrieve",
            "ext-kb-secret",
            "What is the enterprise SLA?",
            top_k=2,
        )
    )
    assert len(citations) == 2
    assert captured[0]["headers"]["Authorization"] == "Bearer ext-kb-secret"
    assert captured[0]["json"] == {"query": "What is the enterprise SLA?", "top_k": 2}
    assert citations[0]["title"] == "Enterprise SLA"
    assert citations[0]["type"] == "external_kb"
    assert citations[0]["confidence"] == 0.94
    assert citations[1]["confidence"] == 1.0

    # Plaintext HTTP external KB rejected
    with pytest.raises(ssrf.UnsafeURLError):
        asyncio.run(query_external_kb("http://kb.internal/retrieve", None, "hello"))


def test_plugin_adapters_bot_scoped_unregister_and_bot_scoped_hook_breaker(
    monkeypatch: pytest.MonkeyPatch,
):
    from app.services.plugin_platform import (
        get_adapter,
        register_adapter,
        unregister_adapter,
    )

    fake_db = _FakeSupabase()
    _patch_supabase(monkeypatch, fake_db)

    async def allow_safe_url(_url: str) -> None:
        return None

    async def allow_bot_a(bot_id: str, _user: dict[str, Any], _tab: str) -> str:
        if bot_id != "bot-a":
            raise HTTPException(status_code=403, detail="Forbidden")
        return "owner"

    monkeypatch.setattr(ssrf, "assert_safe_url_async", allow_safe_url)
    monkeypatch.setattr(plugin_router, "verify_bot_permission", allow_bot_a)

    raw_sec = "whsec_" + base64.b64encode(b"11112222333344445555666677778888").decode("ascii")
    adapter_b = GenericWebhookChannelAdapter(
        channel_id="chan-b",
        slug="secret_slack",
        bot_id="bot-b",
        name="Tenant B Channel",
        outbound_webhook_url="https://tenant-b.example/hook",
        signing_secret_encrypted=encrypt_secret(raw_sec),
    )
    register_adapter("bot-b:secret_slack", adapter_b)

    main.app.dependency_overrides[require_user] = lambda: {"auth_user_id": "owner-a", "email": "a@example.com"}
    client = TestClient(main.app)

    try:
        # Creating custom channel for bot-a registers it in ChannelRegistry
        r_create = client.post(
            "/api/v1/bots/bot-a/channels/custom",
            json={
                "slug": "alpha_desk",
                "name": "Alpha Desk",
                "outbound_webhook_url": "https://alpha.example/hook",
            },
        )
        assert r_create.status_code == 201, r_create.text
        chan_a_id = r_create.json()["channel"]["id"]
        assert get_adapter("bot-a:alpha_desk") is not None

        # GET /api/v1/channels/adapters REQUIRES bot_id (422 if omitted)
        assert client.get("/api/v1/channels/adapters").status_code == 422

        # Forbidden for unauthorized bot-b (403)
        assert client.get("/api/v1/channels/adapters", params={"bot_id": "bot-b"}).status_code == 403

        # Authorized for bot-a -> returns ONLY bot-a's adapter, ZERO leakage of bot-b!
        r_list = client.get("/api/v1/channels/adapters", params={"bot_id": "bot-a"})
        assert r_list.status_code == 200
        slugs = [a["slug"] for a in r_list.json()["adapters"]]
        assert "bot-a:alpha_desk" in slugs
        assert "bot-b:secret_slack" not in slugs

        # Deleting custom channel cleanly unregisters its adapter from ChannelRegistry
        r_del = client.delete(f"/api/v1/bots/bot-a/channels/custom/{chan_a_id}")
        assert r_del.status_code == 200
        assert get_adapter("bot-a:alpha_desk") is None
    finally:
        unregister_adapter("bot-a:alpha_desk")
        unregister_adapter("bot-b:secret_slack")

    # Circuit breaker keys in hook_runner.py are strictly isolated by bot_id
    manifest = _sample_manifest()
    plugin_row = {
        "plugin_id": manifest["id"],
        "enabled": True,
        "manifest": manifest,
        "signing_secret_encrypted": encrypt_secret(raw_sec),
    }

    async def fail_for_bot_a(client_obj, method, url, **kwargs):
        env = json.loads(kwargs["content"].decode("utf-8"))
        if env["bot_id"] == "bot-breaker-a":
            raise httpx.ReadTimeout("Bot A plugin down")
        return httpx.Response(200, json={"payload": {"text": "bot-b-ok"}})

    monkeypatch.setattr(ssrf, "request_async", fail_for_bot_a)

    # Trip bot-breaker-a's circuit breaker (failure_threshold=4)
    for _ in range(5):
        asyncio.run(
            dispatch_hook(
                "bot-breaker-a",
                "before_incoming_message",
                {"text": "hi"},
                plugins=[plugin_row],
            )
        )

    # bot-breaker-b using the EXACT SAME manifest.id & event MUST still succeed!
    res_b = asyncio.run(
        dispatch_hook(
            "bot-breaker-b",
            "before_incoming_message",
            {"text": "hi"},
            plugins=[plugin_row],
        )
    )
    assert res_b.payload["text"] == "bot-b-ok"
    reg = CircuitBreakerRegistry.get_instance()
    assert f"plugin_hook:bot-breaker-a:{manifest['id']}:before_incoming_message" in reg._breakers
    assert f"plugin_hook:bot-breaker-b:{manifest['id']}:before_incoming_message" in reg._breakers


# ===========================================================================
# 4. Generated OpenAPI 3.1, AsyncAPI 3.0 & Enterprise Migration Verification
# ===========================================================================


def test_exported_openapi_and_asyncapi_specs_and_migration():
    backend_root = Path(__file__).resolve().parents[1]
    openapi_path = backend_root / "specs" / "openapi.json"
    asyncapi_path = backend_root / "specs" / "asyncapi-sse.yaml"
    migration_path = backend_root / "supabase" / "migrations" / "20261129000000_enterprise_rag_iam_plugins.sql"

    assert openapi_path.is_file(), f"Missing generated OpenAPI spec: {openapi_path}"
    assert asyncapi_path.is_file(), f"Missing generated AsyncAPI spec: {asyncapi_path}"
    assert migration_path.is_file(), f"Missing Enterprise migration: {migration_path}"

    openapi = json.loads(openapi_path.read_text(encoding="utf-8"))
    assert str(openapi.get("openapi", "")).startswith("3.1")
    paths = openapi.get("paths") or {}
    for required_path in (
        "/api/v1/orgs",
        "/api/v1/orgs/{org_id}/members",
        "/api/v1/orgs/{org_id}/sso",
        "/api/v1/orgs/{org_id}/sso/{connection_id}/verify-domain",
        "/api/v1/sso/discover",
        "/api/v1/orgs/{org_id}/audit/verify",
        "/scim/v2/ServiceProviderConfig",
        "/scim/v2/Users",
        "/scim/v2/Users/{user_id}",
        "/api/v1/plugins/validate-manifest",
        "/api/v1/bots/{bot_id}/plugins",
        "/api/v1/bots/{bot_id}/mcp-servers",
        "/api/v1/channels/{channel_id}/inbound",
    ):
        assert required_path in paths, f"OpenAPI spec missing required enterprise path: {required_path}"

    asyncapi = yaml.safe_load(asyncapi_path.read_text(encoding="utf-8"))
    assert asyncapi["asyncapi"] == "3.0.0"
    channels = asyncapi["channels"]
    for ch in (
        "widgetChatStream",
        "widgetLive",
        "widgetIdentity",
        "standardWebhooks",
        "customChannelInbound",
        "pluginLifecycleHooks",
    ):
        assert ch in channels, f"AsyncAPI spec missing channel: {ch}"

    sql = migration_path.read_text(encoding="utf-8")
    for required_obj in (
        "chatty_source_chunks",
        "UNIQUE (bot_id, source_id, chunk_index)",
        "match_source_chunks_hybrid",
        "chatty_organizations",
        "chatty_organization_members",
        "chatty_sso_connections",
        "claimed_domains",
        "domain_verification_token",
        "chatty_scim_tokens",
        "chatty_audit_chain",
        "chatty_external_mcp_servers",
        "chatty_custom_channels",
        "chatty_installed_plugins",
        "ENABLE ROW LEVEL SECURITY",
        "FUNCTION public.is_org_member(p_org_id uuid)",
        "FUNCTION public.is_org_admin(p_org_id uuid)",
        "SECURITY DEFINER",
        "SET search_path = public",
    ):
        assert required_obj in sql, f"Migration missing {required_obj}"
    # Must NOT have the PG 42P10-causing partial unique index predicate on chatty_source_chunks
    assert "WHERE source_id IS NOT NULL" not in sql
