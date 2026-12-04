"""Use Telegram's Pulsar emoji set for the administrator interface."""

import asyncio
import re
from time import monotonic

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.methods import (
    EditMessageCaption,
    EditMessageReplyMarkup,
    EditMessageText,
    SendDocument,
    SendMessage,
)
from aiogram.types import InlineKeyboardMarkup

PACK = "pulsar_pulse_by_PulsarMarketBot"
STYLED_METHODS = (SendMessage, SendDocument, EditMessageText, EditMessageCaption, EditMessageReplyMarkup)
LINE_ICON = re.compile(r"^(<b>)?([^\s<]+)(?=\s|</b>)", re.MULTILINE)

# A matching emoji is preferred. Each alternative has the same role in the UI.
ALTERNATIVES = {
    "🏠": ("🏡",),
    "⭐": ("🌟", "✨"),
    "🟢": ("🟩", "✅"),
    "🔴": ("🟥", "❌"),
    "📈": ("📊",),
    "📊": ("📈",),
    "🛍": ("🛒", "📦"),
    "📦": ("🛍", "🛒"),
    "🧾": ("📋",),
    "✉": ("📩", "💬"),
    "⌛": ("⏳",),
    "🔎": ("🔍",),
    "👤": ("👥",),
    "💜": ("⚡",),
    "⚙": ("🛠",),
}


def normalized(emoji):
    return emoji.replace("\ufe0e", "").replace("\ufe0f", "")


class PulsarEmoji:
    def __init__(self, admins):
        self.admins = {str(admin) for admin in admins}
        self.icons = {}
        self.brand_icon = None
        self.refresh_at = 0.0
        self.resume_at = 0.0
        self.lock = asyncio.Lock()

    async def load(self, bot):
        if self.refresh_at > monotonic():
            return
        async with self.lock:
            if self.refresh_at > monotonic():
                return
            try:
                async with asyncio.timeout(2):
                    pack = await bot.get_sticker_set(PACK)
            except (TimeoutError, TelegramAPIError):
                self.refresh_at = monotonic() + 300
                return
            icons = {}
            if pack.sticker_type == "custom_emoji":
                for sticker in pack.stickers:
                    if sticker.emoji and re.fullmatch(r"[0-9]{1,20}", sticker.custom_emoji_id or ""):
                        icons.setdefault(normalized(sticker.emoji), sticker.custom_emoji_id)
            self.icons = icons
            self.brand_icon = next(iter(icons.values()), None)
            self.refresh_at = monotonic() + (21600 if icons else 300)

    def icon(self, emoji):
        key = normalized(emoji)
        return next((self.icons[e] for e in (key, *ALTERNATIVES.get(key, ())) if e in self.icons), None)

    def decorate(self, method):
        changes = {}
        markup = method.reply_markup
        if isinstance(markup, InlineKeyboardMarkup):
            rows = []
            changed = False
            for row in markup.inline_keyboard:
                buttons = []
                for button in row:
                    emoji, _, label = button.text.partition(" ")
                    icon = self.icon(emoji) if label and not button.icon_custom_emoji_id else None
                    if icon:
                        button = button.model_copy(update={"text": label, "icon_custom_emoji_id": icon})
                        changed = True
                    buttons.append(button)
                rows.append(buttons)
            if changed:
                changes["reply_markup"] = InlineKeyboardMarkup(inline_keyboard=rows)
        if getattr(method, "parse_mode", None) == "HTML":
            field = "text" if hasattr(method, "text") else "caption"
            entities = "entities" if field == "text" else "caption_entities"
            value = getattr(method, field, None)
            if value and not getattr(method, entities, None):

                def add_icon(match):
                    prefix, emoji = match.groups()
                    icon = self.icon(emoji)
                    if emoji == "🎮" and value.startswith(" PlayerokHelper</b>", match.end()):
                        icon = icon or self.brand_icon
                    if icon:
                        return f'{prefix or ""}<tg-emoji emoji-id="{icon}">{emoji}</tg-emoji>'
                    return match[0]

                rendered = LINE_ICON.sub(add_icon, value)
                if rendered != value:
                    changes[field] = rendered
        return method.model_copy(update=changes) if changes else method

    async def __call__(self, make_request, bot, method):
        if (
            not isinstance(method, STYLED_METHODS)
            or str(method.chat_id) not in self.admins
            or monotonic() < self.resume_at
        ):
            return await make_request(bot, method)
        await self.load(bot)
        styled = self.decorate(method) if self.icons else method
        if styled is method:
            return await make_request(bot, method)
        try:
            return await make_request(bot, styled)
        except TelegramBadRequest as exc:
            reason = exc.message.casefold().replace("_", " ")
            if not any(marker in reason for marker in ("emoji", "button icon", "premium", "fragment")):
                raise
            # A rejected request has no side effects. Keep the original text
            # and buttons usable if the bot cannot send custom emoji.
            self.resume_at = monotonic() + 300
            return await make_request(bot, method)
