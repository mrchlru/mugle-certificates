"""Тесты AddPass: тело запроса и провайдер без живого API."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from bonus.addpass_payload import build_addpass_body
from bonus.addpass_provider import AddPassProvider, addpass_ready
from bonus.app_settings import wallet_feature_enabled
from bonus.config import Settings, get_settings
from bonus.pkpass_fields import WALLET_API_LOGO_TEXT
from bonus.wallet_provider import CreatePassResult, WalletProviderError, get_wallet_provider
from bonus.wallet_sources import WalletSource, resolve_active_wallet_source


def test_addpass_ready_requires_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ADDPASS_API_KEY", "")
    get_settings.cache_clear()
    assert addpass_ready(get_settings()) is False
    monkeypatch.setenv("ADDPASS_API_KEY", "test-secret-key")
    get_settings.cache_clear()
    assert addpass_ready(get_settings()) is True
    get_settings.cache_clear()


def test_build_addpass_body_matches_walletwallet_face() -> None:
    db = MagicMock()
    db.get.return_value = None
    template = SimpleNamespace(hide_holder=False)
    with patch("bonus.addpass_payload.list_parts", return_value=[]), patch(
        "bonus.addpass_payload.resolve_wallet_card_context",
        return_value=SimpleNamespace(
            color="#731306",
            segment_label="Карта партнера",
            strip_source="templates/strip.webp",
            logo_source="templates/logo.webp",
            logo_custom=True,
            discount_percent=30,
        ),
    ), patch(
        "bonus.addpass_payload.public_media_url",
        side_effect=lambda path: f"https://cdn.example/{path}",
    ), patch(
        "bonus.addpass_payload.publish_addpass_strip_png",
        return_value="https://cdn.example/aabb_strip.png",
    ), patch(
        "bonus.addpass_payload.publish_addpass_logo_png",
        return_value="https://cdn.example/aabb_logo.png",
    ), patch(
        "bonus.addpass_payload.wallet_date_layout",
        return_value="owner_label",
    ):
        cert = SimpleNamespace(
            id=42,
            public_number="MR-00011",
            short_code="38912271",
            balance=1_000_000,
            expires_on=date(2028, 12, 10),
            discount_percent=30,
            template=template,
            company="ООО",
            note="",
            token="card-token-42",
        )
        holder = SimpleNamespace(full_name="Марков Роман Иванович")
        with patch(
            "bonus.wallet_back.get_settings",
            return_value=Settings(
                app_public_url="https://bonus.example",
                wallet_team_url="https://cognium.ru",
            ),
        ):
            body = build_addpass_body(
                db,
                cert,
                holder,
                show_balance=True,
                base_url="https://bonus.example",
            )
    assert "primaryText" not in body
    assert body["passStyle"] == "storeCard"
    assert body["logoText"] == WALLET_API_LOGO_TEXT
    assert body["labelColor"] == "#FFFFFF"
    assert body["description"] == "Бонус"
    assert body["headerLabelRight"] == "Баланс"
    assert body["headerTextRight"]
    assert body["secondaryLabelLeft"].startswith("Владелец")
    assert body["secondaryTextLeft"] == "Марков Роман"
    assert body["secondaryLabelRight"] == "Скидка"
    assert body["secondaryTextRight"] == "30%"
    assert body["barcode"]["format"] == "code128"
    assert body["barcode"]["message"] == "3891-2271"
    assert body["barcode"]["label"] == "3891-2271"
    assert "qrCodeText" not in body
    assert body["customLogoURL"] == "https://cdn.example/aabb_logo.png"
    assert body["stripImageURL"] == "https://cdn.example/aabb_strip.png"
    assert "stripURL" not in body
    assert "thumbnailURL" not in body
    assert body.get("secondaryTextRight") != "Карта партнера"
    back = {item["label"]: item["value"] for item in body["backfields"]}
    assert back["Действует до"] == "10.12.2028"
    assert back["Карта онлайн"] == "https://bonus.example/c/card-token-42"
    assert back["Номер карты"] == "3891-2271"
    assert back["Разработано"] == "Когниум — Бюро Технологических Решений"
    assert "Организация" not in back
    assert "MR-00011" not in back.values()
    assert "https://cognium.ru" not in back.values()


def test_addpass_provider_skips_live_call_without_key() -> None:
    settings = Settings(addpass_api_key="")
    provider = AddPassProvider(settings)
    with pytest.raises(WalletProviderError) as exc:
        provider.create_pass(
            MagicMock(),
            SimpleNamespace(id=1, holder=None),
            None,
            base_url="https://example.com",
            show_balance=False,
            notify_on_change=False,
        )
    assert exc.value.status_code == 401


def test_addpass_provider_returns_pkpass_bytes() -> None:
    settings = Settings(addpass_api_key="secret-not-logged")
    provider = AddPassProvider(settings)
    fake_pkpass = b"PK\x03\x04fake"
    mock_response = MagicMock()
    mock_response.is_success = True
    mock_response.content = fake_pkpass
    mock_response.status_code = 200
    with patch("bonus.addpass_provider.build_addpass_body", return_value={"primaryText": "A"}), patch(
        "bonus.addpass_provider.httpx.Client"
    ) as client_cls:
        client_cls.return_value.__enter__.return_value.post.return_value = mock_response
        result = provider.create_pass(
            MagicMock(),
            SimpleNamespace(id=7, holder=None),
            None,
            base_url="https://example.com",
            show_balance=False,
            notify_on_change=False,
        )
    assert isinstance(result, CreatePassResult)
    assert result.pkpass == fake_pkpass
    assert result.share_url == ""
    assert result.serial.startswith("addpass-7-")
    post_kwargs = client_cls.return_value.__enter__.return_value.post.call_args
    headers = post_kwargs.kwargs["headers"]
    assert headers["Authorization"] == "Bearer secret-not-logged"
    assert headers["Accept"] == "application/vnd.apple.pkpass"


def test_resolve_prefers_addpass_when_selected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ADDPASS_API_KEY", "addpass-test")
    monkeypatch.setenv("WALLETWALLET_API_KEY", "")
    get_settings.cache_clear()
    db = MagicMock()
    settings_row = SimpleNamespace(
        wallet_enabled=False,
        addpass_enabled=True,
        wallet_source="addpass",
        wallet_provider_paused_until=None,
    )
    with patch("bonus.app_settings.get_app_settings", return_value=settings_row):
        assert resolve_active_wallet_source(db) is WalletSource.addpass
        assert wallet_feature_enabled(db) is True
        provider = get_wallet_provider(db=db)
        assert isinstance(provider, AddPassProvider)
    get_settings.cache_clear()


def test_no_source_means_feature_off() -> None:
    db = MagicMock()
    settings_row = SimpleNamespace(
        wallet_enabled=False,
        addpass_enabled=False,
        wallet_source="walletwallet",
        wallet_provider_paused_until=None,
    )
    with patch("bonus.app_settings.get_app_settings", return_value=settings_row):
        assert resolve_active_wallet_source(db) is None
        assert wallet_feature_enabled(db) is False
