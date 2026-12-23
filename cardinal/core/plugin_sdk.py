from __future__ import annotations

import html
import logging
import sqlite3
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Callable, Sequence

logger = logging.getLogger("starvell.plugin_sdk")

__all__ = [
    "esc",
    "fmt_rub",
    "fmt_ts",
    "safe_answer",
    "safe_edit",
    "safe_send",
    "open_sqlite",
    "apply_migrations",
    "CallbackDebounce",
    "BoundedTTLCache",
]


def esc(value: Any) -> str:
    """Safely escape any value for Telegram HTML parse_mode."""
    return html.escape("" if value is None else str(value), quote=True)


def fmt_rub(amount: Any, *, suffix: str = " ₽") -> str:
    """Format numeric amount as ruble string with space thousands separator."""
    try:
        num = float(amount or 0)
    except (TypeError, ValueError):
        num = 0.0
    if abs(num - round(num)) < 1e-6:
        s = f"{int(round(num)):,}".replace(",", " ")
    else:
        s = f"{num:,.2f}".replace(",", " ")
    return f"{s}{suffix}"


def fmt_ts(ts: Any, *, fmt: str = "%d.%m.%Y %H:%M") -> str:
    """Format Unix timestamp into a readable UTC string."""
    try:
        val = float(ts)
        if val <= 0:
            return "—"
        return datetime.fromtimestamp(val, tz=timezone.utc).strftime(fmt)
    except (TypeError, ValueError, OSError):
        return "—"


def _extract_retry_after(exc: Exception) -> float | None:
    payload = getattr(exc, "result_json", None)
    if isinstance(payload, dict):
        ra = (payload.get("parameters") or {}).get("retry_after")
        if isinstance(ra, (int, float)) and ra > 0:
            return min(15.0, float(ra) + 0.5)
    low = str(exc).lower()
    if "429" in low or "too many requests" in low:
        return 2.0
    return None


def safe_answer(
    bot: Any,
    call_id: str | None,
    text: str = "",
    show_alert: bool = False,
) -> bool:
    """Safely acknowledge a Telegram callback query without raising."""
    if not call_id or bot is None:
        return False
    try:
        bot.answer_callback_query(
            call_id,
            text[:190] if text else None,
            show_alert=show_alert,
        )
        return True
    except Exception as exc:
        logger.debug("safe_answer failed: %s", exc)
        return False


def safe_send(
    bot: Any,
    chat_id: int,
    text: str,
    *,
    reply_markup: Any = None,
    parse_mode: str = "HTML",
    retries: int = 3,
    disable_web_page_preview: bool = True,
) -> Any:
    """Send a Telegram message with short retry/backoff on 429 and transient timeouts."""
    if bot is None:
        return None
    for attempt in range(max(1, int(retries))):
        try:
            return bot.send_message(
                chat_id,
                text,
                reply_markup=reply_markup,
                parse_mode=parse_mode,
                disable_web_page_preview=disable_web_page_preview,
            )
        except Exception as exc:
            delay = _extract_retry_after(exc)
            low = str(exc).lower()
            if delay is None and any(k in low for k in ("timed out", "timeout", "connection reset", "connection aborted")):
                delay = float(2 ** attempt)
            if delay is not None and attempt < retries - 1:
                time.sleep(delay)
                continue
            logger.warning("safe_send(%s) failed: %s", chat_id, exc)
            return None
    return None


def safe_edit(
    bot: Any,
    chat_id: int,
    message_id: int,
    text: str,
    *,
    reply_markup: Any = None,
    parse_mode: str = "HTML",
    fallback_send: bool = True,
    disable_web_page_preview: bool = True,
) -> Any:
    """Edit a Telegram message cleanly, ignoring 'not modified' and optionally falling back to send."""
    if bot is None:
        return None
    try:
        return bot.edit_message_text(
            text,
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
            disable_web_page_preview=disable_web_page_preview,
        )
    except Exception as exc:
        low = str(exc).lower()
        if "message is not modified" in low:
            return True
        if fallback_send:
            return safe_send(
                bot,
                chat_id,
                text,
                reply_markup=reply_markup,
                parse_mode=parse_mode,
                disable_web_page_preview=disable_web_page_preview,
            )
        logger.debug("safe_edit(%s, %s) failed: %s", chat_id, message_id, exc)
        return None


def open_sqlite(path: str, *, busy_timeout_ms: int = 15000, row_factory: bool = True) -> sqlite3.Connection:
    """Open a SQLite connection configured for 24/7 concurrent bot operation."""
    conn = sqlite3.connect(path, timeout=max(1.0, busy_timeout_ms / 1000.0), check_same_thread=False)
    if row_factory:
        conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)};")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def apply_migrations(
    conn: sqlite3.Connection,
    migrations: Sequence[tuple[int, Callable[[sqlite3.Connection], None]]],
) -> int:
    """Apply ordered (version, fn) migrations atomically using PRAGMA user_version."""
    row = conn.execute("PRAGMA user_version;").fetchone()
    current = int(row[0] if row is not None else 0)
    ordered = sorted(migrations, key=lambda item: int(item[0]))
    for version, fn in ordered:
        ver = int(version)
        if ver <= current:
            continue
        try:
            conn.execute("BEGIN IMMEDIATE;")
            fn(conn)
            conn.execute(f"PRAGMA user_version={ver};")
            conn.commit()
            current = ver
        except Exception:
            conn.rollback()
            raise
    return current


class CallbackDebounce:
    """Thread-safe double-click protection for inline Telegram callback actions."""

    def __init__(self, window_sec: float = 0.6, max_keys: int = 512) -> None:
        self._window = max(0.05, float(window_sec))
        self._max_keys = max(32, int(max_keys))
        self._lock = threading.Lock()
        self._seen: dict[tuple[int, str], float] = {}

    def allow(self, user_id: int, action: str) -> bool:
        now = time.monotonic()
        key = (int(user_id), str(action))
        with self._lock:
            if len(self._seen) > self._max_keys:
                cutoff = now - max(10.0, self._window * 10.0)
                for k in [k for k, ts in self._seen.items() if ts < cutoff]:
                    self._seen.pop(k, None)
                if len(self._seen) > self._max_keys:
                    self._seen.clear()
            last = self._seen.get(key)
            if last is not None and (now - last) < self._window:
                return False
            self._seen[key] = now
            return True


class BoundedTTLCache:
    """Thread-safe bounded LRU+TTL cache to prevent unbounded memory growth."""

    def __init__(self, ttl_sec: float = 300.0, max_size: int = 1000) -> None:
        self._ttl = max(1.0, float(ttl_sec))
        self._max_size = max(1, int(max_size))
        self._lock = threading.Lock()
        self._data: OrderedDict[Any, tuple[float, Any]] = OrderedDict()

    def get(self, key: Any, default: Any = None) -> Any:
        now = time.monotonic()
        with self._lock:
            item = self._data.get(key)
            if item is None:
                return default
            ts, val = item
            if now - ts > self._ttl:
                self._data.pop(key, None)
                return default
            self._data.move_to_end(key)
            return val

    def set(self, key: Any, value: Any) -> None:
        now = time.monotonic()
        with self._lock:
            self._data[key] = (now, value)
            self._data.move_to_end(key)
            while len(self._data) > self._max_size:
                self._data.popitem(last=False)

    def delete(self, key: Any) -> None:
        with self._lock:
            self._data.pop(key, None)

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)
