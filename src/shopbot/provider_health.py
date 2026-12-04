"""Consecutive provider checks, bounded backoff and safe diagnostic reasons."""

import re

from .alerts import Alerts
from .models import now

REASONS = {
    "provider_timeout": "Поставщик не ответил вовремя.",
    "provider_network": "Не удалось установить или сохранить соединение с поставщиком.",
    "provider_invalid_json": "Вместо данных API получен ответ другого формата.",
    "provider_rejected": "API отклонил запрос. Уточните состояние ключа и кабинета поставщика.",
    "provider_contract_changed": "Формат ответа API отличается от ожидаемого.",
    "provider_invalid_catalog": "Каталог услуг содержит неполные или некорректные данные.",
    "provider_invalid_balance": "API не вернул корректный баланс.",
    "provider_invalid_amount": "API вернул некорректную сумму.",
    "provider_invalid_currency": "API вернул некорректную валюту.",
    "provider_response_too_large": "Размер ответа API превышает допустимый.",
    "provider_unknown_error": "Не удалось обработать ответ API.",
}


def safe_reason(code):
    if isinstance(code, str) and (code in REASONS or re.fullmatch(r"provider_http_[1-5]\d\d", code)):
        return code
    return "provider_unknown_error"


def reason_text(code):
    code = safe_reason(code)
    if code == "provider_http_429":
        return "API ограничил частоту запросов (HTTP 429)."
    if code in {"provider_http_401", "provider_http_403"}:
        return f"API отклонил доступ (HTTP {code[-3:]}). Проверьте подключение в кабинете поставщика."
    if code.startswith("provider_http_"):
        return "API ответил HTTP " + code[-3:] + "."
    return REASONS[code]


class ProviderHealth:
    def __init__(self, engine):
        self.engine, self.db = engine, engine.db

    def get(self, provider):
        saved = self.db.get("provider_health:" + str(provider["id"])) or {}
        return saved if saved.get("revision") == provider["revision"] else {}

    def due(self, provider):
        retry = self.db.get("provider_retry:" + str(provider["id"]), 0)
        state = self.get(provider)
        return max(retry, state.get("next_check", (provider["checked_at"] or 0) + 300)) <= now()

    def observe(self, provider, failed, reason="", stage="balance", retry_after=0):
        old = self.get(provider)
        failures = old.get("failures", 0) + 1 if failed else 0
        successes = 0 if failed else old.get("successes", 0) + 1
        recovering = (old.get("recovering", False) or old.get("failures", 0) >= 3) and successes < 2
        delay = (
            max(min(900, 60 * 2 ** min(failures - 1, 4)), min(3600, max(0, retry_after)))
            if failed
            else 60
            if recovering
            else 300
        )
        state = {
            "revision": provider["revision"],
            "ok": not failed,
            "at": now(),
            "failures": failures,
            "successes": successes,
            "recovering": recovering,
            "stage": stage if stage in {"balance", "catalog"} else "balance",
            "reason": safe_reason(reason) if failed else "",
            "next_check": now() + delay,
            "retry_at": now() + delay if failed else 0,
            "last_success": old.get("last_success") if failed else now(),
            "first_failure_at": old.get("first_failure_at") or now() if failed else None,
        }
        state["last_error"] = (
            {"at": state["at"], "reason": state["reason"], "stage": state["stage"]}
            if failed
            else old.get("last_error")
        )
        self.db.set("provider_health:" + str(provider["id"]), state)
        # Metadata backoff must not extend the existing cooldown of order preflights.
        self.db.set(
            "provider_retry:" + str(provider["id"]),
            now() + max(60, min(3600, max(0, retry_after))) if failed else 0,
        )
        # Cooldown waits never call observe: only actual balance/catalog requests count.
        Alerts(self.engine).observe(
            f"provider-check:{provider['id']}:{provider['revision']}",
            failed,
            "🔌 "
            + provider["title"]
            + ": связь с API прерывается\n\n"
            + "Несколько проверок подряд не завершились.\n"
            + ("Баланс: " if stage == "balance" else "Каталог: ")
            + reason_text(state["reason"])
            + "\n\nБот повторяет подключение автоматически.",
            "✅ "
            + provider["title"]
            + ": подключение восстановлено\n\n"
            + ("Баланс обновлён." if provider["preset"] == "split" else "Баланс и каталог обновлены."),
            failures=3,
            successes=2,
            purpose="provider_health:" + str(provider["id"]),
        )
        return state


def diagnostics(db):
    # Explicit field selection: never include tokens, titles, raw errors or response bodies.
    output = []
    for provider in db.all("SELECT id,preset,revision FROM providers ORDER BY id"):
        state = db.get("provider_health:" + str(provider["id"])) or {}
        if state.get("revision") != provider["revision"]:
            continue
        row = {
            "id": provider["id"],
            "preset": provider["preset"],
            "revision": provider["revision"],
            "reason": safe_reason(state.get("reason")) if state.get("reason") else "",
            "stage": state.get("stage") if state.get("stage") in {"balance", "catalog"} else "unknown",
        }
        for key in (
            "at",
            "last_success",
            "next_check",
            "retry_at",
            "first_failure_at",
            "failures",
            "successes",
        ):
            value = state.get(key)
            if type(value) in {int, float} and 0 <= value < 100_000_000_000:
                row[key] = value
        last = state.get("last_error")
        if isinstance(last, dict):
            row["last_error"] = {
                "reason": safe_reason(last.get("reason")),
                "stage": last.get("stage") if last.get("stage") in {"balance", "catalog"} else "unknown",
            }
            at = last.get("at")
            if type(at) in {int, float} and 0 <= at < 100_000_000_000:
                row["last_error"]["at"] = at
        row["ok"] = state.get("ok") is True
        output.append(row)
    return output
