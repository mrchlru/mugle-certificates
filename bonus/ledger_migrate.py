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
from bonus.sheets_queue import enqueue_certificate_relocate
from bonus.sheets_sync import (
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


@dataclass(frozen=True)
class _SheetMove:
    """Перенос карты: удалить со старого листа, затем синк на новый."""

    certificate_id: int
    public_number: str
    old_ledger: str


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


def reclassify_certificates(db: Session) -> tuple[int, list[_SheetMove]]:
    """Меняет ledger_sheet карт по шаблону. Возвращает (count, переносы для очереди)."""
    rows = db.scalars(
        select(Certificate)
        .where(Certificate.is_deleted.is_(False))
        .options(joinedload(Certificate.segment), joinedload(Certificate.template))
    ).all()
    updated = 0
    moves: list[_SheetMove] = []
    for certificate in rows:
        current = (certificate.ledger_sheet or "").strip()
        if current == LedgerSheet.commercial.value:
            continue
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
            moves.append(
                _SheetMove(
                    certificate_id=certificate.id,
                    public_number=certificate.public_number,
                    old_ledger=current,
                )
            )
        certificate.ledger_sheet = target.value
        updated += 1
    if updated:
        db.commit()
    return updated, moves


def collect_misplaced_moves(db: Session) -> tuple[list[_SheetMove], list[str]]:
    """Только читает листы: чужие номера → задачи relocate (без write в HTTP)."""
    if not sheets_enabled():
        return [], ["Google Sheets выключен или нет ключа"]
    from bonus.sheets_sync import _normalize_card_number, _worksheet

    by_number: dict[str, tuple[int, str]] = {}
    rows = db.scalars(
        select(Certificate).where(Certificate.is_deleted.is_(False))
    ).all()
    for certificate in rows:
        key = _normalize_card_number(certificate.public_number)
        if key:
            by_number[key] = (
                certificate.id,
                (certificate.ledger_sheet or "").strip(),
            )
    moves: list[_SheetMove] = []
    seen: set[tuple[int, str]] = set()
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
                found = by_number.get(key)
                if found is None:
                    continue
                cert_id, expected = found
                if expected == kind.value:
                    continue
                marker = (cert_id, kind.value)
                if marker in seen:
                    continue
                seen.add(marker)
                moves.append(
                    _SheetMove(
                        certificate_id=cert_id,
                        public_number=number,
                        old_ledger=kind.value,
                    )
                )
        except Exception as exc:
            logger.exception("Не удалось прочитать лист «%s»", title)
            errors.append(f"{title}: {exc}")
    return moves, errors


def run_ledger_reclassify(db: Session) -> LedgerReclassifyResult:
    """Шаблоны → карты в БД → создать вкладки → переносы только в очередь.

    Сканирование чужих строк по всем листам не делаем в HTTP: это жрёт Read quota.
    Удаление со старого листа делает фоновый relocate по данным БД.
    """
    errors: list[str] = []
    cred = sheets_credentials_error()
    if cred:
        errors.append(cred)
    templates_updated = backfill_template_ledgers(db)
    certificates_updated, moves = reclassify_certificates(db)
    created: list[str] = []
    if sheets_enabled():
        try:
            created = ensure_ledger_worksheets()
        except Exception as exc:
            logger.exception("ensure_ledger_worksheets")
            if _is_quota_message(str(exc)):
                errors.append(
                    "Квота Google Sheets при создании вкладок — очередь досоздаст листы позже. "
                    f"{exc}"
                )
            else:
                errors.append(f"Вкладки: {exc}")
    queued = _enqueue_moves(db, moves)
    return LedgerReclassifyResult(
        templates_updated=templates_updated,
        certificates_updated=certificates_updated,
        sheets_queued=queued,
        worksheets_created=tuple(created),
        misplaced_removed=0,
        errors=tuple(errors),
    )


def _is_quota_message(text: str) -> bool:
    folded = (text or "").casefold()
    return "429" in folded or "quota" in folded or "квота" in folded


def _enqueue_moves(db: Session, moves: list[_SheetMove]) -> int:
    """Ставит relocate-задачи; дублики по certificate_id схлопываются очередью."""
    queued = 0
    for move in moves:
        if enqueue_certificate_relocate(
            db,
            move.certificate_id,
            public_number=move.public_number,
            old_ledger=move.old_ledger,
        ):
            queued += 1
    return queued
