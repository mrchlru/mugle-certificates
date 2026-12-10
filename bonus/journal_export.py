"""Выгрузка журнала операций и контроля в Excel."""

from __future__ import annotations

import io
import re
from dataclasses import dataclass
from datetime import datetime

from openpyxl import Workbook
from openpyxl.utils import get_column_letter
from sqlalchemy import ColumnElement, func, literal, select
from sqlalchemy.orm import Session, aliased

from bonus.audit import action_label, normalize_audit_action_filter
from bonus.models import (
    AuditLog,
    CardTemplate,
    Certificate,
    CertificatePart,
    Segment,
    Transaction,
    TxType,
    User,
)
from bonus.present import (
    _text_search_clause,
    _undone_ids,
    normalize_ledger_tx_filter,
)
from bonus.values import format_dt, format_money_plain, today_msk, tx_label

LEDGER_EXPORT_LIMIT = 10_000
AUDIT_EXPORT_LIMIT = 10_000

_EXPORT_HEADERS: tuple[str, ...] = (
    "Дата",
    "Кто сделал",
    "Кому сделал",
    "Тип карты",
    "Сумма",
    "Комментарий",
    "Статус",
)

_MINUS_TX_TYPES = frozenset(
    {
        TxType.debit.value,
        TxType.migrate.value,
        TxType.expire.value,
        TxType.burn.value,
    }
)
_NO_AMOUNT_TX_TYPES = frozenset({TxType.block.value, TxType.unblock.value})
_MONEY_IN_DETAIL = re.compile(
    r"(?:−|-)?\s*\d[\d\s]*\s*(?:,\d{1,2})?\s*₽?",
)


@dataclass(frozen=True)
class JournalExportRow:
    """Одна строка выгрузки журнала или контроля."""

    created_at: datetime
    actor_name: str
    holder_name: str
    card_type: str
    amount_text: str
    comment: str
    status: str


def build_ledger_workbook(
    db: Session,
    *,
    query: str = "",
    tx_filter: str = "all",
) -> bytes:
    """Собирает XLSX журнала операций с колонками для разбора."""
    rows = load_ledger_export_rows(db, query=query, tx_filter=tx_filter)
    return _workbook_bytes(rows, sheet_title="Журнал")


def build_audit_workbook(
    db: Session,
    *,
    query: str = "",
    action_filter: str = "all",
) -> bytes:
    """Собирает XLSX раздела «Контроль» в тех же колонках."""
    rows = load_audit_export_rows(db, query=query, action_filter=action_filter)
    return _workbook_bytes(rows, sheet_title="Контроль")


def ledger_export_filename() -> str:
    """Имя файла выгрузки журнала."""
    return f"zhurnal_{today_msk().strftime('%Y-%m-%d')}.xlsx"


def audit_export_filename() -> str:
    """Имя файла выгрузки контроля."""
    return f"kontrol_{today_msk().strftime('%Y-%m-%d')}.xlsx"


def load_ledger_export_rows(
    db: Session,
    *,
    query: str = "",
    tx_filter: str = "all",
    limit: int = LEDGER_EXPORT_LIMIT,
) -> list[JournalExportRow]:
    """Строки журнала для Excel с типом карты и статусом."""
    holder = aliased(User)
    tx_actor = aliased(User)
    filters: list[ColumnElement] = []
    tx_key = normalize_ledger_tx_filter(tx_filter)
    if tx_key != "all":
        filters.append(Transaction.tx_type == TxType(tx_key))
    search_clause = _text_search_clause(
        db,
        query,
        (
            Certificate.public_number,
            Certificate.short_code,
            holder.full_name,
            holder.phone,
            holder.department,
            tx_actor.full_name,
            Transaction.comment,
            Transaction.restaurant,
            Transaction.order_ref,
        ),
    )
    if search_clause is not None:
        filters.append(search_clause)
    card_type_expr = _card_type_expr().label("card_type")
    rows = db.execute(
        select(
            Transaction,
            holder.full_name,
            tx_actor.full_name,
            card_type_expr,
        )
        .join(Certificate, Transaction.certificate_id == Certificate.id)
        .join(holder, Certificate.holder_id == holder.id)
        .outerjoin(tx_actor, Transaction.actor_id == tx_actor.id)
        .outerjoin(CertificatePart, Transaction.part_id == CertificatePart.id)
        .outerjoin(CardTemplate, Certificate.template_id == CardTemplate.id)
        .outerjoin(Segment, Certificate.segment_id == Segment.id)
        .where(*filters)
        .order_by(Transaction.id.desc())
        .limit(max(1, min(int(limit), LEDGER_EXPORT_LIMIT)))
    ).all()
    undone = _undone_ids(db, [tx.id for tx, *_rest in rows])
    return [
        JournalExportRow(
            created_at=tx.created_at,
            actor_name=(actor_name or "").strip(),
            holder_name=(holder_name or "").strip(),
            card_type=(card_type or "").strip(),
            amount_text=_ledger_amount_text(tx.tx_type.value, tx.amount),
            comment=_ledger_comment(tx),
            status=_ledger_status(tx, tx.id in undone),
        )
        for tx, holder_name, actor_name, card_type in rows
    ]


def load_audit_export_rows(
    db: Session,
    *,
    query: str = "",
    action_filter: str = "all",
    limit: int = AUDIT_EXPORT_LIMIT,
) -> list[JournalExportRow]:
    """Строки контроля для Excel; держатель и тип карты — если цель карта/операция."""
    filters: list[ColumnElement] = []
    action_key = normalize_audit_action_filter(action_filter)
    if action_key != "all":
        filters.append(AuditLog.action == action_key)
    search_clause = _text_search_clause(
        db,
        query,
        (
            User.full_name,
            User.login,
            AuditLog.summary,
            AuditLog.detail,
            AuditLog.action,
            AuditLog.target_type,
        ),
    )
    if search_clause is not None:
        filters.append(search_clause)
    logs = list(
        db.scalars(
            select(AuditLog)
            .outerjoin(User, AuditLog.actor_id == User.id)
            .where(*filters)
            .order_by(AuditLog.id.desc())
            .limit(max(1, min(int(limit), AUDIT_EXPORT_LIMIT)))
        ).all()
    )
    actor_names = _load_actor_names(db, {log.actor_id for log in logs if log.actor_id})
    targets = _resolve_audit_targets(db, logs)
    rows: list[JournalExportRow] = []
    for log in logs:
        holder_name, card_type, amount_text = targets.get(log.id, ("", "", ""))
        rows.append(
            JournalExportRow(
                created_at=log.created_at,
                actor_name=actor_names.get(log.actor_id or 0, "—"),
                holder_name=holder_name,
                card_type=card_type,
                amount_text=amount_text or _amount_from_detail(log.detail),
                comment=_audit_comment(log.summary, log.detail),
                status=action_label(log.action),
            )
        )
    return rows


def _workbook_bytes(rows: list[JournalExportRow], *, sheet_title: str) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.title = sheet_title
    sheet.append(list(_EXPORT_HEADERS))
    for row in rows:
        sheet.append(
            [
                _excel_safe(format_dt(row.created_at)),
                _excel_safe(row.actor_name),
                _excel_safe(row.holder_name),
                _excel_safe(row.card_type),
                _excel_safe(row.amount_text),
                _excel_safe(row.comment),
                _excel_safe(row.status),
            ]
        )
    for index, width in enumerate(_column_widths(), start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _card_type_expr():
    """Тип карты: часть комбо, иначе шаблон, иначе сегмент."""
    return func.coalesce(
        func.nullif(func.trim(CertificatePart.segment_name), ""),
        func.nullif(func.trim(CardTemplate.name), ""),
        Segment.name,
        literal(""),
    )


def _ledger_amount_text(tx_type: str, amount: int) -> str:
    if tx_type in _NO_AMOUNT_TX_TYPES:
        return ""
    plain = format_money_plain(amount)
    if tx_type in _MINUS_TX_TYPES:
        return f"−{plain}"
    return plain


def _ledger_comment(tx: Transaction) -> str:
    parts: list[str] = []
    restaurant = (tx.restaurant or "").strip()
    order_ref = (tx.order_ref or "").strip()
    comment = _public_comment(tx.comment)
    if restaurant:
        parts.append(restaurant)
    if order_ref:
        parts.append(order_ref)
    if comment:
        parts.append(comment)
    return " · ".join(parts)


def _ledger_status(tx: Transaction, undone: bool) -> str:
    if undone:
        return "отменено"
    return tx_label(tx.tx_type, tx.reversal_of_id)


def _public_comment(comment: str) -> str:
    text = (comment or "").strip()
    if not text.startswith("iiko:"):
        return text
    parts = text.split(None, 1)
    return parts[1].strip() if len(parts) > 1 else ""


def _audit_comment(summary: str, detail: str) -> str:
    head = (summary or "").strip()
    tail = (detail or "").strip()
    if head and tail:
        return f"{head} · {tail}"
    return head or tail


def _amount_from_detail(detail: str) -> str:
    text = (detail or "").strip()
    if not text:
        return ""
    match = _MONEY_IN_DETAIL.search(text)
    if match is None:
        return ""
    return match.group(0).strip()


def _load_actor_names(db: Session, actor_ids: set[int]) -> dict[int, str]:
    if not actor_ids:
        return {}
    rows = db.execute(select(User.id, User.full_name).where(User.id.in_(actor_ids))).all()
    return {user_id: name for user_id, name in rows}


def _resolve_audit_targets(
    db: Session,
    logs: list[AuditLog],
) -> dict[int, tuple[str, str, str]]:
    """Для записей контроля подтягивает ФИО, тип карты и сумму операции."""
    cert_ids = {
        log.target_id
        for log in logs
        if log.target_type == "certificate" and log.target_id is not None
    }
    tx_ids = {
        log.target_id
        for log in logs
        if log.target_type == "transaction" and log.target_id is not None
    }
    cert_map = _certificate_targets(db, cert_ids)
    tx_map = _transaction_targets(db, tx_ids)
    resolved: dict[int, tuple[str, str, str]] = {}
    for log in logs:
        if log.target_id is None:
            continue
        if log.target_type == "certificate" and log.target_id in cert_map:
            resolved[log.id] = cert_map[log.target_id]
        elif log.target_type == "transaction" and log.target_id in tx_map:
            resolved[log.id] = tx_map[log.target_id]
    return resolved


def _certificate_targets(
    db: Session,
    certificate_ids: set[int],
) -> dict[int, tuple[str, str, str]]:
    if not certificate_ids:
        return {}
    card_type_expr = func.coalesce(
        func.nullif(func.trim(CardTemplate.name), ""),
        Segment.name,
        literal(""),
    )
    rows = db.execute(
        select(Certificate.id, User.full_name, card_type_expr)
        .join(User, Certificate.holder_id == User.id)
        .outerjoin(CardTemplate, Certificate.template_id == CardTemplate.id)
        .outerjoin(Segment, Certificate.segment_id == Segment.id)
        .where(Certificate.id.in_(certificate_ids))
    ).all()
    return {
        cert_id: ((holder_name or "").strip(), (card_type or "").strip(), "")
        for cert_id, holder_name, card_type in rows
    }


def _transaction_targets(
    db: Session,
    transaction_ids: set[int],
) -> dict[int, tuple[str, str, str]]:
    if not transaction_ids:
        return {}
    card_type_expr = _card_type_expr()
    rows = db.execute(
        select(Transaction, User.full_name, card_type_expr)
        .join(Certificate, Transaction.certificate_id == Certificate.id)
        .join(User, Certificate.holder_id == User.id)
        .outerjoin(CertificatePart, Transaction.part_id == CertificatePart.id)
        .outerjoin(CardTemplate, Certificate.template_id == CardTemplate.id)
        .outerjoin(Segment, Certificate.segment_id == Segment.id)
        .where(Transaction.id.in_(transaction_ids))
    ).all()
    return {
        tx.id: (
            (holder_name or "").strip(),
            (card_type or "").strip(),
            _ledger_amount_text(tx.tx_type.value, tx.amount),
        )
        for tx, holder_name, card_type in rows
    }


def _excel_safe(value: object) -> str:
    if value is None:
        return ""
    text = str(value)
    if text.startswith("="):
        return f"'{text}"
    return text


def _column_widths() -> tuple[int, ...]:
    return (18, 28, 28, 22, 12, 48, 22)
