"""Выгрузка журнала и контроля в Excel."""

from __future__ import annotations

import io

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy.orm import Session

import bonus.db as database
from bonus.audit import write_audit
from bonus.catalog import ensure_default_segments, list_segments
from bonus.journal_export import build_audit_workbook, build_ledger_workbook, load_ledger_export_rows
from sqlalchemy import select

from bonus.models import AuditAction, Base, Role, User
from bonus.security import hash_password
from bonus.services import IssueDraft, debit_certificate, issue_certificate


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setenv("SEED_DEMO", "false")
    monkeypatch.setenv("SECRET_KEY", "test-secret-journal-export")
    from bonus.config import get_settings
    from bonus.main import create_app

    get_settings.cache_clear()
    with TestClient(create_app()) as test_client:
        db = database.open_session()
        try:
            ensure_default_segments(db)
            _admin(db)
            _hr(db)
            segment = list_segments(db)[0]
            admin = db.scalars(select(User).where(User.login == "admin-journal")).one()
            issue_certificate(
                db,
                IssueDraft(
                    full_name="Зверева Анастасия",
                    login="",
                    password="",
                    nominal=100_000,
                    balance=None,
                    note="",
                    expires_on=None,
                    segment_id=segment.id,
                    segment_name=segment.name,
                    company="",
                    ledger_sheet="employee",
                ),
                admin,
                sync_external=False,
            )
        finally:
            db.close()
        yield test_client
    get_settings.cache_clear()


@pytest.fixture(autouse=False)
def fresh_db() -> None:
    """Отдельная in-memory база для unit-тестов без HTTP."""
    database.configure_database("sqlite://")
    assert database.engine is not None
    Base.metadata.drop_all(database.engine)
    Base.metadata.create_all(database.engine)


def test_ledger_export_columns_and_status(fresh_db: None) -> None:
    """В выгрузке журнала есть нужные колонки, держатель, тип карты и статус."""
    db = database.open_session()
    try:
        ensure_default_segments(db)
        actor = _person(db, "admin-export", Role.admin)
        segment = list_segments(db)[0]
        issued = issue_certificate(
            db,
            IssueDraft(
                full_name="Новикова Анна",
                login="holder-export",
                password="",
                nominal=300_000,
                balance=None,
                note="",
                expires_on=None,
                segment_id=segment.id,
                segment_name=segment.name,
            ),
            actor=actor,
        )
        actor.restaurant = "Базар ТЦ 7 Небо"
        db.commit()
        debit_certificate(
            db,
            issued.certificate,
            actor,
            192_000,
            "заказ №1",
            enforce_weekdays=False,
        )
        payload = build_ledger_workbook(db, query="", tx_filter="debit")
        book = load_workbook(io.BytesIO(payload), read_only=True)
        sheet = book.active
        rows = list(sheet.iter_rows(values_only=True))
        assert rows[0] == (
            "Дата",
            "Кто сделал",
            "Кому сделал",
            "Тип карты",
            "Сумма",
            "Комментарий",
            "Статус",
        )
        data = rows[1]
        assert data[1] == actor.full_name
        assert data[2] == "Новикова Анна"
        assert data[3]
        assert "−" in str(data[4])
        assert "Базар" in str(data[5])
        assert data[6] == "Списание"

        export_rows = load_ledger_export_rows(db, tx_filter="debit")
        assert export_rows
        assert export_rows[0].holder_name == "Новикова Анна"
        assert export_rows[0].status == "Списание"
    finally:
        db.close()


def test_audit_export_resolves_certificate(fresh_db: None) -> None:
    """Выгрузка контроля подтягивает держателя карты по target certificate."""
    db = database.open_session()
    try:
        ensure_default_segments(db)
        actor = _person(db, "admin-audit-export", Role.admin)
        segment = list_segments(db)[0]
        issued = issue_certificate(
            db,
            IssueDraft(
                full_name="Иванов Иван",
                login="holder-audit",
                password="",
                nominal=10_000,
                balance=None,
                note="",
                expires_on=None,
                segment_id=segment.id,
                segment_name=segment.name,
            ),
            actor=actor,
        )
        write_audit(
            db,
            actor=actor,
            action=AuditAction.certificate_credit,
            summary="Начисление на карту",
            target_type="certificate",
            target_id=issued.certificate.id,
            detail="1 000 ₽ · тест",
        )
        payload = build_audit_workbook(db)
        book = load_workbook(io.BytesIO(payload), read_only=True)
        sheet = book.active
        rows = list(sheet.iter_rows(values_only=True))
        assert rows[0][0] == "Дата"
        data = rows[1]
        assert data[1] == actor.full_name
        assert data[2] == "Иванов Иван"
        assert data[3]
        assert "1 000" in str(data[4])
        assert "Начисление на карту" in str(data[5])
        assert data[6] == "Начисление бонусов"
    finally:
        db.close()


def test_ledger_export_http(client: TestClient) -> None:
    """HR может скачать Excel журнала."""
    _login(client, "hr-journal", "secret-long")
    response = client.get("/hr/ledger/export.xlsx")
    assert response.status_code == 200
    assert "spreadsheetml" in response.headers.get("content-type", "")
    book = load_workbook(io.BytesIO(response.content), read_only=True)
    assert list(book.active.iter_rows(values_only=True))[0][2] == "Кому сделал"


def test_audit_export_http_admin_only(client: TestClient) -> None:
    """Контроль выгружает только admin/hrd; HR получает редирект."""
    _login(client, "hr-journal", "secret-long")
    denied = client.get("/hr/audit/export.xlsx", follow_redirects=False)
    assert denied.status_code in {302, 303}

    client.post("/logout", data={"csrf_token": _csrf(client.get("/login").text)})
    _login(client, "admin-journal", "secret-long")
    ok = client.get("/hr/audit/export.xlsx")
    assert ok.status_code == 200
    assert "spreadsheetml" in ok.headers.get("content-type", "")


def _admin(db: Session) -> User:
    user = User(
        full_name="Admin Journal",
        login="admin-journal",
        password_hash=hash_password("secret-long"),
        role=Role.admin,
    )
    db.add(user)
    db.commit()
    return user


def _hr(db: Session) -> User:
    user = User(
        full_name="HR Journal",
        login="hr-journal",
        password_hash=hash_password("secret-long"),
        role=Role.hr,
    )
    db.add(user)
    db.commit()
    return user


def _person(db: Session, login: str, role: Role) -> User:
    user = User(
        login=login,
        password_hash=hash_password("x"),
        full_name=f"User {login}",
        role=role,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _login(client: TestClient, login: str, password: str) -> None:
    page = client.get("/login")
    token = _csrf(page.text)
    client.post(
        "/login",
        data={"login": login, "password": password, "csrf_token": token},
        follow_redirects=True,
    )


def _csrf(html: str) -> str:
    marker = 'name="csrf_token" value="'
    start = html.index(marker) + len(marker)
    end = html.index('"', start)
    return html[start:end]
