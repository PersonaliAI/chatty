"""HTTP Client adapter for WAHA (WhatsApp HTTP API - NOWEB engine)."""

from __future__ import annotations

import base64
import logging
import os
from typing import Any, Optional
from urllib.parse import quote, urlparse
import httpx

from app.core import ssrf
from app.core.crypto import decrypt_secret
from app.core.ssrf import UnsafeURLError
from app.services.waha.models import WahaSessionState, WahaSessionStatusResponse

logger = logging.getLogger("chatty.waha.client")

_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def allow_local_waha() -> bool:
    """Return True only when an operator explicitly enables local WAHA development."""
    return os.environ.get("ALLOW_LOCAL_WAHA", "").strip().lower() in ("1", "true", "yes")


def is_local_waha_url(url: str) -> bool:
    parsed = urlparse((url or "").strip())
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    return host in _LOCAL_HOSTS


async def validate_waha_endpoint(endpoint: str) -> str:
    """Validate a WAHA endpoint URL against SSRF rules.

    Blocks loopback/localhost, RFC 1918, CGNAT, and link-local/metadata IPs by
    default. Only permits ``localhost`` / ``127.0.0.1`` / ``::1`` when
    ``ALLOW_LOCAL_WAHA=true`` is explicitly set in the environment.
    """
    cleaned = (endpoint or "").strip().rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise UnsafeURLError("WAHA endpoint must be a valid http(s) URL")
    if allow_local_waha() and is_local_waha_url(cleaned):
        return cleaned
    await ssrf.assert_safe_url_async(cleaned)
    return cleaned


class WahaClient:
    """Async HTTP Client for WAHA API operations with DNS-pinned SSRF protection."""

    def __init__(self, endpoint: str, api_key: Optional[str] = None, timeout: float = 15.0):
        self.endpoint = endpoint.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            decrypted_key = decrypt_secret(self.api_key)
            if decrypted_key:
                headers["X-Api-Key"] = decrypted_key
        return headers

    async def _request(
        self,
        client: httpx.AsyncClient,
        method: str,
        url: str,
        **kwargs: Any,
    ) -> httpx.Response:
        if allow_local_waha() and is_local_waha_url(url):
            return await client.request(method, url, follow_redirects=False, **kwargs)
        return await ssrf.request_async(client, method, url, follow_redirects=False, **kwargs)

    async def get_session_status(self, session_name: str = "default") -> WahaSessionStatusResponse:
        """Fetch live status of a WAHA session."""
        safe_session = quote(session_name, safe="")
        url = f"{self.endpoint}/api/sessions/{safe_session}"
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                res = await self._request(client, "GET", url, headers=self._headers())
                if res.status_code == 404:
                    return WahaSessionStatusResponse(
                        status=WahaSessionState.STOPPED,
                        session_name=session_name,
                    )
                res.raise_for_status()
                data = res.json()
                raw_status = str(data.get("status") or "STOPPED").upper()
                me = data.get("me") or {}
                phone = me.get("id", "").split("@")[0] if isinstance(me, dict) else None

                # Map WAHA state to our standardized enum
                status_enum = WahaSessionState.STOPPED
                if "WORKING" in raw_status or "ONLINE" in raw_status:
                    status_enum = WahaSessionState.WORKING
                elif "SCAN_QR" in raw_status or "QR" in raw_status:
                    status_enum = WahaSessionState.SCAN_QR_CODE
                elif "STARTING" in raw_status:
                    status_enum = WahaSessionState.STARTING
                elif "FAILED" in raw_status:
                    status_enum = WahaSessionState.FAILED

                qr_code = None
                if status_enum == WahaSessionState.SCAN_QR_CODE:
                    qr_code = await self.get_qr_code(session_name)

                return WahaSessionStatusResponse(
                    status=status_enum,
                    session_name=session_name,
                    phone_number=phone,
                    qr_code_data_url=qr_code,
                    details=data,
                )
        except UnsafeURLError:
            raise
        except Exception as exc:
            logger.warning("Failed to check WAHA session status at %s: %s", url, type(exc).__name__)
            return WahaSessionStatusResponse(
                status=WahaSessionState.STOPPED,
                session_name=session_name,
                details={"error": type(exc).__name__},
            )

    async def get_qr_code(self, session_name: str = "default") -> Optional[str]:
        """Fetch pairing QR code as base64 data URL."""
        safe_session = quote(session_name, safe="")
        url = f"{self.endpoint}/api/sessions/{safe_session}/auth/qr"
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                res = await self._request(client, "GET", url, headers=self._headers())
                if res.status_code == 200:
                    ct = res.headers.get("content-type", "")
                    if "image" in ct:
                        b64 = base64.b64encode(res.content).decode("ascii")
                        return f"data:{ct};base64,{b64}"
                    elif "json" in ct:
                        body = res.json()
                        raw_qr = body.get("raw") or body.get("qr")
                        if raw_qr and raw_qr.startswith("data:"):
                            return raw_qr
        except UnsafeURLError:
            raise
        except Exception as exc:
            logger.debug("WAHA QR endpoint query failed: %s", type(exc).__name__)
        return None

    async def start_session(self, session_name: str = "default") -> bool:
        """Start or restart a WAHA session (configured for NOWEB engine)."""
        url = f"{self.endpoint}/api/sessions/start"
        payload = {
            "name": session_name,
            "config": {
                "noweb": {
                    "store": {"enabled": True}
                }
            },
        }
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                res = await self._request(client, "POST", url, json=payload, headers=self._headers())
                return res.status_code in (200, 201)
        except UnsafeURLError:
            raise
        except Exception as exc:
            logger.error("Failed to start WAHA session: %s", type(exc).__name__)
            return False

    async def stop_session(self, session_name: str = "default") -> bool:
        """Stop/logout a WAHA session."""
        url = f"{self.endpoint}/api/sessions/stop"
        payload = {"name": session_name}
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                res = await self._request(client, "POST", url, json=payload, headers=self._headers())
                return res.status_code == 200
        except UnsafeURLError:
            raise
        except Exception as exc:
            logger.error("Failed to stop WAHA session: %s", type(exc).__name__)
            return False

    async def send_presence(self, session_name: str, chat_id: str, presence: str = "composing") -> bool:
        """Simulate typing ('composing') presence on WhatsApp."""
        url = f"{self.endpoint}/api/sendPresence"
        payload = {
            "session": session_name,
            "chatId": chat_id,
            "presence": presence,
        }
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                res = await self._request(client, "POST", url, json=payload, headers=self._headers())
                return res.status_code == 200
        except UnsafeURLError:
            raise
        except Exception as exc:
            logger.debug("Failed to emit WAHA presence: %s", type(exc).__name__)
            return False

    async def send_text(self, session_name: str, chat_id: str, text: str) -> dict[str, Any]:
        """Send a plain text message via WAHA."""
        url = f"{self.endpoint}/api/sendText"
        payload = {
            "session": session_name,
            "chatId": chat_id,
            "text": text,
        }
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            res = await self._request(client, "POST", url, json=payload, headers=self._headers())
            res.raise_for_status()
            return res.json()
