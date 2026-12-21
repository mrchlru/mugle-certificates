"""Временная блокировка списаний по шаблону и/или сегменту."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from bonus.app_settings import get_app_settings
from bonus.models import AppSettings, CardTemplate, Certificate, CertificatePart
from bonus.values import MSK, as_utc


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
    local = as_utc(value).astimezone(MSK)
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
    return certificate_in_active_lock(db, certificate)


def certificate_accrual_paused(db: Session, certificate: Certificate) -> bool:
    """True, если автоначисления/сгорания для карты на паузе из‑за блокировки."""
    return certificate_in_active_lock(db, certificate)


def certificate_in_active_lock(db: Session, certificate: Certificate) -> bool:
    """Карта в активном окне блокировки и не в исключениях."""
    if bool(getattr(certificate, "debit_lock_exempt", False)):
        return False
    row = get_app_settings(db)
    if not lock_window_active(row):
        return False
    return _certificate_in_lock_scope(db, certificate, row)


def lock_window_active(row: AppSettings | None = None, db: Session | None = None) -> bool:
    """Включён ли период и попадает ли текущий момент в окно."""
    settings = row
    if settings is None:
        if db is None:
            return False
        settings = get_app_settings(db)
    if not bool(getattr(settings, "debit_lock_enabled", False)):
        return False
    starts = getattr(settings, "debit_lock_starts_at", None)
    ends = getattr(settings, "debit_lock_ends_at", None)
    if starts is None or ends is None:
        return False
    now = datetime.now(timezone.utc)
    return as_utc(starts) <= now <= as_utc(ends)


def lock_catchup_due(db: Session, now: datetime | None = None) -> bool:
    """Нужен ли догон после окончания/снятия периода блокировки."""
    row = get_app_settings(db)
    starts = getattr(row, "debit_lock_starts_at", None)
    ends = getattr(row, "debit_lock_ends_at", None)
    if starts is None or ends is None:
        return False
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    else:
        moment = moment.astimezone(timezone.utc)
    if lock_window_active(row):
        return False
    start_utc = as_utc(starts)
    if moment < start_utc:
        return False
    # После старта и вне окна: естественный конец или ручное «Разблокировать все».
    end_utc = as_utc(ends)
    today_local = moment.astimezone(MSK).date()
    deadline = max(end_utc, moment).astimezone(MSK).date() + timedelta(days=1)
    return today_local <= deadline


def lock_balance_writeoff_marker(row: AppSettings) -> str:
    """Идемпотентный маркер обнуления остатка на период блокировки."""
    return f"Пауза: списание остатка {_lock_period_day(row)}"


def lock_balance_restore_marker(row: AppSettings) -> str:
    """Идемпотентный маркер возврата остатка после паузы (карты без автоначисления)."""
    return f"Пауза: восстановление остатка {_lock_period_day(row)}"


def _lock_period_day(row: AppSettings) -> str:
    """Дата начала периода блокировки (МСК) для маркеров журнала."""
    starts = getattr(row, "debit_lock_starts_at", None)
    if starts is None:
        return datetime.now(MSK).date().isoformat()
    return as_utc(starts).astimezone(MSK).date().isoformat()


def debit_lock_status_label(db: Session) -> str:
    """Короткий статус периода для экрана настроек."""
    row = get_app_settings(db)
    if not bool(getattr(row, "debit_lock_enabled", False)):
        return "Выключено"
    starts = getattr(row, "debit_lock_starts_at", None)
    ends = getattr(row, "debit_lock_ends_at", None)
    if starts is None or ends is None:
        return "Включено, но период не задан"
    now = datetime.now(timezone.utc)
    start_utc = as_utc(starts)
    end_utc = as_utc(ends)
    if now < start_utc:
        return f"Запланировано с {_format_status_dt(start_utc)}"
    if now > end_utc:
        return f"Период закончился {_format_status_dt(end_utc)} — ждём догон начислений"
    return f"Сейчас действует до {_format_status_dt(end_utc)}"


def debit_lock_error_message() -> str:
    """Текст ошибки для кассы / desk / iiko."""
    return "Карты временно заблокированы, ими пользоваться не получится"


def card_lock_page_title() -> str:
    """Заголовок экрана временной блокировки карты."""
    return "Карты временно заблокированы"


def card_lock_page_text() -> str:
    """Подзаголовок экрана временной блокировки карты."""
    return "Ими пользоваться не получится."


def _certificate_in_lock_scope(
    db: Session,
    certificate: Certificate,
    row: AppSettings,
) -> bool:
    """Карта попадает под выбранные шаблоны и/или сегменты."""
    template_ids = set(parse_id_csv(getattr(row, "debit_lock_template_ids", "") or ""))
    segment_ids = set(parse_id_csv(getattr(row, "debit_lock_segment_ids", "") or ""))
    if not template_ids and not segment_ids:
        return False
    if template_ids and certificate.template_id in template_ids:
        return True
    scoped_segments = segment_ids | _segment_ids_for_templates(db, template_ids)
    if not scoped_segments:
        return False
    if certificate.segment_id in scoped_segments:
        return True
    part_hit = db.scalar(
        select(CertificatePart.id)
        .where(
            CertificatePart.certificate_id == certificate.id,
            CertificatePart.segment_id.in_(scoped_segments),
        )
        .limit(1)
    )
    return part_hit is not None


def _segment_ids_for_templates(db: Session, template_ids: set[int]) -> set[int]:
    """Сегменты выбранных шаблонов — чтобы ловить карты без template_id."""
    if not template_ids:
        return set()
    rows = db.scalars(
        select(CardTemplate).where(CardTemplate.id.in_(sorted(template_ids)))
    ).all()
    out: set[int] = set()
    for template in rows:
        if template.segment_id:
            out.add(int(template.segment_id))
        if template.segment2_id:
            out.add(int(template.segment2_id))
    return out


def _format_status_dt(value: datetime) -> str:
    """Дата/время статуса в МСК."""
    return as_utc(value).astimezone(MSK).strftime("%d.%m.%Y %H:%M")
