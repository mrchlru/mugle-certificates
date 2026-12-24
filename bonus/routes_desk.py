"""Касса управляющего: найти сертификат и списать бонусы."""

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from bonus.audit import write_audit
from bonus.db import get_db
from bonus.http import form_money, guard_csrf, public_base, render, require
from bonus.models import AuditAction, User
from bonus.present import load_card, recent_debits
from bonus.roles import DESK_ROLES
from bonus.security import flash, safe_next
from bonus.services import (
    BonusError,
    certificate_day_block_message,
    debit_certificate,
    find_certificate,
    undo_debit,
)
from bonus.values import format_money

router = APIRouter()


@router.get("/desk")
def desk(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(*DESK_ROLES)),
    code: str = "",
):
    """Поле и камера. Код из QR открывает экран списания."""
    if code.strip():
        certificate = find_certificate(db, code)
        if certificate is None:
            flash(request, "Сертификат не найден. Проверьте код.", "bad")
            return RedirectResponse("/desk", status_code=303)
        from bonus.debit_lock import certificate_debit_locked, debit_lock_error_message

        if certificate_debit_locked(db, certificate):
            flash(request, debit_lock_error_message(), "bad")
            return RedirectResponse("/desk", status_code=303)
        return RedirectResponse(f"/m/{certificate.token}", status_code=303)
    return render(request, "desk.html", recent=recent_debits(db, user))


@router.get("/m/{token}")
def debit_form(
    token: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(*DESK_ROLES)),
    done: int = 0,
):
    """Экран списания после сканирования."""
    certificate = find_certificate(db, token)
    if certificate is None:
        flash(request, "Сертификат не найден", "bad")
        return RedirectResponse("/desk", status_code=303)
    from bonus.debit_lock import card_lock_page_title, certificate_debit_locked

    if certificate_debit_locked(db, certificate):
        return render(
            request,
            "card_lock.html",
            lock_title=card_lock_page_title(),
        )
    card = load_card(db, certificate, public_base(request), user)
    return render(
        request,
        "debit.html",
        card=card,
        token=certificate.token,
        done_id=done,
        day_block=certificate_day_block_message(db, certificate),
    )


@router.post("/m/{token}")
def debit_submit(
    token: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(*DESK_ROLES)),
    amount: str = Form(""),
    comment: str = Form(""),
    csrf_token: str = Form(""),
):
    """Списывает введённую сумму."""
    certificate = find_certificate(db, token)
    if certificate is None:
        flash(request, "Сертификат не найден", "bad")
        return RedirectResponse("/desk", status_code=303)
    try:
        guard_csrf(request, csrf_token)
        tx = debit_certificate(db, certificate, user, form_money(amount), comment)
    except BonusError as exc:
        card = load_card(db, certificate, public_base(request), user)
        return render(
            request,
            "debit.html",
            status_code=400,
            card=card,
            token=certificate.token,
            done_id=0,
            error=exc.message,
            amount=amount,
            comment=comment,
            day_block=certificate_day_block_message(db, certificate),
        )
    return RedirectResponse(f"/m/{certificate.token}?done={tx.id}", status_code=303)


@router.post("/tx/{tx_id}/undo")
def undo(
    tx_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(*DESK_ROLES)),
    csrf_token: str = Form(""),
    next: str = Form("/desk"),
):
    """Возвращает бонусы по ошибочному списанию."""
    target = safe_next(next, "/desk")
    try:
        guard_csrf(request, csrf_token)
        reversal = undo_debit(db, tx_id, user, "Отмена списания")
        write_audit(
            db,
            actor=user,
            action=AuditAction.debit_undo,
            summary=f"Отмена списания #{tx_id}",
            target_type="transaction",
            target_id=tx_id,
            detail=format_money(abs(reversal.amount)),
        )
    except BonusError as exc:
        flash(request, exc.message, "bad")
        return RedirectResponse(target, status_code=303)
    flash(request, "Списание отменено, бонусы вернулись на сертификат")
    return RedirectResponse(target, status_code=303)
