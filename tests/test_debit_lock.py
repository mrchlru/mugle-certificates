"""Временная блокировка списаний по шаблону/сегменту."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

import bonus.db as database
from bonus.catalog import create_segment
from bonus.debit_lock import (
    certificate_debit_locked,
    clear_debit_lock,
    save_debit_lock,
    set_certificate_debit_lock_exempt,
)
from bonus.models import AccrualPeriod, Base, CertificateStatus, Role
from bonus.services import BonusError, debit_certificate, issue_certificate
from tests.test_bonus import _db, _draft, _person


@pytest.fixture(autouse=True)
def fresh_db() -> None:
    database.configure_database("sqlite://")
    assert database.engine is not None
    Base.metadata.drop_all(database.engine)
    Base.metadata.create_all(database.engine)


def test_debit_lock_blocks_matching_segment() -> None:
    db = _db()
    hr = _person(db, "hr", Role.hr)
    manager = _person(db, "manager", Role.manager)
    segment = create_segment(db, "Тест блокировки", AccrualPeriod.none)
    issued = issue_certificate(db, _draft(100_000), hr)
    cert = issued.certificate
    cert.segment_id = segment.id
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
    assert certificate_debit_locked(db, cert) is True
    with pytest.raises(BonusError) as exc:
        debit_certificate(db, cert, manager, 1000, "тест")
    assert "блокировки" in exc.value.message.lower() or "недоступно" in exc.value.message.lower()
    set_certificate_debit_lock_exempt(db, cert, exempt=True)
    assert certificate_debit_locked(db, cert) is False
    debit_certificate(db, cert, manager, 1000, "тест")
    clear_debit_lock(db)
    assert certificate_debit_locked(db, cert) is False


def test_debit_lock_ignores_outside_window() -> None:
    db = _db()
    hr = _person(db, "hr", Role.hr)
    segment = create_segment(db, "Тест окно", AccrualPeriod.none)
    issued = issue_certificate(db, _draft(50_000), hr)
    cert = issued.certificate
    cert.segment_id = segment.id
    db.commit()
    now = datetime.now(timezone.utc)
    save_debit_lock(
        db,
        enabled=True,
        starts_at=now + timedelta(days=1),
        ends_at=now + timedelta(days=3),
        template_ids=[],
        segment_ids=[segment.id],
    )
    assert certificate_debit_locked(db, cert) is False
    assert cert.status == CertificateStatus.active


def test_debit_lock_template_covers_segment_without_template_id() -> None:
    """Выбранный шаблон блокирует карты своего сегмента даже без template_id."""
    from bonus.models import CardTemplate

    db = _db()
    hr = _person(db, "hr", Role.hr)
    manager = _person(db, "manager", Role.manager)
    segment = create_segment(db, "Сотрудник блок", AccrualPeriod.none)
    template = CardTemplate(
        name="Карта сотрудника тест",
        image_path="cards/test.png",
        color="#00A8A8",
        segment_id=segment.id,
        is_active=True,
        is_deleted=False,
    )
    db.add(template)
    db.commit()
    db.refresh(template)
    issued = issue_certificate(db, _draft(80_000), hr)
    cert = issued.certificate
    cert.segment_id = segment.id
    cert.template_id = None
    db.commit()
    now = datetime.now(timezone.utc)
    save_debit_lock(
        db,
        enabled=True,
        starts_at=now - timedelta(minutes=5),
        ends_at=now + timedelta(days=1),
        template_ids=[template.id],
        segment_ids=[],
    )
    assert certificate_debit_locked(db, cert) is True
    with pytest.raises(BonusError) as exc:
        debit_certificate(db, cert, manager, 1000, "тест")
    assert "блокировки" in exc.value.message.lower() or "недоступно" in exc.value.message.lower()
