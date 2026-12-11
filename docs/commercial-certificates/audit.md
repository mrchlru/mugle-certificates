# Аудит репозитория (Этап 0)

Дата: 2026-12-11  
Ветка: `test`  
Baseline: `pytest tests/test_bonus.py tests/test_iiko_debit_parts.py` — **38 passed** до изменений.

## Стек

| Слой | Факт |
|------|------|
| Backend | Python 3.12, FastAPI, SQLAlchemy 2, Jinja2 |
| БД | SQLite / PostgreSQL; миграции через `ensure_schema()` (без Alembic) |
| Бартер / HR карты | `Certificate` + `Transaction` + `LedgerSheet` |
| Плагин кассы | соседний репозиторий `mugle-bonus-iiko`, SDK **Resto.Front.Api.V8**, Module ID **21135218**, ПС key `TeamsProBonus` |
| Коммерческие сертификаты до работ | **отсутствовали** как отдельный тип |

## Что переиспользуем

- `Certificate` / `Transaction` для баланса карты после активации продажи
- `IIKO_API_KEY` / header `X-Iiko-Key` для API кассы
- Паттерн feature flags в `app_settings`
- Существующий бартерный `MuglePaymentProcessor` **не меняем GUID/ключ**

## Что добавлено в этой итерации

- `LedgerSheet.commercial`, сегмент «Коммерческий сертификат»
- Таблицы продажи/аванса/операций/резервов/ledger/outbox/сверки
- Capability flags (все **false** по умолчанию)
- API `/api/commercial/*`
- Документация и unit/API тесты без live ККТ

## LIVE_NOT_VERIFIED

Стенд iikoOffice + тестовая ККТ в этой сессии **недоступен**. Фискальные теги 1214/1215, проводки и связь предоплаты между заказами **не верифицированы**. Флаги продажи/погашения на кассе оставлять выключенными до PoC S1–R4.
