from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity
from test_telegram_ui import panel as panel

from shopbot.pulsar_emoji import FALLBACK_PACK, PACK, PulsarEmoji


def sticker(emoji, uid):
    return SimpleNamespace(emoji=emoji, custom_emoji_id=uid)


def telegram_pack():
    return SimpleNamespace(
        sticker_type="custom_emoji",
        stickers=[sticker("🌀", "123"), sticker("👤", "456"), sticker("📦", "789")],
    )


async def test_theme_styles_menu_and_edit_without_creating_another_panel(panel, monkeypatch):
    ui, session, send = panel
    get_pack = AsyncMock(return_value=telegram_pack())
    monkeypatch.setattr(ui.bot, "get_sticker_set", get_pack)
    ui.bot.session.middleware(PulsarEmoji([42]))

    await send("/start")
    first = session.calls[-1]
    assert isinstance(first, SendMessage)
    assert '<tg-emoji emoji-id="123">🎮</tg-emoji> PlayerokHelper' in first.text
    profile = next(
        button
        for row in first.reply_markup.inline_keyboard
        for button in row
        if button.callback_data == "menu:profile"
    )
    assert profile.text == "Профиль" and profile.icon_custom_emoji_id == "456"
    panel_id = ui.panels[(ui.bot.id, 42, 42)].message_id
    await send(callback=profile.callback_data)
    update = session.calls[-1]
    assert isinstance(update, EditMessageText) and update.message_id == panel_id
    assert '<tg-emoji emoji-id="456">👤</tg-emoji>' in update.text
    assert [args.args for args in get_pack.await_args_list] == [(PACK,), (FALLBACK_PACK,)]


async def test_fallback_uses_original_markup_after_explicit_rejection():
    bot = SimpleNamespace(get_sticker_set=AsyncMock(return_value=telegram_pack()))
    theme = PulsarEmoji([42])
    original = EditMessageText(
        chat_id=42,
        message_id=17,
        text="<b>📦 Товары</b>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="📦 Каталог", callback_data="bindings:all")]]
        ),
    )
    request = AsyncMock(side_effect=[TelegramBadRequest(original, "BUTTON_ICON_CUSTOM_EMOJI_INVALID"), True])
    assert await theme(request, bot, original)
    styled = request.await_args_list[0].args[1]
    plain = request.await_args_list[1].args[1]
    assert styled.reply_markup.inline_keyboard[0][0].icon_custom_emoji_id == "789"
    assert plain is original and plain.reply_markup.inline_keyboard[0][0].text == "📦 Каталог"
    request.reset_mock(side_effect=True, return_value=True)
    await theme(request, bot, original)
    request.assert_awaited_once_with(bot, original)


async def test_no_retry_after_unknown_telegram_outcome():
    theme = PulsarEmoji([42])
    bot = SimpleNamespace(get_sticker_set=AsyncMock(return_value=telegram_pack()))
    method = SendMessage(chat_id=42, text="<b>📦 Товары</b>", parse_mode="HTML")
    request = AsyncMock(side_effect=TelegramNetworkError(method, "timeout"))
    with pytest.raises(TelegramNetworkError):
        await theme(request, bot, method)
    assert request.await_count == 1


async def test_unavailable_pack_is_cached_and_non_admin_is_untouched():
    theme = PulsarEmoji([42])
    lookup = AsyncMock(side_effect=TimeoutError)
    bot = SimpleNamespace(get_sticker_set=lookup)
    request = AsyncMock()
    foreign = SendMessage(chat_id=91, text="📦 Товары")
    await theme(request, bot, foreign)
    lookup.assert_not_awaited()
    original = foreign.model_copy(update={"chat_id": 42})
    await theme(request, bot, original)
    await theme(request, bot, original)
    lookup.assert_awaited_once_with(PACK)
    assert request.await_args.args[1] is original


def test_theme_keeps_entities_and_unmatched_button():
    theme = PulsarEmoji([42])
    theme.icons = {"📦": "123"}
    method = SendMessage(
        chat_id=42,
        text="📦 Пример",
        parse_mode="HTML",
        entities=[MessageEntity(type="bold", offset=0, length=2)],
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🧪 Проверить", callback_data="preview:lot:test")]]
        ),
    )
    assert theme.decorate(method) is method


def test_theme_uses_status_and_semantic_fallback_icons():
    theme = PulsarEmoji([42])
    theme.icons = {"🚀": "111", "🟩": "222"}
    theme.fallback = {"🟢": "333", "🗑": "444"}
    method = SendMessage(
        chat_id=42,
        text='<b>Статус:</b> 🟢 работает\n<a href="https://example.org/">Автоматизация: 🟢</a>',
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🚀 Автоподнятие: 🟢 вкл", callback_data="bump")],
                [InlineKeyboardButton(text="🗑 Удалить из бота", callback_data="delete")],
            ]
        ),
    )
    styled = theme.decorate(method)
    assert '<b>Статус:</b> <tg-emoji emoji-id="222">🟢</tg-emoji>' in styled.text
    assert '<a href="https://example.org/">Автоматизация: 🟢</a>' in styled.text
    toggle, remove = [row[0] for row in styled.reply_markup.inline_keyboard]
    assert (toggle.text, toggle.icon_custom_emoji_id) == ("Автоподнятие: вкл", "222")
    assert (remove.text, remove.icon_custom_emoji_id) == ("Удалить из бота", "444")
