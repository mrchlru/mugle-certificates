"""Касса iiko проверяет, разрешён ли сегодня день списания."""

from __future__ import annotations

from datetime import date

import pytest
from fastapi.testclient import TestClient

import bonus.db as database
from bonus.catalog import ensure_default_segments, list_segments
from bonus.config import get_settings
from bonus.main import create_app
from bonus.parts import PartDraft
from bonus.services import BonusError, IssueDraft, debit_for_iiko, issue_certificate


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


def test_iiko_lookup_and_debit_block_weekend_card(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _freeze(monkeypatch, date(2026, 12, 26))
    short_code = _issue_weekday_card()
    blocked = client.post(
        "/api/iiko/lookup",
        headers={"X-Iiko-Key": "test-iiko-key"},
        json={"code": short_code},
    )
    assert blocked.status_code == 403
    assert "Карта сегодня не действует" in blocked.json()["detail"]
    assert "Пн" in blocked.json()["detail"]

    db = database.open_session()
    try:
        from bonus.services import find_certificate

        certificate = find_certificate(db, short_code)
        assert certificate is not None
        with pytest.raises(BonusError, match="Карта сегодня не действует"):
            debit_for_iiko(
                db,
                certificate,
                amount=100_00,
                external_id="weekend-block",
                restaurant="Базар",
            )
    finally:
        db.close()


def test_iiko_lookup_allows_weekday(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _freeze(monkeypatch, date(2026, 12, 24))
    short_code = _issue_weekday_card()
    ok = client.post(
        "/api/iiko/lookup",
        headers={"X-Iiko-Key": "test-iiko-key"},
        json={"code": short_code},
    )
    assert ok.status_code == 200
    assert ok.json()["can_spend"] is True


def _freeze(monkeypatch: pytest.MonkeyPatch, day: date) -> None:
    monkeypatch.setattr("bonus.services.today_msk", lambda: day)
    monkeypatch.setattr("bonus.values.today_msk", lambda: day)


def _issue_weekday_card() -> str:
    db = database.open_session()
    try:
        ensure_default_segments(db)
        lunch = next(item for item in list_segments(db) if item.name == "Ланч")
        issued = issue_certificate(
            db,
            IssueDraft(
                full_name="Будни Тест",
                login="",
                password="",
                nominal=5_000_00,
                balance=None,
                note="",
                expires_on=None,
                segment_id=lunch.id,
                parts=(
                    PartDraft(
                        segment_id=lunch.id,
                        nominal=5_000_00,
                        use_days="12345",
                        accrual_days="12345",
                        sort_order=1,
                    ),
                ),
            ),
            None,
            sync_external=False,
        )
        db.commit()
        return issued.certificate.short_code
    finally:
        db.close()
