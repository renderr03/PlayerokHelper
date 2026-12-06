import io
import json
from dataclasses import replace
from decimal import Decimal
from unittest.mock import AsyncMock

import httpx
import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import EditMessageText, SendMessage
from conftest import order, telegram
from PIL import Image
from test_external import configure, prepare
from test_telegram_ui import panel as panel

from shopbot.conversations import Conversations
from shopbot.live_cards import LiveCards
from shopbot.media import MAX_BYTES, Media, PublicResolver, download_image, image_bytes
from shopbot.models import Message, ServiceError, now
from shopbot.rates import Rates
from shopbot.recipient_flow import targets


def jpg():
    out = io.BytesIO()
    Image.new("RGB", (40, 30), "purple").save(out, "PNG")
    return out.getvalue()


@pytest.mark.parametrize(
    "text,mode,result",
    [
        ("Вот канал: https://t.me/channel_test, спасибо", "smm", "https://t.me/channel_test"),
        ("Получатель @recipient_test", "stars", "recipient_test"),
        ("recipient_test", "stars", "recipient_test"),
        ("t.me/channel_test", "smm", "https://t.me/channel_test"),
        ("https://evil.example/test", "smm", None),
    ],
)
def test_plain_recipient_parsing(text, mode, result):
    assert targets(text, mode, ["t.me"]) == result


def test_ambiguous_recipient_rejected():
    with pytest.raises(ValueError):
        targets("@first_user или @second_user", "stars", [])


async def test_plain_yes_needs_delivered_current_prompt_and_owner(app):
    engine, db, market, _ = app
    supplier, _ = configure(engine)
    deal, _ = await prepare(engine, market)
    message = Message("yes", deal.chat_id, deal.buyer_id, "да", now() + 1)
    assert "не найдено" in await engine.external.message(message)
    assert not supplier.creates
    await engine.flush(telegram)
    assert "подтверждён" in await engine.external.message(replace(message, created_at=now() + 1))
    await engine.process(deal.id)
    assert len(supplier.creates) == 1
    assert await engine.external.message(replace(message, id="again")) is None
    await engine.process(deal.id)
    assert len(supplier.creates) == 1


async def test_old_yes_cannot_confirm_replaced_target(app):
    engine, db, market, _ = app
    configure(engine)
    deal, _ = await prepare(engine, market)
    await engine.flush(telegram)
    stale = Message("old-yes", deal.chat_id, deal.buyer_id, "+", now())
    await engine.external.message(replace(stale, text="Теперь @another_user"))
    await engine.flush(telegram)
    assert "не найдено" in await engine.external.message(stale)
    assert db.one("SELECT state FROM provider_orders")["state"] == "draft"
    assert await engine.external.message(replace(stale, user_id="other")) is None


async def test_multiple_orders_select_number_then_confirm_specific_purchase(app):
    engine, db, market, _ = app
    supplier, _ = configure(engine)
    first = order(engine, market, "one")
    order(engine, market, "two")
    await engine.process("one")
    await engine.process("two")
    m = Message("input", first.chat_id, first.buyer_id, "Канал: https://t.me/test_channel", now())
    response = await engine.external.message(m)
    assert "Ответьте номером" in response
    assert not db.one("SELECT order_id FROM provider_orders WHERE state='draft'")
    await engine.external.message(replace(m, id="choose", text="2", created_at=now() + 1))
    assert db.one("SELECT state FROM provider_orders WHERE order_id='two'")["state"] == "draft"
    assert "Выберите покупку" in await engine.external.message(replace(m, text="да"))
    await engine.flush(telegram)
    await engine.external.message(replace(m, text="подтвердить 2", created_at=now() + 1))
    await engine.process("two")
    assert len(supplier.creates) == 1
    assert db.one("SELECT state FROM provider_orders WHERE order_id='one'")["state"] == "waiting_input"


async def test_actual_buyer_order_fields_are_used_but_confirmed_before_purchase(app):
    engine, db, market, _ = app
    supplier, _ = configure(engine)
    deal = order(engine, market)
    market.deals[deal.id] = replace(deal, buyer_inputs=("Получатель @real_recipient",))
    engine.accept(market.deals[deal.id])
    await engine.process(deal.id)
    p = db.one("SELECT * FROM provider_orders")
    assert p["state"] == "draft"
    assert db.decrypt(p["destination"]) == "real_recipient"
    assert not supplier.creates


async def test_fx_sources_nominal_timestamp_and_purchase_snapshot(app):
    engine, db, market, _ = app
    supplier, _ = configure(engine)
    deal, token = await prepare(engine, market)
    from test_external import confirm

    await confirm(engine, deal, token)
    original = db.one("SELECT rub_rate FROM provider_orders")["rub_rate"]

    def transport(request):
        if request.url.host == "www.cbr.ru":
            from datetime import datetime, timezone

            date = datetime.now(timezone.utc).strftime("%d.%m.%Y")
            return httpx.Response(
                200,
                content=f'<ValCurs Date="{date}"><Valute><CharCode>USD</CharCode><Value>860,5</Value><Nominal>10</Nominal></Valute></ValCurs>'.encode(),
            )
        return httpx.Response(
            200,
            json={
                "tether": {"rub": 87, "last_updated_at": now()},
                "the-open-network": {"rub": 240, "last_updated_at": now()},
            },
        )

    rates = Rates(db, httpx.MockTransport(transport))
    await rates.refresh()
    assert rates.value("USD") == Decimal("86.05")
    assert rates.value("USDT") == 87
    assert rates.value("TON") == 240
    assert db.one("SELECT rub_rate FROM provider_orders")["rub_rate"] == original


@pytest.mark.parametrize("value,age", [("NaN", 0), ("-1", 0), ("1000", 0), ("90", 90000)])
def test_fx_rejects_invalid_stale_and_outlier(app, value, age):
    _, db, _, _ = app
    rates = Rates(db)
    rates.save("USD", "90", now(), "test", 86400)
    with pytest.raises(ValueError):
        rates.save("USD", value, now() - age, "test", 86400)
    assert rates.value("USD") == 90


async def test_partial_fx_failure_keeps_fresh_other_source(app):
    _, db, _, _ = app

    def transport(request):
        if request.url.host == "www.cbr.ru":
            return httpx.Response(503)
        return httpx.Response(
            200,
            json={
                "tether": {"rub": 85, "last_updated_at": now()},
                "the-open-network": {"rub": 60, "last_updated_at": now() - 8000},
            },
        )

    rates = Rates(db, httpx.MockTransport(transport))
    await rates.refresh()
    assert rates.value("USD") is None
    assert rates.value("TON") is None
    assert rates.value("USDT") == 85


async def test_order_notification_edits_same_message_after_restart(panel):
    ui, session, send = panel
    deal = order(ui.engine, ui.engine.market)
    initial = await ui.send_admin("42", "fallback", deal.id, "card:order:new")
    ui.engine.update(deal.id, stage="sending")
    ui.live_cards = LiveCards(ui)
    updated = await ui.send_admin("42", "fallback", deal.id, "card:order:delivered")
    assert updated == initial
    assert isinstance(session.calls[-1], EditMessageText)
    assert "Отправляем" in session.calls[-1].text
    assert len([c for c in session.calls if isinstance(c, SendMessage)]) == 1
    count = ui.db.one("SELECT count(*) n FROM order_timeline")["n"]
    await ui.live_cards.send("42", deal.id, "delivered")
    assert ui.db.one("SELECT count(*) n FROM order_timeline")["n"] == count


async def test_live_card_unknown_edit_result_never_sends_duplicate(panel, monkeypatch):
    ui, session, send = panel
    deal = order(ui.engine, ui.engine.market)
    await ui.send_admin("42", "fallback", deal.id, "card:order:new")
    ui.engine.update(deal.id, stage="sending")

    async def lost(**kwargs):
        raise TelegramNetworkError(method=EditMessageText(chat_id=42, text="x"), message="timeout")

    monkeypatch.setattr(ui.bot, "edit_message_text", lost)
    with pytest.raises(ServiceError) as err:
        await ui.send_admin("42", "fallback", deal.id, "card:order:delivered")
    assert err.value.ambiguous
    assert len([c for c in session.calls if isinstance(c, SendMessage)]) == 1


async def test_reviews_filters_edited_deleted_and_buttons(panel):
    ui, session, send = panel
    for n, rating, text in [("low", 2, "Есть вопрос"), ("good", 5, "Всё отлично"), ("empty", 3, "")]:
        deal = order(ui.engine, ui.engine.market, n)
        ui.engine.accept(replace(deal, rating=rating, review_text=text))
    await send("/start")
    await send(callback="reviews:home")
    assert "найдено 3" in session.calls[-1].text
    await send(callback="reviews:rating:low")
    assert "найдено 2" in session.calls[-1].text
    assert "Всё отлично" not in session.calls[-1].text
    await send(callback="reviews:rating:text")
    assert "найдено 2" in session.calls[-1].text
    ui.engine.accept(replace(ui.engine.market.deals["low"], rating=None, review_text=""))
    await send(callback="reviews:home")
    assert "Есть вопрос" not in session.calls[-1].text
    await send(callback="reviews:products:0")
    assert "Выберите товар" in session.calls[-1].text
    await send(callback="reviews:home")
    await send(callback="ui:back")
    assert "Профиль" in session.calls[-1].text


def test_images_validated_reencoded_and_encrypted(app):
    _, db, _, _ = app
    data = image_bytes(jpg())
    assert data.startswith(b"\xff\xd8")
    store = Media(db)
    key = store.save(data)
    assert store.load(key) == data
    assert db.one("SELECT ciphertext FROM media_objects")["ciphertext"].startswith("gAAAA")
    for invalid in [b"<svg></svg>", b"x" * (MAX_BYTES + 1)]:
        with pytest.raises(ValueError):
            image_bytes(invalid)


@pytest.mark.parametrize(
    "url",
    [
        "http://playerok.com/image",
        "https://127.0.0.1/image",
        "https://[::1]/image",
        "https://user:pass@example.com/x",
        "https://example.com:444/x",
    ],
)
async def test_media_rejects_unsafe_urls_before_request(url):
    with pytest.raises(ServiceError):
        await download_image(url)


async def test_media_dns_rebinding_private_addresses_rejected(monkeypatch):
    import aiohttp

    async def resolve(*args, **kwargs):
        return [{"host": "10.0.0.2"}]

    monkeypatch.setattr(aiohttp.resolver.ThreadedResolver, "resolve", resolve)
    resolver = PublicResolver()
    with pytest.raises(OSError):
        await resolver.resolve("public.example")
    await resolver.close()


async def test_media_uncertain_send_reconciles_attachment_ids_not_caption(app, monkeypatch):
    engine, db, market, _ = app
    media = Media(db)
    key = media.save(image_bytes(jpg()))
    db.enqueue("playerok", "chat", "Одинаковая подпись", "photo-test", purpose="manual_reply")
    oid = db.one("SELECT id FROM outbox WHERE dedup='photo-test'")["id"]
    db.execute("INSERT INTO outbox_media VALUES (?,?)", (oid, db.encrypt(json.dumps([{"id": key}]))))
    upload = AsyncMock(return_value="photo-id")

    async def send(chat, text, *, images):
        market.history.append(
            Message(
                "actual-image",
                chat,
                market.user_id,
                text,
                now(),
                images=({"id": images[0], "url": "https://example.org/photo"},),
            )
        )
        raise ServiceError("lost", ambiguous=True)

    monkeypatch.setattr(market, "upload_image", upload, raising=False)
    monkeypatch.setattr(market, "send_message", send)
    await engine.flush(telegram)
    assert db.one("SELECT state FROM outbox WHERE id=?", (oid,))["state"] == "uncertain"
    await engine.flush(telegram)
    assert db.one("SELECT state,remote_id FROM outbox WHERE id=?", (oid,)) == {
        "state": "sent",
        "remote_id": "actual-image",
    }
    assert upload.await_count == 1


async def test_media_empty_caption_is_not_confused_with_another_photo(app):
    _, db, _, _ = app
    db.enqueue("playerok", "chat", "", "image")
    row = db.one("SELECT * FROM outbox")
    media = Media(db)
    db.execute(
        "INSERT INTO outbox_media VALUES (?,?)",
        (row["id"], db.encrypt('[{"id":"local","remote":"expected"}]')),
    )
    assert not media.matches(
        row, Message("x", "chat", "seller", "", now(), images=({"id": "different"},)), ""
    )


async def test_photo_album_draft_preview_cleanup_and_double_send(panel, monkeypatch):
    from aiogram.types import File, PhotoSize

    ui, session, send = panel
    ui.db.execute("INSERT INTO chats(id) VALUES ('photos')")
    upload = AsyncMock(side_effect=["image1", "image2"])
    outgoing = AsyncMock(return_value="message-id")
    monkeypatch.setattr(ui.engine.market, "upload_image", upload, raising=False)
    monkeypatch.setattr(ui.engine.market, "send_message", outgoing)
    monkeypatch.setattr(
        ui.bot,
        "get_file",
        AsyncMock(
            return_value=File(file_id="f", file_unique_id="u", file_path="photos/a.jpg", file_size=1000)
        ),
    )

    async def download(path, destination, **kwargs):
        destination.write(jpg())

    monkeypatch.setattr(ui.bot, "download_file", download)
    await send(callback="s:reply:1")
    photo = [PhotoSize(file_id="f", file_unique_id="u", width=40, height=30, file_size=1000)]
    await send(photo=photo, caption="Скриншоты для покупателя", media_group_id="album")
    await send(photo=photo, media_group_id="album")
    context = await send.fsm.get_data()
    assert len(context["reply_images"]) == 2
    assert context["reply_text"] == "Скриншоты для покупателя"
    assert "Фотографий: 2 / 10" in session.calls[-1].text
    nonce = context["reply_nonce"]
    await send(callback="reply_send:" + nonce)
    assert "Ответ отправлен покупателю" in session.calls[-1].text
    await send(callback="reply_send:" + nonce)
    outgoing.assert_awaited_once_with("photos", "Скриншоты для покупателя", images=["image1", "image2"])
    rows = ui.db.all("SELECT * FROM outbox WHERE purpose='manual_reply'")
    assert len(rows) == 1
    assert len(Media(ui.db).outbound(rows[0]["id"])) == 2
    assert ui.db.decrypt(rows[0]["ciphertext"]) == "Скриншоты для покупателя"


async def test_cancel_photo_draft_does_not_leak_into_other_chat(panel, monkeypatch):
    ui, session, send = panel
    for chat in ["A", "B"]:
        ui.db.execute("INSERT INTO chats(id) VALUES (?)", (chat,))
    await send(callback="s:reply:1")
    key = Media(ui.db).save(image_bytes(jpg()))
    await send.fsm.update_data(reply_images=[key], reply_text="A", reply_nonce="old")
    await send(callback="ui:cancel")
    await send(callback="s:reply:2")
    assert not (await send.fsm.get_data()).get("reply_images")
    await send("Ответ B")
    context = await send.fsm.get_data()
    await send(callback="reply_send:" + context["reply_nonce"])
    row = ui.db.one("SELECT * FROM outbox WHERE purpose='manual_reply'")
    assert row["target"] == "B" and Media(ui.db).outbound(row["id"]) is None


async def test_photo_limit_and_admin_gate(panel, monkeypatch):
    ui, session, send = panel
    from aiogram.types import PhotoSize

    photo = [PhotoSize(file_id="f", file_unique_id="u", width=40, height=30, file_size=1000)]
    await send(photo=photo, user=999)
    assert not session.calls
    ui.db.execute("INSERT INTO chats(id) VALUES ('photos')")
    await send(callback="s:reply:1")
    await send.fsm.update_data(reply_images=["test"] * 10)
    getter = AsyncMock()
    monkeypatch.setattr(ui.bot, "get_file", getter)
    await send(photo=photo)
    assert "до 10" in session.calls[-1].text
    getter.assert_not_awaited()


async def test_incoming_photo_album_is_durable_and_caption_preserved(panel, monkeypatch):
    ui, session, send = panel
    message = Message(
        "album",
        "chat",
        "buyer",
        "Смотрите проблему",
        now(),
        images=(
            {"id": "remote-one", "url": "https://cdn.example/a"},
            {"id": "remote-two", "url": "https://cdn.example/b"},
        ),
    )
    ui.db.set("admins", [42])
    await Conversations(ui.engine).handle(message)
    item = ui.db.one("SELECT * FROM outbox WHERE purpose='card:message'")
    assert item
    downloader = AsyncMock(return_value=image_bytes(jpg()))
    monkeypatch.setattr("shopbot.media_ui.download_image", downloader)
    from types import SimpleNamespace

    group = AsyncMock(return_value=[SimpleNamespace(message_id=100), SimpleNamespace(message_id=101)])
    monkeypatch.setattr(ui.bot, "send_media_group", group)
    payload = json.loads(ui.db.decrypt(item["ciphertext"]))
    await ui.send_admin("42", json.dumps(payload), purpose="card:message")
    await ui.send_admin("42", json.dumps(payload), purpose="card:message")
    group.assert_awaited_once()
    assert "Смотрите проблему" in session.calls[-1].text
    assert "Фотографий: 2" in session.calls[-1].text
    assert downloader.await_count == 2


async def test_media_download_failure_keeps_original_chat_access(panel, monkeypatch):
    ui, session, send = panel
    m = Message(
        "fail-image",
        "chat",
        "buyer",
        "Подпись",
        now(),
        images=({"id": "r", "url": "https://cdn.example/no"},),
    )
    Media(ui.db).incoming(m)
    monkeypatch.setattr(
        "shopbot.media_ui.download_image", AsyncMock(side_effect=ServiceError("media_download_failed"))
    )
    await ui.send_admin(
        "42",
        json.dumps({"chat_id": "chat", "buyer_id": "buyer", "text": "Подпись", "message_id": m.id}),
        purpose="card:message",
    )
    assert "Открыть чат" in session.calls[-1].text
    assert "Подпись" in session.calls[-1].text


async def test_playerok_multipart_upload_and_image_send_contract():
    from shopbot.playerok import Playerok

    calls = []

    def transport(request):
        calls.append(request)
        if "multipart/form-data" in request.headers.get("Content-Type", ""):
            assert b"uploadChatImageIntoTemporaryStore" in request.content
            assert b"variables.file" in request.content
            assert b"image/jpeg" in request.content
            return httpx.Response(
                200, json={"data": {"uploadChatImageIntoTemporaryStore": {"id": "uploaded"}}}
            )
        payload = json.loads(request.content)
        assert payload["variables"]["input"]["imagesIds"] == ["uploaded"]
        return httpx.Response(200, json={"data": {"createChatMessage": {"id": "message"}}})

    api = Playerok({"cookie": "token=fake", "user_agent": "test"}, transport=httpx.MockTransport(transport))
    try:
        uploaded = await api.upload_image("chat", image_bytes(jpg()))
        assert await api.send_message("chat", "caption", images=[uploaded]) == "message"
        assert len(calls) == 2
    finally:
        await api.close()


async def test_playerok_photo_parser_and_deleted_review():
    from shopbot.models import utc
    from shopbot.playerok import Playerok

    def transport(request):
        if request.method == "GET" and request.url.params.get("operationName") == "chatMessages":
            value = {
                "chatMessages": {
                    "edges": [
                        {
                            "node": {
                                "id": "image-message",
                                "user": {"id": "buyer"},
                                "text": "caption",
                                "createdAt": utc(now()),
                                "images": [{"id": "img", "url": "https://cdn.example/photo"}],
                            }
                        }
                    ],
                    "pageInfo": {"hasNextPage": False},
                }
            }
        else:
            value = {
                "deal": {
                    "id": "order",
                    "item": {"id": "item", "user": {"id": "seller"}, "price": 99, "name": "Product"},
                    "user": {"id": "buyer"},
                    "chat": {"id": "chat"},
                    "status": "CONFIRMED",
                    "createdAt": utc(now()),
                    "testimonial": {"rating": 5, "text": "Deleted text", "status": "DELETED"},
                }
            }
        return httpx.Response(200, json={"data": value})

    api = Playerok({"cookie": "token=fake", "user_agent": "test"}, transport=httpx.MockTransport(transport))
    api.user_id = "seller"
    try:
        images = await api.messages("chat")
        assert images[0].images[0]["id"] == "img" and images[0].text == "caption"
        deal = await api.deal("order")
        assert deal.rating is None and not deal.review_text
    finally:
        await api.close()


async def test_history_button_from_live_card_opens_history_and_returns(panel):
    ui, session, send = panel
    deal = order(ui.engine, ui.engine.market)
    ui.engine.update(deal.id, stage="sending")
    await ui.send_admin("42", "fallback", deal.id, "card:order:new")
    button = next(
        b.callback_data
        for row in session.calls[-1].reply_markup.inline_keyboard
        for b in row
        if b.text == "🕒 История"
    )
    await send(callback=button)
    assert "История заказа" in session.calls[-1].text
    assert "Отправляем" in session.calls[-1].text
    await send(callback="ui:back")
    assert "Заказ" in session.calls[-1].text


async def test_photo_with_recipient_caption_is_also_forwarded_to_admin(app):
    engine, db, market, _ = app
    configure(engine)
    deal = order(engine, market)
    await engine.process(deal.id)
    db.set("admins", [42])
    await Conversations(engine).handle(
        Message(
            "recipient-photo",
            deal.chat_id,
            deal.buyer_id,
            "Вот @recipient_user",
            now(),
            images=({"id": "img", "url": "https://cdn.example/a"},),
        )
    )
    assert db.one("SELECT state FROM provider_orders")["state"] == "draft"
    assert db.one("SELECT id FROM outbox WHERE purpose='card:message'")


async def test_fixed_confirmation_number_does_not_change_when_neighbor_finishes(app):
    engine, db, market, _ = app
    configure(engine)
    order(engine, market, "one")
    two = order(engine, market, "two")
    await engine.process("one")
    await engine.process("two")
    await engine.external.input(engine.order("two"), "@recipient_two")
    await engine.flush(telegram)
    db.execute("UPDATE provider_orders SET state='completed' WHERE order_id='one'")
    response = await engine.external.message(
        Message("confirm-two", two.chat_id, two.buyer_id, "подтвердить 2", now() + 1)
    )
    assert "подтверждён" in response
    assert db.one("SELECT state FROM provider_orders WHERE order_id='two'")["state"] == "ready"


async def test_reviews_refresh_returns_immediately_and_syncs_in_background(panel):
    from types import SimpleNamespace

    from shopbot.runtime import Runtime

    ui, session, send = panel
    deal = order(ui.engine, ui.engine.market)
    ui.engine.market.deals[deal.id] = replace(deal, rating=5, review_text="Свежий отзыв")
    await send("/start")
    await send(callback="reviews:refresh")
    assert "обновляются в фоне" in session.calls[-1].text
    assert ui.engine.order(deal.id)["rating"] is None
    runtime = Runtime(SimpleNamespace(), ui.db, ui.engine, ui)
    await runtime.reviews_cycle()
    assert ui.engine.order(deal.id)["rating"] == 5
    await send(callback="reviews:home")
    assert "Свежий отзыв" in session.calls[-1].text
    assert not ui.db.get("reviews_pending")["ids"]


def test_image_retention_keeps_pending_and_deletes_old_completed(app):
    _, db, _, _ = app
    media = Media(db)
    protected = media.save(image_bytes(jpg()))
    old = media.save(b"encrypted-old-test")
    db.execute("UPDATE media_objects SET created_at=?", (now() - 31 * 86400,))
    db.enqueue("playerok", "chat", "", "old-pending-image")
    row = db.one("SELECT id FROM outbox WHERE dedup='old-pending-image'")
    db.execute(
        "INSERT INTO outbox_media VALUES (?,?)", (row["id"], db.encrypt(json.dumps([{"id": protected}])))
    )
    media.prune()
    assert media.load(protected)
    with pytest.raises(ServiceError, match="media_expired"):
        media.load(old)


def test_removed_buyer_fields_do_not_remain_as_autofill(app):
    engine, db, market, _ = app
    deal = order(engine, market)
    engine.accept(replace(deal, buyer_inputs=("@old_recipient",)))
    assert db.get("buyer_inputs:" + deal.id)
    engine.accept(replace(deal, buyer_inputs=()))
    assert db.get("buyer_inputs:" + deal.id) is None


async def test_photo_preview_clips_caption_and_cleans_up_on_navigation(panel, monkeypatch):
    from types import SimpleNamespace

    from aiogram.methods import DeleteMessage

    ui, session, send = panel
    ui.db.execute("INSERT INTO chats(id) VALUES ('preview')")
    await send(callback="s:reply:1")
    key = Media(ui.db).save(image_bytes(jpg()))
    await send.fsm.update_data(reply_images=[key], reply_text="😀" * 600, reply_nonce="preview")
    photo = AsyncMock(return_value=SimpleNamespace(message_id=9099))
    monkeypatch.setattr(ui.bot, "send_photo", photo)
    await send(callback="reply_view")
    caption = photo.call_args.kwargs["caption"]
    assert len(caption.encode("utf-16-le")) <= 2048
    assert "Предпросмотр ответа" in session.calls[-1].text
    await send(callback="menu:home")
    assert any(isinstance(c, DeleteMessage) and c.message_id == 9099 for c in session.calls)
    assert not (await send.fsm.get_data()).get("reply_nonce")


async def test_unknown_telegram_album_outcome_is_not_blindly_replayed(panel, monkeypatch):
    ui, session, send = panel
    from aiogram.methods import SendPhoto

    m = Message(
        "uncertain-album",
        "chat",
        "buyer",
        "caption",
        now(),
        images=({"id": "a", "url": "https://cdn.example/a"},),
    )
    Media(ui.db).incoming(m)
    monkeypatch.setattr("shopbot.media_ui.download_image", AsyncMock(return_value=image_bytes(jpg())))
    photo = AsyncMock(
        side_effect=TelegramNetworkError(method=SendPhoto(chat_id=42, photo="x"), message="timeout")
    )
    monkeypatch.setattr(ui.bot, "send_photo", photo)
    payload = json.dumps({"chat_id": "chat", "buyer_id": "buyer", "text": "caption", "message_id": m.id})
    for _ in range(2):
        with pytest.raises(ServiceError) as err:
            await ui.send_admin("42", payload, purpose="card:message")
        assert err.value.ambiguous
    photo.assert_awaited_once()


async def test_failed_preview_cleanup_does_not_block_menu(panel, monkeypatch):
    from aiogram.methods import DeleteMessage

    ui, session, send = panel
    await send("/start")
    await send.fsm.update_data(reply_preview_ids=[9099])
    monkeypatch.setattr(
        ui.bot,
        "delete_message",
        AsyncMock(
            side_effect=TelegramNetworkError(
                method=DeleteMessage(chat_id=42, message_id=9099), message="timeout"
            )
        ),
    )
    await send(callback="menu:profile")
    assert "Профиль магазина" in session.calls[-1].text
