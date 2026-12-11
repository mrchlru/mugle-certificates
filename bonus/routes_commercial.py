"""API коммерческих подарочных сертификатов для кассы / интеграций.

Эндпоинты соответствуют ТЗ; продажа и списание gated feature flags (по умолчанию off).
Авторизация — тот же X-Iiko-Key, что у плагина iikoFront.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from bonus.commercial_catalog import list_commercial_templates
from bonus.commercial_flags import get_commercial_capabilities
from bonus.commercial_service import (
    bind_sale_order,
    cancel_payment,
    cancel_sale,
    commit_payment,
    confirm_sale,
    create_sale_draft,
    get_operation,
    list_reconciliation_rows,
    reserve_payment,
    validate_certificate,
)
from bonus.config import get_settings
from bonus.db import get_db
from bonus.models import Certificate, Role, User
from bonus.services import BonusError

router = APIRouter(prefix="/api/commercial", tags=["commercial"])


class SaleCreateBody(BaseModel):
    """Черновик продажи коммерческого сертификата."""

    amount_minor: int = Field(gt=0, le=100_000_000)
    template_id: int = Field(gt=0)
    restaurant: str = Field(min_length=1, max_length=200)
    first_name: str = Field(min_length=1, max_length=100)
    last_name: str = Field(min_length=1, max_length=100)
    phone: str = Field(min_length=1, max_length=40)
    birth_date: date
    channel: str = "pos"
    issuer_id: str = "mugle-default"
    terminal_id: str = ""
    idempotency_key: str = ""
    note: str = ""


class BindOrderBody(BaseModel):
    """Привязка заказа iiko к продаже."""

    iiko_order_id: str = Field(min_length=1, max_length=80)


class ConfirmSaleBody(BaseModel):
    """Подтверждение оплаты и фискализации продажи."""

    payment_confirmed: bool
    fiscal_confirmed: bool
    original_payment_id: str = ""
    original_transaction_id: str = ""
    original_prepayment_id: str = ""
    original_fiscal_document_id: str = ""
    fiscal: dict[str, Any] | None = None


class CancelSaleBody(BaseModel):
    """Отмена продажи до активации."""

    external_cancelled: bool = True


class ValidateBody(BaseModel):
    """Проверка сертификата перед списанием."""

    certificate_token: str = Field(min_length=1, max_length=500)
    issuer_id: str = "mugle-default"


class ReserveBody(BaseModel):
    """Резерв суммы под заказ."""

    certificate_token: str = Field(min_length=1, max_length=500)
    issuer_id: str = "mugle-default"
    iiko_order_id: str = Field(min_length=1, max_length=80)
    terminal_id: str = ""
    requested_amount_minor: int = Field(gt=0, le=100_000_000)
    idempotency_key: str = Field(min_length=1, max_length=120)


class CommitBody(BaseModel):
    """Подтверждение погашения."""

    payment_confirmed: bool
    fiscal_confirmed: bool


class CancelPaymentBody(BaseModel):
    """Снятие резерва."""

    external_cancelled: bool = True


def _require_iiko_key(
    x_iiko_key: Annotated[str | None, Header()] = None,
) -> None:
    expected = (get_settings().iiko_api_key or "").strip()
    if not expected:
        raise HTTPException(status_code=503, detail="IIKO_API_KEY не настроен")
    if (x_iiko_key or "").strip() != expected:
        raise HTTPException(status_code=401, detail="Неверный ключ")


def _system_actor(db: Session) -> User:
    admin = db.scalar(select(User).where(User.role == Role.admin).order_by(User.id.asc()))
    if admin is None:
        raise HTTPException(status_code=500, detail="Нет пользователя admin для активации")
    return admin


@router.get("/capabilities")
def commercial_capabilities(
    db: Session = Depends(get_db),
    _: None = Depends(_require_iiko_key),
) -> dict[str, object]:
    """Текущие capability flags (для плагина и диагностики)."""
    caps = get_commercial_capabilities(db)
    return {
        "pos_sale": caps.pos_sale,
        "redemption": caps.redemption,
        "partial_redemption": caps.partial_redemption,
        "online_sale": caps.online_sale,
        "refund": caps.refund,
        "fiscal_link_strategy": caps.fiscal_link_strategy,
        "posting_strategy": caps.posting_strategy,
        "live_verified": False,
        "note": "LIVE_NOT_VERIFIED: PoC iiko/ККТ ещё не закрыт",
    }


@router.get("/templates")
def commercial_templates(
    restaurant: str = Query("", max_length=200),
    db: Session = Depends(get_db),
    _: None = Depends(_require_iiko_key),
) -> dict[str, object]:
    """Шаблоны, доступные на ресторане кассы."""
    place = " ".join((restaurant or "").split())
    if not place:
        raise HTTPException(status_code=400, detail="Нужен restaurant")
    rows = list_commercial_templates(db, active_only=True, restaurant=place)
    return {
        "restaurant": place,
        "templates": [
            {
                "id": item.id,
                "name": item.name,
                "default_nominal_minor": item.default_nominal_minor,
                "min_nominal_minor": item.min_nominal_minor,
                "max_nominal_minor": item.max_nominal_minor,
                "service_product_name": item.service_product_name,
            }
            for item in rows
        ],
    }


@router.post("/sales")
def create_sale(
    body: SaleCreateBody,
    db: Session = Depends(get_db),
    _: None = Depends(_require_iiko_key),
) -> dict[str, object]:
    """Создаёт черновик продажи и номер сертификата."""
    try:
        result = create_sale_draft(
            db,
            amount_minor=body.amount_minor,
            restaurant=body.restaurant,
            template_id=body.template_id,
            first_name=body.first_name,
            last_name=body.last_name,
            phone=body.phone,
            birth_date=body.birth_date,
            channel=body.channel,
            issuer_id=body.issuer_id,
            terminal_id=body.terminal_id,
            idempotency_key=body.idempotency_key,
            note=body.note,
        )
    except BonusError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc
    return {
        "sale_id": result.sale_id,
        "public_number": result.public_number,
        "amount_minor": result.amount_minor,
        "status": result.status,
        "company": result.company,
        "restaurant": result.restaurant,
        "service_product_name": result.service_product_name,
    }


@router.post("/sales/{sale_id}/bind-order")
def sale_bind_order(
    sale_id: int,
    body: BindOrderBody,
    db: Session = Depends(get_db),
    _: None = Depends(_require_iiko_key),
) -> dict[str, object]:
    """Привязывает заказ iiko к черновику."""
    try:
        sale = bind_sale_order(db, sale_id, body.iiko_order_id)
    except BonusError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc
    return {"sale_id": sale.id, "iiko_order_id": sale.iiko_order_id, "status": sale.status}


@router.post("/sales/{sale_id}/confirm")
def sale_confirm(
    sale_id: int,
    body: ConfirmSaleBody,
    db: Session = Depends(get_db),
    _: None = Depends(_require_iiko_key),
) -> dict[str, object]:
    """Идемпотентная активация после подтверждённых фактов."""
    try:
        sale = confirm_sale(
            db,
            sale_id,
            actor=_system_actor(db),
            payment_confirmed=body.payment_confirmed,
            fiscal_confirmed=body.fiscal_confirmed,
            fiscal=body.fiscal,
            original_payment_id=body.original_payment_id,
            original_transaction_id=body.original_transaction_id,
            original_prepayment_id=body.original_prepayment_id,
            original_fiscal_document_id=body.original_fiscal_document_id,
        )
    except BonusError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc
    token, card_url = _certificate_card_link(db, sale.certificate_id)
    return {
        "sale_id": sale.id,
        "certificate_id": sale.certificate_id,
        "public_number": sale.public_number,
        "certificate_token": token,
        "card_url": card_url,
        "status": sale.status,
        "payment_status": sale.payment_status,
        "fiscal_status": sale.fiscal_status,
        "company": sale.company,
    }


@router.post("/sales/{sale_id}/cancel")
def sale_cancel(
    sale_id: int,
    body: CancelSaleBody,
    db: Session = Depends(get_db),
    _: None = Depends(_require_iiko_key),
) -> dict[str, object]:
    """Отмена продажи до активации."""
    try:
        sale = cancel_sale(db, sale_id, external_cancelled=body.external_cancelled)
    except BonusError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc
    return {"sale_id": sale.id, "status": sale.status}


@router.post("/certificates/validate")
def certificate_validate(
    body: ValidateBody,
    db: Session = Depends(get_db),
    _: None = Depends(_require_iiko_key),
) -> dict[str, object]:
    """Проверка токена, остатка и возможности списания."""
    try:
        return validate_certificate(
            db, certificate_token=body.certificate_token, issuer_id=body.issuer_id
        )
    except BonusError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc


@router.post("/payments/reserve")
def payment_reserve(
    body: ReserveBody,
    db: Session = Depends(get_db),
    _: None = Depends(_require_iiko_key),
) -> dict[str, object]:
    """Резерв суммы под заказ."""
    try:
        result = reserve_payment(
            db,
            certificate_token=body.certificate_token,
            issuer_id=body.issuer_id,
            iiko_order_id=body.iiko_order_id,
            terminal_id=body.terminal_id,
            requested_amount_minor=body.requested_amount_minor,
            idempotency_key=body.idempotency_key,
        )
    except BonusError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc
    return {
        "payment_id": result.payment_id,
        "reserved_amount_minor": result.reserved_amount_minor,
        "remaining_available_minor": result.remaining_available_minor,
        "reservation_id": result.reservation_id,
    }


@router.post("/payments/{payment_id}/commit")
def payment_commit(
    payment_id: int,
    body: CommitBody,
    db: Session = Depends(get_db),
    _: None = Depends(_require_iiko_key),
) -> dict[str, object]:
    """Commit после фактов закрытия/фискализации."""
    try:
        operation = commit_payment(
            db,
            payment_id,
            payment_confirmed=body.payment_confirmed,
            fiscal_confirmed=body.fiscal_confirmed,
        )
    except BonusError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc
    return {
        "payment_id": operation.id,
        "status": operation.status,
        "amount_minor": operation.amount_minor,
    }


@router.post("/payments/{payment_id}/cancel")
def payment_cancel(
    payment_id: int,
    body: CancelPaymentBody,
    db: Session = Depends(get_db),
    _: None = Depends(_require_iiko_key),
) -> dict[str, object]:
    """Снятие резерва при доказанной отмене."""
    try:
        operation = cancel_payment(
            db, payment_id, external_cancelled=body.external_cancelled
        )
    except BonusError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc
    return {"payment_id": operation.id, "status": operation.status}


@router.get("/operations/{operation_id}")
def operation_status(
    operation_id: int,
    db: Session = Depends(get_db),
    _: None = Depends(_require_iiko_key),
) -> dict[str, object]:
    """Статус операции для восстановления после сбоя."""
    try:
        operation = get_operation(db, operation_id)
    except BonusError as exc:
        raise HTTPException(status_code=404, detail=exc.message) from exc
    return {
        "operation_id": operation.id,
        "op_type": operation.op_type,
        "status": operation.status,
        "amount_minor": operation.amount_minor,
        "certificate_id": operation.certificate_id,
        "iiko_order_id": operation.iiko_order_id,
    }


@router.get("/reconciliation")
def reconciliation(
    issuer_id: str = "",
    db: Session = Depends(get_db),
    _: None = Depends(_require_iiko_key),
) -> dict[str, object]:
    """Регистр сверки продаж/остатков (без токенов)."""
    rows = list_reconciliation_rows(db, issuer_id=issuer_id)
    return {"issuer_id": issuer_id or "all", "rows": rows}


def _certificate_card_link(db: Session, certificate_id: int | None) -> tuple[str, str]:
    """Токен и публичный URL карты для QR на кассе."""
    if not certificate_id:
        return "", ""
    certificate = db.get(Certificate, certificate_id)
    if certificate is None:
        return "", ""
    token = (certificate.token or "").strip()
    if not token:
        return "", ""
    root = (get_settings().app_public_url or "").strip().rstrip("/")
    card_url = f"{root}/c/{token}" if root else ""
    return token, card_url
