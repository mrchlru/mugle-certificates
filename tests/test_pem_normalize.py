"""Нормализация PEM из env Timeweb."""

from bonus.apple_wallet import _normalize_pem


def test_normalize_pem_escapes_and_quotes() -> None:
    raw = '"-----BEGIN CERTIFICATE-----\\nABC\\n-----END CERTIFICATE-----"'
    out = _normalize_pem(raw)
    assert out.startswith("-----BEGIN CERTIFICATE-----")
    assert "\nABC\n" in out
    assert "\\n" not in out
