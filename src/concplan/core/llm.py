"""Multi-protocol LLM clients (Responses, Anthropic Messages, Chat Completions).

Uses pure Python stdlib ``urllib.request`` for the unified ``responses``,
``anthropic``, and ``chat_completions`` clients so remote Linux servers need
zero third-party SDK installs. Legacy ``DeepSeekClient`` and ``QwenClient``
(OpenAI SDK-based) remain available for backward compatibility.

All endpoints, API keys, and model IDs are resolved from environment variables
via :class:`ModelConfig` at runtime — never hardcoded in source code.
"""

from __future__ import annotations

import json
import os
import random
import socket
import ssl
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Protocol

from .env import redact_secrets, resolve_env_value
from .models import ModelConfig

RESPONSES_PROVIDERS = frozenset({"responses", "response", "openai-responses", "openai_responses"})
ANTHROPIC_PROVIDERS = frozenset({"anthropic", "anthropic-messages", "anthropic_messages", "messages", "claude"})
CHAT_COMPLETIONS_PROVIDERS = frozenset({"chat_completions", "chat-completions", "openai", "openai-chat"})
LEGACY_DEEPSEEK_PROVIDERS = frozenset({"deepseek", "deepseek-chat"})
LEGACY_QWEN_PROVIDERS = frozenset({"qwen", "dashscope", "qwen-responses"})

RequestFn = Callable[[str, dict[str, str], dict[str, Any], float], tuple[int, dict[str, str], str]]


class LlmError(RuntimeError):
    """Structured error raised when a model request fails or returns unusable output."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "unknown",
        status_code: int | None = None,
        retryable: bool = False,
        attempts: int = 1,
        wall_ms: int = 0,
        provider: str = "",
        model_id: str = "",
        extra_secrets: tuple[str, ...] = (),
    ) -> None:
        safe_msg = redact_secrets(str(message), extra_secrets=extra_secrets)
        super().__init__(safe_msg)
        self.kind = kind
        self.status_code = status_code
        self.retryable = bool(retryable)
        self.attempts = int(attempts)
        self.wall_ms = int(wall_ms)
        self.provider = provider
        self.model_id = model_id

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "message": str(self),
            "status_code": self.status_code,
            "retryable": self.retryable,
            "attempts": self.attempts,
            "wall_ms": self.wall_ms,
            "provider": self.provider,
            "model_id": self.model_id,
        }


class LlmClient(Protocol):
    def chat(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float = 0.0,
        max_tokens: int = 4096,
    ) -> tuple[str, dict[str, Any]]:
        """Return assistant text and provider usage metadata."""


def _join_endpoint(base_url: str, suffix: str, *, custom_path: str | None = None) -> str:
    """Build a target endpoint URL without duplicating ``/v1`` or the target suffix."""

    clean_base = (base_url or "").strip().rstrip("/")
    if not clean_base:
        raise LlmError("empty base_url", kind="config_error", retryable=False)

    if custom_path and custom_path.strip():
        cp = custom_path.strip()
        if cp.startswith(("http://", "https://")):
            return cp
        return f"{clean_base}/{cp.lstrip('/')}"

    clean_suffix = "/" + suffix.strip().lstrip("/")
    if clean_base.endswith(clean_suffix):
        return clean_base
    # Normalize Anthropic/Responses gateways when caller passes bare origin without `/v1`.
    if clean_suffix in {"/responses", "/messages", "/chat/completions"}:
        if clean_base.endswith("/v1"):
            return f"{clean_base}{clean_suffix}"
        # Keep custom versioned path suffixes (e.g. `/api/v3`, `/compatible-mode/v1`) intact.
        tail = clean_base.rsplit("/", 1)[-1]
        if tail.startswith("v") and tail[1:].isdigit():
            return f"{clean_base}{clean_suffix}"
        return f"{clean_base}/v1{clean_suffix}"
    return f"{clean_base}{clean_suffix}"


def _classify_http_status(status: int) -> tuple[str, bool]:
    if status in (401, 403):
        return "auth_error", False
    if status == 408:
        return "timeout", True
    if status == 429:
        return "rate_limit", True
    if status in (400, 404, 405, 422):
        return "bad_request", False
    if 500 <= status <= 599:
        return "server_error", True
    return "http_error", False


def _parse_retry_after(headers: dict[str, str]) -> float | None:
    for k, v in headers.items():
        if k.lower() == "retry-after":
            try:
                sec = float(str(v).strip())
                if sec >= 0:
                    return min(sec, 60.0)
            except ValueError:
                return None
    return None


def _default_urllib_post(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout: float,
) -> tuple[int, dict[str, str], str]:
    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body_bytes, method="POST")
    for k, v in headers.items():
        req.add_header(k, v)
    ctx = ssl.create_default_context() if url.lower().startswith("https://") else None
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            resp_headers = {str(k): str(v) for k, v in resp.headers.items()}
            text = resp.read().decode("utf-8", errors="replace")
            return int(resp.status), resp_headers, text
    except urllib.error.HTTPError as err:
        resp_headers = {str(k): str(v) for k, v in (err.headers.items() if err.headers else ())}
        try:
            text = err.read().decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            text = str(err)
        return int(err.code), resp_headers, text


def _extract_error_snippet(raw_body: str, limit: int = 500) -> str:
    if not raw_body:
        return ""
    try:
        parsed = json.loads(raw_body)
        if isinstance(parsed, dict):
            err_obj = parsed.get("error")
            if isinstance(err_obj, dict):
                msg = err_obj.get("message") or err_obj.get("type") or json.dumps(err_obj, ensure_ascii=False)
                return str(msg)[:limit]
            if isinstance(err_obj, str):
                return err_obj[:limit]
            if parsed.get("message"):
                return str(parsed["message"])[:limit]
    except json.JSONDecodeError:
        pass
    return raw_body.strip().replace("\n", " ")[:limit]


def _extract_request_id(headers: dict[str, str]) -> str | None:
    for k, v in headers.items():
        low = k.lower()
        if low in {"x-request-id", "request-id", "anthropic-request-id", "x-amzn-requestid"}:
            s = str(v).strip()
            if s:
                return s
    return None


class _HttpTransport:
    """Stdlib JSON POST transport with per-request/total timeout, retries, backoff, and secret redaction."""

    def __init__(
        self,
        *,
        provider: str,
        model_id: str,
        timeout: float = 180.0,
        total_timeout: float | None = None,
        max_retries: int = 3,
        backoff_base: float = 1.0,
        backoff_max: float = 20.0,
        request_fn: RequestFn | None = None,
    ) -> None:
        self.provider = provider
        self.model_id = model_id
        self.timeout = max(0.05, float(timeout))
        self.total_timeout = (
            max(self.timeout, float(total_timeout))
            if total_timeout is not None
            else None
        )
        self.max_retries = max(0, int(max_retries))
        self.backoff_base = max(0.0, float(backoff_base))
        self.backoff_max = max(self.backoff_base, float(backoff_max))
        self._request_fn = request_fn or _default_urllib_post

    def post_json(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        *,
        secret_values: tuple[str, ...] = (),
    ) -> tuple[dict[str, Any], dict[str, str], int, int]:
        """Execute POST with retries. Returns ``(json_body, headers, wall_ms, attempts)``."""

        started = time.monotonic()
        deadline = (started + self.total_timeout) if self.total_timeout is not None else None
        last_err: LlmError | None = None

        for attempt in range(1, self.max_retries + 2):
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    raise LlmError(
                        f"{self.provider} total timeout exceeded ({self.total_timeout}s) before attempt {attempt}",
                        kind="timeout",
                        retryable=True,
                        attempts=max(1, attempt - 1),
                        wall_ms=int((time.monotonic() - started) * 1000),
                        provider=self.provider,
                        model_id=self.model_id,
                        extra_secrets=secret_values,
                    )
                req_timeout = min(self.timeout, remaining)
            else:
                req_timeout = self.timeout

            try:
                status, resp_headers, raw_body = self._request_fn(url, headers, payload, req_timeout)
            except (TimeoutError, socket.timeout) as exc:
                last_err = LlmError(
                    f"{self.provider} request timed out after {req_timeout:.2f}s: {exc}",
                    kind="timeout",
                    retryable=True,
                    attempts=attempt,
                    wall_ms=int((time.monotonic() - started) * 1000),
                    provider=self.provider,
                    model_id=self.model_id,
                    extra_secrets=secret_values,
                )
                sleep_hint = None
            except urllib.error.URLError as exc:
                reason = exc.reason
                is_to = isinstance(reason, (TimeoutError, socket.timeout)) or "timed out" in str(reason).lower()
                last_err = LlmError(
                    f"{self.provider} {'timeout' if is_to else 'network error'}: {reason}",
                    kind="timeout" if is_to else "network_error",
                    retryable=True,
                    attempts=attempt,
                    wall_ms=int((time.monotonic() - started) * 1000),
                    provider=self.provider,
                    model_id=self.model_id,
                    extra_secrets=secret_values,
                )
                sleep_hint = None
            except OSError as exc:
                last_err = LlmError(
                    f"{self.provider} socket/OS error: {exc}",
                    kind="network_error",
                    retryable=True,
                    attempts=attempt,
                    wall_ms=int((time.monotonic() - started) * 1000),
                    provider=self.provider,
                    model_id=self.model_id,
                    extra_secrets=secret_values,
                )
                sleep_hint = None
            else:
                if 200 <= status < 300:
                    try:
                        parsed = json.loads(raw_body)
                    except json.JSONDecodeError as exc:
                        raise LlmError(
                            f"{self.provider} returned invalid JSON (HTTP {status}): {exc}",
                            kind="protocol_error",
                            status_code=status,
                            retryable=False,
                            attempts=attempt,
                            wall_ms=int((time.monotonic() - started) * 1000),
                            provider=self.provider,
                            model_id=self.model_id,
                            extra_secrets=secret_values,
                        ) from exc
                    if not isinstance(parsed, dict):
                        raise LlmError(
                            f"{self.provider} returned non-object JSON payload (HTTP {status})",
                            kind="protocol_error",
                            status_code=status,
                            retryable=False,
                            attempts=attempt,
                            wall_ms=int((time.monotonic() - started) * 1000),
                            provider=self.provider,
                            model_id=self.model_id,
                            extra_secrets=secret_values,
                        )
                    return parsed, resp_headers, int((time.monotonic() - started) * 1000), attempt

                kind, retryable = _classify_http_status(status)
                snippet = _extract_error_snippet(raw_body)
                last_err = LlmError(
                    f"{self.provider} HTTP {status} ({kind}): {snippet}",
                    kind=kind,
                    status_code=status,
                    retryable=retryable,
                    attempts=attempt,
                    wall_ms=int((time.monotonic() - started) * 1000),
                    provider=self.provider,
                    model_id=self.model_id,
                    extra_secrets=secret_values,
                )
                sleep_hint = _parse_retry_after(resp_headers) if kind == "rate_limit" else None

            if not last_err.retryable or attempt > self.max_retries:
                raise last_err

            delay = (
                sleep_hint
                if sleep_hint is not None
                else min(self.backoff_base * (2 ** (attempt - 1)), self.backoff_max)
            )
            if self.backoff_base > 0:
                delay += random.uniform(0.0, min(0.25, self.backoff_base * 0.25))
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0.0:
                    raise LlmError(
                        f"{self.provider} total timeout exceeded ({self.total_timeout}s) during retry backoff: {last_err}",
                        kind="timeout",
                        status_code=last_err.status_code,
                        retryable=True,
                        attempts=attempt,
                        wall_ms=int((time.monotonic() - started) * 1000),
                        provider=self.provider,
                        model_id=self.model_id,
                        extra_secrets=secret_values,
                    )
                delay = min(delay, rem)
            if delay > 0:
                time.sleep(delay)

        raise last_err or LlmError(
            f"{self.provider} request failed",
            kind="unknown",
            provider=self.provider,
            model_id=self.model_id,
            extra_secrets=secret_values,
        )


def _resolve_api_key_strict(env_name: str, *, provider: str, model_id: str) -> str:
    val = _resolve_api_key(env_name)
    if not val:
        raise LlmError(
            f"missing API key: set env var {env_name!r}",
            kind="config_error",
            retryable=False,
            provider=provider,
            model_id=model_id,
        )
    return val


def _apply_auth_headers(headers: dict[str, str], api_key: str, auth_mode: str) -> None:
    mode = (auth_mode or "bearer").strip().lower()
    if mode == "x-api-key":
        headers["x-api-key"] = api_key
    elif mode == "both":
        headers["x-api-key"] = api_key
        headers["Authorization"] = f"Bearer {api_key}"
    else:
        headers["Authorization"] = f"Bearer {api_key}"


class ResponsesClient:
    """Stdlib OpenAI Responses API client (``POST <base>/responses``)."""

    def __init__(
        self,
        model: ModelConfig,
        *,
        timeout: float = 180.0,
        total_timeout: float | None = None,
        max_retries: int = 3,
        backoff_base: float = 1.0,
        backoff_max: float = 20.0,
        request_fn: RequestFn | None = None,
    ) -> None:
        self.model = model.resolve_runtime()
        self.api_key = _resolve_api_key_strict(
            self.model.api_key_env,
            provider=self.model.provider,
            model_id=self.model.model_id,
        )
        self.endpoint = _join_endpoint(
            self.model.base_url,
            "/responses",
            custom_path=self.model.endpoint_path,
        )
        self.transport = _HttpTransport(
            provider=self.model.provider,
            model_id=self.model.model_id,
            timeout=timeout,
            total_timeout=total_timeout,
            max_retries=max_retries,
            backoff_base=backoff_base,
            backoff_max=backoff_max,
            request_fn=request_fn,
        )

    def chat(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float = 0.0,
        max_tokens: int = 4096,
    ) -> tuple[str, dict[str, Any]]:
        inline_sys = os.environ.get("CONCPLAN_RESPONSES_INLINE_SYSTEM", "").strip() in {"1", "true", "yes"}
        payload: dict[str, Any] = {"model": self.model.model_id}
        if inline_sys:
            payload["input"] = f"[SYSTEM INSTRUCTIONS]\n{system_prompt}\n\n[USER REQUEST]\n{user_prompt}"
        else:
            if system_prompt:
                payload["instructions"] = system_prompt
            payload["input"] = user_prompt

        eff_max = int(max_tokens or self.model.max_tokens or 4096)
        if eff_max > 0:
            payload["max_output_tokens"] = eff_max
        if temperature is not None and not self.model.thinking_enabled and not self.model.reasoning_effort:
            payload["temperature"] = temperature
        if self.model.reasoning_effort:
            payload["reasoning"] = {"effort": self.model.reasoning_effort}

        headers: dict[str, str] = {"Content-Type": "application/json", "Accept": "application/json"}
        _apply_auth_headers(headers, self.api_key, self.model.auth_mode or "bearer")
        for hk, hv in self.model.extra_headers:
            headers[hk] = hv

        data, resp_headers, wall_ms, attempts = self.transport.post_json(
            self.endpoint,
            headers,
            payload,
            secret_values=(self.api_key,),
        )
        status = str(data.get("status") or "").lower()
        if status in {"failed", "cancelled"}:
            err_detail = data.get("error") or status
            raise LlmError(
                f"responses API returned status={status}: {err_detail}",
                kind="protocol_error",
                retryable=False,
                attempts=attempts,
                wall_ms=wall_ms,
                provider=self.model.provider,
                model_id=self.model.model_id,
                extra_secrets=(self.api_key,),
            )

        text = _extract_responses_text(data)
        reasoning_text = _extract_responses_reasoning(data)
        raw_usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        usage: dict[str, Any] = dict(raw_usage)
        usage.setdefault("input_tokens", raw_usage.get("input_tokens", raw_usage.get("prompt_tokens", 0)))
        usage.setdefault("output_tokens", raw_usage.get("output_tokens", raw_usage.get("completion_tokens", 0)))
        out_details = raw_usage.get("output_tokens_details")
        if isinstance(out_details, dict) and out_details.get("reasoning_tokens") is not None:
            usage["reasoning_tokens"] = int(out_details["reasoning_tokens"])
        usage["wall_ms"] = wall_ms
        usage["http_attempts"] = attempts
        req_id = _extract_request_id(resp_headers) or data.get("id")
        if req_id:
            usage["request_id"] = str(req_id)
        if status:
            usage["stop_reason"] = status
        if reasoning_text:
            usage["reasoning_content"] = reasoning_text

        if not text:
            raise LlmError(
                "responses API response did not contain assistant text",
                kind="empty_response",
                retryable=False,
                attempts=attempts,
                wall_ms=wall_ms,
                provider=self.model.provider,
                model_id=self.model.model_id,
                extra_secrets=(self.api_key,),
            )
        return text, usage


class AnthropicClient:
    """Stdlib Anthropic Messages API client (``POST <base>/messages``)."""

    def __init__(
        self,
        model: ModelConfig,
        *,
        timeout: float = 180.0,
        total_timeout: float | None = None,
        max_retries: int = 3,
        backoff_base: float = 1.0,
        backoff_max: float = 20.0,
        request_fn: RequestFn | None = None,
    ) -> None:
        self.model = model.resolve_runtime()
        self.api_key = _resolve_api_key_strict(
            self.model.api_key_env,
            provider=self.model.provider,
            model_id=self.model.model_id,
        )
        self.endpoint = _join_endpoint(
            self.model.base_url,
            "/messages",
            custom_path=self.model.endpoint_path,
        )
        self.auth_mode = (
            self.model.auth_mode
            or os.environ.get("ANTHROPIC_AUTH_MODE", "")
            or "x-api-key"
        ).strip().lower()
        self.api_version = os.environ.get("ANTHROPIC_VERSION", "2023-06-01").strip() or "2023-06-01"
        self.transport = _HttpTransport(
            provider=self.model.provider,
            model_id=self.model.model_id,
            timeout=timeout,
            total_timeout=total_timeout,
            max_retries=max_retries,
            backoff_base=backoff_base,
            backoff_max=backoff_max,
            request_fn=request_fn,
        )

    def chat(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float = 0.0,
        max_tokens: int = 4096,
    ) -> tuple[str, dict[str, Any]]:
        eff_max = max(1, int(max_tokens or self.model.max_tokens or 4096))
        payload: dict[str, Any] = {
            "model": self.model.model_id,
            "max_tokens": eff_max,
            "messages": [{"role": "user", "content": user_prompt}],
        }
        if system_prompt:
            payload["system"] = system_prompt
        if self.model.thinking_enabled:
            budget = min(max(1024, eff_max // 2), max(1024, eff_max - 1)) if eff_max > 1024 else 1024
            payload["thinking"] = {"type": "enabled", "budget_tokens": budget}
            if eff_max <= budget:
                payload["max_tokens"] = budget + 1024
        elif temperature is not None:
            payload["temperature"] = temperature

        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "anthropic-version": self.api_version,
        }
        _apply_auth_headers(headers, self.api_key, self.auth_mode)
        for hk, hv in self.model.extra_headers:
            headers[hk] = hv

        data, resp_headers, wall_ms, attempts = self.transport.post_json(
            self.endpoint,
            headers,
            payload,
            secret_values=(self.api_key,),
        )
        if data.get("type") == "error":
            raise LlmError(
                f"anthropic API returned error payload: {data.get('error')}",
                kind="protocol_error",
                retryable=False,
                attempts=attempts,
                wall_ms=wall_ms,
                provider=self.model.provider,
                model_id=self.model.model_id,
                extra_secrets=(self.api_key,),
            )

        text_parts: list[str] = []
        thinking_parts: list[str] = []
        content_blocks = data.get("content")
        if isinstance(content_blocks, list):
            for block in content_blocks:
                if not isinstance(block, dict):
                    continue
                btype = str(block.get("type") or "").lower()
                if btype == "text" and isinstance(block.get("text"), str):
                    text_parts.append(block["text"])
                elif btype == "thinking" and isinstance(block.get("thinking"), str):
                    thinking_parts.append(block["thinking"])
        elif isinstance(content_blocks, str):
            text_parts.append(content_blocks)

        text = "".join(text_parts)
        raw_usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        usage: dict[str, Any] = dict(raw_usage)
        usage.setdefault("input_tokens", raw_usage.get("input_tokens", 0))
        usage.setdefault("output_tokens", raw_usage.get("output_tokens", 0))
        usage["wall_ms"] = wall_ms
        usage["http_attempts"] = attempts
        req_id = _extract_request_id(resp_headers) or data.get("id")
        if req_id:
            usage["request_id"] = str(req_id)
        if data.get("stop_reason"):
            usage["stop_reason"] = str(data["stop_reason"])
        if thinking_parts:
            usage["reasoning_content"] = "\n".join(thinking_parts)

        if not text.strip():
            raise LlmError(
                "anthropic API response did not contain assistant text",
                kind="empty_response",
                retryable=False,
                attempts=attempts,
                wall_ms=wall_ms,
                provider=self.model.provider,
                model_id=self.model.model_id,
                extra_secrets=(self.api_key,),
            )
        return text, usage


class ChatCompletionsClient:
    """Stdlib OpenAI Chat Completions API client (``POST <base>/chat/completions``)."""

    def __init__(
        self,
        model: ModelConfig,
        *,
        timeout: float = 180.0,
        total_timeout: float | None = None,
        max_retries: int = 3,
        backoff_base: float = 1.0,
        backoff_max: float = 20.0,
        request_fn: RequestFn | None = None,
    ) -> None:
        self.model = model.resolve_runtime()
        self.api_key = _resolve_api_key_strict(
            self.model.api_key_env,
            provider=self.model.provider,
            model_id=self.model.model_id,
        )
        self.endpoint = _join_endpoint(
            self.model.base_url,
            "/chat/completions",
            custom_path=self.model.endpoint_path,
        )
        self.transport = _HttpTransport(
            provider=self.model.provider,
            model_id=self.model.model_id,
            timeout=timeout,
            total_timeout=total_timeout,
            max_retries=max_retries,
            backoff_base=backoff_base,
            backoff_max=backoff_max,
            request_fn=request_fn,
        )

    def chat(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float = 0.0,
        max_tokens: int = 4096,
    ) -> tuple[str, dict[str, Any]]:
        payload: dict[str, Any] = {
            "model": self.model.model_id,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": temperature,
            "max_tokens": int(max_tokens or self.model.max_tokens or 4096),
            "stream": False,
        }
        if self.model.reasoning_effort:
            payload["reasoning_effort"] = self.model.reasoning_effort
        if self.model.thinking_enabled:
            payload["thinking"] = {"type": "enabled"}

        headers: dict[str, str] = {"Content-Type": "application/json", "Accept": "application/json"}
        _apply_auth_headers(headers, self.api_key, self.model.auth_mode or "bearer")
        for hk, hv in self.model.extra_headers:
            headers[hk] = hv

        data, resp_headers, wall_ms, attempts = self.transport.post_json(
            self.endpoint,
            headers,
            payload,
            secret_values=(self.api_key,),
        )
        try:
            choice = (data.get("choices") or [])[0]
            msg = choice["message"]
            content = msg.get("content")
            reasoning = msg.get("reasoning_content")
            raw_usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        except (IndexError, KeyError, TypeError) as exc:
            raise LlmError(
                f"invalid chat_completions response: {exc}",
                kind="protocol_error",
                retryable=False,
                attempts=attempts,
                wall_ms=wall_ms,
                provider=self.model.provider,
                model_id=self.model.model_id,
                extra_secrets=(self.api_key,),
            ) from exc

        usage: dict[str, Any] = dict(raw_usage)
        usage["wall_ms"] = wall_ms
        usage["http_attempts"] = attempts
        req_id = _extract_request_id(resp_headers) or data.get("id")
        if req_id:
            usage["request_id"] = str(req_id)
        if choice.get("finish_reason"):
            usage["stop_reason"] = str(choice["finish_reason"])
        if isinstance(reasoning, str) and reasoning.strip():
            usage["reasoning_content"] = reasoning

        if not isinstance(content, str) or not content.strip():
            raise LlmError(
                "chat_completions response did not contain assistant text",
                kind="empty_response",
                retryable=False,
                attempts=attempts,
                wall_ms=wall_ms,
                provider=self.model.provider,
                model_id=self.model.model_id,
                extra_secrets=(self.api_key,),
            )
        return content, usage


class _OpenAIClientBase:
    """Legacy SDK-backed base retained for DeepSeekClient and QwenClient."""

    def __init__(
        self,
        model: ModelConfig,
        *,
        timeout: float = 180.0,
        max_retries: int = 3,
        sdk_client: Any | None = None,
    ) -> None:
        self.model = model
        self.timeout = timeout
        self.max_retries = max(0, max_retries)
        self.client = sdk_client or _build_openai_client(model, timeout)

    def _call_with_retries(self, request: Any) -> Any:
        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            if attempt:
                time.sleep(min(2 ** (attempt - 1), 8))
            try:
                return request()
            except Exception as error:  # SDK exceptions vary by provider/version.
                last_error = error
                if attempt >= self.max_retries:
                    break
        raise LlmError(
            str(last_error or "LLM request failed"),
            provider=self.model.provider,
            model_id=self.model.model_id,
        )


class DeepSeekClient(_OpenAIClientBase):
    """Legacy DeepSeek Chat Completions SDK client."""

    def chat(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float = 0.0,
        max_tokens: int = 4096,
    ) -> tuple[str, dict[str, Any]]:
        kwargs: dict[str, Any] = {
            "model": self.model.model_id,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }
        if self.model.reasoning_effort:
            kwargs["reasoning_effort"] = self.model.reasoning_effort
        if self.model.thinking_enabled:
            kwargs["extra_body"] = {"thinking": {"type": "enabled"}}

        t0 = time.monotonic()
        response = self._call_with_retries(
            lambda: self.client.chat.completions.create(**kwargs)
        )
        wall_ms = int((time.monotonic() - t0) * 1000)
        try:
            message = response.choices[0].message
            content = getattr(message, "content", None)
            reasoning = getattr(message, "reasoning_content", None)
            usage = _as_dict(getattr(response, "usage", None))
        except (AttributeError, IndexError, TypeError) as error:
            raise LlmError(f"invalid DeepSeek response: {error}", kind="protocol_error") from error
        usage = dict(usage)
        usage["wall_ms"] = wall_ms
        if isinstance(reasoning, str) and reasoning.strip():
            usage["reasoning_content"] = reasoning
        return _require_text(content, "DeepSeek"), usage


class QwenClient(_OpenAIClientBase):
    """Legacy Qwen Responses SDK client."""

    def chat(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float = 0.0,
        max_tokens: int = 4096,
    ) -> tuple[str, dict[str, Any]]:
        prompt = (
            "[SYSTEM INSTRUCTIONS]\n"
            f"{system_prompt}\n\n"
            "[USER REQUEST]\n"
            f"{user_prompt}"
        )
        kwargs: dict[str, Any] = {"model": self.model.model_id, "input": prompt}

        t0 = time.monotonic()
        response = self._call_with_retries(
            lambda: self.client.responses.create(**kwargs)
        )
        wall_ms = int((time.monotonic() - t0) * 1000)
        content = getattr(response, "output_text", None)
        if not content:
            content = _responses_output_text(response)
        usage = dict(_as_dict(getattr(response, "usage", None)))
        usage["wall_ms"] = wall_ms
        return _require_text(content, "Qwen"), usage


def create_llm_client(
    model: ModelConfig,
    *,
    timeout: float = 180.0,
    total_timeout: float | None = None,
    max_retries: int = 3,
    backoff_base: float = 1.0,
    backoff_max: float = 20.0,
    sdk_client: Any | None = None,
    request_fn: RequestFn | None = None,
) -> LlmClient:
    """Construct the provider-specific client selected by ``model.provider``."""

    provider = model.provider.strip().lower()
    if provider in RESPONSES_PROVIDERS:
        return ResponsesClient(
            model,
            timeout=timeout,
            total_timeout=total_timeout,
            max_retries=max_retries,
            backoff_base=backoff_base,
            backoff_max=backoff_max,
            request_fn=request_fn,
        )
    if provider in ANTHROPIC_PROVIDERS:
        return AnthropicClient(
            model,
            timeout=timeout,
            total_timeout=total_timeout,
            max_retries=max_retries,
            backoff_base=backoff_base,
            backoff_max=backoff_max,
            request_fn=request_fn,
        )
    if provider in CHAT_COMPLETIONS_PROVIDERS:
        return ChatCompletionsClient(
            model,
            timeout=timeout,
            total_timeout=total_timeout,
            max_retries=max_retries,
            backoff_base=backoff_base,
            backoff_max=backoff_max,
            request_fn=request_fn,
        )
    if provider in LEGACY_DEEPSEEK_PROVIDERS:
        return DeepSeekClient(
            model,
            timeout=timeout,
            max_retries=max_retries,
            sdk_client=sdk_client,
        )
    if provider in LEGACY_QWEN_PROVIDERS:
        return QwenClient(
            model,
            timeout=timeout,
            max_retries=max_retries,
            sdk_client=sdk_client,
        )
    raise ValueError(
        f"unsupported LLM provider {model.provider!r}; expected responses, anthropic, "
        "chat_completions, deepseek, or qwen"
    )


def default_base_url(provider: str) -> str:
    """Return the documented endpoint default for a provider (env overrides always win)."""

    normalized = provider.strip().lower()
    if normalized in LEGACY_DEEPSEEK_PROVIDERS:
        return os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
    if normalized in LEGACY_QWEN_PROVIDERS:
        return os.environ.get(
            "QWEN_BASE_URL",
            os.environ.get(
                "DASHSCOPE_BASE_URL",
                "https://dashscope.aliyuncs.com/compatible-mode/v1",
            ),
        )
    if normalized in (RESPONSES_PROVIDERS | ANTHROPIC_PROVIDERS | CHAT_COMPLETIONS_PROVIDERS):
        val, _ = resolve_env_value(
            "CONCPLAN_BASE_URL",
            fallback_envs=("OPENAI_BASE_URL", "ANTHROPIC_BASE_URL"),
        )
        if val:
            return val
        raise ValueError(
            f"provider {provider!r} requires explicit base_url or env var "
            "(CONCPLAN_BASE_URL / configured base_url_env)"
        )
    raise ValueError(f"unsupported LLM provider {provider!r}")


def _resolve_api_key(env_name: str) -> str:
    """Resolve an API key from ``env_name``, with DeepSeek alias fallback."""

    key = os.environ.get(env_name, "")
    if not key and env_name == "DEEPSEEK_API_KEY":
        key = os.environ.get("DEEPSEEK_APIKEY", "")
    elif not key and env_name == "DEEPSEEK_APIKEY":
        key = os.environ.get("DEEPSEEK_API_KEY", "")
    return key.strip()


def _build_openai_client(model: ModelConfig, timeout: float) -> Any:
    try:
        from openai import OpenAI
    except ImportError as error:
        raise LlmError(
            "The Python OpenAI SDK is required for legacy deepseek/qwen providers. "
            "Use provider='responses', 'anthropic', or 'chat_completions' for zero-dep stdlib HTTP.",
            kind="config_error",
        ) from error

    api_key = _resolve_api_key(model.api_key_env)
    if not api_key:
        raise LlmError(f"missing API key: set env var {model.api_key_env}", kind="config_error")
    return OpenAI(
        api_key=api_key,
        base_url=model.base_url,
        timeout=timeout,
        max_retries=0,
    )


def _require_text(value: Any, provider: str) -> str:
    if isinstance(value, str) and value.strip():
        return value
    raise LlmError(f"{provider} response did not contain assistant text", kind="empty_response")


def _as_dict(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    if hasattr(value, "model_dump"):
        dumped = value.model_dump()
        return dumped if isinstance(dumped, dict) else {}
    return {}


def _extract_responses_text(data: dict[str, Any]) -> str | None:
    ot = data.get("output_text")
    if isinstance(ot, str) and ot.strip():
        return ot
    parts: list[str] = []
    for item in data.get("output") or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") in (None, "message"):
            for content in item.get("content") or []:
                if not isinstance(content, dict):
                    continue
                ctype = str(content.get("type") or "")
                if ctype in ("", "output_text", "text") and isinstance(content.get("text"), str):
                    parts.append(content["text"])
    return "".join(parts) or None


def _extract_responses_reasoning(data: dict[str, Any]) -> str | None:
    parts: list[str] = []
    for item in data.get("output") or []:
        if not isinstance(item, dict) or item.get("type") != "reasoning":
            continue
        for s in item.get("summary") or []:
            if isinstance(s, dict) and isinstance(s.get("text"), str):
                parts.append(s["text"])
    return "\n".join(parts) or None


def _responses_output_text(response: Any) -> str | None:
    parts: list[str] = []
    for item in getattr(response, "output", []) or []:
        item_content = (
            item.get("content", [])
            if isinstance(item, dict)
            else getattr(item, "content", [])
        )
        for content in item_content or []:
            text = (
                content.get("text")
                if isinstance(content, dict)
                else getattr(content, "text", None)
            )
            if isinstance(text, str):
                parts.append(text)
    return "".join(parts) or None
