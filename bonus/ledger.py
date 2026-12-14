"""Листы учёта сертификатов в Google Таблице (как в Excel Statix)."""

from __future__ import annotations

from enum import Enum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from bonus.models import CardTemplate


class LedgerSheet(str, Enum):
    """Куда писать карту в Google Sheets."""

    barter = "barter"
    thanks = "thanks"
    gift_birthday = "gift_birthday"
    birthday = "birthday"
    employee = "employee"
    commercial = "commercial"
    spasibo_purchases = "spasibo_purchases"


# title в таблице, заголовки строки 1, требует ли дату рождения, разовый ли
LEDGER_SPECS: dict[LedgerSheet, tuple[str, tuple[str, ...], bool, bool]] = {
    LedgerSheet.barter: (
        "бартер",
        (
            "Номер карты",
            "Дата выпуска",
            "ФИО Сотрудника",
            "ООО",
            "Ресторан/офис",
            "Должность",
            "повод/бартер",
            "срок действия до",
            "Сумма сертификата",
            "Дата Использования",
            "Сумма",
            "Ресторан",
            "Комментарии",
        ),
        False,
        False,
    ),
    LedgerSheet.thanks: (
        "сертификаты для Спасибо",
        (
            "Номер карты",
            "Дата выпуска",
            "ФИО Сотрудника",
            "ООО",
            "Ресторан/офис",
            "Должность",
            "повод",
            "срок действия до",
            "Сумма сертификата",
            "Дата Использования",
            "Сумма",
            "Ресторан",
            "Комментарии",
        ),
        False,
        False,
    ),
    LedgerSheet.gift_birthday: (
        "подарочные сертификаты на др",
        (
            "Номер",
            "ФИО",
            "ООО",
            "Ресторан/офис",
            "Должность",
            "Дата рождения",
            "Сумма сертификата",
            "Дата Использования",
            "Сумма",
            "Ресторан",
            "Комментарии",
        ),
        True,
        True,
    ),
    LedgerSheet.birthday: (
        "дни рождения",
        (
            "номер",
            "ФИО Сотрудника",
            "ООО",
            "Ресторан/офис",
            "Должность",
            "Дата рождения",
            "Сумма сертификата",
            "Дата Использования",
            "Сумма",
            "Ресторан",
            "Комментарии",
        ),
        True,
        True,
    ),
    LedgerSheet.employee: (
        "карты сотрудников",
        (
            "Номер карты",
            "Дата выпуска",
            "ФИО Сотрудника",
            "ООО",
            "Ресторан/офис",
            "Должность",
            "сегмент",
            "срок действия до",
            "Сумма сертификата",
            "Дата Использования",
            "Сумма",
            "Ресторан",
            "Комментарии",
        ),
        False,
        False,
    ),
    LedgerSheet.commercial: (
        "коммерческие сертификаты",
        (
            "Номер",
            "Дата продажи",
            "Канал",
            "ООО / эмитент",
            "Точка / терминал",
            "Номинал",
            "Остаток обязательства",
            "Статус",
            "iiko order id",
            "Фискальный документ",
            "Комментарии",
        ),
        False,
        False,
    ),
    LedgerSheet.spasibo_purchases: (
        "покупки Спасибо",
        (
            "Покупка",
            "Дата покупки",
            "Количество",
            "Карта",
            "Владелец карты",
        ),
        False,
        False,
    ),
}

# Выбор листа для шаблона оформления (не журнал покупок).
TEMPLATE_LEDGER_CHOICES: tuple[tuple[str, str], ...] = (
    (LedgerSheet.employee.value, "Карты сотрудников"),
    (LedgerSheet.barter.value, "Бартер"),
    (LedgerSheet.thanks.value, "Сертификаты для «Спасибо»"),
    (LedgerSheet.gift_birthday.value, "Подарочные на день рождения"),
    (LedgerSheet.birthday.value, "Дни рождения"),
)

TEMPLATE_LEDGER_VALUES: frozenset[str] = frozenset(value for value, _ in TEMPLATE_LEDGER_CHOICES)

# Листы профилей карт (колонка A = номер карты). Журнал покупок Спасибо — отдельно.
CERTIFICATE_LEDGER_SHEETS: frozenset[LedgerSheet] = frozenset(
    {
        LedgerSheet.barter,
        LedgerSheet.thanks,
        LedgerSheet.gift_birthday,
        LedgerSheet.birthday,
        LedgerSheet.employee,
        LedgerSheet.commercial,
    }
)

# Фильтры/экспорт по картам + коммерция (без журнала покупок).
LEDGER_CHOICES: tuple[tuple[str, str], ...] = TEMPLATE_LEDGER_CHOICES + (
    (LedgerSheet.commercial.value, "Коммерческие (продажа)"),
)

# Шаблоны, которые по умолчанию относятся к «картам сотрудников».
EMPLOYEE_TEMPLATE_NAMES: frozenset[str] = frozenset(
    {
        "карта сотрудника",
        "комбо карта",
        "комбо карта: месяц + неделя",
        "комбо: месяц + неделя",
        "комбо месяц+неделя",
        "комбо месяц + неделя",
    }
)

BIRTHDAY_TEMPLATE_HINTS: frozenset[str] = frozenset(
    {
        "день рождения",
        "дни рождения",
        "подарок на день рождения",
        "подарочные сертификаты на др",
    }
)


def parse_ledger_sheet(value: str) -> LedgerSheet:
    """Разбирает значение переключателя из формы."""
    cleaned = (value or "").strip()
    try:
        return LedgerSheet(cleaned)
    except ValueError as exc:
        raise ValueError("Выберите лист учёта") from exc


def ledger_title(kind: LedgerSheet) -> str:
    """Имя вкладки Google Sheets."""
    return LEDGER_SPECS[kind][0]


def ledger_headers(kind: LedgerSheet) -> tuple[str, ...]:
    """Заголовки колонок листа."""
    return LEDGER_SPECS[kind][1]


def ledger_needs_birth_date(kind: LedgerSheet) -> bool:
    """Нужна ли дата рождения при выпуске."""
    return LEDGER_SPECS[kind][2]


def ledger_is_single_use(kind: LedgerSheet) -> bool:
    """Карты этого листа одноразовые: после первого списания остаток сгорает."""
    return LEDGER_SPECS[kind][3]


def _norm_name(value: str) -> str:
    return " ".join((value or "").casefold().split())


def default_ledger_for_template_name(name: str) -> LedgerSheet:
    """Эвристика листа по названию шаблона (для новых шаблонов и миграции)."""
    key = _norm_name(name)
    if key in EMPLOYEE_TEMPLATE_NAMES:
        return LedgerSheet.employee
    if key.startswith("карта сотрудника"):
        return LedgerSheet.employee
    if "комбо" in key and ("месяц" in key or "недел" in key or key == "комбо карта"):
        return LedgerSheet.employee
    if any(hint in key for hint in BIRTHDAY_TEMPLATE_HINTS):
        if "подар" in key:
            return LedgerSheet.gift_birthday
        return LedgerSheet.birthday
    if "спасибо" in key:
        return LedgerSheet.thanks
    return LedgerSheet.barter


def parse_template_ledger_sheet(value: str, *, template_name: str = "") -> LedgerSheet:
    """Разбирает лист шаблона; пустое/недопустимое → эвристика по названию."""
    cleaned = (value or "").strip()
    if cleaned in TEMPLATE_LEDGER_VALUES:
        return LedgerSheet(cleaned)
    return default_ledger_for_template_name(template_name)


def resolve_ledger_for_template(template: CardTemplate | None) -> LedgerSheet:
    """Лист учёта при выпуске: из шаблона или эвристика; без шаблона — employee."""
    if template is None:
        return LedgerSheet.employee
    raw = (getattr(template, "ledger_sheet", None) or "").strip()
    if raw:
        try:
            kind = LedgerSheet(raw)
        except ValueError:
            kind = default_ledger_for_template_name(template.name)
        else:
            if kind in {LedgerSheet.commercial, LedgerSheet.spasibo_purchases}:
                return default_ledger_for_template_name(template.name)
            return kind
    return default_ledger_for_template_name(template.name)


def suggested_ledger_for_certificate(
    *,
    template_name: str,
    current_ledger: str,
    segment_name: str = "",
) -> LedgerSheet:
    """Целевой лист для уже выпущенной карты при наведении порядка в таблице."""
    current = (current_ledger or "").strip()
    if current == LedgerSheet.commercial.value:
        return LedgerSheet.commercial
    if current == LedgerSheet.spasibo_purchases.value:
        return LedgerSheet.employee
    if current in {LedgerSheet.birthday.value, LedgerSheet.gift_birthday.value}:
        return parse_ledger_sheet(current)
    seg = _norm_name(segment_name)
    if "день рождения" in seg or seg == "др":
        return LedgerSheet.birthday
    if "подар" in seg and "рожден" in seg:
        return LedgerSheet.gift_birthday
    name = (template_name or segment_name or "").strip()
    if not name:
        if current in TEMPLATE_LEDGER_VALUES:
            return LedgerSheet(current)
        return LedgerSheet.employee
    return default_ledger_for_template_name(name)
