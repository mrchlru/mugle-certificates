"""Фоновое обновление pass в WalletWallet после смены баланса."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from bonus import app_settings as app_settings_module
from bonus.db import open_session
from bonus.models import Certificate, WalletSyncJob
from bonus.wallet_provider import WalletProviderError, get_wallet_provider

logger = logging.getLogger("bonus.wallet_queue")

_MAX_ATTEMPTS = 8
_POLL_IDLE_SEC = 4.0
_SLEEP_ON_ERROR_SEC = 25.0


def enqueue_wallet_update(db: Session, certificate_id: int) -> None:
    """Ставит карту в очередь: выпуск pass если нет, иначе PUT обновление."""
    enqueue_wallet_updates(db, [certificate_id])


def enqueue_wallet_updates(db: Session, certificate_ids: list[int]) -> int:
    """Ставит несколько карт в очередь одним commit. Возвращает число затронутых."""
    unique_ids = sorted({int(item) for item in certificate_ids if item})
    if not unique_ids:
        return 0
    if not app_settings_module.wallet_feature_enabled(db):
        return 0
    allowed_ids = {
        cert.id
        for cert in db.scalars(
            select(Certificate).where(
                Certificate.id.in_(unique_ids),
                Certificate.is_deleted.is_(False),
            )
        ).all()
        if app_settings_module.certificate_wallet_allowed(cert)
    }
    if not allowed_ids:
        return 0
    existing = {
        job.certificate_id: job
        for job in db.scalars(
            select(WalletSyncJob).where(WalletSyncJob.certificate_id.in_(allowed_ids))
        ).all()
    }
    now = _utcnow()
    touched = 0
    for certificate_id in sorted(allowed_ids):
        job = existing.get(certificate_id)
        if job is None:
            db.add(
                WalletSyncJob(
                    certificate_id=certificate_id,
                    status="pending",
                    attempts=0,
                    last_error="",
                    created_at=now,
                    updated_at=now,
                )
            )
            touched += 1
            continue
        job.status = "pending"
        job.attempts = 0
        job.last_error = ""
        job.updated_at = now
        touched += 1
    db.commit()
    return touched


def enqueue_wallet_updates_for_template(db: Session, template_id: int) -> int:
    """После смены шаблона — обновить все выданные pass с этим оформлением."""
    if template_id <= 0:
        return 0
    cert_ids = list(
        db.scalars(
            select(Certificate.id).where(
                Certificate.template_id == template_id,
                Certificate.is_deleted.is_(False),
            )
        )
    )
    return enqueue_wallet_updates(db, cert_ids)


async def wallet_queue_worker() -> None:
    """Воркер PUT /api/passes."""
    while True:
        try:
            worked = await asyncio.to_thread(_run_one_job)
            if not worked:
                await asyncio.sleep(_POLL_IDLE_SEC)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("wallet queue worker error")
            await asyncio.sleep(_POLL_IDLE_SEC)


def _run_one_job() -> bool:
    db = open_session()
    try:
        if not app_settings_module.wallet_feature_enabled(db):
            return False
        job = db.scalar(
            select(WalletSyncJob)
            .where(WalletSyncJob.status == "pending")
            .order_by(WalletSyncJob.updated_at.asc())
            .limit(1)
        )
        if job is None:
            return False
        certificate = db.get(Certificate, job.certificate_id)
        if certificate is None:
            job.status = "done"
            job.updated_at = _utcnow()
            db.commit()
            return True
        if not app_settings_module.certificate_wallet_allowed(certificate):
            job.status = "done"
            job.updated_at = _utcnow()
            db.commit()
            return True
        from bonus.config import get_settings
        from bonus.wallet_service import active_wallet_pass, ensure_wallet_pass
        from bonus.wallet_sources import WalletSource, resolve_active_wallet_source

        base_url = (get_settings().app_public_url or "").strip()
        pass_row = active_wallet_pass(db, certificate.id)
        active = resolve_active_wallet_source(db)
        # AddPass / Local: ensure (пересборка) + для Local update_pass шлёт APNs.
        if (
            active in {WalletSource.addpass, WalletSource.local}
            or pass_row is None
            or not (pass_row.serial or "").strip()
        ):
            job.status = "running"
            job.updated_at = _utcnow()
            db.commit()
            if active is WalletSource.local and pass_row is not None:
                show_bal = app_settings_module.wallet_show_balance(db)
                notify = app_settings_module.wallet_notify_on_change(db)
                provider = get_wallet_provider(db=db)
                try:
                    changed, new_hash = provider.update_pass(
                        db,
                        certificate,
                        certificate.holder,
                        serial=pass_row.serial,
                        base_url=base_url,
                        show_balance=show_bal,
                        notify_on_change=notify,
                        payload_hash=pass_row.payload_hash or "",
                    )
                    job = db.get(WalletSyncJob, job.id)
                    if job is None:
                        return True
                    job.status = "done"
                    job.last_error = ""
                    job.updated_at = _utcnow()
                    db.commit()
                    del changed, new_hash
                    return True
                except WalletProviderError as exc:
                    job = db.get(WalletSyncJob, job.id)
                    if job is None:
                        return True
                    job.attempts += 1
                    job.last_error = str(exc)[:400]
                    job.status = "pending" if job.attempts < _MAX_ATTEMPTS else "error"
                    job.updated_at = _utcnow()
                    db.commit()
                    return True
            created = ensure_wallet_pass(db, certificate, base_url=base_url)
            job = db.get(WalletSyncJob, job.id)
            if job is None:
                return True
            if created is not None and (created.serial or "").strip():
                job.status = "done"
                job.last_error = ""
                job.updated_at = _utcnow()
                db.commit()
                return True
            job.attempts += 1
            job.last_error = "ensure failed"
            job.status = "pending" if job.attempts < _MAX_ATTEMPTS else "error"
            job.updated_at = _utcnow()
            db.commit()
            return True
        job.status = "running"
        job.updated_at = _utcnow()
        db.commit()
        show_bal = app_settings_module.wallet_show_balance(db)
        notify = app_settings_module.wallet_notify_on_change(db)
        provider = get_wallet_provider(db=db)
        try:
            changed, new_hash = provider.update_pass(
                db,
                certificate,
                certificate.holder,
                serial=pass_row.serial,
                base_url=base_url,
                show_balance=show_bal,
                notify_on_change=notify,
                payload_hash=pass_row.payload_hash or "",
            )
            pass_row.last_pushed_at = _utcnow()
            pass_row.sync_error = ""
            pass_row.payload_hash = new_hash
            job.status = "done"
            job.updated_at = _utcnow()
            if not changed:
                job.last_error = ""
            db.commit()
            return True
        except WalletProviderError as exc:
            job.attempts += 1
            job.last_error = str(exc)[:400]
            job.status = "pending" if job.attempts < _MAX_ATTEMPTS else "error"
            job.updated_at = _utcnow()
            pass_row.sync_error = "Wallet не синхронизирован"
            db.commit()
            if job.status == "error":
                logger.warning(
                    "Wallet sync abandoned cert_id=%s attempts=%s",
                    certificate.id,
                    job.attempts,
                )
            return True
    finally:
        db.close()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)
