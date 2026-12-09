"""Administrator photo drafts and durable incoming image albums."""

import asyncio
import io
import json
import uuid

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramRetryAfter
from aiogram.types import BufferedInputFile, InputMediaPhoto

from .media import MAX_BYTES, MAX_IMAGES, Media, download_image, image_bytes
from .models import ServiceError, now
from .presentation import clip, markup, safe


class LimitedBuffer(io.BytesIO):
    def write(self, data):
        if self.tell() + len(data) > MAX_BYTES:
            raise ValueError("Изображение больше 8 МБ")
        return super().write(data)


class MediaUI:
    async def clear_photo_preview(self, state, chat_id):
        context = await state.get_data()
        for mid in context.get("reply_preview_ids", []):
            try:
                async with asyncio.timeout(2):
                    await self.bot.delete_message(chat_id, mid)
            except (TelegramAPIError, TimeoutError):
                pass
        await state.update_data(reply_preview_ids=[])

    async def photo_input(self, message, state):
        context = await state.get_data()
        if not context.get("chat_id"):
            return await message.answer("Сначала откройте чат и нажмите «Ответить».")
        image = message.photo[-1] if message.photo else message.document
        if not image or (image.file_size or 0) > MAX_BYTES:
            return await message.answer("📷 Пришлите фото до 8 МБ.")
        seen = context.get("reply_image_updates", [])
        if message.message_id in seen:
            return
        images = context.get("reply_images", [])
        if len(images) >= MAX_IMAGES:
            return await message.answer(
                "В одном ответе до 10 фотографий. Отправьте этот альбом, затем подготовьте следующий."
            )
        try:
            file = await self.bot.get_file(image.file_id)
            if not file.file_path or (file.file_size or 0) > MAX_BYTES:
                raise ValueError("Изображение больше 8 МБ")
            buffer = LimitedBuffer()
            await self.bot.download_file(file.file_path, destination=buffer, timeout=20)
            data = image_bytes(buffer.getvalue())
        except (ValueError, ServiceError, TelegramAPIError) as exc:
            return await message.answer(
                str(exc)
                if isinstance(exc, ValueError)
                else "Не удалось загрузить фото. Пришлите его ещё раз."
            )
        images.append(Media(self.db).save(data))
        await self.clear_photo_preview(state, message.chat.id)
        await state.update_data(reply_images=images, reply_image_updates=seen + [message.message_id])
        return await self.reply_preview(
            message, state, message.caption if message.caption is not None else context.get("reply_text", "")
        )

    async def view_photo_preview(self, message, state):
        context = await state.get_data()
        images = context.get("reply_images", [])
        if not images or not context.get("reply_nonce"):
            return await message.answer("Предпросмотр уже закрыт. Подготовьте ответ заново.")
        await self.clear_photo_preview(state, message.chat.id)
        data = [
            InputMediaPhoto(
                media=BufferedInputFile(Media(self.db).load(key), filename="image.jpg"),
                caption=clip(context.get("reply_text", ""), 1024) if i == 0 else None,
            )
            for i, key in enumerate(images)
        ]
        if len(data) == 1:
            result = await self.bot.send_photo(message.chat.id, data[0].media, caption=data[0].caption)
            ids = [result.message_id]
        else:
            result = await self.bot.send_media_group(message.chat.id, data)
            ids = [m.message_id for m in result]
        await state.update_data(reply_preview_ids=ids)
        return await self.media_reply_preview(message, state, context.get("reply_text", ""))

    async def queue_reply(self, message, state, nonce):
        context = await state.get_data()
        if nonce != context.get("reply_nonce") or (
            not context.get("reply_text") and not context.get("reply_images")
        ):
            return await message.answer("Предпросмотр устарел. Подготовьте ответ заново.")
        with self.db.transaction():
            self.db.execute("INSERT OR IGNORE INTO chats(id) VALUES (?)", (context["chat_id"],))
            dedup = "operator_reply:" + nonce
            self.db.enqueue(
                "playerok", context["chat_id"], context.get("reply_text", ""), dedup, purpose="manual_reply"
            )
            row = self.db.one("SELECT id FROM outbox WHERE dedup=?", (dedup,))
            if context.get("reply_images"):
                self.db.execute(
                    "INSERT OR IGNORE INTO outbox_media VALUES (?,?)",
                    (
                        row["id"],
                        self.db.encrypt(json.dumps([{"id": key} for key in context["reply_images"]])),
                    ),
                )
        await self.clear_photo_preview(state, message.chat.id)
        await state.clear()
        await self.engine.send_manual_reply(row["id"])
        return await self.reply_status(message, row["id"])

    async def reply_status(self, message, outbox_id):
        row = self.db.one(
            "SELECT b.state,c.rowid rid FROM outbox b JOIN chats c ON c.id=b.target "
            "WHERE b.id=? AND b.channel='playerok' AND b.purpose='manual_reply'",
            (outbox_id,),
        )
        if not row:
            return await message.answer("Ответ больше не доступен.")
        status = row["state"]
        text = {
            "sent": "✅ Ответ отправлен покупателю.",
            "sending": "⏳ Отправляем ответ в Playerok.",
            "pending": (
                "⏳ Playerok пока не принял ответ. Бот повторит отправку."
                if self.db.get("live_enabled")
                else "🔌 Нет связи с Playerok. Бот отправит ответ после восстановления подключения."
            ),
            "uncertain": "🔄 Playerok не подтвердил отправку. Бот сверяет историю переписки.",
            "failed": "⚠️ Playerok отклонил отправку. Откройте переписку, чтобы подготовить новый ответ.",
            "cancelled": "✖️ Отправка отменена.",
        }[status]
        keys = []
        if status in {"sending", "pending", "uncertain"}:
            keys.append([("🔄 Проверить отправку", f"reply_status:{outbox_id}")])
        keys.append([("‹ В чат", "s:chat:" + str(row["rid"]))])
        return await message.answer(text, reply_markup=markup(keys))

    async def incoming_photos(self, target, payload):
        message_id = payload.get("message_id")
        if not message_id:
            return
        media = Media(self.db)
        attachments = media.attachments(message_id)
        if not attachments:
            return
        key = "media-delivery:" + str(target) + ":" + message_id
        delivery = self.db.get(key) or {}
        if delivery.get("state") == "sent":
            return
        if delivery.get("state") == "sending":
            raise ServiceError("telegram_media_outcome_unknown", ambiguous=True)
        keys = []
        failed = 0
        for attachment in attachments:
            try:
                local = attachment.get("local")
                if not local:
                    local = attachment["local"] = media.save(await download_image(attachment["url"]))
                keys.append(local)
            except ServiceError:
                failed += 1
        self.db.execute(
            "UPDATE message_media SET ciphertext=? WHERE message_id=?",
            (self.db.encrypt(json.dumps(attachments)), message_id),
        )
        if not keys:
            return  # The accompanying card retains a link to the original chat.
        self.db.set(key, {"state": "sending", "at": now()})
        caption = "📷 Фото от " + str(payload.get("buyer_name") or "покупателя")[:80]
        images = [
            InputMediaPhoto(
                media=BufferedInputFile(media.load(k), filename="image.jpg"),
                caption=caption if i == 0 else None,
            )
            for i, k in enumerate(keys)
        ]
        try:
            if len(images) == 1:
                sent = [await self.bot.send_photo(int(target), images[0].media, caption=caption)]
            else:
                sent = await self.bot.send_media_group(int(target), images)
        except (TelegramBadRequest, TelegramRetryAfter):
            self.db.set(key, {"state": "rejected", "at": now()})
            raise
        self.db.set(
            key, {"state": "sent", "ids": [r.message_id for r in sent], "failed": failed, "at": now()}
        )

    async def media_reply_preview(self, message, state, text):
        from .telegram_ui import Form

        context = await state.get_data()
        if len(text) > 3500 or (not text and not context.get("reply_images")):
            return await message.answer("✉️ Пришлите текст до 3500 символов или фотографии с подписью.")
        nonce = uuid.uuid4().hex[:12]
        await state.update_data(reply_text=text, reply_nonce=nonce)
        await state.set_state(Form.reply)
        count = len(context.get("reply_images", []))
        keys = [[("✉️ Отправить", "reply_send:" + nonce)]]
        if count:
            keys.append([("📷 Посмотреть фото", "reply_view")])
        keys.append([("✖️ Отмена", "ui:cancel")])
        body = safe(text, 3500)
        if len(body) > 3500:
            body = safe(text, 800)
        return await message.answer(
            "<b>✉️ Предпросмотр ответа</b>\n\n"
            + body
            + (f"\n\n📷 Фотографий: {count} / 10" if count else "")
            + "\n\nМожно добавить фото или изменить текст. Затем нажмите «Отправить».",
            parse_mode="HTML",
            reply_markup=markup(keys),
        )
