"""Выдача pass, rate limit и отзыв."""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from fastapi.responses import RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from bonus.audit import write_audit
from bonus.config import get_settings
from bonus.models import AuditAction, Certificate, CertificateStatus, WalletFetchLog, WalletPass
from bonus.wallet_cache import delete_cached_pkpass, load_cached_pkpass, save_cached_pkpass
from bonus.wallet_provider import (
    CreatePassResult,
    WalletProviderError,
    get_wallet_provider,
    wallet_provider_ready,
)

from bonus import app_settings as app_settings_module
from bonus.values import today_msk

logger = logging.getLogger("bonus.wallet_service")

USER_ERROR = "Не получилось подготовить карту, попробуйте позже"
PKPASS_NAME = "teams-bonus.pkpass"
WALLETPASSES_IMPORT = "https://walletpass.io"


def certificate_wallet_visible(db: Session, certificate: Certificate) -> bool:
    """Кнопка Apple Wallet на странице карты."""
    if not wallet_provider_ready(db=db):
        return False
    if not app_settings_module.wallet_feature_enabled(db):
        return False
    if not bool(getattr(certificate, "wallet_allowed", False)):
        return False
    if _unavailable(db, certificate):
        return False
    return True


def active_wallet_pass(db: Session, certificate_id: int) -> WalletPass | None:
    """Активная запись pass без revoke."""
    row = db.scalar(select(WalletPass).where(WalletPass.certificate_id == certificate_id))
    if row is None or row.revoked_at is not None:
        return None
    if not (row.share_url or "").strip() and not (row.serial or "").strip():
        return None
    return row


def wallet_pkpass_url(certificate: Certificate, base_url: str) -> str:
    """HTTPS URL .pkpass для Wallet Passes и прямой скачки."""
    root = (base_url or get_settings().app_public_url or "").strip().rstrip("/")
    token = (certificate.token or "").strip()
    if not root or not token:
        return ""
    return f"{root}/c/{token}/wallet.pkpass"


def walletpasses_install_url(pkpass_absolute_url: str) -> str:
    """Ссылка badge Wallet Passes (Android)."""
    cleaned = (pkpass_absolute_url or "").strip()
    if not cleaned:
        return ""
    return f"{WALLETPASSES_IMPORT}?u={quote(cleaned, safe='')}"


def wallet_ui_context(
    db: Session,
    certificate: Certificate,
    *,
    base_url: str = "",
) -> dict[str, str | bool]:
    """Контекст шаблона public_card: готовый shareUrl / Wallet Passes."""
    if not certificate_wallet_visible(db, certificate):
        return {
            "apple_wallet_enabled": False,
            "apple_wallet_href": "",
            "wallet_show_balance_on_pass": False,
            "wallet_hint": "",
            "walletpasses_enabled": False,
            "walletpasses_href": "",
        }
    show_bal = app_settings_module.wallet_show_balance(db)
    hint = ""
    if not show_bal:
        hint = "Карта сохранится в Wallet. Баланс смотрите в приложении."
    row = active_wallet_pass(db, certificate.id)
    share = (row.share_url if row is not None else "") or ""
    share = share.strip()
    apple_href = share if share else f"/c/{certificate.token}/wallet"
    pkpass_abs = wallet_pkpass_url(certificate, base_url)
    passes_href = walletpasses_install_url(pkpass_abs)
    return {
        "apple_wallet_enabled": True,
        "apple_wallet_href": apple_href,
        "wallet_show_balance_on_pass": show_bal,
        "wallet_hint": hint,
        "walletpasses_enabled": bool(passes_href),
        "walletpasses_href": passes_href,
    }


def ensure_wallet_pass(
    db: Session,
    certificate: Certificate,
    *,
    base_url: str,
) -> WalletPass | None:
    """Создаёт pass заранее, если ещё нет. Не бросает наружу ошибки API."""
    if not certificate_wallet_visible(db, certificate):
        return None
    if not wallet_provider_ready(db=db):
        return None
    show_bal = app_settings_module.wallet_show_balance(db)
    notify = app_settings_module.wallet_notify_on_change(db)
    existing = active_wallet_pass(db, certificate.id)
    if existing is not None and not _should_rebuild_wallet_pass(
        db,
        certificate,
        existing,
        base_url=base_url,
        show_balance=show_bal,
    ):
        return existing
    try:
        created = get_wallet_provider(db=db).create_pass(
            db,
            certificate,
            certificate.holder,
            base_url=base_url,
            show_balance=show_bal,
            notify_on_change=notify,
        )
    except WalletProviderError as exc:
        logger.warning(
            "Wallet ensure failed cert=%s http=%s",
            certificate.public_number or certificate.id,
            exc.status_code,
        )
        return None
    try:
        _store_wallet_pass_row(db, certificate.id, created)
        db.commit()
    except IntegrityError:
        db.rollback()
        return active_wallet_pass(db, certificate.id)
    except SQLAlchemyError:
        db.rollback()
        logger.exception(
            "Wallet ensure DB save failed cert=%s",
            certificate.public_number or certificate.id,
        )
        return None
    if created.pkpass:
        save_cached_pkpass(certificate.id, created.pkpass)
    logger.info(
        "Wallet pass ensured cert=%s serial_len=%s",
        certificate.public_number or certificate.id,
        len(created.serial or ""),
    )
    return active_wallet_pass(db, certificate.id)


def serve_cached_or_fresh_pkpass(
    db: Session,
    certificate: Certificate,
    *,
    base_url: str,
) -> Response:
    """Отдаёт .pkpass: точечный ensure (rebuild при смене макета), затем кэш/файл."""
    if not certificate_wallet_visible(db, certificate):
        return Response(status_code=404)
    # Сначала ensure: при смене payload_hash пересоберём только эту карту.
    row = ensure_wallet_pass(db, certificate, base_url=base_url)
    cached = load_cached_pkpass(certificate.id)
    if cached:
        return Response(
            content=cached,
            media_type="application/vnd.apple.pkpass",
            headers={"Content-Disposition": f'attachment; filename="{PKPASS_NAME}"'},
        )
    if row is not None and (row.share_url or "").strip():
        return RedirectResponse((row.share_url or "").strip(), status_code=302)
    return Response(
        content=USER_ERROR,
        status_code=503,
        media_type="text/plain; charset=utf-8",
    )


def serve_wallet_pass(
    db: Session,
    certificate: Certificate,
    *,
    base_url: str,
    client_key: str,
    actor_id: int | None = None,
) -> Response | RedirectResponse:
    """GET /c/{token}/wallet — готовый shareUrl / pkpass, иначе выпуск."""
    if not certificate_wallet_visible(db, certificate):
        return Response(status_code=404)
    if not _rate_limit_allows(db, certificate.id, client_key):
        logger.warning(
            "Wallet rate limit cert=%s client=%s",
            certificate.public_number or certificate.id,
            _hash_client(client_key)[:8],
        )
        return Response(
            content="Слишком много запросов, попробуйте завтра.",
            status_code=429,
            media_type="text/plain; charset=utf-8",
        )
    # Точечный ensure: готовый pass сразу, иначе выпуск; при смене хэша — rebuild.
    had_row = active_wallet_pass(db, certificate.id) is not None
    row = ensure_wallet_pass(db, certificate, base_url=base_url)
    if row is not None:
        share = (row.share_url or "").strip()
        if share:
            _audit_issue(
                db,
                certificate,
                "redirect" if had_row else "created-redirect",
                actor_id,
            )
            _rate_limit_record(db, certificate.id, client_key)
            return RedirectResponse(share, status_code=302)
        cached = load_cached_pkpass(certificate.id)
        if cached:
            _audit_issue(
                db,
                certificate,
                "cached-pkpass" if had_row else "created-pkpass",
                actor_id,
            )
            _rate_limit_record(db, certificate.id, client_key)
            return Response(
                content=cached,
                media_type="application/vnd.apple.pkpass",
                headers={"Content-Disposition": f'attachment; filename="{PKPASS_NAME}"'},
            )
    _audit_issue(db, certificate, "error ensure-failed", actor_id)
    return Response(
        content=USER_ERROR,
        status_code=503,
        media_type="text/plain; charset=utf-8",
    )


def revoke_wallet_pass(db: Session, certificate: Certificate) -> None:
    """DELETE у провайдера и revoked_at в БД."""
    row = db.scalar(select(WalletPass).where(WalletPass.certificate_id == certificate.id))
    if row is None or row.revoked_at is not None:
        return
    serial = (row.serial or "").strip()
    if serial:
        try:
            get_wallet_provider(db=db).revoke_pass(serial)
        except Exception:
            logger.warning("Wallet revoke failed for cert %s", certificate.id)
    row.revoked_at = _utcnow()
    row.sync_error = ""
    db.commit()
    delete_cached_pkpass(certificate.id)


def _unavailable(db: Session, certificate: Certificate) -> bool:
    if certificate.is_deleted:
        return True
    if certificate.status == CertificateStatus.blocked:
        return True
    if certificate.expires_on is not None and certificate.expires_on < today_msk():
        return True
    from bonus.debit_lock import certificate_debit_locked

    if certificate_debit_locked(db, certificate):
        return True
    return False


def _rate_limit_allows(db: Session, certificate_id: int, client_key: str) -> bool:
    """Проверка лимитов без записи (неудачные попытки не съедают квоту)."""
    settings = get_settings()
    since = _utcnow() - timedelta(days=1)
    per_card = settings.wallet_fetch_per_card_per_day
    card_count = db.scalar(
        select(func.count())
        .select_from(WalletFetchLog)
        .where(
            WalletFetchLog.certificate_id == certificate_id,
            WalletFetchLog.created_at >= since,
        )
    )
    if (card_count or 0) >= per_card:
        return False
    if _use_ip_rate_limit(client_key):
        per_ip = settings.wallet_fetch_per_ip_per_day
        ip_key = _hash_client(client_key)
        ip_count = db.scalar(
            select(func.count())
            .select_from(WalletFetchLog)
            .where(
                WalletFetchLog.client_key == ip_key,
                WalletFetchLog.created_at >= since,
            )
        )
        if (ip_count or 0) >= per_ip:
            return False
    return True


def _rate_limit_record(db: Session, certificate_id: int, client_key: str) -> None:
    """Фиксирует успешную выдачу для лимитов."""
    db.add(
        WalletFetchLog(
            certificate_id=certificate_id,
            client_key=_hash_client(client_key),
            created_at=_utcnow(),
        )
    )
    db.commit()


def _use_ip_rate_limit(client_key: str) -> bool:
    """За Docker-прокси все запросы с 172.x — не душим весь сайт одним лимитом."""
    raw = (client_key or "").strip()
    if not raw or raw == "local":
        return False
    if raw.startswith("172.") or raw.startswith("10.") or raw.startswith("192.168."):
        return False
    return True


def _should_rebuild_wallet_pass(
    db: Session,
    certificate: Certificate,
    existing: WalletPass,
    *,
    base_url: str,
    show_balance: bool,
) -> bool:
    """AddPass: перевыпуск при смене макета/хэша или без файла в кэше."""
    from bonus.wallet_sources import WalletSource, resolve_active_wallet_source

    active = resolve_active_wallet_source(db)
    if active is WalletSource.local:
        # Баланс/макет обновляет очередь через update_pass; здесь — нет файла
        # или сменилась WALLET_ASSET_VERSION (strip layout / back fields).
        if not load_cached_pkpass(certificate.id):
            return True
        from bonus.wallet_provider import local_payload_hash_prefix

        return not (existing.payload_hash or "").startswith(local_payload_hash_prefix())
    if active is not WalletSource.addpass:
        return False
    if not load_cached_pkpass(certificate.id):
        return True
    from bonus.addpass_payload import build_addpass_body
    from bonus.wallet_payload import wallet_body_fingerprint

    body = build_addpass_body(
        db,
        certificate,
        certificate.holder,
        show_balance=show_balance,
        base_url=base_url,
    )
    new_hash = wallet_body_fingerprint(body)
    return (existing.payload_hash or "") != new_hash


def _store_wallet_pass_row(
    db: Session,
    certificate_id: int,
    created: CreatePassResult,
    *,
    now: datetime | None = None,
) -> None:
    """Сохраняет или обновляет pass в wallet_passes и кэширует pkpass."""
    stamp = now or _utcnow()
    row = db.scalar(select(WalletPass).where(WalletPass.certificate_id == certificate_id))
    if row is None:
        row = WalletPass(certificate_id=certificate_id, created_at=stamp)
        db.add(row)
    row.serial = (created.serial or "")[:80]
    row.share_url = (created.share_url or "")[:500]
    row.google_save_url = (created.google_save_url or "")[:500]
    auth = (getattr(created, "auth_token", "") or "").strip()
    if auth:
        row.auth_token = auth[:80]
    row.last_pushed_at = stamp
    row.revoked_at = None
    row.sync_error = ""
    row.payload_hash = (created.payload_hash or "")[:64]
    if created.pkpass:
        save_cached_pkpass(certificate_id, created.pkpass)


def _hash_client(client_key: str) -> str:
    cleaned = (client_key or "local").strip() or "local"
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:32]


def _wallet_issue_error_detail(exc: WalletProviderError) -> str:
    """Краткая причина для журнала (без тела pass и без ключа)."""
    parts = ["error"]
    if exc.status_code:
        parts.append(f"http={exc.status_code}")
    if exc.hint:
        parts.append(exc.hint)
    return " ".join(parts)[:200]


def _audit_issue(
    db: Session,
    certificate: Certificate,
    result: str,
    actor_id: int | None,
) -> None:
    from bonus.models import User

    actor = db.get(User, actor_id) if actor_id else None
    write_audit(
        db,
        actor=actor,
        action=AuditAction.wallet_issue,
        summary=f"Wallet · {certificate.public_number}",
        target_type="certificate",
        target_id=certificate.id,
        detail=result,
    )


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)
