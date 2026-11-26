"""Локальный кэш .pkpass для мгновенной выдачи и Wallet Passes."""

from __future__ import annotations

from pathlib import Path

from bonus.config import get_settings


def pkpass_cache_path(certificate_id: int) -> Path:
    """Путь к файлу .pkpass карты в data/wallet_pkpass."""
    root = get_settings().data_path() / "wallet_pkpass"
    root.mkdir(parents=True, exist_ok=True)
    return root / f"{int(certificate_id)}.pkpass"


def save_cached_pkpass(certificate_id: int, payload: bytes) -> None:
    """Сохраняет байты pass на диск."""
    if not payload:
        return
    pkpass_cache_path(certificate_id).write_bytes(payload)


def load_cached_pkpass(certificate_id: int) -> bytes | None:
    """Читает кэш .pkpass или None."""
    path = pkpass_cache_path(certificate_id)
    if not path.is_file():
        return None
    data = path.read_bytes()
    return data or None


def delete_cached_pkpass(certificate_id: int) -> None:
    """Удаляет кэш после revoke."""
    path = pkpass_cache_path(certificate_id)
    if path.is_file():
        path.unlink(missing_ok=True)
