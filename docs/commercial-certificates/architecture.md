# Архитектура коммерческих сертификатов

## Границы

- **iiko** — деньги, заказ, ККТ, штатные финдокументы.
- **Teams Bonus** — номер/токен (`TL-xxxxx`, не `MR-`), авансовые партии, резервы, ledger обязательств, сверка.
- Бартерный контур (`/api/iiko/debit`, ПС `TeamsProBonus`) не смешивается с коммерческим `/api/commercial/*`.

## Поток продажи (POS)

```
Касса → POST /sales (DRAFT)
      → заказ на служебную позицию (штатно)
      → bind-order
      → оплата нал/безнал (штатно)
      → confirm (payment+fiscal) → Certificate ledger_sheet=commercial + AdvanceLot + ledger(+)
      → QR / публичная ссылка
```

Активация **только** если оба факта confirmed; иначе `reconciliation_required`.

## Поток погашения

```
Касса → validate → reserve (idempotent)
      → штатный зачет аванса + доплата (после PoC)
      → commit (payment+fiscal) → Allocation + ledger(−)
```

Неопределённый исход → статус `unknown`, резерв **не** снимать автоматически.

## Инварианты

`remaining ≈ sum(ledger)`; `available = remaining − active_reservations`  
(включая `unknown`). Отрицательные остатки запрещены. Ledger append-only.

## Feature flags (`app_settings`)

`commercial_pos_sale_enabled`, `commercial_redemption_enabled`,  
`commercial_partial_redemption_enabled`, `commercial_online_sale_enabled`,  
`commercial_refund_enabled`, `commercial_*_strategy` — default off / `unset`.
