"""Built-in Telegram Mini App / Web Panel server with HMAC initData authentication."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import uuid
from datetime import datetime
from importlib.resources import files
from urllib.parse import parse_qsl

from aiohttp import web

from . import __version__
from .analytics import Analytics
from .lot_settings import mode as lot_mode
from .models import now

log = logging.getLogger("shopbot.webapp")


def verify_init_data(
    init_data: str,
    bot_token: str,
    admins: set[int] | list[int],
    *,
    max_age: int = 86400,
    now_ts: float | None = None,
) -> dict | None:
    """Validate Telegram WebApp initData signature and verify admin membership."""
    if not init_data or not bot_token:
        return None
    pairs = parse_qsl(init_data, keep_blank_values=True)
    data = dict(pairs)
    received_hash = data.get("hash")
    auth_raw = data.get("auth_date")
    if not received_hash or not auth_raw:
        return None
    try:
        auth_date = int(auth_raw)
    except ValueError:
        return None
    current = now() if now_ts is None else now_ts
    if auth_date > current + 300 or current - auth_date > max_age:
        return None
    check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs) if k != "hash")
    secret = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    expected = hmac.new(secret, check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received_hash):
        return None
    user_raw = data.get("user")
    if not user_raw:
        return None
    try:
        user = json.loads(user_raw)
        uid = int(user["id"])
    except (ValueError, KeyError, TypeError):
        return None
    admin_ids = {int(a) for a in admins}
    if uid not in admin_ids:
        return None
    return user


def _safe_decrypt(db, value: str) -> str:
    try:
        return db.decrypt(value)
    except Exception:
        return "[зашифровано]"


TG_USER_KEY = web.RequestKey("tg_user", dict)


def create_app(
    engine,
    bot_token: str,
    admins: set[int] | list[int],
    *,
    demo_mode: bool = False,
) -> web.Application:
    db = engine.db
    admin_ids = {int(a) for a in admins}

    @web.middleware
    async def security_and_auth(request: web.Request, handler):
        if request.path.startswith("/api/") and request.path != "/api/health":
            if not demo_mode:
                init_data = request.headers.get("X-Telegram-Init-Data", "")
                user = verify_init_data(init_data, bot_token, admin_ids)
                if not user:
                    return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
                request[TG_USER_KEY] = user
            else:
                request[TG_USER_KEY] = {"id": next(iter(admin_ids), 0), "first_name": "Demo"}
        response = await handler(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    async def index(_request: web.Request) -> web.Response:
        html = files("shopbot").joinpath("webapp_ui.html").read_text(encoding="utf-8")
        return web.Response(text=html, content_type="text/html", charset="utf-8")

    async def health(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "version": __version__})

    async def overview(request: web.Request) -> web.Response:
        try:
            days = max(1, min(365, int(request.query.get("days", "7"))))
        except ValueError:
            days = 7
        analytics = Analytics(db)
        start = now() - days * 86400
        summary = analytics.summary(start=start)
        pnl = analytics.by_item(start=start)
        problems = db.one("SELECT count(*) n FROM orders WHERE problem=1")["n"]
        pending_chats = db.one("SELECT count(DISTINCT chat_id) n FROM chat_messages WHERE needs_reply=1")["n"]
        snapshot = db.get("connection_snapshot") or {}
        return web.json_response(
            {
                "ok": True,
                "version": __version__,
                "days": days,
                "paused": bool(db.get("paused")),
                "live_enabled": bool(db.get("live_enabled")),
                "fee_percent": db.get("fee_percent"),
                "margin_alert_percent": db.get("margin_alert_percent", 10),
                "problems": problems,
                "pending_chats": pending_chats,
                "summary": summary,
                "pnl": pnl,
                "services": _sanitized_services(db, snapshot),
            }
        )

    async def store_pause(request: web.Request) -> web.Response:
        payload = await _read_json(request)
        if payload is None or "paused" not in payload:
            return web.json_response({"ok": False, "error": "invalid_payload"}, status=400)
        paused = bool(payload["paused"])
        db.set("paused", paused)
        db.audit("webapp_pause", str(paused))
        return web.json_response({"ok": True, "paused": paused})

    async def list_products(_request: web.Request) -> web.Response:
        rows = db.all("SELECT * FROM bindings ORDER BY title, item_id")
        free_stock = {
            r["item_id"]: r["n"]
            for r in db.all("SELECT item_id, count(*) n FROM stock WHERE state='free' GROUP BY item_id")
        }
        free_own = {
            r["item_id"]: r["n"]
            for r in db.all(
                "SELECT item_id, count(*) n FROM own_accounts WHERE state='free' GROUP BY item_id"
            )
        }
        items = []
        for b in rows:
            iid = b["item_id"]
            mode = lot_mode(b)
            margin = db.get("margin:" + iid) or {}
            stock_count = (
                free_stock.get(iid, 0)
                if mode == "stock"
                else free_own.get(iid)
                if mode == "own_rent"
                else None
            )
            items.append(
                {
                    "item_id": iid,
                    "title": b["title"] or iid,
                    "module": mode,
                    "product_id": b.get("product_id"),
                    "hours": b.get("hours"),
                    "quantity": b.get("quantity", 1),
                    "max_cost": b.get("max_cost", 0),
                    "margin_min": b.get("margin_min"),
                    "paused": bool(b["paused"]),
                    "enabled": not b["paused"],
                    "hidden_by_bot": bool(b["hidden_by_bot"]),
                    "hide_reason": b.get("hide_reason"),
                    "auto_restore": bool(b["auto_restore"]),
                    "auto_bump": bool(b["auto_bump"]),
                    "bump_interval": b.get("bump_interval", 3600),
                    "free_stock": stock_count,
                    "margin": margin if isinstance(margin, dict) else {},
                }
            )
        return web.json_response({"ok": True, "items": items})

    async def update_product(request: web.Request) -> web.Response:
        item_id = request.match_info["item_id"]
        binding = db.one("SELECT * FROM bindings WHERE item_id=?", (item_id,))
        if not binding:
            return web.json_response({"ok": False, "error": "not_found"}, status=404)
        payload = await _read_json(request)
        if payload is None:
            return web.json_response({"ok": False, "error": "invalid_payload"}, status=400)
        updates: dict[str, object] = {}
        if "enabled" in payload:
            updates["paused"] = 0 if payload["enabled"] else 1
        elif "paused" in payload:
            updates["paused"] = 1 if payload["paused"] else 0
        if "auto_bump" in payload:
            updates["auto_bump"] = 1 if payload["auto_bump"] else 0
        if "auto_restore" in payload:
            updates["auto_restore"] = 1 if payload["auto_restore"] else 0
        if "bump_interval" in payload:
            try:
                interval = int(payload["bump_interval"])
            except (TypeError, ValueError):
                return web.json_response({"ok": False, "error": "invalid_interval"}, status=400)
            if not 60 <= interval <= 604800:
                return web.json_response({"ok": False, "error": "invalid_interval"}, status=400)
            updates["bump_interval"] = interval
        if "margin_min" in payload:
            raw_min = payload["margin_min"]
            if raw_min is None or raw_min == "":
                updates["margin_min"] = None
            else:
                try:
                    updates["margin_min"] = int(raw_min)
                except (TypeError, ValueError):
                    return web.json_response({"ok": False, "error": "invalid_margin"}, status=400)
        if "quantity" in payload:
            try:
                qty = int(payload["quantity"])
            except (TypeError, ValueError):
                return web.json_response({"ok": False, "error": "invalid_quantity"}, status=400)
            if not 1 <= qty <= 100:
                return web.json_response({"ok": False, "error": "invalid_quantity"}, status=400)
            updates["quantity"] = qty
        if updates:
            cols = ", ".join(f"{k}=?" for k in updates)
            db.execute(f"UPDATE bindings SET {cols} WHERE item_id=?", [*updates.values(), item_id])
            db.audit("webapp_product_update", item_id)
        return web.json_response({"ok": True, "item_id": item_id})

    async def upload_stock(request: web.Request) -> web.Response:
        item_id = request.match_info["item_id"]
        binding = db.one("SELECT item_id, module, fulfillment FROM bindings WHERE item_id=?", (item_id,))
        if not binding:
            return web.json_response({"ok": False, "error": "not_found"}, status=404)
        payload = await _read_json(request)
        if payload is None:
            return web.json_response({"ok": False, "error": "invalid_payload"}, status=400)
        raw_lines = payload.get("lines")
        if isinstance(raw_lines, str):
            lines = raw_lines.splitlines()
        elif isinstance(raw_lines, list):
            lines = [str(x) for x in raw_lines]
        else:
            return web.json_response({"ok": False, "error": "lines_required"}, status=400)
        cost = payload.get("cost")
        if cost in ("", None):
            cost_val = None
        else:
            try:
                cost_val = int(cost)
            except (TypeError, ValueError):
                return web.json_response({"ok": False, "error": "invalid_cost"}, status=400)
        try:
            added = db.add_stock(item_id, lines, cost=cost_val)
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        free = db.one("SELECT count(*) n FROM stock WHERE item_id=? AND state='free'", (item_id,))["n"]
        return web.json_response({"ok": True, "added": added, "free": free})

    async def list_orders(request: web.Request) -> web.Response:
        try:
            limit = max(1, min(200, int(request.query.get("limit", "50"))))
        except ValueError:
            limit = 50
        problem_only = request.query.get("problem") in {"1", "true", "yes"}
        sql = (
            "SELECT id, item_id, buyer_id, buyer_name, chat_id, market_status, created_at, "
            "price, title, module, stage, cost, problem, delivered_at "
            "FROM orders "
        )
        args: list[object] = []
        if problem_only:
            sql += "WHERE problem=1 "
        sql += "ORDER BY created_at DESC LIMIT ?"
        args.append(limit)
        rows = db.all(sql, args)
        return web.json_response({"ok": True, "orders": rows})

    async def list_chats(request: web.Request) -> web.Response:
        try:
            limit = max(1, min(100, int(request.query.get("limit", "30"))))
        except ValueError:
            limit = 30
        chat_rows = db.all(
            "SELECT c.id, c.operator_paused, c.last_buyer_at, c.last_seller_at, "
            "coalesce((SELECT sum(needs_reply) FROM chat_messages m WHERE m.chat_id=c.id), 0) AS unread, "
            "(SELECT buyer_name FROM orders o WHERE o.chat_id=c.id ORDER BY o.created_at DESC LIMIT 1) AS buyer_name, "
            "(SELECT ciphertext FROM chat_messages m WHERE m.chat_id=c.id ORDER BY m.created_at DESC LIMIT 1) AS last_cipher, "
            "(SELECT created_at FROM chat_messages m WHERE m.chat_id=c.id ORDER BY m.created_at DESC LIMIT 1) AS last_at, "
            "(SELECT sender FROM chat_messages m WHERE m.chat_id=c.id ORDER BY m.created_at DESC LIMIT 1) AS last_sender "
            "FROM chats c ORDER BY coalesce(last_at, last_buyer_at, 0) DESC LIMIT ?",
            (limit,),
        )
        chats = []
        for c in chat_rows:
            preview = _safe_decrypt(db, c["last_cipher"]) if c.get("last_cipher") else ""
            chats.append(
                {
                    "id": c["id"],
                    "buyer_name": c.get("buyer_name") or c["id"],
                    "operator_paused": bool(c.get("operator_paused")),
                    "unread": int(c.get("unread") or 0),
                    "last_sender": c.get("last_sender") or "",
                    "last_text": preview[:200],
                    "last_at": c.get("last_at") or c.get("last_buyer_at") or 0,
                }
            )
        return web.json_response({"ok": True, "chats": chats})

    async def chat_history(request: web.Request) -> web.Response:
        chat_id = request.match_info["chat_id"]
        msgs = db.all(
            "SELECT id, sender, ciphertext, created_at, needs_reply "
            "FROM chat_messages WHERE chat_id=? ORDER BY created_at DESC LIMIT 60",
            (chat_id,),
        )
        msgs.reverse()
        buyer = db.one(
            "SELECT buyer_name FROM orders WHERE chat_id=? ORDER BY created_at DESC LIMIT 1",
            (chat_id,),
        )
        items = [
            {
                "id": m["id"],
                "sender": m["sender"],
                "text": _safe_decrypt(db, m["ciphertext"]),
                "created_at": m["created_at"],
                "needs_reply": bool(m["needs_reply"]),
            }
            for m in msgs
        ]
        return web.json_response(
            {
                "ok": True,
                "chat_id": chat_id,
                "buyer_name": (buyer or {}).get("buyer_name") or chat_id,
                "messages": items,
            }
        )

    async def chat_reply(request: web.Request) -> web.Response:
        chat_id = request.match_info["chat_id"]
        payload = await _read_json(request)
        if payload is None:
            return web.json_response({"ok": False, "error": "invalid_payload"}, status=400)
        text = str(payload.get("text") or "").strip()
        if not text or len(text) > 2000:
            return web.json_response({"ok": False, "error": "invalid_text"}, status=400)
        nonce = uuid.uuid4().hex
        with db.transaction():
            db.execute("INSERT OR IGNORE INTO chats(id) VALUES (?)", (chat_id,))
            dedup = "webapp_reply:" + nonce
            db.enqueue("playerok", chat_id, text, dedup, purpose="manual_reply")
            row = db.one("SELECT id FROM outbox WHERE dedup=?", (dedup,))
        await engine.send_manual_reply(row["id"])
        db.execute("UPDATE chat_messages SET needs_reply=0 WHERE chat_id=?", (chat_id,))
        return web.json_response({"ok": True, "outbox_id": row["id"]})

    async def get_promotion(request: web.Request) -> web.Response:
        try:
            days = max(1, min(90, int(request.query.get("days", "7"))))
        except ValueError:
            days = 7
        day = datetime.now(engine.tz).date().isoformat()
        spent_today = db.one(
            "SELECT coalesce(sum(amount),0) n FROM expenses WHERE day=? AND kind!='bonus' AND state IN ('reserved','paid')",
            (day,),
        )["n"]
        daily_budget = int(db.get("daily_budget") or 0)
        return web.json_response(
            {
                "ok": True,
                "paid_enabled": bool(db.get("paid_enabled")),
                "daily_budget": daily_budget,
                "action_limit": int(db.get("action_limit") or 0),
                "spent_today": spent_today,
                "remaining_today": max(0, daily_budget - spent_today),
                "promo_peak_enabled": bool(db.get("promo_peak_enabled")),
                "promo_peak_start": int(db.get("promo_peak_start", 10)),
                "promo_peak_end": int(db.get("promo_peak_end", 23)),
                "roi": Analytics(db).promotion_roi(days),
            }
        )

    async def update_promotion(request: web.Request) -> web.Response:
        payload = await _read_json(request)
        if payload is None:
            return web.json_response({"ok": False, "error": "invalid_payload"}, status=400)
        if "paid_enabled" in payload:
            db.set("paid_enabled", bool(payload["paid_enabled"]))
        budget_val = payload.get("daily_budget", payload.get("promo_budget"))
        if budget_val is not None:
            try:
                b = int(budget_val)
            except (TypeError, ValueError):
                return web.json_response({"ok": False, "error": "invalid_budget"}, status=400)
            if b < 0:
                return web.json_response({"ok": False, "error": "invalid_budget"}, status=400)
            db.set("daily_budget", b)
        if "promo_peak_enabled" in payload:
            db.set("promo_peak_enabled", bool(payload["promo_peak_enabled"]))
        if "promo_peak_start" in payload and "promo_peak_end" in payload:
            try:
                s = int(payload["promo_peak_start"])
                e = int(payload["promo_peak_end"])
            except (TypeError, ValueError):
                return web.json_response({"ok": False, "error": "invalid_hours"}, status=400)
            if not (0 <= s <= 23 and 0 <= e <= 23 and s != e):
                return web.json_response({"ok": False, "error": "invalid_hours"}, status=400)
            db.set("promo_peak_start", s)
            db.set("promo_peak_end", e)
        db.audit("webapp_promo_update", "promotion")
        return web.json_response({"ok": True})

    async def list_suppliers(_request: web.Request) -> web.Response:
        snapshot = db.get("connection_snapshot") or {}
        providers = [
            {
                "id": p["id"],
                "preset": p["preset"],
                "title": p["title"],
                "enabled": bool(p["enabled"]),
                "checked_at": p.get("checked_at"),
            }
            for p in db.all("SELECT id, preset, title, enabled, checked_at FROM providers ORDER BY id")
        ]
        lf_bal = db.get("littlefox_balance") or {}
        return web.json_response(
            {
                "ok": True,
                "services": _sanitized_services(db, snapshot),
                "littlefox": {
                    "configured": bool(
                        db.get("littlefox_token") or getattr(engine.littlefox, "configured", False)
                    ),
                    "balance": lf_bal.get("balance"),
                    "held": lf_bal.get("held"),
                    "currency": lf_bal.get("currency", "RUB"),
                    "lots": db.one("SELECT count(*) n FROM bindings WHERE fulfillment='littlefox'")["n"],
                },
                "providers": providers,
            }
        )

    app = web.Application(middlewares=[security_and_auth])
    app.router.add_get("/", index)
    app.router.add_get("/api/health", health)
    app.router.add_get("/api/overview", overview)
    app.router.add_post("/api/store/pause", store_pause)
    app.router.add_get("/api/products", list_products)
    app.router.add_post("/api/products/{item_id}", update_product)
    app.router.add_post("/api/products/{item_id}/stock", upload_stock)
    app.router.add_get("/api/orders", list_orders)
    app.router.add_get("/api/chats", list_chats)
    app.router.add_get("/api/chats/{chat_id}", chat_history)
    app.router.add_post("/api/chats/{chat_id}/reply", chat_reply)
    app.router.add_get("/api/promotion", get_promotion)
    app.router.add_post("/api/promotion", update_promotion)
    app.router.add_get("/api/suppliers", list_suppliers)
    return app


def _sanitized_services(db, snapshot: dict) -> dict:
    raw = snapshot.get("services") or {}
    out = {}
    for key in ("playerok", "kosell", "littlefox"):
        svc = raw.get(key) or {}
        out[key] = {
            "ok": bool(svc.get("ok")),
            "required": bool(svc.get("required")),
            "error": svc.get("error"),
            "checked_at": snapshot.get("at"),
        }
    return out


async def _read_json(request: web.Request) -> dict | None:
    try:
        data = await request.json()
    except Exception:
        return None
    return data if isinstance(data, dict) else None


class WebAppServer:
    """Lifecycle wrapper for running the built-in Mini App server alongside the bot."""

    def __init__(self, engine, bot_token: str, admins: set[int] | list[int], host: str, port: int):
        self.engine = engine
        self.bot_token = bot_token
        self.admins = admins
        self.host = host
        self.port = int(port)
        self.runner: web.AppRunner | None = None
        self.site: web.TCPSite | None = None

    async def start(self):
        app = create_app(self.engine, self.bot_token, self.admins)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        self.site = web.TCPSite(self.runner, self.host, self.port)
        await self.site.start()
        log.info("WebApp panel listening on http://%s:%s", self.host, self.port)

    async def stop(self):
        if self.runner is not None:
            await self.runner.cleanup()
            self.runner = None
            self.site = None
