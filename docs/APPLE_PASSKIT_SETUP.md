# Свой Apple Wallet (PassKit) — что сделать после подписки

Сторонние сервисы (AddPass / WalletWallet) больше не нужны для выпуска и обновления карт.
Нужен **Pass Type ID** и сертификат подписи.

## 1. В Apple Developer

1. [Identifiers](https://developer.apple.com/account/resources/identifiers/list) → **Pass Type IDs** → **+**
2. Description: например `Teams Bonus`
3. Identifier: например `pass.com.cognium.bonus` (запомните — это `APPLE_PASS_TYPE_ID`)
4. [Certificates](https://developer.apple.com/account/resources/certificates/list) → **+** → **Pass Type ID Certificate**
5. Выберите созданный Pass Type ID
6. На Mac: Keychain Access → Certificate Assistant → Request a Certificate From a Certificate Authority  
   (сохраните CSR), загрузите CSR в Apple, скачайте `.cer`
7. Дважды кликните `.cer` → он попадёт в Keychain рядом с вашим private key
8. Export как **.p12** (пароль задайте сами) — это `APPLE_PASS_P12_FILE` + `APPLE_PASS_P12_PASSWORD`  
   Либо экспортируйте cert+key в PEM: `APPLE_PASS_CERT_PEM` / `APPLE_PASS_KEY_PEM`
9. Скачайте **Apple WWDR** intermediate (G4) и положите в `APPLE_WWDR_PEM` / `APPLE_WWDR_FILE`
10. Team ID: Membership details → это `APPLE_TEAM_ID`

## 2. Переменные на стенде (Timeweb / Railway)

```
APPLE_WALLET_ENABLED=true
APPLE_PASS_TYPE_ID=pass.com.cognium.bonus
APPLE_TEAM_ID=XXXXXXXXXX
APPLE_ORGANIZATION_NAME=Mugle Rest
APPLE_PASS_DESCRIPTION=Бонус
APPLE_PASS_P12_FILE=/path/to/pass.p12
APPLE_PASS_P12_PASSWORD=...
APPLE_WWDR_FILE=/path/to/wwdr.pem
APP_PUBLIC_URL=https://ваш-домен
WALLET_PROVIDER=local
WALLET_TEAM_URL=https://cognium.ru
WALLET_TEAM_NAME=Когниум — Бюро Технологических Решений
```

`APP_PUBLIC_URL` обязателен: в pass попадает `webServiceURL=https://ваш-домен/passkit` — без этого iPhone не зарегистрируется на обновления.

Ключи `ADDPASS_API_KEY` / `WALLETWALLET_API_KEY` можно убрать после переключения.

## 3. В админке

Настройки → кошелёк: источник **Local Apple**, баланс на карте / уведомления — по желанию.
Кнопки Wallet включить как раньше.

## 4. Как работают обновления

1. Пользователь добавляет `.pkpass` → устройство регистрируется на `POST /passkit/v1/devices/...`
   - iPhone: заголовок `ApplePass <token>`
   - Android (Wallet Passes): заголовок `AndroidPass <token>`
2. При списании/начислении очередь `wallet_sync_jobs` пересобирает pass и шлёт push:
   - iOS → **APNs** (пустой push)
   - Android → `POST https://walletpasses.appspot.com/api/v1/push`  
     (`WALLETPASSES_API_KEY` в заголовке `Authorization`; при 429 коротко ждём и повторяем)
3. Устройство само забирает новый `.pkpass` с нашего `/passkit/v1/passes/...`

После деплоя поддержки Android карту в Wallet Passes нужно **удалить и добавить заново**, чтобы приложение зарегистрировало push-токен.
