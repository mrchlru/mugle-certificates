"""Провайдер Apple Wallet через AddPass (generate → .pkpass)."""

from __future__ import annotations

import logging
from typing import Any

import httpx
from sqlalchemy.orm import Session

from bonus.addpass_payload import build_addpass_body
from bonus.config import Settings, get_settings
from bonus.models import Certificate, User
from bonus.wallet_payload import wallet_body_fingerprint
from bonus.wallet_provider import CreatePassResult, WalletProviderError

logger = logging.getLogger("bonus.addpass_provider")

ADDPASS_GENERATE_URL = "https://app.addpass.io/api/v1/generate"
USER_ERROR = "Не получилось подготовить карту, попробуйте позже"


class AddPassProvider:
    """AddPass API: выпуск подписанного .pkpass без своего сертификата Apple."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def create_pass(
        self,
        db: Session,
        certificate: Certificate,
        holder: User | None,
        *,
        base_url: str,
        show_balance: bool,
        notify_on_change: bool,
    ) -> CreatePassResult:
        del notify_on_change
        api_key = addpass_api_key(self._settings)
        if not api_key:
            raise WalletProviderError(USER_ERROR, status_code=401)
        body = build_addpass_body(
            db,
            certificate,
            holder,
            show_balance=show_balance,
            base_url=base_url,
        )
        payload_hash = wallet_body_fingerprint(body)
        pkpass = _generate_pkpass(api_key, body)
        serial = f"addpass-{certificate.id}-{payload_hash[:12]}"
        return CreatePassResult(
            serial=serial[:80],
            share_url="",
            google_save_url="",
            pkpass=pkpass,
            payload_hash=payload_hash,
        )

    def update_pass(
        self,
        db: Session,
        certificate: Certificate,
        holder: User | None,
        *,
        serial: str,
        base_url: str,
        show_balance: bool,
        notify_on_change: bool,
        payload_hash: str = "",
    ) -> tuple[bool, str]:
        """AddPass не обновляет уже установленные pass — только локальный хэш."""
        del serial, notify_on_change
        body = build_addpass_body(
            db,
            certificate,
            holder,
            show_balance=show_balance,
            base_url=base_url,
        )
        new_hash = wallet_body_fingerprint(body)
        if payload_hash and payload_hash == new_hash:
            return False, new_hash
        return False, new_hash

    def revoke_pass(self, serial: str) -> None:
        """У AddPass нет revoke API — только локальный кэш/запись."""
        del serial


def addpass_api_key(settings: Settings | None = None) -> str:
    """Ключ из окружения без префикса Bearer; пусто если не задан."""
    cfg = settings or get_settings()
    key = (cfg.addpass_api_key or "").strip()
    if key.lower().startswith("bearer "):
        key = key[7:].strip()
    return key


def addpass_ready(settings: Settings | None = None) -> bool:
    """Можно ли вызывать AddPass (ключ задан). Без ключа живых запросов нет."""
    return bool(addpass_api_key(settings))


def _generate_pkpass(api_key: str, body: dict[str, Any]) -> bytes:
    """POST generate → бинарный .pkpass; при ошибке — JSON error без утечки ключа."""
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/vnd.apple.pkpass",
    }
    try:
        with httpx.Client(timeout=45.0) as client:
            response = client.post(ADDPASS_GENERATE_URL, headers=headers, json=body)
    except httpx.HTTPError as exc:
        logger.warning("AddPass generate transport error: %s", type(exc).__name__)
        raise WalletProviderError(USER_ERROR) from exc
    if response.is_success:
        payload = response.content or b""
        if not payload:
            logger.warning("AddPass generate: empty pkpass body")
            raise WalletProviderError(USER_ERROR, status_code=response.status_code)
        return payload
    hint = _error_hint(response)
    logger.warning(
        "AddPass generate → HTTP %s%s",
        response.status_code,
        f" ({hint})" if hint else "",
    )
    raise WalletProviderError(
        USER_ERROR,
        status_code=response.status_code,
        quota_exceeded=response.status_code == 429,
        hint=hint,
    )


def _error_hint(response: httpx.Response) -> str:
    try:
        data = response.json()
    except Exception:
        return ""
    if not isinstance(data, dict):
        return ""
    for key in ("error", "message", "detail"):
        text = str(data.get(key) or "").strip()
        if text:
            return text[:160]
    return ""
