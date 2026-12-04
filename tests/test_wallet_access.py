"""Массовая выдача Wallet и парсинг id из сводки."""

from __future__ import annotations

import pytest
from sqlalchemy import select

import bonus.db as database
from bonus.models import Base, Role, WalletSyncJob
from bonus.routes_hr import _parse_certificate_id_list, _parse_id_list
from bonus.services import IssueDraft, issue_certificate
from bonus.wallet_access import set_wallet_allowed_bulk
from tests.test_bonus import _db, _draft, _person


@pytest.fixture(autouse=True)
def fresh_db() -> None:
    database.configure_database("sqlite://")
    assert database.engine is not None
    Base.metadata.drop_all(database.engine)
    Base.metadata.create_all(database.engine)


def test_parse_id_list_accepts_spaces_like_summary() -> None:
    assert _parse_id_list("1124 1125 1126") == [1124, 1125, 1126]
    assert _parse_certificate_id_list("1124,1125 1126") == [1124, 1125, 1126]


def test_new_certificate_has_wallet_allowed_by_default() -> None:
    db = _db()
    hr = _person(db, "hr-wallet-default", Role.hr)
    issued = issue_certificate(db, _draft(1_000_00), hr, sync_external=False)
    assert issued.certificate.wallet_allowed is True


def test_wallet_access_bulk_grants_and_enqueues() -> None:
    from unittest.mock import patch

    db = _db()
    admin = _person(db, "admin-wallet-bulk", Role.admin)
    first = issue_certificate(db, _draft(1_000_00), admin, sync_external=False).certificate
    second = issue_certificate(db, _draft(2_000_00), admin, sync_external=False).certificate
    first.wallet_allowed = False
    second.wallet_allowed = False
    db.commit()

    with patch(
        "bonus.wallet_queue.app_settings_module.wallet_feature_enabled",
        return_value=True,
    ):
        count = set_wallet_allowed_bulk(
            db, [first.id, second.id], allowed=True, actor=admin
        )
    assert count == 2
    db.refresh(first)
    db.refresh(second)
    assert first.wallet_allowed is True
    assert second.wallet_allowed is True
    jobs = list(
        db.scalars(
            select(WalletSyncJob).where(
                WalletSyncJob.certificate_id.in_([first.id, second.id])
            )
        ).all()
    )
    assert len(jobs) == 2
    assert all(job.status == "pending" for job in jobs)


def test_wallet_access_bulk_skips_unchanged() -> None:
    db = _db()
    admin = _person(db, "admin-wallet-skip", Role.admin)
    cert = issue_certificate(db, _draft(1_000_00), admin, sync_external=False).certificate
    assert cert.wallet_allowed is True
    count = set_wallet_allowed_bulk(db, [cert.id], allowed=True, actor=admin)
    assert count == 0
