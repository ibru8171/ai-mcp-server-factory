"""Claude API helper with a graceful offline fallback.

Every AI feature in this project also works without credentials: when Claude is
not configured, or a call fails, these helpers return ``None`` and the caller
falls back to its built-in rule-based logic.

Credentials are read the standard way by the Anthropic SDK:
``ANTHROPIC_API_KEY``, ``ANTHROPIC_AUTH_TOKEN`` or an ``ant auth login`` profile.

Environment variables:
    CLAUDE_MODEL   model id (default: claude-opus-5-5)
    CLAUDE_EFFORT  low | medium | high | xhigh | max (default: medium)
    AI_OFFLINE     set to 1 to force offline mode
"""
from __future__ import annotations

import logging
import os
from functools import lru_cache
from typing import Optional, Type, TypeVar

from pydantic import BaseModel

log = logging.getLogger(__name__)

MODEL = os.getenv("CLAUDE_MODEL", "claude-opus-5-5")
EFFORT = os.getenv("CLAUDE_EFFORT", "medium")
# If the model declines a request for policy reasons, the API retries it on
# the server-defined fallback model inside the same call.
_BETAS = ["server-side-fallback-2026-07-01"]

T = TypeVar("T", bound=BaseModel)


@lru_cache(maxsize=1)
def _client():
    if os.getenv("AI_OFFLINE", "").lower() in ("1", "true", "yes"):
        return None
    try:
        import anthropic
    except ImportError:
        return None
    client = anthropic.Anthropic()
    if not (client.api_key or client.auth_token or client.credentials):
        return None
    return client


def llm_available() -> bool:
    """True when Claude credentials are configured."""
    return _client() is not None


def _request_args(system: str, prompt: str, max_tokens: int) -> dict:
    return dict(
        model=MODEL,
        max_tokens=max_tokens,
        system=system,
        messages=[{"role": "user", "content": prompt}],
        output_config={"effort": EFFORT},
        betas=_BETAS,
        fallbacks="default",
    )


def _call(fn, **kwargs):
    import anthropic

    try:
        response = fn(**kwargs)
    except anthropic.AuthenticationError:
        log.warning("Claude authentication failed; using offline mode.")
        return None
    except anthropic.RateLimitError:
        log.warning("Claude rate limit reached; using offline mode.")
        return None
    except anthropic.APIStatusError as exc:
        log.warning("Claude API error %s: %s", exc.status_code, exc.message)
        return None
    except anthropic.APIConnectionError:
        log.warning("Could not reach the Claude API; using offline mode.")
        return None
    if response.stop_reason == "refusal":
        log.warning("Claude declined the request; using offline mode.")
        return None
    return response


def generate_text(system: str, prompt: str, max_tokens: int = 16000) -> Optional[str]:
    """Return Claude's text answer, or None when Claude is unavailable."""
    client = _client()
    if client is None:
        return None
    response = _call(client.beta.messages.create, **_request_args(system, prompt, max_tokens))
    if response is None:
        return None
    text = "".join(block.text for block in response.content if block.type == "text").strip()
    return text or None


def generate_structured(
    system: str, prompt: str, schema: Type[T], max_tokens: int = 16000
) -> Optional[T]:
    """Return a validated ``schema`` instance from Claude, or None when unavailable."""
    client = _client()
    if client is None:
        return None
    response = _call(
        client.beta.messages.parse,
        output_format=schema,
        **_request_args(system, prompt, max_tokens),
    )
    if response is None:
        return None
    return response.parsed_output
