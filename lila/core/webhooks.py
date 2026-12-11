"""Incoming webhook verification and outgoing signed webhook delivery.

    from lila.core.webhooks import Webhook

    # Verify incoming webhook (Lila native, Stripe, GitHub or raw sha256)
    @router.post("/webhooks/stripe")
    async def stripe_hook(request: Request):
        if not await Webhook.verify_async(request, secret=STRIPE_SECRET, provider="stripe"):
            return JSONResponse({"success": False, "message": "Invalid signature"}, status_code=401)
        ...

    # Send outgoing signed webhook with retries
    await Webhook.send_async("https://partner.example/hook", {"event": "order.paid"}, secret=SECRET)

    # Queue delivery via Lila's SQLite task queue (no Redis needed)
    await Webhook.enqueue("https://partner.example/hook", {"event": "order.paid"}, secret=SECRET)
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
import urllib.error
import urllib.request
from typing import Any, Dict, Optional, Tuple, Union

from lila.core.logger import Logger


def _to_bytes(payload: Union[bytes, str, dict, list]) -> bytes:
    if isinstance(payload, bytes):
        return payload
    if isinstance(payload, str):
        return payload.encode("utf-8")
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")


def _parse_kv_header(value: str) -> Dict[str, list[str]]:
    parsed: Dict[str, list[str]] = {}
    for part in str(value or "").split(","):
        k, sep, v = part.strip().partition("=")
        if sep and k:
            parsed.setdefault(k.strip(), []).append(v.strip())
    return parsed


class Webhook:
    """Sign, verify and deliver HMAC-SHA256 webhooks safely."""

    @staticmethod
    def sign(
        payload: Union[bytes, str, dict, list],
        secret: str,
        *,
        timestamp: Optional[int] = None,
    ) -> Tuple[str, str]:
        """Returns ``(signature_header, timestamp_str)`` in ``t=<ts>,v1=<hex>`` format."""
        body = _to_bytes(payload)
        ts = str(int(time.time() if timestamp is None else timestamp))
        signed_payload = f"{ts}.".encode("utf-8") + body
        digest = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
        return f"t={ts},v1={digest}", ts

    @staticmethod
    def verify_payload(
        body: bytes,
        signature: str,
        secret: str,
        *,
        provider: Optional[str] = None,
        tolerance: int = 300,
        now: Optional[float] = None,
    ) -> bool:
        """Constant-time HMAC-SHA256 verification with optional replay-window check."""
        if not signature or not secret:
            return False
        raw_sig = str(signature).strip()
        prov = (provider or "").strip().lower()
        current = time.time() if now is None else now

        # GitHub style: "sha256=<hex>"
        if prov == "github" or (not prov and raw_sig.lower().startswith("sha256=")):
            given = raw_sig[7:].strip() if raw_sig.lower().startswith("sha256=") else raw_sig
            expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
            return hmac.compare_digest(given.lower(), expected.lower())

        # Lila native & Stripe style: "t=<unix_ts>,v1=<hex>"
        if prov in ("lila", "stripe") or ("t=" in raw_sig and "v1=" in raw_sig):
            kv = _parse_kv_header(raw_sig)
            ts_list = kv.get("t") or []
            sigs = kv.get("v1") or []
            if not ts_list or not sigs:
                return False
            try:
                ts_int = int(ts_list[0])
            except ValueError:
                return False
            if tolerance > 0 and abs(current - ts_int) > tolerance:
                return False
            signed_payload = f"{ts_int}.".encode("utf-8") + body
            expected = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
            return any(hmac.compare_digest(s.lower(), expected.lower()) for s in sigs)

        # Fallback raw hex HMAC-SHA256
        expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(raw_sig.lower(), expected.lower())

    @classmethod
    async def verify_async(
        cls,
        request: Any,
        secret: str,
        *,
        header: Optional[str] = None,
        provider: Optional[str] = None,
        tolerance: int = 300,
    ) -> bool:
        """Verifies an incoming Starlette/Lila ``Request`` webhook signature."""
        prov = (provider or "").strip().lower()
        hdr_name = header
        if not hdr_name:
            if prov == "stripe":
                hdr_name = "stripe-signature"
            elif prov == "github":
                hdr_name = "x-hub-signature-256"
            else:
                hdr_name = "x-lila-signature"
        sig = request.headers.get(hdr_name, "")
        if not sig:
            return False
        body = await request.body()
        return cls.verify_payload(body, sig, secret, provider=prov or None, tolerance=tolerance)

    verify = verify_async

    @classmethod
    async def send_async(
        cls,
        url: str,
        payload: Union[bytes, str, dict, list],
        secret: Optional[str] = None,
        *,
        headers: Optional[Dict[str, str]] = None,
        timeout: float = 10.0,
        retries: int = 3,
        backoff: float = 1.0,
    ) -> Dict[str, Any]:
        """Delivers a JSON webhook with optional HMAC signing and exponential retry."""
        body = _to_bytes(payload)
        req_headers = {
            "Content-Type": "application/json",
            "User-Agent": "Lila-Webhook/2",
        }
        if headers:
            req_headers.update(headers)
        if secret:
            sig, ts = cls.sign(body, secret)
            req_headers["X-Lila-Signature"] = sig
            req_headers["X-Lila-Timestamp"] = ts

        attempts = max(1, int(retries))
        last_error = ""
        last_status = 0

        for attempt in range(attempts):
            try:
                status, resp_text = await cls._post_once(url, body, req_headers, float(timeout))
                last_status = status
                if 200 <= status < 300:
                    return {"ok": True, "status": status, "attempts": attempt + 1, "body": resp_text[:1000]}
                last_error = f"HTTP {status}: {resp_text[:300]}"
                if status < 500 and status != 429:
                    break
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"
            if attempt + 1 < attempts:
                await asyncio.sleep(backoff * (2 ** attempt))

        Logger.warning(f"[Lila Webhook] Delivery failed for {url} after {attempts} attempt(s): {last_error}")
        return {"ok": False, "status": last_status, "attempts": attempts, "error": last_error}

    @staticmethod
    async def _post_once(url: str, body: bytes, headers: Dict[str, str], timeout: float) -> Tuple[int, str]:
        try:
            import httpx  # type: ignore

            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.post(url, content=body, headers=headers)
                return resp.status_code, resp.text
        except ImportError:
            def _urllib_post() -> Tuple[int, str]:
                req = urllib.request.Request(url, data=body, headers=headers, method="POST")
                try:
                    with urllib.request.urlopen(req, timeout=timeout) as resp:
                        return int(resp.status), resp.read().decode("utf-8", errors="replace")
                except urllib.error.HTTPError as err:
                    return int(err.code), err.read().decode("utf-8", errors="replace")

            return await asyncio.to_thread(_urllib_post)

    @classmethod
    async def enqueue(
        cls,
        url: str,
        payload: Union[dict, list, str],
        secret: Optional[str] = None,
        *,
        headers: Optional[Dict[str, str]] = None,
        timeout: float = 10.0,
        retries: int = 3,
    ) -> int:
        """Queues webhook delivery through ``lila.core.tasks`` (SQLite-backed)."""
        from lila.core.tasks import enqueue as enqueue_task

        return await enqueue_task(
            "lila.core.webhooks:_deliver_queued_webhook",
            kwargs={
                "url": url,
                "payload": payload,
                "secret": secret,
                "headers": headers,
                "timeout": timeout,
            },
            retries=retries,
            timeout=int(max(15, timeout + 10)),
        )


async def _deliver_queued_webhook(
    url: str,
    payload: Any,
    secret: Optional[str] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 10.0,
) -> None:
    result = await Webhook.send_async(url, payload, secret=secret, headers=headers, timeout=timeout, retries=1)
    if not result.get("ok"):
        raise RuntimeError(result.get("error") or f"Webhook failed with status {result.get('status')}")
