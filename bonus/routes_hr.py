"""Кабинет HR: сводка, выпуск, импорт и журнал."""

import json
from collections.abc import Iterator

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from sqlalchemy.orm import Session

from bonus.catalog import (
    ACCRUAL_CHOICES,
    CARD_COLORS,
    create_segment,
    list_segments,
    list_templates,
    media_url,
    normalize_color,
    parse_accrual_period,
    parse_unwrap_kind,
    resolve_segment,
    resolve_template,
    delete_segment,
    delete_template,
    save_template,
    set_segment_active,
    set_template_active,
    update_segment,
    update_template,
)
from bonus.app_settings import (
    get_app_settings,
    set_wallet_buttons_enabled,
    set_wallet_generators,
    update_debit_code_settings,
    wallet_access_controls_enabled,
    wallet_buttons_enabled,
)
from bonus.audit import (
    accrual_nominal_audit_detail,
    audit_action_choices,
    credit_audit_detail,
    debit_audit_detail,
    list_audit,
    normalize_audit_action_filter,
    write_audit,
)
from bonus.db import get_db
from bonus.http import (
    form_money,
    form_signed_money,
    guard_csrf,
    optional_money,
    public_base,
    render,
    require,
)
from dataclasses import replace

from sqlalchemy import select

from bonus.importer import ImportRowResult, parse_table
from bonus.storage import s3_enabled
from bonus.models import (
    AccrualPeriod,
    AuditAction,
    CardTemplate,
    Certificate,
    Role,
    Segment,
    User,
)
from bonus.ledger import (
    TEMPLATE_LEDGER_CHOICES,
    ledger_is_single_use,
    ledger_needs_birth_date,
    parse_ledger_sheet,
    resolve_ledger_for_template,
)
from bonus.present import (
    SUMMARY_PAGE_SIZE,
    admin_dashboard,
    dashboard_stats,
    ledger,
    ledger_tx_choices,
    list_staff,
    load_card,
    normalize_ledger_tx_filter,
    normalize_sort,
    normalize_status_filter,
    parse_summary_template_filter,
    preview_birthday_card,
    search_certificate_rows,
    sort_choices,
    status_choices,
)
from bonus.roles import (
    AUDIT_ROLES,
    DASHBOARD_ROLES,
    EXPORT_ROLES,
    STAFF_ROLES,
    parse_staff_role,
    role_label,
)
from bonus.security import flash, safe_next
from bonus.partners import parse_partner_keys, partner_cities, partner_place_key
from bonus.services import (
    BatchLifecycleItem,
    BonusError,
    IssueDraft,
    apply_batch_block,
    apply_batch_delete,
    apply_batch_hr_adjustments,
    apply_certificate_template,
    create_staff,
    credit_certificate,
    debit_certificate,
    delete_certificate,
    issue_certificate,
    enqueue_certificates_for_sheets,
    extend_certificates_days,
    list_active_certificate_ids,
    normalize_discount,
    push_certificate_to_sheets,
    set_blocked,
    set_certificate_expiry,
    set_certificate_single_use,
    set_user_active,
    update_certificate_accrual_nominals,
    update_certificate_profile,
    update_holder_profile,
    update_staff,
    undo_credit,
)
from bonus.barcode_draw import barcode_png
from bonus.catalog import ACCRUAL_NOMINAL_PERIODS, parse_accrual_period
from bonus.parts import list_parts
from bonus.values import MoneyError, format_money, format_short_code, parse_date, parse_money
from bonus.weekdays import (
    ALL_DAYS,
    WEEKDAY_CHOICES,
    WEEKDAYS,
    normalize_days,
    normalize_single_weekday,
)

router = APIRouter()


@router.get("/hr")
def dashboard(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin, Role.hr, Role.hrd)),
    q: str = "",
    template: int = 0,
    sort: str = "name",
    status: str = "all",
):
    """Сводка и поиск сертификатов с фильтром по шаблону, статусу и сортировкой."""
    template_id = parse_summary_template_filter(template)
    sort_key = normalize_sort(sort)
    status_key = normalize_status_filter(status)
    page = search_certificate_rows(
        db,
        q,
        template_id,
        sort=sort_key,
        status=status_key,
        offset=0,
        limit=SUMMARY_PAGE_SIZE,
    )
    return render(
        request,
        "hr.html",
        section="home",
        stats=dashboard_stats(db, template_id),
        cards=page.cards,
        cards_total=page.total,
        cards_offset=page.next_offset,
        cards_has_more=page.has_more,
        query=q,
        template_id=template_id or 0,
        sort=sort_key,
        sort_options=sort_choices(),
        status=status_key,
        status_options=status_choices(),
        templates=list_templates(db),
        card_base=public_base(request),
        wallet_pilot_enabled=wallet_access_controls_enabled(db),
    )


@router.get("/hr/cards")
def dashboard_cards_more(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin, Role.hr, Role.hrd)),
    q: str = "",
    template: int = 0,
    sort: str = "name",
    status: str = "all",
    offset: int = 0,
):
    """Фрагмент строк таблицы сводки для бесконечной подгрузки."""
    template_id = parse_summary_template_filter(template)
    page = search_certificate_rows(
        db,
        q,
        template_id,
        sort=normalize_sort(sort),
        status=normalize_status_filter(status),
        offset=max(0, offset),
        limit=SUMMARY_PAGE_SIZE,
    )
    response = render(
        request,
        "_hr_card_rows.html",
        cards=page.cards,
        card_base=public_base(request),
        cards_total=page.total,
        cards_offset=page.next_offset,
        cards_has_more=page.has_more,
        wallet_pilot_enabled=wallet_access_controls_enabled(db),
    )
    response.headers["X-Has-More"] = "1" if page.has_more else "0"
    response.headers["X-Next-Offset"] = str(page.next_offset)
    response.headers["X-Total"] = str(page.total)
    return response


def _parse_certificate_id_list(raw: str) -> list[int]:
    """Список ID карт из поля формы (через запятую, пробел или перенос строки)."""
    result: list[int] = []
    for chunk in (raw or "").replace(",", " ").split():
        piece = chunk.strip()
        if not piece:
            continue
        try:
            result.append(int(piece))
        except ValueError:
            continue
    return result


def _credit_period_from_form(raw: str) -> AccrualPeriod | None:
    """Период части для пакетного начисления: только daily / weekly / monthly."""
    cleaned = (raw or "").strip()
    if not cleaned:
        return None
    period = parse_accrual_period(cleaned)
    if period not in (
        AccrualPeriod.daily,
        AccrualPeriod.weekly,
        AccrualPeriod.monthly,
    ):
        raise BonusError(
            "Для начисления укажите период части: ежедневно, еженедельно или ежемесячно"
        )
    return period


@router.post("/hr/batch-adjust")
def dashboard_batch_adjust(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin, Role.hr, Role.hrd)),
    certificate_ids: str = Form(""),
    limit_daily: str = Form(""),
    limit_weekly: str = Form(""),
    limit_monthly: str = Form(""),
    limit_yearly: str = Form(""),
    credit_amount: str = Form(""),
    credit_period: str = Form(""),
    comment: str = Form(""),
    single_use_mode: str = Form(""),
    csrf_token: str = Form(""),
):
    """Пакетно меняет лимиты автоначисления и/или начисляет сумму на выбранные карты (сводка HR)."""
    try:
        guard_csrf(request, csrf_token)
        ids = _parse_certificate_id_list(certificate_ids)
        ld = optional_money(limit_daily)
        lw = optional_money(limit_weekly)
        lm = optional_money(limit_monthly)
        ly = optional_money(limit_yearly)
        credit_k = optional_money(credit_amount)
        period_for_credit = _credit_period_from_form(credit_period)
        single_use: bool | None = None
        if single_use_mode == "1":
            single_use = True
        elif single_use_mode == "0":
            single_use = False

        result = apply_batch_hr_adjustments(
            db,
            user,
            ids,
            limit_daily=ld,
            limit_weekly=lw,
            limit_monthly=lm,
            limit_yearly=ly,
            credit_amount=credit_k,
            credit_period=period_for_credit,
            comment=comment,
            single_use=single_use,
        )
        db.commit()
        ok_n = sum(1 for item in result.items if item.ok)
        fail_items = [item for item in result.items if not item.ok]
        detail_parts = [
            f"карт выбрано: {len(ids)}",
            f"успешно: {ok_n}",
            f"пропущено: {len(fail_items)}",
            f"лимитов применено (изменений): {result.limits_applied}",
            f"начислений: {result.credits_applied}",
            f"разовых (single_use): {result.single_use_applied}",
        ]
        if fail_items:
            preview = "; ".join(
                f"{item.public_number or item.certificate_id}: {item.message}"
                for item in fail_items[:12]
            )
            detail_parts.append(f"пропуски: {preview}")
        write_audit(
            db,
            actor=user,
            action=AuditAction.batch_hr_adjustments,
            summary="Пакет: лимиты и/или начисления (сводка)",
            target_type="batch",
            target_id=None,
            detail=" · ".join(detail_parts),
        )
        flash(
            request,
            f"Готово: {ok_n} из {len(result.items)} карт. "
            f"Лимитов: {result.limits_applied}, начислений: {result.credits_applied}, "
            f"флагов «разовый»: {result.single_use_applied}.",
            "ok",
        )
        if fail_items:
            flash(
                request,
                f"Пропущено {len(fail_items)} карт (нет однозначной части по периоду, "
                "неактивны и т.п.) — см. журнал аудита.",
                "bad",
            )
    except BonusError as exc:
        flash(request, exc.message, "bad")
    return RedirectResponse("/hr", status_code=303)


@router.post("/hr/batch-block")
def dashboard_batch_block(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin, Role.hr, Role.hrd)),
    certificate_ids: str = Form(""),
    blocked: str = Form("1"),
    csrf_token: str = Form(""),
):
    """Пакетно блокирует или разблокирует выбранные карты сводки."""
    try:
        guard_csrf(request, csrf_token)
        ids = _parse_certificate_id_list(certificate_ids)
        do_block = blocked != "0"
        result = apply_batch_block(db, user, ids, blocked=do_block)
        fail_items = [item for item in result.items if not item.ok]
        write_audit(
            db,
            actor=user,
            action=AuditAction.certificate_block if do_block else AuditAction.certificate_unblock,
            summary=(
                f"Пакет: {'блокировка' if do_block else 'разблокировка'} "
                f"{result.applied} из {len(result.items)}"
            ),
            target_type="batch",
            target_id=None,
            detail=_batch_lifecycle_audit_detail(result.items),
        )
        flash(
            request,
            f"{'Заблокировано' if do_block else 'Разблокировано'}: "
            f"{result.applied} из {len(result.items)} карт.",
            "ok",
        )
        if fail_items:
            flash(
                request,
                f"Пропущено {len(fail_items)} карт — см. журнал аудита.",
                "bad",
            )
    except BonusError as exc:
        flash(request, exc.message, "bad")
    return RedirectResponse("/hr", status_code=303)


@router.post("/hr/batch-delete")
def dashboard_batch_delete(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    certificate_ids: str = Form(""),
    confirm: str = Form(""),
    csrf_token: str = Form(""),
):
    """Пакетно удаляет выбранные карты; Sheets — через очередь delete."""
    try:
        guard_csrf(request, csrf_token)
        if confirm.strip().upper() != "УДАЛИТЬ":
            raise BonusError("Чтобы удалить карты, введите слово УДАЛИТЬ")
        ids = _parse_certificate_id_list(certificate_ids)
        result = apply_batch_delete(db, user, ids)
        fail_items = [item for item in result.items if not item.ok]
        write_audit(
            db,
            actor=user,
            action=AuditAction.certificate_delete,
            summary=f"Пакет: удаление {result.applied} из {len(result.items)}",
            target_type="batch",
            target_id=None,
            detail=_batch_lifecycle_audit_detail(result.items),
        )
        flash(
            request,
            f"Удалено {result.applied} из {len(result.items)} карт "
            "(строки в Google Sheets уйдут через очередь).",
            "ok",
        )
        if fail_items:
            flash(
                request,
                f"Пропущено {len(fail_items)} карт — см. журнал аудита.",
                "bad",
            )
    except BonusError as exc:
        flash(request, exc.message, "bad")
    return RedirectResponse("/hr", status_code=303)


def _batch_lifecycle_audit_detail(items: tuple[BatchLifecycleItem, ...] | list[BatchLifecycleItem]) -> str:
    """Короткий список результатов пакета для аудита."""
    rows = list(items)
    parts = [
        f"{item.public_number or item.certificate_id}: {item.message}"
        for item in rows[:20]
    ]
    extra = len(rows) - len(parts)
    text = "; ".join(parts)
    if extra > 0:
        text = f"{text}; …ещё {extra}"
    return text[:500]


@router.get("/hr/dashboard")
def admin_dashboard_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(*DASHBOARD_ROLES)),
):
    """Расширенный дашборд для admin, HR и HRD."""
    return render(
        request,
        "hr_dashboard.html",
        section="dashboard",
        dash=admin_dashboard(db),
    )


@router.post("/hr/dashboard/extend")
def dashboard_extend(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(*DASHBOARD_ROLES)),
    ids: str = Form(""),
    days: str = Form("0"),
    csrf_token: str = Form(""),
):
    """Массово продлевает срок выбранных карт с дашборда."""
    try:
        guard_csrf(request, csrf_token)
        certificate_ids = _parse_id_list(ids)
        day_count = int(days.strip())
        count, numbers = extend_certificates_days(db, certificate_ids, day_count)
        write_audit(
            db,
            actor=user,
            action=AuditAction.certificate_expiry,
            summary=f"Продление на {day_count} дн.: {count} карт",
            target_type="certificate_batch",
            detail=", ".join(numbers[:20]),
        )
    except (BonusError, ValueError) as exc:
        message = exc.message if isinstance(exc, BonusError) else "Укажите число дней"
        return JSONResponse({"ok": False, "message": message}, status_code=400)
    return JSONResponse(
        {
            "ok": True,
            "count": count,
            "days": day_count,
            "message": (
                f"Продлено {count} карт на {_extend_label(day_count)}. "
                "Google Таблица обновится из очереди."
            ),
        }
    )


@router.get("/hr/new")
def issue_form(request: Request, db: Session = Depends(get_db), user: User = Depends(require(Role.admin, Role.hr, Role.hrd))):
    """Форма нового сертификата."""
    return render(
        request,
        "hr_issue.html",
        section="issue",
        segments=list_segments(db),
        templates=list_templates(db),
        colors=CARD_COLORS,
        media_url=media_url,
        weekday_choices=WEEKDAY_CHOICES,
    )


@router.post("/hr/new")
async def issue_submit(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin, Role.hr, Role.hrd)),
    full_name: str = Form(""),
    department: str = Form(""),
    job_title: str = Form(""),
    phone: str = Form(""),
    company: str = Form(""),
    birth_date: str = Form(""),
    nominal: str = Form(""),
    note: str = Form(""),
    expires_on: str = Form(""),
    discount_percent: str = Form(""),
    segment_id: int = Form(0),
    template_id: int = Form(0),
    color: str = Form("#00A8A8"),
    csrf_token: str = Form(""),
):
    """Выписывает сертификат на полный номинал и ведёт к ссылке для сотрудника."""
    try:
        guard_csrf(request, csrf_token)
        form = await request.form()
        template = resolve_template(db, template_id)
        sheet = resolve_ledger_for_template(template)
        part_drafts, segment, segment_name = _issue_part_drafts(
            db, form, segment_id=segment_id, template=template, nominal=nominal
        )
        if not part_drafts:
            raise BonusError("Укажите номинал")
        expires = _expires(expires_on)
        needs_expiry = False
        for item in part_drafts:
            seg = db.get(Segment, item.segment_id)
            if seg is not None and seg.requires_expiry:
                needs_expiry = True
                break
        if needs_expiry and expires is None:
            raise BonusError("Укажите срок действия для этого сегмента")
        born = _expires(birth_date)
        if ledger_needs_birth_date(sheet) and born is None:
            raise BonusError("Укажите дату рождения")
        if not company.strip():
            raise BonusError("Укажите ООО")
        if not department.strip():
            raise BonusError("Укажите ресторан или офис")
        if not job_title.strip():
            raise BonusError("Укажите должность")
        discount = _discount(discount_percent)
        if discount == 0 and segment.discount_percent:
            discount = segment.discount_percent
        if discount == 0 and template is not None and template.discount_percent:
            discount = template.discount_percent
        if "single_use" in form:
            su_values = form.getlist("single_use")
            one_shot = len(part_drafts) == 1 and "1" in su_values
        else:
            one_shot = len(part_drafts) == 1 and (
                segment.single_use or ledger_is_single_use(sheet)
            )
        total_nominal = sum(item.nominal for item in part_drafts)
        issued = issue_certificate(
            db,
            IssueDraft(
                full_name=full_name,
                login="",
                password="",
                nominal=total_nominal,
                balance=None,
                note=note,
                expires_on=expires,
                segment_id=segment.id,
                template_id=None if template is None else template.id,
                color=normalize_color(color),
                department=department,
                job_title=job_title,
                phone=phone,
                discount_percent=discount,
                single_use=one_shot,
                use_days=part_drafts[0].use_days,
                accrual_days=part_drafts[0].accrual_days,
                segment_name=segment_name,
                ledger_sheet=sheet.value,
                company=company,
                birth_date=born,
                show_wallet_buttons=False,
                parts=tuple(part_drafts),
            ),
            user,
        )
        write_audit(
            db,
            actor=user,
            action=AuditAction.certificate_issue,
            summary=f"Карта {issued.certificate.public_number} · {full_name.strip()}",
            target_type="certificate",
            target_id=issued.certificate.id,
            detail=format_money(total_nominal),
        )
    except BonusError as exc:
        flash(request, exc.message, "bad")
        return RedirectResponse("/hr/new", status_code=303)
    flash(request, f"Сертификат {issued.certificate.public_number} выписан. Отправьте ссылку сотруднику.")
    return RedirectResponse(
        f"/hr/c/{issued.certificate.id}?created=1",
        status_code=303,
    )


@router.get("/hr/design")
def design_page(request: Request, db: Session = Depends(get_db), user: User = Depends(require(Role.admin, Role.hr, Role.hrd))):
    """Сегменты и шаблоны для внешнего вида карточек."""
    return render(
        request,
        "hr_design.html",
        section="design",
        segments=list_segments(db, active_only=False),
        templates=list_templates(db, active_only=False),
        media_url=media_url,
        accrual_choices=ACCRUAL_CHOICES,
        weekday_choices=WEEKDAY_CHOICES,
        colors=CARD_COLORS,
        media_on_s3=s3_enabled(),
        partner_cities=partner_cities(),
        parse_partner_keys=parse_partner_keys,
        template_ledger_choices=TEMPLATE_LEDGER_CHOICES,
    )


@router.get("/hr/settings")
def settings_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
):
    """Настройки главного администратора: кошельки и импорт."""
    return _render_settings(request, db)


@router.post("/hr/settings/admin-gate")
def settings_admin_gate(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    csrf_token: str = Form(""),
    enabled: str = Form("0"),
):
    """Включает вход по ссылке с датой или возвращает классические адреса."""
    from bonus.admin_gate import attach_gate_cookie, set_admin_gate_enabled

    try:
        guard_csrf(request, csrf_token)
    except BonusError as exc:
        flash(request, exc.message, "bad")
        return RedirectResponse("/hr/settings#admin-gate", status_code=303)
    turned_on = enabled == "1"
    set_admin_gate_enabled(db, turned_on)
    write_audit(
        db,
        actor=user,
        action=AuditAction.admin_gate,
        summary="Вход по ссылке с датой включён" if turned_on else "Классический вход возвращён",
        target_type="settings",
        target_id=1,
    )
    flash(
        request,
        "Ссылка с датой подключена" if turned_on else "Классический вход снова открыт",
    )
    response = RedirectResponse("/hr/settings#admin-gate", status_code=303)
    if turned_on:
        attach_gate_cookie(response)
    return response


@router.post("/hr/settings/kassy-cut")
def settings_kassy_cut(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    csrf_token: str = Form(""),
    enabled: str = Form("0"),
):
    """Полностью обрывает или возвращает связь касс с сервером."""
    from bonus.admin_gate import set_kassy_cut_enabled

    try:
        guard_csrf(request, csrf_token)
    except BonusError as exc:
        flash(request, exc.message, "bad")
        return RedirectResponse("/hr/settings#kassy-cut", status_code=303)
    turned_on = enabled == "1"
    set_kassy_cut_enabled(db, turned_on)
    write_audit(
        db,
        actor=user,
        action=AuditAction.kassy_cut,
        summary="Связь с кассами оборвана" if turned_on else "Связь с кассами возвращена",
        target_type="settings",
        target_id=1,
    )
    flash(
        request,
        "Кассы больше не достучатся до сервера" if turned_on else "Кассы снова на связи",
    )
    return RedirectResponse("/hr/settings#kassy-cut", status_code=303)


@router.post("/hr/settings/wallet-pilot")
def settings_wallet_pilot(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    walletwallet_enabled: str = Form("0"),
    addpass_enabled_flag: str = Form("0"),
    local_wallet_enabled_flag: str = Form("0"),
    wallet_source: str = Form("local"),
    show_balance: str = Form("0"),
    notify_on_change: str = Form("0"),
    csrf_token: str = Form(""),
):
    """Генераторы Apple Wallet: Local / WalletWallet / AddPass."""
    try:
        guard_csrf(request, csrf_token)
        ww_on = walletwallet_enabled == "1"
        ap_on = addpass_enabled_flag == "1"
        local_on = local_wallet_enabled_flag == "1"
        set_wallet_generators(
            db,
            walletwallet=ww_on,
            addpass=ap_on,
            local=local_on,
            source=wallet_source,
            show_balance=show_balance == "1",
            notify_on_change=notify_on_change == "1",
        )
        write_audit(
            db,
            actor=user,
            action=AuditAction.wallet_settings,
            summary="Настройки генераторов Apple Wallet",
            detail=(
                f"local={local_on} walletwallet={ww_on} addpass={ap_on} "
                f"source={wallet_source} balance={show_balance == '1'}"
            ),
        )
    except BonusError as exc:
        flash(request, exc.message, "bad")
    else:
        flash(request, "Настройки Apple Wallet сохранены")
    return RedirectResponse("/hr/settings#wallet-pilot", status_code=303)


@router.post("/hr/settings/wallet-buttons")
def settings_wallet_buttons(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    enabled: str = Form("0"),
    csrf_token: str = Form(""),
):
    """Главный администратор включает или скрывает кнопки кошелька на картах."""
    try:
        guard_csrf(request, csrf_token)
        set_wallet_buttons_enabled(db, enabled == "1")
    except BonusError as exc:
        flash(request, exc.message, "bad")
    else:
        flash(
            request,
            "Кнопки кошелька включены" if enabled == "1" else "Кнопки кошелька скрыты",
        )
    return RedirectResponse("/hr/settings", status_code=303)


@router.post("/hr/settings/debit-code")
def settings_debit_code(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    enabled: str = Form("0"),
    scope: str = Form("marked"),
    min_amount: str = Form("0"),
    ttl_sec: str = Form("120"),
    max_attempts: str = Form("3"),
    on_failure: str = Form("deny"),
    csrf_token: str = Form(""),
):
    """Настройки подтверждения списания кодом."""
    try:
        guard_csrf(request, csrf_token)
        min_kopecks = int(min_amount or "0")
        update_debit_code_settings(
            db,
            enabled=enabled == "1",
            scope=scope,
            min_amount=min_kopecks,
            ttl_sec=int(ttl_sec or "120"),
            max_attempts=int(max_attempts or "3"),
            on_failure=on_failure,
        )
        write_audit(
            db,
            actor=user,
            action=AuditAction.debit_code_settings,
            summary="Настройки подтверждения списания кодом",
            detail=f"enabled={enabled == '1'} scope={scope} min={min_kopecks}",
        )
    except (BonusError, ValueError) as exc:
        flash(request, str(exc), "bad")
    else:
        flash(request, "Настройки подтверждения списания сохранены")
    return RedirectResponse("/hr/settings#debit-code", status_code=303)


@router.post("/hr/settings/debit-code-test-push")
def settings_debit_code_test_push(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    spasibo_user_id: str = Form(""),
    csrf_token: str = Form(""),
):
    """Тестовый push в «Спасибо» без реального кода в ответе."""
    from bonus.push_provider import get_push_provider

    try:
        guard_csrf(request, csrf_token)
        user_id = spasibo_user_id.strip()
        if not user_id:
            raise BonusError("Укажите ID «Спасибо»")
        result = get_push_provider().send_debit_code(user_id, "0000", 100, "Тест Teams Bonus")
        if not result.ok:
            raise BonusError(result.detail or "Push не удался")
    except BonusError as exc:
        flash(request, exc.message, "bad")
    else:
        flash(request, "Тестовый push отправлен (см. лог при режиме log)")
    return RedirectResponse("/hr/settings#debit-code", status_code=303)


@router.post("/hr/settings/debit-lock")
async def settings_debit_lock(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
):
    """Период блокировки списаний по шаблонам/сегментам."""
    from bonus.debit_lock import parse_msk_datetime_local, save_debit_lock

    form = await request.form()
    try:
        guard_csrf(request, str(form.get("csrf_token") or ""))
        enabled = str(form.get("enabled") or "0") == "1"
        start = parse_msk_datetime_local(str(form.get("starts_at") or ""))
        end = parse_msk_datetime_local(str(form.get("ends_at") or ""))
        if enabled and (start is None or end is None):
            raise BonusError("Укажите начало и конец периода")
        if enabled and start is not None and end is not None and end <= start:
            raise BonusError("Конец периода должен быть позже начала")
        template_ids = [
            int(item)
            for item in form.getlist("template_id")
            if str(item).isdigit() and int(item) > 0
        ]
        segment_ids = [
            int(item)
            for item in form.getlist("segment_id")
            if str(item).isdigit() and int(item) > 0
        ]
        if enabled and not template_ids and not segment_ids:
            raise BonusError("Выберите шаблон и/или сегмент")
        save_debit_lock(
            db,
            enabled=enabled,
            starts_at=start,
            ends_at=end,
            template_ids=template_ids,
            segment_ids=segment_ids,
        )
        write_audit(
            db,
            actor=user,
            action=AuditAction.debit_code_settings,
            summary="Блокировка списаний",
            detail=f"enabled={enabled} templates={template_ids} segments={segment_ids}",
        )
    except (BonusError, ValueError) as exc:
        flash(request, str(getattr(exc, "message", exc)), "bad")
    else:
        flash(request, "Блокировка списаний сохранена")
    return RedirectResponse("/hr/settings#debit-lock", status_code=303)


@router.post("/hr/settings/debit-lock-clear")
def settings_debit_lock_clear(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    csrf_token: str = Form(""),
):
    """Разблокировать все карты (выключить период)."""
    from bonus.debit_lock import clear_debit_lock

    try:
        guard_csrf(request, csrf_token)
        clear_debit_lock(db)
        write_audit(
            db,
            actor=user,
            action=AuditAction.debit_code_settings,
            summary="Блокировка списаний выключена",
            detail="unlock-all",
        )
    except BonusError as exc:
        flash(request, exc.message, "bad")
    else:
        flash(request, "Списания разблокированы")
    return RedirectResponse("/hr/settings#debit-lock", status_code=303)


@router.post("/hr/settings/debit-lock-search")
def settings_debit_lock_search(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    q: str = Form(""),
    csrf_token: str = Form(""),
):
    """Поиск карты для точечной разблокировки."""
    del user
    try:
        guard_csrf(request, csrf_token)
    except BonusError as exc:
        flash(request, exc.message, "bad")
        return RedirectResponse("/hr/settings#debit-lock", status_code=303)
    from bonus.debit_lock import search_certificates_for_debit_lock

    rows = search_certificates_for_debit_lock(db, q)
    return _render_settings(
        request,
        db,
        debit_lock_query=q.strip(),
        debit_lock_hits=rows,
    )


@router.post("/hr/settings/debit-lock-exempt")
def settings_debit_lock_exempt(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    certificate_id: str = Form(""),
    exempt: str = Form("1"),
    csrf_token: str = Form(""),
):
    """Точечная разблокировка / снятие исключения."""
    from bonus.debit_lock import set_certificate_debit_lock_exempt
    from bonus.models import Certificate

    try:
        guard_csrf(request, csrf_token)
        cert_id = int(certificate_id or "0")
        cert = db.get(Certificate, cert_id)
        if cert is None or cert.is_deleted:
            raise BonusError("Карта не найдена")
        set_certificate_debit_lock_exempt(db, cert, exempt=exempt == "1")
        write_audit(
            db,
            actor=user,
            action=AuditAction.debit_code_settings,
            summary="Точечная разблокировка списания",
            detail=f"cert={cert.public_number} exempt={exempt == '1'}",
        )
    except (BonusError, ValueError) as exc:
        flash(request, str(getattr(exc, "message", exc)), "bad")
    else:
        flash(request, "Карта обновлена")
    return RedirectResponse("/hr/settings#debit-lock", status_code=303)


@router.post("/hr/settings/login-unblock")
def settings_login_unblock(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    ip: str = Form(""),
    csrf_token: str = Form(""),
):
    """Снимает блок входа с IP (офисный адрес мог закрыть всех)."""
    from bonus.login_guard import unblock_login_ip

    try:
        guard_csrf(request, csrf_token)
        cleaned = (ip or "").strip()
        if not unblock_login_ip(db, cleaned):
            raise BonusError("Адрес не найден в списке блокировок")
        write_audit(
            db,
            actor=user,
            action=AuditAction.login_unblock,
            summary=f"Разблокирован вход с IP {cleaned}",
            target_type="login_attempt",
            detail=cleaned,
        )
    except BonusError as exc:
        flash(request, exc.message, "bad")
    else:
        flash(request, f"Вход с адреса {cleaned} снова разрешён")
    return RedirectResponse("/hr/settings#login-blocks", status_code=303)


@router.post("/hr/settings/import")
async def settings_import(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    table: UploadFile = File(...),
    csrf_token: str = Form(""),
):
    """Потоковый импорт бартера и дней рождения с прогрессом по строкам."""
    try:
        guard_csrf(request, csrf_token)
        payload = await table.read()
        parsed = parse_table(table.filename or "import.xlsx", payload)
    except BonusError as exc:
        return StreamingResponse(
            iter([json.dumps({"type": "error", "message": exc.message}, ensure_ascii=False) + "\n"]),
            media_type="application/x-ndjson",
        )

    base = public_base(request)

    def generate() -> Iterator[str]:
        total = len(parsed)
        yield json.dumps({"type": "start", "total": total}, ensure_ascii=False) + "\n"
        ok_count = 0
        fail_count = 0
        issued_ids: list[int] = []
        for row in parsed:
            result = _import_row(db, user, row, base, None, sync_external=False)
            if result.ok:
                ok_count += 1
                if result.certificate_id is not None:
                    issued_ids.append(result.certificate_id)
            else:
                fail_count += 1
            yield json.dumps(
                {
                    "type": "row",
                    "row": result.row_number,
                    "ok": result.ok,
                    "message": result.message,
                    "public_number": result.public_number,
                    "link": result.link,
                    "total": total,
                },
                ensure_ascii=False,
            ) + "\n"
        queued = enqueue_certificates_for_sheets(db, issued_ids) if issued_ids else 0
        if issued_ids:
            yield json.dumps(
                {"type": "sheets", "phase": "queued", "queued": queued, "total": len(issued_ids)},
                ensure_ascii=False,
            ) + "\n"
        write_audit(
            db,
            actor=user,
            action=AuditAction.import_rows,
            summary=(
                f"Импорт (настройки): успешно {ok_count} из {total}; "
                f"Sheets очередь +{queued}"
            ),
            target_type="import",
            detail=table.filename or "",
        )
        yield json.dumps(
            {
                "type": "done",
                "ok": ok_count,
                "fail": fail_count,
                "total": total,
                "sheets_queued": queued,
            },
            ensure_ascii=False,
        ) + "\n"

    return StreamingResponse(generate(), media_type="application/x-ndjson")


@router.post("/hr/settings/sheets-sync")
def settings_sheets_sync(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    csrf_token: str = Form(""),
):
    """Ставит активные сертификаты в фоновую очередь Google Sheets."""
    from bonus.sheets_queue import queue_stats
    from bonus.sheets_sync import sheets_credentials_error

    try:
        guard_csrf(request, csrf_token)
    except BonusError as exc:
        return JSONResponse({"ok": False, "message": exc.message}, status_code=400)

    cred_error = sheets_credentials_error()
    if cred_error:
        return JSONResponse(
            {
                "ok": False,
                "message": (
                    "Ключ Google не читается: "
                    f"{cred_error}. Исправьте GOOGLE_SERVICE_ACCOUNT_JSON в Timeweb "
                    "(компактный JSON одной строкой) и нажмите снова."
                ),
            },
            status_code=400,
        )

    from bonus.sheets_queue import enqueue_missing_spasibo_purchases

    ids = list_active_certificate_ids(db)
    queued = enqueue_certificates_for_sheets(db, ids)
    spasibo_queued = enqueue_missing_spasibo_purchases(db)
    stats = queue_stats(db)
    write_audit(
        db,
        actor=user,
        action=AuditAction.import_rows,
        summary=(
            f"Sheets очередь: карт {queued}/{len(ids)}, покупок Спасибо {spasibo_queued}"
        ),
        target_type="sheets",
        detail="settings_sheets_sync",
    )
    return JSONResponse(
        {
            "ok": True,
            "queued": queued,
            "spasibo_queued": spasibo_queued,
            "total": len(ids),
            "pending": stats["pending"],
            "done": stats["done"],
            "failed": stats["failed"],
            "message": (
                f"В очередь: карт {queued}, покупок Спасибо {spasibo_queued}. "
                f"Воркер пишет фоном (pending {stats['pending']}"
                + (
                    f", из них Спасибо {stats.get('spasibo_pending', 0)}"
                    if stats.get("spasibo_pending")
                    else ""
                )
                + ")."
            ),
        }
    )


@router.get("/hr/settings/sheets-queue")
def settings_sheets_queue_status(
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
):
    """Статус фоновой очереди Google Sheets для опроса UI."""
    from bonus.sheets_queue import queue_stats
    from bonus.sheets_sync import sheets_credentials_error

    stats = queue_stats(db)
    return JSONResponse(
        {
            "ok": True,
            "pending": stats["pending"],
            "done": stats["done"],
            "failed": stats["failed"],
            "credentials_error": sheets_credentials_error(),
        }
    )


@router.post("/hr/settings/sheets-reclassify")
def settings_sheets_reclassify(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    csrf_token: str = Form(""),
):
    """Раскладывает шаблоны и карты по листам и чистит чужие строки в таблице."""
    from bonus.ledger_migrate import run_ledger_reclassify

    try:
        guard_csrf(request, csrf_token)
    except BonusError as exc:
        return JSONResponse({"ok": False, "message": exc.message}, status_code=400)

    result = run_ledger_reclassify(db)
    write_audit(
        db,
        actor=user,
        action=AuditAction.sheets_reclassify,
        summary=(
            f"Шаблоны {result.templates_updated}, карты {result.certificates_updated}, "
            f"очередь {result.sheets_queued}"
        ),
        target_type="sheets",
        detail="settings_sheets_reclassify",
    )
    message = (
        f"Готово: шаблонов обновлено {result.templates_updated}, "
        f"карт перенесено в БД {result.certificates_updated}, "
        f"в очередь Sheets {result.sheets_queued}. "
        "Таблица правится фоном с паузами (квота Google ~60 write/min)."
    )
    if result.worksheets_created:
        message += " Созданы вкладки: " + ", ".join(result.worksheets_created) + "."
    if result.errors:
        message += " Замечания: " + "; ".join(result.errors[:5])
    ok = not result.errors or result.certificates_updated > 0 or result.templates_updated > 0
    return JSONResponse(
        {
            "ok": ok,
            "message": message,
            "data": {
                "templates_updated": result.templates_updated,
                "certificates_updated": result.certificates_updated,
                "sheets_queued": result.sheets_queued,
                "misplaced_removed": result.misplaced_removed,
                "worksheets_created": list(result.worksheets_created),
                "errors": list(result.errors),
            },
        },
        status_code=200 if ok else 400,
    )


@router.post("/hr/settings/sheets-dedupe")
def settings_sheets_dedupe(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    csrf_token: str = Form(""),
):
    """Удаляет повторные строки с одним номером карты во всех листах Google Таблицы."""
    from bonus.sheets_sync import dedupe_all_ledger_sheets, sheets_credentials_error

    try:
        guard_csrf(request, csrf_token)
    except BonusError as exc:
        return JSONResponse({"ok": False, "message": exc.message}, status_code=400)

    cred_error = sheets_credentials_error()
    if cred_error:
        return JSONResponse(
            {
                "ok": False,
                "message": (
                    "Ключ Google не читается: "
                    f"{cred_error}. Исправьте GOOGLE_SERVICE_ACCOUNT_JSON в Timeweb."
                ),
            },
            status_code=400,
        )

    result = dedupe_all_ledger_sheets()
    parts = [f"«{title}»: −{count}" for title, count in result.sheets if count]
    detail = "; ".join(parts) if parts else "дублей не найдено"
    if result.errors:
        detail = f"{detail}; ошибки: {'; '.join(result.errors)}"
    write_audit(
        db,
        actor=user,
        action=AuditAction.sheets_dedupe,
        summary=f"Google Sheets: удалено дублей {result.deleted}",
        target_type="sheets",
        detail=detail[:500],
    )
    if result.errors and result.deleted == 0:
        return JSONResponse(
            {
                "ok": False,
                "deleted": result.deleted,
                "sheets": [{"title": title, "deleted": count} for title, count in result.sheets],
                "message": "Не удалось почистить таблицу: " + "; ".join(result.errors),
            },
            status_code=400,
        )
    return JSONResponse(
        {
            "ok": True,
            "deleted": result.deleted,
            "sheets": [{"title": title, "deleted": count} for title, count in result.sheets],
            "message": (
                f"Удалено дублей: {result.deleted}. "
                + (detail if result.deleted else "Повторов номеров не было.")
            ),
        }
    )


@router.post("/hr/design/segments")
async def segment_create(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin, Role.hr, Role.hrd)),
    name: str = Form(""),
    accrual_period: str = Form("none"),
    requires_expiry: str = Form("0"),
    single_use: str = Form("0"),
    unwrap_kind: str = Form(""),
    discount_percent: str = Form(""),
    csrf_token: str = Form(""),
):
    """Добавляет свой сегмент с периодичностью начисления."""
    try:
        guard_csrf(request, csrf_token)
        form = await request.form()
        create_segment(
            db,
            name,
            parse_accrual_period(accrual_period),
            requires_expiry=requires_expiry == "1",
            single_use=single_use == "1",
            unwrap_kind=parse_unwrap_kind(unwrap_kind),
            discount_percent=_discount(discount_percent),
            use_days=form.getlist("use_days"),
            accrual_days=form.getlist("accrual_days"),
        )
    except BonusError as exc:
        flash(request, exc.message, "bad")
    else:
        flash(request, "Сегмент добавлен")
    return RedirectResponse("/hr/design", status_code=303)


@router.post("/hr/design/segments/{segment_id}")
async def segment_update(
    segment_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin, Role.hr, Role.hrd)),
    name: str = Form(""),
    accrual_period: str = Form("none"),
    requires_expiry: str = Form("0"),
    single_use: str = Form("0"),
    unwrap_kind: str = Form(""),
    discount_percent: str = Form(""),
    csrf_token: str = Form(""),
):
    """Редактирует название, периодичность, срок, дни и процент сегмента."""
    segment = db.get(Segment, segment_id)
    try:
        guard_csrf(request, csrf_token)
        if segment is None:
            raise BonusError("Сегмент не найден")
        form = await request.form()
        update_segment(
            db,
            segment,
            name=name,
            accrual_period=parse_accrual_period(accrual_period),
            requires_expiry=requires_expiry == "1",
            single_use=single_use == "1",
            unwrap_kind=parse_unwrap_kind(unwrap_kind),
            discount_percent=_discount(discount_percent),
            use_days=form.getlist("use_days"),
            accrual_days=form.getlist("accrual_days"),
        )
    except BonusError as exc:
        flash(request, exc.message, "bad")
    else:
        flash(request, "Сегмент сохранён")
    return RedirectResponse("/hr/design", status_code=303)


@router.post("/hr/design/segments/{segment_id}/active")
def segment_active(
    segment_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin, Role.hr, Role.hrd)),
    active: str = Form("0"),
    csrf_token: str = Form(""),
):
    """Включает или прячет сегмент."""
    segment = db.get(Segment, segment_id)
    try:
        guard_csrf(request, csrf_token)
        if segment is None:
            raise BonusError("Сегмент не найден")
        set_segment_active(db, segment, active == "1")
    except BonusError as exc:
        flash(request, exc.message, "bad")
    else:
        flash(request, "Сегмент обновлён")
    return RedirectResponse("/hr/design", status_code=303)


@router.post("/hr/design/segments/{segment_id}/delete")
def segment_delete(
    segment_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    csrf_token: str = Form(""),
):
    """Убирает сегмент из каталога новых карт. Только admin."""
    segment = db.get(Segment, segment_id)
    try:
        guard_csrf(request, csrf_token)
        if segment is None:
            raise BonusError("Сегмент не найден")
        name = delete_segment(db, segment, user)
        write_audit(
            db,
            actor=user,
            action=AuditAction.segment_delete,
            summary=f"Удаление сегмента из каталога {name}",
            target_type="segment",
            target_id=segment_id,
            detail=name,
        )
    except BonusError as exc:
        flash(request, exc.message, "bad")
    else:
        flash(
            request,
            f"Сегмент «{name}» убран из каталога. Ранее выпущенные карты сохраняют настройки.",
        )
    return RedirectResponse("/hr/design", status_code=303)


@router.get("/hr/design/segments/{segment_id}/unwrap-preview")
def segment_unwrap_preview(
    segment_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin, Role.hr, Role.hrd)),
):
    """Предпросмотр распаковки: статус «подарок открыт» не пишется."""
    segment = db.get(Segment, segment_id)
    if segment is None:
        flash(request, "Сегмент не найден", "bad")
        return RedirectResponse("/hr/design", status_code=303)
    return render(
        request,
        "birthday_preview.html",
        card=preview_birthday_card(db, segment),
        section="design",
    )


@router.post("/hr/design/templates")
async def template_create(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin, Role.hr, Role.hrd)),
    name: str = Form(""),
    discount_percent: str = Form(""),
    color: str = Form("#00A8A8"),
    segment_id: int = Form(0),
    segment2_id: int = Form(0),
    hide_holder: str = Form("0"),
    ledger_sheet: str = Form(""),
    image: UploadFile = File(...),
    logo: UploadFile | None = File(None),
    csrf_token: str = Form(""),
):
    """Загружает баннер; логотип необязателен — иначе дефолтный."""
    try:
        guard_csrf(request, csrf_token)
        form = await request.form()
        partner_keys = _partner_keys_from_form(form)
        payload = await image.read()
        logo_filename = ""
        logo_payload: bytes | None = None
        logo_content_type = ""
        if logo is not None and logo.filename:
            logo_payload = await logo.read()
            logo_filename = logo.filename
            logo_content_type = logo.content_type or ""
        save_template(
            db,
            name=name,
            filename=image.filename or "template.png",
            payload=payload,
            content_type=image.content_type or "",
            logo_filename=logo_filename,
            logo_payload=logo_payload,
            logo_content_type=logo_content_type,
            discount_percent=_discount(discount_percent),
            color=color,
            segment_id=segment_id or None,
            segment2_id=segment2_id or None,
            hide_holder=hide_holder == "1",
            partner_keys=partner_keys,
            ledger_sheet=ledger_sheet,
        )
    except BonusError as exc:
        flash(request, exc.message, "bad")
        return RedirectResponse("/hr/design#templates-new", status_code=303)
    else:
        flash(request, "Шаблон загружен")
    return RedirectResponse("/hr/design#templates-list", status_code=303)


@router.post("/hr/design/templates/{template_id}")
async def template_update(
    template_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin, Role.hr, Role.hrd)),
    name: str = Form(""),
    discount_percent: str = Form(""),
    color: str = Form("#00A8A8"),
    segment_id: int = Form(0),
    segment2_id: int = Form(0),
    hide_holder: str = Form("0"),
    ledger_sheet: str = Form(""),
    image: UploadFile | None = File(None),
    logo: UploadFile | None = File(None),
    csrf_token: str = Form(""),
):
    """Меняет название, цвет, сегмент(ы) и при желании баннер или логотип."""
    template = db.get(CardTemplate, template_id)
    try:
        guard_csrf(request, csrf_token)
        if template is None:
            raise BonusError("Шаблон не найден")
        form = await request.form()
        partner_keys = _partner_keys_from_form(form)
        payload: bytes | None = None
        content_type = ""
        filename = ""
        if image is not None and image.filename:
            payload = await image.read()
            content_type = image.content_type or ""
            filename = image.filename
        logo_payload: bytes | None = None
        logo_content_type = ""
        logo_filename = ""
        if logo is not None and logo.filename:
            logo_payload = await logo.read()
            logo_content_type = logo.content_type or ""
            logo_filename = logo.filename
        update_template(
            db,
            template,
            name=name,
            discount_percent=_discount(discount_percent),
            color=color,
            segment_id=segment_id or None,
            segment2_id=segment2_id or None,
            hide_holder=hide_holder == "1",
            partner_keys=partner_keys,
            ledger_sheet=ledger_sheet,
            filename=filename,
            payload=payload,
            content_type=content_type,
            logo_filename=logo_filename,
            logo_payload=logo_payload,
            logo_content_type=logo_content_type,
        )
        from bonus.wallet_queue import enqueue_wallet_updates_for_template

        enqueue_wallet_updates_for_template(db, template_id)
    except BonusError as exc:
        flash(request, exc.message, "bad")
    else:
        flash(request, "Шаблон сохранён")
    return RedirectResponse(f"/hr/design#template-{template_id}", status_code=303)


@router.post("/hr/design/templates/{template_id}/active")
def template_active(
    template_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin, Role.hr, Role.hrd)),
    active: str = Form("0"),
    csrf_token: str = Form(""),
):
    """Включает или отключает шаблон."""
    template = db.get(CardTemplate, template_id)
    try:
        guard_csrf(request, csrf_token)
        if template is None:
            raise BonusError("Шаблон не найден")
        set_template_active(db, template, active == "1")
    except BonusError as exc:
        flash(request, exc.message, "bad")
    else:
        flash(request, "Шаблон обновлён")
    return RedirectResponse(f"/hr/design#template-{template_id}", status_code=303)


@router.post("/hr/design/templates/{template_id}/delete")
def template_delete(
    template_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    csrf_token: str = Form(""),
):
    """Убирает шаблон из каталога новых карт. Только admin."""
    template = db.get(CardTemplate, template_id)
    try:
        guard_csrf(request, csrf_token)
        if template is None:
            raise BonusError("Шаблон не найден")
        name = delete_template(db, template, user)
        write_audit(
            db,
            actor=user,
            action=AuditAction.template_delete,
            summary=f"Удаление шаблона из каталога {name}",
            target_type="template",
            target_id=template_id,
            detail=name,
        )
    except BonusError as exc:
        flash(request, exc.message, "bad")
    else:
        flash(
            request,
            f"Шаблон «{name}» убран из каталога. Ранее выпущенные карты сохраняют визуал.",
        )
    return RedirectResponse("/hr/design#templates-list", status_code=303)


@router.get("/hr/c/{certificate_id}")
def certificate_page(
    certificate_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin, Role.hr, Role.hrd)),
    created: int = 0,
):
    """Карточка, история и действия HR."""
    from bonus.sheets_queue import certificate_sync_status
    from bonus.sheets_sync import sheets_enabled

    certificate = _certificate_or_redirect(db, request, certificate_id)
    if certificate is None:
        return RedirectResponse("/hr", status_code=303)
    from bonus.services import repair_iiko_part_balance_drift

    if repair_iiko_part_balance_drift(db, certificate):
        db.commit()
        db.refresh(certificate)
    card = load_card(db, certificate, public_base(request), user)
    share_url = f"{public_base(request)}/c/{certificate.token}"
    sync_status = certificate_sync_status(db, certificate.id)
    # Лоадер/ошибка синка — только сразу после выпуска (?created=1).
    # На обычном открытии карты (продление, правка) показываем одну ссылку.
    just_created = created == 1
    syncing = just_created and sync_status in {"pending", "none"}
    sync_failed = just_created and sync_status == "failed"
    from bonus.models import WalletPass
    from sqlalchemy import select

    pass_row = db.scalar(select(WalletPass).where(WalletPass.certificate_id == certificate.id))
    wallet_sync_error = ""
    if pass_row is not None and (pass_row.sync_error or "").strip():
        wallet_sync_error = pass_row.sync_error.strip()
    return render(
        request,
        "hr_certificate.html",
        section="home",
        card=card,
        share_url=share_url,
        sync_status=sync_status,
        syncing=syncing,
        sync_failed=sync_failed,
        sync_sheets=sheets_enabled(),
        wallet_allowed=bool(getattr(certificate, "wallet_allowed", False)),
        wallet_pilot_enabled=wallet_access_controls_enabled(db),
        wallet_sync_error=wallet_sync_error,
        templates=list_templates(db, active_only=True),
        current_template_id=certificate.template_id,
    )


@router.get("/hr/c/{certificate_id}/sync-status")
def certificate_sync_status_api(
    certificate_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin, Role.hr, Role.hrd)),
):
    """JSON-статус фоновой записи карты в Google Sheets после выпуска."""
    from bonus.sheets_queue import certificate_sync_status

    certificate = db.get(Certificate, certificate_id)
    if certificate is None:
        return JSONResponse({"ok": False, "status": "none"}, status_code=404)
    status = certificate_sync_status(db, certificate_id)
    return JSONResponse(
        {
            "ok": True,
            "status": status,
            "ready": status == "done",
            "failed": status == "failed",
            "pending": status == "pending",
        }
    )


@router.get("/hr/c/{certificate_id}/barcode.png")
def certificate_barcode_png(
    certificate_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin, Role.hr, Role.hrd)),
):
    """Скачивание PNG штрихкода для печати на бумажном сертификате."""
    certificate = _certificate_or_redirect(db, request, certificate_id)
    if certificate is None:
        return RedirectResponse("/hr", status_code=303)
    payload = barcode_png(
        certificate.short_code,
        code_label=format_short_code(certificate.short_code),
        certificate_number=certificate.public_number or "",
    )
    if not payload:
        return Response(status_code=404)
    number = certificate.public_number or str(certificate.id)
    filename = f"{number}-barcode.png"
    return Response(
        content=payload,
        media_type="image/png",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/hr/c/{certificate_id}/wallet-allowed")
def certificate_wallet_allowed(
    certificate_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    enabled: str = Form("0"),
    csrf_token: str = Form(""),
):
    """Выдача или снятие доступа Apple Wallet для одной карты."""
    from bonus.wallet_access import set_wallet_allowed

    certificate = _certificate_or_redirect(db, request, certificate_id)
    if certificate is None:
        return RedirectResponse("/hr", status_code=303)
    try:
        guard_csrf(request, csrf_token)
        set_wallet_allowed(db, certificate, allowed=enabled == "1", actor=user)
    except BonusError as exc:
        flash(request, exc.message, "bad")
    else:
        flash(
            request,
            "Доступ к Apple Wallet выдан" if enabled == "1" else "Доступ к Apple Wallet снят",
        )
    return RedirectResponse(f"/hr/c/{certificate_id}", status_code=303)


@router.post("/hr/wallet-access/batch")
def wallet_access_batch(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    certificate_ids: str = Form(""),
    allow: str = Form("1"),
    next: str = Form("/hr"),
    csrf_token: str = Form(""),
):
    """Массовая выдача или снятие Wallet по выбранным id."""
    from bonus.wallet_access import set_wallet_allowed_bulk

    back = safe_next(next, "/hr")
    try:
        guard_csrf(request, csrf_token)
        ids = _parse_certificate_id_list(certificate_ids)
        if not ids:
            raise BonusError("Не выбрано ни одной карты — отметьте строки и нажмите снова")
        count = set_wallet_allowed_bulk(db, ids, allowed=allow == "1", actor=user)
    except BonusError as exc:
        flash(request, exc.message, "bad")
        return RedirectResponse(back, status_code=303)
    if count <= 0:
        flash(
            request,
            "Wallet: у выбранных карт доступ уже был в нужном состоянии (0 изменений).",
            "ok",
        )
    else:
        flash(
            request,
            f"Wallet: обновлено карт {count}"
            + (" · выпуск pass поставлен в очередь" if allow == "1" else ""),
            "ok",
        )
    return RedirectResponse(back, status_code=303)


@router.post("/hr/wallet-access/filter")
def wallet_access_filter(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    q: str = Form(""),
    template: int = Form(0),
    sort: str = Form("name"),
    status: str = Form("all"),
    allow: str = Form("1"),
    csrf_token: str = Form(""),
):
    """Выдача или снятие Wallet по текущему фильтру сводки (до 2000 карт)."""
    from bonus.present import search_certificate_rows
    from bonus.wallet_access import set_wallet_allowed_bulk

    try:
        guard_csrf(request, csrf_token)
        template_id = parse_summary_template_filter(template)
        page = search_certificate_rows(
            db,
            q,
            template_id,
            sort=normalize_sort(sort),
            status=normalize_status_filter(status),
            offset=0,
            limit=2000,
        )
        ids = [card.id for card in page.cards]
        count = set_wallet_allowed_bulk(db, ids, allowed=allow == "1", actor=user)
    except BonusError as exc:
        flash(request, exc.message, "bad")
        return RedirectResponse("/hr", status_code=303)
    extra = " (не все по фильтру)" if page.has_more else ""
    flash(request, f"Wallet: обновлено карт {count}{extra}")
    return RedirectResponse("/hr", status_code=303)


@router.post("/hr/c/{certificate_id}/require-debit-code")
def certificate_require_debit_code(
    certificate_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin, Role.hr, Role.hrd)),
    enabled: str = Form("0"),
    csrf_token: str = Form(""),
):
    """Включает или выключает обязательный код списания для карты (scope=marked)."""
    certificate = _certificate_or_redirect(db, request, certificate_id)
    if certificate is None:
        return RedirectResponse("/hr", status_code=303)
    guard_csrf(request, csrf_token)
    certificate.require_debit_code = enabled == "1"
    db.commit()
    flash(
        request,
        "Код при списании включён для карты"
        if certificate.require_debit_code
        else "Код при списании выключен для карты",
    )
    return RedirectResponse(f"/hr/c/{certificate_id}", status_code=303)


@router.post("/hr/c/{certificate_id}/single-use")
def certificate_single_use(
    certificate_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin, Role.hr, Role.hrd)),
    single_use: str = Form("0"),
    csrf_token: str = Form(""),
):
    """Включает или выключает сгорание остатка после первого списания."""
    certificate = _certificate_or_redirect(db, request, certificate_id)
    if certificate is None:
        return RedirectResponse("/hr", status_code=303)
    guard_csrf(request, csrf_token)
    try:
        set_certificate_single_use(
            db,
            certificate,
            single_use=single_use == "1",
        )
    except BonusError as exc:
        flash(request, exc.message, "bad")
        return RedirectResponse(f"/hr/c/{certificate_id}", status_code=303)
    flash(
        request,
        "Разовое сгорание остатка включено"
        if certificate.single_use
        else "Разовое сгорание остатка выключено",
        "ok",
    )
    return RedirectResponse(f"/hr/c/{certificate_id}", status_code=303)


@router.post("/hr/c/{certificate_id}/template")
def certificate_template_submit(
    certificate_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin, Role.hr, Role.hrd)),
    template_id: int = Form(0),
    csrf_token: str = Form(""),
):
    """Меняет шаблон действующей карты и подгоняет части под сегменты."""
    certificate = _certificate_or_redirect(db, request, certificate_id)
    if certificate is None:
        return RedirectResponse("/hr", status_code=303)
    try:
        guard_csrf(request, csrf_token)
        template = resolve_template(db, template_id)
        if template is None:
            raise BonusError("Выберите шаблон из каталога")
        old_id = certificate.template_id
        apply_certificate_template(db, certificate, template, user)
        write_audit(
            db,
            actor=user,
            action=AuditAction.certificate_template,
            summary=f"Смена шаблона у {certificate.public_number}",
            target_type="certificate",
            target_id=certificate.id,
            detail=f"template_id {old_id or 0} → {template.id} ({template.name})",
        )
        flash(request, f"Шаблон заменён на «{template.name}»")
    except BonusError as exc:
        flash(request, exc.message, "bad")
    return RedirectResponse(f"/hr/c/{certificate_id}", status_code=303)


@router.post("/hr/c/{certificate_id}/accrual-nominal")
async def accrual_nominal_submit(
    certificate_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin, Role.hr, Role.hrd)),
    csrf_token: str = Form(""),
):
    """Задаёт лимиты автоначисления (номинал частей) без разового начисления на остаток."""
    certificate = _certificate_or_redirect(db, request, certificate_id)
    if certificate is None:
        return RedirectResponse("/hr", status_code=303)
    try:
        guard_csrf(request, csrf_token)
        form = await request.form()
        parts = list_parts(db, certificate.id)
        updates: dict[int, int] = {}
        for part in parts:
            if part.accrual_period not in ACCRUAL_NOMINAL_PERIODS:
                continue
            key = f"nominal_part_{part.id}"
            raw = form.get(key)
            if raw is None or not str(raw).strip():
                label = (part.segment_name or "часть").strip()
                raise BonusError(f"Укажите лимит для «{label}»")
            try:
                value = parse_money(raw, blank_as_none=False)
            except MoneyError as exc:
                raise BonusError(exc.message) from exc
            if value is None or value < 0:
                raise BonusError("Лимит должен быть неотрицательным числом")
            updates[part.id] = value
        changes = update_certificate_accrual_nominals(
            db, certificate, user, updates
        )
        detail = "; ".join(
            accrual_nominal_audit_detail(c.segment_name, c.old_nominal, c.new_nominal)
            for c in changes
        )
        write_audit(
            db,
            actor=user,
            action=AuditAction.certificate_accrual_nominal,
            summary=f"Лимит начисления · {certificate.public_number}",
            target_type="certificate",
            target_id=certificate.id,
            detail=detail,
        )
        db.refresh(certificate)
        push_certificate_to_sheets(db, certificate)
    except BonusError as exc:
        flash(request, exc.message, "bad")
    else:
        flash(request, "Лимиты автоначисления сохранены")
    return RedirectResponse(f"/hr/c/{certificate_id}", status_code=303)


@router.post("/hr/c/{certificate_id}/credit")
def credit_submit(
    certificate_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin, Role.hr, Role.hrd)),
    amount: str = Form(""),
    comment: str = Form(""),
    part_id: int = Form(0),
    csrf_token: str = Form(""),
):
    """Начисляет или списывает бонусы: минус в сумме — списание."""
    certificate = _certificate_or_redirect(db, request, certificate_id)
    if certificate is None:
        return RedirectResponse("/hr", status_code=303)
    try:
        guard_csrf(request, csrf_token)
        signed = form_signed_money(amount)
        target_part = part_id if part_id > 0 else None
        if signed > 0:
            credit_certificate(
                db,
                certificate,
                user,
                signed,
                comment,
                grow_nominal=False,
                part_id=target_part,
            )
            write_audit(
                db,
                actor=user,
                action=AuditAction.certificate_credit,
                summary=f"Начисление на {certificate.public_number}",
                target_type="certificate",
                target_id=certificate.id,
                detail=credit_audit_detail(signed, comment),
            )
            flash(request, f"Начислено {format_money(signed)}")
        else:
            spent = -signed
            debit_certificate(
                db,
                certificate,
                user,
                spent,
                comment,
                enforce_weekdays=False,
                burn_single_use=False,
                part_id=target_part,
            )
            write_audit(
                db,
                actor=user,
                action=AuditAction.certificate_debit,
                summary=f"Списание с {certificate.public_number}",
                target_type="certificate",
                target_id=certificate.id,
                detail=debit_audit_detail(spent, comment),
            )
            flash(request, f"Списано {format_money(spent)}")
    except BonusError as exc:
        flash(request, exc.message, "bad")
    return RedirectResponse(f"/hr/c/{certificate_id}", status_code=303)


@router.post("/hr/c/{certificate_id}/block")
def block_submit(
    certificate_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin, Role.hr, Role.hrd)),
    blocked: str = Form("1"),
    csrf_token: str = Form(""),
):
    """Блокирует или возвращает сертификат в работу."""
    certificate = _certificate_or_redirect(db, request, certificate_id)
    if certificate is None:
        return RedirectResponse("/hr", status_code=303)
    do_block = blocked == "1"
    restored = 0
    try:
        guard_csrf(request, csrf_token)
        restored = set_blocked(db, certificate, user, do_block)
        write_audit(
            db,
            actor=user,
            action=AuditAction.certificate_block if do_block else AuditAction.certificate_unblock,
            summary=(
                f"{'Блокировка' if do_block else 'Разблокировка'} {certificate.public_number}"
            ),
            target_type="certificate",
            target_id=certificate.id,
        )
    except BonusError as exc:
        flash(request, exc.message, "bad")
    else:
        if do_block:
            flash(request, "Сертификат заблокирован")
        elif restored:
            flash(
                request,
                f"Блокировка снята, возвращён баланс {format_money(restored)}",
            )
        else:
            flash(request, "Блокировка снята")
    return RedirectResponse(f"/hr/c/{certificate_id}", status_code=303)


@router.post("/hr/c/{certificate_id}/delete")
def delete_submit(
    certificate_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    csrf_token: str = Form(""),
    confirm: str = Form(""),
):
    """Полностью удаляет карту из БД и строку из Google Sheets. Только admin."""
    certificate = _certificate_or_redirect(db, request, certificate_id)
    if certificate is None:
        return RedirectResponse("/hr", status_code=303)
    try:
        guard_csrf(request, csrf_token)
        if confirm.strip().upper() != "УДАЛИТЬ":
            raise BonusError('Чтобы удалить карту, введите слово УДАЛИТЬ')
        public_number = delete_certificate(db, certificate, user)
        write_audit(
            db,
            actor=user,
            action=AuditAction.certificate_delete,
            summary=f"Удаление карты {public_number}",
            target_type="certificate",
            target_id=certificate_id,
            detail=public_number,
        )
    except BonusError as exc:
        flash(request, exc.message, "bad")
        return RedirectResponse(f"/hr/c/{certificate_id}", status_code=303)
    flash(request, f"Карта {public_number} удалена из системы и Google Sheets")
    return RedirectResponse("/hr", status_code=303)


@router.post("/hr/c/{certificate_id}/name")
def name_submit(
    certificate_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin, Role.hr, Role.hrd)),
    full_name: str = Form(""),
    company: str = Form(""),
    department: str = Form(""),
    job_title: str = Form(""),
    birth_date: str = Form(""),
    phone: str = Form(""),
    csrf_token: str = Form(""),
):
    """Обновляет ФИО, ООО, дату рождения и внутренние поля сотрудника."""
    certificate = _certificate_or_redirect(db, request, certificate_id)
    if certificate is None:
        return RedirectResponse("/hr", status_code=303)
    holder = db.get(User, certificate.holder_id)
    try:
        guard_csrf(request, csrf_token)
        if holder is None:
            raise BonusError("Сотрудник не найден")
        born = _expires(birth_date)
        update_holder_profile(
            db,
            holder,
            full_name=full_name,
            department=department,
            job_title=job_title,
            phone=phone,
        )
        update_certificate_profile(
            db,
            certificate,
            company=company,
            birth_date=born,
        )
        db.refresh(certificate)
        db.refresh(holder)
        push_certificate_to_sheets(db, certificate)
    except BonusError as exc:
        flash(request, exc.message, "bad")
    else:
        flash(request, "Данные сотрудника сохранены")
    return RedirectResponse(f"/hr/c/{certificate_id}", status_code=303)


@router.post("/hr/c/{certificate_id}/expires")
def expires_submit(
    certificate_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin, Role.hr, Role.hrd)),
    expires_on: str = Form(""),
    csrf_token: str = Form(""),
):
    """Задаёт срок действия сертификата."""
    certificate = _certificate_or_redirect(db, request, certificate_id)
    if certificate is None:
        return RedirectResponse("/hr", status_code=303)
    try:
        guard_csrf(request, csrf_token)
        expires = _expires(expires_on)
        segment = db.get(Segment, certificate.segment_id) if certificate.segment_id else None
        if segment is not None and segment.requires_expiry and expires is None:
            raise BonusError("Укажите срок действия для этого сегмента")
        restored = set_certificate_expiry(db, certificate, expires, actor=user)
        write_audit(
            db,
            actor=user,
            action=AuditAction.certificate_expiry,
            summary=f"Срок {certificate.public_number}",
            target_type="certificate",
            target_id=certificate.id,
            detail="" if expires is None else expires.isoformat(),
        )
    except BonusError as exc:
        flash(request, exc.message, "bad")
    else:
        if restored:
            flash(
                request,
                f"Срок сохранён, возвращён баланс {format_money(restored)}",
            )
        else:
            flash(request, "Срок действия сохранён")
    return RedirectResponse(f"/hr/c/{certificate_id}", status_code=303)


@router.get("/hr/ledger")
def ledger_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin, Role.hr, Role.hrd)),
    q: str = "",
    tx: str = "all",
):
    """Журнал списаний и остальных операций."""
    from urllib.parse import urlencode

    tx_key = normalize_ledger_tx_filter(tx)
    ledger_return = "/hr/ledger"
    export_query = ""
    if (q or "").strip() or tx_key != "all":
        params = {"q": q, "tx": tx_key}
        ledger_return = f"/hr/ledger?{urlencode(params)}"
        export_query = urlencode(params)
    return render(
        request,
        "hr_ledger.html",
        section="ledger",
        rows=ledger(db, user, query=q, tx_filter=tx_key),
        query=q,
        tx_filter=tx_key,
        tx_options=ledger_tx_choices(),
        ledger_return=ledger_return,
        export_query=export_query,
    )


@router.get("/hr/ledger/export.xlsx")
def ledger_export(
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin, Role.hr, Role.hrd)),
    q: str = "",
    tx: str = "all",
):
    """Выгрузка журнала операций в Excel."""
    from bonus.journal_export import build_ledger_workbook, ledger_export_filename

    tx_key = normalize_ledger_tx_filter(tx)
    payload = build_ledger_workbook(db, query=q, tx_filter=tx_key)
    write_audit(
        db,
        actor=user,
        action=AuditAction.link_export,
        summary=f"Выгрузка журнала: фильтр «{tx_key}»",
        target_type="ledger_export",
        detail=(q or "").strip()[:400],
    )
    return Response(
        content=payload,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{ledger_export_filename()}"'},
    )


@router.post("/hr/tx/{tx_id}/undo-credit")
def undo_credit_tx(
    tx_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    csrf_token: str = Form(""),
    next: str = Form("/hr/ledger"),
):
    """Отмена ошибочного начисления из журнала или карточки."""
    target = safe_next(next, "/hr/ledger")
    try:
        guard_csrf(request, csrf_token)
        reversal = undo_credit(db, tx_id, user, "Отмена начисления")
        write_audit(
            db,
            actor=user,
            action=AuditAction.credit_undo,
            summary=f"Отмена начисления #{tx_id}",
            target_type="transaction",
            target_id=tx_id,
            detail=format_money(abs(reversal.amount)),
        )
    except BonusError as exc:
        flash(request, exc.message, "bad")
        return RedirectResponse(target, status_code=303)
    flash(request, "Начисление отменено, баланс скорректирован")
    return RedirectResponse(target, status_code=303)


@router.post("/hr/settings/run-scheduled-accruals")
def settings_run_scheduled_accruals(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    csrf_token: str = Form(""),
):
    """Ручной запуск планировщика автоначислений (догон за сегодня)."""
    from bonus.accrual import run_scheduled_accruals

    try:
        guard_csrf(request, csrf_token)
        total, lock_acquired = run_scheduled_accruals()
        if not lock_acquired:
            flash(request, "Другой процесс уже выполняет автоначисление — повторите через минуту", "bad")
            return RedirectResponse("/hr/settings#accrual-diag", status_code=303)
        write_audit(
            db,
            actor=user,
            action=AuditAction.accrual_manual_run,
            summary=f"Ручной запуск автоначисления: {total} операций",
            target_type="accrual",
        )
    except BonusError as exc:
        flash(request, exc.message, "bad")
        return RedirectResponse("/hr/settings#accrual-diag", status_code=303)
    flash(request, f"Планировщик выполнен: {total} операций")
    return RedirectResponse("/hr/settings#accrual-diag", status_code=303)


@router.post("/hr/settings/repair-accrual-balances")
def settings_repair_accrual_balances(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    csrf_token: str = Form(""),
):
    """Восстанавливает нулевые недельные/дневные части после ошибочной отмены дубля."""
    from bonus.accrual_repair import repair_zero_after_duplicate_undo

    try:
        guard_csrf(request, csrf_token)
        result = repair_zero_after_duplicate_undo(db, user)
        write_audit(
            db,
            actor=user,
            action=AuditAction.accrual_balance_repair,
            summary=f"Восстановлено частей: {result.fixed}",
            target_type="accrual",
            detail=", ".join(result.markers)[:500],
        )
    except BonusError as exc:
        flash(request, exc.message, "bad")
        return RedirectResponse("/hr/settings#accrual-repair", status_code=303)
    flash(
        request,
        f"Восстановлено карт: {result.fixed}. Периоды: {', '.join(result.markers)}",
    )
    return RedirectResponse("/hr/settings#accrual-repair", status_code=303)


@router.get("/hr/export")
def export_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(*EXPORT_ROLES)),
):
    """Предпросмотр пакетной выгрузки ссылок на карты."""
    from bonus.export_mail import (
        build_preview,
        card_link,
        filters_query,
        ledger_filter_choices,
        load_export_rows,
        load_place_facets,
        parse_export_filters,
    )

    filters = _export_filters_from_request(request)
    base = public_base(request)
    rows = load_export_rows(db, filters, base_url=base)
    companies, restaurants = load_place_facets(db)
    preview = build_preview(
        rows,
        filters,
        company_options=companies,
        restaurant_options=restaurants,
    )
    query = filters_query(filters)
    return render(
        request,
        "hr_export.html",
        section="export",
        filters=filters,
        preview=preview,
        ledger_choices=ledger_filter_choices(),
        segments=list_segments(db),
        templates=list_templates(db),
        card_base=base,
        download_query=query,
        card_link=card_link,
        page_ids=[row.certificate_id for row in preview.page_rows],
        all_ids=[row.certificate_id for row in preview.rows],
    )


@router.get("/hr/export/download")
def export_download(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(*EXPORT_ROLES)),
    format: str = "zip",
):
    """Скачивает ZIP по группам или одну книгу Excel."""
    from bonus.export_mail import (
        build_workbook_bytes,
        build_zip_bytes,
        filters_query,
        group_rows,
        load_export_rows,
        parse_export_filters,
    )

    filters = _export_filters_from_request(request)
    base = public_base(request)
    rows = load_export_rows(db, filters, base_url=base)
    groups = group_rows(rows, filters.group_by)
    fmt = (format or "zip").strip().casefold()
    if fmt == "book":
        payload = build_workbook_bytes(
            groups,
            base_url=base,
            template=filters.message_template,
        )
        filename = "rassylka.xlsx"
        media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    else:
        payload = build_zip_bytes(
            groups,
            base_url=base,
            template=filters.message_template,
        )
        filename = "rassylka.zip"
        media = "application/zip"
        fmt = "zip"
    write_audit(
        db,
        actor=user,
        action=AuditAction.link_export,
        summary=f"Выгрузка ссылок: {len(rows)} карт, групп {len(groups)}, {fmt}",
        target_type="export",
        detail=filters_query(filters, extra={"format": fmt, "group_by": filters.group_by}),
    )
    return Response(
        content=payload,
        media_type=media,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/hr/export/mark")
def export_mark(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(*EXPORT_ROLES)),
    ids: str = Form(""),
    group_label: str = Form(""),
    csrf_token: str = Form(""),
):
    """Отмечает выбранные карты как отправленные."""
    from bonus.export_mail import mark_delivered

    try:
        guard_csrf(request, csrf_token)
        certificate_ids = _parse_id_list(ids)
        count = mark_delivered(db, certificate_ids, actor=user, group_label=group_label)
        write_audit(
            db,
            actor=user,
            action=AuditAction.link_delivery_mark,
            summary=f"Отмечено отправленных: {count}",
            target_type="export",
            detail=(group_label or "")[:400],
        )
    except BonusError as exc:
        return JSONResponse({"ok": False, "message": exc.message}, status_code=400)
    return JSONResponse({"ok": True, "count": count, "message": f"Отмечено: {count}"})


@router.post("/hr/export/unmark")
def export_unmark(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(*EXPORT_ROLES)),
    ids: str = Form(""),
    csrf_token: str = Form(""),
):
    """Снимает отметку рассылки с выбранных карт."""
    from bonus.export_mail import unmark_delivered

    try:
        guard_csrf(request, csrf_token)
        certificate_ids = _parse_id_list(ids)
        count = unmark_delivered(db, certificate_ids)
        write_audit(
            db,
            actor=user,
            action=AuditAction.link_delivery_mark,
            summary=f"Снята отметка рассылки: {count}",
            target_type="export",
        )
    except BonusError as exc:
        return JSONResponse({"ok": False, "message": exc.message}, status_code=400)
    return JSONResponse({"ok": True, "count": count, "message": f"Снято: {count}"})


def _render_settings(request: Request, db: Session, **extra):
    """Общий рендер страницы Настройки (кошельки, импорты, Sheets)."""
    from bonus.accrual_diag import daily_accrual_diagnostic
    from bonus.debit_lock import (
        debit_lock_status_label,
        format_msk_datetime_local,
        parse_id_csv,
    )
    from bonus.login_guard import list_blocked_attempts
    from bonus.sheets_queue import queue_stats
    from bonus.sheets_sync import sheets_credentials_error
    from bonus.wallet_provider import wallet_provider_diagnostics

    settings_row = get_app_settings(db)
    return render(
        request,
        "hr_settings.html",
        section="settings",
        wallet_buttons_enabled=wallet_buttons_enabled(db),
        wallet_pilot_enabled=wallet_access_controls_enabled(db),
        app_settings=settings_row,
        debit_lock_status=debit_lock_status_label(db),
        debit_lock_starts_local=format_msk_datetime_local(
            getattr(settings_row, "debit_lock_starts_at", None)
        ),
        debit_lock_ends_local=format_msk_datetime_local(
            getattr(settings_row, "debit_lock_ends_at", None)
        ),
        debit_lock_template_ids=set(
            parse_id_csv(getattr(settings_row, "debit_lock_template_ids", "") or "")
        ),
        debit_lock_segment_ids=set(
            parse_id_csv(getattr(settings_row, "debit_lock_segment_ids", "") or "")
        ),
        debit_lock_templates=list_templates(db, active_only=False),
        debit_lock_segments=list_segments(db, active_only=False),
        sheets_queue=queue_stats(db),
        sheets_credentials_error=sheets_credentials_error(),
        blocked_logins=list_blocked_attempts(db),
        accrual_diag=daily_accrual_diagnostic(db),
        wallet_provider_diag=wallet_provider_diagnostics(db),
        admin_gate_enabled=bool(getattr(settings_row, "admin_gate_enabled", False)),
        admin_gate_url=_admin_gate_url(request),
        kassy_cut_enabled=bool(getattr(settings_row, "kassy_cut_enabled", False)),
        **extra,
    )


def _admin_gate_url(request: Request) -> str:
    """Ссылка входа с датой для страницы настроек."""
    from bonus.admin_gate import gate_url
    from bonus.http import public_base

    return gate_url(public_base(request))


def _export_filters_from_request(request: Request):
    """Читает мультивыбор фильтров рассылки из query."""
    from bonus.export_mail import parse_export_filters

    params = request.query_params
    page_raw = params.get("page") or "1"
    try:
        page = int(page_raw)
    except ValueError:
        page = 1
    return parse_export_filters(
        ledger=list(params.getlist("ledger")),
        segment=list(params.getlist("segment")),
        company=list(params.getlist("company")),
        restaurant=list(params.getlist("restaurant")),
        template=list(params.getlist("template")),
        card_status=params.get("card_status") or "active",
        delivery=params.get("delivery") or "undelivered",
        issued_from=params.get("issued_from") or "",
        issued_to=params.get("issued_to") or "",
        expires_from=params.get("expires_from") or "",
        expires_to=params.get("expires_to") or "",
        q=params.get("q") or "",
        group_by=params.get("group_by") or "restaurant",
        page=page,
        tpl=params.get("tpl") or "",
    )


@router.get("/hr/employee-cards")
def employee_cards_import_redirect(
    user: User = Depends(require(Role.admin, Role.hr, Role.hrd)),
):
    """Старый URL — импорт сотрудников перенесён в Настройки."""
    return RedirectResponse("/hr/settings#mass-import", status_code=303)


@router.get("/hr/settings/employee-import/sample.xlsx")
def settings_employee_import_sample(
    user: User = Depends(require(Role.admin)),
):
    """Шаблон Excel для массовой загрузки карт сотрудников."""
    from bonus.employee_import import build_sample_workbook

    return Response(
        content=build_sample_workbook(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": 'attachment; filename="employee_cards_sample.xlsx"'
        },
    )


@router.post("/hr/settings/employee-preview")
async def settings_employee_preview(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    table: UploadFile = File(...),
    csrf_token: str = Form(""),
):
    """Шаг 1: предпросмотр карт сотрудников без записи в БД."""
    from bonus.employee_import import preview_employee_workbook

    try:
        guard_csrf(request, csrf_token)
        payload = await table.read()
        preview = preview_employee_workbook(
            db,
            filename=table.filename or "upload.xlsx",
            payload=payload,
        )
    except BonusError as exc:
        flash(request, exc.message, "bad")
        return RedirectResponse("/hr/settings#mass-import", status_code=303)
    return _render_settings(request, db, preview=preview)


@router.post("/hr/settings/employee-commit")
def settings_employee_commit(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    batch_id: str = Form(""),
    create_duplicates: str = Form("0"),
    csrf_token: str = Form(""),
):
    """Шаг 2: выпуск карт сотрудников по предпросмотру."""
    from bonus.employee_import import (
        build_employee_import_report,
        commit_employee_import,
        save_employee_import_report,
    )

    try:
        guard_csrf(request, csrf_token)
        results, issued_ids = commit_employee_import(
            db,
            batch_id=batch_id.strip(),
            actor=user,
            base_url=public_base(request),
            create_duplicates=create_duplicates == "1",
        )
    except BonusError as exc:
        flash(request, exc.message, "bad")
        return RedirectResponse("/hr/settings#mass-import", status_code=303)
    queued = enqueue_certificates_for_sheets(db, issued_ids) if issued_ids else 0
    created = sum(1 for row in results if row.status == "создана")
    skipped = sum(1 for row in results if row.status == "пропущена")
    failed = sum(1 for row in results if row.status == "ошибка")
    report_id = save_employee_import_report(
        batch_id.strip() or "report",
        build_employee_import_report(results),
    )
    write_audit(
        db,
        actor=user,
        action=AuditAction.import_rows,
        summary=(
            f"Карты сотрудников batch={batch_id}: создано {created}, "
            f"пропущено {skipped}, ошибок {failed}; Sheets +{queued}"
        ),
        target_type="employee_import",
        detail=batch_id.strip(),
    )
    return _render_settings(
        request,
        db,
        result_rows=results,
        result_created=created,
        result_skipped=skipped,
        result_failed=failed,
        result_queued=queued,
        report_id=report_id,
    )


@router.get("/hr/settings/cards-export.xlsx")
def settings_cards_export(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
):
    """Полная выгрузка всех карт в Excel."""
    from bonus.cards_export import build_all_cards_workbook, export_filename

    from sqlalchemy import func, select

    from bonus.models import Certificate

    base = public_base(request)
    total = db.scalar(
        select(func.count())
        .select_from(Certificate)
        .where(Certificate.is_deleted.is_(False))
    ) or 0
    payload = build_all_cards_workbook(db, base_url=base)
    write_audit(
        db,
        actor=user,
        action=AuditAction.link_export,
        summary=f"Полная выгрузка карт: {total} шт.",
        target_type="cards_export",
    )
    return Response(
        content=payload,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{export_filename()}"'},
    )


@router.get("/hr/settings/birthday-import/sample.xlsx")
def settings_birthday_import_sample(
    user: User = Depends(require(Role.admin)),
):
    """Шаблон Excel для массовой загрузки карт на день рождения."""
    from bonus.birthday_import import build_sample_workbook

    return Response(
        content=build_sample_workbook(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": 'attachment; filename="birthday_cards_sample.xlsx"'
        },
    )


@router.post("/hr/settings/birthday-preview")
async def settings_birthday_preview(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    table: UploadFile = File(...),
    csrf_token: str = Form(""),
):
    """Предпросмотр карт на ДР без записи в БД."""
    from bonus.birthday_import import preview_birthday_workbook

    try:
        guard_csrf(request, csrf_token)
        payload = await table.read()
        preview = preview_birthday_workbook(
            db,
            filename=table.filename or "upload.xlsx",
            payload=payload,
        )
    except BonusError as exc:
        flash(request, exc.message, "bad")
        return RedirectResponse("/hr/settings#mass-import", status_code=303)
    return _render_settings(request, db, birthday_preview=preview)


@router.post("/hr/settings/birthday-commit")
def settings_birthday_commit(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    batch_id: str = Form(""),
    create_duplicates: str = Form("0"),
    csrf_token: str = Form(""),
):
    """Выпуск карт на ДР по предпросмотру."""
    from bonus.birthday_import import (
        build_birthday_import_report,
        commit_birthday_import,
        save_birthday_import_report,
    )

    try:
        guard_csrf(request, csrf_token)
        results, issued_ids = commit_birthday_import(
            db,
            batch_id=batch_id.strip(),
            actor=user,
            base_url=public_base(request),
            create_duplicates=create_duplicates == "1",
        )
    except BonusError as exc:
        flash(request, exc.message, "bad")
        return RedirectResponse("/hr/settings#mass-import", status_code=303)
    queued = enqueue_certificates_for_sheets(db, issued_ids) if issued_ids else 0
    created = sum(1 for row in results if row.status == "создана")
    skipped = sum(1 for row in results if row.status == "пропущена")
    failed = sum(1 for row in results if row.status == "ошибка")
    report_id = save_birthday_import_report(
        batch_id.strip() or "birthday",
        build_birthday_import_report(results),
    )
    write_audit(
        db,
        actor=user,
        action=AuditAction.import_rows,
        summary=(
            f"Карты на ДР batch={batch_id}: создано {created}, "
            f"пропущено {skipped}, ошибок {failed}; Sheets +{queued}"
        ),
        target_type="birthday_import",
        detail=batch_id.strip(),
    )
    return _render_settings(
        request,
        db,
        birthday_result_rows=results,
        birthday_result_created=created,
        birthday_result_skipped=skipped,
        birthday_result_failed=failed,
        birthday_result_queued=queued,
        birthday_report_id=report_id,
    )


@router.get("/hr/settings/birthday-report/{report_id}.xlsx")
def settings_birthday_report(
    report_id: str,
    user: User = Depends(require(Role.admin)),
):
    """Скачивание отчёта по созданным картам на ДР."""
    from bonus.birthday_import import load_birthday_import_report

    try:
        payload = load_birthday_import_report(report_id)
    except BonusError as exc:
        return Response(exc.message, status_code=404)
    return Response(
        content=payload,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": 'attachment; filename="birthday_cards_report.xlsx"'
        },
    )


@router.get("/hr/settings/barter-import/sample.xlsx")
def settings_barter_import_sample(
    user: User = Depends(require(Role.admin)),
):
    """Шаблон Excel для массовой загрузки бартерных карт."""
    from bonus.barter_import import build_sample_workbook

    return Response(
        content=build_sample_workbook(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": 'attachment; filename="barter_cards_sample.xlsx"'
        },
    )


@router.post("/hr/settings/barter-preview")
async def settings_barter_preview(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    table: UploadFile = File(...),
    csrf_token: str = Form(""),
):
    """Предпросмотр бартерных карт без записи в БД."""
    from bonus.barter_import import preview_barter_workbook

    try:
        guard_csrf(request, csrf_token)
        payload = await table.read()
        preview = preview_barter_workbook(
            db,
            filename=table.filename or "upload.xlsx",
            payload=payload,
        )
    except BonusError as exc:
        flash(request, exc.message, "bad")
        return RedirectResponse("/hr/settings#mass-import", status_code=303)
    return _render_settings(request, db, barter_preview=preview)


@router.post("/hr/settings/barter-commit")
def settings_barter_commit(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    batch_id: str = Form(""),
    create_duplicates: str = Form("0"),
    csrf_token: str = Form(""),
):
    """Выпуск бартерных карт по предпросмотру."""
    from bonus.barter_import import (
        build_barter_import_report,
        commit_barter_import,
        save_barter_import_report,
    )

    try:
        guard_csrf(request, csrf_token)
        results, issued_ids = commit_barter_import(
            db,
            batch_id=batch_id.strip(),
            actor=user,
            base_url=public_base(request),
            create_duplicates=create_duplicates == "1",
        )
    except BonusError as exc:
        flash(request, exc.message, "bad")
        return RedirectResponse("/hr/settings#mass-import", status_code=303)
    queued = enqueue_certificates_for_sheets(db, issued_ids) if issued_ids else 0
    created = sum(1 for row in results if row.status == "создана")
    skipped = sum(1 for row in results if row.status == "пропущена")
    failed = sum(1 for row in results if row.status == "ошибка")
    report_id = save_barter_import_report(
        batch_id.strip() or "barter",
        build_barter_import_report(results),
    )
    write_audit(
        db,
        actor=user,
        action=AuditAction.import_rows,
        summary=(
            f"Карты бартера batch={batch_id}: создано {created}, "
            f"пропущено {skipped}, ошибок {failed}; Sheets +{queued}"
        ),
        target_type="barter_import",
        detail=batch_id.strip(),
    )
    return _render_settings(
        request,
        db,
        barter_result_rows=results,
        barter_result_created=created,
        barter_result_skipped=skipped,
        barter_result_failed=failed,
        barter_result_queued=queued,
        barter_report_id=report_id,
    )


@router.get("/hr/settings/barter-report/{report_id}.xlsx")
def settings_barter_report(
    report_id: str,
    user: User = Depends(require(Role.admin)),
):
    """Скачивание отчёта по созданным бартерным картам."""
    from bonus.barter_import import load_barter_import_report

    try:
        payload = load_barter_import_report(report_id)
    except BonusError as exc:
        return Response(exc.message, status_code=404)
    return Response(
        content=payload,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": 'attachment; filename="barter_cards_report.xlsx"'
        },
    )


@router.get("/hr/settings/employee-report/{report_id}.xlsx")
def settings_employee_report(
    report_id: str,
    user: User = Depends(require(Role.admin)),
):
    """Скачивание отчёта загрузки карт сотрудников."""
    from bonus.employee_import import load_employee_import_report

    try:
        payload = load_employee_import_report(report_id)
    except BonusError as exc:
        return Response(exc.message, status_code=404)
    return Response(
        content=payload,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": 'attachment; filename="employee_cards_report.xlsx"'
        },
    )


@router.get("/hr/settings/spasibo-connect/sample.xlsx")
def settings_spasibo_connect_sample(
    user: User = Depends(require(Role.admin)),
):
    """Пример таблицы коннекта «Спасибо»."""
    from bonus.spasibo_connect import build_sample_workbook

    return Response(
        content=build_sample_workbook(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": 'attachment; filename="spasibo_connect_sample.xlsx"'
        },
    )


@router.post("/hr/settings/spasibo-preview")
async def settings_spasibo_preview(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    table: UploadFile = File(...),
    csrf_token: str = Form(""),
):
    """Шаг 1: предпросмотр коннекта «Спасибо» без записи в БД."""
    from bonus.spasibo_connect import preview_spasibo_workbook

    try:
        guard_csrf(request, csrf_token)
        payload = await table.read()
        preview = preview_spasibo_workbook(
            db,
            filename=table.filename or "upload.xlsx",
            payload=payload,
        )
    except BonusError as exc:
        return _render_settings(request, db, spasibo_upload_error=exc.message)
    except Exception:
        return _render_settings(
            request,
            db,
            spasibo_upload_error="Не удалось разобрать файл. Проверьте .xlsx и заголовки.",
        )
    return _render_settings(request, db, spasibo_preview=preview)


@router.post("/hr/settings/spasibo-commit")
def settings_spasibo_commit(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(Role.admin)),
    batch_id: str = Form(""),
    apply_duplicates: str = Form("0"),
    replace_conflicts: str = Form("0"),
    csrf_token: str = Form(""),
):
    """Шаг 2: привязка ID Спасибо к картам Teams."""
    from bonus.spasibo_connect import (
        build_spasibo_connect_report,
        commit_spasibo_connect,
        save_spasibo_connect_report,
    )

    try:
        guard_csrf(request, csrf_token)
        results = commit_spasibo_connect(
            db,
            batch_id=batch_id.strip(),
            base_url=public_base(request),
            apply_duplicates=apply_duplicates == "1",
            replace_conflicts=replace_conflicts == "1",
        )
    except BonusError as exc:
        flash(request, exc.message, "bad")
        return RedirectResponse("/hr/settings#mass-import", status_code=303)
    linked = sum(1 for row in results if row.status in {"привязано", "обновлено"})
    skipped = sum(1 for row in results if row.status == "пропущена")
    failed = sum(1 for row in results if row.status == "ошибка")
    report_id = save_spasibo_connect_report(
        batch_id.strip() or "report",
        build_spasibo_connect_report(results),
    )
    write_audit(
        db,
        actor=user,
        action=AuditAction.import_rows,
        summary=(
            f"Коннект Спасибо batch={batch_id}: привязано {linked}, "
            f"пропущено {skipped}, ошибок {failed}"
        ),
        target_type="spasibo_connect",
        detail=batch_id.strip(),
    )
    return _render_settings(
        request,
        db,
        spasibo_result_rows=results,
        spasibo_result_linked=linked,
        spasibo_result_skipped=skipped,
        spasibo_result_failed=failed,
        spasibo_report_id=report_id,
    )


@router.get("/hr/settings/spasibo-report/{report_id}.xlsx")
def settings_spasibo_report(
    report_id: str,
    user: User = Depends(require(Role.admin)),
):
    """Скачивание отчёта коннекта «Спасибо»."""
    from bonus.spasibo_connect import load_spasibo_connect_report

    try:
        payload = load_spasibo_connect_report(report_id)
    except BonusError as exc:
        return Response(exc.message, status_code=404)
    return Response(
        content=payload,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": 'attachment; filename="spasibo_connect_report.xlsx"'
        },
    )


@router.get("/hr/import")
def import_form(request: Request, user: User = Depends(require(Role.admin, Role.hr, Role.hrd))):
    """Старый раздел импорта — перенесён в Настройки."""
    if user.role == Role.admin:
        return RedirectResponse("/hr/settings", status_code=303)
    flash(request, "Импорт сертификатов перенесён в Настройки (только admin).", "bad")
    return RedirectResponse("/hr", status_code=303)


@router.post("/hr/import")
def import_submit_redirect(
    request: Request,
    user: User = Depends(require(Role.admin, Role.hr, Role.hrd)),
):
    """POST на старый импорт тоже ведёт в Настройки."""
    return import_form(request, user)


@router.get("/hr/import/sample.xlsx")
def sample_xlsx(user: User = Depends(require(Role.admin))):
    """Пример таблицы Excel — скачивать из Настроек."""
    return RedirectResponse("/hr/settings", status_code=303)


@router.get("/hr/import/sample.csv")
def sample_csv(user: User = Depends(require(Role.admin))):
    """Старый адрес примера — в Настройки."""
    return RedirectResponse("/hr/settings", status_code=303)


@router.get("/hr/staff")
def staff_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(*STAFF_ROLES)),
    q: str = "",
    edit: int = 0,
):
    """Создание и правка доступов сотрудников — только admin и HRD."""
    return render(
        request,
        "hr_staff.html",
        section="staff",
        staff=list_staff(db, q),
        query=q,
        edit_id=edit,
        role_label=role_label,
    )


@router.post("/hr/staff")
def staff_submit(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(*STAFF_ROLES)),
    first_name: str = Form(""),
    last_name: str = Form(""),
    phone: str = Form(""),
    password: str = Form(""),
    role: str = Form("manager"),
    restaurant: str = Form(""),
    csrf_token: str = Form(""),
):
    """Создаёт вход для управляющего, HR или HRD."""
    try:
        guard_csrf(request, csrf_token)
        created, plain = create_staff(
            db,
            first_name=first_name,
            last_name=last_name,
            phone=phone,
            password=password,
            role=parse_staff_role(role),
            restaurant=restaurant,
        )
        write_audit(
            db,
            actor=user,
            action=AuditAction.staff_create,
            summary=f"Создан доступ {created.full_name} · {role_label(created.role)}",
            target_type="user",
            target_id=created.id,
            detail=created.login,
        )
    except BonusError as exc:
        flash(request, exc.message, "bad")
        return RedirectResponse("/hr/staff", status_code=303)
    flash(request, f"Доступ для {created.full_name} создан · логин {created.login}")
    flash(request, plain, "secret")
    return RedirectResponse("/hr/staff", status_code=303)


@router.post("/hr/staff/{user_id}")
def staff_update(
    user_id: int,
    request: Request,
    db: Session = Depends(get_db),
    actor: User = Depends(require(*STAFF_ROLES)),
    first_name: str = Form(""),
    last_name: str = Form(""),
    phone: str = Form(""),
    password: str = Form(""),
    role: str = Form("manager"),
    restaurant: str = Form(""),
    login: str = Form(""),
    q: str = Form(""),
    csrf_token: str = Form(""),
):
    """Сохраняет изменения доступа."""
    person = db.get(User, user_id)
    try:
        guard_csrf(request, csrf_token)
        if person is None or person.role == Role.employee:
            raise BonusError("Пользователь не найден")
        updated = update_staff(
            db,
            person,
            first_name=first_name,
            last_name=last_name,
            phone=phone,
            role=parse_staff_role(role),
            restaurant=restaurant,
            login=login,
            password=password,
        )
        write_audit(
            db,
            actor=actor,
            action=AuditAction.staff_update,
            summary=f"Изменён доступ {updated.full_name} · {role_label(updated.role)}",
            target_type="user",
            target_id=updated.id,
            detail=updated.login,
        )
    except BonusError as exc:
        flash(request, exc.message, "bad")
        return RedirectResponse(_staff_redirect(q, user_id), status_code=303)
    flash(request, "Данные доступа сохранены")
    if password.strip():
        flash(request, password.strip(), "secret")
    return RedirectResponse(_staff_redirect(q), status_code=303)


@router.post("/hr/staff/{user_id}/active")
def staff_active(
    user_id: int,
    request: Request,
    db: Session = Depends(get_db),
    actor: User = Depends(require(*STAFF_ROLES)),
    active: str = Form("0"),
    q: str = Form(""),
    csrf_token: str = Form(""),
):
    """Включает или отключает вход."""
    person = db.get(User, user_id)
    try:
        guard_csrf(request, csrf_token)
        if person is None or person.role == Role.employee:
            raise BonusError("Пользователь не найден")
        enabled = active == "1"
        set_user_active(db, person, enabled)
        write_audit(
            db,
            actor=actor,
            action=AuditAction.staff_active,
            summary=(
                f"{'Включён' if enabled else 'Отключён'} доступ {person.full_name}"
            ),
            target_type="user",
            target_id=person.id,
            detail=person.login,
        )
    except BonusError as exc:
        flash(request, exc.message, "bad")
    else:
        flash(request, "Доступ обновлён")
    return RedirectResponse(_staff_redirect(q), status_code=303)


@router.get("/hr/audit")
def audit_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require(*AUDIT_ROLES)),
    q: str = "",
    action: str = "all",
):
    """Журнал действий сотрудников для admin и HRD."""
    from urllib.parse import urlencode

    action_key = normalize_audit_action_filter(action)
    export_query = ""
    if (q or "").strip() or action_key != "all":
        export_query = urlencode({"q": q, "action": action_key})
    return render(
        request,
        "hr_audit.html",
        section="audit",
        rows=list_audit(db, query=q, action_filter=action_key),
        query=q,
        action_filter=action_key,
        action_options=audit_action_choices(),
        export_query=export_query,
    )


@router.get("/hr/audit/export.xlsx")
def audit_export(
    db: Session = Depends(get_db),
    user: User = Depends(require(*AUDIT_ROLES)),
    q: str = "",
    action: str = "all",
):
    """Выгрузка раздела «Контроль» в Excel."""
    from bonus.journal_export import audit_export_filename, build_audit_workbook

    action_key = normalize_audit_action_filter(action)
    payload = build_audit_workbook(db, query=q, action_filter=action_key)
    write_audit(
        db,
        actor=user,
        action=AuditAction.link_export,
        summary=f"Выгрузка контроля: фильтр «{action_key}»",
        target_type="audit_export",
        detail=(q or "").strip()[:400],
    )
    return Response(
        content=payload,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{audit_export_filename()}"'},
    )


def _staff_redirect(query: str = "", edit_id: int = 0) -> str:
    """Возвращает на список доступа с поиском и открытой карточкой правки."""
    from urllib.parse import urlencode

    params: dict[str, str] = {}
    cleaned = query.strip()
    if cleaned:
        params["q"] = cleaned
    if edit_id > 0:
        params["edit"] = str(edit_id)
    if not params:
        return "/hr/staff"
    return f"/hr/staff?{urlencode(params)}"


def _issue_part_drafts(
    db: Session,
    form,
    *,
    segment_id: int,
    template: CardTemplate | None,
    nominal: str,
) -> tuple[list, Segment, str]:
    """Собирает PartDraft для одиночного или комбинированного выпуска."""
    from bonus.parts import PartDraft

    is_combo = (
        template is not None
        and template.segment_id
        and template.segment2_id
        and template.segment_id != template.segment2_id
    )
    if is_combo:
        assert template is not None
        segments = [
            resolve_segment(db, template.segment_id),
            resolve_segment(db, template.segment2_id),
        ]
        drafts: list[PartDraft] = []
        primary = segments[0]
        # Дни использования комбо = дни основной (первой) части, напр. карты сотрудника.
        primary_use_days = normalize_days(
            form.getlist(f"use_days_{primary.id}"),
            default=primary.use_days or ALL_DAYS,
        )
        for index, segment in enumerate(segments, start=1):
            raw = form.get(f"nominal_{segment.id}") or form.get(f"nominal_part_{index}")
            value = optional_money(str(raw or ""))
            if value is None or value < 0:
                continue
            accrual_days = _issue_accrual_days(
                segment, form.getlist(f"accrual_days_{segment.id}")
            )
            drafts.append(
                PartDraft(
                    segment_id=segment.id,
                    nominal=value,
                    use_days=primary_use_days,
                    accrual_days=accrual_days,
                    sort_order=index,
                )
            )
        if len(drafts) < 2:
            raise BonusError("Укажите номинал для обоих сегментов шаблона")
        names = " + ".join(item.name for item in segments)
        return drafts, segments[0], names

    segment = resolve_segment(db, segment_id)
    use_days = normalize_days(form.getlist("use_days"), default=segment.use_days or ALL_DAYS)
    accrual_days = _issue_accrual_days(segment, form.getlist("accrual_days"))
    nominal_value = optional_money(nominal)
    if nominal_value is None:
        raise BonusError("Укажите номинал")
    return (
        [
            PartDraft(
                segment_id=segment.id,
                nominal=nominal_value,
                use_days=use_days,
                accrual_days=accrual_days,
                sort_order=1,
            )
        ],
        segment,
        segment.name,
    )


def _issue_accrual_days(segment: Segment, raw: object) -> str:
    """Дни начисления (daily) или день сгорания (weekly) при выпуске."""
    if segment.accrual_period == AccrualPeriod.weekly:
        return normalize_single_weekday(
            raw, default=segment.accrual_days or "5"
        )
    return normalize_days(raw, default=segment.accrual_days or WEEKDAYS)


def _certificate_or_redirect(db: Session, request: Request, certificate_id: int):
    from bonus.models import Certificate

    found = db.get(Certificate, certificate_id)
    if found is None:
        flash(request, "Сертификат не найден", "bad")
        return None
    return found


def _expires(raw: str):
    try:
        return parse_date(raw)
    except MoneyError as exc:
        raise BonusError(exc.message) from exc


def _parse_id_list(raw: str) -> list[int]:
    """Разбирает id через запятую, пробел или перенос — как в сводке."""
    return _parse_certificate_id_list(raw)


def _extend_label(days: int) -> str:
    """Человекочитаемый срок: дни / месяцы / годы (360 дн. = 1 год)."""
    if days >= 360 and days % 360 == 0:
        years = days // 360
        return f"{years} г."
    if days >= 30 and days % 30 == 0:
        months = days // 30
        return f"{months} мес."
    return f"{days} дн."


def _partner_keys_from_form(form: object) -> list[str]:
    """Чекбоксы партнёров из формы шаблона; только ключи из каталога."""
    allowed = {
        partner_place_key(city.city, place.name)
        for city in partner_cities()
        for place in city.places
    }
    getlist = getattr(form, "getlist", None)
    raw_values = getlist("partner_key") if callable(getlist) else []
    result: list[str] = []
    seen: set[str] = set()
    for raw in raw_values:
        key = str(raw or "").strip()
        if not key or key not in allowed or key in seen:
            continue
        seen.add(key)
        result.append(key)
    return result


def _discount(raw: str) -> int:
    cleaned = raw.strip().replace("%", "")
    if cleaned == "":
        return 0
    try:
        return normalize_discount(int(cleaned))
    except ValueError as exc:
        raise BonusError("Процент — целое число от 0 до 100") from exc


def _import_row(
    db: Session,
    actor: User,
    row,
    base_url: str,
    template_id: int | None,
    *,
    sync_external: bool = True,
) -> ImportRowResult:
    """Выпускает одну строку импорта (общий шаблон или из колонки «Шаблон баннера»)."""
    if row.draft is None:
        return ImportRowResult(row_number=row.row_number, ok=False, message=row.error)
    try:
        from bonus.ledger import ledger_needs_birth_date, parse_ledger_sheet
        from bonus.models import CardTemplate

        draft0 = row.draft
        if not (draft0.company or "").strip():
            raise BonusError("Укажите ООО")
        if not (draft0.department or "").strip():
            raise BonusError("Укажите ресторан или офис")
        if not (draft0.job_title or "").strip():
            raise BonusError("Укажите должность")
        try:
            sheet = parse_ledger_sheet(draft0.ledger_sheet or "employee")
        except ValueError as exc:
            raise BonusError(str(exc)) from exc
        if ledger_needs_birth_date(sheet) and draft0.birth_date is None:
            raise BonusError("Укажите дату рождения")
        segment_id = _segment_id_by_name(db, draft0.segment_name)
        resolved_template_id = template_id
        color = draft0.color or "#00A8A8"
        discount = draft0.discount_percent
        one_shot = draft0.single_use
        if resolved_template_id is None and (draft0.template_name or "").strip():
            resolved_template_id = _template_id_by_name(db, draft0.template_name)
        if segment_id is not None:
            segment = db.get(Segment, segment_id)
            if segment is not None:
                if discount == 0 and segment.discount_percent:
                    discount = segment.discount_percent
                one_shot = segment.single_use or one_shot
                if segment.requires_expiry and draft0.expires_on is None:
                    raise BonusError("Укажите срок действия для этого сегмента")
        if resolved_template_id is not None:
            template = db.get(CardTemplate, resolved_template_id)
            if template is not None:
                if template.color:
                    color = template.color
                if discount == 0 and template.discount_percent:
                    discount = template.discount_percent
        draft = replace(
            draft0,
            segment_id=segment_id,
            template_id=resolved_template_id,
            discount_percent=discount,
            single_use=one_shot or ledger_is_single_use(sheet),
            color=normalize_color(color),
            ledger_sheet=sheet.value,
        )
        issued = issue_certificate(db, draft, actor, sync_external=sync_external)
    except BonusError as exc:
        db.rollback()
        return ImportRowResult(row_number=row.row_number, ok=False, message=exc.message)
    return ImportRowResult(
        row_number=row.row_number,
        ok=True,
        message="Выписан",
        login=issued.user.login,
        public_number=issued.certificate.public_number,
        link=f"{base_url}/c/{issued.certificate.token}",
        certificate_id=issued.certificate.id,
    )


def _segment_id_by_name(db: Session, name: str) -> int | None:
    cleaned = " ".join(name.split())
    if cleaned == "":
        raise BonusError("Укажите сегмент")
    found = db.scalar(select(Segment).where(Segment.name == cleaned))
    if found is None:
        found = db.scalar(select(Segment).where(Segment.name.ilike(cleaned)))
    if found is None:
        raise BonusError(f"Сегмент «{cleaned}» не найден")
    if not found.is_active:
        raise BonusError(f"Сегмент «{cleaned}» скрыт")
    return found.id


def _template_id_by_name(db: Session, name: str) -> int | None:
    from bonus.models import CardTemplate

    cleaned = " ".join(name.split())
    if cleaned == "":
        return None
    found = db.scalar(
        select(CardTemplate).where(CardTemplate.name == cleaned, CardTemplate.is_active.is_(True))
    )
    if found is None:
        found = db.scalar(
            select(CardTemplate).where(
                CardTemplate.name.ilike(cleaned),
                CardTemplate.is_active.is_(True),
            )
        )
    if found is None:
        raise BonusError(f"Шаблон «{cleaned}» не найден")
    return found.id
