# SDK / iikoFront — зафиксированные возможности

Источник плагина: `../mugle-bonus-iiko`  
Сборка: `net472`, `Resto.Front.Api.V8` (Front ~9.5).

## Уже используется в бартерном плагине

| Возможность | Где | Статус |
|-------------|-----|--------|
| `RegisterPaymentSystem` + `IPaymentProcessor` | `MugleBonusPlugin` | VERIFIED (бартер) |
| `CollectData` / `Pay` / `ReturnPayment` / `EmergencyCancelPayment` | `MuglePaymentProcessor` | VERIFIED (бартер) |
| Heartbeat → `/api/iiko/heartbeat` | `HeartbeatReporter` | VERIFIED |
| Pending ops outbox на кассе | `PendingOpsQueue` | VERIFIED |

## Кандидаты коммерческого PoC (ещё не проверены live)

| ID | Тема | Документация | Статус |
|----|------|--------------|--------|
| S1 | Служебная позиция + штатная оплата → аванс 1214=3 | iiko 54-ФЗ / номенклатура | NOT_RUN |
| S2 | `ProcessPrepay` / ChequeAdditionalInfo | CashRegisters / Payments | NOT_RUN |
| S3 | `IChequeTaskProcessor` | ChequeTaskProcessor | NOT_RUN / риск BLOCKED |
| R0 | Внешняя оплата «Предоплата» без исходного кода | PaymentProcessor | NOT_RUN |
| R1 | `transactionId`, `AddOrderExternalData` | Payments | NOT_RUN |
| R2 | `PrepaymentId` / `PrepaymentSum` между заказами | CashRegisters V6 | NOT_RUN |
| R3 | `BeforeProceedOrderPayment`, FiscalTags | before-proceed-payment | NOT_RUN |
| R4 | Дебет счёта обязательств / Finance API | api.iiko.help finance | NOT_RUN → возможен MANUAL_RECONCILIATION_REQUIRED |
| R5 | `AddExternalFiscalizedPaymentItem` (онлайн) | external-fiscalized-payment | NOT_RUN |

**Важно:** `transactionId` в Pay — ID текущей оплаты, не ID исходного аванса. Не переиспользовать между списаниями.

Отдельный GUID платёжной системы для коммерции: **не назначать**, пока Office не заведёт отдельный тип оплаты. Бартерный `TeamsProBonus` не менять.
