"""Lila Framework v2.0.0 Unified AI Helper Engine.
Zero heavy SDK dependencies (native async urllib/httpx).
Supports OpenAI, DeepSeek, and Google Gemini with:
- Configurable Rate Limiting
- Cache Hit prompt deduplication
- Reversible Sensitive Data (PII) Masking & Restoration ([email_01])
"""

import asyncio
import hashlib
import json
import re
import time
import urllib.error
import urllib.request
import urllib.parse
from typing import Optional, Dict, Any, List, Union, AsyncIterator

from lila.core.config import ENV_CONFIG
from lila.core.cache import Cache
from lila.core.responses import orjson_dumps, JSONResponse
from lila.core.logger import Logger
from lila.core.security import get_client_ip


class IARateLimitExceeded(Exception):
    def __init__(self, message: str = "AI rate limit exceeded", retry_after: int = 60):
        super().__init__(message)
        self.message = message
        self.retry_after = retry_after


def _key_matches_sensitive(key_lower: str, norm_keys: List[str]) -> bool:
    """Match sensitive field names safely on exact name or underscore/hyphen token boundaries."""
    tokens = set(re.split(r"[^a-z0-9]+", key_lower))
    tokens.discard("")
    for target in norm_keys:
        if not target:
            continue
        if key_lower == target:
            return True
        if target in tokens:
            return True
        if len(target) >= 4 and (key_lower.startswith(f"{target}_") or key_lower.endswith(f"_{target}")):
            return True
    return False


class SensitiveMasker:
    """Masks sensitive fields before sending to AI and restores them in the response."""

    @classmethod
    def mask(
        cls,
        text: str,
        data: Optional[Union[dict, list]] = None,
        sensitive_keys: Optional[List[str]] = None,
        vault: Optional[Dict[str, str]] = None,
        counts: Optional[Dict[str, int]] = None,
    ) -> tuple[str, Optional[Union[dict, list]], Dict[str, str]]:
        if not sensitive_keys:
            return text, data, dict(vault or {})

        norm_keys = [k.lower().strip() for k in sensitive_keys if str(k).strip()]
        vault_map: Dict[str, str] = dict(vault or {})
        count_map: Dict[str, int] = dict(counts or {})
        reverse_vault: Dict[str, str] = {orig: ph for ph, orig in vault_map.items()}

        def _get_placeholder(k_name: str, original_val: str) -> str:
            existing = reverse_vault.get(original_val)
            if existing is not None:
                return existing
            clean_k = re.sub(r"[^a-zA-Z0-9_]", "", k_name.lower()) or "field"
            count_map[clean_k] = count_map.get(clean_k, 0) + 1
            while True:
                idx = count_map[clean_k]
                ph = f"[{clean_k}_{idx:02d}]"
                if ph not in vault_map:
                    vault_map[ph] = original_val
                    reverse_vault[original_val] = ph
                    return ph
                count_map[clean_k] = idx + 1

        # 1. Collect from data
        def _scan(obj: Any):
            if isinstance(obj, dict):
                for k, v in obj.items():
                    k_lower = str(k).lower().strip()
                    if isinstance(v, (dict, list)):
                        _scan(v)
                    elif v is not None and _key_matches_sensitive(k_lower, norm_keys):
                        val_str = str(v).strip()
                        if val_str:
                            _get_placeholder(k_lower, val_str)
            elif isinstance(obj, list):
                for item in obj:
                    _scan(item)

        if data:
            _scan(data)

        # 2. Scan text for known patterns if sensitive_keys contains generic types
        if "email" in norm_keys:
            for em in re.findall(r"[\w\.-]+@[\w\.-]+\.\w+", text):
                _get_placeholder("email", em)

        if {"phone", "telefono", "mobile", "whatsapp"}.intersection(norm_keys):
            for ph_num in re.findall(r"\+?[0-9]{2,4}[-.\s]?[0-9]{3,4}[-.\s]?[0-9]{3,4}", text):
                clean_num = ph_num.strip()
                if len(clean_num) >= 8:
                    _get_placeholder("phone", clean_num)

        id_keys = {"dni", "ssn", "id_number", "document", "passport", "cedula"}
        if id_keys.intersection(norm_keys):
            for id_num in re.findall(r"(?<![\w-])\d{6,12}(?![\w-])", text):
                _get_placeholder("id", id_num)

        if counts is not None:
            counts.clear()
            counts.update(count_map)

        if not vault_map:
            return text, data, {}

        # Sort longest original values first so substrings don't partially clobber longer secrets.
        ordered_items = sorted(vault_map.items(), key=lambda kv: len(kv[1]), reverse=True)

        # 3. Replace in prompt text
        anonymized_text = text
        for placeholder, original in ordered_items:
            anonymized_text = anonymized_text.replace(original, placeholder)

        # 4. Replace in data
        def _replace_in_data(obj: Any) -> Any:
            if isinstance(obj, str):
                s = obj
                for placeholder, original in ordered_items:
                    s = s.replace(original, placeholder)
                return s
            if isinstance(obj, dict):
                return {k: _replace_in_data(v) for k, v in obj.items()}
            if isinstance(obj, list):
                return [_replace_in_data(i) for i in obj]
            return obj

        anonymized_data = _replace_in_data(data) if data is not None else None
        return anonymized_text, anonymized_data, vault_map

    @classmethod
    def restore(cls, text: str, vault: Dict[str, str]) -> str:
        """Restores placeholders in AI response back to original sensitive values."""
        if not vault or not text:
            return text
        restored = text
        for placeholder, original in vault.items():
            # Allow minor AI variations like [ email_01 ] or [email_01]
            token = placeholder.strip("[]")
            pattern = re.compile(rf"\[\s*{re.escape(token)}\s*\]", re.IGNORECASE)
            # Use lambda to avoid regex backreference expansion (e.g. \1 in passwords/paths).
            restored = pattern.sub(lambda _m, val=original: val, restored)
        return restored


class IA:
    """Unified AI client for OpenAI, DeepSeek, and Gemini with PII masking, cache, retries & streaming."""

    PROVIDER_CONFIGS = {
        "openai": {
            "env_key": "OPENAI_API_KEY",
            "url": "https://api.openai.com/v1/chat/completions",
            "default_model": "gpt-4o-mini",
        },
        "deepseek": {
            "env_key": "DEEPSEEK_API_KEY",
            "url": "https://api.deepseek.com/chat/completions",
            "default_model": "deepseek-chat",
        },
        "gemini": {
            "env_key": "GEMINI_API_KEY",
            "url": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
            "default_model": "gemini-2.5-flash",
        },
    }

    _RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})

    def __init__(
        self,
        provider: str = "gemini",
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        rate_limit: int = 20,
        rate_window: int = 60,
        cache_ttl: int = 3600,
        base_url: Optional[str] = None,
        max_retries: int = 2,
        timeout: float = 30.0,
    ):
        self.provider = provider.lower().strip()
        conf = self.PROVIDER_CONFIGS.get(self.provider, self.PROVIDER_CONFIGS["openai"])
        self.api_key = api_key or str(ENV_CONFIG.get(conf["env_key"], "")).strip()

        env_model_key = f"{self.provider.upper()}_MODEL"
        self.model = model or str(ENV_CONFIG.get(env_model_key, conf["default_model"])).strip()
        self.endpoint = base_url or conf["url"]
        self.rate_limit = rate_limit
        self.rate_window = rate_window
        self.cache_ttl = cache_ttl
        self.max_retries = max(0, int(max_retries))
        self.timeout = max(1.0, float(timeout))

    async def _check_rate_limit(self, identifier: str) -> None:
        """Enforces rate limit per IP or user identifier."""
        if self.rate_limit <= 0:
            return
        cache_key = f"ia:rl:{self.provider}:{identifier}"
        current = await Cache.incr_async(cache_key, ttl=self.rate_window)
        if current > self.rate_limit:
            raise IARateLimitExceeded(
                f"Rate limit exceeded for provider '{self.provider}'. Maximum {self.rate_limit} requests per {self.rate_window}s.",
                retry_after=self.rate_window,
            )

    def _resolve_identifier(self, request: Optional[Any], rate_limit_key: Optional[str]) -> str:
        if rate_limit_key:
            return rate_limit_key
        if request is not None:
            return get_client_ip(request)
        return "global"

    def _build_headers(self) -> Dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
            "User-Agent": "Lila-Framework",
        }
        if "generativelanguage.googleapis.com" in self.endpoint and "openai" not in self.endpoint:
            headers["x-goog-api-key"] = self.api_key
            headers.pop("Authorization", None)
        return headers

    def _build_payload(
        self,
        messages: List[Dict[str, str]],
        temperature: float = 0.7,
        response_format: Optional[Union[str, Dict[str, Any]]] = None,
        stream: bool = False,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
        }
        if stream:
            payload["stream"] = True
        elif self.provider == "deepseek":
            payload["stream"] = False
        if response_format:
            if response_format == "json":
                payload["response_format"] = {"type": "json_object"}
            elif isinstance(response_format, dict):
                payload["response_format"] = response_format
        return payload

    async def ask(
        self,
        prompt: str,
        data: Optional[Union[dict, list]] = None,
        sensitive_keys: Optional[List[str]] = None,
        request: Optional[Any] = None,
        system_prompt: Optional[str] = None,
        temperature: float = 0.7,
        rate_limit_key: Optional[str] = None,
        response_format: Optional[Union[str, Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Sends a single prompt with optional structured data, JSON mode and sensitive data masking."""
        identifier = self._resolve_identifier(request, rate_limit_key)
        try:
            await self._check_rate_limit(identifier)
        except IARateLimitExceeded as e:
            return {
                "success": False,
                "error": "rate_limit_exceeded",
                "message": e.message,
                "retry_after": e.retry_after,
            }

        anon_prompt, anon_data, vault = SensitiveMasker.mask(
            prompt, data=data, sensitive_keys=sensitive_keys
        )

        full_user_content = anon_prompt
        if anon_data:
            try:
                full_user_content += "\n\nContext Data:\n" + orjson_dumps(anon_data).decode("utf-8")
            except Exception:
                full_user_content += "\n\nContext Data:\n" + json.dumps(anon_data, ensure_ascii=False, default=str)

        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": full_user_content})

        fmt_key = json.dumps(response_format, sort_keys=True) if response_format else ""
        cache_hit_hash = hashlib.sha256(
            f"{self.provider}:{self.model}:{system_prompt}:{full_user_content}:{temperature}:{fmt_key}".encode("utf-8")
        ).hexdigest()
        cache_key = f"ia:cache:{cache_hit_hash}"

        cached_response = None
        if self.cache_ttl > 0:
            cached_response = await Cache.get_async(cache_key)

        if cached_response is not None:
            restored_text = SensitiveMasker.restore(cached_response, vault)
            result: Dict[str, Any] = {
                "success": True,
                "text": restored_text,
                "cached": True,
                "provider": self.provider,
                "model": self.model,
            }
            if response_format == "json" or (isinstance(response_format, dict) and response_format.get("type") in ("json_object", "json_schema")):
                try:
                    result["json"] = json.loads(restored_text)
                except Exception:
                    pass
            return result

        try:
            raw_ai_text, usage = await self._call_api_with_meta(
                messages, temperature=temperature, response_format=response_format
            )
        except Exception as err:
            Logger.error(f"AI API error with {self.provider}: {err}", exception=err)
            return {
                "success": False,
                "error": "api_error",
                "message": "AI provider request failed. Check server logs and credentials.",
                "provider": self.provider,
                "model": self.model,
            }

        if self.cache_ttl > 0 and raw_ai_text:
            await Cache.set_async(cache_key, raw_ai_text, ttl=self.cache_ttl)

        final_text = SensitiveMasker.restore(raw_ai_text, vault)
        result = {
            "success": True,
            "text": final_text,
            "cached": False,
            "provider": self.provider,
            "model": self.model,
        }
        if usage:
            result["usage"] = usage
        if response_format == "json" or (isinstance(response_format, dict) and response_format.get("type") in ("json_object", "json_schema")):
            try:
                result["json"] = json.loads(final_text)
            except Exception:
                pass
        return result

    async def chat(
        self,
        messages: List[Dict[str, str]],
        sensitive_keys: Optional[List[str]] = None,
        request: Optional[Any] = None,
        temperature: float = 0.7,
        rate_limit_key: Optional[str] = None,
        response_format: Optional[Union[str, Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Multi-turn chat with consistent cross-turn PII masking, usage tracking and rate limits."""
        identifier = self._resolve_identifier(request, rate_limit_key)
        try:
            await self._check_rate_limit(identifier)
        except IARateLimitExceeded as e:
            return {
                "success": False,
                "error": "rate_limit_exceeded",
                "message": e.message,
                "retry_after": e.retry_after,
            }

        vault: Dict[str, str] = {}
        counts: Dict[str, int] = {}
        masked_messages = []
        for msg in messages:
            if msg.get("role") == "user" and sensitive_keys:
                txt, _, vault = SensitiveMasker.mask(
                    msg.get("content", ""),
                    sensitive_keys=sensitive_keys,
                    vault=vault,
                    counts=counts,
                )
                masked_messages.append({"role": "user", "content": txt})
            else:
                masked_messages.append(msg)

        try:
            raw_text, usage = await self._call_api_with_meta(
                masked_messages, temperature=temperature, response_format=response_format
            )
            final_text = SensitiveMasker.restore(raw_text, vault)
            res: Dict[str, Any] = {
                "success": True,
                "text": final_text,
                "provider": self.provider,
                "model": self.model,
            }
            if usage:
                res["usage"] = usage
            return res
        except Exception as e:
            Logger.error(f"AI chat error with {self.provider}: {e}", exception=e)
            return {
                "success": False,
                "error": "api_error",
                "message": "AI provider request failed. Check server logs and credentials.",
                "provider": self.provider,
                "model": self.model,
            }

    async def stream(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        messages: Optional[List[Dict[str, str]]] = None,
        sensitive_keys: Optional[List[str]] = None,
        request: Optional[Any] = None,
        temperature: float = 0.7,
        rate_limit_key: Optional[str] = None,
    ) -> AsyncIterator[str]:
        """Streams response tokens asynchronously (compatible with ``EventStream`` / SSE)."""
        identifier = self._resolve_identifier(request, rate_limit_key)
        await self._check_rate_limit(identifier)
        if not self.api_key:
            raise ValueError(
                f"Missing API key for AI provider '{self.provider}'. "
                f"Set {self.provider.upper()}_API_KEY in .env"
            )

        vault: Dict[str, str] = {}
        counts: Dict[str, int] = {}
        req_messages: List[Dict[str, str]] = []
        if messages is not None:
            for msg in messages:
                if msg.get("role") == "user" and sensitive_keys:
                    txt, _, vault = SensitiveMasker.mask(
                        msg.get("content", ""), sensitive_keys=sensitive_keys, vault=vault, counts=counts
                    )
                    req_messages.append({"role": "user", "content": txt})
                else:
                    req_messages.append(msg)
        else:
            if system_prompt:
                req_messages.append({"role": "system", "content": system_prompt})
            anon_prompt, _, vault = SensitiveMasker.mask(
                prompt, sensitive_keys=sensitive_keys, vault=vault, counts=counts
            )
            req_messages.append({"role": "user", "content": anon_prompt})

        payload = self._build_payload(req_messages, temperature=temperature, stream=True)
        headers = self._build_headers()
        queue: asyncio.Queue[Optional[Union[str, Exception]]] = asyncio.Queue()
        loop = asyncio.get_running_loop()

        def _reader() -> None:
            try:
                body_bytes = json.dumps(payload).encode("utf-8")
                req = urllib.request.Request(self.endpoint, data=body_bytes, headers=headers)
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    for raw_line in resp:
                        line = raw_line.decode("utf-8", errors="replace").strip()
                        if not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if not data_str or data_str == "[DONE]":
                            break
                        try:
                            chunk = json.loads(data_str)
                        except Exception:
                            continue
                        choices = chunk.get("choices") or []
                        if choices:
                            delta = choices[0].get("delta") or {}
                            text_piece = delta.get("content") or ""
                            if text_piece:
                                loop.call_soon_threadsafe(queue.put_nowait, text_piece)
            except Exception as exc:
                loop.call_soon_threadsafe(queue.put_nowait, exc)
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, None)

        reader_task = asyncio.create_task(asyncio.to_thread(_reader))
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                if isinstance(item, Exception):
                    raise item
                yield SensitiveMasker.restore(item, vault) if vault else item
        finally:
            await reader_task

    async def _call_api(
        self,
        messages: List[Dict[str, str]],
        temperature: float = 0.7,
        response_format: Optional[Union[str, Dict[str, Any]]] = None,
    ) -> str:
        text, _usage = await self._call_api_with_meta(
            messages, temperature=temperature, response_format=response_format
        )
        return text

    async def _call_api_with_meta(
        self,
        messages: List[Dict[str, str]],
        temperature: float = 0.7,
        response_format: Optional[Union[str, Dict[str, Any]]] = None,
    ) -> tuple[str, Optional[Dict[str, Any]]]:
        """Executes API request with retry backoff in a background thread."""
        if not self.api_key:
            raise ValueError(
                f"Missing API key for AI provider '{self.provider}'. "
                f"Set {self.provider.upper()}_API_KEY in .env"
            )

        payload = self._build_payload(messages, temperature=temperature, response_format=response_format)
        headers = self._build_headers()
        req_url = self.endpoint

        def _sync_request() -> tuple[str, Optional[Dict[str, Any]]]:
            body_bytes = json.dumps(payload).encode("utf-8")
            last_err: Optional[Exception] = None
            for attempt in range(self.max_retries + 1):
                req = urllib.request.Request(req_url, data=body_bytes, headers=headers)
                try:
                    with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                    usage = data.get("usage") if isinstance(data, dict) else None
                    if "choices" in data and len(data["choices"]) > 0:
                        choice = data["choices"][0]
                        if "message" in choice and "content" in choice["message"]:
                            return choice["message"]["content"], usage
                        if "text" in choice:
                            return choice["text"], usage
                    if "candidates" in data and len(data["candidates"]) > 0:
                        candidate = data["candidates"][0]
                        content = candidate.get("content", {})
                        parts = content.get("parts", [])
                        if parts and "text" in parts[0]:
                            return parts[0]["text"], usage
                    return json.dumps(data), usage
                except urllib.error.HTTPError as exc:
                    last_err = exc
                    if exc.code in self._RETRYABLE_STATUSES and attempt < self.max_retries:
                        time.sleep(min(4.0, 0.5 * (2 ** attempt)))
                        continue
                    raise
                except (urllib.error.URLError, TimeoutError) as exc:
                    last_err = exc
                    if attempt < self.max_retries:
                        time.sleep(min(4.0, 0.5 * (2 ** attempt)))
                        continue
                    raise
            if last_err:
                raise last_err
            return "", None

        return await asyncio.to_thread(_sync_request)

    @staticmethod
    def as_response(result: Dict[str, Any]) -> JSONResponse:
        """Returns JSONResponse with appropriate status code (429 for rate limit)."""
        status_code = 200
        if not result.get("success", False):
            if result.get("error") == "rate_limit_exceeded":
                status_code = 429
            else:
                status_code = 500
        return JSONResponse(result, status_code=status_code)


