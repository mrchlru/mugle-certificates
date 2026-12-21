"""Карточка сотрудника с QR-кодом."""

import logging
from dataclasses import replace
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import joinedload
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from bonus.apple_wallet import (
    apple_wallet_enabled,
    build_pkpass,
    pkpass_download_url,
    walletpasses_url,
)
from bonus.app_settings import certificate_shows_wallet_buttons
from bonus.security import client_ip
from bonus.wallet_service import (
    serve_cached_or_fresh_pkpass,
    serve_wallet_pass,
    wallet_ui_context,
)
from bonus.db import get_db
from bonus.http import public_base, render, require, templates
from bonus.models import Certificate, CertificateStatus, Role, User
from sqlalchemy import select

logger = logging.getLogger("bonus.wallet_route")
from bonus.partners import partner_cities
from bonus.present import HISTORY_PAGE_SIZE, TxView, load_card, load_history_page
from bonus.services import find_certificate, repair_iiko_part_balance_drift
from bonus.values import today_msk
from bonus.weekdays import WEEKDAY_CHOICES

router = APIRouter()


def _card_page_extras() -> dict:
    """Общий контекст: дни недели и каталог партнёров."""
    return {
        "weekday_choices": WEEKDAY_CHOICES,
        "partner_cities": partner_cities(),
    }


def _wallet_ui(db: Session, certificate: Certificate, base: str) -> dict:
    """Кнопка Apple Wallet (WalletWallet) или legacy local pkpass + Wallet Passes."""
    pilot = wallet_ui_context(db, certificate, base_url=base)
    if pilot.get("apple_wallet_enabled"):
        from bonus.wallet_queue import enqueue_wallet_update

        # Очередь + JS-prefetch на public_card: pass готовится, пока смотрят карту.
        enqueue_wallet_update(db, certificate.id)
        return pilot
    if not certificate_shows_wallet_buttons(db, certificate):
        return _empty_wallet_ui()
    if not apple_wallet_enabled():
        return _empty_wallet_ui()
    pkpass_url = pkpass_download_url(certificate, base)
    return {
        "apple_wallet_enabled": True,
        "apple_wallet_href": f"/c/{certificate.token}/apple-wallet.pkpass",
        "wallet_show_balance_on_pass": False,
        "wallet_hint": "",
        "walletpasses_enabled": bool(pkpass_url),
        "walletpasses_href": walletpasses_url(pkpass_url) if pkpass_url else "",
    }


@router.get("/card")
def card(request: Request, db: Session = Depends(get_db), user: User = Depends(require(Role.employee))):
    """Показывает сертификаты того, кто вошёл."""
    certificates = list(
        db.scalars(
            select(Certificate)
            .where(
                Certificate.holder_id == user.id,
                Certificate.is_deleted.is_(False),
            )
            .order_by(Certificate.id.desc())
        ).all()
    )
    visible = [item for item in certificates if not _temp_locked(db, item)]
    if certificates and not visible:
        return _render_card_lock(request)
    cards = [load_card(db, item, public_base(request), user) for item in visible]
    return render(request, "card.html", cards=cards, **_card_page_extras())


@router.get("/c/{token}/history")
def public_certificate_history(
    token: str,
    request: Request,
    db: Session = Depends(get_db),
    before: str = "",
    limit: int = HISTORY_PAGE_SIZE,
):
    """HTML-порция истории для ленивой подгрузки на карточке."""
    certificate = find_certificate(db, token)
    if certificate is None or _unavailable_reason(certificate) is not None:
        return Response(status_code=404)
    if _temp_locked(db, certificate):
        return Response(status_code=404)
    before_id = _parse_before(before)
    if before_id is None:
        return Response(status_code=400)
    page_limit = _clamp_history_limit(limit)
    # Публичная карта — только просмотр: отмена списаний здесь не показывается.
    page = load_history_page(
        db,
        certificate,
        None,
        limit=page_limit,
        before_id=before_id,
    )
    return _history_fragment_response(
        request,
        items=page.items,
        csrf="",
        has_more=page.has_more,
        next_before=page.next_before,
    )


@router.get("/c/{token}")
def public_certificate(token: str, request: Request, db: Session = Depends(get_db)):
    """Ссылка, которую HR отправляет сотруднику. Пароль не нужен."""
    certificate = find_certificate(db, token)
    if certificate is None:
        return render(request, "missing.html", status_code=404)
    if _temp_locked(db, certificate):
        return _render_card_lock(request)
    if repair_iiko_part_balance_drift(db, certificate):
        db.commit()
        db.refresh(certificate)
    base = public_base(request)
    # Ссылка сотруднику: без кнопок «Отменить», даже если в сессии HR/админ.
    card = load_card(db, certificate, base, None)
    reason = _unavailable_reason(certificate)
    is_unavailable = reason is not None
    if is_unavailable:
        # Штрихкод и номер не отдаём на страницу — иначе скрытие обходится через DevTools.
        card = replace(
            card,
            barcode_value="",
            barcode_svg="",
            public_number="MR-•••••",
            short_code="",
            unwrap_pending=False,
        )
    title, subtitle = _unavailable_copy(reason, card.first_name, certificate)
    wallet = (
        _empty_wallet_ui()
        if is_unavailable
        else _wallet_ui(db, certificate, base)
    )
    return render(
        request,
        "public_card.html",
        card=card,
        card_token=certificate.token,
        card_expired=is_unavailable,
        expired_title=title,
        expired_sub=subtitle,
        expires_on_iso=(
            certificate.expires_on.isoformat()
            if reason == "expired" and certificate.expires_on
            else ""
        ),
        **wallet,
        **_card_page_extras(),
    )


def _unavailable_reason(certificate: Certificate) -> str | None:
    """Почему карта недоступна: deleted / blocked / expired / used, иначе None."""
    if certificate.is_deleted:
        return "deleted"
    if certificate.status == CertificateStatus.blocked:
        return "blocked"
    if certificate.expires_on is not None and certificate.expires_on < today_msk():
        return "expired"
    # Разовые ДР/бартер после списания: тот же экран CardExpired, что при блоке/удалении.
    if bool(getattr(certificate, "single_use", False)) and int(certificate.balance or 0) <= 0:
        return "used"
    return None


def _unavailable_copy(
    reason: str | None,
    first_name: str,
    certificate: Certificate,
) -> tuple[str, str]:
    """Заголовок и подзаголовок экрана CardExpired."""
    who = f"{first_name}, карта" if first_name else "Карта"
    if reason == "deleted":
        return (
            "Карта удалена",
            f"{who} больше не действует, штрихкод скрыт.",
        )
    if reason == "blocked":
        return (
            "Карта деактивирована",
            f"{who} временно недоступна, штрихкод скрыт.",
        )
    if reason == "used":
        return (
            "Карта использована",
            f"{who} уже погашена, штрихкод скрыт.",
        )
    if reason == "expired" and certificate.expires_on is not None:
        day = certificate.expires_on.strftime("%d.%m.%Y")
        return (
            "Срок действия карты закончился",
            f"{who} действовала до {day}. Теперь она неактивна, штрихкод скрыт.",
        )
    return (
        "Срок действия карты закончился",
        f"{who} больше не действует, штрихкод скрыт.",
    )


def _certificate_expired(certificate: Certificate) -> bool:
    """Карта недоступна: удалена, заблокирована, истекла или использована."""
    return _unavailable_reason(certificate) is not None


def _temp_locked(db: Session, certificate: Certificate) -> bool:
    """Карта в активном периоде временной блокировки списаний."""
    from bonus.debit_lock import certificate_debit_locked

    return certificate_debit_locked(db, certificate)


def _render_card_lock(request: Request):
    """Экран без карты: временная блокировка."""
    from bonus.debit_lock import card_lock_page_text, card_lock_page_title

    return render(
        request,
        "card_lock.html",
        lock_title=card_lock_page_title(),
        lock_text=card_lock_page_text(),
    )


def _empty_wallet_ui() -> dict:
    """Скрывает кнопки кошелька на экране истёкшей карты."""
    return {
        "apple_wallet_enabled": False,
        "apple_wallet_href": "",
        "wallet_show_balance_on_pass": False,
        "wallet_hint": "",
        "walletpasses_enabled": False,
        "walletpasses_href": "",
    }


@router.get("/c/{token}/wallet")
def public_wallet_pass(token: str, request: Request, db: Session = Depends(get_db)):
    """Выдаёт .pkpass через WalletWallet или редирект на shareUrl."""
    found = find_certificate(db, token)
    if found is None:
        return Response(status_code=404)
    certificate = db.scalar(
        select(Certificate)
        .where(Certificate.id == found.id)
        .options(joinedload(Certificate.holder), joinedload(Certificate.segment))
    )
    if certificate is None:
        return Response(status_code=404)
    if _temp_locked(db, certificate):
        return Response(status_code=404)
    base = public_base(request)
    try:
        response = serve_wallet_pass(
            db,
            certificate,
            base_url=base,
            client_key=client_ip(request),
        )
    except Exception:
        logger.exception(
            "GET /c/*/wallet unhandled cert=%s",
            certificate.public_number or certificate.id,
        )
        return Response(
            content="Не получилось подготовить карту, попробуйте позже",
            status_code=503,
            media_type="text/plain; charset=utf-8",
        )
    logger.info(
        "GET /c/*/wallet cert=%s status=%s",
        certificate.public_number or certificate.id,
        getattr(response, "status_code", 0),
    )
    return response


@router.get("/c/{token}/wallet.pkpass")
def public_wallet_pkpass_file(token: str, request: Request, db: Session = Depends(get_db)):
    """Прямой .pkpass для Wallet Passes (Android) и запасной скачки."""
    found = find_certificate(db, token)
    if found is None:
        return Response(status_code=404)
    certificate = db.scalar(
        select(Certificate)
        .where(Certificate.id == found.id)
        .options(joinedload(Certificate.holder), joinedload(Certificate.segment))
    )
    if certificate is None:
        return Response(status_code=404)
    if _temp_locked(db, certificate):
        return Response(status_code=404)
    base = public_base(request)
    try:
        return serve_cached_or_fresh_pkpass(db, certificate, base_url=base)
    except Exception:
        logger.exception(
            "GET /c/*/wallet.pkpass unhandled cert=%s",
            certificate.public_number or certificate.id,
        )
        return Response(
            content="Не получилось подготовить карту, попробуйте позже",
            status_code=503,
            media_type="text/plain; charset=utf-8",
        )


def _parse_before(raw: str) -> int | None:
    """Курсор before: целое > 0, иначе None (ответ 400)."""
    text = (raw or "").strip()
    if not text.isdigit():
        return None
    value = int(text)
    if value <= 0:
        return None
    return value


def _clamp_history_limit(raw: int) -> int:
    """Ограничивает limit порции: 1…50, по умолчанию HISTORY_PAGE_SIZE."""
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return HISTORY_PAGE_SIZE
    if value < 1:
        return 1
    if value > 50:
        return 50
    return value


def _history_fragment_response(
    request: Request,
    *,
    items: tuple[TxView, ...],
    csrf: str,
    has_more: bool,
    next_before: int | None,
) -> Response:
    """HTML <li> строк + заголовки X-Has-More / X-Next-Before."""
    response = templates.TemplateResponse(
        request,
        "_history_items.html",
        {
            "request": request,
            "items": items,
            "show_holder": False,
            "next_path": "",
            "csrf": csrf,
        },
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Has-More"] = "1" if has_more else "0"
    if next_before is not None:
        response.headers["X-Next-Before"] = str(next_before)
    return response


@router.post("/c/{token}/gift-opened")
def mark_gift_opened(token: str, db: Session = Depends(get_db)):
    """Снимает флаг распаковки на карте (один раз) и пишет время открытия."""
    certificate = find_certificate(db, token)
    if certificate is None:
        return JSONResponse({"ok": False}, status_code=404)
    if _temp_locked(db, certificate):
        return JSONResponse({"ok": False}, status_code=404)
    changed = False
    if getattr(certificate, "unwrap_pending", False):
        certificate.unwrap_pending = False
        changed = True
    if certificate.gift_opened_at is None:
        certificate.gift_opened_at = datetime.now(timezone.utc)
        changed = True
    if changed:
        db.commit()
    return JSONResponse({"ok": True, "unwrap_pending": False})


@router.get("/c/{token}/apple-wallet.pkpass")
def apple_wallet_pkpass(token: str, request: Request, db: Session = Depends(get_db)):
    """Скачивание .pkpass для Apple Wallet и WalletPasses (Android)."""
    certificate = find_certificate(db, token)
    if certificate is None:
        return render(request, "missing.html", status_code=404)
    if _temp_locked(db, certificate) or _certificate_expired(certificate):
        return RedirectResponse(f"/c/{certificate.token}", status_code=302)
    if not certificate_shows_wallet_buttons(db, certificate) or not apple_wallet_enabled():
        return render(request, "missing.html", status_code=404)
    base = public_base(request)
    payload = build_pkpass(certificate, certificate.holder, base_url=base)
    if not payload:
        return render(
            request,
            "public_card.html",
            card=load_card(db, certificate, base, None),
            card_token=certificate.token,
            status_code=503,
            **_wallet_ui(db, certificate, base),
            **_card_page_extras(),
        )
    filename = f"{certificate.public_number or certificate.id}.pkpass"
    return Response(
        content=payload,
        media_type="application/vnd.apple.pkpass",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
