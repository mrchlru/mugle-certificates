"""Цвет Wallet берётся из шаблона, даже если certificate.color устарел."""

from types import SimpleNamespace

from bonus.pkpass_fields import apply_walletwallet_pass_colors
from bonus.wallet_context import resolve_card_face_color, resolve_wallet_card_context


def test_resolve_card_face_color_prefers_template() -> None:
    certificate = SimpleNamespace(color="#00A8A8")
    template = SimpleNamespace(color="#B91C1C")
    assert resolve_card_face_color(certificate, template) == "#B91C1C"
    assert resolve_card_face_color(certificate, None) == "#00A8A8"
    assert resolve_card_face_color(SimpleNamespace(color=""), None) == "#00A8A8"


def test_resolve_wallet_card_context_uses_template_color(monkeypatch) -> None:
    certificate = SimpleNamespace(
        color="#00A8A8",
        discount_percent=0,
        template_id=1,
        template=None,
        segment=None,
        segment_id=None,
    )
    template = SimpleNamespace(
        name="Пинчи",
        color="#B91C1C",
        image_path="strip.png",
        logo_path="",
        discount_percent=20,
    )
    monkeypatch.setattr(
        "bonus.wallet_context._resolve_template",
        lambda db, cert: template,
    )
    monkeypatch.setattr(
        "bonus.wallet_context.template_logo_is_custom",
        lambda item: False,
    )
    ctx = resolve_wallet_card_context(SimpleNamespace(), certificate)
    assert ctx.color == "#B91C1C"
    assert ctx.discount_percent == 20


def test_walletwallet_keeps_custom_hex_without_green_preset() -> None:
    body: dict = {}
    apply_walletwallet_pass_colors(body, card_color="#C4A574", allow_pro_color=True)
    assert body["color"] == "#C4A574"
    assert "colorPreset" not in body

    body_preset: dict = {}
    apply_walletwallet_pass_colors(body_preset, card_color="#B91C1C", allow_pro_color=True)
    assert body_preset["color"] == "#B91C1C"
    assert body_preset["colorPreset"] == "red"
