"""Plain-language recipient input, scoped choices and acknowledged confirmations."""

import asyncio
import json
import re

from .models import ServiceError, now


def targets(text, mode, domains, *, keep_reference=False):
    from .external import destination_for

    found = re.findall(
        r"https://[^\s<>]+|(?<![\w/])t\.me/[^\s<>]+|(?<![\w])@[A-Za-z][A-Za-z0-9_]{3,31}\b", text
    )
    if not found and mode == "stars" and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", text):
        found = [text]
    result = {}
    for value in found:
        value = value.rstrip(".,!;)")
        if value.startswith("t.me/"):
            value = "https://" + value
        try:
            normalized = destination_for(mode, value, domains)
            if value != normalized or normalized not in result:
                result[normalized] = value
        except ValueError:
            continue
    if len(result) > 1:
        raise ValueError("В сообщении несколько получателей. Пришлите одну ссылку или один @username.")
    return next(iter(result.values() if keep_reference else result), None)


class RecipientFlow:
    def pending_recipients(self, chat, buyer):
        return self.db.all(
            "SELECT o.*,p.rowid recipient_number,p.state provider_state,p.confirmation,p.confirm_expires,p.updated_at prompt_at "
            "FROM orders o JOIN provider_orders p ON p.order_id=o.id "
            "WHERE o.chat_id=? AND o.buyer_id=? AND o.historical=0 AND o.problem=0 "
            "AND o.market_status='PAID' AND p.state IN ('waiting_input','draft','ready') "
            "ORDER BY o.created_at,o.id",
            (chat, buyer),
        )

    def confirmation_hint(self, order):
        rows = self.pending_recipients(order["chat_id"], order["buyer_id"])
        if len(rows) == 1:
            return "Для запуска ответьте «да» или «+». Подтверждение действует 5 минут."
        number = next((r["recipient_number"] for r in rows if r["id"] == order["id"]), None)
        return f"Для запуска ответьте «подтвердить {number}». Подтверждение действует 5 минут."

    async def simple_message(self, message):
        text = message.text.strip()
        if text.startswith("!"):
            return None
        rows = self.pending_recipients(message.chat_id, message.user_id)
        if not rows:
            return None
        confirmation = re.fullmatch(r"(?:да|\+|подтверждаю|подтвердить(?:\s+(\d+))?)", text.casefold())
        key = "recipient_choice:" + message.chat_id + ":" + message.user_id
        if confirmation:
            row = (
                next((r for r in rows if str(r["recipient_number"]) == confirmation[1]), None)
                if confirmation[1]
                else rows[0]
                if len(rows) == 1
                else None
            )
            if row is None:
                return "Выберите покупку: отправьте «подтвердить» и номер:\n" + "\n".join(
                    f"{r['recipient_number']}. {r['title'][:120]}" for r in rows
                )
            sent = self.db.one(
                "SELECT id,created_at FROM outbox WHERE dedup=? AND channel='playerok' AND state='sent'",
                ("external-draft:" + str(row["confirmation"]),),
            )
            acknowledged = self.db.get("outbox_ack:" + str(sent["id"])) if sent else None
            if (
                row["provider_state"] != "draft"
                or row["confirm_expires"] <= now()
                or not sent
                or acknowledged is None
                or message.created_at < acknowledged
            ):
                return "Актуальное подтверждение не найдено. Пришлите получателя заново и дождитесь сообщения с его данными."
            async with self.engine._locks.setdefault(row["id"], asyncio.Lock()):
                try:
                    fresh = await self.engine.fetch_deal(row["id"])
                except ServiceError:
                    return None
                self.engine.accept(fresh)
                current = self.db.one("SELECT * FROM provider_orders WHERE order_id=?", (row["id"],))
                if (
                    fresh.status != "PAID"
                    or fresh.problem
                    or fresh.buyer_id != message.user_id
                    or fresh.chat_id != message.chat_id
                    or not current
                    or current["confirm_expires"] <= now()
                    or current["state"] != "draft"
                    or current["confirmation"] != row["confirmation"]
                ):
                    return "Данные заказа изменились. Откройте актуальное сообщение по покупке."
                self.db.execute("UPDATE provider_orders SET state='ready' WHERE order_id=?", (row["id"],))
            return "✅ Получатель подтверждён. Заказ передаётся в обработку."
        if text.isdigit():
            saved = self.db.get(key)
            choice = json.loads(self.db.decrypt(saved)) if saved else {}
            index = int(text) - 1
            if (
                choice.get("at", 0) < now() - 300
                or message.created_at <= choice.get("at", 0)
                or not 0 <= index < len(choice.get("orders", []))
            ):
                return None
            oid = choice["orders"][index]
            row = next((r for r in rows if r["id"] == oid), None)
            self.db.set(key, None)
            if not row:
                return "Покупка уже обновилась. Пришлите получателя ещё раз."
            value = choice["values"].get(oid)
        else:
            matches = {}
            try:
                for row in rows:
                    value = targets(
                        text, row["module"], self.binding(row["item_id"])["domains"], keep_reference=True
                    )
                    if value:
                        matches[row["id"]] = value
            except ValueError as exc:
                return str(exc)
            if not matches:
                return None
            if len(rows) > 1:
                choices = [r for r in rows if r["id"] in matches]
                self.db.set(
                    key,
                    self.db.encrypt(
                        json.dumps({"at": now(), "orders": [r["id"] for r in choices], "values": matches})
                    ),
                )
                return (
                    "У вас несколько заказов. Для какой покупки эти данные? Ответьте номером:\n"
                    + "\n".join(f"{i + 1}. {r['title'][:120]}" for i, r in enumerate(choices))
                )
            row = rows[0]
            value = matches.get(row["id"])
        if not value:
            return None
        async with self.engine._locks.setdefault(row["id"], asyncio.Lock()):
            try:
                fresh = await self.engine.fetch_deal(row["id"])
            except ServiceError:
                return None
            self.engine.accept(fresh)
            if (
                fresh.status != "PAID"
                or fresh.problem
                or fresh.chat_id != message.chat_id
                or fresh.buyer_id != message.user_id
            ):
                return "Покупка уже обновилась. Откройте актуальный заказ."
            current = self.db.one("SELECT state FROM provider_orders WHERE order_id=?", (row["id"],))
            if not current or current["state"] not in {"waiting_input", "draft", "ready"}:
                return "Заказ уже передан поставщику. Получатель больше не меняется."
            try:
                await self.input(self.engine.order(row["id"]), value, confirm_bare=True)
            except (ServiceError, ValueError, KeyError, TypeError, ArithmeticError):
                self.db.notify(
                    "🧾 Не удалось принять получателя. Откройте заказ и подключение поставщика.",
                    "recipient-error:" + row["id"] + ":" + message.id,
                    order_id=row["id"],
                )
                return "Не удалось принять данные. Продавцу отправлена информация о заказе."
        return "Данные приняты. Получатель указан в сообщении по вашему заказу."
