"""Временная блокировка: карта и Спасибо скрыты, по ссылке экран паузы."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import bonus.db as database
from bonus.catalog import ensure_default_segments, list_segments
from bonus.config import get_settings
from bonus.debit_lock import save_debit_lock
from bonus.main import create_app
from bonus.services import IssueDraft, issue_certificate


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setenv("SEED_DEMO", "false")
    monkeypatch.setenv("SPASIBO_API_KEY", "test-spasibo-key")
    monkeypatch.setenv("IIKO_API_KEY", "test-iiko-key")
    get_settings.cache_clear()
    with TestClient(create_app()) as test_client:
        yield test_client
    get_settings.cache_clear()


def test_locked_card_link_hides_card_and_spasibo(client: TestClient) -> None:
    db = database.open_session()
    try:
        ensure_default_segments(db)
        employee = next(s for s in list_segments(db) if s.name == "Карта сотрудника")
        issued = issue_certificate(
            db,
            IssueDraft(
                full_name="Пауза Тест",
                login="",
                password="",
                nominal=5_000,
                balance=None,
                note="",
                expires_on=None,
                segment_id=employee.id,
                segment_name=employee.name,
            ),
            None,
            sync_external=False,
        )
        issued.user.spasibo_user_id = "321"
        issued.user.spasibo_certificate_id = issued.certificate.id
        db.commit()
        token = issued.certificate.token
        public_number = issued.certificate.public_number
        now = datetime.now(timezone.utc)
        save_debit_lock(
            db,
            enabled=True,
            starts_at=now - timedelta(hours=1),
            ends_at=now + timedelta(days=1),
            template_ids=[],
            segment_ids=[employee.id],
        )
    finally:
        db.close()

    page = client.get(f"/c/{token}")
    assert page.status_code == 200
    assert "Карта временно заблокирована" in page.text
    assert "пользоваться не получится" not in page.text
    assert "wallet-card" not in page.text
    assert public_number not in page.text

    spasibo = client.get(
        "/api/spasibo/card?user_id=321",
        headers={"X-Spasibo-Key": "test-spasibo-key"},
    )
    assert spasibo.status_code == 200
    payload = spasibo.json()
    assert payload["linked"] is False
    assert payload["public_number"] == ""
    assert payload["card_url"] == ""

    lookup = client.post(
        "/api/iiko/lookup",
        json={"code": public_number},
        headers={"X-Iiko-Key": "test-iiko-key"},
    )
    assert lookup.status_code == 403
    assert "заблокирован" in lookup.json()["detail"].lower()
