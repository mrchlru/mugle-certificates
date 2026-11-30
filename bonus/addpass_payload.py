"""JSON-тело для AddPass generate API."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from bonus.config import get_settings
from bonus.models import Certificate, User
from bonus.parts import list_parts
from bonus.pkpass_images import pkpass_organization_name
from bonus.storage import public_media_url
from bonus.values import format_short_code, format_wallet_balance_rubles
from bonus.wallet_context import resolve_wallet_card_context

_PRIMARY_MAX = 36
_LOGO_TEXT_MAX = 23
_HEADER_LABEL_MAX = 13
_HEADER_TEXT_MAX = 12
_SECONDARY_MAX = 40
_LABEL_MAX = 30


def build_addpass_body(
    db: Session,
    certificate: Certificate,
    holder: User | None,
    *,
    show_balance: bool,
    base_url: str = "",
) -> dict[str, Any]:
    """Тело POST /generate: баланс справа сверху, баннер/лого, pdf417, скидка."""
    del holder
    ctx = resolve_wallet_card_context(db, certificate)
    settings = get_settings()
    logo_text = (pkpass_organization_name(settings) or "Teams Bonus")[:_LOGO_TEXT_MAX]
    code_digits = _barcode_message(certificate)
    code_label = format_short_code(certificate.short_code or "") or code_digits
    body: dict[str, Any] = {
        "primaryText": _primary_text(ctx.discount_percent, code_label),
        "logoText": logo_text,
        "backgroundColor": _hex_color(ctx.color, fallback="#00A8A8"),
        "foregroundColor": "#FFFFFF",
        "labelColor": "#FFFFFF",
        # AddPass не умеет Code128 — pdf417 ближе к «штрихкоду», цифры в label.
        "barcode": {
            "format": "pdf417",
            "message": code_digits[:256],
            "label": code_label[:30],
        },
    }
    if show_balance:
        rubles = _display_balance_rubles(db, certificate)
        if rubles >= 0:
            body["headerLabelRight"] = "Баланс"[:_HEADER_LABEL_MAX]
            body["headerTextRight"] = format_wallet_balance_rubles(rubles)[:_HEADER_TEXT_MAX]
    if certificate.expires_on is not None:
        body["secondaryLabelLeft"] = "До"[:_LABEL_MAX]
        body["secondaryTextLeft"] = certificate.expires_on.strftime("%d.%m.%Y")[:_SECONDARY_MAX]
    logo_url = _absolute_https_url(
        ctx.logo_source if ctx.logo_custom else "",
        base_url=base_url,
        fallback_static="wallet/logo.png",
    )
    if logo_url:
        body["customLogoURL"] = logo_url
    strip_url = _absolute_https_url(
        ctx.strip_source,
        base_url=base_url,
        fallback_static="wallet/strip.png",
    )
    if strip_url:
        body["thumbnailURL"] = strip_url
    return body


def _primary_text(discount_percent: int, code_label: str) -> str:
    """Hero: скидка, иначе номер под штрихкодом (без MR- и без ФИО)."""
    if discount_percent > 0:
        return f"Скидка {int(discount_percent)}%"[:_PRIMARY_MAX]
    cleaned = (code_label or "").strip() or "Бонус"
    return cleaned[:_PRIMARY_MAX]


def _barcode_message(certificate: Certificate) -> str:
    """Код для сканера: short_code без дефисов."""
    short = (certificate.short_code or "").replace("-", "").replace(" ", "").strip()
    if short:
        return short[:256]
    public = (certificate.public_number or "").strip()
    if public:
        return public[:256]
    return str(certificate.id)


def _absolute_https_url(
    source: str,
    *,
    base_url: str,
    fallback_static: str = "",
) -> str:
    """HTTPS URL для AddPass (картинки тянет сам сервис при generate)."""
    cleaned = (source or "").strip()
    if cleaned:
        if cleaned.startswith(("http://", "https://")):
            return cleaned if cleaned.startswith("https://") else ""
        public = public_media_url(cleaned)
        absolute = _join_public(public, base_url=base_url)
        if absolute.startswith("https://"):
            return absolute
    if not fallback_static:
        return ""
    root = _public_root(base_url)
    if not root.startswith("https://"):
        return ""
    return f"{root}/static/{fallback_static.lstrip('/')}"


def _join_public(public: str, *, base_url: str) -> str:
    text = (public or "").strip()
    if text.startswith(("http://", "https://")):
        return text
    root = _public_root(base_url)
    if not root or not text:
        return ""
    if text.startswith("/"):
        return f"{root}{text}"
    return f"{root}/{text}"


def _public_root(base_url: str) -> str:
    root = (base_url or get_settings().app_public_url or "").strip().rstrip("/")
    if root.startswith("http://"):
        # AddPass требует HTTPS для картинок.
        return "https://" + root[len("http://") :]
    return root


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
