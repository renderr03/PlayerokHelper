import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from curl_cffi.requests import WebSocketTimeout
from test_external import configure
from test_telegram_ui import panel as panel

from shopbot.models import ServiceError, now
from shopbot.presence import Presence
from shopbot.simple_setup import service_domains


class Socket:
    def __init__(self, frames):
        self.frames = list(frames)
        self.sent = []
        self.closed = False

    async def send_json(self, frame):
        self.sent.append(frame)

    async def recv_json(self, **kwargs):
        if self.frames:
            frame = self.frames.pop(0)
            if isinstance(frame, Exception):
                raise frame
            return frame
        raise WebSocketTimeout("timeout")

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        self.closed = True


def market(online=True):
    return SimpleNamespace(
        configured=True,
        user_id="seller",
        graphql=AsyncMock(return_value={"user": {"id": "seller", "isOnline": online}}),
    )


async def test_presence_ack_before_subscribe_heartbeat_and_real_status(app):
    _, db, _, _ = app
    clock = [100.0]
    socket = Socket([{"type": "ping", "payload": {"nonce": "server"}}, {"type": "connection_ack"}])
    source = market()
    p = Presence(db, connector=lambda m: socket, clock=lambda: clock[0])
    await p.step(source)
    assert [f["type"] for f in socket.sent] == ["connection_init", "pong", "subscribe"]
    assert socket.sent[1]["payload"] == {"nonce": "server"}
    assert socket.sent[-1]["payload"]["variables"] == {"userId": "seller"}
    assert db.get("playerok_presence")["online"] is True
    clock[0] += 30
    await p.step(source)
    assert socket.sent[-1]["type"] == "ping"
    clock[0] += 80
    with pytest.raises(ServiceError, match="disconnected"):
        await p.step(source)
    assert socket.closed and db.get("playerok_presence")["online"] is None


async def test_presence_does_not_invent_online_if_site_reports_offline(app):
    _, db, _, _ = app
    p = Presence(db, connector=lambda _: Socket([{"type": "connection_ack"}]), clock=lambda: 100)
    await p.step(market(False))
    assert db.get("playerok_presence")["state"] == "connected"
    assert db.get("playerok_presence")["online"] is False
    await p.close()


async def test_presence_rejects_bad_ack_without_sending_subscription(app):
    _, db, _, _ = app
    socket = Socket([{"type": "connection_error", "payload": {"secret": "PRIVATE"}}])
    p = Presence(db, connector=lambda _: socket)
    with pytest.raises(ServiceError) as err:
        await p.step(market())
    assert "PRIVATE" not in str(err.value)
    assert not any(f["type"] == "subscribe" for f in socket.sent)
    assert socket.closed and db.get("playerok_presence")["state"] == "reconnecting"


async def test_presence_disabled_or_session_replaced_closes_old_socket(app):
    _, db, _, _ = app
    sockets = []

    def connect(_):
        s = Socket([{"type": "connection_ack"}])
        sockets.append(s)
        return s

    p = Presence(db, connector=connect, clock=lambda: 100)
    first, second = market(), market()
    await p.step(first)
    await p.step(second)
    assert len(sockets) == 2 and sockets[0].closed
    db.set("presence_enabled", False)
    await p.step(second)
    assert sockets[1].closed and db.get("playerok_presence")["state"] == "disabled"


async def test_subscription_error_clears_previous_online_status(app):
    _, db, _, _ = app
    socket = Socket([{"type": "connection_ack"}])
    source = market()
    p = Presence(db, connector=lambda _: socket, clock=lambda: 100)
    await p.step(source)
    socket.frames.append({"type": "next", "id": "presence", "payload": {"errors": [{"message": "PRIVATE"}]}})
    with pytest.raises(ServiceError):
        await p.step(source)
    assert db.get("playerok_presence")["online"] is None


async def test_presence_native_curl_websocket_handshake(app, monkeypatch):
    from aiohttp import web

    import shopbot.presence as module
    from shopbot.playerok_transport import PlayerokTransport

    _, db, _, _ = app
    observed = []

    async def handle(request):
        assert request.headers["Cookie"] == "token=TEST_ONLY"
        assert request.headers["User-Agent"] == "test-UA"
        assert request.headers["Origin"] == "https://playerok.com"
        ws = web.WebSocketResponse(protocols=["graphql-transport-ws"])
        await ws.prepare(request)
        async for message in ws:
            frame = json.loads(message.data)
            observed.append(frame)
            if frame["type"] == "connection_init":
                await ws.send_json({"type": "connection_ack"})
            elif frame["type"] == "subscribe":
                await ws.send_json({"type": "ping", "payload": {"test": 1}})
        return ws

    appserver = web.Application()
    appserver.router.add_get("/graphql", handle)
    runner = web.AppRunner(appserver)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    monkeypatch.setattr(module, "WS_URL", f"ws://127.0.0.1:{port}/graphql")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    transport = PlayerokTransport()
    source = market()
    source.client = SimpleNamespace(
        _transport=transport,
        headers=httpx.Headers(
            {
                "Cookie": "token=TEST_ONLY",
                "User-Agent": "test-UA",
                "Origin": "https://playerok.com",
                "Referer": "https://playerok.com/",
            }
        ),
    )
    p = Presence(db, clock=lambda: 100)
    try:
        await p.step(source)
        assert [f["type"] for f in observed][:2] == ["connection_init", "subscribe"]
        assert p.ws is not None
    finally:
        await p.close()
        await transport.aclose()
        await runner.cleanup()


@pytest.mark.parametrize(
    "title,expected",
    [
        ("Telegram просмотры", ["t.me"]),
        ("Подписчики ВКонтакте", ["vk.com", "www.vk.com", "vk.ru", "www.vk.ru"]),
        ("Просмотры", None),
        ("Telegram или YouTube", None),
    ],
)
def test_platform_selection_only_when_unambiguous(title, expected):
    assert service_domains({"name": title}) == expected


async def test_presence_ui_has_no_false_green_status(panel):
    ui, session, send = panel
    await send("/start")
    ui.db.set("playerok_presence", {"state": "connected", "online": False, "at": now(), "checked_at": now()})
    await send(callback="presence:home")
    assert "Playerok подтвердил онлайн" not in session.calls[-1].text
    await send(callback="presence:toggle")
    assert ui.db.get("presence_enabled") is False
    assert "Выключен" in session.calls[-1].text


async def test_product_and_provider_cards_have_no_manual_threshold_controls(panel):
    ui, session, send = panel
    _, pid = configure(ui.engine)
    await send("/start")
    for route in ["x:provider:" + str(pid), "product:details:1", "alerts:home"]:
        await send(callback=route)
        labels = [b.text.casefold() for row in session.calls[-1].reply_markup.inline_keyboard for b in row]
        assert not any("порог" in b or "курс для" in b or "лимит закупки" in b for b in labels)
    await send(callback="x:low:" + str(pid))
    assert "Введите валюту" not in session.calls[-1].text


async def test_kosell_can_be_saved_without_instruction_and_stale_save_is_invalid(panel):
    ui, session, send = panel
    item = "40ed7272-a692-44cd-b6ce-5d3d1cb2b086"
    await send(callback="bind:new")
    await send(item)
    await send(callback="s:bindtype:kosell")
    await send("Товар")
    await send(callback="v6:pickgame:0")
    await send("24")
    button = next(
        b.callback_data
        for row in session.calls[-1].reply_markup.inline_keyboard
        for b in row
        if b.callback_data and b.callback_data.startswith("binding_save:")
    )
    assert not ui.db.one("SELECT * FROM bindings")
    await send(callback=button)
    row = ui.db.one("SELECT * FROM bindings")
    assert row["instruction"] == "" and row["hours"] == 24 and row["product_id"]
    await send(callback=button)
    assert len(ui.db.all("SELECT * FROM bindings")) == 1
    assert "Предпросмотр уже закрыт" in session.calls[-1].text


async def test_smm_known_platform_skips_domains_and_instruction(panel):
    ui, session, send = panel
    _, pid = configure(ui.engine, preset="vingboost", item_id="existing")
    ui.db.set(
        "provider_catalog:" + str(pid),
        [{"id": "77", "name": "Telegram просмотры", "min": 10, "max": 10000, "rate": "2"}],
    )
    ui.db.set("provider_balance:" + str(pid), {"RUB": "1000"})
    await send(callback="x:new:smm")
    await send("40ed7272-a692-44cd-b6ce-5d3d1cb2b086")
    await send("Просмотры")
    await send(callback=f"x:choose:{pid}")
    # The catalog may be refreshed by the provider selector; retain the selected real service snapshot.
    ui.db.set(
        "provider_catalog:" + str(pid),
        [{"id": "77", "name": "Telegram просмотры", "min": 10, "max": 10000, "rate": "2"}],
    )
    await send(callback=f"x:service:{pid}:77")
    await send("500")
    context = await send.fsm.get_data()
    assert context["external_wizard"]["domains"] == ["t.me"]
    assert context["external_wizard"]["instruction"] == ""
    save = next(
        b.callback_data
        for row in session.calls[-1].reply_markup.inline_keyboard
        for b in row
        if b.callback_data and b.callback_data.startswith("x:save:")
    )
    await send(callback=save)
    assert ui.db.one("SELECT paused FROM bindings WHERE title='Просмотры'")["paused"] == 0
    assert not ui.engine.market.transitions
