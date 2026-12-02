"""Оборотная сторона pass (AddPass / WalletWallet / local Apple)."""

from __future__ import annotations

from html import escape

from bonus.config import Settings, get_settings
from bonus.models import Certificate
from bonus.values import format_short_code

_CARD_URL_MAX = 400
_DEBIT_CODE_MAX = 40
_TEAM_URL_MAX = 200
_TEAM_BRAND_MAX = 80
_DEFAULT_TEAM_BRAND = "Когниум — Бюро Технологических Решений"
_DATE_MAX = 32


def build_wallet_back_fields(
    certificate: Certificate,
    *,
    base_url: str = "",
    settings: Settings | None = None,
) -> list[dict[str, str]]:
    """Поля оборота: срок, ссылка на карту, код списания, сайт команды."""
    cfg = settings or get_settings()
    fields: list[dict[str, str]] = []
    if certificate.expires_on is not None:
        fields.append(
            {
                "label": "Действует до",
                "value": certificate.expires_on.strftime("%d.%m.%Y")[:_DATE_MAX],
            }
        )
    card_url = _card_page_url(certificate, base_url=base_url, settings=cfg)
    if card_url:
        fields.append({"label": "Карта онлайн", "value": card_url[:_CARD_URL_MAX]})
    debit_code = format_short_code(certificate.short_code or "") or _fallback_debit_code(
        certificate
    )
    if debit_code:
        fields.append({"label": "Номер карты", "value": debit_code[:_DEBIT_CODE_MAX]})
    team_field = _team_credit_field(cfg)
    if team_field:
        fields.append(team_field)
    return fields[:30]


def apple_back_fields_with_keys(
    certificate: Certificate,
    *,
    base_url: str = "",
    settings: Settings | None = None,
) -> list[dict[str, str]]:
    """Те же поля оборота с key для локального pass.json."""
    keyed: list[dict[str, str]] = []
    for index, item in enumerate(
        build_wallet_back_fields(certificate, base_url=base_url, settings=settings)
    ):
        field: dict[str, str] = {
            "key": f"back{index}",
            "label": item["label"],
            "value": item["value"],
        }
        attributed = (item.get("attributedValue") or "").strip()
        if attributed:
            field["attributedValue"] = attributed
        keyed.append(field)
    return keyed


def _team_credit_field(settings: Settings) -> dict[str, str] | None:
    """«Разработано» + бренд со ссылкой (Apple attributedValue), без сырого URL."""
    team_url = _team_site_url(settings)
    if not team_url:
        return None
    brand = _team_brand_name(settings)
    safe_url = escape(team_url[:_TEAM_URL_MAX], quote=True)
    safe_brand = escape(brand)
    return {
        "label": "Разработано",
        "value": brand,
        "attributedValue": f'<a href="{safe_url}">{safe_brand}</a>',
    }


def _team_brand_name(settings: Settings) -> str:
    """Имя разработчика на обороте (не organizationName ресторана)."""
    explicit = (getattr(settings, "wallet_team_name", "") or "").strip()
    if explicit and explicit.lower() not in {"kognium", "cognium"}:
        return explicit[:_TEAM_BRAND_MAX]
    return _DEFAULT_TEAM_BRAND[:_TEAM_BRAND_MAX]


def _card_page_url(
    certificate: Certificate,
    *,
    base_url: str,
    settings: Settings,
) -> str:
    """Полная HTTPS-ссылка на публичную карту человека."""
    token = (certificate.token or "").strip()
    if not token:
        return ""
    root = _public_root(base_url, settings)
    if not root:
        return ""
    full = f"{root}/c/{token}"
    if len(full) <= _CARD_URL_MAX:
        return full
    # Если не помещается — оставляем узнаваемый хвост с токеном.
    short = f"/c/{token}"
    if len(short) <= _CARD_URL_MAX:
        return short
    return full[:_CARD_URL_MAX]


def _team_site_url(settings: Settings) -> str:
    """Сайт команды из WALLET_TEAM_URL; пусто — поле не показываем."""
    raw = (getattr(settings, "wallet_team_url", "") or "").strip()
    if not raw:
        return ""
    if raw.startswith(("http://", "https://")):
        if raw.startswith("http://"):
            return "https://" + raw[len("http://") :]
        return raw
    return f"https://{raw.lstrip('/')}"


def _public_root(base_url: str, settings: Settings) -> str:
    root = (base_url or settings.app_public_url or "").strip().rstrip("/")
    if root.startswith("http://"):
        return "https://" + root[len("http://") :]
    return root


def _fallback_debit_code(certificate: Certificate) -> str:
    short = (certificate.short_code or "").replace("-", "").replace(" ", "").strip()
    if short:
        return short
    return ""
