"""Shared protocol and accounting types for the Python orchestration layer."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from .env import resolve_env_value


@dataclass(frozen=True)
class ModelConfig:
    """Configuration for one LLM endpoint (OpenAI-compatible, Responses, or Anthropic)."""

    name: str
    provider: str
    model_id: str
    api_key_env: str
    base_url: str
    reasoning_effort: str | None = None
    thinking_enabled: bool = False
    base_url_env: str | None = None
    model_id_env: str | None = None
    auth_mode: str | None = None
    endpoint_path: str | None = None
    max_tokens: int = 4096
    extra_headers: tuple[tuple[str, str], ...] = ()

    def resolve_runtime(self) -> "ModelConfig":
        """Resolve ``base_url`` and ``model_id`` dynamically from env vars if unset."""

        resolved_base = self.base_url.strip() if self.base_url else ""
        if not resolved_base and self.base_url_env:
            val, _ = resolve_env_value(self.base_url_env)
            if not val:
                raise ValueError(
                    f"missing base URL env var {self.base_url_env!r} for model {self.name!r}"
                )
            resolved_base = val

        resolved_model = self.model_id.strip() if self.model_id else ""
        if not resolved_model and self.model_id_env:
            val, _ = resolve_env_value(self.model_id_env)
            if not val:
                raise ValueError(
                    f"missing model ID env var {self.model_id_env!r} for model {self.name!r}"
                )
            resolved_model = val

        if not resolved_base:
            raise ValueError(
                f"missing base_url (or base_url_env) for model {self.name!r}"
            )
        if not resolved_model:
            raise ValueError(
                f"missing model_id (or model_id_env) for model {self.name!r}"
            )
        if resolved_base == self.base_url and resolved_model == self.model_id:
            return self
        return replace(self, base_url=resolved_base, model_id=resolved_model)


@dataclass
class Consumption:
    """Measured request, token, and wall-clock consumption. Unknown usage stays ``None``."""

    http_requests: int = 0
    prompt_tokens: int | None = 0
    completion_tokens: int | None = 0
    llm_wall_ms: int = 0
    tool_wall_ms: int = 0
    rounds: int = 0
    first_correct_round: int | None = None

    def add_usage(self, usage: dict[str, Any] | None) -> None:
        if usage is None:
            self.prompt_tokens = None
            self.completion_tokens = None
            return
        prompt = usage.get("prompt_tokens", usage.get("input_tokens"))
        completion = usage.get("completion_tokens", usage.get("output_tokens"))
        if prompt is None or completion is None:
            self.prompt_tokens = None
            self.completion_tokens = None
            return
        if self.prompt_tokens is not None:
            self.prompt_tokens += int(prompt)
        if self.completion_tokens is not None:
            self.completion_tokens += int(completion)

    @property
    def total_tokens(self) -> int | None:
        if self.prompt_tokens is None or self.completion_tokens is None:
            return None
        return self.prompt_tokens + self.completion_tokens

    def as_dict(self) -> dict[str, Any]:
        return {
            "http_requests": self.http_requests,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "llm_wall_ms": self.llm_wall_ms,
            "tool_wall_ms": self.tool_wall_ms,
            "rounds": self.rounds,
            "first_correct_round": self.first_correct_round,
        }


def normalize_token_usage(usage: dict[str, Any] | None) -> tuple[int, int]:
    """Map provider ``usage`` payloads onto ``(input_tokens, output_tokens)``.

    Supports OpenAI Chat Completions (``prompt_tokens`` / ``completion_tokens``),
    OpenAI Responses (``input_tokens`` / ``output_tokens``), and Anthropic Messages
    (``input_tokens`` / ``output_tokens``). Missing or malformed fields count as zero.
    """

    if not usage:
        return 0, 0
    input_tokens = usage.get("input_tokens", usage.get("prompt_tokens", 0))
    output_tokens = usage.get("output_tokens", usage.get("completion_tokens", 0))
    return _as_int(input_tokens), _as_int(output_tokens)


def _as_int(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0
