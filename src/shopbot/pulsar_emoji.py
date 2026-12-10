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
FALLBACK_PACK = "StatusEmojis"
STYLED_METHODS = (SendMessage, SendDocument, EditMessageText, EditMessageCaption, EditMessageReplyMarkup)
LINE_ICON = re.compile(r"^(<b>)?([^\s<]+)(?=\s|</b>)", re.MULTILINE)
STATUS_SIGN = r"([🟢🔴🟡⚪🟠⚫✅❌⏸]\ufe0f?)"
STATUS_SUFFIX = re.compile(r":\s+" + STATUS_SIGN + r"(?=\s|$)")
STATUS_LINE = re.compile(
    r"^(?:<b>)?(?:Автоматизация|Автовыставление|Автоподнятие|Автоснятие|"
    r"Автовозврат|Подключение|Статус|Playerok|KOSell|Уведомления):(?:</b>)?[ \t]+"
    + STATUS_SIGN
    + r"(?=[ \t]|</b>|$)",
    re.MULTILINE,
)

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
    "⚙": ("🛠", "🔧"),
    "🧰": ("⚙", "🛠", "🔧"),
    "📝": ("📋", "✍"),
    "📤": ("✉", "📩"),
    "📥": ("📦", "⬇"),
    "📋": ("🧾", "📝"),
    "✅": ("✔", "☑", "🟢"),
    "❌": ("✖", "🔴"),
    "⚪": ("⬜", "⚫"),
    "🟡": ("🟨", "🟠"),
    "⚠": ("❗", "🟡"),
    "⏸": ("⏹", "⚪"),
    "🕒": ("⏰", "⏳", "🕓"),
    "🔄": ("🔁", "♻"),
    "🔗": ("🌐",),
    "🔌": ("🔗", "⚡"),
    "🔍": ("🔎",),
    "🔑": ("🗝", "🔐"),
    "➕": ("✚",),
    "🗑": ("❌", "✖"),
    "↩": ("🔙", "⬅"),
    "‹": ("🔙", "⬅"),
    "🚀": ("📈", "⚡"),
    "👁": ("🔎", "🔍"),
    "📌": ("📍",),
}


def normalized(emoji):
    return emoji.replace("\ufe0e", "").replace("\ufe0f", "")


class PulsarEmoji:
    def __init__(self, admins):
        self.admins = {str(admin) for admin in admins}
        self.icons = {}
        self.fallback = {}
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
            self.icons = self.pack_icons(pack)
            self.brand_icon = next(iter(self.icons.values()), None)
            try:
                async with asyncio.timeout(2):
                    fallback = await bot.get_sticker_set(FALLBACK_PACK)
                self.fallback = self.pack_icons(fallback)
            except (TimeoutError, TelegramAPIError):
                pass
            self.refresh_at = monotonic() + (21600 if self.icons and self.fallback else 300)

    @staticmethod
    def pack_icons(pack):
        icons = {}
        if pack.sticker_type == "custom_emoji":
            for sticker in pack.stickers:
                if sticker.emoji and re.fullmatch(r"[0-9]{1,20}", sticker.custom_emoji_id or ""):
                    icons.setdefault(normalized(sticker.emoji), sticker.custom_emoji_id)
        return icons

    def icon(self, emoji):
        key = normalized(emoji)
        variants = (key, *ALTERNATIVES.get(key, ()))
        return next((pack[e] for pack in (self.icons, self.fallback) for e in variants if e in pack), None)

    def button_icon(self, text):
        prefix, _, label = text.partition(" ")
        status = STATUS_SUFFIX.search(text)
        if status and (icon := self.icon(status[1])):
            label = text[: status.start()]
            if self.icon(prefix):
                label = label.partition(" ")[2]
            suffix = text[status.end() :].strip()
            return (f"{label}: {suffix}" if suffix else label), icon
        return (label, self.icon(prefix)) if label else (text, None)

    def decorate(self, method):
        changes = {}
        markup = method.reply_markup
        if isinstance(markup, InlineKeyboardMarkup):
            rows = []
            changed = False
            for row in markup.inline_keyboard:
                buttons = []
                for button in row:
                    if not button.icon_custom_emoji_id:
                        label, icon = self.button_icon(button.text)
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

                def add_status(match):
                    emoji = match[1]
                    icon = self.icon(emoji)
                    if not icon:
                        return match[0]
                    return match[0][: -len(emoji)] + f'<tg-emoji emoji-id="{icon}">{emoji}</tg-emoji>'

                rendered = STATUS_LINE.sub(add_status, rendered)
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
        styled = self.decorate(method) if self.icons or self.fallback else method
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
