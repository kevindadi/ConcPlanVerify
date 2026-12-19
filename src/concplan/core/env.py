"""Small environment loader and secret-redaction helpers for CLI and remote runs.

The project deliberately does not require ``python-dotenv`` just to load
``.env`` files. Existing environment variables take precedence by default.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from pathlib import Path

_SECRET_NAME_TOKENS = ("KEY", "TOKEN", "SECRET", "AUTH")
_HEADER_BEARER_RE = re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)([^\s\"',;]+)")
_HEADER_XAPIKEY_RE = re.compile(r"(?i)(x-api-key\s*[:=]\s*)([^\s\"',;]+)")
_SK_TOKEN_RE = re.compile(r"\bsk-[A-Za-z0-9._-]{12,}\b")


def load_dotenv(path: Path | str, *, override: bool = False) -> None:
    """Load simple ``KEY=VALUE`` entries from *path* into ``os.environ``.

    By default, an already-exported environment variable wins (the historical
    behavior). Experiment runners pass ``override=True`` so the project's
    ``.env`` is authoritative and a stale shell export cannot shadow a rotated
    key.
    """

    dotenv_path = Path(path)
    if not dotenv_path.exists():
        return

    for raw_line in dotenv_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        if override:
            os.environ[key] = value
        else:
            os.environ.setdefault(key, value)


def resolve_env_value(
    env_name: str,
    *,
    fallback_envs: tuple[str, ...] = (),
) -> tuple[str | None, str | None]:
    """Return ``(value, matched_env_name)`` for the first non-empty env var."""

    for name in (env_name, *fallback_envs):
        if not name:
            continue
        val = os.environ.get(name)
        if val is not None and val.strip():
            return val.strip(), name
    return None, None


def redact_secrets(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Scrub API keys, auth headers, and secret-like env values from *text*."""

    if not text:
        return text
    out = str(text)
    candidates: set[str] = set()
    for name, val in os.environ.items():
        if not val:
            continue
        upper = name.upper()
        if any(tok in upper for tok in _SECRET_NAME_TOKENS):
            stripped = val.strip()
            if len(stripped) >= 6:
                candidates.add(stripped)
    for extra in extra_secrets:
        if extra and len(extra.strip()) >= 6:
            candidates.add(extra.strip())

    # Replace longest secrets first to avoid partial leftover substrings.
    for secret in sorted(candidates, key=len, reverse=True):
        if secret in out:
            out = out.replace(secret, "[REDACTED]")

    out = _HEADER_BEARER_RE.sub(r"\1[REDACTED]", out)
    out = _HEADER_XAPIKEY_RE.sub(r"\1[REDACTED]", out)
    out = _SK_TOKEN_RE.sub("[REDACTED]", out)
    return out
