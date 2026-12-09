"""Authenticated Playerok subscription heartbeat, independent of order processing."""

import asyncio
import json
import time
import uuid

from curl_cffi.requests import WebSocketError, WebSocketTimeout

from .models import ServiceError, now

WS_URL = "wss://ws.playerok.com/graphql"
USER_FIELDS = "... on User { id profile { id isOnline } } ... on UserFragment { id isOnline }"
SUBSCRIPTION = (
    "subscription userUpdated($userId: UUID) { userUpdated(userId: $userId) { " + USER_FIELDS + " } }"
)
QUERY = "query userPresence($id: UUID) { user(id: $id) { " + USER_FIELDS + " } }"


def online_value(payload):
    if not isinstance(payload, dict):
        return None
    profile = payload.get("profile")
    value = payload.get("isOnline", profile.get("isOnline") if isinstance(profile, dict) else None)
    return value if isinstance(value, bool) else None


class Presence:
    def __init__(self, db, connector=None, clock=time.monotonic):
        self.db, self.connector, self.clock = db, connector, clock
        self.market = self.ws = self.context = None
        self.last_rx = self.last_ping = 0
        self.last_check = 0
        self.nonce = None

    def status(self, state, **values):
        old = self.db.get("playerok_presence") or {}
        self.db.set("playerok_presence", {**old, "state": state, "at": now(), **values})

    async def close(self):
        context, self.context = self.context, None
        self.ws, self.market, self.nonce = None, None, None
        if context:
            try:
                async with asyncio.timeout(4):
                    await context.__aexit__(None, None, None)
            except (TimeoutError, WebSocketError, OSError):
                pass
        self.status("disconnected", online=None)

    async def connect(self, market):
        if self.connector:
            context = self.connector(market)
        else:
            transport = market.client._transport
            session = getattr(transport, "session", None)
            if session is None:
                raise ServiceError("playerok_presence_transport_unavailable")
            headers = {k: market.client.headers[k] for k in ("Cookie", "User-Agent", "Origin", "Referer")}
            headers["Sec-WebSocket-Protocol"] = "graphql-transport-ws"
            context = session.ws_connect(
                WS_URL,
                headers=headers,
                allow_redirects=False,
                max_message_size=1048576,
                ws_retry=None,
                timeout=12,
            )
        self.market = market
        self.ws = await context.__aenter__()
        self.context = context
        await self.ws.send_json(
            {
                "type": "connection_init",
                "payload": {
                    "x-gql-op": "ws-subscription",
                    "x-gql-path": "/chats/[id]",
                    "x-timezone-offset": -180,
                },
            }
        )
        async with asyncio.timeout(12):
            while True:
                try:
                    frame = await self.receive()
                except WebSocketTimeout:
                    continue
                if frame["type"] == "ping":
                    await self.ws.send_json({"type": "pong", "payload": frame.get("payload", {})})
                elif frame["type"] == "connection_ack":
                    break
                elif frame["type"] != "pong":
                    raise ServiceError("playerok_presence_ack_rejected")
        await self.ws.send_json(
            {
                "id": "presence",
                "type": "subscribe",
                "payload": {
                    "operationName": "userUpdated",
                    "query": SUBSCRIPTION,
                    "variables": {"userId": market.user_id},
                },
            }
        )
        self.last_rx = self.last_ping = self.clock()
        self.last_check = 0
        self.status("connected", online=None, connected_at=now())

    async def receive(self, timeout=1):
        frame = await self.ws.recv_json(timeout=timeout)
        if (
            not isinstance(frame, dict)
            or not isinstance(frame.get("type"), str)
            or len(json.dumps(frame)) > 1048576
        ):
            raise ServiceError("playerok_presence_invalid_frame")
        if frame["type"] in {"error", "connection_error", "complete"}:
            raise ServiceError("playerok_presence_subscription_closed")
        return frame

    async def step(self, market):
        market = getattr(market, "current", market)
        if not self.db.get("presence_enabled", True) or not getattr(market, "configured", False):
            if self.ws:
                await self.close()
            self.status(
                "disabled" if not self.db.get("presence_enabled", True) else "not_configured", online=None
            )
            return
        try:
            if self.market is not market:
                await self.close()
            if not getattr(market, "user_id", ""):
                await market.profile()
            if not self.ws:
                await self.connect(market)
            for attempt in range(5):
                try:
                    frame = await self.receive(timeout=1 if attempt == 0 else 0.05)
                except WebSocketTimeout:
                    break
                self.last_rx = self.clock()
                if frame["type"] == "ping":
                    await self.ws.send_json({"type": "pong", "payload": frame.get("payload", {})})
                elif frame["type"] == "next" and frame.get("id") == "presence":
                    payload = frame.get("payload") or {}
                    if not isinstance(payload, dict) or payload.get("errors"):
                        raise ServiceError("playerok_presence_subscription_rejected")
                    data = payload.get("data") or {}
                    if not isinstance(data, dict):
                        raise ServiceError("playerok_presence_invalid_frame")
                    user = data.get("userUpdated")
                    if isinstance(user, dict) and user.get("id") == market.user_id:
                        self.status("connected", online=online_value(user), checked_at=now())
            if self.clock() - self.last_rx > 75:
                raise ServiceError("playerok_presence_heartbeat_timeout")
            if self.clock() - self.last_ping >= 25:
                self.nonce = uuid.uuid4().hex
                await self.ws.send_json({"type": "ping", "payload": {"nonce": self.nonce}})
                self.last_ping = self.clock()
            if self.clock() - self.last_check >= 60:
                try:
                    result = await market.graphql(
                        "userPresence", {"id": market.user_id}, query=QUERY, fresh=True
                    )
                except ServiceError as exc:
                    if exc.retry_after:
                        self.last_check = self.clock() - 60 + exc.retry_after
                        return
                    raise
                user = result.get("user")
                if isinstance(user, dict) and user.get("id") == market.user_id:
                    self.status("connected", online=online_value(user), checked_at=now())
                self.last_check = self.clock()
        except asyncio.CancelledError:
            await self.close()
            raise
        except (WebSocketError, TimeoutError, ValueError, TypeError, OSError, ServiceError):
            await self.close()
            self.status("reconnecting", online=None)
            raise ServiceError("playerok_presence_disconnected") from None
