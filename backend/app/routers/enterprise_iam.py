"""API Router for Enterprise Multi-Tenant IAM, SSO (SAML2/OIDC), SCIM 2.0, and Hash-Chained Audit."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.core.clients import supabase
from app.core.db import run_db
from app.core.deps import require_user
from app.services import enterprise_iam as iam

router = APIRouter(tags=["Enterprise IAM"])

SCIM_MEDIA_TYPE = "application/scim+json"


# ---------------------------------------------------------------------------
# Pydantic v2 Request Schemas
# ---------------------------------------------------------------------------


class CreateOrgRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(..., min_length=1, max_length=160)
    slug: str = Field(..., min_length=3, max_length=64)
    plan: str = Field(default="free", max_length=64)
    settings: dict[str, Any] = Field(default_factory=dict)


class AddOrgMemberRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(..., min_length=3, max_length=254)
    role: Literal["owner", "admin", "billing_admin", "member", "viewer"] = "member"
    display_name: Optional[str] = Field(default=None, max_length=160)
    user_id: Optional[str] = None
    active: bool = True


class UpdateOrgMemberRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Optional[Literal["owner", "admin", "billing_admin", "member", "viewer"]] = None
    active: Optional[bool] = None
    display_name: Optional[str] = Field(default=None, max_length=160)


class CreateSSOConnectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    protocol: Literal["saml2", "oidc"]
    display_name: str = Field(default="Enterprise SSO", max_length=120)
    entity_id: Optional[str] = Field(default=None, max_length=512)
    issuer_url: Optional[str] = Field(default=None, max_length=1024)
    sso_url: Optional[str] = Field(default=None, max_length=1024)
    client_id: Optional[str] = Field(default=None, max_length=256)
    client_secret: Optional[str] = Field(default=None, max_length=4096)
    x509_cert_pem: Optional[str] = Field(default=None, max_length=16384)
    claimed_domains: list[str] = Field(default_factory=list)
    verified_domains: list[str] = Field(default_factory=list)
    enforced: bool = False
    enabled: bool = True


class UpdateSSOConnectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    display_name: Optional[str] = Field(default=None, max_length=120)
    entity_id: Optional[str] = Field(default=None, max_length=512)
    issuer_url: Optional[str] = Field(default=None, max_length=1024)
    sso_url: Optional[str] = Field(default=None, max_length=1024)
    client_id: Optional[str] = Field(default=None, max_length=256)
    client_secret: Optional[str] = Field(default=None, max_length=4096)
    x509_cert_pem: Optional[str] = Field(default=None, max_length=16384)
    claimed_domains: Optional[list[str]] = None
    verified_domains: Optional[list[str]] = None
    enforced: Optional[bool] = None
    enabled: Optional[bool] = None


class VerifySSODomainRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    domain: str = Field(..., min_length=3, max_length=253)


class CreateSCIMTokenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(default="SCIM Provisioning Token", min_length=1, max_length=120)


# ---------------------------------------------------------------------------
# 1. Organizations & RBAC Membership CRUD
# ---------------------------------------------------------------------------


@router.post("/api/v1/orgs", status_code=201)
async def create_org(
    body: CreateOrgRequest,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Create a multi-tenant enterprise organization and assign caller as owner."""
    org = await iam.create_organization(
        name=body.name,
        slug=body.slug,
        user=user,
        plan=body.plan,
        settings=body.settings,
    )
    return {"ok": True, "organization": org}


@router.get("/api/v1/orgs")
async def list_orgs(user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    """List organizations owned by or containing the authenticated user."""
    orgs = await iam.list_user_organizations(user)
    return {"ok": True, "organizations": orgs}


@router.get("/api/v1/orgs/{org_id}")
async def get_org(
    org_id: str,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    org, role = await iam.require_org_role(org_id, user, iam.VALID_ORG_ROLES)
    return {"ok": True, "organization": org, "role": role}


@router.get("/api/v1/orgs/{org_id}/members")
async def list_members(
    org_id: str,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    await iam.require_org_role(org_id, user, iam.VALID_ORG_ROLES)
    members = await iam.list_org_members(org_id)
    return {"ok": True, "members": members}


@router.post("/api/v1/orgs/{org_id}/members", status_code=201)
async def add_member(
    org_id: str,
    body: AddOrgMemberRequest,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    _, caller_role = await iam.require_org_role(org_id, user, iam.ADMIN_ORG_ROLES)
    actor_id = str(user.get("auth_user_id") or user.get("id") or "")
    member = await iam.upsert_org_member(
        org_id=org_id,
        email=body.email,
        role=body.role,
        actor_id=actor_id,
        caller_role=caller_role,
        display_name=body.display_name,
        user_id=body.user_id,
        active=body.active,
    )
    return {"ok": True, "member": member}


@router.patch("/api/v1/orgs/{org_id}/members/{member_id}")
async def patch_member(
    org_id: str,
    member_id: str,
    body: UpdateOrgMemberRequest,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    _, caller_role = await iam.require_org_role(org_id, user, iam.ADMIN_ORG_ROLES)
    actor_id = str(user.get("auth_user_id") or user.get("id") or "")
    member = await iam.update_org_member(
        org_id=org_id,
        member_id=member_id,
        actor_id=actor_id,
        caller_role=caller_role,
        role=body.role,
        active=body.active,
        display_name=body.display_name,
    )
    return {"ok": True, "member": member}


@router.delete("/api/v1/orgs/{org_id}/members/{member_id}")
async def remove_member(
    org_id: str,
    member_id: str,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    _, caller_role = await iam.require_org_role(org_id, user, iam.ADMIN_ORG_ROLES)
    actor_id = str(user.get("auth_user_id") or user.get("id") or "")
    await iam.delete_org_member(
        org_id=org_id,
        member_id=member_id,
        actor_id=actor_id,
        caller_role=caller_role,
    )
    return {"ok": True, "deleted": True}


# ---------------------------------------------------------------------------
# 2. Enterprise SSO (SAML 2.0 & OIDC) + Domain Discovery
# ---------------------------------------------------------------------------


@router.get("/api/v1/orgs/{org_id}/sso")
async def list_sso(
    org_id: str,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    await iam.require_org_role(org_id, user, iam.ADMIN_ORG_ROLES)
    connections = await iam.list_sso_connections(org_id)
    return {"ok": True, "connections": connections}


@router.post("/api/v1/orgs/{org_id}/sso", status_code=201)
async def create_sso(
    org_id: str,
    body: CreateSSOConnectionRequest,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    await iam.require_org_role(org_id, user, iam.ADMIN_ORG_ROLES)
    actor_id = str(user.get("auth_user_id") or user.get("id") or "")
    conn = await iam.create_sso_connection(
        org_id=org_id,
        actor_id=actor_id,
        protocol=body.protocol,
        display_name=body.display_name,
        entity_id=body.entity_id,
        issuer_url=body.issuer_url,
        sso_url=body.sso_url,
        client_id=body.client_id,
        client_secret=body.client_secret,
        x509_cert_pem=body.x509_cert_pem,
        claimed_domains=body.claimed_domains,
        verified_domains=body.verified_domains,
        enforced=body.enforced,
        enabled=body.enabled,
    )
    return {"ok": True, "connection": conn}


@router.post("/api/v1/orgs/{org_id}/sso/{connection_id}/verify-domain")
async def verify_sso_domain(
    org_id: str,
    connection_id: str,
    body: VerifySSODomainRequest,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Verify DNS TXT ownership of a claimed SSO domain and activate it for public discovery."""
    await iam.require_org_role(org_id, user, iam.ADMIN_ORG_ROLES)
    actor_id = str(user.get("auth_user_id") or user.get("id") or "")
    result = await iam.verify_sso_domain(
        org_id=org_id,
        connection_id=connection_id,
        domain=body.domain,
        actor_id=actor_id,
    )
    return {"ok": True, **result}


@router.patch("/api/v1/orgs/{org_id}/sso/{connection_id}")
async def update_sso(
    org_id: str,
    connection_id: str,
    body: UpdateSSOConnectionRequest,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    await iam.require_org_role(org_id, user, iam.ADMIN_ORG_ROLES)
    actor_id = str(user.get("auth_user_id") or user.get("id") or "")
    updates = body.model_dump(exclude_unset=True)
    conn = await iam.update_sso_connection(
        org_id=org_id,
        connection_id=connection_id,
        actor_id=actor_id,
        updates=updates,
    )
    return {"ok": True, "connection": conn}


@router.delete("/api/v1/orgs/{org_id}/sso/{connection_id}")
async def delete_sso(
    org_id: str,
    connection_id: str,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    await iam.require_org_role(org_id, user, iam.ADMIN_ORG_ROLES)
    actor_id = str(user.get("auth_user_id") or user.get("id") or "")
    await iam.delete_sso_connection(org_id=org_id, connection_id=connection_id, actor_id=actor_id)
    return {"ok": True, "deleted": True}


@router.get("/api/v1/sso/discover")
async def discover_sso(email: str = Query(..., min_length=3, max_length=254)) -> dict[str, Any]:
    """Public enterprise SSO domain discovery by user email address."""
    return await iam.discover_sso_for_email(email)


# ---------------------------------------------------------------------------
# 3. SCIM Token Management & SCIM 2.0 Provisioning (RFC 7643 / RFC 7644)
# ---------------------------------------------------------------------------


@router.post("/api/v1/orgs/{org_id}/scim/tokens", status_code=201)
async def mint_scim_token(
    org_id: str,
    body: CreateSCIMTokenRequest,
    response: Response,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    await iam.require_org_role(org_id, user, iam.ADMIN_ORG_ROLES)
    actor_id = str(user.get("auth_user_id") or user.get("id") or "")
    created = await iam.create_scim_token(org_id=org_id, name=body.name, actor_id=actor_id)
    response.headers["Cache-Control"] = "no-store"
    return {"ok": True, "scim_token": created}


@router.get("/api/v1/orgs/{org_id}/scim/tokens")
async def list_scim_tokens(
    org_id: str,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    await iam.require_org_role(org_id, user, iam.ADMIN_ORG_ROLES)
    res = await run_db(
        lambda: supabase.table("chatty_scim_tokens")
        .select("id, org_id, name, prefix, last_used_at, revoked_at, created_at")
        .eq("org_id", org_id)
        .order("created_at", desc=True)
        .execute()
    )
    return {"ok": True, "tokens": res.data or []}


@router.delete("/api/v1/orgs/{org_id}/scim/tokens/{token_id}")
async def revoke_scim_token(
    org_id: str,
    token_id: str,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    await iam.require_org_role(org_id, user, iam.ADMIN_ORG_ROLES)
    actor_id = str(user.get("auth_user_id") or user.get("id") or "")
    await run_db(
        lambda: supabase.table("chatty_scim_tokens")
        .update({"revoked_at": datetime.now(timezone.utc).isoformat()})
        .eq("org_id", org_id)
        .eq("id", token_id)
        .execute()
    )
    await iam.append_chained_audit_event(
        org_id=org_id,
        actor_id=actor_id,
        action="scim.token_revoked",
        resource_type="scim_token",
        resource_id=token_id,
    )
    return {"ok": True, "revoked": True}


def _scim_response(content: dict[str, Any], status_code: int = 200) -> JSONResponse:
    return JSONResponse(content=content, status_code=status_code, media_type=SCIM_MEDIA_TYPE)


async def _require_scim_token(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    return await iam.authenticate_scim_bearer(authorization)


@router.get("/scim/v2/ServiceProviderConfig", tags=["SCIM 2.0"])
async def scim_service_provider_config() -> JSONResponse:
    """RFC 7643 Section 5 ServiceProviderConfig discovery document."""
    return _scim_response({
        "schemas": [iam.SCIM_SPC_SCHEMA],
        "documentationUri": "https://docs.personaliai.com/enterprise/scim",
        "patch": {"supported": True},
        "bulk": {"supported": False, "maxOperations": 0, "maxPayloadSize": 0},
        "filter": {"supported": True, "maxResults": 500},
        "changePassword": {"supported": False},
        "sort": {"supported": False},
        "etag": {"supported": False},
        "authenticationSchemes": [
            {
                "type": "oauthbearertoken",
                "name": "OAuth Bearer Token",
                "description": "Organization-scoped SCIM 2.0 Bearer Token (SHA-256 verified)",
                "primary": True,
            }
        ],
    })


@router.get("/scim/v2/Users", tags=["SCIM 2.0"])
async def scim_list_users_route(
    filter: Optional[str] = Query(default=None),
    startIndex: int = Query(default=1, ge=1),
    count: int = Query(default=100, ge=1, le=500),
    token_row: dict[str, Any] = Depends(_require_scim_token),
) -> JSONResponse:
    body = await iam.scim_list_users(
        token_row["org_id"],
        filter_expr=filter,
        start_index=startIndex,
        count=count,
    )
    return _scim_response(body, status_code=200)


@router.post("/scim/v2/Users", tags=["SCIM 2.0"], status_code=201)
async def scim_create_user_route(
    payload: dict[str, Any],
    token_row: dict[str, Any] = Depends(_require_scim_token),
) -> JSONResponse:
    user_obj = await iam.scim_create_user(
        token_row["org_id"],
        payload,
        actor_id=f"scim:{token_row.get('id')}",
    )
    return _scim_response(user_obj, status_code=201)


@router.get("/scim/v2/Users/{user_id}", tags=["SCIM 2.0"])
async def scim_get_user_route(
    user_id: str,
    token_row: dict[str, Any] = Depends(_require_scim_token),
) -> JSONResponse:
    res = await run_db(
        lambda: supabase.table("chatty_organization_members")
        .select("*")
        .eq("org_id", token_row["org_id"])
        .eq("id", user_id)
        .limit(1)
        .execute()
    )
    if not res or not res.data:
        raise HTTPException(status_code=404, detail=iam.scim_error_body("SCIM user not found", 404))
    return _scim_response(iam.member_to_scim_user(res.data[0]), status_code=200)


@router.patch("/scim/v2/Users/{user_id}", tags=["SCIM 2.0"])
async def scim_patch_user_route(
    user_id: str,
    payload: dict[str, Any],
    token_row: dict[str, Any] = Depends(_require_scim_token),
) -> JSONResponse:
    updated = await iam.scim_patch_user(
        token_row["org_id"],
        user_id,
        payload,
        actor_id=f"scim:{token_row.get('id')}",
    )
    return _scim_response(updated, status_code=200)


@router.put("/scim/v2/Users/{user_id}", tags=["SCIM 2.0"])
async def scim_replace_user_route(
    user_id: str,
    payload: dict[str, Any],
    token_row: dict[str, Any] = Depends(_require_scim_token),
) -> JSONResponse:
    patch_ops = {
        "schemas": [iam.SCIM_PATCH_SCHEMA],
        "Operations": [
            {
                "op": "replace",
                "value": {
                    k: payload[k]
                    for k in ("active", "displayName", "userName", "externalId", "roles")
                    if k in payload
                },
            }
        ],
    }
    updated = await iam.scim_patch_user(
        token_row["org_id"],
        user_id,
        patch_ops,
        actor_id=f"scim:{token_row.get('id')}",
    )
    return _scim_response(updated, status_code=200)


@router.delete("/scim/v2/Users/{user_id}", tags=["SCIM 2.0"], status_code=204)
async def scim_delete_user_route(
    user_id: str,
    token_row: dict[str, Any] = Depends(_require_scim_token),
) -> Response:
    await iam.delete_org_member(
        org_id=token_row["org_id"],
        member_id=user_id,
        actor_id=f"scim:{token_row.get('id')}",
        caller_role="admin",
    )
    return Response(status_code=204)


# ---------------------------------------------------------------------------
# 4. Immutable Hash-Chained Audit Verification
# ---------------------------------------------------------------------------


@router.get("/api/v1/orgs/{org_id}/audit")
async def list_org_audit_chain(
    org_id: str,
    limit: int = Query(default=100, ge=1, le=1000),
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    await iam.require_org_role(org_id, user, ("owner", "admin", "viewer"))
    res = await run_db(
        lambda: supabase.table("chatty_audit_chain")
        .select("*")
        .eq("org_id", org_id)
        .order("seq", desc=True)
        .limit(limit)
        .execute()
    )
    return {"ok": True, "entries": res.data or []}


@router.get("/api/v1/orgs/{org_id}/audit/verify")
async def verify_org_audit_chain(
    org_id: str,
    limit: int = Query(default=1000, ge=1, le=5000),
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Cryptographically verify the organization's immutable SHA-256 audit hash chain."""
    await iam.require_org_role(org_id, user, ("owner", "admin", "viewer"))
    verification = await iam.get_and_verify_org_audit_chain(org_id, limit=limit)
    return {"ok": True, **verification}
