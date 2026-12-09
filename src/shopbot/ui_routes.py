"""Canonical screen hierarchy, including parents for forms after a restart."""

import re

VIEWS = {
    "menu:home",
    "menu:auto",
    "presence:home",
    "menu:plugins",
    "menu:analytics",
    "menu:account",
    "menu:profile",
    "menu:help",
    "menu:attention",
    "auto:messages",
    "auto:replies",
    "auto:schedule",
    "analytics:settings",
    "analytics:items",
    "connect:home",
    "connect:playerok",
    "connect:smm",
    "connect:status",
    "setup:home",
    "bindings:all",
    "scopes",
    "templates",
    "promotion",
    "alerts:home",
    "updates:home",
    "updates:history",
    "updates:tools",
    "uncertain:list",
    "expenses:list",
    "s:loyalty",
    "s:own-catalog",
    "v6:home",
    "v6:templates",
    "v6:rules",
    "v6:wallet",
    "v6:external",
    "kosell:home",
    "kosell:lots",
    "own:lots",
    "lf:home",
    "lf:lots",
    "lf:test",
    "v6:margins",
    "webapp:home",
}
VIEW_PATTERN = re.compile(
    r"(?:auto:event:[a-z_]+|product:(?:delivery|promotion|details):\d+|orderbinding:\d+|(?:lot|order):[\w-]+|(?:orders|attention-orders):\d+|"
    r"analytics:pnl:\d+|promo:roi:\d+|"
    r"s:(?:inbox:[a-z]+:\d+|chat:\d+|pool:\d+:\d+|account:\d+)|"
    r"x:(?:home:(?:stars|smm)|catalog:(?:stars|smm)|provider:\d+|orders:(?:stars|smm):\d+|order:\d+|services:\d+:\d+)|"
    r"v6:(?:templates:\d+|template:[a-f0-9]{12}|customers:\d+|customer:\d+|calendar:[17]:\d+|"
    r"stats:(?:1|7|30)|prices:\d+|price:\d+|rule:[a-f0-9]+))"
)


def view_route(action):
    if re.fullmatch(
        r"(?:reviews:(?:home|refresh|rating:(?:all|low|text)|days:(?:7|30|90)|(?:page|products):\d+|product:(?:all|\d+))|orderhistory:\d+)",
        action,
    ):
        return action
    if action == "v6:home":
        return "menu:home"
    if action == "templates":
        return "auto:messages"
    return action if action in VIEWS or VIEW_PATTERN.fullmatch(action) else None


def parent_route(route):
    if route == "presence:home":
        return "menu:auto"
    if route.startswith("reviews:"):
        return "reviews:home" if route != "reviews:home" else "menu:profile"
    if route.startswith("orderhistory:"):
        return "orders:0"
    if route in {"auto:messages", "auto:replies", "auto:schedule", "promotion", "alerts:home", "scopes"}:
        return "menu:auto"
    if route.startswith("auto:event:"):
        return "auto:messages"
    if route in {"connect:home", "connect:status", "updates:home"}:
        return "menu:account"
    if route in {"updates:history", "updates:tools"}:
        return "updates:home"
    if route.startswith("connect:"):
        return "connect:home"
    if route in {"analytics:settings", "analytics:items"} or route.startswith(
        ("v6:stats:", "analytics:pnl:")
    ):
        return "menu:analytics"
    if route.startswith("promo:roi:"):
        return "promotion"
    if route == "v6:margins":
        return "bindings:all"
    if route == "webapp:home":
        return "menu:account"
    if route.startswith("v6:price:"):
        return "product:details:" + route.rsplit(":", 1)[1]
    if route.startswith("v6:template:"):
        return "v6:templates"
    if route == "v6:templates" or route.startswith("v6:templates:"):
        return "bindings:all"
    if route.startswith("lot:") or route.startswith("v6:price") or route.startswith("product:"):
        return "bindings:all"
    if route.startswith(("order:", "orderbinding:")):
        return "orders:0"
    if route.startswith("v6:customers:") or route.startswith("orders:") or route == "menu:attention":
        return "menu:profile"
    if route.startswith("v6:customer:"):
        return "v6:customers:0"
    if route.startswith("s:chat:"):
        return "s:inbox:all:0"
    if route.startswith("v6:rule"):
        return "auto:replies"
    if route.startswith(("s:pool:", "s:account:", "v6:calendar:")):
        return "s:own-catalog"
    if route in {"kosell:lots", "v6:wallet"}:
        return "kosell:home"
    if route == "lf:lots" or route == "lf:test":
        return "lf:home"
    if route == "own:lots":
        return "s:own-catalog"
    if route.startswith("x:home:") or route in {"kosell:home", "lf:home", "s:own-catalog", "s:loyalty"}:
        return "menu:plugins"
    if route.startswith("x:catalog:"):
        return "x:home:" + route.rsplit(":", 1)[1]
    if route.startswith("x:provider:"):
        return "menu:plugins"
    if route.startswith(("x:services:", "x:orders:", "x:order:")):
        return "menu:plugins"
    if route in {"uncertain:list", "expenses:list"} or route.startswith("attention-orders:"):
        return "menu:attention"
    return "menu:home"


def form_origin(action, current="menu:home"):
    if action == "edit:rules":
        return "auto:replies"
    if action == "edit:work_hours":
        return "auto:schedule"
    if action in {"edit:action_limit", "edit:daily_budget"}:
        return "promotion"
    if action in {"edit:fee_percent", "edit:report_time"}:
        return "analytics:settings"
    if action == "edit:report_filter":
        return "menu:analytics"
    if action.startswith("text:"):
        return "auto:event:" + action.split(":", 1)[1]
    if action.startswith("lotedit:"):
        if current.startswith("product:"):
            return current
        return "lot:" + action.split(":", 2)[2]
    if action.startswith("stock:"):
        return "lot:" + action.split(":", 1)[1]
    if action.startswith("connect:key:"):
        return current if current in {"connect:smm", "connect:home", "kosell:home"} else "connect:home"
    if action in {"connect:token", "connect:email", "connect:session"}:
        return "connect:playerok"
    if action.startswith("x:new:") or action == "bind:new":
        return "bindings:all" if action == "bind:new" else "x:home:" + action.rsplit(":", 1)[1]
    if action.startswith("kosell:new:"):
        return current if current in {"kosell:home", "kosell:lots"} else "kosell:home"
    if action.startswith("own:new:"):
        return current if current in {"s:own-catalog", "own:lots"} else "s:own-catalog"
    if action == "lf:new":
        return current if current in {"lf:home", "lf:lots"} else "lf:home"
    if action in {"edit:promo_peak_hours"}:
        return "promotion"
    if action in {"edit:margin_alert_percent"}:
        return "analytics:settings"
    if action == "edit:webapp_url":
        return "webapp:home"
    return view_route(current) or "menu:home"


def navigation_markup(markup, *, route, parent, form=False, connection=False):
    """One footer; de-duplicate actions without touching business buttons."""
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    rows, seen, explicit_back = [], set(), None
    for row in markup.inline_keyboard if isinstance(markup, InlineKeyboardMarkup) else []:
        kept = []
        for button in row:
            action = button.callback_data
            label = button.text.lstrip()
            if action == "ui:cancel" and not form and explicit_back is None:
                explicit_back = parent
            back = (
                label.startswith(("‹", "← Назад"))
                or (len(label) < 24 and label.endswith(("Отмена", "Отменить")))
            ) and action
            if back and action not in {"ui:back", "ui:cancel", "v6:home"} and explicit_back is None:
                explicit_back = action
            if action in {"menu:home", "ui:back", "ui:cancel"} or back:
                continue
            key = (action, button.url) if action or button.url else button.text
            if key not in seen:
                kept.append(button.model_copy(deep=True))
                seen.add(key)
        if kept:
            rows.append(kept)
    if form:
        back = (explicit_back or parent) if connection else "ui:back"
        rows.append(
            [
                InlineKeyboardButton(text="‹ Назад", callback_data=back),
                InlineKeyboardButton(text="✖ Отменить", callback_data="ui:cancel"),
            ]
        )
    elif route != "menu:home" or not {
        "menu:auto",
        "menu:profile",
        "menu:analytics",
        "menu:plugins",
        "menu:account",
    }.issubset({b.callback_data for row in rows for b in row}):
        back = explicit_back or parent_route(route)
        rows = [[b for b in row if b.callback_data != back] for row in rows]
        rows = [row for row in rows if row]
        rows.append([InlineKeyboardButton(text="‹ Назад", callback_data=back)])
    return InlineKeyboardMarkup(inline_keyboard=rows)
