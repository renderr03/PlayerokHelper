# Веб-панель (Telegram Mini App)

В `PlayerokHelper v0.8.0` встроена лёгкая веб-панель управления магазином (Telegram Mini App):

- **Обзор и честный P&L по лотам**: выручка, комиссия Playerok, закупка, расходы на продвижение, бонусы и чистая прибыль.
- **Товары и склад**: включение/пауза лотов, автоподнятие, актуальная маржа и массовая загрузка ключей.
- **Заказы и чаты**: просмотр заказов, фильтр проблемных сделок и ответы покупателям прямо из панели.
- **Продвижение и поставщики**: суточный бюджет, пиковые часы поднятий, ROI продвижения и статус поставщиков (`LittleFox`, `KOSell` и др.).

## Безопасность

Каждый запрос `/api/*` (кроме `/api/health`) проверяет криптографическую подпись `X-Telegram-Init-Data` (HMAC-SHA256 по стандарту Telegram WebApp) и сверяет `user.id` со списком `ADMINS` из `.env`. Секреты, токены и cookies через веб-панель никогда не отдаются.

## Настройка

1. В `.env` включите сервер панели:

```env
WEBAPP_ENABLED=1
WEBAPP_HOST=127.0.0.1
WEBAPP_PORT=8080
WEBAPP_URL=https://panel.example.com
```

2. Проксируйте `https://panel.example.com` -> `http://127.0.0.1:8080` через HTTPS (Telegram открывает Mini App только по `https://`).

### Пример Caddy

```caddy
panel.example.com {
    reverse_proxy 127.0.0.1:8080
}
```

### Пример Nginx

```nginx
server {
    listen 443 ssl http2;
    server_name panel.example.com;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Real-IP $remote_addr;
    }
}
```

3. После запуска укажите ваш HTTPS-адрес в `.env` (`WEBAPP_URL`) или прямо в Telegram-боте: **Настройки магазина -> Веб-панель -> Указать HTTPS-ссылку**. В главном меню появится кнопка **Веб-панель**.
