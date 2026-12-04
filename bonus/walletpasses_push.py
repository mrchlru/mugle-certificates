"""Push обновлений в Wallet Passes (Android), опционально с API-ключом."""

from __future__ import annotations

import logging
import time

import httpx

from bonus.config import get_settings

logger = logging.getLogger("bonus.walletpasses_push")

_PUSH_URL = "https://walletpasses.appspot.com/api/v1/push"
_MAX_RETRIES = 3
_DEFAULT_RETRY_AFTER_SEC = 1.0
# Не блокируем воркер на часы из публичного Retry-After.
_MAX_RETRY_AFTER_SEC = 5.0


def push_android_tokens(*, pass_type: str, push_tokens: list[str]) -> int:
    """Шлёт push в Wallet Passes API. Возвращает число токенов в успешном запросе."""
    cleaned_type = (pass_type or "").strip()
    tokens = _unique_tokens(push_tokens)
    if not cleaned_type or not tokens:
        return 0
    payload = {
        "passTypeIdentifier": cleaned_type,
        "pushTokens": tokens,
    }
    headers = _auth_headers()
    for attempt in range(_MAX_RETRIES):
        try:
            with httpx.Client(timeout=15.0) as client:
                response = client.post(_PUSH_URL, json=payload, headers=headers or None)
        except Exception:
            logger.exception(
                "Wallet Passes push transport error type=%s tokens=%s",
                cleaned_type,
                len(tokens),
            )
            return 0
        if response.status_code == 200:
            return len(tokens)
        if response.status_code == 429:
            wait = _retry_after_seconds(response)
            logger.warning(
                "Wallet Passes rate limit, wait=%.1fs attempt=%s has_key=%s",
                wait,
                attempt + 1,
                bool(headers),
            )
            time.sleep(wait)
            continue
        logger.warning(
            "Wallet Passes push HTTP %s body=%s has_key=%s",
            response.status_code,
            (response.text or "")[:160],
            bool(headers),
        )
        return 0
    return 0


def _auth_headers() -> dict[str, str]:
    """Authorization с API-ключом Wallet Passes, если задан в env."""
    key = (get_settings().walletpasses_api_key or "").strip()
    if not key:
        return {}
    return {"Authorization": key}


def _unique_tokens(push_tokens: list[str]) -> list[str]:
    """Убирает пустые и дубли, сохраняет порядок."""
    seen: set[str] = set()
    result: list[str] = []
    for raw in push_tokens:
        token = (raw or "").strip()
        if not token or token in seen:
            continue
        seen.add(token)
        result.append(token)
    return result


def _retry_after_seconds(response: httpx.Response) -> float:
    """Секунды ожидания из Retry-After, с потолком для воркера."""
    raw = (response.headers.get("Retry-After") or "").strip()
    if not raw:
        return _DEFAULT_RETRY_AFTER_SEC
    try:
        wait = float(raw)
    except ValueError:
        return _DEFAULT_RETRY_AFTER_SEC
    return min(_MAX_RETRY_AFTER_SEC, max(_DEFAULT_RETRY_AFTER_SEC, wait))
