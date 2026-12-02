"""Сменный провайдер выпуска и обновления pass."""

from __future__ import annotations

import base64
import logging
from dataclasses import dataclass
from typing import Any, Protocol

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from bonus.apple_wallet import build_pkpass
from bonus.config import Settings, get_settings
from bonus.app_settings import set_wallet_branding_degraded, wallet_branding_degraded
from bonus.audit import write_audit
from bonus.models import AuditAction, Certificate, User
from bonus.wallet_payload import build_walletwallet_body, wallet_body_fingerprint

logger = logging.getLogger("bonus.wallet_provider")

WALLETWALLET_API = "https://api.walletwallet.dev"
USER_ERROR = "Не получилось подготовить карту, попробуйте позже"


@dataclass(frozen=True)
class CreatePassResult:
    """Ответ провайдера после создания pass."""

    serial: str
    share_url: str
    google_save_url: str
    pkpass: bytes
    payload_hash: str = ""
    auth_token: str = ""


class WalletProviderError(Exception):
    """Ошибка провайдера без утечки данных карты."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 0,
        quota_exceeded: bool = False,
        hint: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.quota_exceeded = quota_exceeded
        self.hint = (hint or "").strip()[:200]


class WalletProvider(Protocol):
    """Интерфейс провайдера pass."""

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
        """Выпускает pass и возвращает pkpass и метаданные."""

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
    ) -> tuple[bool, str]:
        """Обновляет pass; (изменилось, хэш отправленного тела)."""

    def revoke_pass(self, serial: str) -> None:
        """Отзывает pass по serial."""


def get_wallet_provider(
    settings: Settings | None = None,
    db: Session | None = None,
) -> WalletProvider:
    """Выбирает провайдер по активному источнику (настройки + ключи)."""
    from bonus.addpass_provider import AddPassProvider
    from bonus.wallet_sources import WalletSource, resolve_active_wallet_source

    cfg = settings or get_settings()
    source = resolve_active_wallet_source(db, cfg)
    if source is WalletSource.addpass:
        return AddPassProvider(cfg)
    if source is WalletSource.local:
        return LocalPkpassProvider(cfg)
    return WalletWalletProvider(cfg)


def wallet_provider_ready(
    settings: Settings | None = None,
    db: Session | None = None,
) -> bool:
    """Есть ли готовый генератор pass (ключ/сертификат)."""
    from bonus.wallet_sources import resolve_active_wallet_source

    return resolve_active_wallet_source(db, settings) is not None


def wallet_provider_diagnostics(db: Session | None = None) -> dict[str, bool | str]:
    """Для админки: без значений секретов."""
    from bonus.addpass_provider import addpass_api_key
    from bonus.wallet_sources import (
        WalletSource,
        addpass_key_ready,
        local_wallet_ready,
        resolve_active_wallet_source,
        walletwallet_key_ready,
    )

    settings = get_settings()
    ww_key = _normalize_api_key(settings.walletwallet_api_key)
    addpass_key = addpass_api_key(settings)
    active = resolve_active_wallet_source(db, settings)
    preferred = ""
    local_on = False
    if db is not None:
        from bonus.app_settings import get_app_settings

        row = get_app_settings(db)
        preferred = (row.wallet_source or "").strip()
        local_on = bool(getattr(row, "local_wallet_enabled", False))
    return {
        "provider": active.value if active is not None else "none",
        "preferred_source": preferred or (settings.wallet_provider or "local"),
        "walletwallet_enabled": bool(db is not None and _db_walletwallet_enabled(db)),
        "addpass_enabled": bool(db is not None and _db_addpass_enabled(db)),
        "local_enabled": local_on,
        "key_configured": bool(ww_key),
        "key_prefix_ok": ww_key.startswith("ww_live_"),
        "walletwallet_ready": walletwallet_key_ready(settings),
        "addpass_key_configured": bool(addpass_key),
        "addpass_ready": addpass_key_ready(settings),
        "local_ready": local_wallet_ready(settings),
        "branding_pro_degraded": wallet_branding_degraded(db) if db is not None else False,
        "active_is_addpass": active is WalletSource.addpass,
        "active_is_walletwallet": active is WalletSource.walletwallet,
        "active_is_local": active is WalletSource.local,
    }


def log_wallet_provider_status() -> None:
    """Сообщение при старте приложения (без значений ключей)."""
    from bonus.wallet_sources import WalletSource, resolve_active_wallet_source

    settings = get_settings()
    active = resolve_active_wallet_source(None, settings)
    if active is WalletSource.local:
        print("Teams Bonus: Wallet local pkpass OK", flush=True)
        return
    if active is WalletSource.addpass:
        print("Teams Bonus: AddPass провайдер готов (ключ задан)", flush=True)
        return
    if active is WalletSource.walletwallet:
        print("Teams Bonus: WalletWallet провайдер готов", flush=True)
        return
    ww = bool(_normalize_api_key(settings.walletwallet_api_key))
    from bonus.addpass_provider import addpass_api_key

    ap = bool(addpass_api_key(settings))
    if not ww and not ap:
        print(
            "Teams Bonus: Wallet выключен — задайте WALLETWALLET_API_KEY или ADDPASS_API_KEY",
            flush=True,
        )
        return
    print(
        "Teams Bonus: ключи Wallet есть, включите генератор в Настройках HR",
        flush=True,
    )


def _db_walletwallet_enabled(db: Session) -> bool:
    from bonus.app_settings import wallet_enabled

    return wallet_enabled(db)


def _db_addpass_enabled(db: Session) -> bool:
    from bonus.app_settings import addpass_enabled

    return addpass_enabled(db)


class WalletWalletProvider:
    """WalletWallet API."""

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
        data, payload_hash = _post_passes(
            db,
            certificate,
            holder,
            base_url=base_url,
            show_balance=show_balance,
            notify_on_change=notify_on_change,
        )
        serial = str(data.get("serialNumber") or "").strip()
        share = str(data.get("shareUrl") or "").strip()
        google = str(data.get("googleSaveUrl") or "").strip()
        raw_b64 = _apple_pass_b64(data.get("applePass"))
        if not serial:
            raise WalletProviderError(USER_ERROR)
        if not raw_b64:
            if share:
                return CreatePassResult(
                    serial=serial,
                    share_url=share,
                    google_save_url=google,
                    pkpass=b"",
                    payload_hash=payload_hash,
                )
            raise WalletProviderError(USER_ERROR)
        try:
            pkpass = _decode_pkpass_bytes(raw_b64)
        except Exception as exc:
            logger.warning("WalletWallet applePass decode failed: %s", type(exc).__name__)
            if share:
                return CreatePassResult(
                    serial=serial,
                    share_url=share,
                    google_save_url=google,
                    pkpass=b"",
                    payload_hash=payload_hash,
                )
            raise WalletProviderError(USER_ERROR) from exc
        return CreatePassResult(
            serial=serial,
            share_url=share,
            google_save_url=google,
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
        path = f"/api/passes/{serial}"
        data, new_hash = _put_pass(
            db,
            certificate,
            holder,
            path=path,
            base_url=base_url,
            show_balance=show_balance,
            notify_on_change=notify_on_change,
            known_hash=payload_hash,
        )
        if not data:
            return False, new_hash
        return (not bool(data.get("unchanged")), new_hash)

    def revoke_pass(self, serial: str) -> None:
        cleaned = (serial or "").strip()
        if not cleaned:
            return
        _delete(f"/api/passes/{cleaned}")


class LocalPkpassProvider:
    """Своя подпись Apple Pass Type ID + PassKit web service / APNs."""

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
        import secrets

        from bonus.models import WalletPass

        serial = (certificate.public_number or str(certificate.id))[:80]
        existing = db.scalar(
            select(WalletPass).where(WalletPass.certificate_id == certificate.id)
        )
        auth_token = (existing.auth_token if existing is not None else "") or ""
        auth_token = auth_token.strip() or secrets.token_urlsafe(24)
        payload = build_pkpass(
            certificate,
            holder,
            base_url=base_url,
            auth_token=auth_token,
            show_balance=show_balance,
        )
        if not payload:
            raise WalletProviderError(USER_ERROR)
        payload_hash = _local_payload_hash(payload, self._settings)
        return CreatePassResult(
            serial=serial,
            share_url="",
            google_save_url="",
            pkpass=payload,
            payload_hash=payload_hash,
            auth_token=auth_token,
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
        from bonus.apns_pass import push_pass_update
        from bonus.models import WalletPass
        from bonus.wallet_cache import save_cached_pkpass
        from bonus.wallet_service import _store_wallet_pass_row

        existing = db.scalar(
            select(WalletPass).where(WalletPass.certificate_id == certificate.id)
        )
        auth_token = (existing.auth_token if existing is not None else "") or ""
        if not auth_token.strip():
            import secrets

            auth_token = secrets.token_urlsafe(24)
        payload = build_pkpass(
            certificate,
            holder,
            base_url=base_url,
            auth_token=auth_token,
            show_balance=show_balance,
        )
        if not payload:
            raise WalletProviderError(USER_ERROR)
        new_hash = _local_payload_hash(payload, self._settings)
        if payload_hash and payload_hash == new_hash:
            return False, new_hash
        created = CreatePassResult(
            serial=(serial or certificate.public_number or str(certificate.id))[:80],
            share_url="",
            google_save_url="",
            pkpass=payload,
            payload_hash=new_hash,
            auth_token=auth_token,
        )
        _store_wallet_pass_row(db, certificate.id, created)
        if created.pkpass:
            save_cached_pkpass(certificate.id, created.pkpass)
        db.commit()
        if notify_on_change:
            push_pass_update(db, serial=created.serial, settings=self._settings)
        return True, new_hash

    def revoke_pass(self, serial: str) -> None:
        del serial


def _local_payload_hash(payload: bytes, settings: Settings) -> str:
    """Хэш .pkpass с префиксом WALLET_ASSET_VERSION (≤64 символа)."""
    import hashlib

    ver = (settings.wallet_asset_version or "1").strip()[:4] or "1"
    digest = hashlib.sha256(payload).hexdigest()
    return f"{ver}-{digest}"[:64]


def local_payload_hash_prefix(settings: Settings | None = None) -> str:
    """Префикс хэша текущей версии ассетов — для форс-пересборки."""
    cfg = settings or get_settings()
    ver = (cfg.wallet_asset_version or "1").strip()[:4] or "1"
    return f"{ver}-"


def _apple_pass_b64(raw: object) -> str:
    """Тело applePass из JSON: только строка base64."""
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("ascii", errors="ignore").strip()
    if not isinstance(raw, str):
        return ""
    return raw.strip()


def _decode_pkpass_bytes(raw_b64: str) -> bytes:
    """Декодирует applePass: обычный и urlsafe base64."""
    cleaned = "".join(raw_b64.split())
    try:
        return base64.b64decode(cleaned, validate=True)
    except Exception:
        padded = cleaned + "=" * (-len(cleaned) % 4)
        return base64.urlsafe_b64decode(padded)


def _post_passes(
    db: Session,
    certificate: Certificate,
    holder: User | None,
    *,
    base_url: str,
    show_balance: bool,
    notify_on_change: bool,
) -> tuple[dict[str, Any], str]:
    """POST /api/passes с откатом Pro-полей при 403."""
    kwargs = dict(
        db=db,
        certificate=certificate,
        holder=holder,
        base_url=base_url,
        show_balance=show_balance,
        notify_on_change=notify_on_change,
    )
    body = build_walletwallet_body(**kwargs, branding_pro=True)
    try:
        data = _post_json("/api/passes", body)
        _clear_branding_degraded(db)
        return data, wallet_body_fingerprint(body)
    except WalletProviderError as exc:
        if exc.status_code != 403:
            raise
        logger.warning("WalletWallet POST /api/passes Pro → 403, fallback без logoURL/stripURL/color")
        _record_branding_fallback(db)
        body = build_walletwallet_body(**kwargs, branding_pro=False)
        data = _post_json("/api/passes", body)
        return data, wallet_body_fingerprint(body)


def _put_pass(
    db: Session,
    certificate: Certificate,
    holder: User | None,
    *,
    path: str,
    base_url: str,
    show_balance: bool,
    notify_on_change: bool,
    known_hash: str = "",
) -> tuple[dict[str, Any], str]:
    """PUT /api/passes/<serial> с откатом Pro-полей при 403."""
    kwargs = dict(
        db=db,
        certificate=certificate,
        holder=holder,
        base_url=base_url,
        show_balance=show_balance,
        notify_on_change=notify_on_change,
    )
    body = build_walletwallet_body(**kwargs, branding_pro=True)
    fingerprint = wallet_body_fingerprint(body)
    if known_hash and known_hash == fingerprint:
        return {}, fingerprint
    try:
        data = _put_json(path, body)
        _clear_branding_degraded(db)
        return data, fingerprint
    except WalletProviderError as exc:
        if exc.status_code != 403:
            raise
        logger.warning("WalletWallet PUT %s Pro → 403, fallback без logoURL/stripURL/color", path)
        _record_branding_fallback(db)
        body = build_walletwallet_body(**kwargs, branding_pro=False)
        fingerprint = wallet_body_fingerprint(body)
        if known_hash and known_hash == fingerprint:
            return {}, fingerprint
        data = _put_json(path, body)
        return data, fingerprint


def _record_branding_fallback(db: Session) -> None:
    """Помечает пилот как работающий без тарифа Pro."""
    set_wallet_branding_degraded(db, True)
    write_audit(
        db,
        actor=None,
        action=AuditAction.wallet_settings,
        summary="Wallet: брендинг Pro недоступен",
        target_type="app_settings",
        target_id=1,
        detail="Wallet работает без брендинга: нужен тариф Pro",
    )


def _clear_branding_degraded(db: Session) -> None:
    """Сбрасывает предупреждение после успешного Pro-запроса."""
    if wallet_branding_degraded(db):
        set_wallet_branding_degraded(db, False)


def _normalize_api_key(raw: str) -> str:
    """Ключ без Bearer; дописывает ww_live_ если передали только 32 hex."""
    key = (raw or "").strip()
    if not key:
        return ""
    if key.lower().startswith("bearer "):
        key = key[7:].strip()
    if not key.startswith("ww_live_"):
        compact = key.replace("-", "")
        if len(compact) == 32 and all(ch in "0123456789abcdefABCDEF" for ch in compact):
            key = f"ww_live_{compact.lower()}"
    return key


def _auth_header(settings: Settings) -> str:
    key = _normalize_api_key(settings.walletwallet_api_key)
    if not key:
        raise WalletProviderError(USER_ERROR, status_code=401)
    return f"Bearer {key}"


def _log_api_error(method: str, path: str, status: int, hint: str = "") -> None:
    if hint:
        logger.warning("WalletWallet %s %s → HTTP %s (%s)", method, path, status, hint)
    else:
        logger.warning("WalletWallet %s %s → HTTP %s", method, path, status)


def _handle_response(response: httpx.Response, method: str, path: str) -> dict[str, Any]:
    status = response.status_code
    if status < 400:
        if not response.content:
            return {}
        try:
            data = response.json()
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}
    hint = _response_error_hint(response)
    _log_api_error(method, path, status, hint)
    quota = status == 429
    if status in {400, 401, 403, 404, 429, 500}:
        raise WalletProviderError(
            USER_ERROR,
            status_code=status,
            quota_exceeded=quota,
            hint=hint,
        )
    raise WalletProviderError(
        USER_ERROR,
        status_code=status,
        quota_exceeded=quota,
        hint=hint,
    )


def _response_error_hint(response: httpx.Response) -> str:
    """Краткая подсказка из JSON ошибки без тела pass."""
    try:
        data = response.json()
        if isinstance(data, dict):
            for key in ("error", "message", "detail"):
                text = str(data.get(key) or "").strip()
                if text:
                    return text[:160]
    except Exception:
        pass
    return ""


def _post_json(path: str, body: dict[str, Any]) -> dict[str, Any]:
    settings = get_settings()
    headers = {
        "Authorization": _auth_header(settings),
        "Content-Type": "application/json",
    }
    url = f"{WALLETWALLET_API}{path}"
    try:
        with httpx.Client(timeout=45.0) as client:
            response = client.post(url, headers=headers, json=body)
    except httpx.HTTPError as exc:
        logger.warning("WalletWallet POST %s transport error: %s", path, type(exc).__name__)
        raise WalletProviderError(USER_ERROR) from exc
    return _handle_response(response, "POST", path)


def _put_json(path: str, body: dict[str, Any]) -> dict[str, Any]:
    settings = get_settings()
    headers = {
        "Authorization": _auth_header(settings),
        "Content-Type": "application/json",
    }
    url = f"{WALLETWALLET_API}{path}"
    try:
        with httpx.Client(timeout=45.0) as client:
            response = client.put(url, headers=headers, json=body)
    except httpx.HTTPError as exc:
        logger.warning("WalletWallet PUT %s transport error: %s", path, type(exc).__name__)
        raise WalletProviderError(USER_ERROR) from exc
    return _handle_response(response, "PUT", path)


def _delete(path: str) -> None:
    settings = get_settings()
    headers = {"Authorization": _auth_header(settings)}
    url = f"{WALLETWALLET_API}{path}"
    try:
        with httpx.Client(timeout=30.0) as client:
            response = client.delete(url, headers=headers)
    except httpx.HTTPError as exc:
        logger.warning("WalletWallet DELETE %s transport error: %s", path, type(exc).__name__)
        return
    if response.status_code >= 400:
        _log_api_error("DELETE", path, response.status_code)
