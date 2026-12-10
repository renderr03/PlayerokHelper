"""Human-facing labels. Persisted machine states and errors stay unchanged."""

STAGES = {
    "new": "⏳ В очереди",
    "rent_pending": "🛒 Закупаем аренду",
    "preparing": "📦 Готовим доступ",
    "sending": "✉️ Отправляем покупателю",
    "delivered": "✅ Выдан",
    "marked_sent": "✅ Отмечен выполненным",
    "cancelled": "↩️ Отменён",
    "review": "⏸ Обработка приостановлена",
    "failed": "⚠️ Ошибка обработки",
    "historical": "🗂 Из истории",
    "ignored": "📦 Выдача не настроена",
    "wait_selection": "👤 Ждём выбор покупателя",
    "extending": "🔄 Продлеваем аренду",
    "extension_ready": "✅ Готов к продлению",
    "lf_pending": "🛒 Закупаем в LittleFox",
    "lf_polling": "⏳ Ожидаем выдачу LittleFox",
}


def stage_label(value):
    return STAGES.get(value, "⏳ Обрабатывается")


def issue_text(
    code,
    *,
    fallback="Операция остановлена. Откройте заказ или подключение; подробности сохранены в диагностике.",
):
    """Only known categories reach the UI; provider text may contain secrets."""
    code = str(code or "")
    messages = {
        "manual_pause": "Обработка остановлена. Откройте настройки товара.",
        "external_provider_not_ready": "Нет связи с поставщиком. Подключение восстановится автоматически после успешного запроса.",
        "external_provider_invalid_response": "Поставщик вернул неполные данные. Обновите баланс и каталог в его карточке.",
        "provider_insufficient_balance": "На балансе поставщика недостаточно средств для этого пакета. Пополните баланс или уменьшите количество.",
        "playerok_not_configured": "Добавьте аккаунт Playerok в разделе «Подключения».",
        "kosell_not_configured": "Добавьте ключ KOSell в разделе «Подключения».",
        "provider_not_found": "Поставщик удалён. Выберите подключение заново.",
        "provider_not_ready": "Нет связи с поставщиком. Откройте его подключение.",
        "provider_action_uncertain": "Ответ на запрос потерян. Откройте заказ у поставщика, чтобы узнать результат. Повторный запрос не отправлен.",
        "provider_action_not_confirmed": "Поставщик не вернул результат запроса. Откройте заказ в его кабинете. Повторный запрос не отправлен.",
        "provider_action_unavailable": "Это действие недоступно для выбранной услуги или состояния заказа.",
        "provider_service_or_quantity_unavailable": "Выберите доступную услугу и количество из каталога поставщика.",
        "provider_currency_mismatch": "Валюта баланса изменилась. Обновите настройки валюты у поставщика.",
        "provider_rejected": "Поставщик отклонил запрос. Откройте его кабинет, чтобы уточнить причину.",
        "lot_not_owned": "Выберите лот подключённого магазина.",
        "listing_unavailable": "Карточка лота недоступна для подключённого аккаунта. Откройте её на Playerok.",
        "visibility_contract_missing": "Для аккаунта не настроено изменение видимости через бота. Измените статус продажи в карточке лота на Playerok.",
        "playerok_visibility_http_400": "Playerok отклонил запрос. Откройте лот, чтобы увидеть доступные действия.",
        "lot_not_active": "Лот сейчас не продаётся. Откройте его в Playerok и включите продажу.",
        "insufficient_balance": "Пополните баланс поставщика для продолжения выдачи.",
        "paused": "Выдача приостановлена в настройках магазина.",
        "stock_empty": "На складе закончились товары. Загрузите новые позиции.",
        "own_pool_empty": "В пуле нет свободных аккаунтов. Добавьте аккаунт или завершите подготовку после аренды.",
        "own_pool_not_configured": "Выберите пул аккаунтов для продления в карточке лота.",
        "own_rental_expired": "Аренда уже закончилась. Откройте новую покупку для выдачи доступа.",
        "own_extension_mismatch": "Выберите действующую аренду из пула этого лота.",
        "kosell_unavailable": "KOSell временно недоступен. Бот повторит подключение автоматически.",
        "product_missing": "Товар исчез из каталога KOSell. Выберите доступную игру для лота.",
        "no_accounts": "У поставщика закончились свободные аккаунты. Бот отслеживает пополнение.",
        "invalid_duration": "Укажите срок аренды в пределах выбранной услуги.",
        "invalid_rental_duration": "Укажите срок аренды в пределах выбранной услуги.",
        "purchase_limit_exceeded": "Стоимость у поставщика выше суммы этой продажи. Откройте заказ и цену услуги.",
        "provider_purchase_limit_exceeded": "Стоимость у поставщика выше суммы этой продажи. Откройте заказ и цену услуги.",
        "cost_limit_not_configured": "Не удалось получить цену товара. Обновите товар в Playerok.",
        "purchase_price_unavailable": "Не удалось получить сумму продажи. Откройте заказ в Playerok.",
        "configure_product_and_cost_limit": "Выберите игру поставщика в настройках товара.",
        "provider_cost_limit_required": "Не удалось получить стоимость услуги. Обновите подключение поставщика.",
        "provider_exchange_rate_required": "Добавьте актуальный курс валюты в настройках поставщика.",
        "provider_check_failed": "Поставщик сейчас недоступен. Обновите баланс и каталог в его карточке позже.",
        "provider_check_cooldown": "Следующее подключение доступно через минуту.",
        "provider_not_enabled_or_checked": "Подключение к поставщику восстанавливается автоматически. Откройте подключение, если ключ изменился.",
        "littlefox_not_configured": "Подключите API-ключ LittleFox в разделе «Подключения».",
        "littlefox_unavailable": "LittleFox временно недоступен. Бот повторит проверку автоматически.",
        "littlefox_out_of_stock": "Товар LittleFox закончился или недостаточно остатка у поставщика.",
        "littlefox_insufficient_balance": "Недостаточно средств на балансе LittleFox. Пополните баланс.",
        "littlefox_price_changed": "Цена товара в LittleFox изменилась выше допустимого лимита.",
        "littlefox_product_missing": "Товар исчез из каталога LittleFox. Выберите другой товар.",
        "littlefox_auth_required": "API-ключ LittleFox недействителен или отозван. Обновите ключ.",
        "littlefox_access_denied": "Доступ к API LittleFox отключён. Проверьте настройки ключа в боте LittleFox.",
        "littlefox_order_in_progress": "В LittleFox уже выполняется заказ на этот товар. Повтор запустится автоматически.",
        "littlefox_idempotency_conflict": "Конфликт идемпотентности заказа LittleFox. Проверьте историю покупок у поставщика.",
        "littlefox_invalid_quantity": "Количество единиц для LittleFox должно быть от 1 до 100.",
    }
    if code in messages:
        return messages[code]
    if "security_check" in code or code.endswith("http_403"):
        return "Playerok или поставщик ограничил доступ с сервера. Откройте «Подключения», чтобы восстановить доступ."
    if "auth" in code or code.endswith("http_401"):
        return "Сессия или API-ключ больше не действует. Обновите подключение."
    if "rate_limit" in code or code.endswith("http_429"):
        return "Сервис ограничил частоту запросов. Попробуйте через минуту."
    if "network" in code or "timeout" in code or "http_5" in code:
        return "Сервис временно недоступен. Попробуйте позже."
    if "balance" in code:
        return "Пополните баланс поставщика в его кабинете."
    if "visibility" in code:
        return "Откройте лот на Playerok, чтобы проверить статус продажи."
    if not code:
        return "—"
    return fallback
