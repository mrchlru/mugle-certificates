"""Выбор активного генератора Apple Wallet pass."""

from __future__ import annotations

import enum

from sqlalchemy.orm import Session

from bonus.config import Settings, get_settings


class WalletSource(str, enum.Enum):
    """Источники выпуска pass."""

    walletwallet = "walletwallet"
    addpass = "addpass"
    local = "local"


def normalize_wallet_source(raw: str | None) -> WalletSource | None:
    """Разбирает имя источника; неизвестное → None."""
    text = (raw or "").strip().casefold()
    if not text:
        return None
    try:
        return WalletSource(text)
    except ValueError:
        return None


def walletwallet_key_ready(settings: Settings | None = None) -> bool:
    """Задан ли ключ WalletWallet."""
    from bonus.wallet_provider import _normalize_api_key

    cfg = settings or get_settings()
    return bool(_normalize_api_key(cfg.walletwallet_api_key))


def addpass_key_ready(settings: Settings | None = None) -> bool:
    """Задан ли ключ AddPass (без живых запросов при пустом ключе)."""
    from bonus.addpass_provider import addpass_ready

    return addpass_ready(settings)


def local_wallet_ready(settings: Settings | None = None) -> bool:
    """Локальная подпись Apple настроена."""
    from bonus.apple_wallet import apple_wallet_enabled

    return apple_wallet_enabled(settings)


def source_key_ready(source: WalletSource, settings: Settings | None = None) -> bool:
    """Готов ли ключ/сертификат для источника."""
    if source is WalletSource.walletwallet:
        return walletwallet_key_ready(settings)
    if source is WalletSource.addpass:
        return addpass_key_ready(settings)
    if source is WalletSource.local:
        return local_wallet_ready(settings)
    return False


def enabled_sources(db: Session) -> list[WalletSource]:
    """Источники, включённые админом (без проверки ключей)."""
    from bonus.app_settings import get_app_settings

    row = get_app_settings(db)
    out: list[WalletSource] = []
    if bool(getattr(row, "local_wallet_enabled", False)):
        out.append(WalletSource.local)
    if bool(row.wallet_enabled):
        out.append(WalletSource.walletwallet)
    if bool(getattr(row, "addpass_enabled", False)):
        out.append(WalletSource.addpass)
    return out


def preferred_source(db: Session) -> WalletSource | None:
    """Предпочтительный источник из настроек."""
    from bonus.app_settings import get_app_settings

    row = get_app_settings(db)
    preferred = normalize_wallet_source(getattr(row, "wallet_source", None))
    if preferred in {WalletSource.walletwallet, WalletSource.addpass, WalletSource.local}:
        return preferred
    return None


def resolve_active_wallet_source(
    db: Session | None = None,
    settings: Settings | None = None,
) -> WalletSource | None:
    """Активный источник: включён админом и готов по ключу.

    Если предпочтение недоступно — первый готовый из включённых.
    Без сессии БД смотрит только на env (`WALLET_PROVIDER` + ключи).
    """
    cfg = settings or get_settings()
    if db is None:
        return _resolve_from_env(cfg)
    enabled = enabled_sources(db)
    ready = [source for source in enabled if source_key_ready(source, cfg)]
    if not ready:
        return None
    preferred = preferred_source(db)
    if preferred is not None and preferred in ready:
        return preferred
    return ready[0]


def any_wallet_source_enabled(db: Session) -> bool:
    """Админ включил хотя бы один генератор."""
    return bool(enabled_sources(db))


def any_wallet_source_ready(db: Session, settings: Settings | None = None) -> bool:
    """Есть включённый генератор с ключом — иначе кнопок Wallet нет."""
    return resolve_active_wallet_source(db, settings) is not None


def _resolve_from_env(settings: Settings) -> WalletSource | None:
    mode = normalize_wallet_source(settings.wallet_provider) or WalletSource.walletwallet
    if mode is WalletSource.local and local_wallet_ready(settings):
        return WalletSource.local
    if mode is WalletSource.addpass and addpass_key_ready(settings):
        return WalletSource.addpass
    if mode is WalletSource.walletwallet and walletwallet_key_ready(settings):
        return WalletSource.walletwallet
    if addpass_key_ready(settings):
        return WalletSource.addpass
    if walletwallet_key_ready(settings):
        return WalletSource.walletwallet
    if local_wallet_ready(settings):
        return WalletSource.local
    return None
