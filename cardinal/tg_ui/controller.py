"""Минималистичная Telegram-панель управления Starvell Cardinal v3.3.5.

Оркестратор StarvellTGControl (alias StarvellTelegramUI) объединяет 6 изолированных
экранных миксинов, центральный отказоустойчивый диспетчер callback-запросов,
FSM-состояния с TTL, push-уведомления и фоновые задачи.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from cardinal.core import updater as starvell_updater
from cardinal.core.compat import DummyBot
from cardinal.api.web_client import _is_login_redirect_url, fetch_chat_image
from cardinal.core.errors import format_user_error
from cardinal.core.paths import (
    ENV_PATH,
    PLUGINS_DIR,
    PLUGINS_DISABLED_DIR,
    PROJECT_ROOT,
)
from cardinal.tg_ui import kit as starvell_ui_kit
from cardinal.tg_ui.kit import (
    STARVELL_VERSION,
    _FALLBACK_CACHE_LOCK,
    _FSM_TTL_SEC,
    _TTLStateStore,
    _btn,
    _esc,
    _fmt_price_rub,
    _redact_secrets,
    _safe_float,
    _safe_int,
    _sanitize_pycompile_error,
    _short_cb_key,
    _trim_text,
    _truncate_html,
    _url_btn,
    edit_rich_card,
    is_photo_message,
    render_dashboard_card,  # noqa: F401 — compatibility re-export
    rich_to_plain_html,
    safe_edit_text,
    send_rich_card,
    strip_markup_styles,
)
from cardinal.tg_ui.screens_auto import AutoScreensMixin
from cardinal.tg_ui.screens_hold import HoldScreensMixin
from cardinal.tg_ui.screens_lots import LotsScreensMixin
from cardinal.tg_ui.screens_main import MainScreensMixin, _collect_system_metrics
from cardinal.tg_ui.screens_orders import OrdersScreensMixin
from cardinal.tg_ui.screens_plugins import PluginsScreensMixin
from cardinal.tg_ui.screens_settings import SettingsScreensMixin
from cardinal.tg_ui.screens_stats import StatsScreensMixin

log = logging.getLogger("starvell.tg_ui")

__all__ = [
    "STARVELL_VERSION",
    "StarvellTGControl",
    "StarvellTelegramUI",
    "_TTLStateStore",
    "_btn",
    "_collect_system_metrics",
    "_esc",
    "_fmt_price_rub",
    "_redact_secrets",
    "_safe_float",
    "_safe_int",
    "_sanitize_pycompile_error",
    "_short_cb_key",
    "_trim_text",
    "_truncate_html",
    "_url_btn",
]


class StarvellTGControl(
    MainScreensMixin,
    StatsScreensMixin,
    HoldScreensMixin,
    LotsScreensMixin,
    OrdersScreensMixin,
    AutoScreensMixin,
    PluginsScreensMixin,
    SettingsScreensMixin,
):
    """Центральный контроллер Telegram UI Starvell Cardinal."""

    def __init__(self, cardinal: Any):
        self.cardinal = cardinal
        self.store = cardinal.store
        self.tg = cardinal.telegram
        self.bot = cardinal.telegram.bot
        self.admin_ids = set(self.tg.authorized_users.keys())
        self._cb_debounce_lock = threading.Lock()
        self._cb_debounce_ts: dict[tuple[int, str], float] = {}
        self._cb_debounce_window = 0.6
        self.root = PROJECT_ROOT
        self.env_path = ENV_PATH
        self.plugins_dir = PLUGINS_DIR
        self.disabled_dir = PLUGINS_DISABLED_DIR
        self.plugins_dir.mkdir(exist_ok=True)
        self.disabled_dir.mkdir(exist_ok=True)
        self._awaiting_state: _TTLStateStore = _TTLStateStore(default_ttl=_FSM_TTL_SEC)
        self._cache_lock = threading.RLock()
        self._offers_cache: list[dict[str, Any]] = []
        self._offers_page: int = 0
        self._offer_key_map: dict[str, str] = {}
        self._chats_cache: list[dict[str, Any]] = []
        self._chats_page: int = 0
        self._plugins_cache: list[tuple[str, bool]] = []
        self._plugins_page: int = 0
        self._plugin_key_map: dict[str, str] = {}
        self._rules_page: int = 0
        self._bl_cache: list[dict[str, Any]] = []
        self._bl_page: int = 0
        self._bl_key_map: dict[str, dict[str, Any]] = {}
        self._bg_lock = threading.Lock()
        self._bg_stop = threading.Event()
        self._bg_started = False
        self._media_lock = threading.Lock()
        self._media_pool: ThreadPoolExecutor | None = None
        self._media_inflight: int = 0
        self._media_max_inflight: int = 16
        self._ui_lock = threading.Lock()
        self._ui_pool: ThreadPoolExecutor | None = None
        self._ui_inflight: set[tuple[int, str]] = set()
        self._chimg_inflight: set[tuple[int, int]] = set()
        self._chat_images_cache: OrderedDict[str, tuple[str, list[str]]] = OrderedDict()
        self._answered_cbqs: OrderedDict[str, float] = OrderedDict()
        self._update_lock = threading.Lock()
        self._update_inflight = False
        self._update_check_lock = threading.Lock()
        self._update_check_inflight = False
        self._last_update_check: tuple[float, dict[str, Any]] | None = None
        self._restart_lock = threading.Lock()
        self._restart_inflight = False
        self._next_bump_attempt_ts: float = 0.0
        self._bump_fail_count: int = 0
        self._registered_bot_id: int | None = None
        self._init_defaults()

    def _is_headless(self) -> bool:
        return (not self.tg.enabled) or isinstance(self.bot, DummyBot)

    def _use_async_ui_pool(self) -> bool:
        explicit = getattr(self, "_sync_ui_for_tests", None)
        if explicit is not None:
            return not bool(explicit)
        host = getattr(self.cardinal, "host", None)
        if host is not None and not getattr(host, "async_dispatch", True):
            return False
        if callable(getattr(self.bot, "dispatch_callback", None)):
            return False
        return True

    def _submit_ui_task(
        self,
        cid: int,
        action_key: str,
        fn: Callable[[], None],
        *,
        call_id: str | None = None,
        answer_text: str = "",
        busy_text: str = "⏳ Действие уже выполняется…",
        msg: Any = None,
        msg_id: int | None = None,
    ) -> bool:
        """Выносит медленный callback в ограниченный ThreadPoolExecutor с дедупликацией по (cid, action_key)."""
        ui_lock = getattr(self, "_ui_lock", None)
        if ui_lock is None:
            ui_lock = threading.Lock()
            self._ui_lock = ui_lock
        inflight = getattr(self, "_ui_inflight", None)
        if inflight is None:
            inflight = set()
            self._ui_inflight = inflight

        key = (int(cid), str(action_key))
        with ui_lock:
            if key in inflight:
                already_running = True
            else:
                inflight.add(key)
                already_running = False

        if already_running:
            if call_id is not None:
                self._safe_answer(call_id, busy_text)
            return False

        if call_id is not None:
            self._safe_answer(call_id, answer_text)

        def _run_guarded() -> None:
            try:
                fn()
            except Exception as exc:
                log.exception(
                    "UI callback worker failed [action=%s]: %s",
                    action_key,
                    _redact_secrets(str(exc)),
                )
                if msg_id is not None:
                    try:
                        self._safe_edit(
                            f"⚠️ <b>Ошибка:</b> {_esc(_redact_secrets(format_user_error(exc)))}",
                            cid,
                            msg_id,
                            msg=msg,
                        )
                    except Exception:
                        pass
            finally:
                with ui_lock:
                    inflight.discard(key)

        if not self._use_async_ui_pool():
            _run_guarded()
            return True

        with ui_lock:
            bg_stop = getattr(self, "_bg_stop", None)
            if bg_stop is not None and bg_stop.is_set():
                inflight.discard(key)
                return False
            pool = getattr(self, "_ui_pool", None)
            if pool is None:
                pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="sv-tg-ui")
                self._ui_pool = pool

        try:
            pool.submit(_run_guarded)
            return True
        except Exception as exc:
            with ui_lock:
                inflight.discard(key)
            log.debug("ui worker submit error (%s): %s", action_key, exc)
            return False

    def _init_defaults(self) -> None:
        defaults = {
            "eternal_online": "1",
            "auto_bump": "0",
            "auto_bump_interval_min": "240",
            "auto_reply": "0",
            "auto_reply_text": "Привет! Спасибо за сообщение, скоро отвечу.",
            "auto_restore": "0",
            "auto_disable": "0",
            "auto_review_reply": "0",
            "auto_responder": "1",
            "notify_messages": "1",
            "notify_outgoing_messages": "1",
            "notify_orders": "1",
            "notify_reviews": "1",
            "notify_errors": "1",
            "last_bump_ts": "0",
            "last_online_ts": "0",
        }
        for k, v in defaults.items():
            if not self.store.has(k):
                self.store.set(k, v)

    def _get_admin_ids(self) -> set[int]:
        auth = getattr(self.tg, "authorized_users", None)
        if isinstance(auth, dict) and auth:
            return set(auth.keys())
        return set(self.admin_ids)

    def _is_admin(self, obj: Any) -> bool:
        user = getattr(obj, "from_user", None)
        admins = self._get_admin_ids()
        return bool(admins) and user is not None and user.id in admins

    @staticmethod
    def _extract_user_id(obj: Any, fallback_chat_id: int) -> int:
        user = getattr(obj, "from_user", None)
        uid = getattr(user, "id", None)
        return int(uid) if uid is not None else int(fallback_chat_id)

    def _get_state(self, chat_id: int, user_id: int | None = None) -> str | None:
        return self._awaiting_state.get_state(chat_id, user_id)

    def _set_state(self, chat_id: int, state: str, user_id: int | None = None, ttl: float | None = None) -> None:
        self._awaiting_state.set_state(chat_id, user_id, state, ttl=ttl)

    def _clear_state(self, chat_id: int, user_id: int | None = None) -> bool:
        return self._awaiting_state.clear_state(chat_id, user_id)

    def _flag(self, key: str) -> bool:
        return self.store.get(key) == "1"

    def _toggle(self, key: str) -> bool:
        nv = "0" if self._flag(key) else "1"
        self.store.set(key, nv)
        return nv == "1"

    def _get_balance_cached(self, ttl: float = 60.0, force: bool = False) -> dict[str, Any]:
        fn = getattr(self.cardinal, "get_balance_cached", None)
        if callable(fn):
            return fn(ttl=ttl, force=force) or {}
        return self.cardinal.api.balance() or {}

    def _balance_cache_age(self) -> float:
        fn = getattr(self.cardinal, "balance_cache_age", None)
        if callable(fn):
            try:
                return max(0.0, float(fn()))
            except Exception:
                return 0.0
        return 0.0

    def _get_exchange_rate_cached(
        self, kind: str = "usdt-rub-payout", ttl: float = 300.0, force: bool = False
    ) -> dict[str, Any]:
        fn = getattr(self.cardinal, "get_exchange_rate_cached", None)
        if callable(fn):
            return fn(kind=kind, ttl=ttl, force=force) or {}
        return self.cardinal.api.exchange_rate(kind) or {}

    def _sync_offers_from_web(self, ttl: float = 45.0, force: bool = False) -> list[dict[str, Any]]:
        try:
            return self.cardinal.account.sync_from_web(ttl=ttl, force=force) or []
        except TypeError:
            return self.cardinal.account.sync_from_web() or []

    def _scan_chats(self, limit: int = 50, ttl: float = 15.0) -> list[dict[str, Any]]:
        try:
            res = self.cardinal.scan_chats(limit=limit, ttl=ttl)
        except TypeError:
            res = self.cardinal.scan_chats(ttl=ttl)
        if isinstance(res, dict):
            for key in ("data", "chats", "items"):
                if isinstance(res.get(key), list):
                    return res[key]
            return []
        return res if isinstance(res, list) else []

    def _my_public_id(self) -> str:
        val = getattr(self.cardinal, "my_public_id", None)
        if val:
            return str(val)
        acc = getattr(self.cardinal, "account", None)
        if acc is not None and getattr(acc, "id", None):
            return str(acc.id)
        return ""

    def _chat_peer_info(self, chat_obj: dict[str, Any] | None = None, chat_id: str = "") -> tuple[str, str]:
        """Возвращает (peer_public_id, peer_username) для чата."""
        my_id = self._my_public_id()
        if isinstance(chat_obj, dict):
            for p in chat_obj.get("participants") or []:
                pid = str(p.get("publicId") or "")
                if pid and pid != my_id:
                    return pid, str(p.get("username") or "")
            if chat_obj.get("peer_public_id") or chat_obj.get("peer_username"):
                return str(chat_obj.get("peer_public_id") or ""), str(chat_obj.get("peer_username") or "")
        if chat_id and hasattr(self.store, "chat_info"):
            info = self.store.chat_info(chat_id)
            if isinstance(info, dict):
                return (
                    str(info.get("peer_public_id") or info.get("buyer_id") or ""),
                    str(info.get("peer_username") or info.get("username") or ""),
                )
        return "", ""

    def _review_tpl(self, stars: int) -> str:
        return (self.store.get(f"review_tpl_{stars}") or self.store.get(f"review_reply_{stars}") or "").strip()

    def _set_review_tpl(self, stars: int, value: str) -> None:
        self.store.set(f"review_tpl_{stars}", value)
        self.store.set(f"review_reply_{stars}", value)

    def _is_cbq_answered(self, call_id: str | None) -> bool:
        if not call_id:
            return False
        cbq_store = getattr(self, "_answered_cbqs", None)
        if cbq_store is None:
            return False
        with (getattr(self, "_cache_lock", None) or _FALLBACK_CACHE_LOCK):
            return str(call_id) in cbq_store

    def _allow_callback(self, user_id: int, data: str) -> bool:
        now = time.monotonic()
        key = (int(user_id), str(data))
        with self._cb_debounce_lock:
            if len(self._cb_debounce_ts) > 500:
                cutoff = now - 10.0
                for k in [k for k, ts in self._cb_debounce_ts.items() if ts < cutoff]:
                    self._cb_debounce_ts.pop(k, None)
            last = self._cb_debounce_ts.get(key)
            if last is not None and (now - last) < self._cb_debounce_window:
                return False
            self._cb_debounce_ts[key] = now
            return True

    def _safe_answer(self, call_id: str | None, text: str = "", show_alert: bool = False) -> None:
        if self._is_headless() or not call_id:
            return
        cid_key = str(call_id)
        cbq_store = getattr(self, "_answered_cbqs", None)
        if cbq_store is not None:
            with (getattr(self, "_cache_lock", None) or _FALLBACK_CACHE_LOCK):
                if cid_key in cbq_store:
                    return
                cbq_store[cid_key] = time.monotonic()
                while len(cbq_store) > 512:
                    cbq_store.popitem(last=False)
        try:
            self.bot.answer_callback_query(call_id, text[:190] if text else None, show_alert=show_alert)
        except Exception:
            pass

    safe_answer_cbq = _safe_answer

    def _safe_delete(self, chat_id: int, message_id: int) -> None:
        if self._is_headless():
            return
        try:
            self.bot.delete_message(chat_id, message_id)
        except Exception:
            pass

    def _safe_send(self, chat_id: int, text: str, reply_markup: Any = None) -> Any:
        if self._is_headless():
            return None
        if "<table" in text or "<hr/>" in text:
            return send_rich_card(
                self.bot,
                chat_id,
                text,
                reply_markup=reply_markup,
                photo_bytes=None,
                fallback_html=_truncate_html(rich_to_plain_html(text), 4096),
            )
        safe_text = _truncate_html(text, 4096)
        try:
            return self.bot.send_message(chat_id, safe_text, reply_markup=reply_markup, parse_mode="HTML")
        except Exception as exc:
            err_low = str(exc).lower()
            if reply_markup is not None and starvell_ui_kit._is_style_rejection(err_low):
                return self.bot.send_message(
                    chat_id,
                    safe_text,
                    reply_markup=strip_markup_styles(reply_markup, strip_copy_text="copy_text" in err_low),
                    parse_mode="HTML",
                )
            raise

    def _safe_reply(self, msg: Any, text: str, reply_markup: Any = None) -> Any:
        if self._is_headless():
            return None
        safe_text = _truncate_html(text, 4096)
        try:
            if reply_markup is not None:
                return self.bot.reply_to(msg, safe_text, reply_markup=reply_markup, parse_mode="HTML")
            return self.bot.reply_to(msg, safe_text, parse_mode="HTML")
        except Exception as exc:
            err_low = str(exc).lower()
            if reply_markup is not None and starvell_ui_kit._is_style_rejection(err_low):
                return self.bot.reply_to(
                    msg,
                    safe_text,
                    reply_markup=strip_markup_styles(reply_markup, strip_copy_text="copy_text" in err_low),
                    parse_mode="HTML",
                )
            raise

    def _safe_edit(
        self,
        text: str,
        chat_id: int,
        message_id: int,
        reply_markup: Any = None,
        call_id: str | None = None,
        msg: Any = None,
    ) -> None:
        if self._is_headless():
            return
        if "<table" in text or "<hr/>" in text:
            self._deliver_rich_card(
                chat_id,
                text,
                reply_markup=reply_markup,
                photo_bytes=None,
                fallback_html=_truncate_html(rich_to_plain_html(text), 4096),
                msg=msg,
                msg_id=message_id,
                call_id=call_id,
            )
            return
        eff_call_id = None if self._is_cbq_answered(call_id) else call_id
        safe_text = _truncate_html(text, 4096)
        safe_edit_text(
            self.bot,
            chat_id,
            safe_text,
            reply_markup=reply_markup,
            msg=msg,
            msg_id=message_id,
            call_id=eff_call_id,
        )

    def _deliver_rich_card(
        self,
        chat_id: int,
        rich_html: str,
        reply_markup: Any = None,
        *,
        photo_bytes: bytes | None = None,
        fallback_html: str | None = None,
        msg: Any = None,
        msg_id: int | None = None,
        call_id: str | None = None,
    ) -> Any:
        if self._is_headless():
            return None
        if call_id:
            self._safe_answer(call_id)
        target_mid = msg_id if msg_id is not None else getattr(msg, "message_id", None)
        if msg is not None and target_mid is not None:
            starvell_ui_kit._remember_msg_kind(
                chat_id,
                target_mid,
                "photo" if is_photo_message(msg) else "text",
            )
        effective_photo = (
            photo_bytes
            if (photo_bytes is not None and callable(getattr(self.bot, "send_photo", None)))
            else None
        )
        plain_fallback = (
            _truncate_html(fallback_html, 4096)
            if fallback_html is not None
            else _truncate_html(rich_to_plain_html(rich_html), 4096)
        )
        if target_mid is not None:
            return edit_rich_card(
                self.bot,
                chat_id,
                target_mid,
                rich_html,
                reply_markup=reply_markup,
                photo_bytes=effective_photo,
                fallback_html=plain_fallback,
                msg=msg,
            )
        return send_rich_card(
            self.bot,
            chat_id,
            rich_html,
            reply_markup=reply_markup,
            photo_bytes=effective_photo,
            fallback_html=plain_fallback,
        )

    def _cancel_kb(self, target_screen: str) -> Any:
        from telebot.types import InlineKeyboardMarkup

        kb = InlineKeyboardMarkup(row_width=1)
        kb.add(_btn("❌ Отмена", f"sc:cancel:{target_screen}", style="danger"))
        return kb

    def _guard_message_handler(
        self,
        name: str,
        msg: Any,
        fn: Callable[[], None],
        *,
        clear_state_on_error: bool = False,
    ) -> None:
        """Изолирует исключения в командах и FSM-хендлерах, не давая им остановить polling."""
        try:
            fn()
        except Exception as exc:
            log.exception(
                "UI message handler failed [handler=%s]: %s",
                name,
                _redact_secrets(str(exc)),
            )
            if clear_state_on_error:
                try:
                    cid = getattr(getattr(msg, "chat", None), "id", None)
                    if cid is not None:
                        uid = self._extract_user_id(msg, cid)
                        self._clear_state(cid, uid)
                except Exception:
                    pass
            try:
                self._safe_reply(msg, f"⚠️ {_esc(format_user_error(exc))}")
            except Exception:
                pass

    # ---------------------------------------------------- push-уведомления
    def _order_alert_text_and_kb(
        self, osid: int, meta: dict[str, Any], status_note: str = ""
    ) -> tuple[str, Any]:
        from telebot.types import InlineKeyboardMarkup

        order_id = str(meta.get("order_id") or "")
        display_id = str(meta.get("display_id") or order_id)
        buyer_id = str(meta.get("buyer_id") or "")
        buyer_username = str(meta.get("buyer_username") or "Покупатель")
        chat_id = str(meta.get("chat_id") or "")
        title = str(meta.get("title") or "Заказ")
        amount = int(meta.get("amount") or 1)
        price_str = _fmt_price_rub(meta)
        in_bl = self.store.is_blacklisted(buyer_id=buyer_id, username=buyer_username)
        bl_badge = " · 🚫 <b>В ЧС</b>" if in_bl else ""

        lines = [
            f"🛒 <b>Новый заказ #{_esc(display_id)}</b>{bl_badge}",
            f"👤 Покупатель: <code>{_esc(buyer_username)}</code>",
            f"📦 Товар: {_esc(title)} (×{amount})",
            f"💰 Сумма: <b>{price_str}</b>",
        ]
        if status_note:
            lines.append(f"\n{status_note}")
        text = "\n".join(lines)

        kb = InlineKeyboardMarkup(row_width=2)
        row1 = []
        if order_id:
            row1.append(_url_btn("🌐 Заказ", f"https://starvell.com/orders/{order_id}"))
        if chat_id:
            sid = self.store.chat_short_id(chat_id)
            row1.append(_btn("💬 Чат", f"sc:cr:{sid}", style="primary"))
        if row1:
            kb.row(*row1)
        if not status_note:
            kb.row(
                _btn("✅ Подтвердить", f"sc:oc:{osid}", style="success"),
                _btn("💸 Возврат", f"sc:or:{osid}", style="danger"),
            )
            kb.row(_btn("🚫 ЧС", f"sc:bl:o:{osid}", style="danger"))
        return text, kb

    def notify_new_message(self, message: Any, chat: Any = None) -> None:
        if self._is_headless() or not self._flag("notify_messages"):
            return
        from telebot.types import InlineKeyboardMarkup

        chat_id = str(getattr(message, "chat_id", "") or "")
        if not chat_id:
            return
        sid = self.store.chat_short_id(chat_id)
        author = str(getattr(message, "author", "") or "Покупатель")
        author_id = str(getattr(message, "author_id", "") or "")
        raw_text = str(getattr(message, "text", "") or "").strip()
        imgs = [
            str(u).strip()
            for u in (getattr(message, "images", None) or [])
            if isinstance(u, str) and u.strip()
        ][:5]

        in_bl = self.store.is_blacklisted(buyer_id=author_id, username=author)
        bl_badge = " · 🚫 <b>В ЧС</b>" if in_bl else ""
        header = f"💬 <b>Новое сообщение</b> · <code>{_esc(author)}</code>{bl_badge}"
        kb = InlineKeyboardMarkup(row_width=3)
        kb.row(
            _btn("💬 Ответ", f"sc:cr:{sid}", style="primary"),
            _btn("📜 Чат", f"sc:ch:{sid}"),
            _btn("🚫 ЧС", f"sc:bl:c:{sid}", style="danger"),
        )
        self._deliver_chat_media_notification(
            chat_id=chat_id,
            header=header,
            raw_text=raw_text,
            imgs=imgs,
            kb=kb,
            extra_caption_prefix=f"🖼 <code>{_esc(author)}</code>",
            log_tag="notify_new_message",
        )

    def notify_outgoing_message(self, message: Any, chat: Any = None) -> None:
        if (
            self._is_headless()
            or not self._flag("notify_messages")
            or not self._flag("notify_outgoing_messages")
        ):
            return
        source = str(getattr(message, "source", "") or "").strip().lower()
        if source not in ("bot", "web"):
            return
        from telebot.types import InlineKeyboardMarkup

        chat_id = str(getattr(message, "chat_id", "") or "")
        if not chat_id:
            return
        sid = self.store.chat_short_id(chat_id)
        peer = str(getattr(message, "peer_username", "") or "").strip()
        if not peer:
            _, peer = self._chat_peer_info(chat if isinstance(chat, dict) else None, chat_id)
        peer_label = peer or f"Чат #{sid}"
        header = (
            f"🤖 <b>Бот ответил</b> → <code>{_esc(peer_label)}</code>"
            if source == "bot"
            else f"🌐 <b>Вы (Starvell)</b> → <code>{_esc(peer_label)}</code>"
        )
        raw_text = str(getattr(message, "text", "") or "").strip()
        imgs = [
            str(u).strip()
            for u in (getattr(message, "images", None) or [])
            if isinstance(u, str) and u.strip()
        ][:5]
        kb = InlineKeyboardMarkup(row_width=2)
        kb.row(
            _btn("💬 Ответ", f"sc:cr:{sid}", style="primary"),
            _btn("📜 Чат", f"sc:ch:{sid}"),
        )
        self._deliver_chat_media_notification(
            chat_id=chat_id,
            header=header,
            raw_text=raw_text,
            imgs=imgs,
            kb=kb,
            extra_caption_prefix=f"🖼 → <code>{_esc(peer_label)}</code>",
            log_tag="notify_outgoing_message",
        )

    def notify_new_order(self, order: Any) -> None:
        if self._is_headless() or not self._flag("notify_orders"):
            return
        order_id = str(getattr(order, "id", "") or "")
        if not order_id:
            return
        buyer_id = str(getattr(order, "buyer_id", "") or "")
        buyer_username = str(getattr(order, "buyer_username", "") or "")
        chat_id = str(getattr(order, "chat_id", "") or "")
        title = str(getattr(order, "title", "") or getattr(order, "description", "") or "")
        amount = max(1, _safe_int(getattr(order, "amount", 1), 1))
        price = _safe_float(getattr(order, "price", 0.0), 0.0)
        display_id = str(getattr(order, "short_id", "") or order_id)

        osid = self.store.order_short_id(
            order_id,
            buyer_id=buyer_id,
            buyer_username=buyer_username,
            chat_id=chat_id,
            title=title,
            amount=amount,
            price=price,
            display_id=display_id,
        )
        meta = {
            "order_id": order_id,
            "buyer_id": buyer_id,
            "buyer_username": buyer_username,
            "chat_id": chat_id,
            "title": title,
            "amount": amount,
            "price": price,
            "display_id": display_id,
        }
        text, kb = self._order_alert_text_and_kb(osid, meta)
        for uid in list(self._get_admin_ids()):
            try:
                sent = self._safe_send(uid, text, reply_markup=kb)
                msg_id = getattr(sent, "message_id", None)
                if chat_id and msg_id is not None:
                    self.store.save_tg_msg_link(uid, int(msg_id), chat_id)
            except Exception as exc:
                log.debug("notify_new_order err: %s", exc)

    def notify_new_review(
        self, info: dict[str, Any], auto_replied: bool = False, reply_text: str = ""
    ) -> None:
        if self._is_headless() or not self._flag("notify_reviews"):
            return
        from telebot.types import InlineKeyboardMarkup

        rating = _safe_int(info.get("rating") or info.get("stars"), 0)
        stars_str = "⭐" * max(0, min(5, rating)) if rating > 0 else "—"
        buyer = str(info.get("buyer_username") or info.get("author") or "Покупатель")
        order_id = str(info.get("order_id") or info.get("orderId") or "").strip()
        display_id = str(info.get("display_id") or info.get("short_id") or "").strip()
        if not display_id or (len(display_id) == 36 and display_id.count("-") == 4):
            raw = info.get("raw") if isinstance(info.get("raw"), dict) else {}
            order_obj = raw.get("order") if isinstance(raw.get("order"), dict) else {}
            target_id = display_id or order_id
            if len(target_id) == 36 and target_id.count("-") == 4:
                human_code = ""
                for container in (raw, order_obj, info):
                    for key in ("orderNumber", "number", "code"):
                        val = container.get(key)
                        if val is not None and str(val).strip():
                            human_code = str(val).strip()
                            break
                    if human_code:
                        break
                if human_code:
                    display_id = f"#{human_code.lstrip('#')}"
                else:
                    display_id = f"{target_id[:8]}…"
            else:
                display_id = target_id or "—"
        review_text = str(info.get("text") or info.get("content") or "").strip() or "Без текста"

        if auto_replied:
            ar_line = f"✅ Автоответ отправлен: <i>{_esc(_trim_text(reply_text, 200))}</i>"
        else:
            ar_line = "ℹ️ Автоответ не отправлен"

        text = (
            f"⭐ <b>Новый отзыв</b> ({stars_str})\n"
            f"👤 Покупатель: <code>{_esc(buyer)}</code>\n"
            f"🧾 Заказ: <code>{_esc(display_id)}</code>\n\n"
            f"{_esc(_trim_text(review_text, 1000, single_line=False))}\n\n"
            f"{ar_line}"
        )
        kb = None
        if order_id:
            kb = InlineKeyboardMarkup(row_width=1)
            kb.add(_url_btn("🌐 Заказ на Starvell", f"https://starvell.com/orders/{order_id}"))

        for uid in list(self._get_admin_ids()):
            try:
                self._safe_send(uid, text, reply_markup=kb)
            except Exception as exc:
                log.debug("notify_new_review err: %s", exc)

    def notify_error(self, message: str) -> None:
        if self._is_headless() or not self._flag("notify_errors"):
            return
        redacted = _redact_secrets(str(message or ""))
        if any(
            tok in redacted
            for tok in ("Traceback", "Exception", "Error:", "HTTP ", "status=", "401", "403", "429", "502", "503", "504")
        ):
            friendly = _redact_secrets(format_user_error(RuntimeError(redacted)))
        else:
            friendly = _trim_text(redacted, 600, single_line=False)
        body = f"⚠️ <b>Ошибка Starvell Cardinal</b>\n\n{_esc(friendly)}"
        for uid in list(self._get_admin_ids()):
            try:
                self._safe_send(uid, body)
            except Exception as exc:
                log.debug("notify_error err: %s", exc)

    def _screen_by_name(self, name: str) -> tuple[str, Any]:
        if name == "offers":
            return self.offers_text_and_kb(self._offers_page, refresh=False, fetch=False)
        if name == "chats":
            return self.chats_text_and_kb(self._chats_page, refresh=False)
        if name.startswith("ch:"):
            try:
                sid = int(name.split(":", 1)[1])
                return self.chat_view_text_and_kb(sid)
            except ValueError:
                return self.chats_text_and_kb(self._chats_page, refresh=False)
        if name in ("sys", "profile"):
            return self.sys_text_and_kb(refresh=False)
        if name == "help":
            return self.help_text_and_kb()
        if name == "plugins":
            return self.plugins_text_and_kb(self._plugins_page)
        if name.startswith("pv:"):
            pkey = name.split(":", 1)[1]
            fname = self._resolve_plugin_key(pkey)
            if fname:
                return self.plugin_card_text_and_kb(fname)
            return self.plugins_text_and_kb(self._plugins_page)
        if name in ("cfg", "settings"):
            return self.cfg_text_and_kb()
        if name == "auto":
            return self.auto_text_and_kb()
        if name == "upd":
            cached_upd = getattr(self, "_last_update_check", None)
            upd_info = (
                cached_upd[1]
                if isinstance(cached_upd, tuple) and len(cached_upd) >= 2 and isinstance(cached_upd[1], dict)
                else None
            )
            return self.update_text_and_kb(upd_info)
        if name == "orders":
            return self.orders_text_and_kb()
        if name == "rev":
            return self.reviews_cfg_text_and_kb()
        if name == "rules":
            return self.rules_text_and_kb(self._rules_page)
        if name == "ntf":
            return self.ntf_text_and_kb()
        if name == "bl":
            return self.blacklist_text_and_kb(self._bl_page)
        if name == "creds":
            return self.creds_text_and_kb()
        if name == "fees":
            return self.fees_text_and_kb()
        if name == "tech":
            return self.tech_text_and_kb()
        if name in ("diag", "tech:diag"):
            return self.diag_text_and_kb()
        return self.main_text_and_kb()

    # ----------------------------------------------------------- регистрация
    def register(self) -> None:
        if self._is_headless():
            return
        bot = self.bot
        bot_id = id(bot)
        if getattr(self, "_registered_bot_id", None) == bot_id:
            return
        self._registered_bot_id = bot_id

        self._register_main_commands(bot)

        cb_handlers = (
            self._handle_main_cb,
            self._handle_stats_cb,
            self._handle_hold_cb,
            self._handle_lots_cb,
            self._handle_orders_cb,
            self._handle_plugins_cb,
            self._handle_settings_cb,
            self._handle_auto_cb,
        )

        @bot.callback_query_handler(func=lambda c: (c.data or "").startswith("sc:"))
        def _cb(call):
            if not self._is_admin(call):
                self._safe_answer(call.id, "⛔ Доступ запрещён", show_alert=True)
                return
            if getattr(call, "message", None) is None:
                self._safe_answer(call.id)
                return
            data = call.data or ""
            cid = call.message.chat.id
            mid = call.message.message_id
            uid = self._extract_user_id(call, cid)

            if data == "sc:noop":
                self._safe_answer(call.id)
                return

            if not self._allow_callback(uid, data):
                self._safe_answer(call.id, "⏳ Уже выполняю…")
                return

            _is_fsm_enter = (
                data.startswith("sc:cr:")
                or data.startswith("sc:rev:e:")
                or data in ("sc:padd", "sc:edit:ar", "sc:rule:add", "sc:bl:add", "sc:set:api", "sc:set:cookies", "sc:hold:calc")
            )
            if not _is_fsm_enter:
                self._clear_state(cid, uid)

            _slow_exact = (
                "sc:upd", "sc:main", "sc:main:r", "sc:profile", "sc:profile:r",
                "sc:sys", "sc:sys:r",
            )
            _slow_prefixes = ("sc:offers:p:", "sc:chats:p:", "sc:ch:", "sc:hold:")
            if data in _slow_exact or data.startswith(_slow_prefixes):
                self.safe_answer_cbq(call.id)

            for handler in cb_handlers:
                try:
                    if handler(call, data, cid, mid, uid):
                        return
                except Exception as exc:
                    log.exception(
                        "UI callback failed [screen=%s data=%s]: %s",
                        handler.__name__,
                        data,
                        _redact_secrets(str(exc)),
                    )
                    err_text = f"⚠️ {format_user_error(exc)}"[:190]
                    if not self._is_cbq_answered(call.id):
                        self._safe_answer(call.id, err_text, show_alert=True)
                    else:
                        try:
                            self._safe_edit(f"⚠️ <b>Ошибка:</b> {_esc(format_user_error(exc))}", cid, mid, msg=call.message)
                        except Exception:
                            pass
                    return

            self._safe_answer(call.id)

        def _msg_state(m: Any) -> str:
            return self._get_state(m.chat.id, self._extract_user_id(m, m.chat.id)) or ""

        self._register_hold_fsm(bot, _msg_state)
        self._register_plugins_fsm(bot, _msg_state)
        self._register_auto_fsm(bot, _msg_state)
        self._register_orders_fsm(bot, _msg_state)
        self._register_settings_fsm(bot, _msg_state)

        @bot.message_handler(
            content_types=["text"],
            func=lambda m: getattr(m, "reply_to_message", None) is not None
            and not _msg_state(m)
            and not (m.text or "").startswith("/"),
        )
        def _on_native_reply(msg):
            if not self._is_admin(msg):
                return

            def _run() -> None:
                replied = getattr(msg, "reply_to_message", None)
                replied_id = getattr(replied, "message_id", None)
                if replied_id is None:
                    return
                sv_chat_id = self.store.get_tg_msg_chat(msg.chat.id, int(replied_id))
                if not sv_chat_id:
                    return
                body = (msg.text or "").strip()
                if not body:
                    return
                from telebot.types import InlineKeyboardMarkup

                try:
                    self._send_chat_message_from_tg(sv_chat_id, body)
                    sid = self.store.chat_short_id(sv_chat_id)
                    kb = InlineKeyboardMarkup(row_width=1)
                    kb.add(_btn("📜 История", f"sc:ch:{sid}"))
                    self._safe_reply(msg, "✅ Отправлено в чат Starvell", reply_markup=kb)
                except Exception as exc:
                    log.warning("native_reply err: %s", exc)
                    self._safe_reply(msg, f"❌ {_esc(format_user_error(exc))}")

            self._guard_message_handler("native_reply", msg, _run)

    def _perform_restart(self) -> None:
        """Аккуратный перезапуск: использует cardinal.request_restart(), код 42 для лаунчера или self-execv."""
        req_restart = getattr(self.cardinal, "request_restart", None)
        if callable(req_restart):
            try:
                req_restart()
                return
            except Exception as exc:
                log.warning("cardinal.request_restart() failed, falling back to execv: %s", exc)
        try:
            self.stop_background_tasks()
        except Exception:
            pass
        stop_poll = getattr(self.tg, "stop_polling", None)
        if callable(stop_poll):
            try:
                stop_poll()
            except Exception:
                pass
        close_store = getattr(self.store, "close", None)
        if callable(close_store):
            try:
                close_store()
            except Exception:
                pass
        try:
            logging.shutdown()
        except Exception:
            pass
        if os.environ.get("STARVELL_LAUNCHER") == "1":
            os._exit(42)
            return
        cmd = [sys.executable, *sys.argv]
        try:
            if sys.platform == "win32":
                subprocess.Popen(cmd, close_fds=True)
                os._exit(0)
                return
            os.execv(sys.executable, cmd)
        except Exception:
            os._exit(1)

    def set_bot_commands(self) -> bool:
        if self._is_headless():
            return True
        try:
            from telebot.types import BotCommand

            cmds = [
                BotCommand("menu", "Панель управления Starvell Cardinal"),
                BotCommand("profile", "Профиль, баланс и статистика аккаунта"),
                BotCommand("help", "Справка по разделам и плагинам"),
                BotCommand("cancel", "Отменить текущий ввод"),
                BotCommand("restart", "Перезапустить бота"),
                BotCommand("update", "Проверить и установить обновления"),
                BotCommand("update_check", "Проверить наличие обновлений"),
            ]
            seen = {"menu", "profile", "help", "cancel", "restart", "update", "update_check"}
            hidden = {
                str(h or "").lstrip("/").strip().lower()
                for h in (getattr(self.tg, "hidden_commands", None) or ())
            }
            for k, v in (getattr(self.tg, "commands", None) or {}).items():
                c = str(k or "").lstrip("/").strip().lower()
                if not c or not re.fullmatch(r"[a-z0-9_]{1,32}", c) or c in seen or c in hidden:
                    continue
                seen.add(c)
                cmds.append(BotCommand(c, (str(v or "").strip() or c)[:120]))
                if len(cmds) >= 100:
                    break
            self.bot.set_my_commands(cmds)
            return True
        except Exception as exc:
            err_code = getattr(exc, "error_code", None)
            err_low = str(exc).lower()
            if (
                err_code in (401, 404)
                or "unauthorized" in err_low
                or "error code: 401" in err_low
                or "error code: 404" in err_low
            ):
                log.error(
                    "Недействительный TG_BOT_TOKEN (Telegram API отклонил запрос: %s). "
                    "Проверьте токен бота от @BotFather в .env.",
                    exc,
                )
                return False
            log.debug("set_my_commands: %s", exc)
            return True

    def start_background_tasks(self) -> None:
        with self._bg_lock:
            if self._bg_started:
                return
            self._bg_stop.clear()
            self._bg_started = True
            t = threading.Thread(target=self._bg_loop, name="starvell-tg-bg", daemon=True)
            t.start()
            t_ws = threading.Thread(target=self._online_ws_loop, name="starvell-online-ws", daemon=True)
            t_ws.start()

    def stop_background_tasks(self) -> None:
        with self._bg_lock:
            self._bg_stop.set()
            self._bg_started = False
        pool = None
        media_lock = getattr(self, "_media_lock", None)
        if media_lock is not None:
            with media_lock:
                pool = getattr(self, "_media_pool", None)
                self._media_pool = None
                self._media_inflight = 0
                inflight_set = getattr(self, "_chimg_inflight", None)
                if inflight_set is not None:
                    inflight_set.clear()
        ui_pool = None
        ui_lock = getattr(self, "_ui_lock", None)
        if ui_lock is not None:
            with ui_lock:
                ui_pool = getattr(self, "_ui_pool", None)
                self._ui_pool = None
                ui_inflight = getattr(self, "_ui_inflight", None)
                if ui_inflight is not None:
                    ui_inflight.clear()
        for active_pool in (pool, ui_pool):
            if active_pool is not None:
                try:
                    active_pool.shutdown(wait=False, cancel_futures=True)
                except TypeError:
                    active_pool.shutdown(wait=False)
                except Exception:
                    pass

    def _bg_loop(self) -> None:
        while not self._bg_stop.is_set():
            now = int(time.time())
            # Вечный онлайн поддерживается отдельным Socket.IO WebSocket-потоком
            # starvell-online-ws (wss://starvell.com:8443/socket.io/?EIO=4&transport=websocket).

            try:
                if self._flag("auto_bump") and getattr(self.cardinal, "api", None):
                    interval = max(30, _safe_int(self.store.get("auto_bump_interval_min"), 240)) * 60
                    last_b = _safe_int(self.store.get("last_bump_ts"), 0)
                    if now >= self._next_bump_attempt_ts and (now - last_b) >= interval:
                        prev_ts = last_b
                        res = self.do_bump()
                        log.info("auto_bump: %s", res)
                        new_ts = _safe_int(self.store.get("last_bump_ts"), 0)
                        if new_ts > prev_ts:
                            self._bump_fail_count = 0
                            self._next_bump_attempt_ts = 0.0
                        else:
                            self._bump_fail_count += 1
                            backoff = min(interval, 900 * (2 ** min(self._bump_fail_count - 1, 3)))
                            self._next_bump_attempt_ts = float(now + backoff)
            except Exception as exc:
                log.debug("bg_loop auto_bump err: %s", exc)

            self._bg_stop.wait(15.0)


    _ONLINE_WS_URL = "wss://starvell.com:8443/socket.io/?EIO=4&transport=websocket"

    def _get_online_cookie_header(self) -> str:
        """Собирает Cookie-заголовок для Socket.IO (session + sid) из web-клиента или env."""
        pairs: dict[str, str] = {}
        try:
            web_client = getattr(self.cardinal, "web", None)
            if web_client is not None:
                http = getattr(web_client, "http", None)
                jar = getattr(http, "cookies", None) if http is not None else None
                if jar is not None:
                    for ck in jar:
                        name = str(getattr(ck, "name", "") or "").strip()
                        val = str(getattr(ck, "value", "") or "").strip()
                        if name in ("session", "sid") and val:
                            pairs[name] = val
        except Exception:
            pass
        if "session" not in pairs:
            v = str(os.environ.get("STARVELL_SESSION") or "").strip()
            if v:
                pairs["session"] = v
        if "sid" not in pairs:
            v = str(os.environ.get("STARVELL_SID") or "").strip()
            if v:
                pairs["sid"] = v
        return "; ".join(f"{k}={v}" for k, v in pairs.items() if v)

    def _online_ws_loop(self) -> None:
        """Фоновый поток: держит Socket.IO v4 WebSocket на порту 8443 при включённом eternal_online."""
        try:
            import aiohttp  # type: ignore
        except Exception as exc:
            log.warning("eternal_online WS disabled (aiohttp unavailable): %s", exc)
            return

        backoff = 5.0
        while not self._bg_stop.is_set():
            if not self._flag("eternal_online"):
                self._bg_stop.wait(2.0)
                backoff = 5.0
                continue
            cookie_header = self._get_online_cookie_header()
            if not cookie_header:
                self._bg_stop.wait(10.0)
                continue
            try:
                connected_ok = asyncio.run(self._run_online_ws_session(aiohttp, cookie_header))
                if connected_ok:
                    backoff = 5.0
                else:
                    backoff = min(60.0, backoff * 2.0)
            except Exception as exc:
                log.warning("eternal_online WS error: %s", exc)
                backoff = min(60.0, backoff * 2.0)
            if not self._bg_stop.is_set() and self._flag("eternal_online"):
                self._bg_stop.wait(backoff)

    async def _run_online_ws_session(self, aiohttp_mod: Any, cookie_header: str) -> bool:
        """Одна сессия Engine.IO/Socket.IO v4 с ответом на ping (2->3) и корректным закрытием."""
        headers = {
            "Origin": "https://starvell.com",
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            "Cookie": cookie_header,
        }
        timeout = aiohttp_mod.ClientTimeout(total=None, sock_connect=15, sock_read=65)
        connected_ok = False
        last_ts_write = 0.0
        async with aiohttp_mod.ClientSession(headers=headers, timeout=timeout) as session:
            async with session.ws_connect(self._ONLINE_WS_URL, heartbeat=30) as ws:
                while not self._bg_stop.is_set() and self._flag("eternal_online"):
                    try:
                        msg = await ws.receive(timeout=5.0)
                    except (asyncio.TimeoutError, TimeoutError):
                        continue
                    if msg.type == aiohttp_mod.WSMsgType.TEXT:
                        data = str(msg.data or "")
                        if data.startswith("0{"):
                            await ws.send_str("40")
                        elif data == "2":
                            await ws.send_str("3")
                            now_f = time.time()
                            if now_f - last_ts_write >= 60.0:
                                self.store.set("last_online_ts", str(int(now_f)))
                                last_ts_write = now_f
                        elif data.startswith("40"):
                            connected_ok = True
                            now_f = time.time()
                            self.store.set("last_online_ts", str(int(now_f)))
                            last_ts_write = now_f
                            log.info("eternal_online: Socket.IO WS connected (port 8443)")
                        elif data.startswith("41") or data.startswith("44"):
                            log.info("eternal_online: Socket.IO WS disconnected by server (%s)", data[:40])
                            break
                    elif msg.type in (
                        aiohttp_mod.WSMsgType.CLOSED,
                        aiohttp_mod.WSMsgType.CLOSING,
                        aiohttp_mod.WSMsgType.ERROR,
                    ):
                        break
                try:
                    await ws.close()
                except Exception:
                    pass
        return connected_ok


StarvellTelegramUI = StarvellTGControl
