"""Модели учёта коммерческих подарочных сертификатов (аванс в рублях).

Не заменяют бартерный процессинг: отдельный ledger_sheet=commercial и
отдельные таблицы продаж/авансов/резервов. Все суммы — копейки.
"""

from __future__ import annotations

import enum
from datetime import date, datetime, timezone

from sqlalchemy import Date, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from bonus.models import Base


class CommercialSaleStatus(str, enum.Enum):
    """Жизненный цикл продажи сертификата."""

    draft = "draft"
    payment_pending = "payment_pending"
    fiscal_pending = "fiscal_pending"
    active = "active"
    cancelled = "cancelled"
    failed = "failed"
    reconciliation_required = "reconciliation_required"


class CommercialCertStatus(str, enum.Enum):
    """Статус коммерческого сертификата как обязательства."""

    pending = "pending"
    active = "active"
    exhausted = "exhausted"
    blocked = "blocked"
    refunded = "refunded"


class CommercialOpType(str, enum.Enum):
    """Тип операции по коммерческому сертификату."""

    sale = "sale"
    redeem = "redeem"
    refund = "refund"
    reverse = "reverse"


class CommercialOpStatus(str, enum.Enum):
    """Статус операции."""

    reserved = "reserved"
    processing = "processing"
    confirmed = "confirmed"
    committed = "committed"
    cancelled = "cancelled"
    unknown = "unknown"
    reversed = "reversed"


class CommercialChannel(str, enum.Enum):
    """Канал продажи."""

    pos = "pos"
    online = "online"
    manual = "manual"


class CommercialEvidenceStatus(str, enum.Enum):
    """Независимый статус фискального/финансового факта."""

    pending = "pending"
    confirmed = "confirmed"
    mismatch = "mismatch"
    unknown = "unknown"


class CommercialTemplate(Base):
    """Коммерческий шаблон продажи: номинал, визуал, разрешённые рестораны."""

    __tablename__ = "commercial_templates"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    is_active: Mapped[bool] = mapped_column(default=True)
    card_template_id: Mapped[int | None] = mapped_column(
        ForeignKey("card_templates.id"), nullable=True, index=True
    )
    default_nominal_minor: Mapped[int] = mapped_column(Integer, default=0)
    min_nominal_minor: Mapped[int] = mapped_column(Integer, default=100)
    max_nominal_minor: Mapped[int] = mapped_column(Integer, default=10_000_000)
    service_product_name: Mapped[str] = mapped_column(
        String(200), default="Подарочный сертификат Teams Bonus"
    )
    # JSON-массив имён ресторанов; пустой список = шаблон нигде не продаётся.
    allowed_restaurants_json: Mapped[str] = mapped_column(Text, default="[]")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: _utcnow()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: _utcnow()
    )


class CommercialSale(Base):
    """Черновик и подтверждённая продажа коммерческого сертификата."""

    __tablename__ = "commercial_sales"
    __table_args__ = (UniqueConstraint("idempotency_key", name="uq_commercial_sale_idem"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    certificate_id: Mapped[int | None] = mapped_column(
        ForeignKey("certificates.id"), nullable=True, index=True
    )
    template_id: Mapped[int | None] = mapped_column(
        ForeignKey("commercial_templates.id"), nullable=True, index=True
    )
    channel: Mapped[str] = mapped_column(String(16), default=CommercialChannel.pos.value)
    amount_minor: Mapped[int] = mapped_column(Integer, default=0)
    currency: Mapped[str] = mapped_column(String(3), default="RUB")
    issuer_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    organization_key: Mapped[str] = mapped_column(String(120), default="")
    restaurant: Mapped[str] = mapped_column(String(200), default="")
    company: Mapped[str] = mapped_column(String(200), default="")
    terminal_id: Mapped[str] = mapped_column(String(80), default="")
    iiko_order_id: Mapped[str] = mapped_column(String(80), default="")
    psp_payment_id: Mapped[str] = mapped_column(String(120), default="")
    holder_first_name: Mapped[str] = mapped_column(String(100), default="")
    holder_last_name: Mapped[str] = mapped_column(String(100), default="")
    holder_phone: Mapped[str] = mapped_column(String(40), default="")
    holder_birth_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    payment_status: Mapped[str] = mapped_column(
        String(24), default=CommercialEvidenceStatus.pending.value
    )
    fiscal_status: Mapped[str] = mapped_column(
        String(24), default=CommercialEvidenceStatus.pending.value
    )
    accounting_status: Mapped[str] = mapped_column(
        String(24), default=CommercialEvidenceStatus.pending.value
    )
    status: Mapped[str] = mapped_column(
        String(32), default=CommercialSaleStatus.draft.value, index=True
    )
    idempotency_key: Mapped[str] = mapped_column(String(120), default="")
    public_number: Mapped[str] = mapped_column(String(16), default="")
    note: Mapped[str] = mapped_column(String(300), default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: _utcnow(), index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: _utcnow()
    )


class CommercialAdvanceLot(Base):
    """Партия полученного аванса (одна продажа = один lot в MVP)."""

    __tablename__ = "commercial_advance_lots"

    id: Mapped[int] = mapped_column(primary_key=True)
    sale_id: Mapped[int] = mapped_column(ForeignKey("commercial_sales.id"), index=True)
    certificate_id: Mapped[int] = mapped_column(ForeignKey("certificates.id"), index=True)
    issuer_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    received_minor: Mapped[int] = mapped_column(Integer, default=0)
    original_order_id: Mapped[str] = mapped_column(String(80), default="")
    original_payment_id: Mapped[str] = mapped_column(String(120), default="")
    original_prepayment_id: Mapped[str] = mapped_column(String(120), default="")
    original_transaction_id: Mapped[str] = mapped_column(String(120), default="")
    original_fiscal_document_id: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: _utcnow()
    )


class CommercialOperation(Base):
    """Продажа, погашение, возврат или реверс по сертификату."""

    __tablename__ = "commercial_operations"
    __table_args__ = (UniqueConstraint("idempotency_key", name="uq_commercial_op_idem"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    certificate_id: Mapped[int] = mapped_column(ForeignKey("certificates.id"), index=True)
    sale_id: Mapped[int | None] = mapped_column(
        ForeignKey("commercial_sales.id"), nullable=True, index=True
    )
    parent_operation_id: Mapped[int | None] = mapped_column(
        ForeignKey("commercial_operations.id"), nullable=True
    )
    op_type: Mapped[str] = mapped_column(String(16), index=True)
    amount_minor: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(
        String(24), default=CommercialOpStatus.reserved.value, index=True
    )
    iiko_order_id: Mapped[str] = mapped_column(String(80), default="")
    iiko_payment_id: Mapped[str] = mapped_column(String(120), default="")
    iiko_transaction_id: Mapped[str] = mapped_column(String(120), default="")
    terminal_id: Mapped[str] = mapped_column(String(80), default="")
    issuer_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    idempotency_key: Mapped[str] = mapped_column(String(120), default="")
    reference_strategy: Mapped[str] = mapped_column(String(64), default="unset")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: _utcnow(), index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: _utcnow()
    )


class CommercialAdvanceAllocation(Base):
    """Связь погашения с исходной партией аванса."""

    __tablename__ = "commercial_advance_allocations"

    id: Mapped[int] = mapped_column(primary_key=True)
    operation_id: Mapped[int] = mapped_column(
        ForeignKey("commercial_operations.id"), index=True
    )
    advance_lot_id: Mapped[int] = mapped_column(
        ForeignKey("commercial_advance_lots.id"), index=True
    )
    applied_minor: Mapped[int] = mapped_column(Integer, default=0)
    reference_strategy: Mapped[str] = mapped_column(String(64), default="unset")
    reference_version: Mapped[str] = mapped_column(String(40), default="0")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: _utcnow()
    )


class CommercialFiscalDocument(Base):
    """Фискальные реквизиты продажи или погашения (без подставных ID)."""

    __tablename__ = "commercial_fiscal_documents"

    id: Mapped[int] = mapped_column(primary_key=True)
    sale_id: Mapped[int | None] = mapped_column(
        ForeignKey("commercial_sales.id"), nullable=True, index=True
    )
    operation_id: Mapped[int | None] = mapped_column(
        ForeignKey("commercial_operations.id"), nullable=True, index=True
    )
    provider: Mapped[str] = mapped_column(String(40), default="")
    kkt_reg_number: Mapped[str] = mapped_column(String(40), default="")
    fn_number: Mapped[str] = mapped_column(String(40), default="")
    fd_number: Mapped[str] = mapped_column(String(40), default="")
    fp_value: Mapped[str] = mapped_column(String(40), default="")
    document_kind: Mapped[str] = mapped_column(String(40), default="")
    fiscal_tags_json: Mapped[str] = mapped_column(Text, default="")
    evidence_source: Mapped[str] = mapped_column(String(80), default="")
    status: Mapped[str] = mapped_column(
        String(24), default=CommercialEvidenceStatus.pending.value
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: _utcnow()
    )


class CommercialLedgerEntry(Base):
    """Append-only запись внутреннего ledger обязательств (копейки)."""

    __tablename__ = "commercial_ledger_entries"

    id: Mapped[int] = mapped_column(primary_key=True)
    certificate_id: Mapped[int] = mapped_column(ForeignKey("certificates.id"), index=True)
    issuer_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    signed_amount_minor: Mapped[int] = mapped_column(Integer)
    currency: Mapped[str] = mapped_column(String(3), default="RUB")
    source_operation_id: Mapped[int | None] = mapped_column(
        ForeignKey("commercial_operations.id"), nullable=True, index=True
    )
    reversal_of_id: Mapped[int | None] = mapped_column(
        ForeignKey("commercial_ledger_entries.id"), nullable=True
    )
    reason: Mapped[str] = mapped_column(String(80), default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: _utcnow(), index=True
    )


class CommercialReservation(Base):
    """Резерв суммы под конкретный заказ до фискализации/commit."""

    __tablename__ = "commercial_reservations"
    __table_args__ = (UniqueConstraint("idempotency_key", name="uq_commercial_res_idem"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    certificate_id: Mapped[int] = mapped_column(ForeignKey("certificates.id"), index=True)
    amount_minor: Mapped[int] = mapped_column(Integer, default=0)
    iiko_order_id: Mapped[str] = mapped_column(String(80), default="", index=True)
    terminal_id: Mapped[str] = mapped_column(String(80), default="")
    issuer_id: Mapped[str] = mapped_column(String(64), default="")
    status: Mapped[str] = mapped_column(
        String(24), default=CommercialOpStatus.reserved.value, index=True
    )
    operation_id: Mapped[int | None] = mapped_column(
        ForeignKey("commercial_operations.id"), nullable=True
    )
    idempotency_key: Mapped[str] = mapped_column(String(120), default="")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: _utcnow()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: _utcnow()
    )


class CommercialOutboxEvent(Base):
    """Исходящие события интеграции (saga/outbox)."""

    __tablename__ = "commercial_outbox_events"
    __table_args__ = (UniqueConstraint("dedup_key", name="uq_commercial_outbox_dedup"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    payload_version: Mapped[str] = mapped_column(String(16), default="1")
    correlation_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    event_type: Mapped[str] = mapped_column(String(64), default="")
    payload_json: Mapped[str] = mapped_column(Text, default="")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    dedup_key: Mapped[str] = mapped_column(String(120), default="")
    status: Mapped[str] = mapped_column(String(24), default="pending", index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: _utcnow()
    )


class CommercialReconciliationIssue(Base):
    """Расхождение сверки для ручного разбора."""

    __tablename__ = "commercial_reconciliation_issues"

    id: Mapped[int] = mapped_column(primary_key=True)
    issuer_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    expected_json: Mapped[str] = mapped_column(Text, default="")
    actual_json: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str] = mapped_column(String(80), default="")
    status: Mapped[str] = mapped_column(String(24), default="open", index=True)
    reviewer: Mapped[str] = mapped_column(String(120), default="")
    resolution: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: _utcnow(), index=True
    )
    resolved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)
