"""Thin helper facade over the canonical Starvell Cardinal UI Kit (cardinal.tg_ui.kit).

Keeps a single UI design system across core and plugins while offering compact
HTML card builders (card, error_card, confirm_card, empty_card, help_card) and
standardized navigation/confirmation rows aligned with Telegram Bot API 9.4+.
"""
from __future__ import annotations

from typing import Any, Sequence

from cardinal.core.plugin_sdk import esc
from cardinal.tg_ui.kit import VALID_STYLES, make_button

STYLE_PRIMARY = "primary"
STYLE_SUCCESS = "success"
STYLE_DANGER = "danger"
STYLE_NEUTRAL: str | None = None

LOADING_TEXT = "⏳ Выполняю…"

__all__ = [
    "LOADING_TEXT",
    "STYLE_DANGER",
    "STYLE_NEUTRAL",
    "STYLE_PRIMARY",
    "STYLE_SUCCESS",
    "VALID_STYLES",
    "card",
    "confirm_card",
    "confirm_kb",
    "empty_card",
    "error_card",
    "help_card",
    "make_btn",
    "make_button",
    "nav_row",
    "pagination_row",
]


def _validate_cb(cb: str) -> str:
    raw = str(cb or "").strip()
    if len(raw.encode("utf-8")) > 64:
        raise ValueError(f"callback_data exceeds 64 bytes: {raw!r}")
    return raw


def make_btn(text: str, callback_data: str, *, style: str | None = None) -> dict[str, Any]:
    """Return a normalized inline button spec compatible with Telegram Bot API 9.4+."""
    btn: dict[str, Any] = {
        "text": str(text),
        "callback_data": _validate_cb(callback_data),
    }
    if style in VALID_STYLES:
        btn["style"] = style
    return btn


def card(
    title: str,
    rows: Sequence[tuple[str, Any]] = (),
    *,
    subtitle: str = "",
    status: str = "",
    note: str = "",
    footer: str = "",
) -> str:
    """Render a clean, consistent HTML card for Telegram bot messages."""
    parts: list[str] = [f"<b>{esc(title)}</b>"]
    if subtitle:
        parts.append(f"<i>{esc(subtitle)}</i>")
    if status:
        parts.append(f"<blockquote>{esc(status)}</blockquote>")
    if rows:
        body_lines = [f"• {esc(label)}: <b>{esc(val)}</b>" for label, val in rows]
        parts.append("\n".join(body_lines))
    if note:
        parts.append(esc(note))
    if footer:
        parts.append(f"<i>{esc(footer)}</i>")
    return "\n\n".join(parts)


def help_card(
    plugin_name: str,
    purpose: str,
    *,
    buttons: Sequence[tuple[str, str]] = (),
    settings: Sequence[tuple[str, str]] = (),
    tips: Sequence[str] = (),
    warnings: Sequence[str] = (),
) -> str:
    """Render a standardized real-code-based Help card for any plugin."""
    parts: list[str] = [f"❓ <b>Справка — {esc(plugin_name)}</b>", esc(purpose)]
    if buttons:
        parts.append(
            "<b>Основные кнопки:</b>\n"
            + "\n".join(f"• {esc(label)} — {esc(desc)}" for label, desc in buttons)
        )
    if settings:
        parts.append(
            "<b>Настройки:</b>\n"
            + "\n".join(f"• {esc(label)} — {esc(desc)}" for label, desc in settings)
        )
    if tips:
        parts.append("<b>Если что-то пошло не так:</b>\n" + "\n".join(f"• {esc(t)}" for t in tips))
    if warnings:
        parts.append(
            "<blockquote>⚠️ <b>Опасные действия:</b>\n"
            + "\n".join(f"• {esc(w)}" for w in warnings)
            + "</blockquote>"
        )
    return "\n\n".join(parts)


def error_card(what: str, reason: str = "", action_hint: str = "") -> str:
    """Render a consistent user-friendly Russian error card."""
    lines = [f"❌ <b>{esc(what)}</b>"]
    if reason:
        lines.append(f"Причина: {esc(reason)}")
    if action_hint:
        lines.append(f"Что сделать: {esc(action_hint)}")
    return "\n\n".join(lines)


def confirm_card(title: str, details: Sequence[tuple[str, Any]] = (), *, warning: str = "") -> str:
    """Render a confirmation screen for irreversible or financially sensitive actions."""
    parts = [f"⚠️ <b>{esc(title)}</b>"]
    if details:
        parts.append("\n".join(f"• {esc(k)}: <b>{esc(v)}</b>" for k, v in details))
    if warning:
        parts.append(f"<blockquote>{esc(warning)}</blockquote>")
    parts.append("Подтвердите действие ниже.")
    return "\n\n".join(parts)


def empty_card(title: str, hint: str = "") -> str:
    """Render a concise empty-state card."""
    parts = [f"📭 <b>{esc(title)}</b>"]
    if hint:
        parts.append(esc(hint))
    return "\n\n".join(parts)


def nav_row(
    *,
    back_cb: str | None = None,
    home_cb: str | None = "sc:main",
    refresh_cb: str | None = None,
) -> list[dict[str, Any]]:
    """Build a standardized neutral bottom navigation row."""
    row: list[dict[str, Any]] = []
    if back_cb:
        row.append(make_btn("◀ Назад", back_cb))
    if refresh_cb:
        row.append(make_btn("🔄 Обновить", refresh_cb))
    if home_cb:
        row.append(make_btn("🏠 Меню", home_cb))
    return row


def confirm_kb(
    confirm_cb: str,
    cancel_cb: str,
    *,
    confirm_text: str = "✅ Подтвердить",
    cancel_text: str = "Отмена",
    danger: bool = False,
) -> list[list[dict[str, Any]]]:
    """Build a standardized 1-row confirmation keyboard."""
    return [[
        make_btn(confirm_text, confirm_cb, style=STYLE_DANGER if danger else STYLE_SUCCESS),
        make_btn(cancel_text, cancel_cb),
    ]]


def pagination_row(page: int, total_pages: int, prefix: str) -> list[dict[str, Any]]:
    """Build a compact pager row; returns empty list when only 1 page exists."""
    tp = max(1, int(total_pages))
    cur = min(max(1, int(page)), tp)
    if tp <= 1:
        return []
    row: list[dict[str, Any]] = []
    if cur > 1:
        row.append(make_btn("◀", f"{prefix}:{cur - 1}"))
    else:
        row.append(make_btn("·", "sc:noop"))
    row.append(make_btn(f"{cur}/{tp}", "sc:noop"))
    if cur < tp:
        row.append(make_btn("▶", f"{prefix}:{cur + 1}"))
    else:
        row.append(make_btn("·", "sc:noop"))
    return row
