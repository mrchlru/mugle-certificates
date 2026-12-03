"""Сборка Apple pass.json и ссылки WalletPasses без подписи."""

from datetime import date
from types import SimpleNamespace
from urllib.parse import unquote

from bonus.apple_wallet import pkpass_download_url, walletpasses_url
from bonus.apple_wallet import _build_pass_json
from bonus.config import Settings
from bonus.models import CertificateStatus


def test_walletpasses_url_encodes_pkpass() -> None:
    href = walletpasses_url("https://bonus.example/c/tok/apple-wallet.pkpass")
    assert href.startswith("https://walletpass.io?u=")
    assert "apple-wallet.pkpass" in unquote(href)


def test_pkpass_download_url() -> None:
    cert = SimpleNamespace(token="abc123")
    assert (
        pkpass_download_url(cert, "https://bonus.example")
        == "https://bonus.example/c/abc123/apple-wallet.pkpass"
    )


def test_build_pass_json_from_template() -> None:
    settings = Settings(
        apple_pass_type_id="pass.com.mugle.bonus",
        apple_team_id="TEAM123",
        apple_organization_name="Mugle Rest",
        wallet_team_url="https://cognium.ru",
    )
    template = SimpleNamespace(name="Кухня", color="#00B596")
    cert = SimpleNamespace(
        id=4,
        public_number="MR-00004",
        short_code="12345678",
        balance=250_000,
        color="#00B596",
        discount_percent=5,
        token="tok",
        expires_on=date(2026, 12, 31),
        status=CertificateStatus.active,
        template=template,
        segment=SimpleNamespace(name="Сотрудник"),
    )
    holder = SimpleNamespace(full_name="Анна")
    body = _build_pass_json(cert, holder, base_url="https://bonus.example", settings=settings)
    assert body["passTypeIdentifier"] == "pass.com.mugle.bonus"
    assert body["teamIdentifier"] == "TEAM123"
    assert body["organizationName"] == "Mugle Rest"
    assert "logoText" not in body
    assert body["backgroundColor"] == "rgb(0, 181, 150)"
    assert body["storeCard"]["headerFields"][0]["value"].replace("\u00a0", " ") == "2 500"
    assert "₽" not in body["storeCard"]["headerFields"][0]["value"]
    assert body["barcode"]["message"] == "12345678"
    assert body["storeCard"]["secondaryFields"][0]["value"] == "Анна"
    back = {item["label"]: item for item in body["storeCard"]["backFields"]}
    assert back["Действует до"]["value"] == "31.12.2026"
    assert back["Карта онлайн"]["value"] == "https://bonus.example/c/tok"
    assert back["Номер карты"]["value"] == "1234-5678"
    brand = "Когниум — Бюро Технологических Решений"
    assert back["Разработано"]["value"] == brand
    assert back["Разработано"]["attributedValue"] == f'<a href="https://cognium.ru">{brand}</a>'
    assert "MR-00004" not in {item["value"] for item in body["storeCard"]["backFields"]}


def test_build_pass_json_hides_holder_when_template_flag() -> None:
    settings = Settings(
        apple_pass_type_id="pass.com.mugle.bonus",
        apple_team_id="TEAM123",
        apple_organization_name="Mugle Rest",
    )
    template = SimpleNamespace(name="Бартер", color="#00B596", hide_holder=True)
    cert = SimpleNamespace(
        id=5,
        public_number="MR-00005",
        short_code="87654321",
        balance=100_000,
        color="#00B596",
        discount_percent=0,
        token="tok2",
        expires_on=None,
        status=CertificateStatus.active,
        template=template,
        segment=SimpleNamespace(name="Бартер"),
    )
    body = _build_pass_json(
        cert, SimpleNamespace(full_name="Секрет"), base_url="https://bonus.example", settings=settings
    )
    assert body["storeCard"]["secondaryFields"] == []
    assert all(field["key"] != "segment" for field in body["storeCard"]["auxiliaryFields"])
    assert "logoText" not in body
    back = {item["label"]: item["value"] for item in body["storeCard"]["backFields"]}
    assert back["Номер карты"] == "8765-4321"
    assert back["Карта онлайн"] == "https://bonus.example/c/tok2"


def test_build_pass_json_discount_stays_right_when_holder_hidden() -> None:
    settings = Settings(
        apple_pass_type_id="pass.com.mugle.bonus",
        apple_team_id="TEAM123",
        apple_organization_name="Mugle Rest",
    )
    template = SimpleNamespace(
        name="Сотрудник",
        color="#00A8A8",
        hide_holder=True,
        discount_percent=30,
    )
    cert = SimpleNamespace(
        id=6,
        public_number="MR-00006",
        short_code="11112222",
        balance=1_000_000,
        color="#00A8A8",
        discount_percent=30,
        token="tok3",
        expires_on=None,
        status=CertificateStatus.active,
        template=template,
        segment=SimpleNamespace(name="Сотрудник"),
    )
    body = _build_pass_json(
        cert, SimpleNamespace(full_name="Секрет"), base_url="https://bonus.example", settings=settings
    )
    secondary = body["storeCard"]["secondaryFields"]
    assert secondary[0]["key"] == "secondaryPad"
    assert secondary[1]["key"] == "discount"
    assert secondary[1]["value"] == "30%"
    assert secondary[1]["textAlignment"] == "PKTextAlignmentRight"


def test_build_pass_json_shows_expiry_when_holder_hidden() -> None:
    from datetime import date

    settings = Settings(
        apple_pass_type_id="pass.com.mugle.bonus",
        apple_team_id="TEAM123",
        apple_organization_name="Mugle Rest",
        wallet_date_layout="owner_label",
    )
    template = SimpleNamespace(
        name="Бартер",
        color="#1A2A6B",
        hide_holder=True,
        discount_percent=0,
    )
    cert = SimpleNamespace(
        id=7,
        public_number="MR-00007",
        short_code="85368120",
        balance=1_000_000,
        color="#1A2A6B",
        discount_percent=0,
        token="tok4",
        expires_on=date(2028, 11, 11),
        status=CertificateStatus.active,
        template=template,
        segment=SimpleNamespace(name="Бартер"),
    )
    body = _build_pass_json(
        cert, SimpleNamespace(full_name="Секрет"), base_url="https://bonus.example", settings=settings
    )
    secondary = body["storeCard"]["secondaryFields"]
    assert secondary[0]["key"] == "secondaryPad"
    assert secondary[1]["key"] == "expires"
    assert secondary[1]["label"] == "ДЕЙСТВУЕТ ДО"
    assert secondary[1]["value"] == "11.11.2028"
    assert secondary[1]["textAlignment"] == "PKTextAlignmentRight"


def test_build_pass_json_expiry_left_discount_right_when_holder_hidden() -> None:
    from datetime import date

    settings = Settings(
        apple_pass_type_id="pass.com.mugle.bonus",
        apple_team_id="TEAM123",
        apple_organization_name="Mugle Rest",
        wallet_date_layout="owner_label",
    )
    template = SimpleNamespace(
        name="Бартер",
        color="#1A2A6B",
        hide_holder=True,
        discount_percent=30,
    )
    cert = SimpleNamespace(
        id=8,
        public_number="MR-00008",
        short_code="85368121",
        balance=1_000_000,
        color="#1A2A6B",
        discount_percent=30,
        token="tok5",
        expires_on=date(2028, 10, 31),
        status=CertificateStatus.active,
        template=template,
        segment=SimpleNamespace(name="Бартер"),
    )
    body = _build_pass_json(
        cert, SimpleNamespace(full_name="Секрет"), base_url="https://bonus.example", settings=settings
    )
    secondary = body["storeCard"]["secondaryFields"]
    assert secondary[0]["key"] == "expires"
    assert secondary[0]["value"] == "31.10.2028"
    assert secondary[1]["key"] == "discount"
    assert secondary[1]["value"] == "30%"
    assert secondary[1]["textAlignment"] == "PKTextAlignmentRight"
