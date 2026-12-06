"""Persist meaningful transitions without storing credentials or recipient data."""

from datetime import datetime

from .models import now
from .ui_texts import issue_text, stage_label

MARKET = {
    "PENDING": "Ожидает оплаты",
    "PAID": "Оплачен",
    "SENT": "Ждём подтверждения покупателя",
    "CONFIRMED": "Подтверждён покупателем",
    "CONFIRMED_AUTOMATICALLY": "Подтверждён площадкой",
    "ROLLED_BACK": "Средства возвращены",
}
EXTERNAL = {
    "waiting_input": "👤 Ждём получателя",
    "draft": "💬 Ждём подтверждения получателя",
    "ready": "⏳ Готов к запуску",
    "creating": "📤 Передаём поставщику",
    "processing": "⚙️ Поставщик выполняет заказ",
    "completed": "✅ Поставщик выполнил заказ",
    "partial": "⏸ Поставщик выполнил заказ частично",
    "review": "⏸ Выполнение приостановлено",
    "cancelled": "↩️ Заказ поставщика отменён",
}


def state(db, order):
    p = db.one("SELECT state FROM provider_orders WHERE order_id=?", (order["id"],))
    return ":".join(
        [
            order["market_status"],
            order["stage"],
            p["state"] if p else "",
            "problem" if order["problem"] else "",
        ]
    )


def label(value):
    market, stage, external, problem = value.split(":")
    if market in {"CONFIRMED", "CONFIRMED_AUTOMATICALLY", "ROLLED_BACK"}:
        return MARKET[market]
    if problem:
        return "⏸ По заказу открыт спор"
    if stage in {"failed", "review", "cancelled"} or (stage == "ignored" and market != "SENT"):
        return stage_label(stage)
    if market == "SENT":
        return MARKET[market]
    return EXTERNAL.get(external, stage_label(stage))


def record(db, order):
    if not order:
        return
    value = state(db, order)
    last = db.one(
        "SELECT state FROM order_timeline WHERE order_id=? ORDER BY id DESC LIMIT 1", (order["id"],)
    )
    if not last or last["state"] != value:
        db.execute(
            "INSERT INTO order_timeline(order_id,state,created_at) VALUES (?,?,?)",
            (order["id"], value, now()),
        )


def progress(db, order, tz):
    record(db, order)
    value = state(db, order)
    text = "\n\n<b>" + label(value) + "</b>"
    if order["error"]:
        text += "\n" + issue_text(order["error"])
    p = db.one("SELECT remains FROM provider_orders WHERE order_id=?", (order["id"],))
    if p and p["remains"] is not None:
        text += f"\nОсталось выполнить: {p['remains']}"
    last = db.one(
        "SELECT created_at FROM order_timeline WHERE order_id=? ORDER BY id DESC LIMIT 1", (order["id"],)
    )
    text += "\n🕒 " + datetime.fromtimestamp(last["created_at"], tz).strftime("%d.%m %H:%M")
    return text
