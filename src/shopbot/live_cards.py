"""One persistent order notification per administrator, separate from the menu panel."""

import asyncio
import hashlib

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest

from .models import now


def fingerprint(card):
    return hashlib.sha256((card.text + card.keyboard.model_dump_json()).encode()).hexdigest()


class LiveCards:
    def __init__(self, ui):
        self.ui, self.db = ui, ui.db
        self.lock = asyncio.Lock()

    async def send(self, target, oid, kind):
        async with self.lock:
            card = self.ui.cards.order(oid, kind)
            if not card:
                raise ValueError("Missing order")
            previous = self.db.one(
                "SELECT * FROM live_order_cards WHERE target=? AND order_id=?", (str(target), oid)
            )
            digest = fingerprint(card)
            if previous:
                if previous["fingerprint"] == digest:
                    return str(previous["message_id"])
                try:
                    await self.ui.bot.edit_message_text(
                        chat_id=int(target),
                        message_id=previous["message_id"],
                        text=card.text,
                        parse_mode="HTML",
                        disable_web_page_preview=True,
                        reply_markup=card.keyboard,
                    )
                except TelegramBadRequest as exc:
                    if "message is not modified" not in exc.message.lower():
                        # Only a definitive deletion permits a replacement. An unknown
                        # network result must never create a second notification.
                        if "message to edit not found" not in exc.message.lower():
                            raise
                        previous = None
            if not previous:
                result = await self.ui.bot.send_message(
                    int(target),
                    card.text,
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                    reply_markup=card.keyboard,
                )
                mid = result.message_id
            else:
                mid = previous["message_id"]
            self.db.execute(
                "INSERT INTO live_order_cards VALUES (?,?,?,?,?) ON CONFLICT(target,order_id) DO UPDATE SET message_id=excluded.message_id,fingerprint=excluded.fingerprint,updated_at=excluded.updated_at",
                (str(target), oid, mid, digest, now()),
            )
            return str(mid)

    async def refresh(self):
        rows = self.db.all(
            "SELECT c.target,c.order_id,o.market_status,o.stage FROM live_order_cards c JOIN orders o ON o.id=c.order_id WHERE o.created_at>=? AND c.updated_at<=? ORDER BY c.updated_at LIMIT 20",
            (now() - 30 * 86400, now() - 5),
        )
        for row in rows:
            if not self.db.is_admin(row["target"]):
                self.db.execute(
                    "DELETE FROM live_order_cards WHERE target=? AND order_id=?",
                    (row["target"], row["order_id"]),
                )
                continue
            kind = (
                "confirmed"
                if row["market_status"] in {"CONFIRMED", "CONFIRMED_AUTOMATICALLY"}
                else "refund"
                if row["market_status"] == "ROLLED_BACK"
                else "details"
            )
            try:
                await self.send(row["target"], row["order_id"], kind)
                self.db.execute(
                    "UPDATE live_order_cards SET updated_at=? WHERE target=? AND order_id=?",
                    (now(), row["target"], row["order_id"]),
                )
            except TelegramAPIError:
                # The normal delivery queue owns notifications; refresh is best effort.
                self.db.execute(
                    "UPDATE live_order_cards SET updated_at=? WHERE target=? AND order_id=?",
                    (now() + 55, row["target"], row["order_id"]),
                )
