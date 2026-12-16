"""Пауза начислений и обнуление остатка на период блокировки списаний."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select

import bonus.db as database
from bonus.accrual import apply_daily_accruals, apply_lock_balance_writeoffs, apply_monthly_accruals
from bonus.catalog import create_segment
from bonus.debit_lock import clear_debit_lock, save_debit_lock
from bonus.models import AccrualPeriod, Base, Role, Transaction, TxType
from bonus.parts import list_parts
from bonus.services import IssueDraft, issue_certificate
from bonus.values import MSK
from tests.test_bonus import _db, _person


def _fresh_db() -> None:
    database.configure_database("sqlite://")
    assert database.engine is not None
    Base.metadata.drop_all(database.engine)
    Base.metadata.create_all(database.engine)


def _issue_with_segment(db, hr, segment, nominal: int):
    return issue_certificate(
        db,
        IssueDraft(
            full_name="Тест паузы",
            login="",
            password="",
            nominal=nominal,
            balance=None,
            note="",
            expires_on=None,
            segment_id=segment.id,
        ),
        hr,
        sync_external=False,
    )


def test_lock_writes_off_balance_and_skips_accrual() -> None:
    _fresh_db()
    db = _db()
    hr = _person(db, "hr", Role.hr)
    segment = create_segment(db, "Ежедневно блок", AccrualPeriod.daily)
    issued = _issue_with_segment(db, hr, segment, 5_000_00)
    cert = issued.certificate
    cert.created_at = datetime.now(timezone.utc) - timedelta(days=3)
    db.commit()
    parts = list_parts(db, cert.id)
    assert parts
    part = parts[0]
    part.accrual_period = AccrualPeriod.daily
    part.nominal = 5_000_00
    part.balance = 2_500_00
    part.accrual_days = "1234567"
    db.commit()

    now = datetime.now(timezone.utc)
    save_debit_lock(
        db,
        enabled=True,
        starts_at=now - timedelta(hours=1),
        ends_at=now + timedelta(days=2),
        template_ids=[],
        segment_ids=[segment.id],
    )

    burned = apply_lock_balance_writeoffs(db)
    assert burned == 1
    db.refresh(part)
    assert part.balance == 0

    moment = datetime.now(MSK).replace(hour=10, minute=0, second=0, microsecond=0)
    assert apply_daily_accruals(db, moment) == 0
    db.refresh(part)
    assert part.balance == 0


def test_after_lock_restores_balance_without_accrual() -> None:
    """ДР / без автоначисления: после паузы возвращается списанный остаток."""
    from bonus.accrual import apply_lock_balance_restores

    _fresh_db()
    db = _db()
    hr = _person(db, "hr", Role.hr)
    segment = create_segment(db, "День рождения блок", AccrualPeriod.none)
    issued = _issue_with_segment(db, hr, segment, 7_000_00)
    cert = issued.certificate
    parts = list_parts(db, cert.id)
    part = parts[0]
    part.accrual_period = AccrualPeriod.none
    part.nominal = 7_000_00
    part.balance = 7_000_00
    db.commit()

    now = datetime.now(timezone.utc)
    save_debit_lock(
        db,
        enabled=True,
        starts_at=now - timedelta(hours=2),
        ends_at=now + timedelta(days=1),
        template_ids=[],
        segment_ids=[segment.id],
    )
    assert apply_lock_balance_writeoffs(db) == 1
    db.refresh(part)
    assert part.balance == 0

    save_debit_lock(
        db,
        enabled=True,
        starts_at=now - timedelta(hours=2),
        ends_at=now - timedelta(minutes=1),
        template_ids=[],
        segment_ids=[segment.id],
    )
    moment = datetime.now(MSK).replace(hour=12, minute=0, second=0, microsecond=0)
    restored = apply_lock_balance_restores(db, moment)
    assert restored == 1
    db.refresh(part)
    assert part.balance == 7_000_00
    assert apply_lock_balance_restores(db, moment) == 0


def test_after_lock_catchup_accrues_and_syncs_marker() -> None:
    _fresh_db()
    db = _db()
    hr = _person(db, "hr", Role.hr)
    segment = create_segment(db, "Ежемесячно блок", AccrualPeriod.monthly)
    issued = _issue_with_segment(db, hr, segment, 10_000_00)
    cert = issued.certificate
    cert.created_at = datetime.now(timezone.utc) - timedelta(days=40)
    db.commit()
    parts = list_parts(db, cert.id)
    part = parts[0]
    part.accrual_period = AccrualPeriod.monthly
    part.nominal = 10_000_00
    part.balance = 0
    db.commit()

    now = datetime.now(timezone.utc)
    save_debit_lock(
        db,
        enabled=True,
        starts_at=now - timedelta(days=3),
        ends_at=now - timedelta(minutes=5),
        template_ids=[],
        segment_ids=[segment.id],
    )
    moment = datetime.now(MSK).replace(hour=11, minute=0, second=0, microsecond=0)
    done = apply_monthly_accruals(db, moment)
    assert done == 1
    db.refresh(part)
    assert part.balance == 10_000_00
    credit = db.scalar(
        select(Transaction).where(
            Transaction.certificate_id == cert.id,
            Transaction.tx_type == TxType.credit,
            Transaction.comment.like("Автоначисление: ежемесячно%"),
        )
    )
    assert credit is not None
    clear_debit_lock(db)
