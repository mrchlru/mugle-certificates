"""HR UI: коммерческие шаблоны и справочник ресторан→ООО."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from bonus.catalog import list_templates
from bonus.commercial_catalog import (
    list_commercial_templates,
    list_sales_points,
    save_commercial_template,
    set_commercial_template_active,
    upsert_sales_point,
)
from bonus.db import get_db
from bonus.http import guard_csrf, render, require
from bonus.models import Role, User
from bonus.security import flash
from bonus.services import BonusError

router = APIRouter()


@router.get("/hr/commercial-templates")
def commercial_templates_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    edit: int = 0,
):
    """Список и форма коммерческих шаблонов."""
    points = list_sales_points(db)
    templates = list_commercial_templates(db, active_only=False)
    edit_row = next((item for item in templates if item.id == edit), None)
    return render(
        request,
        "hr_commercial_templates.html",
        section="commercial_templates",
        templates=templates,
        sales_points=points,
        card_templates=list_templates(db, active_only=True),
        edit_row=edit_row,
    )


@router.post("/hr/commercial-templates/save")
async def commercial_templates_save(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    template_id: int = Form(0),
    name: str = Form(""),
    is_active: str = Form("0"),
    card_template_id: int = Form(0),
    default_nominal_rub: str = Form("0"),
    min_nominal_rub: str = Form("1"),
    max_nominal_rub: str = Form("100000"),
    service_product_name: str = Form(""),
    csrf_token: str = Form(""),
):
    """Создаёт или обновляет коммерческий шаблон."""
    try:
        guard_csrf(request, csrf_token)
        form = await request.form()
        restaurants = [str(value) for value in form.getlist("restaurants")]
        save_commercial_template(
            db,
            template_id=template_id or None,
            name=name,
            is_active=is_active == "1",
            card_template_id=card_template_id or None,
            default_nominal_minor=_rub_to_minor(default_nominal_rub),
            min_nominal_minor=_rub_to_minor(min_nominal_rub),
            max_nominal_minor=_rub_to_minor(max_nominal_rub),
            service_product_name=service_product_name,
            allowed_restaurants=restaurants,
        )
    except BonusError as exc:
        flash(request, exc.message, "bad")
        return RedirectResponse("/hr/commercial-templates", status_code=303)
    flash(request, "Коммерческий шаблон сохранён")
    return RedirectResponse("/hr/commercial-templates", status_code=303)


@router.post("/hr/commercial-templates/{template_id}/active")
def commercial_templates_active(
    template_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    active: str = Form("1"),
    csrf_token: str = Form(""),
):
    """Включает или выключает шаблон."""
    try:
        guard_csrf(request, csrf_token)
        set_commercial_template_active(db, template_id, active == "1")
    except BonusError as exc:
        flash(request, exc.message, "bad")
    else:
        flash(request, "Шаблон обновлён")
    return RedirectResponse("/hr/commercial-templates", status_code=303)


@router.post("/hr/commercial-points/save")
def commercial_points_save(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    name: str = Form(""),
    company: str = Form(""),
    csrf_token: str = Form(""),
):
    """Сохраняет ООО для ресторана (точка продаж)."""
    try:
        guard_csrf(request, csrf_token)
        upsert_sales_point(db, name=name, company=company)
    except BonusError as exc:
        flash(request, exc.message, "bad")
        return RedirectResponse("/hr/commercial-templates#points", status_code=303)
    flash(request, "Точка продаж сохранена")
    return RedirectResponse("/hr/commercial-templates#points", status_code=303)


def _rub_to_minor(raw: str) -> int:
    text = (raw or "").strip().replace(" ", "").replace(",", ".")
    if not text:
        return 0
    try:
        value = float(text)
    except ValueError as exc:
        raise BonusError("Некорректная сумма в рублях") from exc
    return int(round(value * 100))
