"""Справочники коммерции: точки продаж (ресторан→ООО) и шаблоны."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from bonus.commercial_models import CommercialTemplate
from bonus.iiko_monitor import normalize_restaurant
from bonus.models import IikoExpectedRestaurant, IikoTerminal
from bonus.services import BonusError


@dataclass(frozen=True)
class SalesPointView:
    """Точка продаж для UI и API."""

    id: int
    name: str
    company: str


@dataclass(frozen=True)
class CommercialTemplateView:
    """Шаблон продажи для админки и кассы."""

    id: int
    name: str
    is_active: bool
    card_template_id: int | None
    default_nominal_minor: int
    min_nominal_minor: int
    max_nominal_minor: int
    service_product_name: str
    allowed_restaurants: tuple[str, ...]


def list_sales_points(db: Session) -> list[SalesPointView]:
    """Справочник ресторанов с ООО; дополняет именами с heartbeat касс."""
    rows = list(db.scalars(select(IikoExpectedRestaurant)).all())
    by_norm = {normalize_restaurant(row.name): row for row in rows}
    created_any = False
    for terminal in db.scalars(select(IikoTerminal)).all():
        name = (terminal.restaurant or "").strip()
        if not name:
            continue
        key = normalize_restaurant(name)
        if key in by_norm:
            continue
        created = IikoExpectedRestaurant(name=name[:200], company="")
        db.add(created)
        by_norm[key] = created
        created_any = True
    if created_any:
        db.commit()
    rows = list(
        db.scalars(select(IikoExpectedRestaurant).order_by(IikoExpectedRestaurant.name)).all()
    )
    return [SalesPointView(id=row.id, name=row.name, company=row.company or "") for row in rows]


def upsert_sales_point(db: Session, *, name: str, company: str) -> SalesPointView:
    """Создаёт или обновляет точку: имя ресторана и ООО."""
    cleaned_name = " ".join((name or "").split())
    if not cleaned_name:
        raise BonusError("Укажите название ресторана")
    cleaned_company = " ".join((company or "").split())[:200]
    key = normalize_restaurant(cleaned_name)
    existing = None
    for row in db.scalars(select(IikoExpectedRestaurant)).all():
        if normalize_restaurant(row.name) == key:
            existing = row
            break
    if existing is None:
        existing = IikoExpectedRestaurant(name=cleaned_name[:200], company=cleaned_company)
        db.add(existing)
    else:
        existing.name = cleaned_name[:200]
        existing.company = cleaned_company
    db.commit()
    db.refresh(existing)
    return SalesPointView(id=existing.id, name=existing.name, company=existing.company or "")


def company_for_restaurant(db: Session, restaurant: str) -> str:
    """ООО эмитента по имени ресторана; пусто если не задано."""
    key = normalize_restaurant(restaurant)
    if not key:
        return ""
    for row in db.scalars(select(IikoExpectedRestaurant)).all():
        if normalize_restaurant(row.name) == key:
            return (row.company or "").strip()
    return ""


def require_company_for_restaurant(db: Session, restaurant: str) -> str:
    """ООО обязательно; иначе понятная ошибка для кассы."""
    company = company_for_restaurant(db, restaurant)
    place = " ".join((restaurant or "").split()) or "—"
    if not company:
        raise BonusError(f"Для ресторана «{place}» не задано ООО в справочнике точек")
    return company


def parse_restaurants_json(raw: str) -> list[str]:
    """Разбирает JSON-список ресторанов шаблона."""
    text = (raw or "").strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise BonusError("Список ресторанов шаблона повреждён") from exc
    if not isinstance(data, list):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in data:
        name = " ".join(str(item or "").split())
        if not name:
            continue
        key = normalize_restaurant(name)
        if key in seen:
            continue
        seen.add(key)
        result.append(name[:200])
    return result


def dump_restaurants_json(names: list[str]) -> str:
    """Сериализует список ресторанов в JSON."""
    cleaned = parse_restaurants_json(json.dumps(names, ensure_ascii=False))
    return json.dumps(cleaned, ensure_ascii=False)


def template_allows_restaurant(template: CommercialTemplate, restaurant: str) -> bool:
    """Разрешён ли шаблон на точке (явный список обязателен)."""
    allowed = parse_restaurants_json(template.allowed_restaurants_json)
    if not allowed:
        return False
    key = normalize_restaurant(restaurant)
    return any(normalize_restaurant(name) == key for name in allowed)


def _template_view(row: CommercialTemplate) -> CommercialTemplateView:
    return CommercialTemplateView(
        id=row.id,
        name=row.name,
        is_active=bool(row.is_active),
        card_template_id=row.card_template_id,
        default_nominal_minor=int(row.default_nominal_minor or 0),
        min_nominal_minor=int(row.min_nominal_minor or 0),
        max_nominal_minor=int(row.max_nominal_minor or 0),
        service_product_name=(row.service_product_name or "").strip()
        or "Подарочный сертификат Teams Bonus",
        allowed_restaurants=tuple(parse_restaurants_json(row.allowed_restaurants_json)),
    )


def list_commercial_templates(
    db: Session,
    *,
    active_only: bool = False,
    restaurant: str = "",
) -> list[CommercialTemplateView]:
    """Список шаблонов; опционально только активные и для ресторана."""
    rows = list(
        db.scalars(select(CommercialTemplate).order_by(CommercialTemplate.name, CommercialTemplate.id)).all()
    )
    result: list[CommercialTemplateView] = []
    for row in rows:
        if active_only and not row.is_active:
            continue
        if restaurant.strip() and not template_allows_restaurant(row, restaurant):
            continue
        result.append(_template_view(row))
    return result


def get_commercial_template(db: Session, template_id: int) -> CommercialTemplate:
    """Шаблон по id или ошибка."""
    row = db.get(CommercialTemplate, template_id)
    if row is None:
        raise BonusError("Коммерческий шаблон не найден")
    return row


def save_commercial_template(
    db: Session,
    *,
    template_id: int | None,
    name: str,
    is_active: bool,
    card_template_id: int | None,
    default_nominal_minor: int,
    min_nominal_minor: int,
    max_nominal_minor: int,
    service_product_name: str,
    allowed_restaurants: list[str],
) -> CommercialTemplateView:
    """Создаёт или обновляет коммерческий шаблон."""
    cleaned_name = " ".join((name or "").split())
    if not cleaned_name:
        raise BonusError("Укажите название шаблона")
    if min_nominal_minor <= 0 or max_nominal_minor < min_nominal_minor:
        raise BonusError("Некорректный диапазон номинала")
    if default_nominal_minor and (
        default_nominal_minor < min_nominal_minor or default_nominal_minor > max_nominal_minor
    ):
        raise BonusError("Номинал по умолчанию вне диапазона")
    restaurants = [item for item in (" ".join(x.split()) for x in allowed_restaurants) if item]
    if not restaurants:
        raise BonusError("Укажите хотя бы один ресторан, где шаблон продаётся")

    if template_id:
        row = get_commercial_template(db, template_id)
    else:
        row = CommercialTemplate()
        db.add(row)
    row.name = cleaned_name[:120]
    row.is_active = bool(is_active)
    row.card_template_id = card_template_id if card_template_id and card_template_id > 0 else None
    row.default_nominal_minor = int(default_nominal_minor)
    row.min_nominal_minor = int(min_nominal_minor)
    row.max_nominal_minor = int(max_nominal_minor)
    row.service_product_name = (
        " ".join((service_product_name or "").split())[:200]
        or "Подарочный сертификат Teams Bonus"
    )
    row.allowed_restaurants_json = dump_restaurants_json(restaurants)
    row.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(row)
    return _template_view(row)


def set_commercial_template_active(db: Session, template_id: int, active: bool) -> None:
    """Включает или выключает шаблон."""
    row = get_commercial_template(db, template_id)
    row.is_active = bool(active)
    row.updated_at = datetime.now(timezone.utc)
    db.commit()
