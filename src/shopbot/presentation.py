"""Escaped Telegram HTML cards and compact contextual actions."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from html import escape
from urllib.parse import quote

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .analytics import Analytics
from .models import rub
from .platform_events import display_text
from .ui_texts import issue_text

LISTING_ERRORS = {
    "read": "Не удалось загрузить лот",
    "hide": "Не удалось приостановить продажу",
    "restore": "Не удалось возобновить продажу",
    "publish": "Не удалось выставить лот повторно",
    "bump": "Не удалось поднять лот",
}
LISTING_ACTIONS = {
    "read": "Получение данных лота",
    "hide": "Приостановка продажи",
    "restore": "Возобновление продажи",
    "publish": "Повторное выставление",
    "bump": "Автоподнятие",
}
LISTING_STATUS = {
    "APPROVED": "В продаже",
    "PAUSED": "Продажа приостановлена",
    "SOLD": "Продан",
    "EXPIRED": "Срок размещения истёк",
    "DRAFT": "Черновик",
    "REJECTED": "Отклонён",
}


def clip(value, units):
    text = str(value or "")
    raw = text.encode("utf-16-le")
    return (
        text if len(raw) <= units * 2 else raw[: (units - 1) * 2].decode("utf-16-le", errors="ignore") + "…"
    )


def safe(value, units=250):
    return escape(clip(value, units))


def link(label, path):
    return '<a href="https://playerok.com/' + escape(path, quote=True) + '">' + safe(label) + "</a>"


def price(value):
    if value is None:
        return "ещё не учтено"
    return f"{Decimal(value) / 100:,.2f}".replace(",", " ") + " ₽"


def markup(rows):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=data) for label, data in row]
            for row in rows
            if row
        ]
    )


@dataclass
class Card:
    text: str
    keyboard: InlineKeyboardMarkup


class Cards:
    def __init__(self, engine):
        self.engine, self.db = engine, engine.db

    def seller(self):
        return safe((self.db.get("profile") or {}).get("username") or "вашего магазина", 80)

    def buyer(self, order, fallback="не указан"):
        name = (order or {}).get("buyer_name") or fallback
        if order and re.fullmatch(r"[A-Za-z0-9_]{1,80}", str(name)):
            return link(name, "profile/" + quote(str(name), safe=""))
        return safe(name, 80)

    def listing(self, payload):
        data = json.loads(payload)
        item_id, action, error = data["item_id"], data["action"], data["error"]
        title = (
            "⚠️ " + LISTING_ACTIONS[action] + " · результат не получен"
            if data["ambiguous"]
            else "⚠️ " + LISTING_ERRORS[action]
            if error
            else "⏸ Продажа приостановлена"
            if action == "hide"
            else "✅ Продажа возобновлена"
        )
        slug = data.get("slug") or ""
        reference = slug if re.fullmatch(r"[a-zA-Z0-9-]{1,250}", slug) else item_id
        path = "products/" + quote(reference, safe="")
        lines = [f"<b>{title}</b>", "", f"<b>Товар:</b> {link(data['title'] or item_id, path)}"]
        try:
            lot_price = price(rub(data["price"]))
        except (ArithmeticError, TypeError, ValueError):
            pass
        else:
            lines.append(f"<b>Цена лота:</b> {lot_price}")
        if data.get("buyer_name"):
            lines.append(f"<b>Покупатель:</b> {self.buyer(data)}")
        if error and (status := LISTING_STATUS.get(data.get("status"))):
            lines.append(f"<b>Статус до действия:</b> {status}")

        controls = []
        if re.fullmatch(r"[a-zA-Z0-9_-]{1,55}", item_id) and self.db.one(
            "SELECT 1 FROM bindings WHERE item_id=?", (item_id,)
        ):
            controls.append(("⚙️ Настройки лота", "lot:" + item_id))
        if data.get("buyer_id"):
            orders = self.db.all(
                "SELECT rowid AS rid,id FROM orders WHERE item_id=? AND buyer_id=? "
                "AND market_status IN ('PAID','SENT','CONFIRMED','CONFIRMED_AUTOMATICALLY') LIMIT 2",
                (item_id, data["buyer_id"]),
            )
            if len(orders) == 1:
                order_path = "deal/" + quote(orders[0]["id"], safe="")
                lines.append("<b>Заказ:</b> " + link("Открыть заказ", order_path))
                controls.append(("🧾 Заказ", "card:order:" + str(orders[0]["rid"])))
        if data["reason"]:
            label = "Повод для приостановки" if error else "Причина"
            lines.extend(["", f"<b>{label}:</b> " + safe(issue_text(data["reason"]), 400)])
        if error:
            detail = (
                "Откройте лот на Playerok, чтобы узнать текущий статус."
                if data["ambiguous"]
                else issue_text(error, fallback="Откройте лот на Playerok, чтобы проверить его состояние.")
            )
            lines.extend(["", safe(detail, 400)])
        keys = markup([controls])
        keys.inline_keyboard.insert(
            0, [InlineKeyboardButton(text="🌐 Открыть лот в Playerok", url="https://playerok.com/" + path)]
        )
        return Card("\n".join(lines), keys)

    def chat_keys(self, chat_id, order=None):
        chat = self.db.one("SELECT rowid rid FROM chats WHERE id=?", (chat_id,))
        rows = []
        if chat:
            rid = str(chat["rid"])
            rows.append(
                [
                    ("✉️ Ответ", "card:reply:" + rid),
                    ("📋 Шаблоны", "card:quick:" + rid),
                    ("💬 Весь чат", "card:chat:" + rid),
                ]
            )
        if order:
            rows += self.order_keys(order)
        if not rows:
            rows.append([("💬 Рабочее окно", "card:inbox")])
        return rows

    def order_keys(self, order):
        rid = str(order["rid"])
        actions = []
        if self.engine.can_mark_sent(order):
            actions.append(("✅ Отметить выполненным", "card:sent:" + rid))
        if order["market_status"] in {"PAID", "SENT"}:
            actions.append(("↩️ Возврат", "card:refund:" + rid))
        result = [actions] if actions else []
        row = [("🧾 Заказ", "card:order:" + rid)]
        if self.db.one("SELECT item_id FROM bindings WHERE item_id=?", (order["item_id"],)):
            row.append(("📦 Лот", "card:lot:" + rid))
        if order["stage"] == "ignored":
            row.append(("🧩 Привязка товара", "card:binding:" + rid))
        result.append(row)
        result.append([("🕒 История", "card:history:" + rid)])
        return result

    def order(self, order_id, kind):
        order = self.db.one("SELECT rowid rid,* FROM orders WHERE id=?", (order_id,))
        if not order:
            return None
        chat_id = order["chat_id"]
        # Card actions need a stable local chat reference even before chat polling.
        self.db.execute("INSERT OR IGNORE INTO chats(id) VALUES (?)", (chat_id,))
        if kind == "new":
            local = datetime.fromtimestamp(order["created_at"], self.engine.tz)
            number = self.db.get("order_number:" + order_id)
            if number is None:
                start = local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
                end = (
                    local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
                ).timestamp()
                number = self.db.one(
                    "SELECT count(*) n FROM orders WHERE historical=0 AND created_at>=? AND created_at<? AND (created_at<? OR (created_at=? AND rowid<=?))",
                    (start, end, order["created_at"], order["created_at"], order["rid"]),
                )["n"]
                self.db.set("order_number:" + order_id, number)
            day = (
                "за сегодня"
                if local.date() == datetime.now(self.engine.tz).date()
                else "за " + local.strftime("%d.%m")
            )
            title = f"🛍 Заказ №{number} {day}"
        elif kind == "refund":
            title = "↩️ Возврат средств по заказу"
        elif kind == "details":
            title = "🧾 Заказ"
        elif kind == "confirmed":
            title = "✅ Подтверждение сделки"
        elif kind == "review":
            title = "⭐ Отзыв покупателя"
        elif kind == "sent":
            title = "✅ Отмечен выполненным" if order["module"] == "confirm_only" else "📤 Товар отправлен"
        else:
            title = "📦 Заказ выдан"
        item = order["item_id"]
        product = (
            link(order["title"], "products/" + quote(item, safe=""))
            if re.fullmatch(r"[0-9a-fA-F-]{36}", item)
            else safe(order["title"])
        )
        text = (
            f"<b>{title}</b>\nдля <b>{self.seller()}</b>\n\n"
            f"<b>Товар:</b> {product}\n<b>Сумма:</b> {price(order['price'])}\n"
            f"<b>Покупатель:</b> {self.buyer(order)}\n\n"
            f"<b>Ссылка на чат:</b> {link('Открыть чат', 'chats/' + quote(chat_id, safe=''))}\n"
            f"<b>Заказ:</b> {link('Открыть заказ', 'deal/' + quote(order_id, safe=''))}"
        )
        if kind in {"confirmed", "review"}:
            if order["rating"] is None:
                text += "\n\n<b>⭐ Отзыв покупателя:</b> пока нет.\nОткройте чат, чтобы попросить покупателя поделиться впечатлениями."
            else:
                text += f"\n\n<b>Оценка:</b> {safe(order['rating'], 10)} ⭐"
                cached = self.db.get("order_review:" + order_id)
                if cached:
                    review = json.loads(self.db.decrypt(cached))
                    if review.get("text"):
                        text += "\n\n<b>Текст отзыва:</b>\n" + safe(review["text"], 2500)
            return Card(text, markup([[("🧾 Заказ", "card:order:" + str(order["rid"]))]]))
        from .order_progress import progress

        text += progress(self.db, order, self.engine.tz)
        if kind == "new" and order["stage"] == "ignored":
            text += (
                "\n\n🧩 При получении заказа привязка к автовыдаче не найдена. Откройте «Привязка товара»."
            )
        return Card(text, markup(self.chat_keys(chat_id, order)))

    def message(self, payload):
        data = json.loads(payload)
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("chat_id"), str)
            or not isinstance(data.get("text"), str)
        ):
            raise ValueError("Invalid chat card")
        chat_id = data["chat_id"]
        order = self.db.one(
            "SELECT rowid rid,* FROM orders WHERE chat_id=? AND buyer_id=? ORDER BY created_at DESC LIMIT 1",
            (chat_id, data.get("buyer_id", "")),
        )
        identity = order or ({"buyer_name": data["buyer_name"]} if data.get("buyer_name") else None)
        buyer = self.buyer(identity, data.get("buyer_id") or "не указан")
        shown = display_text(data["text"])
        system = data.get("source") == "playerok" or shown != data["text"]
        if data.get("message_id"):
            from .media import Media

            images = Media(self.db).attachments(data["message_id"])
            if images:
                shown = f"📷 Фотографий: {len(images)}\n" + shown
        header = "📣 Новое сообщение от Playerok" if system else "✉️ Новое сообщение от клиента"
        text = (
            f"<b>{header}</b>\nдля <b>{self.seller()}</b>\n\n"
            + ("" if system else f"<b>Покупатель:</b> {buyer}\n\n")
            + safe(shown, 1200)
            + "\n\n"
            + f"<b>Ссылка на чат:</b> {link('Открыть чат', 'chats/' + quote(chat_id, safe=''))}"
        )

        return Card(text, markup(self.chat_keys(chat_id, order)))

    def daily(self, start, end):
        analytics = Analytics(self.db)
        rows = analytics.orders(start, end)
        summary = analytics.summary(rows, start, end)
        begin = datetime.fromtimestamp(start, self.engine.tz)
        finish = datetime.fromtimestamp(end, self.engine.tz)
        zone = "МСК" if self.engine.tz.key == "Europe/Moscow" else self.engine.tz.key
        known = summary["cost"] + summary["promotion"] + summary["bonus_cost"] + (summary["commission"] or 0)
        profit = "Прибыль" if summary["complete"] else "Предварительная прибыль"
        reviews = sum(row["rating"] is not None for row in rows)
        return (
            f"<b>📊 Итоги за день</b>\nАккаунт: <b>{self.seller()}</b>\n"
            f"{begin:%d.%m %H:%M} — {finish:%d.%m %H:%M} {safe(zone, 40)}\n\n"
            f"🛍 Заказов за период: <b>{summary['orders']}</b>\n"
            f"💰 Выручка: <b>{price(summary['gross'])}</b>\n"
            f"💸 Известные расходы: {price(known)}\n"
            f"🚀 Из них продвижение: {price(summary['promotion'])}\n"
            f"📈 {profit}: <b>{price(summary['profit'])}</b>\n"
            f"⭐ Отзывы по этим заказам: {reviews}\n\n"
            + (
                "Все расходы учтены."
                if summary["complete"]
                else "Расчёт предварительный: добавьте комиссию и расходы, завершите текущие закупки."
            )
            + "\nВыручка — по подтверждённым заказам.\nПодробности и настройка отчёта — в «Аналитике»."
        )

    def route(self, data):
        if data in {"card:analytics", "card:reports"}:
            return "menu:analytics"
        if data == "card:inbox":
            return "s:inbox:new:0"
        parts = data.split(":")
        if len(parts) != 3 or not parts[2].isdigit():
            return None
        action, rid = parts[1:]
        if action == "provider":
            return (
                "x:provider:" + rid
                if self.db.one("SELECT id FROM providers WHERE id=?", (int(rid),))
                else None
            )
        if action in {"reply", "quick", "chat"}:
            if not self.db.one("SELECT id FROM chats WHERE rowid=?", (int(rid),)):
                return None
            return {"reply": "s:reply:", "quick": "s:quick:choose:", "chat": "s:chat:"}[action] + rid
        order = self.db.one("SELECT id,item_id FROM orders WHERE rowid=?", (int(rid),))
        if not order:
            return None
        if action == "history":
            return "orderhistory:" + rid
        if action == "lot":
            return "lot:" + order["item_id"]
        if action == "binding":
            return "orderbinding:" + rid
        if action in {"order", "sent", "refund"}:
            return action + ":" + order["id"]
        return None
