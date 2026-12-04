"""PassKit Authorization: ApplePass / AndroidPass <token>."""

from __future__ import annotations

from bonus.models import WalletDevicePlatform
from bonus.routes_passkit import _parse_apple_pass_auth, _parse_pass_auth


def test_parse_apple_pass_auth() -> None:
    assert _parse_apple_pass_auth("ApplePass secret-token") == "secret-token"
    assert _parse_apple_pass_auth("AndroidPass secret-token") == ""
    assert _parse_apple_pass_auth("Bearer x") == ""
    assert _parse_apple_pass_auth("") == ""


def test_parse_pass_auth_apple_and_android() -> None:
    apple = _parse_pass_auth("ApplePass secret-token")
    assert apple is not None
    assert apple.token == "secret-token"
    assert apple.platform is WalletDevicePlatform.apple

    android = _parse_pass_auth("AndroidPass android-token")
    assert android is not None
    assert android.token == "android-token"
    assert android.platform is WalletDevicePlatform.android

    assert _parse_pass_auth("Bearer x") is None
    assert _parse_pass_auth("AndroidPass ") is None
