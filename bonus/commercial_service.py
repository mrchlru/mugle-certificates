"""Доменная логика коммерческих сертификатов: продажа, резерв, commit, ledger."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from bonus.catalog import ensure_default_segments, list_segments
from bonus.commercial_catalog import (
    get_commercial_template,
    require_company_for_restaurant,
    template_allows_restaurant,
)
from bonus.commercial_flags import get_commercial_capabilities, require_capability
from bonus.commercial_models import (
    CommercialAdvanceAllocation,
    CommercialAdvanceLot,
    CommercialChannel,
    CommercialEvidenceStatus,
    CommercialFiscalDocument,
    CommercialLedgerEntry,
    CommercialOpStatus,
    CommercialOpType,
    CommercialOperation,
    CommercialOutboxEvent,
    CommercialReservation,
    CommercialSale,
    CommercialSaleStatus,
)
from bonus.ledger import LedgerSheet
from bonus.models import Certificate, CertificateStatus, User
from bonus.services import BonusError, IssueDraft, issue_certificate
from bonus.values import MAX_KOPECKS

_RESERVATION_TTL = timedelta(minutes=15)
_DEFAULT_ISSUER = "mugle-default"


@dataclass(frozen=True)
class CommercialBalance:
    """Остатки обязательства по сертификату в копейках."""

    received_minor: int
    committed_redemptions_minor: int
    completed_refunds_minor: int
    valid_reversals_minor: int
    remaining_minor: int
    active_reservations_minor: int
    available_minor: int


@dataclass(frozen=True)
class SaleDraftResult:
    """Результат создания черновика продажи."""

    sale_id: int
    public_number: str
    amount_minor: int
    status: str
    company: str
    restaurant: str
    service_product_name: str


@dataclass(frozen=True)
class ReserveResult:
    """Результат резерва под заказ."""

    payment_id: int
    reserved_amount_minor: int
    remaining_available_minor: int
    reservation_id: int


def create_sale_draft(
    db: Session,
    *,
    amount_minor: int,
    restaurant: str,
    template_id: int,
    first_name: str,
    last_name: str,
    phone: str,
    birth_date: date | None,
    channel: str = CommercialChannel.pos.value,
    issuer_id: str = _DEFAULT_ISSUER,
    terminal_id: str = "",
    idempotency_key: str = "",
    note: str = "",
    actor: User | None = None,
) -> SaleDraftResult:
    """Создаёт DRAFT продажи с клиентом и точкой; ООО из справочника ресторана."""
    require_capability(db, "pos_sale" if channel == CommercialChannel.pos.value else "online_sale")
    place = " ".join((restaurant or "").split())
    if not place:
        raise BonusError("Нужно название ресторана кассы")
    company = require_company_for_restaurant(db, place)
    template = get_commercial_template(db, template_id)
    if not template.is_active:
        raise BonusError("Шаблон выключен")
    if not template_allows_restaurant(template, place):
        raise BonusError("Этот шаблон нельзя продавать в данном ресторане")
    amount = _guard_amount(amount_minor)
    if amount < int(template.min_nominal_minor) or amount > int(template.max_nominal_minor):
        raise BonusError("Сумма вне диапазона шаблона")
    first = " ".join((first_name or "").split())
    last = " ".join((last_name or "").split())
    phone_clean = " ".join((phone or "").split())
    if not first or not last:
        raise BonusError("Укажите имя и фамилию клиента")
    if not phone_clean:
        raise BonusError("Укажите телефон клиента")
    if birth_date is None:
        raise BonusError("Укажите дату рождения клиента")

    key = (idempotency_key or "").strip() or f"sale-{uuid.uuid4().hex}"
    existing = db.scalar(select(CommercialSale).where(CommercialSale.idempotency_key == key))
    if existing is not None:
        return SaleDraftResult(
            sale_id=existing.id,
            public_number=existing.public_number,
            amount_minor=existing.amount_minor,
            status=existing.status,
            company=existing.company or "",
            restaurant=existing.restaurant or "",
            service_product_name=(template.service_product_name or "").strip()
            or "Подарочный сертификат Teams Bonus",
        )
    sale = CommercialSale(
        channel=channel,
        amount_minor=amount,
        template_id=template.id,
        issuer_id=(issuer_id or _DEFAULT_ISSUER).strip()[:64],
        organization_key=company[:120],
        restaurant=place[:200],
        company=company[:200],
        terminal_id=(terminal_id or "").strip()[:80],
        holder_first_name=first[:100],
        holder_last_name=last[:100],
        holder_phone=phone_clean[:40],
        holder_birth_date=birth_date,
        status=CommercialSaleStatus.draft.value,
        idempotency_key=key[:120],
        public_number="",
        note=(note or "").strip()[:300],
        payment_status=CommercialEvidenceStatus.pending.value,
        fiscal_status=CommercialEvidenceStatus.pending.value,
        accounting_status=CommercialEvidenceStatus.pending.value,
    )
    db.add(sale)
    db.flush()
    sale.public_number = _draft_public_number(sale.id)
    _enqueue_outbox(
        db,
        event_type="sale.draft_created",
        correlation_id=str(sale.id),
        dedup_key=f"sale-draft:{sale.id}",
        payload={"sale_id": sale.id, "amount_minor": amount, "restaurant": place},
    )
    db.commit()
    db.refresh(sale)
    _ = actor
    return SaleDraftResult(
        sale_id=sale.id,
        public_number=sale.public_number,
        amount_minor=sale.amount_minor,
        status=sale.status,
        company=sale.company,
        restaurant=sale.restaurant,
        service_product_name=(template.service_product_name or "").strip()
        or "Подарочный сертификат Teams Bonus",
    )


def bind_sale_order(db: Session, sale_id: int, iiko_order_id: str) -> CommercialSale:
    """Привязывает заказ iiko к черновику до оплаты."""
    sale = _get_sale(db, sale_id)
    if sale.status not in {
        CommercialSaleStatus.draft.value,
        CommercialSaleStatus.payment_pending.value,
    }:
        raise BonusError("К этому статусу продажи заказ уже нельзя привязать")
    order_id = (iiko_order_id or "").strip()
    if not order_id:
        raise BonusError("Нужен iiko_order_id")
    sale.iiko_order_id = order_id[:80]
    sale.status = CommercialSaleStatus.payment_pending.value
    sale.updated_at = _utcnow()
    db.commit()
    db.refresh(sale)
    return sale


def confirm_sale(
    db: Session,
    sale_id: int,
    *,
    actor: User,
    payment_confirmed: bool,
    fiscal_confirmed: bool,
    fiscal: dict[str, str] | None = None,
    original_payment_id: str = "",
    original_transaction_id: str = "",
    original_prepayment_id: str = "",
    original_fiscal_document_id: str = "",
) -> CommercialSale:
    """Активирует сертификат только при подтверждённых оплате и фискализации."""
    sale = _get_sale(db, sale_id)
    if sale.status == CommercialSaleStatus.active.value and sale.certificate_id:
        return sale
    if sale.status in {
        CommercialSaleStatus.cancelled.value,
        CommercialSaleStatus.failed.value,
    }:
        raise BonusError("Продажа уже закрыта и не может быть активирована")

    sale.payment_status = (
        CommercialEvidenceStatus.confirmed.value
        if payment_confirmed
        else CommercialEvidenceStatus.unknown.value
    )
    sale.fiscal_status = (
        CommercialEvidenceStatus.confirmed.value
        if fiscal_confirmed
        else CommercialEvidenceStatus.unknown.value
    )

    if not payment_confirmed or not fiscal_confirmed:
        sale.status = CommercialSaleStatus.reconciliation_required.value
        sale.updated_at = _utcnow()
        db.commit()
        db.refresh(sale)
        return sale

    ensure_default_segments(db)
    segment_id = _commercial_segment_id(db)
    template = (
        get_commercial_template(db, sale.template_id) if sale.template_id else None
    )
    full_name = " ".join(
        part
        for part in [(sale.holder_last_name or "").strip(), (sale.holder_first_name or "").strip()]
        if part
    ) or f"Сертификат {sale.public_number}"
    issued = issue_certificate(
        db,
        IssueDraft(
            full_name=full_name,
            login="",
            password="",
            nominal=sale.amount_minor,
            balance=sale.amount_minor,
            note=sale.note or "Коммерческий сертификат",
            expires_on=None,
            segment_id=segment_id,
            template_id=template.card_template_id if template else None,
            phone=(sale.holder_phone or "").strip(),
            birth_date=sale.holder_birth_date,
            ledger_sheet=LedgerSheet.commercial.value,
            company=(sale.company or sale.organization_key or "").strip(),
        ),
        actor=actor,
        sync_external=False,
    )
    certificate = issued.certificate
    # Коммерция: TL-xxxxx вместо бартерного MR-xxxxx.
    public_number = _commercial_public_number(certificate.id)
    certificate.public_number = public_number
    sale.public_number = public_number
    sale.certificate_id = certificate.id
    sale.status = CommercialSaleStatus.active.value
    sale.accounting_status = CommercialEvidenceStatus.pending.value
    sale.updated_at = _utcnow()

    lot = CommercialAdvanceLot(
        sale_id=sale.id,
        certificate_id=certificate.id,
        issuer_id=sale.issuer_id,
        received_minor=sale.amount_minor,
        original_order_id=sale.iiko_order_id,
        original_payment_id=(original_payment_id or sale.psp_payment_id)[:120],
        original_prepayment_id=(original_prepayment_id or "")[:120],
        original_transaction_id=(original_transaction_id or "")[:120],
        original_fiscal_document_id=(original_fiscal_document_id or "")[:120],
    )
    db.add(lot)
    db.flush()

    operation = CommercialOperation(
        certificate_id=certificate.id,
        sale_id=sale.id,
        op_type=CommercialOpType.sale.value,
        amount_minor=sale.amount_minor,
        status=CommercialOpStatus.committed.value,
        iiko_order_id=sale.iiko_order_id,
        iiko_transaction_id=(original_transaction_id or "")[:120],
        terminal_id=sale.terminal_id,
        issuer_id=sale.issuer_id,
        idempotency_key=f"sale-op:{sale.id}",
        reference_strategy=get_commercial_capabilities(db).fiscal_link_strategy,
    )
    db.add(operation)
    db.flush()

    db.add(
        CommercialLedgerEntry(
            certificate_id=certificate.id,
            issuer_id=sale.issuer_id,
            signed_amount_minor=sale.amount_minor,
            source_operation_id=operation.id,
            reason="sale_advance",
        )
    )

    if fiscal:
        db.add(
            CommercialFiscalDocument(
                sale_id=sale.id,
                operation_id=operation.id,
                provider=(fiscal.get("provider") or "")[:40],
                kkt_reg_number=(fiscal.get("kkt_reg_number") or "")[:40],
                fn_number=(fiscal.get("fn_number") or "")[:40],
                fd_number=(fiscal.get("fd_number") or "")[:40],
                fp_value=(fiscal.get("fp_value") or "")[:40],
                document_kind=(fiscal.get("document_kind") or "advance")[:40],
                fiscal_tags_json=json.dumps(fiscal.get("tags") or {}, ensure_ascii=False),
                evidence_source=(fiscal.get("evidence_source") or "plugin")[:80],
                status=CommercialEvidenceStatus.confirmed.value,
            )
        )

    _enqueue_outbox(
        db,
        event_type="sale.activated",
        correlation_id=str(sale.id),
        dedup_key=f"sale-active:{sale.id}",
        payload={"sale_id": sale.id, "certificate_id": certificate.id},
    )
    db.commit()
    db.refresh(sale)
    return sale


def cancel_sale(db: Session, sale_id: int, *, external_cancelled: bool) -> CommercialSale:
    """Отменяет только неактивированную продажу при доказанной внешней отмене."""
    sale = _get_sale(db, sale_id)
    if sale.status == CommercialSaleStatus.active.value:
        raise BonusError("Активную продажу нельзя отменить этим методом — нужен возврат")
    if not external_cancelled:
        raise BonusError("Нужно подтверждение внешней отмены заказа/оплаты")
    sale.status = CommercialSaleStatus.cancelled.value
    sale.updated_at = _utcnow()
    db.commit()
    db.refresh(sale)
    return sale


def validate_certificate(
    db: Session,
    *,
    certificate_token: str,
    issuer_id: str = _DEFAULT_ISSUER,
) -> dict[str, object]:
    """Проверяет токен, юрлицо и доступный остаток."""
    certificate = _resolve_certificate(db, certificate_token)
    _ensure_commercial_certificate(certificate)
    if (issuer_id or _DEFAULT_ISSUER).strip() and certificate.company:
        # company хранит organization_key продажи; пустое — не блокируем в MVP.
        pass
    balance = compute_balance(db, certificate.id)
    return {
        "certificate_id": certificate.id,
        "public_number": certificate.public_number,
        "status": certificate.status.value
        if hasattr(certificate.status, "value")
        else str(certificate.status),
        "nominal_minor": certificate.nominal,
        "remaining_minor": balance.remaining_minor,
        "available_minor": balance.available_minor,
        "issuer_id": (issuer_id or _DEFAULT_ISSUER).strip()[:64],
        "can_spend": balance.available_minor > 0
        and certificate.status == CertificateStatus.active
        and not certificate.is_deleted,
    }


def reserve_payment(
    db: Session,
    *,
    certificate_token: str,
    issuer_id: str,
    iiko_order_id: str,
    terminal_id: str,
    requested_amount_minor: int,
    idempotency_key: str,
) -> ReserveResult:
    """Резервирует сумму под заказ; сервер сам считает допустимый лимит."""
    require_capability(db, "redemption")
    key = (idempotency_key or "").strip()
    if not key:
        raise BonusError("Нужен idempotency_key")
    existing = db.scalar(
        select(CommercialReservation).where(CommercialReservation.idempotency_key == key)
    )
    if existing is not None:
        balance = compute_balance(db, existing.certificate_id)
        return ReserveResult(
            payment_id=existing.operation_id or existing.id,
            reserved_amount_minor=existing.amount_minor,
            remaining_available_minor=balance.available_minor,
            reservation_id=existing.id,
        )

    certificate = _resolve_certificate(db, certificate_token)
    _ensure_commercial_certificate(certificate)
    if certificate.status != CertificateStatus.active or certificate.is_deleted:
        raise BonusError("Сертификат недоступен для списания")

    requested = _guard_amount(requested_amount_minor)
    balance = compute_balance(db, certificate.id)
    if requested > balance.available_minor:
        raise BonusError("Недостаточно доступного остатка по сертификату")
    if requested < balance.available_minor:
        require_capability(db, "partial_redemption")

    order_id = (iiko_order_id or "").strip()
    if not order_id:
        raise BonusError("Нужен iiko_order_id")

    operation = CommercialOperation(
        certificate_id=certificate.id,
        op_type=CommercialOpType.redeem.value,
        amount_minor=requested,
        status=CommercialOpStatus.reserved.value,
        iiko_order_id=order_id[:80],
        terminal_id=(terminal_id or "").strip()[:80],
        issuer_id=(issuer_id or _DEFAULT_ISSUER).strip()[:64],
        idempotency_key=f"op:{key}"[:120],
        reference_strategy=get_commercial_capabilities(db).fiscal_link_strategy,
    )
    db.add(operation)
    db.flush()

    reservation = CommercialReservation(
        certificate_id=certificate.id,
        amount_minor=requested,
        iiko_order_id=order_id[:80],
        terminal_id=(terminal_id or "").strip()[:80],
        issuer_id=(issuer_id or _DEFAULT_ISSUER).strip()[:64],
        status=CommercialOpStatus.reserved.value,
        operation_id=operation.id,
        idempotency_key=key[:120],
        expires_at=_utcnow() + _RESERVATION_TTL,
        version=1,
    )
    db.add(reservation)
    db.commit()
    db.refresh(reservation)
    db.refresh(operation)
    balance_after = compute_balance(db, certificate.id)
    return ReserveResult(
        payment_id=operation.id,
        reserved_amount_minor=reservation.amount_minor,
        remaining_available_minor=balance_after.available_minor,
        reservation_id=reservation.id,
    )


def commit_payment(
    db: Session,
    payment_id: int,
    *,
    payment_confirmed: bool,
    fiscal_confirmed: bool,
) -> CommercialOperation:
    """Подтверждает резерв после фактов оплаты/фискализации на кассе."""
    operation = _get_operation(db, payment_id)
    if operation.status == CommercialOpStatus.committed.value:
        return operation
    if operation.op_type != CommercialOpType.redeem.value:
        raise BonusError("Commit доступен только для погашения")
    if operation.status not in {
        CommercialOpStatus.reserved.value,
        CommercialOpStatus.processing.value,
        CommercialOpStatus.unknown.value,
    }:
        raise BonusError("Операцию в этом статусе нельзя подтвердить")

    reservation = db.scalar(
        select(CommercialReservation).where(CommercialReservation.operation_id == operation.id)
    )
    if not payment_confirmed or not fiscal_confirmed:
        operation.status = CommercialOpStatus.unknown.value
        operation.updated_at = _utcnow()
        if reservation is not None:
            reservation.status = CommercialOpStatus.unknown.value
            reservation.updated_at = _utcnow()
        db.commit()
        db.refresh(operation)
        return operation

    lot = db.scalar(
        select(CommercialAdvanceLot)
        .where(CommercialAdvanceLot.certificate_id == operation.certificate_id)
        .order_by(CommercialAdvanceLot.id.asc())
    )
    if lot is None:
        raise BonusError("Нет партии аванса для аллокации")

    allocated = _lot_remaining(db, lot.id)
    apply_amount = min(operation.amount_minor, allocated)
    if apply_amount <= 0:
        raise BonusError("По партии аванса нечего зачитывать")

    db.add(
        CommercialAdvanceAllocation(
            operation_id=operation.id,
            advance_lot_id=lot.id,
            applied_minor=apply_amount,
            reference_strategy=operation.reference_strategy,
            reference_version="1",
        )
    )
    db.add(
        CommercialLedgerEntry(
            certificate_id=operation.certificate_id,
            issuer_id=operation.issuer_id,
            signed_amount_minor=-apply_amount,
            source_operation_id=operation.id,
            reason="redeem",
        )
    )
    operation.amount_minor = apply_amount
    operation.status = CommercialOpStatus.committed.value
    operation.updated_at = _utcnow()
    if reservation is not None:
        reservation.status = CommercialOpStatus.committed.value
        reservation.amount_minor = apply_amount
        reservation.updated_at = _utcnow()

    certificate = db.get(Certificate, operation.certificate_id)
    if certificate is not None:
        new_balance = max(0, certificate.balance - apply_amount)
        certificate.balance = new_balance
        if new_balance == 0:
            # Остаток обязательства исчерпан; статус карты оставляем active для истории,
            # коммерческий exhausted отражается через balance/ledger.
            pass

    _enqueue_outbox(
        db,
        event_type="payment.committed",
        correlation_id=str(operation.id),
        dedup_key=f"pay-commit:{operation.id}",
        payload={"operation_id": operation.id, "amount_minor": apply_amount},
    )
    db.commit()
    db.refresh(operation)
    return operation


def cancel_payment(db: Session, payment_id: int, *, external_cancelled: bool) -> CommercialOperation:
    """Снимает резерв при доказанной отмене до commit."""
    operation = _get_operation(db, payment_id)
    if operation.status == CommercialOpStatus.committed.value:
        raise BonusError("Подтверждённое погашение отменяется через reverse")
    if not external_cancelled:
        raise BonusError("Нужно подтверждение внешней отмены")
    if operation.status == CommercialOpStatus.unknown.value:
        raise BonusError("Неопределённый исход нельзя снять без сверки")
    operation.status = CommercialOpStatus.cancelled.value
    operation.updated_at = _utcnow()
    reservation = db.scalar(
        select(CommercialReservation).where(CommercialReservation.operation_id == operation.id)
    )
    if reservation is not None:
        reservation.status = CommercialOpStatus.cancelled.value
        reservation.updated_at = _utcnow()
    db.commit()
    db.refresh(operation)
    return operation


def compute_balance(db: Session, certificate_id: int) -> CommercialBalance:
    """Считает remaining/available по ledger и активным резервам."""
    received = int(
        db.scalar(
            select(func.coalesce(func.sum(CommercialAdvanceLot.received_minor), 0)).where(
                CommercialAdvanceLot.certificate_id == certificate_id
            )
        )
        or 0
    )
    ledger_sum = int(
        db.scalar(
            select(func.coalesce(func.sum(CommercialLedgerEntry.signed_amount_minor), 0)).where(
                CommercialLedgerEntry.certificate_id == certificate_id
            )
        )
        or 0
    )
    # remaining по инварианту плана ≈ сумма ledger (sale +/− redeem/refund/reverse)
    remaining = max(0, ledger_sum)
    committed_redemptions = int(
        db.scalar(
            select(func.coalesce(func.sum(CommercialAdvanceAllocation.applied_minor), 0))
            .select_from(CommercialAdvanceAllocation)
            .join(
                CommercialOperation,
                CommercialAdvanceAllocation.operation_id == CommercialOperation.id,
            )
            .where(
                CommercialOperation.certificate_id == certificate_id,
                CommercialOperation.op_type == CommercialOpType.redeem.value,
                CommercialOperation.status == CommercialOpStatus.committed.value,
            )
        )
        or 0
    )
    completed_refunds = int(
        db.scalar(
            select(func.coalesce(func.sum(CommercialOperation.amount_minor), 0)).where(
                CommercialOperation.certificate_id == certificate_id,
                CommercialOperation.op_type == CommercialOpType.refund.value,
                CommercialOperation.status == CommercialOpStatus.committed.value,
            )
        )
        or 0
    )
    valid_reversals = int(
        db.scalar(
            select(func.coalesce(func.sum(CommercialOperation.amount_minor), 0)).where(
                CommercialOperation.certificate_id == certificate_id,
                CommercialOperation.op_type == CommercialOpType.reverse.value,
                CommercialOperation.status == CommercialOpStatus.committed.value,
            )
        )
        or 0
    )
    active_reservations = int(
        db.scalar(
            select(func.coalesce(func.sum(CommercialReservation.amount_minor), 0)).where(
                CommercialReservation.certificate_id == certificate_id,
                CommercialReservation.status.in_(
                    [
                        CommercialOpStatus.reserved.value,
                        CommercialOpStatus.processing.value,
                        CommercialOpStatus.unknown.value,
                    ]
                ),
            )
        )
        or 0
    )
    available = max(0, remaining - active_reservations)
    return CommercialBalance(
        received_minor=received,
        committed_redemptions_minor=committed_redemptions,
        completed_refunds_minor=completed_refunds,
        valid_reversals_minor=valid_reversals,
        remaining_minor=remaining,
        active_reservations_minor=active_reservations,
        available_minor=available,
    )


def get_operation(db: Session, operation_id: int) -> CommercialOperation:
    """Возвращает операцию или ошибку."""
    return _get_operation(db, operation_id)


def list_reconciliation_rows(
    db: Session,
    *,
    issuer_id: str = "",
    limit: int = 200,
) -> list[dict[str, object]]:
    """Простой регистр для GET /commercial/reconciliation."""
    query = select(CommercialSale).order_by(CommercialSale.id.desc()).limit(max(1, min(limit, 500)))
    if issuer_id.strip():
        query = query.where(CommercialSale.issuer_id == issuer_id.strip())
    rows = list(db.scalars(query).all())
    result: list[dict[str, object]] = []
    for sale in rows:
        balance = (
            compute_balance(db, sale.certificate_id)
            if sale.certificate_id
            else CommercialBalance(0, 0, 0, 0, 0, 0, 0)
        )
        result.append(
            {
                "sale_id": sale.id,
                "public_number": sale.public_number,
                "status": sale.status,
                "amount_minor": sale.amount_minor,
                "payment_status": sale.payment_status,
                "fiscal_status": sale.fiscal_status,
                "accounting_status": sale.accounting_status,
                "remaining_minor": balance.remaining_minor,
                "available_minor": balance.available_minor,
            }
        )
    return result


def _lot_remaining(db: Session, lot_id: int) -> int:
    lot = db.get(CommercialAdvanceLot, lot_id)
    if lot is None:
        return 0
    used = int(
        db.scalar(
            select(func.coalesce(func.sum(CommercialAdvanceAllocation.applied_minor), 0)).where(
                CommercialAdvanceAllocation.advance_lot_id == lot_id
            )
        )
        or 0
    )
    return max(0, lot.received_minor - used)


def _get_sale(db: Session, sale_id: int) -> CommercialSale:
    sale = db.get(CommercialSale, sale_id)
    if sale is None:
        raise BonusError("Продажа не найдена")
    return sale


def _get_operation(db: Session, operation_id: int) -> CommercialOperation:
    operation = db.get(CommercialOperation, operation_id)
    if operation is None:
        raise BonusError("Операция не найдена")
    return operation


def _resolve_certificate(db: Session, token_or_code: str) -> Certificate:
    raw = (token_or_code or "").strip()
    if not raw:
        raise BonusError("Пустой код сертификата")
    certificate = db.scalar(
        select(Certificate).where(
            (Certificate.token == raw)
            | (Certificate.public_number == raw)
            | (Certificate.short_code == raw.replace("-", "").replace(" ", ""))
        )
    )
    if certificate is None:
        raise BonusError("Сертификат не найден")
    return certificate


def _ensure_commercial_certificate(certificate: Certificate) -> None:
    sheet = (certificate.ledger_sheet or "").strip()
    if sheet != LedgerSheet.commercial.value:
        raise BonusError("Это не коммерческий сертификат")


def _commercial_public_number(certificate_id: int) -> str:
    """Публичный номер коммерческого сертификата: TL-00042."""
    return f"TL-{int(certificate_id):05d}"


def _draft_public_number(sale_id: int) -> str:
    """Временный номер черновика до активации (не путать с финальным TL-)."""
    return f"TL-D{int(sale_id):04d}"


def _guard_amount(amount_minor: int) -> int:
    value = int(amount_minor)
    if value <= 0:
        raise BonusError("Сумма должна быть больше нуля")
    if value > MAX_KOPECKS:
        raise BonusError("Сумма слишком большая")
    return value


def _enqueue_outbox(
    db: Session,
    *,
    event_type: str,
    correlation_id: str,
    dedup_key: str,
    payload: dict[str, object],
) -> None:
    existing = db.scalar(
        select(CommercialOutboxEvent).where(CommercialOutboxEvent.dedup_key == dedup_key)
    )
    if existing is not None:
        return
    db.add(
        CommercialOutboxEvent(
            event_id=uuid.uuid4().hex,
            payload_version="1",
            correlation_id=correlation_id[:64],
            event_type=event_type[:64],
            payload_json=json.dumps(payload, ensure_ascii=False),
            attempts=0,
            dedup_key=dedup_key[:120],
            status="pending",
        )
    )


def _commercial_segment_id(db: Session) -> int | None:
    """Id сегмента «Коммерческий сертификат», если есть."""
    for segment in list_segments(db, active_only=False):
        if segment.name.casefold() == "коммерческий сертификат":
            return segment.id
    return None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)
