"""Раскладка шаблонов и карт по листам Google Sheets."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from bonus.ledger import (
    CERTIFICATE_LEDGER_SHEETS,
    LedgerSheet,
    default_ledger_for_template_name,
    ledger_title,
    resolve_ledger_for_template,
    suggested_ledger_for_certificate,
)
from bonus.models import CardTemplate, Certificate
from bonus.sheets_queue import enqueue_certificate_ids
from bonus.sheets_sync import (
    delete_certificate_row,
    ensure_ledger_worksheets,
    sheets_credentials_error,
    sheets_enabled,
)

logger = logging.getLogger("bonus.ledger_migrate")


@dataclass(frozen=True)
class LedgerReclassifyResult:
    """Итог наведения порядка в учёте."""

    templates_updated: int = 0
    certificates_updated: int = 0
    sheets_queued: int = 0
    worksheets_created: tuple[str, ...] = ()
    misplaced_removed: int = 0
    errors: tuple[str, ...] = ()


def backfill_template_ledgers(db: Session) -> int:
    """Проставляет лист шаблонам: эвристика по имени, если пусто или «employee» по умолчанию."""
    from bonus.ledger import TEMPLATE_LEDGER_VALUES

    rows = db.scalars(
        select(CardTemplate).where(CardTemplate.is_deleted.is_(False))
    ).all()
    updated = 0
    for template in rows:
        suggested = default_ledger_for_template_name(template.name)
        raw = (template.ledger_sheet or "").strip()
        # Уже явно выбранный не-employee лист не трогаем (ручная настройка).
        if raw and raw != LedgerSheet.employee.value and raw in TEMPLATE_LEDGER_VALUES:
            continue
        if raw == suggested.value:
            continue
        template.ledger_sheet = suggested.value
        updated += 1
    if updated:
        db.commit()
    return updated


def reclassify_certificates(db: Session) -> tuple[int, list[int], list[tuple[str, str]]]:
    """Меняет ledger_sheet карт по шаблону. Возвращает (count, ids, delete_jobs)."""
    rows = db.scalars(
        select(Certificate)
        .where(Certificate.is_deleted.is_(False))
        .options(joinedload(Certificate.segment), joinedload(Certificate.template))
    ).all()
    updated = 0
    ids: list[int] = []
    deletes: list[tuple[str, str]] = []
    for certificate in rows:
        current = (certificate.ledger_sheet or "").strip()
        template = certificate.template
        segment_name = ""
        if certificate.segment is not None:
            segment_name = certificate.segment.name or ""
        if template is not None and (template.ledger_sheet or "").strip():
            target = resolve_ledger_for_template(template)
        else:
            template_name = template.name if template is not None else ""
            target = suggested_ledger_for_certificate(
                template_name=template_name or segment_name,
                current_ledger=current,
                segment_name=segment_name,
            )
        if current == target.value:
            continue
        if current:
            deletes.append((certificate.public_number, current))
        certificate.ledger_sheet = target.value
        updated += 1
        ids.append(certificate.id)
    if updated:
        db.commit()
    return updated, ids, deletes


def purge_misplaced_certificate_rows(db: Session) -> tuple[int, list[str]]:
    """Удаляет с листов строки карт, чей ledger в БД другой."""
    if not sheets_enabled():
        return 0, ["Google Sheets выключен или нет ключа"]
    from bonus.sheets_sync import _normalize_card_number, _worksheet

    by_number: dict[str, str] = {}
    rows = db.scalars(
        select(Certificate).where(Certificate.is_deleted.is_(False))
    ).all()
    for certificate in rows:
        key = _normalize_card_number(certificate.public_number)
        if key:
            by_number[key] = (certificate.ledger_sheet or "").strip()
    removed = 0
    errors: list[str] = []
    for kind in sorted(CERTIFICATE_LEDGER_SHEETS, key=lambda item: item.value):
        title = ledger_title(kind)
        try:
            worksheet = _worksheet(kind)
            values = worksheet.col_values(1)
            for index, value in enumerate(values, start=1):
                if index == 1:
                    continue
                number = str(value or "").strip()
                if not number:
                    continue
                key = _normalize_card_number(number)
                expected = by_number.get(key)
                if expected is None:
                    continue
                if expected == kind.value:
                    continue
                if delete_certificate_row(number, kind.value):
                    removed += 1
                else:
                    errors.append(f"{title}: не удалили {number}")
        except Exception as exc:
            logger.exception("Не удалось почистить лист «%s»", title)
            errors.append(f"{title}: {exc}")
    return removed, errors


def run_ledger_reclassify(db: Session) -> LedgerReclassifyResult:
    """Шаблоны → карты → вкладки → удаление чужих строк → очередь sync."""
    errors: list[str] = []
    cred = sheets_credentials_error()
    if cred:
        errors.append(cred)
    templates_updated = backfill_template_ledgers(db)
    certificates_updated, ids, deletes = reclassify_certificates(db)
    created: list[str] = []
    if sheets_enabled():
        try:
            created = ensure_ledger_worksheets()
        except Exception as exc:
            logger.exception("ensure_ledger_worksheets")
            errors.append(f"Вкладки: {exc}")
        for public_number, old_sheet in deletes:
            try:
                delete_certificate_row(public_number, old_sheet)
            except Exception as exc:
                logger.exception("delete old row %s", public_number)
                errors.append(f"{public_number}: {exc}")
    misplaced = 0
    if sheets_enabled() and not cred:
        misplaced, purge_errors = purge_misplaced_certificate_rows(db)
        errors.extend(purge_errors)
    queued = enqueue_certificate_ids(db, ids) if ids else 0
    return LedgerReclassifyResult(
        templates_updated=templates_updated,
        certificates_updated=certificates_updated,
        sheets_queued=queued,
        worksheets_created=tuple(created),
        misplaced_removed=misplaced,
        errors=tuple(errors),
    )
