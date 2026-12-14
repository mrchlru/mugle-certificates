"""Листы учёта: шаблоны сотрудника vs бартер и журнал Спасибо."""

from bonus.ledger import (
    LedgerSheet,
    default_ledger_for_template_name,
    resolve_ledger_for_template,
    suggested_ledger_for_certificate,
)


def test_employee_templates_go_to_employee_sheet() -> None:
    assert default_ledger_for_template_name("Карта сотрудника") is LedgerSheet.employee
    assert default_ledger_for_template_name("комбо карта") is LedgerSheet.employee
    assert default_ledger_for_template_name("Комбо месяц+неделя") is LedgerSheet.employee


def test_other_templates_go_to_barter_except_birthday() -> None:
    assert default_ledger_for_template_name("Бартер ХВВ") is LedgerSheet.barter
    assert default_ledger_for_template_name("Бартер на все рестораны") is LedgerSheet.barter
    assert default_ledger_for_template_name("День рождения") is LedgerSheet.birthday
    assert default_ledger_for_template_name("Подарок на день рождения") is LedgerSheet.gift_birthday


def test_resolve_uses_template_field() -> None:
    class _Tpl:
        name = "Что угодно"
        ledger_sheet = LedgerSheet.thanks.value

    assert resolve_ledger_for_template(_Tpl()) is LedgerSheet.thanks
    assert resolve_ledger_for_template(None) is LedgerSheet.employee


def test_suggested_keeps_employee_without_names() -> None:
    assert (
        suggested_ledger_for_certificate(
            template_name="",
            current_ledger="employee",
            segment_name="",
        )
        is LedgerSheet.employee
    )
