"""Capability flags коммерческих сертификатов. По умолчанию все выключены."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.orm import Session

from bonus.app_settings import get_app_settings
from bonus.models import AppSettings

_FLAG_ATTRS: tuple[str, ...] = (
    "commercial_pos_sale_enabled",
    "commercial_redemption_enabled",
    "commercial_partial_redemption_enabled",
    "commercial_online_sale_enabled",
    "commercial_refund_enabled",
)


@dataclass(frozen=True)
class CommercialCapabilities:
    """Снимок флагов и стратегий интеграции для организации."""

    pos_sale: bool
    redemption: bool
    partial_redemption: bool
    online_sale: bool
    refund: bool
    fiscal_link_strategy: str
    posting_strategy: str


def get_commercial_capabilities(db: Session) -> CommercialCapabilities:
    """Читает флаги; отсутствующие колонки считаются выключенными."""
    row = get_app_settings(db)
    return CommercialCapabilities(
        pos_sale=bool(getattr(row, "commercial_pos_sale_enabled", False)),
        redemption=bool(getattr(row, "commercial_redemption_enabled", False)),
        partial_redemption=bool(getattr(row, "commercial_partial_redemption_enabled", False)),
        online_sale=bool(getattr(row, "commercial_online_sale_enabled", False)),
        refund=bool(getattr(row, "commercial_refund_enabled", False)),
        fiscal_link_strategy=str(
            getattr(row, "commercial_fiscal_link_strategy", "unset") or "unset"
        ),
        posting_strategy=str(getattr(row, "commercial_posting_strategy", "unset") or "unset"),
    )


def require_capability(db: Session, name: str) -> None:
    """Бросает ошибку, если capability выключена (до прохождения PoC)."""
    from bonus.services import BonusError

    caps = get_commercial_capabilities(db)
    mapping = {
        "pos_sale": caps.pos_sale,
        "redemption": caps.redemption,
        "partial_redemption": caps.partial_redemption,
        "online_sale": caps.online_sale,
        "refund": caps.refund,
    }
    if name not in mapping:
        raise BonusError(f"Неизвестный capability: {name}")
    if not mapping[name]:
        raise BonusError(
            f"Коммерческая функция «{name}» выключена (нужен PoC / LIVE_NOT_VERIFIED)"
        )


def set_commercial_capabilities(
    db: Session,
    *,
    pos_sale: bool | None = None,
    redemption: bool | None = None,
    partial_redemption: bool | None = None,
    online_sale: bool | None = None,
    refund: bool | None = None,
    fiscal_link_strategy: str | None = None,
    posting_strategy: str | None = None,
) -> AppSettings:
    """Обновляет флаги. Включать продажу/списание только после PoC."""
    row = get_app_settings(db)
    if pos_sale is not None:
        row.commercial_pos_sale_enabled = bool(pos_sale)
    if redemption is not None:
        row.commercial_redemption_enabled = bool(redemption)
    if partial_redemption is not None:
        row.commercial_partial_redemption_enabled = bool(partial_redemption)
    if online_sale is not None:
        row.commercial_online_sale_enabled = bool(online_sale)
    if refund is not None:
        row.commercial_refund_enabled = bool(refund)
    if fiscal_link_strategy is not None:
        row.commercial_fiscal_link_strategy = fiscal_link_strategy.strip()[:64] or "unset"
    if posting_strategy is not None:
        row.commercial_posting_strategy = posting_strategy.strip()[:64] or "unset"
    db.commit()
    db.refresh(row)
    return row
