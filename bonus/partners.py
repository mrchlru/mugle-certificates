"""Рестораны-партнёры, где можно пользоваться картой."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from pydantic import BaseModel, Field

_KEY_SEP = "||"


class PartnerPlace(BaseModel):
    """Одна точка или сеть адресов одного бренда в городе."""

    name: str
    addresses: list[str] = Field(default_factory=list)


class PartnerCity(BaseModel):
    """Город со списком партнёров."""

    city: str
    places: list[PartnerPlace] = Field(default_factory=list)


class PartnerCatalog(BaseModel):
    """Каталог ресторанов-партнёров."""

    cities: list[PartnerCity] = Field(default_factory=list)


_DATA_FILE = Path(__file__).resolve().parent / "data" / "partner_restaurants.json"


@lru_cache
def partner_catalog() -> PartnerCatalog:
    """Загружает каталог партнёров из JSON рядом с пакетом."""
    if not _DATA_FILE.is_file():
        return PartnerCatalog()
    raw = json.loads(_DATA_FILE.read_text(encoding="utf-8"))
    return PartnerCatalog.model_validate(raw)


def partner_cities() -> list[PartnerCity]:
    """Список городов для UI."""
    return list(partner_catalog().cities)


def partner_place_key(city: str, place_name: str) -> str:
    """Стабильный ключ места для шаблона."""
    return f"{(city or '').strip()}{_KEY_SEP}{(place_name or '').strip()}"


def parse_partner_keys(raw: str | None) -> list[str]:
    """Разбирает JSON/строку ключей партнёров."""
    text = (raw or "").strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return [item.strip() for item in text.split(",") if item.strip()]
    if not isinstance(data, list):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in data:
        key = str(item or "").strip()
        if not key or key in seen:
            continue
        seen.add(key)
        result.append(key)
    return result


def dump_partner_keys(keys: list[str] | tuple[str, ...] | set[str]) -> str:
    """Сериализует ключи в JSON для колонки шаблона."""
    cleaned = parse_partner_keys(json.dumps(list(keys), ensure_ascii=False))
    if not cleaned:
        return ""
    return json.dumps(cleaned, ensure_ascii=False)


def partner_cities_for_keys(keys: list[str] | tuple[str, ...] | set[str] | None) -> list[PartnerCity]:
    """Фильтрует каталог по ключам; пустой список ключей = все партнёры."""
    selected = {str(item).strip() for item in (keys or []) if str(item).strip()}
    if not selected:
        return partner_cities()
    cities: list[PartnerCity] = []
    for city in partner_cities():
        places = [
            place
            for place in city.places
            if partner_place_key(city.city, place.name) in selected
        ]
        if places:
            cities.append(PartnerCity(city=city.city, places=places))
    return cities


def partner_cities_for_template(partner_keys_raw: str | None) -> list[PartnerCity]:
    """Города/места для шаблона (пустое поле = весь каталог)."""
    return partner_cities_for_keys(parse_partner_keys(partner_keys_raw))
