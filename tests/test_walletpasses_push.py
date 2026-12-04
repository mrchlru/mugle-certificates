"""Push в Wallet Passes API с опциональным ключом."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from bonus.apns_pass import push_pass_update
from bonus.models import WalletDevicePlatform
from bonus.walletpasses_push import push_android_tokens


def test_push_android_tokens_posts_batch_with_api_key() -> None:
    response = MagicMock()
    response.status_code = 200
    response.text = "ok"
    client = MagicMock()
    client.__enter__.return_value = client
    client.__exit__.return_value = False
    client.post.return_value = response
    settings = SimpleNamespace(walletpasses_api_key="wp-test-key")

    with (
        patch("bonus.walletpasses_push.httpx.Client", return_value=client),
        patch("bonus.walletpasses_push.get_settings", return_value=settings),
    ):
        sent = push_android_tokens(
            pass_type="pass.com.mugle.bonus",
            push_tokens=["tok-a", "tok-a", " tok-b ", ""],
        )

    assert sent == 2
    client.post.assert_called_once()
    args, kwargs = client.post.call_args
    assert args[0] == "https://walletpasses.appspot.com/api/v1/push"
    assert kwargs["json"] == {
        "passTypeIdentifier": "pass.com.mugle.bonus",
        "pushTokens": ["tok-a", "tok-b"],
    }
    assert kwargs["headers"] == {"Authorization": "wp-test-key"}


def test_push_android_tokens_caps_retry_after() -> None:
    limited = MagicMock()
    limited.status_code = 429
    limited.headers = {"Retry-After": "7404"}
    limited.text = "slow"
    ok = MagicMock()
    ok.status_code = 200
    ok.text = "ok"
    client = MagicMock()
    client.__enter__.return_value = client
    client.__exit__.return_value = False
    client.post.side_effect = [limited, ok]
    settings = SimpleNamespace(walletpasses_api_key="")

    with (
        patch("bonus.walletpasses_push.httpx.Client", return_value=client),
        patch("bonus.walletpasses_push.get_settings", return_value=settings),
        patch("bonus.walletpasses_push.time.sleep") as sleep_mock,
    ):
        sent = push_android_tokens(pass_type="pass.com.x", push_tokens=["t1"])

    assert sent == 1
    assert client.post.call_count == 2
    sleep_mock.assert_called_once_with(5.0)


def test_push_pass_update_sends_android_batch_only() -> None:
    rows = [
        SimpleNamespace(
            serial="MR-1",
            push_token="android-1",
            device_library_id="d1",
            platform=WalletDevicePlatform.android,
        ),
        SimpleNamespace(
            serial="MR-1",
            push_token="android-2",
            device_library_id="d2",
            platform=WalletDevicePlatform.android,
        ),
    ]
    db = MagicMock()
    db.scalars.return_value.all.return_value = rows
    settings = SimpleNamespace(apple_pass_type_id="pass.com.mugle.bonus")

    with (
        patch("bonus.apns_pass.push_android_tokens", return_value=2) as android_mock,
        patch("bonus.apns_pass._send_empty_push") as apple_mock,
    ):
        sent = push_pass_update(db, serial="MR-1", settings=settings)

    assert sent == 2
    android_mock.assert_called_once_with(
        pass_type="pass.com.mugle.bonus",
        push_tokens=["android-1", "android-2"],
    )
    apple_mock.assert_not_called()
