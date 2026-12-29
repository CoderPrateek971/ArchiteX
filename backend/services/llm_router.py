import ast
import concurrent.futures
import json
import logging
import os
import re
import sys
from pathlib import Path

# Ensure packaging alias for environments where pip has vendored packaging
try:
    import packaging
except ImportError:
    try:
        import pip._vendor.packaging as pkg
        from pip._vendor.packaging import version
        sys.modules["packaging"] = pkg
        sys.modules["packaging.version"] = version
    except Exception:
        pass

from dotenv import load_dotenv

ENV_FILE = Path(__file__).resolve().parent.parent / ".env"
if ENV_FILE.exists():
    load_dotenv(dotenv_path=ENV_FILE)
load_dotenv()

LITELLM_AVAILABLE = False
try:
    import litellm
    from litellm import completion
    from litellm.exceptions import (
        APIConnectionError,
        APIError,
        BadRequestError,
        NotFoundError,
        RateLimitError,
        ServiceUnavailableError,
        Timeout,
    )
    litellm.telemetry = False
    litellm.suppress_debug_info = True
    LITELLM_AVAILABLE = True
except Exception:
except Exception:
    completion = None
    APIConnectionError = Exception
    APIError = Exception
    BadRequestError = Exception
    NotFoundError = Exception
    RateLimitError = Exception
    ServiceUnavailableError = Exception
    Timeout = Exception

logger = logging.getLogger(__name__)

# Fallback defaults used only when dynamic model discovery is unavailable or offline
DEFAULT_GEMINI_PRIMARY = "gemini/gemini-3-flash-preview"
DEFAULT_GEMINI_FALLBACK = "gemini/gemini-3.5-flash"

_RETRYABLE_ERRORS = (
    RateLimitError,
    APIError,
    APIConnectionError,
    ServiceUnavailableError,
    Timeout,
    NotFoundError,
    BadRequestError,
    ValueError,
)

_DISCOVERED_GEMINI_CACHE: dict[str, tuple[str, str]] = {}


def _sync_env_keys() -> None:
    """Keep GEMINI_API_KEY and GOOGLE_API_KEY synchronized from .env/environ."""
    if ENV_FILE.exists():
        load_dotenv(dotenv_path=ENV_FILE, override=False)
    gemini_key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    if gemini_key and not gemini_key.startswith("your-"):
        os.environ["GEMINI_API_KEY"] = gemini_key
        os.environ["GOOGLE_API_KEY"] = gemini_key


def _discover_gemini_models(api_key: str) -> tuple[str, str]:
    """Query Google's models endpoint once per key to pick active flash/pro models dynamically."""
    if api_key in _DISCOVERED_GEMINI_CACHE:
        return _DISCOVERED_GEMINI_CACHE[api_key]

    try:
        import httpx

        resp = httpx.get(
            "https://generativelanguage.googleapis.com/v1beta/models",
            params={"key": api_key},
            timeout=2.5,
        )
        if resp.status_code == 200:
            names = [
                m.get("name", "").removeprefix("models/")
                for m in resp.json().get("models", [])
                if "generateContent" in m.get("supportedGenerationMethods", [])
            ]
            # Prefer modern flash preview / numbered flash models over legacy/image/tts variants
            flash_candidates = [
                f"gemini/{n}"
                for n in names
                if "flash" in n
                and not any(skip in n for skip in ("image", "tts", "audio", "lite", "live", "latest", "1.5", "2.0", "2.5"))
            ]
            if len(flash_candidates) >= 2:
                pair = (flash_candidates[0], flash_candidates[1])
                _DISCOVERED_GEMINI_CACHE[api_key] = pair
                return pair
            if len(flash_candidates) == 1:
                pair = (flash_candidates[0], DEFAULT_GEMINI_FALLBACK)
                _DISCOVERED_GEMINI_CACHE[api_key] = pair
                return pair
    except Exception:
        pass

    return DEFAULT_GEMINI_PRIMARY, DEFAULT_GEMINI_FALLBACK


def _is_placeholder(val: str, prefixes: tuple[str, ...]) -> bool:
    clean = val.strip()
    return not clean or any(clean.lower().startswith(p) for p in prefixes)


def _resolve_models() -> tuple[str, str]:
    _sync_env_keys()
    gemini_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    openai_key = (os.getenv("OPENAI_API_KEY") or "").strip()
    has_gemini = not _is_placeholder(gemini_key, ("your-",))
    has_openai = not _is_placeholder(openai_key, ("sk-your",))

    primary = (os.getenv("PRIMARY_LLM_MODEL") or "").strip()
    fallback = (os.getenv("FALLBACK_LLM_MODEL") or "").strip()

    # Support explicit comma-separated fallback chain via LLM_FALLBACK_CHAIN
    chain_env = [m.strip() for m in (os.getenv("LLM_FALLBACK_CHAIN") or "").split(",") if m.strip()]
    if not fallback and chain_env:
        fallback = chain_env[0]

    # Auto-resolve when model is unset, points to retired 1.5 models, or gpt-* without an OpenAI key
    is_legacy_gemini = "gemini-1.5-" in primary
    if not primary or is_legacy_gemini or ("gpt" in primary and not has_openai and has_gemini):
        if has_gemini:
            disc_primary, disc_fallback = _discover_gemini_models(gemini_key)
            primary = disc_primary
            if not fallback or "gemini-1.5-" in fallback:
                fallback = disc_fallback
        elif has_openai:
            primary = "gpt-4o"

    if not fallback or "gemini-1.5-" in fallback or fallback == primary:
        if has_gemini:
            _, disc_fallback = _discover_gemini_models(gemini_key)
            fallback = disc_fallback if disc_fallback != primary else DEFAULT_GEMINI_FALLBACK
        else:
            fallback = DEFAULT_GEMINI_FALLBACK

    return primary or DEFAULT_GEMINI_PRIMARY, fallback


PRIMARY_MODEL, FALLBACK_MODEL = _resolve_models()


def generate_completion(
    prompt: str,
    *,
    system: Optional[str] = None,
    task_type: Optional[TaskType] = None,
    strategy: OptimizationStrategy = OptimizationStrategy.BALANCED,
    json_mode: bool = False,
) -> dict:
    """Call the primary model, then fall back if it fails, returns empty, or is rate-limited."""
    primary, fallback = _resolve_models()

    messages: list[dict] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})

    try:
        response = _complete(primary, messages, json_mode=json_mode)
        return _unpack(response, primary, fallback_used=False)
    except _RETRYABLE_ERRORS as exc:
        logger.warning(
            "Primary model %s failed (%s). Falling back to %s.",
            primary,
            type(exc).__name__,
            fallback,
        )
        # If primary was a stale Gemini model name, try discovering active models dynamically once
        gemini_key = (os.getenv("GEMINI_API_KEY") or "").strip()
        if isinstance(exc, NotFoundError) and gemini_key and not gemini_key.startswith("your-"):
            _DISCOVERED_GEMINI_CACHE.pop(gemini_key, None)
            disc_primary, disc_fallback = _discover_gemini_models(gemini_key)
            if disc_primary not in (primary, fallback):
                fallback = disc_primary
            elif disc_fallback != primary:
                fallback = disc_fallback

        response = _complete(fallback, messages, json_mode=json_mode)
        return _unpack(response, fallback, fallback_used=True)


def _complete(model: str, messages: list[dict], json_mode: bool = False):
    if completion is None:
        raise RuntimeError("LiteLLM is not installed or available.")
    kwargs: dict = {"model": model, "messages": messages}
    if json_mode:
        kwargs["response_format"] = {"type": "json_object"}
        try:
            res = completion(**kwargs)
            content = res.choices[0].message.content or ""
            if not content.strip():
                raise ValueError(f"Empty response from {model} in json_mode")
            return res
        except _RETRYABLE_ERRORS:
            raise
        except Exception:
            logger.info("JSON response_format unsupported for %s; retrying without it.", model)
            kwargs.pop("response_format", None)

    res = completion(**kwargs)
    content = res.choices[0].message.content or ""
    if not content.strip():
        raise ValueError(f"Empty response from {model}")
    return res


def _unpack(response, model: str, fallback_used: bool) -> dict:
    content = response.choices[0].message.content or ""
    return {
        "content": resp.content,
        "model": resp.model,
        "fallback_used": resp.fallback_used,
    }
