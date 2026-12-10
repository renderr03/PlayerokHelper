from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timedelta
from pathlib import Path

from aiogram import Bot
from aiogram.types import ErrorEvent

from . import __version__
from .alerts import Alerts
from .analytics import Analytics
from .checks import connection_snapshot, needs_kosell, needs_littlefox, save_connections
from .config import Config
from .connections import ManagedClient
from .conversations import Conversations
from .db import Database
from .engine import Engine
from .kosell import KOSell
from .listings import Listings
from .littlefox import LittleFox
from .loyalty import Loyalty
from .maintenance import prune_updates
from .media import Media
from .models import ServiceError, now, playerok_read_issue
from .playerok import Playerok
from .presence import Presence
from .presentation import Cards
from .pulsar_emoji import PulsarEmoji
from .rates import Rates
from .rentals import Rentals
from .telegram_ui import TelegramUI, dispatcher
from .updates import Updates, read_json
from .webapp import WebAppServer

TASK_LABELS = {
    "presence": "Связь Playerok",
    "reviews": "Обновление отзывов",
    "rates": "Курс валют",
    "orders": "Сверка заказов",
    "chats": "Сообщения покупателей",
    "listings": "Управление лотами",
    "jobs": "Отложенные действия",
    "delivery": "Отправка уведомлений",
    "playerok-delivery": "Отправка сообщений в Playerok",
    "providers": "Заказы поставщиков",
    "local": "Отчёты и обслуживание",
    "versions": "Поиск обновлений",
    "connections": "Связь с магазином",
    "recovery": "Восстановление лота",
}


class UnconfiguredPlayerok:
    configured = False
    user_id = ""
    visibility = None

    async def profile(self):
        raise ServiceError("playerok_session_not_configured")

    async def close(self):
        pass

    def __getattr__(self, name):
        async def unavailable(*args, **kwargs):
            raise ServiceError("playerok_session_not_configured")

        return unavailable


def market_from_config(config, db=None):
    if db and db.get("playerok_session"):
        return Playerok(json.loads(db.decrypt(db.get("playerok_session"))), config.visibility_file)
    if not config.session_file.exists():
        return UnconfiguredPlayerok()
    session = json.loads(config.session_file.read_text())
    return Playerok(session, config.visibility_file)


async def readiness(
    db: Database, market, kosell, *, needs_kosell=True, littlefox=None, needs_littlefox=False
) -> tuple[bool, list[str]]:
    snapshot = await connection_snapshot(
        db, market, kosell, check_kosell=needs_kosell, littlefox=littlefox, check_littlefox=needs_littlefox
    )
    save_connections(db, snapshot)
    return not snapshot["issues"], snapshot["issues"]


class Runtime:
    def __init__(self, config, db, engine, ui):
        self.config, self.db, self.engine, self.ui = config, db, engine, ui
        self.conversations = Conversations(engine)
        self.presence = Presence(db)
        self.listings = Listings(engine)
        self.analytics = Analytics(db)
        self.updates = Updates(db, getattr(config, "project_dir", None))
        self.recovered = False

    async def cycle(self):
        if self.updates.folder and (self.updates.folder / "maintenance.json").exists():
            return
        if not self.recovered:
            self.engine.recover()
            self.recovered = True
        self.updates.consume_result()
        Rentals(self.engine).tick()
        if not self.db.get("paused") and self.db.get("live_enabled"):
            Loyalty(self.engine).tick()
        if getattr(self.config, "updates_enabled", False):
            await self.updates.check()
        if now() - self.db.get("last_readiness", 0) >= 60:
            await readiness(
                self.db,
                self.engine.market,
                self.engine.kosell,
                needs_kosell=needs_kosell(self.db),
                littlefox=self.engine.littlefox,
                needs_littlefox=needs_littlefox(self.db),
            )
            snapshot = self.db.get("connection_snapshot")
            alerts = Alerts(self.engine)
            alerts.connections(snapshot["services"])
            if not self.db.get("live_enabled"):
                await alerts.availability(self.db.all("SELECT * FROM bindings"), None, None, {})
            self.db.set("last_readiness", now())
        # Telegram delivery remains usable while live marketplace actions are gated.
        if self.db.get("live_enabled"):
            if now() - self.db.get("last_listings", 0) >= 60:
                await self.listings.tick(snapshot=self.db.get("connection_snapshot"))
                self.db.set("last_listings", now())
            if not self.db.get("paused"):
                await self.orders_cycle()
                await self.conversations.poll()
                await self.engine.run_jobs()
                await self.engine.external.tick()
        await self.engine.flush(self.ui.send_admin)
        self.maintenance()

    def maintenance(self):
        local = datetime.now(self.engine.tz)
        day = local.date().isoformat()
        if self.db.get("last_backup_day") != day:
            self.db.backup(self.config.data_dir / "backups")
            self.db.set("last_backup_day", day)
        hour, minute = map(int, self.db.get("report_time").split(":"))
        boundary = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        last_day = self.db.get("last_report_day")
        if local < boundary:
            boundary -= timedelta(days=1)
        report_day = boundary.date().isoformat()
        end = boundary.timestamp()
        start = self.db.get("last_report_end")
        if start is None:
            start = (
                datetime.fromisoformat(last_day)
                .replace(hour=hour, minute=minute, tzinfo=self.engine.tz)
                .timestamp()
                if last_day
                else (boundary - timedelta(days=1)).timestamp()
            )
        if (
            self.db.get("daily_report")
            and (last_day or local.date() == boundary.date())
            and report_day != last_day
            and start < end
        ):
            path = self.analytics.export(
                self.config.data_dir / "reports" / f"daily-{report_day}.xlsx", start=start, end=end
            )
            caption = Cards(self.engine).daily(start, end)
            with self.db.transaction():
                self.db.set("report_caption:" + path.name, self.db.encrypt(caption))
                for admin in self.config.admins:
                    self.db.enqueue(
                        "telegram", str(admin), path.name, f"daily:{report_day}:{admin}", purpose="report"
                    )
                self.db.set("last_report_day", report_day)
                self.db.set("last_report_end", end)
        # Reports contain buyer identifiers: bound their local retention.
        for path in (self.config.data_dir / "reports").glob("*.xlsx"):
            if path.stat().st_mtime < now() - timedelta(days=7).total_seconds():
                referenced = any(
                    self.db.decrypt(r["ciphertext"]) == path.name
                    for r in self.db.all(
                        "SELECT ciphertext FROM outbox WHERE purpose='report' AND state IN ('pending','sending')"
                    )
                )
                if not referenced:
                    path.unlink()
                    self.db.execute("DELETE FROM settings WHERE key=?", ("report_caption:" + path.name,))

    def guard(self):
        if self.updates.folder and (self.updates.folder / "maintenance.json").exists():
            return False
        if not self.recovered:
            self.engine.recover()
            self.recovered = True
        return True

    async def connections(self):
        await self.ui.expire_logins()
        await readiness(
            self.db,
            self.engine.market,
            self.engine.kosell,
            needs_kosell=needs_kosell(self.db),
            littlefox=self.engine.littlefox,
            needs_littlefox=needs_littlefox(self.db),
        )
        snapshot = self.db.get("connection_snapshot")
        Alerts(self.engine).connections(snapshot["services"])
        if not self.db.get("live_enabled"):
            await Alerts(self.engine).availability(self.db.all("SELECT * FROM bindings"), None, None, {})
        self.db.set("last_readiness", now())

    async def recovery_cycle(self):
        # Legacy test recovery is independent of authentication and other lots.
        await self.ui.automatic_recovery()

    async def orders_cycle(self):
        if self.db.get("live_enabled") and not self.db.get("paused"):
            waiting = await self.engine.poll_orders()
            if not waiting:
                self.db.set("last_poll", now())
            return waiting

    async def chats_cycle(self):
        if self.db.get("live_enabled") and not self.db.get("paused"):
            await self.conversations.poll()

    async def listing_cycle(self):
        if self.db.get("live_enabled"):
            await self.listings.tick(snapshot=self.db.get("connection_snapshot"))

    async def jobs_cycle(self):
        await self.engine.run_jobs()

    async def presence_cycle(self):
        await self.presence.step(self.engine.market)

    async def reviews_cycle(self):
        request = self.db.get("reviews_pending") or {}
        ids = request.get("ids", [])
        if not ids or request.get("next", 0) > now():
            return
        retry = request.setdefault("retry", {})
        for oid in [oid for oid in ids if retry.get(oid, 0) <= now()][:5]:
            try:
                self.engine.accept(await self.engine.fetch_deal(oid), historical=True)
            except (ServiceError, KeyError, TypeError, ValueError, ArithmeticError, AttributeError) as exc:
                retry[oid] = now() + max(60, getattr(exc, "retry_after", 0))
            else:
                ids.remove(oid)
                retry.pop(oid, None)
                request["done"] = request.get("done", 0) + 1
        self.db.set("reviews_pending", request)
        if not request["ids"]:
            self.db.set("reviews_synced", now())

    async def rates_cycle(self):
        await Rates(self.db).refresh()

    async def delivery_cycle(self):
        await self.engine.flush_channel("telegram", self.ui.send_admin)
        await self.ui.live_cards.refresh()

    async def playerok_delivery_cycle(self):
        await self.engine.flush_channel("playerok", self.ui.send_admin)

    async def external_cycle(self):
        await self.engine.external.tick()

    async def local_cycle(self):
        self.updates.consume_result()
        Rentals(self.engine).tick()
        if self.db.get("live_enabled") and not self.db.get("paused"):
            Loyalty(self.engine).tick()
        self.maintenance()
        result_nonce = self.db.get("update_result_seen")
        if (
            self.updates.directory
            and not self.updates.busy()
            and (
                now() - self.db.get("last_update_cleanup", 0) >= 86400
                or result_nonce != self.db.get("cleanup_result_seen")
            )
        ):
            await asyncio.to_thread(prune_updates, self.updates.directory)
            self.db.set("last_update_cleanup", now())
            self.db.set("cleanup_result_seen", result_nonce)
        if now() - self.db.get("last_chat_cleanup", 0) >= 3600:
            cutoff = now() - 30 * 86400
            audit_cutoff = now() - 90 * 86400
            with self.db.transaction():
                self.db.execute("DELETE FROM chat_messages WHERE created_at<?", (cutoff,))
                self.db.execute("DELETE FROM events WHERE processed_at<?", (audit_cutoff,))
                self.db.execute("DELETE FROM audit WHERE created_at<?", (audit_cutoff,))
                # Keep deduplication and reconciliation metadata, wipe delivered chat content.
                self.db.execute(
                    "UPDATE outbox SET ciphertext='' WHERE created_at<? AND ciphertext!='' "
                    "AND state IN ('sent','cancelled') AND purpose IN ('card:message','manual_reply','guard','reply')",
                    (cutoff,),
                )
                self.db.set("last_chat_cleanup", now())
        Media(self.db).prune()

    async def version_cycle(self):
        if getattr(self.config, "updates_enabled", False):
            await self.updates.check()

    async def scheduled(self, name, operation, interval):
        failures = 0
        alerts = Alerts(self.engine)
        label = TASK_LABELS.get(name, "Магазин")
        restored = "✅ " + label + ": работа восстановлена."
        while True:
            delay = interval
            try:
                if not self.guard():
                    await asyncio.sleep(interval)
                    continue
                waiting = await operation()
                if name == "orders" and waiting:
                    failures += 1
                    self.db.set("worker_health:orders", {"ok": False, "at": now(), "failures": failures})
                    since = (self.db.get("order_sync_health") or {}).get("since") or now()
                    if now() - since >= 60 or (self.db.get("alert:worker:orders") or {}).get("active"):
                        alerts.observe(
                            "worker:orders",
                            True,
                            f"🕒 Сверка заказов задерживается\n\nОжидают сверки: {waiting}. "
                            "Бот повторяет запросы автоматически.",
                            restored,
                            successes=2,
                            purpose="worker_health",
                        )
                elif name != "orders" or waiting is not None:
                    failures = 0
                    self.db.set("worker_health:" + name, {"ok": True, "at": now()})
                    alerts.observe(
                        "worker:" + name, False, "", restored, successes=2, purpose="worker_health"
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failures += 1
                delay = max(interval, min(300, interval * 2 ** min(failures, 5)))
                if isinstance(exc, ServiceError):
                    delay = max(delay, min(3600, exc.retry_after))
                logging.getLogger("shopbot").error("Worker %s failed: %s", name, type(exc).__name__)
                try:
                    health = {"ok": False, "at": now(), "failures": failures}
                    if name in {"orders", "chats"}:
                        health["issue"] = playerok_read_issue(exc)
                    self.db.set("worker_health:" + name, health)
                    alerts.observe(
                        "worker:" + name,
                        True,
                        "⚠️ " + label + ": временно недоступно. "
                        "Бот повторит попытку автоматически. Подробности — в состоянии магазина.",
                        restored,
                        failures=3,
                        successes=2,
                        purpose="worker_health",
                    )
                except Exception as inner:
                    logging.getLogger("shopbot").error(
                        "Worker %s health update failed: %s", name, type(inner).__name__
                    )
            await asyncio.sleep(delay)

    async def loop(self):
        jobs = [
            ("presence", self.presence_cycle, 10),
            ("rates", self.rates_cycle, 1800),
            ("reviews", self.reviews_cycle, 5),
            ("connections", self.connections, 60),
            ("recovery", self.recovery_cycle, 30),
            ("orders", self.orders_cycle, self.config.poll_seconds),
            ("chats", self.chats_cycle, self.config.poll_seconds),
            ("listings", self.listing_cycle, 60),
            ("jobs", self.jobs_cycle, self.config.poll_seconds),
            ("delivery", self.delivery_cycle, 2),
            ("playerok-delivery", self.playerok_delivery_cycle, 2),
            ("providers", self.external_cycle, 15),
            ("local", self.local_cycle, 15),
            ("versions", self.version_cycle, 60),
        ]
        tasks = [asyncio.create_task(self.scheduled(*job)) for job in jobs]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self.presence.close()


async def serve(config: Config):
    config.validate()
    os.umask(0o077)
    config.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    import fcntl

    lock = (config.data_dir / "worker.lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise RuntimeError("Уже запущен процесс с этим DATA_DIR") from None
    db = Database(config.data_dir / "shop.sqlite", config.encryption_key)
    db.set("admins", list(config.admins))
    if db.get("cutoff") is None:
        db.set("cutoff", now())
    db.set("live_enabled", False)
    market = ManagedClient(market_from_config(config, db))
    kosell = ManagedClient(
        KOSell(
            config.kosell_url,
            db.decrypt(db.get("kosell_token")) if db.get("kosell_token") else config.kosell_key,
        )
    )
    littlefox = ManagedClient(
        LittleFox(
            config.littlefox_url,
            db.decrypt(db.get("littlefox_token")) if db.get("littlefox_token") else config.littlefox_key,
        )
    )
    bot = Bot(config.token)
    engine = Engine(db, market, kosell, config.timezone, littlefox=littlefox)
    ui = TelegramUI(bot, engine, config.admins, config.data_dir, config.project_dir)
    ui.connection_config = config
    bot.session.middleware(PulsarEmoji(config.admins))
    dp = dispatcher(ui)

    async def handle_error(event: ErrorEvent):
        logging.getLogger("shopbot").error("Telegram handler failed: %s", type(event.exception).__name__)
        return True

    dp.errors.register(handle_error)
    runtime = Runtime(config, db, engine, ui)
    webapp = (
        WebAppServer(engine, config.token, config.admins, config.webapp_host, config.webapp_port)
        if getattr(config, "webapp_enabled", False)
        else None
    )
    worker = health = None
    try:
        await bot.get_me()
        if webapp is not None:
            await webapp.start()
        worker = asyncio.create_task(runtime.loop())
        health = asyncio.create_task(health_loop(config.project_dir))

        def _stop_on_worker_crash(task):
            if not task.cancelled() and task.exception() is not None:
                logging.getLogger("shopbot").critical(
                    "Runtime worker crashed: %s", type(task.exception()).__name__
                )
                try:
                    asyncio.get_running_loop().create_task(dp.stop_polling())
                except RuntimeError:
                    pass

        worker.add_done_callback(_stop_on_worker_crash)
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
        if worker.done() and not worker.cancelled() and worker.exception() is not None:
            raise worker.exception()
    finally:
        for task in [worker, health]:
            if task:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        await ui.expire_logins_all()
        if webapp is not None:
            await webapp.stop()
        await engine.market.close()
        await engine.kosell.close()
        await engine.littlefox.close()
        await bot.session.close()
        db.close()
        lock.close()


async def health_loop(directory: Path):
    from .updater_worker import write

    folder = directory / ".updates"
    while True:
        marker = read_json(folder / "maintenance.json", {})
        if isinstance(marker, dict) and marker.get("nonce"):
            write(
                folder / "health.json",
                {
                    "nonce": marker["nonce"],
                    "pid": os.getpid(),
                    "version": __version__,
                    "at": now(),
                },
            )
        await asyncio.sleep(5)
