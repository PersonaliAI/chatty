"""Synchronous (`ChattyClient`) and Asynchronous (`AsyncChattyClient`) REST Clients.

Uses Python's stdlib `urllib.request` by default (zero mandatory runtime dependencies),
with optional `httpx` client support, automatic `Idempotency-Key` headers on mutating
calls, and exponential retry backoff on HTTP 429 and 5xx responses.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import random
import time
from typing import Any, Callable, Mapping, Optional, Union
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen
import uuid

DEFAULT_BASE_URL = "https://api.chatty.personaliai.com"
DEFAULT_TIMEOUT_SECONDS = 15.0
DEFAULT_MAX_RETRIES = 3
DEFAULT_RETRY_BASE_SECONDS = 0.25
SDK_VERSION = "1.0.0"

_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


class ChattyAPIError(RuntimeError):
    """Structured API error raised for non-2xx Chatty REST responses."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        detail: str,
        request_id: Optional[str] = None,
        body: Any = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.detail = detail
        self.request_id = request_id
        self.body = body


@dataclass
class _RawResponse:
    status_code: int
    headers: dict[str, str]
    text: str


def _enc(value: str) -> str:
    return quote(str(value), safe="")


def _parse_retry_after(headers: Mapping[str, str]) -> Optional[float]:
    val = headers.get("retry-after")
    if not val:
        return None
    try:
        secs = float(val.strip())
        if secs >= 0:
            return min(secs, 30.0)
    except ValueError:
        pass
    return None


def _urllib_transport(
    method: str,
    url: str,
    headers: dict[str, str],
    body: Optional[bytes],
    timeout: float,
) -> _RawResponse:
    req = Request(url=url, data=body, headers=headers, method=method)
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw_headers = {k.lower(): v for k, v in resp.headers.items()}
            text = resp.read().decode("utf-8", errors="replace")
            return _RawResponse(status_code=resp.status, headers=raw_headers, text=text)
    except HTTPError as exc:
        raw_headers = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
        text = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        return _RawResponse(status_code=exc.code, headers=raw_headers, text=text)


def _decode_response(method: str, path: str, resp: _RawResponse) -> Any:
    if resp.status_code == 204:
        return None
    parsed: Any = None
    if resp.text:
        try:
            parsed = json.loads(resp.text)
        except json.JSONDecodeError:
            parsed = resp.text

    if resp.status_code >= 400:
        detail = (
            str(parsed["detail"])
            if isinstance(parsed, dict) and "detail" in parsed
            else (resp.text or f"HTTP {resp.status_code}")
        )
        raise ChattyAPIError(
            f"Chatty API {method} {path} failed ({resp.status_code}): {detail}",
            status_code=resp.status_code,
            detail=detail,
            request_id=resp.headers.get("x-request-id"),
            body=parsed,
        )
    return parsed


# ---------------------------------------------------------------------------
# Sync Resource Namespaces
# ---------------------------------------------------------------------------


class _SyncBotsResource:
    def __init__(self, client: "ChattyClient") -> None:
        self._c = client

    def list(self) -> list[dict[str, Any]]:
        return self._c.request("GET", "/api/v1/bots")

    def get(self, bot_id: str) -> dict[str, Any]:
        return self._c.request("GET", f"/api/v1/bots/{_enc(bot_id)}")

    def create(self, payload: dict[str, Any], *, idempotency_key: Optional[Union[str, bool]] = None) -> dict[str, Any]:
        return self._c.request("POST", "/api/v1/bots", json_body=payload, idempotency_key=idempotency_key)

    def update(
        self,
        bot_id: str,
        payload: dict[str, Any],
        *,
        idempotency_key: Optional[Union[str, bool]] = None,
    ) -> dict[str, Any]:
        return self._c.request("PATCH", f"/api/v1/bots/{_enc(bot_id)}", json_body=payload, idempotency_key=idempotency_key)

    def delete(self, bot_id: str) -> dict[str, Any]:
        return self._c.request("DELETE", f"/api/bots/{_enc(bot_id)}")


class _SyncKnowledgeResource:
    def __init__(self, client: "ChattyClient") -> None:
        self._c = client

    def upload_text(
        self,
        name: str,
        content: str,
        *,
        bot_id: Optional[str] = None,
        idempotency_key: Optional[Union[str, bool]] = None,
    ) -> dict[str, Any]:
        if bot_id:
            return self._c.request(
                "POST",
                f"/api/v1/bots/{_enc(bot_id)}/knowledge",
                json_body={"name": name, "content": content},
                idempotency_key=idempotency_key,
            )
        return self._c.request(
            "POST",
            "/api/v1/knowledge",
            json_body={"type": "text", "name": name, "content": content},
            idempotency_key=idempotency_key,
        )

    def crawl_url(
        self,
        url: str,
        *,
        name: Optional[str] = None,
        idempotency_key: Optional[Union[str, bool]] = None,
    ) -> dict[str, Any]:
        return self._c.request(
            "POST",
            "/api/v1/knowledge",
            json_body={"type": "url", "name": name or url, "url": url},
            idempotency_key=idempotency_key,
        )

    def list(self) -> dict[str, Any]:
        return self._c.request("GET", "/api/v1/knowledge")

    def delete(self, source_id: str) -> dict[str, Any]:
        return self._c.request("DELETE", f"/api/v1/knowledge/{_enc(source_id)}")


class _SyncLeadsResource:
    def __init__(self, client: "ChattyClient") -> None:
        self._c = client

    def list(self, *, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        qs = urlencode({"limit": limit, "offset": offset})
        return self._c.request("GET", f"/api/v1/leads?{qs}")

    def export(self, *, bot_id: Optional[str] = None, limit: int = 200, offset: int = 0) -> Any:
        if bot_id:
            return self._c.request("GET", f"/api/bots/{_enc(bot_id)}/leads")
        return self.list(limit=limit, offset=offset)


class _SyncWebhooksResource:
    def __init__(self, client: "ChattyClient") -> None:
        self._c = client

    def list(self) -> dict[str, Any]:
        return self._c.request("GET", "/api/v1/webhooks")

    def create(
        self,
        url: str,
        events: list[str],
        *,
        idempotency_key: Optional[Union[str, bool]] = None,
    ) -> dict[str, Any]:
        return self._c.request(
            "POST",
            "/api/v1/webhooks",
            json_body={"url": url, "events": events},
            idempotency_key=idempotency_key,
        )

    def delete(self, webhook_id: str) -> dict[str, Any]:
        return self._c.request("DELETE", f"/api/v1/webhooks/{_enc(webhook_id)}")


class _SyncGdprResource:
    def __init__(self, client: "ChattyClient") -> None:
        self._c = client

    def export_contact(self, bot_id: str) -> dict[str, Any]:
        return self._c.request("GET", f"/api/admin/inbox/contacts/export?bot_id={_enc(bot_id)}")

    def erase_contact(self, bot_id: str, contact_id: str) -> dict[str, Any]:
        return self._c.request(
            "DELETE",
            f"/api/admin/inbox/contacts/{_enc(contact_id)}?bot_id={_enc(bot_id)}",
        )


class _SyncOrgsResource:
    def __init__(self, client: "ChattyClient") -> None:
        self._c = client

    def list(self) -> dict[str, Any]:
        return self._c.request("GET", "/api/v1/orgs")

    def get(self, org_id: str) -> dict[str, Any]:
        return self._c.request("GET", f"/api/v1/orgs/{_enc(org_id)}")

    def create(
        self,
        name: str,
        slug: str,
        *,
        plan: str = "enterprise",
        settings: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        return self._c.request(
            "POST",
            "/api/v1/orgs",
            json_body={"name": name, "slug": slug, "plan": plan, "settings": settings or {}},
        )

    def verify_audit_chain(self, org_id: str, *, limit: Optional[int] = None) -> dict[str, Any]:
        suffix = f"?limit={int(limit)}" if limit is not None else ""
        return self._c.request("GET", f"/api/v1/orgs/{_enc(org_id)}/audit/verify{suffix}")


class _SyncPluginsResource:
    def __init__(self, client: "ChattyClient") -> None:
        self._c = client

    def validate_manifest(self, manifest: dict[str, Any]) -> dict[str, Any]:
        return self._c.request("POST", "/api/v1/plugins/validate-manifest", json_body=manifest)

    def list(self, bot_id: str) -> dict[str, Any]:
        return self._c.request("GET", f"/api/v1/bots/{_enc(bot_id)}/plugins")

    def install(
        self,
        bot_id: str,
        manifest: dict[str, Any],
        *,
        config: Optional[dict[str, Any]] = None,
        enabled: bool = True,
    ) -> dict[str, Any]:
        return self._c.request(
            "POST",
            f"/api/v1/bots/{_enc(bot_id)}/plugins",
            json_body={"manifest": manifest, "config": config or {}, "enabled": enabled},
        )

    def uninstall(self, bot_id: str, plugin_id: str) -> dict[str, Any]:
        return self._c.request("DELETE", f"/api/v1/bots/{_enc(bot_id)}/plugins/{_enc(plugin_id)}")

    def list_mcp_servers(self, bot_id: str) -> dict[str, Any]:
        return self._c.request("GET", f"/api/v1/bots/{_enc(bot_id)}/mcp-servers")

    def add_mcp_server(self, bot_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._c.request("POST", f"/api/v1/bots/{_enc(bot_id)}/mcp-servers", json_body=payload)

    def delete_mcp_server(self, bot_id: str, server_id: str) -> dict[str, Any]:
        return self._c.request("DELETE", f"/api/v1/bots/{_enc(bot_id)}/mcp-servers/{_enc(server_id)}")


class ChattyClient:
    """Synchronous Chatty Enterprise REST SDK client (zero required runtime dependencies)."""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        retry_base_seconds: float = DEFAULT_RETRY_BASE_SECONDS,
        transport: Optional[Callable[[str, str, dict[str, str], Optional[bytes], float], _RawResponse]] = None,
        httpx_client: Any = None,
    ) -> None:
        if not api_key or not api_key.strip():
            raise ValueError("ChattyClient requires a non-empty api_key")
        self.api_key = api_key.strip()
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.timeout = max(0.1, float(timeout))
        self.max_retries = max(0, int(max_retries))
        self.retry_base_seconds = max(0.005, float(retry_base_seconds))
        self._transport = transport
        self._httpx_client = httpx_client

        self.bots = _SyncBotsResource(self)
        self.knowledge = _SyncKnowledgeResource(self)
        self.leads = _SyncLeadsResource(self)
        self.webhooks = _SyncWebhooksResource(self)
        self.gdpr = _SyncGdprResource(self)
        self.orgs = _SyncOrgsResource(self)
        self.plugins = _SyncPluginsResource(self)

    def __enter__(self) -> "ChattyClient":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def close(self) -> None:
        if self._httpx_client is not None and hasattr(self._httpx_client, "close"):
            self._httpx_client.close()

    def chat(
        self,
        text: str,
        *,
        session_id: Optional[str] = None,
        visitor_timezone: Optional[str] = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"text": text}
        if session_id:
            body["session_id"] = session_id
        if visitor_timezone:
            body["visitor_timezone"] = visitor_timezone
        return self.request("POST", "/api/v1/chat", json_body=body)

    def _send_once(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: Optional[bytes],
        timeout: float,
    ) -> _RawResponse:
        if self._transport is not None:
            return self._transport(method, url, headers, body, timeout)
        if self._httpx_client is not None:
            r = self._httpx_client.request(method, url, headers=headers, content=body, timeout=timeout)
            return _RawResponse(
                status_code=r.status_code,
                headers={k.lower(): v for k, v in r.headers.items()},
                text=r.text,
            )
        return _urllib_transport(method, url, headers, body, timeout)

    def request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        idempotency_key: Optional[Union[str, bool]] = None,
        headers: Optional[Mapping[str, str]] = None,
        timeout: Optional[float] = None,
    ) -> Any:
        upper = method.upper()
        url = f"{self.base_url}{path if path.startswith('/') else '/' + path}"
        eff_timeout = max(0.1, float(timeout)) if timeout is not None else self.timeout

        req_headers: dict[str, str] = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            "User-Agent": f"chatty-python/{SDK_VERSION}",
        }
        if headers:
            req_headers.update(headers)

        body_bytes: Optional[bytes] = None
        if json_body is not None:
            req_headers["Content-Type"] = "application/json"
            body_bytes = json.dumps(json_body).encode("utf-8")

        if upper in _MUTATING_METHODS and idempotency_key is not False:
            if isinstance(idempotency_key, str) and idempotency_key.strip():
                req_headers["Idempotency-Key"] = idempotency_key.strip()
            else:
                req_headers["Idempotency-Key"] = str(uuid.uuid4())

        last_exc: Optional[BaseException] = None
        for attempt in range(self.max_retries + 1):
            try:
                resp = self._send_once(upper, url, req_headers, body_bytes, eff_timeout)
                retryable = resp.status_code == 429 or (500 <= resp.status_code <= 599)
                if retryable and attempt < self.max_retries:
                    retry_after = _parse_retry_after(resp.headers)
                    delay = retry_after if retry_after is not None else (
                        self.retry_base_seconds * (2 ** attempt) + random.uniform(0, 0.05)
                    )
                    time.sleep(delay)
                    continue
                return _decode_response(upper, path, resp)
            except ChattyAPIError:
                raise
            except (URLError, TimeoutError, OSError) as exc:
                last_exc = exc
                if attempt >= self.max_retries:
                    raise
                time.sleep(self.retry_base_seconds * (2 ** attempt) + random.uniform(0, 0.05))

        if last_exc:
            raise last_exc
        raise RuntimeError("Request loop terminated unexpectedly")


# ---------------------------------------------------------------------------
# Async Resource Namespaces & AsyncChattyClient
# ---------------------------------------------------------------------------


class _AsyncBotsResource:
    def __init__(self, client: "AsyncChattyClient") -> None:
        self._c = client

    async def list(self) -> list[dict[str, Any]]:
        return await self._c.request("GET", "/api/v1/bots")

    async def get(self, bot_id: str) -> dict[str, Any]:
        return await self._c.request("GET", f"/api/v1/bots/{_enc(bot_id)}")

    async def create(self, payload: dict[str, Any], *, idempotency_key: Optional[Union[str, bool]] = None) -> dict[str, Any]:
        return await self._c.request("POST", "/api/v1/bots", json_body=payload, idempotency_key=idempotency_key)

    async def update(
        self,
        bot_id: str,
        payload: dict[str, Any],
        *,
        idempotency_key: Optional[Union[str, bool]] = None,
    ) -> dict[str, Any]:
        return await self._c.request(
            "PATCH", f"/api/v1/bots/{_enc(bot_id)}", json_body=payload, idempotency_key=idempotency_key
        )

    async def delete(self, bot_id: str) -> dict[str, Any]:
        return await self._c.request("DELETE", f"/api/bots/{_enc(bot_id)}")


class _AsyncKnowledgeResource:
    def __init__(self, client: "AsyncChattyClient") -> None:
        self._c = client

    async def upload_text(
        self,
        name: str,
        content: str,
        *,
        bot_id: Optional[str] = None,
        idempotency_key: Optional[Union[str, bool]] = None,
    ) -> dict[str, Any]:
        if bot_id:
            return await self._c.request(
                "POST",
                f"/api/v1/bots/{_enc(bot_id)}/knowledge",
                json_body={"name": name, "content": content},
                idempotency_key=idempotency_key,
            )
        return await self._c.request(
            "POST",
            "/api/v1/knowledge",
            json_body={"type": "text", "name": name, "content": content},
            idempotency_key=idempotency_key,
        )

    async def crawl_url(self, url: str, *, name: Optional[str] = None) -> dict[str, Any]:
        return await self._c.request(
            "POST",
            "/api/v1/knowledge",
            json_body={"type": "url", "name": name or url, "url": url},
        )

    async def list(self) -> dict[str, Any]:
        return await self._c.request("GET", "/api/v1/knowledge")

    async def delete(self, source_id: str) -> dict[str, Any]:
        return await self._c.request("DELETE", f"/api/v1/knowledge/{_enc(source_id)}")


class _AsyncLeadsResource:
    def __init__(self, client: "AsyncChattyClient") -> None:
        self._c = client

    async def list(self, *, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        qs = urlencode({"limit": limit, "offset": offset})
        return await self._c.request("GET", f"/api/v1/leads?{qs}")

    async def export(self, *, bot_id: Optional[str] = None, limit: int = 200, offset: int = 0) -> Any:
        if bot_id:
            return await self._c.request("GET", f"/api/bots/{_enc(bot_id)}/leads")
        return await self.list(limit=limit, offset=offset)


class _AsyncWebhooksResource:
    def __init__(self, client: "AsyncChattyClient") -> None:
        self._c = client

    async def list(self) -> dict[str, Any]:
        return await self._c.request("GET", "/api/v1/webhooks")

    async def create(self, url: str, events: list[str]) -> dict[str, Any]:
        return await self._c.request("POST", "/api/v1/webhooks", json_body={"url": url, "events": events})

    async def delete(self, webhook_id: str) -> dict[str, Any]:
        return await self._c.request("DELETE", f"/api/v1/webhooks/{_enc(webhook_id)}")


class _AsyncGdprResource:
    def __init__(self, client: "AsyncChattyClient") -> None:
        self._c = client

    async def export_contact(self, bot_id: str) -> dict[str, Any]:
        return await self._c.request("GET", f"/api/admin/inbox/contacts/export?bot_id={_enc(bot_id)}")

    async def erase_contact(self, bot_id: str, contact_id: str) -> dict[str, Any]:
        return await self._c.request(
            "DELETE",
            f"/api/admin/inbox/contacts/{_enc(contact_id)}?bot_id={_enc(bot_id)}",
        )


class _AsyncOrgsResource:
    def __init__(self, client: "AsyncChattyClient") -> None:
        self._c = client

    async def list(self) -> dict[str, Any]:
        return await self._c.request("GET", "/api/v1/orgs")

    async def get(self, org_id: str) -> dict[str, Any]:
        return await self._c.request("GET", f"/api/v1/orgs/{_enc(org_id)}")

    async def create(
        self,
        name: str,
        slug: str,
        *,
        plan: str = "enterprise",
        settings: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        return await self._c.request(
            "POST",
            "/api/v1/orgs",
            json_body={"name": name, "slug": slug, "plan": plan, "settings": settings or {}},
        )

    async def verify_audit_chain(self, org_id: str, *, limit: Optional[int] = None) -> dict[str, Any]:
        suffix = f"?limit={int(limit)}" if limit is not None else ""
        return await self._c.request("GET", f"/api/v1/orgs/{_enc(org_id)}/audit/verify{suffix}")


class _AsyncPluginsResource:
    def __init__(self, client: "AsyncChattyClient") -> None:
        self._c = client

    async def validate_manifest(self, manifest: dict[str, Any]) -> dict[str, Any]:
        return await self._c.request("POST", "/api/v1/plugins/validate-manifest", json_body=manifest)

    async def list(self, bot_id: str) -> dict[str, Any]:
        return await self._c.request("GET", f"/api/v1/bots/{_enc(bot_id)}/plugins")

    async def install(
        self,
        bot_id: str,
        manifest: dict[str, Any],
        *,
        config: Optional[dict[str, Any]] = None,
        enabled: bool = True,
    ) -> dict[str, Any]:
        return await self._c.request(
            "POST",
            f"/api/v1/bots/{_enc(bot_id)}/plugins",
            json_body={"manifest": manifest, "config": config or {}, "enabled": enabled},
        )

    async def uninstall(self, bot_id: str, plugin_id: str) -> dict[str, Any]:
        return await self._c.request("DELETE", f"/api/v1/bots/{_enc(bot_id)}/plugins/{_enc(plugin_id)}")

    async def list_mcp_servers(self, bot_id: str) -> dict[str, Any]:
        return await self._c.request("GET", f"/api/v1/bots/{_enc(bot_id)}/mcp-servers")

    async def add_mcp_server(self, bot_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._c.request("POST", f"/api/v1/bots/{_enc(bot_id)}/mcp-servers", json_body=payload)

    async def delete_mcp_server(self, bot_id: str, server_id: str) -> dict[str, Any]:
        return await self._c.request("DELETE", f"/api/v1/bots/{_enc(bot_id)}/mcp-servers/{_enc(server_id)}")


class AsyncChattyClient:
    """Asynchronous Chatty Enterprise REST SDK client (uses `httpx.AsyncClient` if supplied, or stdlib threadpool)."""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        retry_base_seconds: float = DEFAULT_RETRY_BASE_SECONDS,
        async_transport: Optional[Callable[..., Any]] = None,
        httpx_client: Any = None,
    ) -> None:
        if not api_key or not api_key.strip():
            raise ValueError("AsyncChattyClient requires a non-empty api_key")
        self.api_key = api_key.strip()
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.timeout = max(0.1, float(timeout))
        self.max_retries = max(0, int(max_retries))
        self.retry_base_seconds = max(0.005, float(retry_base_seconds))
        self._async_transport = async_transport
        self._httpx_client = httpx_client

        self.bots = _AsyncBotsResource(self)
        self.knowledge = _AsyncKnowledgeResource(self)
        self.leads = _AsyncLeadsResource(self)
        self.webhooks = _AsyncWebhooksResource(self)
        self.gdpr = _AsyncGdprResource(self)
        self.orgs = _AsyncOrgsResource(self)
        self.plugins = _AsyncPluginsResource(self)

    async def __aenter__(self) -> "AsyncChattyClient":
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._httpx_client is not None and hasattr(self._httpx_client, "aclose"):
            await self._httpx_client.aclose()

    async def chat(
        self,
        text: str,
        *,
        session_id: Optional[str] = None,
        visitor_timezone: Optional[str] = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"text": text}
        if session_id:
            body["session_id"] = session_id
        if visitor_timezone:
            body["visitor_timezone"] = visitor_timezone
        return await self.request("POST", "/api/v1/chat", json_body=body)

    async def _send_once(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: Optional[bytes],
        timeout: float,
    ) -> _RawResponse:
        if self._async_transport is not None:
            return await self._async_transport(method, url, headers, body, timeout)
        if self._httpx_client is not None:
            r = await self._httpx_client.request(method, url, headers=headers, content=body, timeout=timeout)
            return _RawResponse(
                status_code=r.status_code,
                headers={k.lower(): v for k, v in r.headers.items()},
                text=r.text,
            )
        return await asyncio.to_thread(_urllib_transport, method, url, headers, body, timeout)

    async def request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        idempotency_key: Optional[Union[str, bool]] = None,
        headers: Optional[Mapping[str, str]] = None,
        timeout: Optional[float] = None,
    ) -> Any:
        upper = method.upper()
        url = f"{self.base_url}{path if path.startswith('/') else '/' + path}"
        eff_timeout = max(0.1, float(timeout)) if timeout is not None else self.timeout

        req_headers: dict[str, str] = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            "User-Agent": f"chatty-python/{SDK_VERSION}",
        }
        if headers:
            req_headers.update(headers)

        body_bytes: Optional[bytes] = None
        if json_body is not None:
            req_headers["Content-Type"] = "application/json"
            body_bytes = json.dumps(json_body).encode("utf-8")

        if upper in _MUTATING_METHODS and idempotency_key is not False:
            if isinstance(idempotency_key, str) and idempotency_key.strip():
                req_headers["Idempotency-Key"] = idempotency_key.strip()
            else:
                req_headers["Idempotency-Key"] = str(uuid.uuid4())

        last_exc: Optional[BaseException] = None
        for attempt in range(self.max_retries + 1):
            try:
                resp = await self._send_once(upper, url, req_headers, body_bytes, eff_timeout)
                retryable = resp.status_code == 429 or (500 <= resp.status_code <= 599)
                if retryable and attempt < self.max_retries:
                    retry_after = _parse_retry_after(resp.headers)
                    delay = retry_after if retry_after is not None else (
                        self.retry_base_seconds * (2 ** attempt) + random.uniform(0, 0.05)
                    )
                    await asyncio.sleep(delay)
                    continue
                return _decode_response(upper, path, resp)
            except ChattyAPIError:
                raise
            except (URLError, TimeoutError, OSError) as exc:
                last_exc = exc
                if attempt >= self.max_retries:
                    raise
                await asyncio.sleep(self.retry_base_seconds * (2 ** attempt) + random.uniform(0, 0.05))

        if last_exc:
            raise last_exc
        raise RuntimeError("Async request loop terminated unexpectedly")
