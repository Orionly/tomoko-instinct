"""Resilient Gemini REST client with transient retry/backoff, fallback models, and grounding cooldown."""

import json
import logging
import random
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Sequence, Tuple

log = logging.getLogger(__name__)

_RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504}
_NON_RETRYABLE_FAIL_FAST_CODES = {400, 401, 403}
_DEFAULT_FALLBACK_MODELS = ["gemini-3-flash-preview"]

_cooldown_lock = threading.Lock()
_grounding_cooldown_until: float = 0.0


class GeminiAPIError(RuntimeError):
    """Structured error raised when Gemini API calls fail across retries and fallbacks."""

    def __init__(self, code: Optional[int], status: str, message: str):
        self.code = code
        self.status = status
        self.message = message
        prefix = f"HTTP {code}" if code is not None else "NetworkError"
        if status:
            prefix = f"{prefix} {status}"
        super().__init__(f"{prefix}: {message}" if message else prefix)


def is_grounding_in_cooldown(now_ts: Optional[float] = None) -> bool:
    """Return True while Google Search Grounding is temporarily circuit-broken after a 429."""
    now = now_ts if now_ts is not None else time.time()
    with _cooldown_lock:
        return now < _grounding_cooldown_until


def grounding_cooldown_remaining_sec(now_ts: Optional[float] = None) -> int:
    """Return remaining grounding cooldown seconds (0 if active)."""
    now = now_ts if now_ts is not None else time.time()
    with _cooldown_lock:
        return max(0, int(_grounding_cooldown_until - now))


def mark_grounding_rate_limited(cooldown_sec: float = 3600.0) -> None:
    """Trip the Google Search Grounding circuit breaker after a 429 quota error."""
    global _grounding_cooldown_until
    until = time.time() + max(60.0, float(cooldown_sec))
    with _cooldown_lock:
        if until > _grounding_cooldown_until:
            _grounding_cooldown_until = until


def reset_grounding_cooldown() -> None:
    """Clear the grounding cooldown (primarily for diagnostics/tests)."""
    global _grounding_cooldown_until
    with _cooldown_lock:
        _grounding_cooldown_until = 0.0


def _extract_http_error_detail(err: urllib.error.HTTPError) -> Tuple[str, str]:
    """Read and parse Google API JSON error body if present."""
    status = ""
    message = str(err.reason or "")
    try:
        raw_body = err.read().decode("utf-8", errors="replace").strip()
        if raw_body:
            parsed = json.loads(raw_body)
            err_obj = parsed.get("error") if isinstance(parsed, dict) else None
            if isinstance(err_obj, dict):
                status = str(err_obj.get("status") or "")
                msg = str(err_obj.get("message") or "").strip()
                if msg:
                    message = msg
            else:
                message = raw_body[:240]
    except Exception:
        pass
    return status, message


def _extract_text_from_response(raw_resp: Dict[str, Any]) -> str:
    """Extract non-thought text parts from a generateContent response payload."""
    candidates = raw_resp.get("candidates") or []
    if not candidates:
        return ""
    parts = (candidates[0].get("content") or {}).get("parts") or []
    texts = [
        str(p.get("text") or "").strip()
        for p in parts
        if isinstance(p, dict) and p.get("text") and not p.get("thought")
    ]
    return "\n".join(t for t in texts if t).strip()


def _build_model_chain(primary_model: str, fallback_models: Optional[Sequence[str]]) -> List[str]:
    """Build deduplicated ordered model list [primary, ...fallbacks]."""
    chain: List[str] = []
    for m in [primary_model, *(fallback_models or _DEFAULT_FALLBACK_MODELS)]:
        name = str(m or "").strip()
        if name and name not in chain:
            chain.append(name)
    return chain


def generate_content_with_retry(
    *,
    api_key: str,
    model: str,
    contents_parts: List[Dict[str, Any]],
    generation_config: Optional[Dict[str, Any]] = None,
    tools: Optional[List[Dict[str, Any]]] = None,
    timeout: float = 90.0,
    fallback_models: Optional[Sequence[str]] = None,
    max_retries_per_model: int = 2,
    base_backoff_sec: float = 2.0,
    disable_25_thinking: bool = True,
    grounding_cooldown_sec: float = 3600.0,
) -> Tuple[Dict[str, Any], str, str]:
    """
    Execute Gemini generateContent with exponential backoff on transient errors (503/502/504/500/429)
    and automatic fallback to secondary Flash models when the primary model stays unavailable.

    Returns (raw_response_dict, extracted_text, model_used).
    """
    if not api_key:
        raise GeminiAPIError(None, "MISSING_KEY", "GEMINI_API_KEY not configured")

    uses_search_grounding = bool(
        tools and any(isinstance(t, dict) and "google_search" in t for t in tools)
    )
    if uses_search_grounding and is_grounding_in_cooldown():
        rem = grounding_cooldown_remaining_sec()
        raise GeminiAPIError(
            429,
            "RESOURCE_EXHAUSTED",
            f"Google Search Grounding in cooldown ({rem}s remaining after prior 429)",
        )

    models_to_try = _build_model_chain(model, fallback_models)
    last_err: Optional[Exception] = None

    for m_idx, candidate_model in enumerate(models_to_try):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{candidate_model}:generateContent?key={api_key}"

        payload: Dict[str, Any] = {"contents": [{"parts": contents_parts}]}
        if tools:
            payload["tools"] = tools

        if generation_config is not None or disable_25_thinking:
            cfg = dict(generation_config or {})
            if disable_25_thinking and "2.5" in candidate_model:
                cfg.setdefault("thinkingConfig", {"thinkingBudget": 0})
            elif disable_25_thinking and "gemini-3" in candidate_model:
                cfg.setdefault("thinkingConfig", {"thinkingLevel": "LOW"})
            else:
                cfg.pop("thinkingConfig", None)
            if cfg:
                payload["generationConfig"] = cfg

        body_bytes = json.dumps(payload).encode("utf-8")

        for attempt in range(max_retries_per_model + 1):
            req = urllib.request.Request(
                url, data=body_bytes, headers={"Content-Type": "application/json"}
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw_resp = json.loads(resp.read().decode("utf-8"))
                text = _extract_text_from_response(raw_resp)
                if m_idx > 0 or attempt > 0:
                    log.info(
                        "[GeminiClient] Succeeded on model=%s (attempt %d/%d).",
                        candidate_model,
                        attempt + 1,
                        max_retries_per_model + 1,
                    )
                return raw_resp, text, candidate_model

            except urllib.error.HTTPError as e:
                status, msg = _extract_http_error_detail(e)
                last_err = GeminiAPIError(e.code, status, msg)

                # Search Grounding 429 is a project/plan quota exhaustion: trip circuit breaker immediately.
                if uses_search_grounding and e.code == 429:
                    mark_grounding_rate_limited(grounding_cooldown_sec)
                    raise last_err

                if e.code in _NON_RETRYABLE_FAIL_FAST_CODES:
                    raise last_err

                # 404 (e.g. deprecated model): skip straight to next fallback model.
                if e.code == 404:
                    log.warning(
                        "[GeminiClient] Model %s unavailable (404: %s); trying fallback model.",
                        candidate_model,
                        msg[:120],
                    )
                    break

                if e.code in _RETRYABLE_HTTP_CODES and attempt < max_retries_per_model:
                    delay = base_backoff_sec * (2 ** attempt) + random.uniform(0.1, 0.6)
                    log.warning(
                        "[GeminiClient] %s on %s (attempt %d/%d) — retrying in %.1fs...",
                        last_err,
                        candidate_model,
                        attempt + 1,
                        max_retries_per_model + 1,
                        delay,
                    )
                    time.sleep(delay)
                    continue

                if m_idx < len(models_to_try) - 1:
                    log.warning(
                        "[GeminiClient] %s exhausted retries on %s — failing over to %s.",
                        last_err,
                        candidate_model,
                        models_to_try[m_idx + 1],
                    )
                break

            except Exception as e:
                last_err = GeminiAPIError(None, type(e).__name__, str(e))
                is_read_timeout = isinstance(e, TimeoutError) or "timed out" in str(e).lower()
                if not is_read_timeout and attempt < max_retries_per_model:
                    delay = base_backoff_sec * (2 ** attempt) + random.uniform(0.1, 0.6)
                    log.warning(
                        "[GeminiClient] Transient error on %s (%s, attempt %d/%d) — retrying in %.1fs...",
                        candidate_model,
                        last_err,
                        attempt + 1,
                        max_retries_per_model + 1,
                        delay,
                    )
                    time.sleep(delay)
                    continue

                if m_idx < len(models_to_try) - 1:
                    log.warning(
                        "[GeminiClient] %s on %s — failing over to %s.",
                        last_err,
                        candidate_model,
                        models_to_try[m_idx + 1],
                    )
                break

    if last_err is not None:
        raise last_err
    raise GeminiAPIError(None, "UNKNOWN", "Gemini request failed without error details")
