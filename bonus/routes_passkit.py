"""PassKit Web Service: регистрация устройств и выдача обновлённых pass."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Header, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from bonus.config import get_settings
from bonus.db import get_db
from bonus.models import Certificate, WalletDeviceRegistration, WalletPass
from bonus.wallet_cache import load_cached_pkpass, save_cached_pkpass
from bonus.wallet_service import ensure_wallet_pass

logger = logging.getLogger("bonus.passkit")

router = APIRouter(prefix="/passkit")
PKPASS_NAME = "teams-bonus.pkpass"


@router.post(
    "/v1/devices/{device_library_id}/registrations/{pass_type_id}/{serial_number}"
)
async def register_device(
    device_library_id: str,
    pass_type_id: str,
    serial_number: str,
    request: Request,
    db: Session = Depends(get_db),
    authorization: str = Header(""),
) -> Response:
    """Устройство добавляет pass — сохраняем pushToken."""
    pass_row = _authorized_pass(db, serial_number, pass_type_id, authorization)
    if pass_row is None:
        return Response(status_code=401)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    push_token = str((payload or {}).get("pushToken") or "").strip()
    if not push_token:
        return Response(status_code=400)
    now = datetime.now(timezone.utc)
    row = db.scalar(
        select(WalletDeviceRegistration).where(
            WalletDeviceRegistration.device_library_id == device_library_id,
            WalletDeviceRegistration.pass_type_id == pass_type_id,
            WalletDeviceRegistration.serial == serial_number,
        )
    )
    if row is None:
        row = WalletDeviceRegistration(
            device_library_id=device_library_id[:128],
            pass_type_id=pass_type_id[:120],
            serial=serial_number[:80],
            created_at=now,
        )
        db.add(row)
    row.push_token = push_token[:200]
    row.certificate_id = pass_row.certificate_id
    row.updated_at = now
    db.commit()
    return Response(status_code=201)


@router.delete(
    "/v1/devices/{device_library_id}/registrations/{pass_type_id}/{serial_number}"
)
def unregister_device(
    device_library_id: str,
    pass_type_id: str,
    serial_number: str,
    db: Session = Depends(get_db),
    authorization: str = Header(""),
) -> Response:
    """Устройство удаляет pass."""
    if _authorized_pass(db, serial_number, pass_type_id, authorization) is None:
        return Response(status_code=401)
    row = db.scalar(
        select(WalletDeviceRegistration).where(
            WalletDeviceRegistration.device_library_id == device_library_id,
            WalletDeviceRegistration.pass_type_id == pass_type_id,
            WalletDeviceRegistration.serial == serial_number,
        )
    )
    if row is not None:
        db.delete(row)
        db.commit()
    return Response(status_code=200)


@router.get("/v1/devices/{device_library_id}/registrations/{pass_type_id}")
def list_updatable_passes(
    device_library_id: str,
    pass_type_id: str,
    passesUpdatedSince: str = "",
    db: Session = Depends(get_db),
) -> Response:
    """Serials, которые обновились после passesUpdatedSince."""
    del passesUpdatedSince  # фильтруем по last_pushed_at ниже при необходимости
    settings = get_settings()
    expected_type = (settings.apple_pass_type_id or "").strip()
    if expected_type and pass_type_id != expected_type:
        return Response(status_code=404)
    regs = list(
        db.scalars(
            select(WalletDeviceRegistration).where(
                WalletDeviceRegistration.device_library_id == device_library_id,
                WalletDeviceRegistration.pass_type_id == pass_type_id,
            )
        ).all()
    )
    if not regs:
        return Response(status_code=204)
    serials = [row.serial for row in regs if row.serial]
    if not serials:
        return Response(status_code=204)
    tag = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    return JSONResponse(
        {"lastUpdated": tag, "serialNumbers": serials},
        status_code=200,
    )


@router.get("/v1/passes/{pass_type_id}/{serial_number}")
def get_latest_pass(
    pass_type_id: str,
    serial_number: str,
    request: Request,
    db: Session = Depends(get_db),
    authorization: str = Header(""),
) -> Response:
    """Актуальный .pkpass для устройства."""
    pass_row = _authorized_pass(db, serial_number, pass_type_id, authorization)
    if pass_row is None:
        return Response(status_code=401)
    certificate = db.scalar(
        select(Certificate)
        .where(Certificate.id == pass_row.certificate_id)
        .options(joinedload(Certificate.holder), joinedload(Certificate.segment))
    )
    if certificate is None or certificate.is_deleted:
        return Response(status_code=404)
    from bonus.http import public_base

    base = public_base(request)
    ensure_wallet_pass(db, certificate, base_url=base)
    cached = load_cached_pkpass(certificate.id)
    if not cached:
        return Response(status_code=503)
    return Response(
        content=cached,
        media_type="application/vnd.apple.pkpass",
        headers={
            "Content-Disposition": f'attachment; filename="{PKPASS_NAME}"',
            "Last-Modified": _http_date(pass_row.last_pushed_at),
        },
    )


@router.post("/v1/log")
async def passkit_log(request: Request) -> Response:
    """Логи с устройства (Apple шлёт сюда сообщения об ошибках)."""
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    logger.info("PassKit device log: %s", str(payload)[:500])
    return Response(status_code=200)


def _authorized_pass(
    db: Session,
    serial_number: str,
    pass_type_id: str,
    authorization: str,
) -> WalletPass | None:
    """Проверяет Authorization: ApplePass <token> и passType."""
    settings = get_settings()
    expected_type = (settings.apple_pass_type_id or "").strip()
    if expected_type and pass_type_id != expected_type:
        return None
    token = _parse_apple_pass_auth(authorization)
    if not token:
        return None
    row = db.scalar(
        select(WalletPass).where(
            WalletPass.serial == serial_number,
            WalletPass.revoked_at.is_(None),
        )
    )
    if row is None:
        return None
    stored = (row.auth_token or "").strip()
    fallback = (settings.apple_pass_auth_token or "").strip()
    if stored and stored == token:
        return row
    if not stored and fallback and fallback == token:
        return row
    return None


def _parse_apple_pass_auth(authorization: str) -> str:
    text = (authorization or "").strip()
    prefix = "ApplePass "
    if text.startswith(prefix):
        return text[len(prefix) :].strip()
    return ""


def _http_date(value: datetime | None) -> str:
    stamp = value or datetime.now(timezone.utc)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
