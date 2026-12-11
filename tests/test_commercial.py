"""Коммерческие сертификаты: флаги, шаблоны, продажа, ledger, API."""

from __future__ import annotations

from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import bonus.db as database
from bonus.catalog import ensure_default_segments
from bonus.commercial_catalog import (
    list_commercial_templates,
    save_commercial_template,
    upsert_sales_point,
)
from bonus.commercial_flags import get_commercial_capabilities, set_commercial_capabilities
from bonus.commercial_models import CommercialSale
from bonus.commercial_service import (
    bind_sale_order,
    commit_payment,
    compute_balance,
    confirm_sale,
    create_sale_draft,
    reserve_payment,
)
from bonus.models import Base, Certificate, Role, User
from bonus.schema import ensure_schema
from bonus.security import hash_password
from bonus.services import BonusError


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setenv("SEED_DEMO", "false")
    monkeypatch.setenv("SECRET_KEY", "test-secret-commercial")
    monkeypatch.setenv("IIKO_API_KEY", "test-iiko-key")
    from bonus.config import get_settings
    from bonus.main import create_app

    get_settings.cache_clear()
    with TestClient(create_app()) as test_client:
        db = database.open_session()
        try:
            ensure_default_segments(db)
            _admin(db)
            _enable_sale_point(db)
        finally:
            db.close()
        yield test_client
    get_settings.cache_clear()


@pytest.fixture()
def fresh_db() -> Session:
    database.configure_database("sqlite://")
    assert database.engine is not None
    Base.metadata.drop_all(database.engine)
    Base.metadata.create_all(database.engine)
    ensure_schema(database.engine)
    db = database.open_session()
    ensure_default_segments(db)
    _admin(db)
    try:
        yield db
    finally:
        db.close()


def test_flags_default_off(fresh_db: Session) -> None:
    caps = get_commercial_capabilities(fresh_db)
    assert caps.pos_sale is False
    assert caps.redemption is False
    assert caps.fiscal_link_strategy == "unset"


def test_sale_blocked_without_flag(fresh_db: Session) -> None:
    template_id = _prepare_point_and_template(fresh_db).id
    with pytest.raises(BonusError, match="выключена"):
        create_sale_draft(
            fresh_db,
            amount_minor=500_000,
            restaurant="Стенд",
            template_id=template_id,
            first_name="Иван",
            last_name="Иванов",
            phone="+79001112233",
            birth_date=date(1990, 1, 15),
            idempotency_key="x1",
        )


def test_sale_requires_company_for_restaurant(fresh_db: Session) -> None:
    set_commercial_capabilities(fresh_db, pos_sale=True)
    template = save_commercial_template(
        fresh_db,
        template_id=None,
        name="Без ООО",
        is_active=True,
        card_template_id=None,
        default_nominal_minor=500_000,
        min_nominal_minor=100,
        max_nominal_minor=10_000_000,
        service_product_name="Подарочный сертификат Teams Bonus",
        allowed_restaurants=["Пустой ресторан"],
    )
    with pytest.raises(BonusError, match="не задано ООО"):
        create_sale_draft(
            fresh_db,
            amount_minor=500_000,
            restaurant="Пустой ресторан",
            template_id=template.id,
            first_name="Иван",
            last_name="Иванов",
            phone="+79001112233",
            birth_date=date(1990, 1, 15),
            idempotency_key="no-company",
        )


def test_templates_filter_by_restaurant(fresh_db: Session) -> None:
    upsert_sales_point(fresh_db, name="Стенд А", company="ООО А")
    upsert_sales_point(fresh_db, name="Стенд Б", company="ООО Б")
    save_commercial_template(
        fresh_db,
        template_id=None,
        name="Только А",
        is_active=True,
        card_template_id=None,
        default_nominal_minor=100_000,
        min_nominal_minor=100,
        max_nominal_minor=10_000_000,
        service_product_name="Подарочный сертификат Teams Bonus",
        allowed_restaurants=["Стенд А"],
    )
    save_commercial_template(
        fresh_db,
        template_id=None,
        name="Только Б",
        is_active=True,
        card_template_id=None,
        default_nominal_minor=200_000,
        min_nominal_minor=100,
        max_nominal_minor=10_000_000,
        service_product_name="Подарочный сертификат Teams Bonus",
        allowed_restaurants=["Стенд Б"],
    )
    only_a = list_commercial_templates(fresh_db, active_only=True, restaurant="Стенд А")
    only_b = list_commercial_templates(fresh_db, active_only=True, restaurant="Стенд Б")
    assert [item.name for item in only_a] == ["Только А"]
    assert [item.name for item in only_b] == ["Только Б"]


def test_sale_reserve_commit_flow(fresh_db: Session) -> None:
    set_commercial_capabilities(
        fresh_db,
        pos_sale=True,
        redemption=True,
        partial_redemption=True,
        fiscal_link_strategy="mock_unverified",
        posting_strategy="manual_reconciliation",
    )
    template = _prepare_point_and_template(fresh_db)
    actor = fresh_db.scalars(select(User).where(User.login == "admin-commercial")).one()
    draft = create_sale_draft(
        fresh_db,
        amount_minor=500_000,
        restaurant="Стенд",
        template_id=template.id,
        first_name="Иван",
        last_name="Петров",
        phone="+79001112233",
        birth_date=date(1990, 5, 20),
        idempotency_key="sale-5000",
    )
    assert draft.status == "draft"
    assert draft.company == "ООО Тест Стенд"
    assert draft.restaurant == "Стенд"
    bind_sale_order(fresh_db, draft.sale_id, "order-1")
    sale = confirm_sale(
        fresh_db,
        draft.sale_id,
        actor=actor,
        payment_confirmed=True,
        fiscal_confirmed=True,
        fiscal={
            "provider": "mock",
            "fn_number": "fn-test",
            "fd_number": "1",
            "fp_value": "fp",
            "evidence_source": "unit-test",
            "tags": {"1214": 3, "1212": 10},
        },
        original_transaction_id="tx-sale-1",
    )
    assert sale.status == "active"
    assert sale.certificate_id is not None
    assert sale.public_number.startswith("TL-")
    assert not sale.public_number.startswith("MR-")
    assert sale.company == "ООО Тест Стенд"
    assert sale.holder_first_name == "Иван"
    assert sale.holder_last_name == "Петров"
    assert sale.holder_phone == "+79001112233"
    assert sale.holder_birth_date == date(1990, 5, 20)

    balance = compute_balance(fresh_db, sale.certificate_id)
    assert balance.remaining_minor == 500_000
    assert balance.available_minor == 500_000

    certificate = fresh_db.get(Certificate, sale.certificate_id)
    assert certificate is not None
    assert certificate.public_number == sale.public_number
    assert certificate.public_number.startswith("TL-")
    assert certificate.company == "ООО Тест Стенд"
    assert (certificate.holder.full_name if certificate.holder else "") == "Петров Иван"
    reserved = reserve_payment(
        fresh_db,
        certificate_token=certificate.token,
        issuer_id="mugle-default",
        iiko_order_id="order-redeem-1",
        terminal_id="term-1",
        requested_amount_minor=300_000,
        idempotency_key="pay-3000",
    )
    assert reserved.reserved_amount_minor == 300_000
    mid = compute_balance(fresh_db, sale.certificate_id)
    assert mid.available_minor == 200_000
    assert mid.active_reservations_minor == 300_000

    committed = commit_payment(
        fresh_db,
        reserved.payment_id,
        payment_confirmed=True,
        fiscal_confirmed=True,
    )
    assert committed.status == "committed"
    after = compute_balance(fresh_db, sale.certificate_id)
    assert after.remaining_minor == 200_000
    assert after.available_minor == 200_000
    assert after.committed_redemptions_minor == 300_000


def test_idempotent_reserve(fresh_db: Session) -> None:
    set_commercial_capabilities(
        fresh_db, pos_sale=True, redemption=True, partial_redemption=True
    )
    template = _prepare_point_and_template(fresh_db)
    actor = fresh_db.scalars(select(User).where(User.login == "admin-commercial")).one()
    draft = create_sale_draft(
        fresh_db,
        amount_minor=100_000,
        restaurant="Стенд",
        template_id=template.id,
        first_name="Анна",
        last_name="Сидорова",
        phone="+79002223344",
        birth_date=date(1988, 3, 10),
        idempotency_key="sale-1000",
    )
    confirm_sale(
        fresh_db,
        draft.sale_id,
        actor=actor,
        payment_confirmed=True,
        fiscal_confirmed=True,
    )
    sale = fresh_db.get(CommercialSale, draft.sale_id)
    assert sale is not None and sale.certificate_id is not None
    certificate = fresh_db.get(Certificate, sale.certificate_id)
    assert certificate is not None
    first = reserve_payment(
        fresh_db,
        certificate_token=certificate.public_number,
        issuer_id="mugle-default",
        iiko_order_id="o1",
        terminal_id="",
        requested_amount_minor=40_000,
        idempotency_key="same-key",
    )
    second = reserve_payment(
        fresh_db,
        certificate_token=certificate.public_number,
        issuer_id="mugle-default",
        iiko_order_id="o1",
        terminal_id="",
        requested_amount_minor=40_000,
        idempotency_key="same-key",
    )
    assert first.reservation_id == second.reservation_id


def test_api_capabilities_and_sale(client: TestClient) -> None:
    headers = {"X-Iiko-Key": "test-iiko-key"}
    caps = client.get("/api/commercial/capabilities", headers=headers)
    assert caps.status_code == 200
    body = caps.json()
    assert body["pos_sale"] is False
    assert body["live_verified"] is False

    denied = client.post(
        "/api/commercial/sales",
        headers=headers,
        json={
            "amount_minor": 500_000,
            "template_id": 1,
            "restaurant": "Стенд",
            "first_name": "Иван",
            "last_name": "Иванов",
            "phone": "+79001112233",
            "birth_date": "1990-01-15",
            "idempotency_key": "api-1",
        },
    )
    assert denied.status_code == 400

    db = database.open_session()
    try:
        set_commercial_capabilities(
            db, pos_sale=True, redemption=True, partial_redemption=True
        )
        template = _prepare_point_and_template(db)
        template_id = template.id
    finally:
        db.close()

    filtered = client.get(
        "/api/commercial/templates",
        headers=headers,
        params={"restaurant": "Стенд"},
    )
    assert filtered.status_code == 200
    assert any(item["id"] == template_id for item in filtered.json()["templates"])

    other = client.get(
        "/api/commercial/templates",
        headers=headers,
        params={"restaurant": "Другой"},
    )
    assert other.status_code == 200
    assert other.json()["templates"] == []

    created = client.post(
        "/api/commercial/sales",
        headers=headers,
        json={
            "amount_minor": 500_000,
            "template_id": template_id,
            "restaurant": "Стенд",
            "first_name": "Иван",
            "last_name": "Иванов",
            "phone": "+79001112233",
            "birth_date": "1990-01-15",
            "idempotency_key": "api-2",
        },
    )
    assert created.status_code == 200
    payload = created.json()
    assert payload["company"] == "ООО Тест Стенд"
    sale_id = payload["sale_id"]
    bound = client.post(
        f"/api/commercial/sales/{sale_id}/bind-order",
        headers=headers,
        json={"iiko_order_id": "ord-api"},
    )
    assert bound.status_code == 200
    confirmed = client.post(
        f"/api/commercial/sales/{sale_id}/confirm",
        headers=headers,
        json={"payment_confirmed": True, "fiscal_confirmed": True},
    )
    assert confirmed.status_code == 200
    body_ok = confirmed.json()
    assert body_ok["status"] == "active"
    assert body_ok["company"] == "ООО Тест Стенд"
    assert body_ok["certificate_token"]
    assert body_ok["public_number"].startswith("TL-")



def _prepare_point_and_template(db: Session):
    """Точка с ООО и активный шаблон для ресторана «Стенд»."""
    upsert_sales_point(db, name="Стенд", company="ООО Тест Стенд")
    return save_commercial_template(
        db,
        template_id=None,
        name="Стендовый",
        is_active=True,
        card_template_id=None,
        default_nominal_minor=500_000,
        min_nominal_minor=100,
        max_nominal_minor=10_000_000,
        service_product_name="Подарочный сертификат Teams Bonus",
        allowed_restaurants=["Стенд"],
    )


def _enable_sale_point(db: Session) -> None:
    _prepare_point_and_template(db)


def _admin(db: Session) -> User:
    user = User(
        full_name="Admin Commercial",
        login="admin-commercial",
        password_hash=hash_password("secret-long"),
        role=Role.admin,
    )
    db.add(user)
    db.commit()
    return user
