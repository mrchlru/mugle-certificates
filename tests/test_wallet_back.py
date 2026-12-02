"""Оборот pass: ссылка на карту, код списания, сайт команды."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

from bonus.config import Settings
from bonus.wallet_back import apple_back_fields_with_keys, build_wallet_back_fields


def test_build_wallet_back_fields_core() -> None:
    cert = SimpleNamespace(
        expires_on=date(2028, 12, 10),
        token="tok-1",
        short_code="38912271",
        public_number="MR-00011",
    )
    settings = Settings(
        app_public_url="https://bonus.example",
        wallet_team_url="cognium.ru",
    )
    fields = build_wallet_back_fields(
        cert,
        base_url="https://bonus.example",
        settings=settings,
    )
    by_label = {item["label"]: item for item in fields}
    assert by_label["Действует до"]["value"] == "10.12.2028"
    assert by_label["Карта онлайн"]["value"] == "https://bonus.example/c/tok-1"
    assert by_label["Номер карты"]["value"] == "3891-2271"
    team = by_label["Разработано"]
    brand = "Когниум — Бюро Технологических Решений"
    assert team["value"] == brand
    assert team["attributedValue"] == f'<a href="https://cognium.ru">{brand}</a>'
    assert "Карты разработаны командой" not in by_label
    assert "Организация" not in by_label
    assert "MR-00011" not in {item["value"] for item in fields}


def test_wallet_back_skips_team_without_env() -> None:
    cert = SimpleNamespace(
        expires_on=None,
        token="tok-2",
        short_code="12345678",
        public_number="MR-1",
    )
    fields = build_wallet_back_fields(
        cert,
        base_url="https://bonus.example",
        settings=Settings(wallet_team_url=""),
    )
    labels = [item["label"] for item in fields]
    assert labels == ["Карта онлайн", "Номер карты"]


def test_apple_back_fields_have_keys_and_attributed_team() -> None:
    cert = SimpleNamespace(
        expires_on=None,
        token="t",
        short_code="11112222",
        public_number="MR-9",
    )
    fields = apple_back_fields_with_keys(
        cert,
        base_url="https://bonus.example",
        settings=Settings(wallet_team_url="https://example.org"),
    )
    assert fields[0]["key"] == "back0"
    assert fields[0]["label"] == "Карта онлайн"
    team = fields[-1]
    brand = "Когниум — Бюро Технологических Решений"
    assert team["label"] == "Разработано"
    assert team["value"] == brand
    assert team["attributedValue"] == f'<a href="https://example.org">{brand}</a>'
