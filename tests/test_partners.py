"""Каталог ресторанов-партнёров из JSON."""

from bonus.partners import (
    dump_partner_keys,
    parse_partner_keys,
    partner_catalog,
    partner_cities,
    partner_cities_for_keys,
    partner_place_key,
)


def test_partner_catalog_loaded() -> None:
    catalog = partner_catalog()
    assert catalog.cities
    cities = {item.city for item in catalog.cities}
    assert "Челябинск" in cities
    assert "Нижний Новгород" in cities
    assert "Санкт Петербург" in cities


def test_partner_places_have_addresses() -> None:
    total = 0
    for city in partner_cities():
        for place in city.places:
            assert place.name
            assert place.addresses
            total += len(place.addresses)
    assert total >= 40


def test_partner_keys_roundtrip_and_filter() -> None:
    city = partner_cities()[0]
    place = city.places[0]
    key = partner_place_key(city.city, place.name)
    raw = dump_partner_keys([key])
    assert parse_partner_keys(raw) == [key]
    filtered = partner_cities_for_keys([key])
    assert len(filtered) == 1
    assert filtered[0].city == city.city
    assert filtered[0].places[0].name == place.name
    assert partner_cities_for_keys([]) == partner_cities()
