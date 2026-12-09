"""Поля лицевой стороны .pkpass (WalletWallet JSON и Apple storeCard)."""

from __future__ import annotations

from typing import Any

from bonus.config import Settings, get_settings
from bonus.models import Certificate, User
from bonus.wallet_context import wallet_holder_display_name

# WalletWallet требует title | primaryFields | logoText; без видимого текста на карте.
WALLET_API_LOGO_TEXT = "\u200b"


def wallet_date_layout(settings: Settings | None = None) -> str:
    """footer — WalletWallet footerFields; owner_label — дата в подписи владельца."""
    cfg = settings or get_settings()
    layout = (getattr(cfg, "wallet_date_layout", None) or "footer").strip().casefold()
    if layout == "owner_label":
        return "owner_label"
    return "footer"


def owner_field_label(certificate: Certificate, *, date_layout: str) -> str:
    if certificate.expires_on is None or date_layout != "owner_label":
        return "Владелец карты"
    until = certificate.expires_on.strftime("%d.%m.%Y")
    return f"Владелец карты · до {until}"


def template_hides_holder(certificate: Certificate) -> bool:
    """Читает флаг шаблона: не показывать ФИО/тип на лице карты."""
    template = getattr(certificate, "template", None)
    return bool(getattr(template, "hide_holder", False)) if template is not None else False


def face_secondary_walletwallet(
    certificate: Certificate,
    holder: User | None,
    *,
    discount_percent: int,
    date_layout: str,
) -> list[dict[str, str]]:
    """Владелец и скидка; без «Тип» и без отдельного «Срок» в строке."""
    fields: list[dict[str, str]] = []
    if not template_hides_holder(certificate):
        owner = wallet_holder_display_name(holder)
        if owner:
            fields.append(
                {
                    "label": owner_field_label(certificate, date_layout=date_layout),
                    "value": owner,
                }
            )
    discount = int(discount_percent or certificate.discount_percent or 0)
    if discount:
        fields.append({"label": "Скидка", "value": f"{discount}%"})
    return fields


def apply_walletwallet_expiry(
    body: dict[str, Any],
    certificate: Certificate,
    *,
    date_layout: str,
) -> None:
    """footerFields на store card часто не виден — см. owner_label."""
    body.pop("footerFields", None)
    if certificate.expires_on is None or date_layout != "footer":
        return
    body["footerFields"] = [
        {
            "label": "Действует до",
            "value": certificate.expires_on.strftime("%d.%m.%Y"),
        }
    ]


def face_store_card_apple(
    certificate: Certificate,
    holder: User | None,
    *,
    discount_percent: int,
    date_layout: str,
) -> dict[str, list[dict[str, Any]]]:
    """storeCard: слева владелец/срок, справа всегда скидка."""
    secondary: list[dict[str, Any]] = []
    auxiliary: list[dict[str, Any]] = []
    has_holder = False
    if not template_hides_holder(certificate):
        owner = wallet_holder_display_name(holder)
        if owner:
            has_holder = True
            label = owner_field_label(certificate, date_layout=date_layout)
            secondary.append({"key": "holder", "label": label.upper(), "value": owner})
    expires_value = (
        certificate.expires_on.strftime("%d.%m.%Y")
        if certificate.expires_on is not None
        else ""
    )
    date_in_holder = has_holder and date_layout == "owner_label" and bool(expires_value)
    show_expires = bool(expires_value) and not date_in_holder
    discount = int(discount_percent or certificate.discount_percent or 0)
    expires_field: dict[str, Any] = {
        "key": "expires",
        "label": "ДЕЙСТВУЕТ ДО",
        "value": expires_value,
        "textAlignment": "PKTextAlignmentLeft",
    }
    discount_field: dict[str, Any] = {
        "key": "discount",
        "label": "СКИДКА",
        "value": f"{discount}%",
        "textAlignment": "PKTextAlignmentRight",
    }
    # Ряд secondary: [лево][право]. Пустой nbsp Wallet часто игнорит — слева реальное поле.
    if has_holder:
        if discount:
            secondary.append(discount_field)
        elif show_expires:
            # Срок уже в подписи владельца при owner_label; иначе — справа не дублируем.
            pass
    elif show_expires and discount:
        secondary.append(expires_field)
        secondary.append(discount_field)
    elif discount:
        secondary.append({"key": "secondaryPad", "label": " ", "value": " "})
        secondary.append(discount_field)
    elif show_expires:
        # Одна дата без скидки — справа (не раздувать на весь ряд).
        secondary.append({"key": "secondaryPad", "label": " ", "value": " "})
        expires_field["textAlignment"] = "PKTextAlignmentRight"
        secondary.append(expires_field)
    if show_expires and date_layout == "footer" and has_holder:
        auxiliary.append(
            {
                "key": "expires",
                "label": "ДЕЙСТВУЕТ ДО",
                "value": expires_value,
            }
        )
    return {"secondaryFields": secondary, "auxiliaryFields": auxiliary}


def _hex_to_rgb(color: str) -> tuple[int, int, int]:
    cleaned = (color or "").strip().lstrip("#")
    if len(cleaned) != 6:
        return 255, 90, 0
    return int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16)


def _rgb_css(rgb: tuple[int, int, int]) -> str:
    return f"rgb({rgb[0]}, {rgb[1]}, {rgb[2]})"


_PRESET_BG = {
    "green": "#00A8A8",
    "blue": "#1D4ED8",
    "orange": "#FF5A00",
    "red": "#B91C1C",
    "purple": "#7C3AED",
    "dark": "#111111",
}

_HEX_TO_PRESET = {
    "#00A8A8": "green",
    "#FF5A00": "orange",
    "#B91C1C": "red",
    "#1D4ED8": "blue",
    "#111111": "dark",
    "#7C3AED": "purple",
}


def walletwallet_preset_for_hex(hex_color: str) -> str | None:
    """Пресет WalletWallet для типовых цветов карты (влияет на контраст текста)."""
    cleaned = (hex_color or "").strip().upper()
    if len(cleaned) == 7 and cleaned.startswith("#"):
        return _HEX_TO_PRESET.get(cleaned)
    return None


def resolve_walletwallet_background_hex(body: dict[str, Any]) -> str:
    """Фон pass из Pro color или colorPreset."""
    raw = (body.get("color") or "").strip()
    if raw.startswith("#") and len(raw) >= 7:
        return raw[:7].upper()
    preset = (body.get("colorPreset") or "green").strip().casefold()
    return _PRESET_BG.get(preset, "#00A8A8")


def apply_walletwallet_pass_colors(
    body: dict[str, Any],
    *,
    card_color: str = "",
    allow_pro_color: bool = True,
) -> None:
    """Тема pass по доке WalletWallet: только `color` (Pro) и `colorPreset`.

    Дефолт API — `colorPreset: dark` (чёрный фон), если оба поля пусты.
    PassKit-поля backgroundColor/foregroundColor/labelColor в их API не описаны.
    """
    body.pop("backgroundColor", None)
    body.pop("foregroundColor", None)
    body.pop("labelColor", None)
    if not allow_pro_color:
        body.pop("color", None)
    hex_src = (body.get("color") or card_color or "").strip()
    if allow_pro_color and hex_src.startswith("#") and len(hex_src) >= 7:
        body["color"] = hex_src[:7].upper()
        hex_src = body["color"]
    preset = walletwallet_preset_for_hex(hex_src)
    if preset:
        body["colorPreset"] = preset
    elif body.get("color"):
        # Свой hex важнее дефолтного green — иначе pass снова бирюзовый.
        body.pop("colorPreset", None)
    elif not body.get("colorPreset"):
        body["colorPreset"] = "green"


def apply_walletwallet_api_minimum(body: dict[str, Any]) -> None:
    """Минимум для API без «Карта» на баннере и в шапке."""
    body.pop("title", None)
    body["logoText"] = WALLET_API_LOGO_TEXT
