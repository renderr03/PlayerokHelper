import asyncio
import io
import zipfile
from urllib.parse import parse_qs

import httpx
import pytest
from test_external import configure
from test_telegram_ui import panel as panel

from shopbot.maintenance import diagnostics
from shopbot.models import ServiceError, now
from shopbot.provider_health import ProviderHealth, reason_text
from shopbot.providers import ProviderClient


class Metadata:
    def __init__(self):
        self.bad = "balance"
        self.status = 503
        self.calls = []
        self.kind = "http"

    def __call__(self, request):
        action = parse_qs(request.content.decode())["action"][0]
        self.calls.append(action)
        if action == self.bad:
            if self.kind == "timeout":
                raise httpx.ReadTimeout("PRIVATE_TOKEN", request=request)
            if self.kind == "shape":
                return httpx.Response(200, json={"PRIVATE_TOKEN": "PRIVATE_BODY"})
            return httpx.Response(self.status, text="PRIVATE_BODY", headers={"Retry-After": "600"})
        if action == "balance":
            return httpx.Response(200, json={"balance": "1000", "currency": "RUB"})
        if action == "services":
            return httpx.Response(
                200,
                json=[
                    {
                        "service": 77,
                        "type": "Default",
                        "name": "Просмотры",
                        "min": 10,
                        "max": 1000,
                        "rate": "2",
                    }
                ],
            )
        raise AssertionError(action)


@pytest.fixture
def checked(app, monkeypatch):
    engine, db, market, _ = app
    _, pid = configure(engine, "vingboost")
    db.set("admins", [42])
    db.execute("UPDATE providers SET checked_at=0")
    source = Metadata()
    engine.external.transport = httpx.MockTransport(source)
    clock = [now()]
    monkeypatch.setattr("shopbot.external.now", lambda: clock[0])
    monkeypatch.setattr("shopbot.provider_health.now", lambda: clock[0])
    return engine, db, pid, source, clock


def messages(db):
    return [
        db.decrypt(r["ciphertext"])
        for r in db.all("SELECT ciphertext FROM outbox WHERE purpose LIKE 'provider_health:%' ORDER BY id")
    ]


async def test_three_real_failures_one_incident_no_hourly_duplicates(checked):
    engine, db, pid, source, clock = checked
    for number in range(1, 4):
        await engine.external.tick()
        state = db.get(f"provider_health:{pid}")
        assert state["failures"] == number
        assert len(source.calls) == number
        assert len(messages(db)) == int(number == 3)
        for _ in range(5):
            await engine.external.tick()
        assert len(source.calls) == number
        assert db.get(f"provider_health:{pid}")["failures"] == number
        clock[0] = state["retry_at"]
    assert "HTTP 503" in messages(db)[0]
    assert "PRIVATE" not in messages(db)[0]
    clock[0] += 3600
    await engine.external.tick()
    assert len(messages(db)) == 1
    assert not db.one("SELECT paused FROM bindings")["paused"]
    assert not engine.market.transitions and not db.all("SELECT * FROM provider_orders")


async def test_recovery_requires_two_successes_and_stays_quiet_afterward(checked):
    engine, db, pid, source, clock = checked
    for _ in range(3):
        await engine.external.tick()
        clock[0] = db.get(f"provider_health:{pid}")["retry_at"]
    source.bad = None
    await engine.external.tick()
    assert len(messages(db)) == 1
    state = db.get(f"provider_health:{pid}")
    assert state["next_check"] == clock[0] + 60
    clock[0] = state["next_check"]
    await engine.external.tick()
    assert len(messages(db)) == 2 and "восстановлено" in messages(db)[1]
    state = db.get(f"provider_health:{pid}")
    assert state["last_error"]["reason"] == "provider_http_503"
    assert state["next_check"] == clock[0] + 300
    clock[0] += 301
    await engine.external.tick()
    assert len(messages(db)) == 2


async def test_isolated_failures_reset_streak_without_warning(checked):
    engine, db, pid, source, clock = checked
    for _ in range(3):
        source.bad = "balance"
        await engine.external.tick()
        clock[0] = db.get(f"provider_health:{pid}")["retry_at"]
        source.bad = None
        await engine.external.tick()
        clock[0] += 301
    assert not messages(db)


@pytest.mark.parametrize(
    "stage,kind,reason",
    [("balance", "timeout", "provider_timeout"), ("services", "shape", "provider_invalid_catalog")],
)
async def test_diagnostics_record_stage_and_safe_reason(checked, tmp_path, stage, kind, reason):
    engine, db, pid, source, clock = checked
    source.bad, source.kind = stage, kind
    await engine.external.tick()
    state = db.get(f"provider_health:{pid}")
    assert state["reason"] == reason
    assert state["stage"] == ("catalog" if stage == "services" else "balance")
    data = diagnostics(db, tmp_path)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        text = archive.read("diagnostics.json").decode()
    assert reason in text and '"provider_connections"' in text
    assert "PRIVATE" not in text and "TEST_SECRET_TOKEN" not in text


async def test_rate_limit_retry_after_is_obeyed_not_reported_as_new_failure(checked):
    engine, db, pid, source, clock = checked
    source.status = 429
    await engine.external.tick()
    state = db.get(f"provider_health:{pid}")
    assert state["retry_at"] >= clock[0] + 600
    for _ in range(8):
        clock[0] += 15
        await engine.external.tick()
    assert source.calls == ["balance"] and state["failures"] == 1
    assert not messages(db)
    with pytest.raises(ServiceError, match="cooldown"):
        await engine.external.check(pid)
    assert db.get(f"provider_health:{pid}")["failures"] == 1


async def test_paid_http_failure_is_never_marked_retryable():
    calls = []

    def request(r):
        calls.append(r)
        return httpx.Response(429, headers={"Retry-After": "120"})

    api = ProviderClient("vingboost", "TEST_ONLY", transport=httpx.MockTransport(request))
    try:
        with pytest.raises(ServiceError) as err:
            await api.smm("add", paid=True, service=77, quantity=100, link="https://t.me/channel")
        assert err.value.ambiguous and err.value.retry_after == 0
        assert len(calls) == 1
    finally:
        await api.close()


async def test_shutdown_cancellation_is_not_counted_as_outage(checked, monkeypatch):
    engine, db, pid, source, clock = checked
    started = asyncio.Event()

    async def blocked(self):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(ProviderClient, "balance", blocked)
    task = asyncio.create_task(engine.external.check(pid))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert db.get(f"provider_health:{pid}") is None
    assert not messages(db)


async def test_stale_response_cannot_update_health_of_new_credentials(checked, monkeypatch):
    engine, db, pid, source, clock = checked

    async def changed(self):
        db.execute("UPDATE providers SET revision=revision+1 WHERE id=?", (pid,))
        raise ServiceError("provider_rejected")

    monkeypatch.setattr(ProviderClient, "balance", changed)
    with pytest.raises(ServiceError, match="settings_changed"):
        await engine.external.check(pid)
    assert not db.get(f"provider_health:{pid}") and not messages(db)


async def test_new_credentials_do_not_inherit_failure_streak(checked):
    engine, db, pid, source, clock = checked
    for _ in range(2):
        await engine.external.tick()
        clock[0] = db.get(f"provider_health:{pid}")["retry_at"]
    db.execute("UPDATE providers SET revision=revision+1 WHERE id=?", (pid,))
    await engine.external.tick()
    assert db.get(f"provider_health:{pid}")["failures"] == 1
    assert not messages(db)


async def test_concurrent_checks_share_cooldown_without_extra_failure(checked):
    engine, db, pid, source, clock = checked
    results = await asyncio.gather(
        engine.external.check(pid), engine.external.check(pid), return_exceptions=True
    )
    assert len(source.calls) == 1
    assert {r.code for r in results} == {"provider_check_failed", "provider_check_cooldown"}
    assert db.get(f"provider_health:{pid}")["failures"] == 1


async def test_warning_card_opens_specific_provider_and_shows_reason(panel):
    ui, session, send = panel
    _, pid = configure(ui.engine, "vingboost")
    provider = ui.engine.external.provider(pid)
    ui.db.set("admins", [42])
    for _ in range(3):
        ProviderHealth(ui.engine).observe(provider, True, "provider_http_429", "catalog", 120)
    row = ui.db.one("SELECT * FROM outbox WHERE purpose=?", ("provider_health:" + str(pid),))
    await ui.send_admin("42", ui.db.decrypt(row["ciphertext"]), purpose=row["purpose"])
    button = session.calls[-1].reply_markup.inline_keyboard[0][0].callback_data
    await send(callback=button)
    assert "HTTP 429" in session.calls[-1].text and "Каталог" not in session.calls[-1].text[:5]
    assert "Повтор:" in session.calls[-1].text
    assert f"x:check:{pid}" in str(session.calls[-1].reply_markup)


@pytest.mark.parametrize("header", ["bad PRIVATE", "-500", "999999999", "Fri, 04 Dec 2026 12:00:00 GMT"])
async def test_retry_after_is_bounded_and_never_leaks(header):
    api = ProviderClient(
        "vingboost",
        "TEST_ONLY",
        transport=httpx.MockTransport(lambda r: httpx.Response(429, headers={"Retry-After": header})),
    )
    try:
        with pytest.raises(ServiceError) as err:
            await api.balance()
        assert 1 <= err.value.retry_after <= 3600
        assert "PRIVATE" not in str(err.value)
    finally:
        await api.close()


def test_unknown_reason_is_sanitized():
    assert "PRIVATE" not in reason_text("PRIVATE_TOKEN")
    assert "PRIVATE" not in reason_text(["PRIVATE"])


async def test_metadata_backoff_does_not_extend_normal_order_cooldown(checked):
    engine, db, pid, source, clock = checked
    for _ in range(3):
        await engine.external.tick()
        state = db.get(f"provider_health:{pid}")
        if state["failures"] < 3:
            clock[0] = state["retry_at"]
    assert state["retry_at"] == clock[0] + 240
    assert db.get(f"provider_retry:{pid}") == clock[0] + 60


async def test_replacing_credentials_removes_old_provider_cooldown(checked):
    from shopbot.external import save_provider

    engine, db, pid, source, clock = checked
    source.status = 429
    await engine.external.tick()
    assert db.get(f"provider_retry:{pid}") > clock[0]
    save_provider(db, "vingboost", "NEW_TEST_TOKEN")
    assert db.get(f"provider_retry:{pid}") == 0
    source.bad = None
    await engine.external.check(pid)
    assert ProviderHealth(engine).get(engine.external.provider(pid))["ok"] is True
