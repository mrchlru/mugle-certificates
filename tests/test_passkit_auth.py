"""PassKit Authorization: ApplePass <token>."""

from __future__ import annotations

from bonus.routes_passkit import _parse_apple_pass_auth


def test_parse_apple_pass_auth() -> None:
    assert _parse_apple_pass_auth("ApplePass secret-token") == "secret-token"
    assert _parse_apple_pass_auth("Bearer x") == ""
    assert _parse_apple_pass_auth("") == ""
