"""APNs push для обновления Apple Wallet pass."""

from __future__ import annotations

import logging
import tempfile
from pathlib import Path

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from bonus.apple_wallet import _load_signer
from bonus.config import Settings, get_settings
from bonus.models import WalletDeviceRegistration

logger = logging.getLogger("bonus.apns_pass")

_APNS_PROD = "https://api.push.apple.com"
_APNS_SANDBOX = "https://api.sandbox.push.apple.com"


def push_pass_update(
    db: Session,
    *,
    serial: str,
    settings: Settings | None = None,
) -> int:
    """Шлёт пустой APNs push всем устройствам с этим serial. Возвращает число попыток."""
    cfg = settings or get_settings()
    pass_type = (cfg.apple_pass_type_id or "").strip()
    if not pass_type or not serial:
        return 0
    rows = list(
        db.scalars(
            select(WalletDeviceRegistration).where(
                WalletDeviceRegistration.serial == serial,
                WalletDeviceRegistration.pass_type_id == pass_type,
            )
        ).all()
    )
    if not rows:
        return 0
    sent = 0
    for row in rows:
        token = (row.push_token or "").strip()
        if not token:
            continue
        ok = _send_empty_push(token, pass_type=pass_type, settings=cfg)
        sent += 1
        if not ok:
            logger.warning(
                "APNs push failed serial=%s device=%s",
                serial,
                (row.device_library_id or "")[:12],
            )
    return sent


def _send_empty_push(device_token: str, *, pass_type: str, settings: Settings) -> bool:
    """HTTP/2 APNs с клиентским сертификатом Pass Type ID."""
    try:
        from cryptography.hazmat.primitives import serialization
    except ImportError:
        logger.warning("APNs: нет cryptography")
        return False
    try:
        cert, key = _load_signer(settings)
    except Exception:
        logger.exception("APNs: не удалось загрузить Pass Type сертификат")
        return False
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    key_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    headers = {
        "apns-topic": pass_type,
        "apns-push-type": "background",
        "apns-priority": "5",
    }
    with tempfile.TemporaryDirectory() as tmp:
        key_path = Path(tmp) / "key.pem"
        bundle = Path(tmp) / "bundle.pem"
        key_path.write_bytes(key_pem)
        bundle.write_bytes(cert_pem + key_pem)
        response = None
        for host in (_APNS_PROD, _APNS_SANDBOX):
            try:
                with httpx.Client(
                    http2=True,
                    verify=True,
                    cert=(str(bundle), str(key_path)),
                    timeout=15.0,
                ) as client:
                    response = client.post(
                        f"{host}/3/device/{device_token}",
                        content=b"{}",
                        headers=headers,
                    )
                if response.status_code in {200, 201}:
                    return True
            except Exception:
                logger.exception("APNs transport error host=%s", host)
                response = None
    if response is None:
        return False
    logger.warning("APNs HTTP %s body=%s", response.status_code, (response.text or "")[:120])
    return False
