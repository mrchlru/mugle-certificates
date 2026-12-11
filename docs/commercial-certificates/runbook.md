# Runbook: коммерческие сертификаты

## Включение после PoC (не раньше)

1. Закрыть S1 (или S2) и R0–R4 в `poc-results.md` со статусом PASSED на тестовой ККТ.
2. Зафиксировать `commercial_fiscal_link_strategy` и `commercial_posting_strategy`.
3. В админке/БД включить только нужные флаги (сначала pos_sale, затем redemption).
4. Пилот: 1 юрлицо / 1 точка / 1 касса.
5. Сверка после смены: ledger ↔ ККТ/ОФД ↔ проводки iiko.

## Откат

1. Выключить `commercial_pos_sale_enabled` и `commercial_online_sale_enabled`.
2. Оставить redemption для уже проданных обязательств (или обслуживать вручную).
3. **Не удалять** financial rows / ledger.
4. Бартерный плагин не трогать.

## Диагностика

- `GET /api/commercial/capabilities` — флаги и `live_verified=false` до PoC.
- `GET /api/commercial/reconciliation` — реестр продаж/остатков.
- `GET /api/commercial/operations/{id}` — восстановление после сбоя кассы.

## Запрещено

- Включать флаги «чтобы проверить на бою».
- Кнопка «пометить чек успешным» без доказательств.
- Offline-списание коммерческого остатка без backend.
