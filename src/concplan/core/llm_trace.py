"""Persistent LLM interaction recorder (`llm_trace/`) for debugging and auditing."""

from __future__ import annotations

import json
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .env import redact_secrets
from .json_utils import write_json
from .llm import LlmClient
from .models import normalize_token_usage

_SAFE_TAG_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _safe_slug(text: str, default: str = "call") -> str:
    cleaned = _SAFE_TAG_RE.sub("_", (text or "").strip()).strip("_")
    return cleaned[:48] or default


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class LlmCallRecord:
    """One recorded LLM request/response interaction plus optional verifier feedback."""

    call_index: int
    timestamp_utc: str
    stage: str
    attempt: int
    provider: str
    model_id: str
    temperature: float | None
    max_tokens: int | None
    wall_ms: int
    input_tokens: int | None
    output_tokens: int | None
    reasoning_content: str | None
    system_prompt: str
    user_prompt: str
    response_text: str
    error: str | None = None
    verifier_status: str | None = None
    verifier_feedback: Any = None
    json_path: str | None = None
    markdown_path: str | None = None

    def summary_dict(self) -> dict[str, Any]:
        return {
            "call_index": self.call_index,
            "timestamp_utc": self.timestamp_utc,
            "stage": self.stage,
            "attempt": self.attempt,
            "provider": self.provider,
            "model_id": self.model_id,
            "wall_ms": self.wall_ms,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "error": self.error,
            "verifier_status": self.verifier_status,
            "json_path": self.json_path,
            "markdown_path": self.markdown_path,
        }

    def as_dict(self) -> dict[str, Any]:
        return {
            "call_index": self.call_index,
            "timestamp_utc": self.timestamp_utc,
            "stage": self.stage,
            "attempt": self.attempt,
            "provider": self.provider,
            "model_id": self.model_id,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "wall_ms": self.wall_ms,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "reasoning_content": self.reasoning_content,
            "system_prompt": self.system_prompt,
            "user_prompt": self.user_prompt,
            "response_text": self.response_text,
            "error": self.error,
            "verifier_status": self.verifier_status,
            "verifier_feedback": self.verifier_feedback,
        }

    def to_markdown(self) -> str:
        lines = [
            f"# LLM Call {self.call_index:03d} - {self.stage} (attempt {self.attempt})",
            "",
            "| Field | Value |",
            "| --- | --- |",
            f"| Timestamp (UTC) | `{self.timestamp_utc}` |",
            f"| Provider / Model | `{self.provider}` / `{self.model_id}` |",
            f"| Wall Time (ms) | `{self.wall_ms}` |",
            f"| Input / Output Tokens | `{self.input_tokens}` / `{self.output_tokens}` |",
            f"| Verifier Status | `{self.verifier_status or 'pending'}` |",
            "",
            "## System Prompt",
            "",
            "```markdown",
            self.system_prompt.rstrip(),
            "```",
            "",
            "## User Prompt",
            "",
            "```markdown",
            self.user_prompt.rstrip(),
            "```",
            "",
        ]
        if self.reasoning_content:
            lines += [
                "## Model Reasoning",
                "",
                "```text",
                self.reasoning_content.rstrip(),
                "```",
                "",
            ]
        if self.error:
            lines += [
                "## Error",
                "",
                "```text",
                self.error.rstrip(),
                "```",
                "",
            ]
        lines += [
            "## Assistant Response",
            "",
            "```text",
            self.response_text.rstrip(),
            "```",
            "",
        ]
        if self.verifier_feedback is not None:
            rendered_fb = (
                self.verifier_feedback
                if isinstance(self.verifier_feedback, str)
                else json.dumps(self.verifier_feedback, ensure_ascii=False, indent=2)
            )
            lines += [
                "## Verifier Feedback",
                "",
                "```json",
                rendered_fb.rstrip(),
                "```",
                "",
            ]
        return "\n".join(lines)


class LlmTraceRecorder:
    """Persists full prompts, model responses, token stats, and verifier verdicts under ``llm_trace/``."""

    def __init__(self, trace_dir: Path | str) -> None:
        self.trace_dir = Path(trace_dir).expanduser().resolve()
        self.trace_dir.mkdir(parents=True, exist_ok=True)
        self.calls: list[LlmCallRecord] = []
        self._stage: str = "general"
        self._attempt: int = 1
        self._load_existing_summary()

    def _load_existing_summary(self) -> None:
        summary_path = self.trace_dir / "trace_summary.json"
        if not summary_path.is_file():
            return
        try:
            data = json.loads(summary_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        for entry in data.get("calls") or []:
            jpath = entry.get("json_path")
            if not jpath or not Path(jpath).is_file():
                continue
            try:
                raw = json.loads(Path(jpath).read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            self.calls.append(
                LlmCallRecord(
                    call_index=int(raw.get("call_index", len(self.calls) + 1)),
                    timestamp_utc=str(raw.get("timestamp_utc") or ""),
                    stage=str(raw.get("stage") or "general"),
                    attempt=int(raw.get("attempt", 1)),
                    provider=str(raw.get("provider") or "unknown"),
                    model_id=str(raw.get("model_id") or "unknown"),
                    temperature=raw.get("temperature"),
                    max_tokens=raw.get("max_tokens"),
                    wall_ms=int(raw.get("wall_ms") or 0),
                    input_tokens=raw.get("input_tokens"),
                    output_tokens=raw.get("output_tokens"),
                    reasoning_content=raw.get("reasoning_content"),
                    system_prompt=str(raw.get("system_prompt") or ""),
                    user_prompt=str(raw.get("user_prompt") or ""),
                    response_text=str(raw.get("response_text") or ""),
                    error=raw.get("error"),
                    verifier_status=raw.get("verifier_status"),
                    verifier_feedback=raw.get("verifier_feedback"),
                    json_path=str(jpath),
                    markdown_path=entry.get("markdown_path"),
                )
            )

    @contextmanager
    def stage_context(self, stage: str, attempt: int = 1) -> Iterator[None]:
        prev_stage, prev_attempt = self._stage, self._attempt
        self._stage = stage
        self._attempt = int(attempt)
        try:
            yield
        finally:
            self._stage = prev_stage
            self._attempt = prev_attempt

    def set_stage(self, stage: str, attempt: int = 1) -> None:
        self._stage = stage
        self._attempt = int(attempt)

    def _write_record_files(self, rec: LlmCallRecord) -> None:
        slug = _safe_slug(rec.stage)
        stem = f"call_{rec.call_index:03d}_{slug}_attempt{rec.attempt}"
        jpath = Path(rec.json_path) if rec.json_path else (self.trace_dir / f"{stem}.json")
        mpath = Path(rec.markdown_path) if rec.markdown_path else (self.trace_dir / f"{stem}.md")
        rec.json_path = str(jpath)
        rec.markdown_path = str(mpath)
        write_json(jpath, rec.as_dict())
        mpath.write_text(rec.to_markdown(), encoding="utf-8")

    def _write_summary(self) -> Path:
        total_in = sum(c.input_tokens or 0 for c in self.calls)
        total_out = sum(c.output_tokens or 0 for c in self.calls)
        total_ms = sum(c.wall_ms for c in self.calls)
        payload = {
            "schema": "concplan-llm-trace/1",
            "trace_dir": str(self.trace_dir),
            "total_calls": len(self.calls),
            "total_input_tokens": total_in,
            "total_output_tokens": total_out,
            "total_wall_ms": total_ms,
            "calls": [c.summary_dict() for c in self.calls],
        }
        return write_json(self.trace_dir / "trace_summary.json", payload)

    def record(
        self,
        *,
        provider: str,
        model_id: str,
        system_prompt: str,
        user_prompt: str,
        response_text: str,
        usage: dict[str, Any] | None = None,
        error: str | None = None,
        stage: str | None = None,
        attempt: int | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        wall_ms: int | None = None,
    ) -> LlmCallRecord:
        idx = len(self.calls) + 1
        inp, out = normalize_token_usage(usage) if usage else (None, None)
        reasoning = None
        measured_ms = wall_ms
        if isinstance(usage, dict):
            if measured_ms is None and isinstance(usage.get("wall_ms"), int):
                measured_ms = usage["wall_ms"]
            rc = usage.get("reasoning_content")
            if isinstance(rc, str) and rc.strip():
                reasoning = rc
        rec = LlmCallRecord(
            call_index=idx,
            timestamp_utc=_utc_now_iso(),
            stage=stage or self._stage,
            attempt=int(attempt if attempt is not None else self._attempt),
            provider=provider,
            model_id=model_id,
            temperature=temperature,
            max_tokens=max_tokens,
            wall_ms=int(measured_ms or 0),
            input_tokens=inp,
            output_tokens=out,
            reasoning_content=reasoning,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            response_text=response_text,
            error=redact_secrets(error) if error is not None else None,
        )
        self._write_record_files(rec)
        self.calls.append(rec)
        self._write_summary()
        return rec

    def attach_last_verifier_outcome(
        self,
        *,
        status: str,
        feedback: Any = None,
        stage: str | None = None,
    ) -> LlmCallRecord | None:
        """Attach verifier verdict/feedback to the latest matching recorded call."""
        target: LlmCallRecord | None = None
        for rec in reversed(self.calls):
            if stage is None or rec.stage == stage:
                target = rec
                break
        if target is None:
            return None
        target.verifier_status = status
        target.verifier_feedback = feedback
        self._write_record_files(target)
        self._write_summary()
        return target

    def wrap_client(
        self,
        client: LlmClient,
        *,
        provider: str,
        model_id: str,
    ) -> "TracedLlmClient":
        if isinstance(client, TracedLlmClient) and client.recorder is self:
            return client
        return TracedLlmClient(client, self, provider=provider, model_id=model_id)


class TracedLlmClient:
    """``LlmClient`` proxy recording every prompt, response, error, and usage into ``LlmTraceRecorder``."""

    def __init__(
        self,
        inner: LlmClient,
        recorder: LlmTraceRecorder,
        *,
        provider: str = "llm",
        model_id: str = "unknown",
    ) -> None:
        self.inner = inner
        self.recorder = recorder
        self.provider = provider
        self.model_id = model_id

    def chat(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float = 0.0,
        max_tokens: int = 4096,
    ) -> tuple[str, dict[str, Any]]:
        t0 = time.monotonic()
        try:
            text, usage = self.inner.chat(
                system_prompt,
                user_prompt,
                temperature=temperature,
                max_tokens=max_tokens,
            )
        except Exception as exc:
            wall_ms = int((time.monotonic() - t0) * 1000)
            self.recorder.record(
                provider=self.provider,
                model_id=self.model_id,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                response_text="",
                usage={"wall_ms": wall_ms},
                error=str(exc),
                temperature=temperature,
                max_tokens=max_tokens,
                wall_ms=wall_ms,
            )
            raise
        wall_ms = int((time.monotonic() - t0) * 1000)
        self.recorder.record(
            provider=self.provider,
            model_id=self.model_id,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            response_text=text,
            usage=usage,
            temperature=temperature,
            max_tokens=max_tokens,
            wall_ms=usage.get("wall_ms", wall_ms) if isinstance(usage, dict) else wall_ms,
        )
        return text, usage


__all__ = [
    "LlmCallRecord",
    "LlmTraceRecorder",
    "TracedLlmClient",
]
