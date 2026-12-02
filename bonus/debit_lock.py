"""Временная блокировка списаний по шаблону и/или сегменту."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from bonus.app_settings import get_app_settings
from bonus.models import AppSettings, Certificate, CertificatePart
from bonus.values import MSK


def parse_id_csv(raw: str) -> list[int]:
    """Разбирает список id из CSV / пробелов."""
    out: list[int] = []
    seen: set[int] = set()
    for chunk in (raw or "").replace(";", ",").split(","):
        text = chunk.strip()
        if not text.isdigit():
            continue
        value = int(text)
        if value <= 0 or value in seen:
            continue
        seen.add(value)
        out.append(value)
    return out


def format_id_csv(ids: list[int]) -> str:
    """CSV уникальных положительных id."""
    return ",".join(str(item) for item in sorted({int(x) for x in ids if int(x) > 0}))


def parse_msk_datetime_local(raw: str) -> datetime | None:
    """datetime-local (МСК) → UTC aware."""
    text = (raw or "").strip()
    if not text:
        return None
    try:
        naive = datetime.fromisoformat(text)
    except ValueError:
        return None
    if naive.tzinfo is not None:
        return naive.astimezone(timezone.utc)
    return naive.replace(tzinfo=MSK).astimezone(timezone.utc)


def format_msk_datetime_local(value: datetime | None) -> str:
    """UTC/aware → значение для input[type=datetime-local] в МСК."""
    if value is None:
        return ""
    if value.tzinfo is None:
        local = value.replace(tzinfo=timezone.utc).astimezone(MSK)
    else:
        local = value.astimezone(MSK)
    return local.strftime("%Y-%m-%dT%H:%M")


def save_debit_lock(
    db: Session,
    *,
    enabled: bool,
    starts_at: datetime | None,
    ends_at: datetime | None,
    template_ids: list[int],
    segment_ids: list[int],
) -> AppSettings:
    """Сохраняет период и область блокировки списаний."""
    row = get_app_settings(db)
    row.debit_lock_enabled = bool(enabled)
    row.debit_lock_starts_at = starts_at
    row.debit_lock_ends_at = ends_at
    row.debit_lock_template_ids = format_id_csv(template_ids)
    row.debit_lock_segment_ids = format_id_csv(segment_ids)
    db.commit()
    db.refresh(row)
    return row


def clear_debit_lock(db: Session) -> AppSettings:
    """Выключает блокировку для всех карт."""
    row = get_app_settings(db)
    row.debit_lock_enabled = False
    db.commit()
    db.refresh(row)
    return row


def set_certificate_debit_lock_exempt(
    db: Session,
    certificate: Certificate,
    *,
    exempt: bool,
) -> Certificate:
    """Точечная разблокировка / снятие исключения."""
    certificate.debit_lock_exempt = bool(exempt)
    db.commit()
    db.refresh(certificate)
    return certificate


def search_certificates_for_debit_lock(db: Session, query: str) -> list[Certificate]:
    """До 10 карт по номеру/коду/токену/ФИО для точечной разблокировки."""
    from bonus.models import User

    text = (query or "").strip()
    if not text:
        return []
    digits = text.replace("-", "").replace(" ", "")
    return list(
        db.scalars(
            select(Certificate)
            .join(User, User.id == Certificate.holder_id)
            .where(
                Certificate.is_deleted.is_(False),
                or_(
                    Certificate.public_number.ilike(f"%{text}%"),
                    Certificate.short_code.ilike(f"%{digits}%"),
                    Certificate.token == text,
                    User.full_name.ilike(f"%{text}%"),
                ),
            )
            .order_by(Certificate.id.desc())
            .limit(10)
        ).all()
    )


def certificate_debit_locked(db: Session, certificate: Certificate) -> bool:
    """True, если сейчас списание с карты запрещено периодом блокировки."""
    if bool(getattr(certificate, "debit_lock_exempt", False)):
        return False
    row = get_app_settings(db)
    if not bool(getattr(row, "debit_lock_enabled", False)):
        return False
    starts = getattr(row, "debit_lock_starts_at", None)
    ends = getattr(row, "debit_lock_ends_at", None)
    if starts is None or ends is None:
        return False
    now = datetime.now(timezone.utc)
    start_utc = starts if starts.tzinfo else starts.replace(tzinfo=timezone.utc)
    end_utc = ends if ends.tzinfo else ends.replace(tzinfo=timezone.utc)
    if now < start_utc or now > end_utc:
        return False
    template_ids = set(parse_id_csv(getattr(row, "debit_lock_template_ids", "") or ""))
    segment_ids = set(parse_id_csv(getattr(row, "debit_lock_segment_ids", "") or ""))
    if not template_ids and not segment_ids:
        return False
    if template_ids and certificate.template_id in template_ids:
        return True
    if segment_ids and certificate.segment_id in segment_ids:
        return True
    if segment_ids:
        part_hit = db.scalar(
            select(CertificatePart.id).where(
                CertificatePart.certificate_id == certificate.id,
                CertificatePart.segment_id.in_(segment_ids),
            ).limit(1)
        )
        if part_hit is not None:
            return True
    return False


def debit_lock_error_message() -> str:
    """Текст ошибки для кассы / desk."""
    return "Списание временно недоступно (период блокировки)"
