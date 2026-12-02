"""JSON-тело для AddPass generate API (storeCard rewards layout)."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from bonus.config import get_settings
from bonus.models import Certificate, User
from bonus.parts import list_parts
from bonus.pkpass_fields import (
    WALLET_API_LOGO_TEXT,
    owner_field_label,
    template_hides_holder,
    wallet_date_layout,
)
from bonus.pkpass_images import pkpass_organization_name
from bonus.storage import public_media_url
from bonus.values import format_short_code, format_wallet_balance_rubles
from bonus.wallet_assets import publish_addpass_logo_png, publish_addpass_strip_png
from bonus.wallet_context import resolve_wallet_card_context, wallet_holder_display_name

_LOGO_TEXT_MAX = 23
_HEADER_LABEL_MAX = 13
_HEADER_TEXT_MAX = 12
_SECONDARY_MAX = 40
_LABEL_MAX = 30
_BARCODE_LABEL_MAX = 60


def build_addpass_body(
    db: Session,
    certificate: Certificate,
    holder: User | None,
    *,
    show_balance: bool,
    base_url: str = "",
) -> dict[str, Any]:
    """Поля rewards storeCard AddPass: strip на всю ширину, Code128, баланс справа."""
    ctx = resolve_wallet_card_context(db, certificate)
    settings = get_settings()
    date_layout = wallet_date_layout(settings)
    code_label = format_short_code(certificate.short_code or "") or _barcode_digits(certificate)
    discount = int(ctx.discount_percent or certificate.discount_percent or 0)
    body: dict[str, Any] = {
        # Как в WalletWallet: невидимый logoText, бренд только картинкой.
        "logoText": WALLET_API_LOGO_TEXT[:_LOGO_TEXT_MAX],
        "description": (settings.apple_pass_description or "Бонус")[:80],
        "backgroundColor": _hex_color(ctx.color, fallback="#00A8A8"),
        "foregroundColor": "#FFFFFF",
        # Подписи (Баланс / Владелец / Скидка) — белые, как текст значений.
        "labelColor": "#FFFFFF",
        # Code128: message — значение для сканера, label — подпись под штрихкодом.
        "barcode": {
            "format": "code128",
            "message": code_label[:256],
            "label": code_label[:_BARCODE_LABEL_MAX],
        },
    }
    if show_balance:
        rubles = _display_balance_rubles(db, certificate)
        if rubles >= 0:
            body["headerLabelRight"] = "Баланс"[:_HEADER_LABEL_MAX]
            body["headerTextRight"] = format_wallet_balance_rubles(rubles)[:_HEADER_TEXT_MAX]
    _apply_secondary_fields(
        body,
        certificate,
        holder,
        discount=discount,
        date_layout=date_layout,
    )
    logo_url = _addpass_logo_url(
        logo_source=ctx.logo_source if ctx.logo_custom else "",
        logo_custom=ctx.logo_custom,
        base_url=base_url,
    )
    if logo_url:
        body["customLogoURL"] = logo_url
    strip_url = _store_card_strip_url(
        ctx.strip_source,
        base_url=base_url,
        fill=ctx.color,
    )
    if strip_url:
        # Official rewards layout: storeCard + stripImageURL (PNG 1125×432).
        # Без primaryText — баннер без текстового оверлея.
        body["passStyle"] = "storeCard"
        body["stripImageURL"] = strip_url
    else:
        body["primaryText"] = "Бонус"
    back = _back_fields(db, certificate, holder, base_url=base_url, show_balance=show_balance)
    if back:
        body["backfields"] = back
    return body


def _apply_secondary_fields(
    body: dict[str, Any],
    certificate: Certificate,
    holder: User | None,
    *,
    discount: int,
    date_layout: str,
) -> None:
    """Как face_secondary у WW: владелец / скидка / срок — без MR и без типа."""
    left_label = ""
    left_value = ""
    right_label = ""
    right_value = ""
    if not template_hides_holder(certificate):
        owner = wallet_holder_display_name(holder)
        if owner:
            left_label = owner_field_label(certificate, date_layout=date_layout)[:_LABEL_MAX]
            left_value = owner[:_SECONDARY_MAX]
    if discount > 0:
        if left_value:
            right_label = "Скидка"[:_LABEL_MAX]
            right_value = f"{discount}%"[:_SECONDARY_MAX]
        else:
            left_label = "Скидка"[:_LABEL_MAX]
            left_value = f"{discount}%"[:_SECONDARY_MAX]
    date_in_owner_label = bool(left_value) and date_layout == "owner_label"
    if certificate.expires_on is not None and not date_in_owner_label:
        until = certificate.expires_on.strftime("%d.%m.%Y")
        if not left_value:
            left_label = "До"[:_LABEL_MAX]
            left_value = until[:_SECONDARY_MAX]
        elif not right_value:
            right_label = "До"[:_LABEL_MAX]
            right_value = until[:_SECONDARY_MAX]
        else:
            body["auxiliaryLabelLeft"] = "До"[:_LABEL_MAX]
            body["auxiliaryTextLeft"] = until[:_SECONDARY_MAX]
    if left_value:
        body["secondaryLabelLeft"] = left_label
        body["secondaryTextLeft"] = left_value
    if right_value:
        body["secondaryLabelRight"] = right_label
        body["secondaryTextRight"] = right_value


def _back_fields(
    db: Session,
    certificate: Certificate,
    holder: User | None,
    *,
    base_url: str,
    show_balance: bool,
) -> list[dict[str, str]]:
    """Краткая оборотная сторона без дублирования лица."""
    del holder, show_balance
    fields: list[dict[str, str]] = []
    if certificate.expires_on is not None:
        fields.append(
            {
                "label": "Действует до",
                "value": certificate.expires_on.strftime("%d.%m.%Y"),
            }
        )
    org = pkpass_organization_name(get_settings())
    if org:
        fields.append({"label": "Организация", "value": org[:80]})
    root = _public_root(base_url)
    if root:
        fields.append({"label": "Карта онлайн", "value": root[:200]})
    number = (certificate.public_number or "").strip()
    if number:
        fields.append({"label": "Номер карты", "value": number[:40]})
    return fields[:30]


def _addpass_logo_url(
    *,
    logo_source: str,
    logo_custom: bool,
    base_url: str,
) -> str:
    """HTTPS URL уменьшенного логотипа для customLogoURL."""
    published = publish_addpass_logo_png(
        logo_source,
        logo_custom=logo_custom,
        base_url=base_url,
    )
    if published:
        absolute = _join_public(published, base_url=base_url)
        if absolute.startswith("https://"):
            return absolute
    return _absolute_https_url(
        "",
        base_url=base_url,
        fallback_static="wallet/logo.png",
    )


def _store_card_strip_url(strip_source: str, *, base_url: str, fill: str) -> str:
    """HTTPS URL PNG-баннера для stripImageURL (AddPass storeCard)."""
    published = publish_addpass_strip_png(
        strip_source,
        base_url=base_url,
        fill=fill,
    )
    if published:
        absolute = _join_public(published, base_url=base_url)
        if absolute.startswith("https://"):
            return absolute
    return _absolute_https_url(
        "",
        base_url=base_url,
        fallback_static="wallet/strip.png",
    )


def _barcode_digits(certificate: Certificate) -> str:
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
        return "https://" + root[len("http://") :]
    return root


def _hex_color(raw: str, *, fallback: str) -> str:
    text = (raw or "").strip()
    if text.startswith("#") and len(text) in {4, 7}:
        return text.upper() if len(text) == 7 else text
    if len(text) in {3, 6} and all(ch in "0123456789abcdefABCDEF" for ch in text):
        return f"#{text.upper()}"
    return fallback


def _display_balance_rubles(db: Session, certificate: Certificate) -> int:
    parts = list_parts(db, certificate.id)
    if parts:
        total = sum(max(0, int(part.balance or 0)) for part in parts)
        return total // 100
    return max(0, int(certificate.balance or 0)) // 100
