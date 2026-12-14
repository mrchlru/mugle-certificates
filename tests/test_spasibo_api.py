"""API /api/spasibo для приложения «Спасибо»."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

import bonus.db as database
from bonus.catalog import ensure_default_segments, list_segments
from bonus.config import get_settings
from bonus.main import create_app
from bonus.models import Base, Role, User
from bonus.security import hash_password
from bonus.services import IssueDraft, issue_certificate


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setenv("SEED_DEMO", "false")
    monkeypatch.setenv("SPASIBO_API_KEY", "test-spasibo-key")
    get_settings.cache_clear()
    with TestClient(create_app()) as test_client:
        db = database.open_session()
        try:
            ensure_default_segments(db)
            user, cert = _linked_holder(db, spasibo_id="321")
            db.refresh(user)
            db.refresh(cert)
        finally:
            db.close()
        yield test_client
    get_settings.cache_clear()


def _linked_holder(db: Session, spasibo_id: str) -> tuple[User, object]:
    employee = next(s for s in list_segments(db) if s.name == "Карта сотрудника")
    issued = issue_certificate(
        db,
        IssueDraft(
            full_name="API Тест",
            login="",
            password="",
            nominal=5_000,
            balance=None,
            note="",
            expires_on=None,
            segment_id=employee.id,
            segment_name=employee.name,
            company="ООО",
            ledger_sheet="employee",
        ),
        None,
        sync_external=False,
    )
    issued.user.spasibo_user_id = spasibo_id
    issued.user.spasibo_certificate_id = issued.certificate.id
    db.commit()
    return issued.user, issued.certificate


def test_spasibo_card_requires_key(client: TestClient) -> None:
    response = client.get("/api/spasibo/card?user_id=321")
    assert response.status_code == 401


def test_spasibo_card_linked(client: TestClient) -> None:
    response = client.get(
        "/api/spasibo/card?user_id=321",
        headers={"X-Spasibo-Key": "test-spasibo-key"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["linked"] is True
    assert data["balance_kopecks"] == 5_000


def test_spasibo_link_by_public_number(client: TestClient) -> None:
    db = database.open_session()
    try:
        _, cert = _linked_holder(db, spasibo_id="999")
        cert.holder.spasibo_user_id = ""
        cert.holder.spasibo_certificate_id = None
        db.commit()
        public_number = cert.public_number
    finally:
        db.close()
    response = client.post(
        "/api/spasibo/link",
        json={
            "spasibo_user_id": "42",
            "teams_card": public_number,
            "replace_conflicts": True,
        },
        headers={"X-Spasibo-Key": "test-spasibo-key"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["linked"] is True
    assert data["public_number"] == public_number
    card = client.get(
        "/api/spasibo/card?user_id=42",
        headers={"X-Spasibo-Key": "test-spasibo-key"},
    )
    assert card.status_code == 200
    assert card.json()["linked"] is True


def test_spasibo_redeem_idempotent(client: TestClient) -> None:
    headers = {
        "X-Spasibo-Key": "test-spasibo-key",
        "Idempotency-Key": "purchase-1",
    }
    first = client.post(
        "/api/spasibo/redeem",
        json={"spasibo_user_id": "321", "bonus_amount_rub": 100},
        headers=headers,
    )
    assert first.status_code == 200
    assert first.json()["replayed"] is False
    second = client.post(
        "/api/spasibo/redeem",
        json={"spasibo_user_id": "321", "bonus_amount_rub": 100},
        headers=headers,
    )
    assert second.status_code == 200
    assert second.json()["replayed"] is True


def test_spasibo_redeem_enqueues_sheet_job(client: TestClient) -> None:
    from sqlalchemy import select

    from bonus.models import SpasiboPurchaseSheetJob
    from bonus.sheets_queue import enqueue_missing_spasibo_purchases, queue_stats

    headers = {
        "X-Spasibo-Key": "test-spasibo-key",
        "Idempotency-Key": "purchase-sheet-1",
    }
    response = client.post(
        "/api/spasibo/redeem",
        json={"spasibo_user_id": "321", "bonus_amount_rub": 250},
        headers=headers,
    )
    assert response.status_code == 200
    assert response.json()["replayed"] is False

    db = database.open_session()
    try:
        jobs = list(db.scalars(select(SpasiboPurchaseSheetJob)).all())
        assert len(jobs) == 1
        assert jobs[0].status == "pending"
        assert jobs[0].quantity_rub == 250
        assert jobs[0].card_number
        assert queue_stats(db)["spasibo_pending"] == 1
        assert enqueue_missing_spasibo_purchases(db) == 0
    finally:
        db.close()


def test_spasibo_card_visible_with_zero_balance(client: TestClient) -> None:
    from bonus.parts import list_parts

    db = database.open_session()
    try:
        _, cert = _linked_holder(db, spasibo_id="777")
        cert.balance = 0
        for part in list_parts(db, cert.id):
            part.balance = 0
        db.commit()
    finally:
        db.close()
    response = client.get(
        "/api/spasibo/card?user_id=777",
        headers={"X-Spasibo-Key": "test-spasibo-key"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["linked"] is True
    assert data["balance_kopecks"] == 0
    assert data["status_label"] == "Активен"


def test_spasibo_history_includes_amount_and_cheque() -> None:
    from datetime import datetime, timezone

    from bonus.models import TxType
    from bonus.present import TxView
    from bonus.spasibo_service import _tx_to_dict

    item = TxView(
        id=1,
        tx_type=TxType.debit.value,
        amount=2_990_00,
        balance_after=0,
        comment="Teams Bonus",
        created_at=datetime(2026, 11, 17, 12, 0, tzinfo=timezone.utc),
        actor_name="",
        restaurant="Базар",
        order_ref="59190",
        cheque_detail="",
        holder_name="API Тест",
        public_number="MR-1",
        reversal_of_id=None,
        undone=False,
        can_undo=False,
        can_undo_credit=False,
    )
    payload = _tx_to_dict(item)
    assert payload["amount_kopecks"] == 2_990_00
    assert payload["amount_display"] == "2 990"
    assert payload["show_amount"] is True
    assert "Базар" in payload["cheque_detail"]
    assert "59190" in payload["cheque_detail"]


def _sample_tx_view(**overrides: object):
    from datetime import datetime, timezone

    from bonus.models import TxType
    from bonus.present import TxView

    values = {
        "id": 1,
        "tx_type": TxType.debit.value,
        "amount": 10_000,
        "balance_after": 0,
        "comment": "тест",
        "created_at": datetime(2026, 11, 17, 12, 0, tzinfo=timezone.utc),
        "actor_name": "Главный администратор",
        "restaurant": "",
        "order_ref": "",
        "cheque_detail": "",
        "holder_name": "API Тест",
        "public_number": "MR-1",
        "reversal_of_id": None,
        "undone": False,
        "can_undo": False,
        "can_undo_credit": False,
    }
    values.update(overrides)
    return TxView(**values)


def test_spasibo_history_hides_cheque_for_non_restaurant_ops() -> None:
    from bonus.models import TxType
    from bonus.spasibo_service import _tx_to_dict

    for tx_type, comment in (
        (TxType.credit.value, "обмен 10.0 спасибок → 100 бонусов"),
        (TxType.issue.value, "Выпуск сертификата · Карта сотрудника"),
        (TxType.migrate.value, "Лимит начисления"),
        (TxType.burn.value, "Сгорание остатка"),
        (TxType.expire.value, "Сгорание по сроку"),
    ):
        payload = _tx_to_dict(_sample_tx_view(tx_type=tx_type, comment=comment))
        assert payload["cheque_detail"] == "", tx_type


def test_spasibo_history_hides_cheque_for_admin_debit_without_order() -> None:
    from bonus.spasibo_service import _tx_to_dict

    payload = _tx_to_dict(
        _sample_tx_view(comment="Списание бонусов", cheque_detail="")
    )
    assert payload["cheque_detail"] == ""
