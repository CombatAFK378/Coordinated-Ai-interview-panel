"""The one place every LLM call goes through.

ARCHITECTURE §2 is explicit: "Every LLM call goes through one router module with
a fallback chain (primary -> secondary -> openrouter/free). Free model IDs rotate
without notice; never hardcode a single ID at a call site."

A call site names a *job* (fast vs reasoning) by passing the model id it wants,
and this module walks the fallback chain around it, retrying transient failures
(429 / 5xx) with exponential backoff and falling through to the next id on a hard
error.

Model ids may carry a provider prefix so one chain can span providers:

    ollama:gpt-oss:120b                 -> Ollama Cloud (paid plan)
    groq:openai/gpt-oss-120b            -> Groq        (fast, free-tier key pool)
    gemini:gemini-2.5-flash             -> Gemini
    openrouter:nvidia/nemotron-...:free -> OpenRouter
    nvidia/nemotron-...:free            -> OpenRouter  (default, no prefix)

All providers speak the OpenAI chat-completions shape, so the request/response
handling is identical; only the base URL and key differ. If a model's provider
has no key configured, that entry is skipped and the chain moves on.

The shared Redis token bucket for global rate limiting (ARCHITECTURE §8) is a
scaling concern for many concurrent interviews and lands with the storage layer;
Phase 2 runs one interview, so per-call retry/backoff is enough here.
"""
import logging
import threading
import time

import requests

from shared.config import get_settings

logger = logging.getLogger(__name__)

# Round-robin index across a pool of same-provider keys (e.g. several Groq keys
# from separate accounts, each with its own tokens-per-minute budget).
_key_lock = threading.Lock()
_key_idx = 0


def _next_key(keys: list[str]) -> str:
    global _key_idx
    if len(keys) == 1:
        return keys[0]
    with _key_lock:
        key = keys[_key_idx % len(keys)]
        _key_idx += 1
    return key


# A key the provider refuses (invalid, or the account is unpaid) fails every time, and
# finding that out again costs up to a second per call while the candidate waits. So it
# is rested, and tried again after a while in case the account was fixed.
REFUSED_REST_SECS = 300.0
_refused: dict[str, float] = {}      # key -> when it may be tried again


def _usable(keys: list[str]) -> list[str]:
    now = time.monotonic()
    return [k for k in keys if _refused.get(k, 0.0) <= now]


# provider name -> (chat-completions URL, Settings attribute holding the key)
# Google exposes an OpenAI-compatible endpoint, so Gemini plugs in like the others
# (same request/response shape, Bearer auth) — used for the reasoning model, which
# the free OpenRouter tiers can no longer serve reliably. Ollama Cloud has an OpenAI-
# compatible endpoint too; LLM_PRIMARY decides whether it or Groq goes first.
PROVIDERS = {
    "ollama": ("https://ollama.com/v1/chat/completions", "ollama_api_key"),
    "openrouter": ("https://openrouter.ai/api/v1/chat/completions", "openrouter_api_key"),
    "groq": ("https://api.groq.com/openai/v1/chat/completions", "groq_api_key"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", "gemini_api_key"),
}
DEFAULT_PROVIDER = "openrouter"

# Statuses worth retrying the *same* model on (transient); anything else means
# fall through to the next model in the chain.
_RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}
# The key itself is refused: 401 invalid, 402 payment required.
_REFUSED_STATUS = {401, 402}


class LLMError(Exception):
    """Raised when every model in the chain has failed."""


def chat(
    messages: list[dict],
    *,
    model: str | None = None,
    temperature: float = 0.7,
    max_tokens: int = 300,
    timeout: float = 30.0,
    retries: int = 2,
    reasoning_effort: str | None = None,
    use_fallback_chain: bool = True,
    fallbacks: list[str] | None = None,
) -> str:
    """Return the assistant message text for `messages`.

    `model` is the preferred id (defaults to the fast model); the fallback chain
    is appended after it — `fallbacks` if given, else the configured fast-path
    chain. Raises LLMError if all fail.

    `reasoning_effort` ("low"/"medium"/"high"/"none") caps how much a reasoning
    model thinks before answering. gpt-oss reasons by default, which with a tight
    max_tokens can eat the whole budget and return empty content — "low" keeps
    the fast path fast and non-empty. Other thinking models get thinking turned
    off instead (see `_effort_for`), so any model in the chain can serve the call.
    """
    settings = get_settings()
    primary = model or settings.llm_fast_model
    chain = [primary]
    if use_fallback_chain:
        chain += [m for m in (fallbacks if fallbacks is not None else settings.fallback_models)
                  if m != primary]

    last_err: Exception | None = None
    tried = rested = False
    for model_id in chain:
        provider, bare_model = _split(model_id)
        url, key_attr = PROVIDERS[provider]
        # Groq draws from a key pool (round-robin); other providers use one key.
        if provider == "groq":
            keys = settings.groq_keys
        else:
            k = getattr(settings, key_attr, "")
            keys = [k] if k else []
        if not keys:
            last_err = LLMError(f"no key for provider {provider!r} ({model_id})")
            logger.warning("skipping %s: no key configured", model_id)
            continue
        keys = _usable(keys)
        if not keys:
            rested = True
            continue
        tried = True

        effort = _effort_for(provider, bare_model, reasoning_effort)
        for attempt in range(retries + 1):
            api_key = _next_key(keys)   # rotate each attempt so a 429 retries on a fresh key
            try:
                return _call(
                    url, api_key, bare_model, messages,
                    temperature, max_tokens, timeout, effort,
                )
            except _Refused as e:
                last_err = e
                _refused[api_key] = time.monotonic() + REFUSED_REST_SECS
                keys = _usable(keys)
                logger.warning("LLM %s: %s refused key …%s (%s); not using it for %.0f min%s",
                               model_id, provider, api_key[-4:], e, REFUSED_REST_SECS / 60,
                               "" if keys else "; trying next in chain")
                if not keys:
                    break
            except _Transient as e:
                last_err = e
                if attempt == retries:   # out of retries: on to the next model, no wait
                    logger.warning("LLM %s transient error (%s); trying next in chain",
                                   model_id, e)
                    break
                # The next attempt rotates to a fresh key in a pool: no need to wait
                # out this key's limit. Back off only once every key has been tried.
                fresh_key = len(keys) > 1 and (attempt + 1) % len(keys) != 0
                backoff = 0.0 if fresh_key else min(0.5 * (2 ** attempt), 4.0)
                logger.warning(
                    "LLM %s transient error (%s); retry %d/%d in %.1fs",
                    model_id, e, attempt + 1, retries, backoff,
                )
                time.sleep(backoff)
            except Exception as e:  # hard error — stop retrying this model
                last_err = e
                logger.warning("LLM %s failed (%s); trying next in chain", model_id, e)
                break

    if rested and not tried and not use_fallback_chain:
        raise LLMError(f"{primary}: the provider recently refused its key")   # caller has its own chain
    if rested and not tried:     # every key is resting: better to ask again than give up
        _refused.clear()
        return chat(messages, model=model, temperature=temperature, max_tokens=max_tokens,
                    timeout=timeout, retries=retries, reasoning_effort=reasoning_effort,
                    use_fallback_chain=use_fallback_chain, fallbacks=fallbacks)
    raise LLMError(f"all models failed; last error: {last_err}")


def see(
    prompt: str,
    image_url: str,
    *,
    model: str | None = None,
    max_tokens: int = 220,
    temperature: float = 0.3,
    timeout: float = 40.0,
    retries: int = 1,
) -> str:
    """Vision call (§8 coding round): assess an image. `image_url` is a data: URI
    (or URL). Tries a chain of VISION-capable models (text models can't see, so the
    normal text fallback chain is bypassed) — free vision tiers 429 often, so we
    fall through to the next one before giving up. Caller degrades gracefully."""
    settings = get_settings()
    primary = model or settings.llm_vision_model
    chain, seen = [], set()
    for m in [primary, *settings.vision_fallbacks]:   # dedupe, keep order
        if m and m not in seen:
            seen.add(m)
            chain.append(m)
    messages = [{"role": "user", "content": [
        {"type": "text", "text": prompt},
        {"type": "image_url", "image_url": {"url": image_url}},
    ]}]
    last: Exception | None = None
    for m in chain:
        try:
            return chat(messages, model=m, max_tokens=max_tokens, temperature=temperature,
                        timeout=timeout, retries=retries, use_fallback_chain=False)
        except Exception as e:
            last = e
            logger.warning("vision model %s failed (%s); trying next", m, e)
    raise LLMError(f"all vision models failed; last error: {last}")


def complete_with_tools(
    messages: list[dict],
    tools: list[dict],
    *,
    model: str | None = None,
    temperature: float = 0.3,
    max_tokens: int = 400,
    timeout: float = 30.0,
    retries: int = 2,
) -> dict:
    """Like chat(), but offers `tools` and returns the assistant message dict
    (which may carry `tool_calls`). Single model + key rotation, no fallback
    chain — used for the Orchestrator's override tool (§7)."""
    settings = get_settings()
    model_id = model or settings.llm_fast_model
    provider, bare_model = _split(model_id)
    url, key_attr = PROVIDERS[provider]
    keys = settings.groq_keys if provider == "groq" else (
        [getattr(settings, key_attr, "")] if getattr(settings, key_attr, "") else [])
    if not keys:
        raise LLMError(f"no key for provider {provider!r}")

    last_err: Exception | None = None
    for attempt in range(retries + 1):
        api_key = _next_key(keys)
        try:
            resp = requests.post(
                url,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={"model": bare_model, "messages": messages, "temperature": temperature,
                      "max_tokens": max_tokens, "tools": tools, "tool_choice": "auto"},
                timeout=timeout,
            )
            if resp.status_code in _RETRYABLE_STATUS:
                raise _Transient(f"HTTP {resp.status_code}")
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, dict) and data.get("error"):
                raise _Transient(str(data["error"])[:120])
            return data["choices"][0]["message"]
        except _Transient as e:
            last_err = e
            time.sleep(min(0.5 * (2 ** attempt), 4.0))
        except Exception as e:
            last_err = e
            break
    raise LLMError(f"tool completion failed: {last_err}")


def _split(model_id: str) -> tuple[str, str]:
    """('groq:openai/gpt-oss-120b') -> ('groq', 'openai/gpt-oss-120b').

    Splits only on a recognised provider prefix; otherwise the whole string is
    the model on the default provider (so 'nvidia/foo:free' stays intact).
    """
    if ":" in model_id:
        prefix, rest = model_id.split(":", 1)
        if prefix in PROVIDERS:
            return prefix, rest
    return DEFAULT_PROVIDER, model_id


def _effort_for(provider: str, model_id: str, reasoning_effort: str | None) -> str | None:
    """The reasoning_effort actually sent for this model, or None to omit it.

    Thinking tokens count against max_tokens. gpt-oss always reasons, so the
    caller's effort ("low") just caps it. Gemini 2.5 and Ollama's thinking models
    (MiniMax, GLM) think by default and truncate the JSON or the spoken line, so
    whenever a caller asks for an effort they get thinking turned OFF. Other
    models have no such knob, so it's dropped rather than erroring.
    """
    if not reasoning_effort:
        return None
    if "gpt-oss" in model_id:
        return reasoning_effort
    if provider == "ollama" or model_id.startswith("gemini-2.5"):
        return "none"
    return None


class _Refused(Exception):
    """The provider rejected the key itself, not the request."""


class _Transient(Exception):
    """Internal marker for a retryable failure."""


def _call(
    url: str,
    api_key: str,
    model_id: str,
    messages: list[dict],
    temperature: float,
    max_tokens: int,
    timeout: float,
    reasoning_effort: str | None = None,
) -> str:
    body = {
        "model": model_id,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    # Already resolved per model by _effort_for (None = the model has no knob).
    if reasoning_effort:
        body["reasoning_effort"] = reasoning_effort

    resp = requests.post(
        url,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json=body,
        timeout=timeout,
    )
    if resp.status_code in _RETRYABLE_STATUS:
        raise _Transient(f"HTTP {resp.status_code}")
    if resp.status_code in _REFUSED_STATUS:
        raise _Refused(f"HTTP {resp.status_code}")
    resp.raise_for_status()

    data = resp.json()
    # Some providers return HTTP 200 with an error object in the body (e.g. an
    # upstream capacity error). Treat capacity/5xx as transient so we retry.
    if isinstance(data, dict) and data.get("error"):
        err = data["error"] if isinstance(data["error"], dict) else {"message": data["error"]}
        msg = str(err.get("message", err))
        code = err.get("code")
        transient = code in (408, 425, 429, 500, 502, 503, 504) or any(
            k in msg.lower()
            for k in ("overload", "exhaust", "temporarily", "rate limit", "timeout", "capacity")
        )
        if transient:
            raise _Transient(f"upstream: {msg[:120]}")
        raise ValueError(f"LLM error: {msg[:160]}")

    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as e:
        raise ValueError(f"unexpected LLM response shape: {data}") from e
    if not content:  # some models return null/empty content on a refusal/error
        raise ValueError("empty content from model")
    return content.strip()
