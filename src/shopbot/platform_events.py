"""Playerok event labels. A chat marker is a hint, never proof of payment."""

import re

LABELS = {
    "ITEM_PAID": "🛍 Покупатель оплатил заказ",
    "ITEM_SENT": "📤 Товар отправлен покупателю",
    "DEAL_CONFIRMED": "✅ Покупатель подтвердил получение",
    "DEAL_CONFIRMED_AUTOMATICALLY": "✅ Сделка подтверждена автоматически",
    "DEAL_ROLLED_BACK": "↩️ Средства возвращены покупателю",
    "DEAL_HAS_PROBLEM": "⚠️ Покупатель сообщил о проблеме",
    "DEAL_PROBLEM_RESOLVED": "✅ Проблема по заказу закрыта",
    "NEW_REVIEW": "⭐ Покупатель оставил отзыв",
    "TESTIMONIAL_CREATED": "⭐ Покупатель оставил отзыв",
}


def event_name(value="", text=""):
    if isinstance(value, str) and value in LABELS:
        return value
    match = re.fullmatch(r"\s*\{\{([A-Z_]+)\}\}\s*", text or "")
    return match[1] if match and match[1] in LABELS else ""


def display_text(text):
    name = event_name(text=text)
    if name:
        return LABELS[name]
    if re.fullmatch(r"\s*\{\{[A-Z_]+\}\}\s*", text or ""):
        return "ℹ️ Служебное уведомление Playerok"
    return text
