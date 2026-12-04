"""Выдача и снятие доступа Wallet в HR."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from bonus.audit import write_audit
from bonus.models import AuditAction, Certificate, User
from bonus.wallet_service import revoke_wallet_pass


def set_wallet_allowed(
    db: Session,
    certificate: Certificate,
    *,
    allowed: bool,
    actor: User,
) -> None:
    """Включает или выключает wallet_allowed; при выдаче — фон. выпуск pass."""
    previous = bool(getattr(certificate, "wallet_allowed", False))
    if previous == allowed:
        return
    certificate.wallet_allowed = allowed
    db.commit()
    db.refresh(certificate)
    if not allowed:
        revoke_wallet_pass(db, certificate)
    else:
        from bonus.wallet_queue import enqueue_wallet_update

        enqueue_wallet_update(db, certificate.id)
    action = AuditAction.wallet_access_grant if allowed else AuditAction.wallet_access_revoke
    write_audit(
        db,
        actor=actor,
        action=action,
        summary=f"{'Выдан' if allowed else 'Снят'} Wallet · {certificate.public_number}",
        target_type="certificate",
        target_id=certificate.id,
        detail="",
    )


def set_wallet_allowed_bulk(
    db: Session,
    certificate_ids: list[int],
    *,
    allowed: bool,
    actor: User,
) -> int:
    """Массовая выдача/снятие: один commit флагов, выпуск pass — через очередь."""
    unique = _unique_ids(certificate_ids)
    if not unique:
        return 0
    rows = list(
        db.scalars(
            select(Certificate).where(
                Certificate.id.in_(unique),
                Certificate.is_deleted.is_(False),
            )
        ).all()
    )
    changed: list[Certificate] = []
    for certificate in rows:
        previous = bool(getattr(certificate, "wallet_allowed", False))
        if previous == allowed:
            continue
        certificate.wallet_allowed = allowed
        changed.append(certificate)
    if not changed:
        return 0
    db.commit()
    if allowed:
        from bonus.wallet_queue import enqueue_wallet_updates

        enqueue_wallet_updates(db, [item.id for item in changed])
    else:
        for certificate in changed:
            revoke_wallet_pass(db, certificate)
    action = AuditAction.wallet_access_grant if allowed else AuditAction.wallet_access_revoke
    preview = ", ".join(
        (item.public_number or str(item.id)) for item in changed[:12]
    )
    extra = len(changed) - min(len(changed), 12)
    detail = preview if extra <= 0 else f"{preview}, …ещё {extra}"
    write_audit(
        db,
        actor=actor,
        action=action,
        summary=f"{'Выдан' if allowed else 'Снят'} Wallet · пакет {len(changed)}",
        target_type="batch",
        target_id=None,
        detail=detail[:500],
    )
    return len(changed)


def _unique_ids(certificate_ids: list[int]) -> list[int]:
    """Уникальные положительные id."""
    seen: set[int] = set()
    result: list[int] = []
    for raw in certificate_ids:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            continue
        if value <= 0 or value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result
