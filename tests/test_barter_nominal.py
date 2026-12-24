"""Бартер: начисление поднимает номинал, Google Sheets получает новую сумму."""

from __future__ import annotations

import bonus.db as database
from sqlalchemy.orm import Session

from bonus.catalog import create_segment
from bonus.ledger import LedgerSheet
from bonus.models import AccrualPeriod, Base, Certificate, Role, User
from bonus.parts import list_parts
from bonus.security import hash_password
from bonus.services import (
    IssueDraft,
    credit_certificate,
    debit_certificate,
    issue_certificate,
    repair_barter_nominals,
    undo_credit,
)
from bonus.sheets_sync import _issue_row


def test_barter_credit_grows_nominal_even_when_hr_keeps_cap() -> None:
    db = _db()
    hr = _person(db, "hr", Role.hr)
    issued = issue_certificate(db, _barter_draft(1_000_000, db), hr, sync_external=False)
    credit_certificate(
        db,
        issued.certificate,
        hr,
        250_000,
        "доплата по бартеру",
        grow_nominal=False,
    )
    db.refresh(issued.certificate)
    assert issued.certificate.balance == 1_250_000
    assert issued.certificate.nominal == 1_250_000
    row = _issue_row(
        LedgerSheet.barter,
        issued.certificate,
        issued.user,
        segment_name="Бартер",
    )
    assert row[8] == "12 500"


def test_employee_credit_without_grow_keeps_accrual_cap() -> None:
    db = _db()
    hr = _person(db, "hr", Role.hr)
    issued = issue_certificate(db, _employee_draft(1_000_000), hr, sync_external=False)
    credit_certificate(
        db,
        issued.certificate,
        hr,
        250_000,
        "долили без смены лимита",
        grow_nominal=False,
    )
    db.refresh(issued.certificate)
    assert issued.certificate.balance == 1_250_000
    assert issued.certificate.nominal == 1_000_000


def test_barter_pause_restore_does_not_grow_nominal() -> None:
    db = _db()
    hr = _person(db, "hr", Role.hr)
    issued = issue_certificate(db, _barter_draft(1_000_000, db), hr, sync_external=False)
    debit_certificate(db, issued.certificate, hr, 600_000, "трата")
    credit_certificate(
        db,
        issued.certificate,
        None,
        600_000,
        "Пауза: восстановление остатка 2026-12-24",
        grow_nominal=False,
    )
    db.refresh(issued.certificate)
    assert issued.certificate.balance == 1_000_000
    assert issued.certificate.nominal == 1_000_000


def test_undo_barter_credit_shrinks_nominal() -> None:
    db = _db()
    admin = _person(db, "admin", Role.admin)
    hr = _person(db, "hr", Role.hr)
    issued = issue_certificate(db, _barter_draft(1_000_000, db), hr, sync_external=False)
    tx = credit_certificate(
        db,
        issued.certificate,
        hr,
        250_000,
        "доплата по бартеру",
        grow_nominal=False,
    )
    undo_credit(db, tx.id, admin, "ошибка")
    db.refresh(issued.certificate)
    assert issued.certificate.balance == 1_000_000
    assert issued.certificate.nominal == 1_000_000


def test_barter_credit_without_parts_keeps_balance() -> None:
    db = _db()
    hr = _person(db, "hr", Role.hr)
    issued = issue_certificate(db, _barter_draft(1_000_000), hr, sync_external=False)
    credit_certificate(
        db,
        issued.certificate,
        hr,
        250_000,
        "доплата без части",
        grow_nominal=False,
    )
    db.refresh(issued.certificate)
    assert issued.certificate.balance == 1_250_000
    assert issued.certificate.nominal == 1_250_000


def test_repair_barter_nominals_fixes_old_credit_without_nominal() -> None:
    db = _db()
    hr = _person(db, "hr", Role.hr)
    issued = issue_certificate(db, _barter_draft(1_000_000, db), hr, sync_external=False)
    credit_certificate(
        db,
        issued.certificate,
        hr,
        250_000,
        "старое начисление",
        grow_nominal=False,
    )
    certificate = db.get(Certificate, issued.certificate.id)
    assert certificate is not None
    certificate.nominal = 1_000_000
    for part in list_parts(db, certificate.id):
        part.nominal = 1_000_000
    db.commit()
    changed = repair_barter_nominals(db)
    db.refresh(certificate)
    assert changed == 1
    assert certificate.nominal == 1_250_000
    assert repair_barter_nominals(db) == 0


def _db() -> Session:
    database.configure_database("sqlite://")
    assert database.engine is not None
    Base.metadata.drop_all(database.engine)
    Base.metadata.create_all(database.engine)
    assert database.SessionLocal is not None
    return database.SessionLocal()


def _person(db: Session, login: str, role: Role) -> User:
    user = User(
        full_name=login,
        login=login,
        password_hash=hash_password("password1"),
        role=role,
        restaurant="",
        is_active=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _barter_draft(nominal: int, db: Session | None = None) -> IssueDraft:
    segment_id = None
    if db is not None:
        segment_id = create_segment(db, "Бартер на все рестораны", AccrualPeriod.none).id
    return IssueDraft(
        full_name="Бартер Гость",
        login="",
        password="",
        nominal=nominal,
        balance=None,
        note="",
        expires_on=None,
        ledger_sheet="barter",
        segment_id=segment_id,
        segment_name="Бартер",
    )


def _employee_draft(nominal: int) -> IssueDraft:
    return IssueDraft(
        full_name="Иван Петров",
        login="",
        password="",
        nominal=nominal,
        balance=None,
        note="",
        expires_on=None,
        ledger_sheet="employee",
    )
