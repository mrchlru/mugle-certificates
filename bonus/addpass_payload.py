"""JSON-тело для AddPass generate API."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from bonus.config import get_settings
from bonus.models import Certificate, User
from bonus.parts import list_parts
from bonus.pkpass_images import pkpass_organization_name
from bonus.values import format_short_code, format_wallet_balance_rubles
from bonus.wallet_context import resolve_wallet_card_context, wallet_holder_display_name

_PRIMARY_MAX = 36
_LOGO_MAX = 36


def build_addpass_body(
    db: Session,
    certificate: Certificate,
    holder: User | None,
    *,
    show_balance: bool,
) -> dict[str, Any]:
    """Минимальное тело POST /api/v1/generate для Apple Wallet pass."""
    ctx = resolve_wallet_card_context(db, certificate)
    settings = get_settings()
    primary = wallet_holder_display_name(holder) or (certificate.public_number or "Карта")
    logo = pkpass_organization_name(settings) or "Teams Bonus"
    barcode_message = _barcode_message(certificate)
    body: dict[str, Any] = {
        "primaryText": primary[:_PRIMARY_MAX],
        "logoText": logo[:_LOGO_MAX],
        "backgroundColor": _hex_color(ctx.color, fallback="#00A8A8"),
        "foregroundColor": "#FFFFFF",
        "labelColor": "#FFFFFF",
        "barcode": {
            "format": "code128",
            "message": barcode_message,
            "altText": format_short_code(certificate.short_code or "") or barcode_message,
        },
        "secondaryLabelLeft": "Номер",
        "secondaryTextLeft": (certificate.public_number or "")[:36] or "—",
    }
    if ctx.segment_label:
        body["secondaryLabelRight"] = "Тип"
        body["secondaryTextRight"] = ctx.segment_label[:36]
    if show_balance:
        rubles = _display_balance_rubles(db, certificate)
        if rubles >= 0:
            body["auxiliaryLabelLeft"] = "Баланс"
            body["auxiliaryTextLeft"] = format_wallet_balance_rubles(rubles)[:36]
    if certificate.expires_on is not None:
        body["auxiliaryLabelRight"] = "До"
        body["auxiliaryTextRight"] = certificate.expires_on.strftime("%d.%m.%Y")
    return body


def _barcode_message(certificate: Certificate) -> str:
    """Код для сканера: short_code без дефисов или public_number."""
    short = (certificate.short_code or "").replace("-", "").replace(" ", "").strip()
    if short:
        return short[:128]
    public = (certificate.public_number or "").strip()
    if public:
        return public[:128]
    return str(certificate.id)


def _hex_color(raw: str, *, fallback: str) -> str:
    text = (raw or "").strip()
    if text.startswith("#") and len(text) in {4, 7}:
        return text
    if len(text) in {3, 6} and all(ch in "0123456789abcdefABCDEF" for ch in text):
        return f"#{text}"
    return fallback


def _display_balance_rubles(db: Session, certificate: Certificate) -> int:
    parts = list_parts(db, certificate.id)
    if parts:
        total = sum(max(0, int(part.balance or 0)) for part in parts)
        return total // 100
    return max(0, int(certificate.balance or 0)) // 100
