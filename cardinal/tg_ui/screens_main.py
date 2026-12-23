"""Главный экран, профиль, справка и системные метрики Telegram UI Starvell Cardinal."""
from __future__ import annotations

import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Sequence

from cardinal.api.seller_api import kopeks_to_rub
from cardinal.tg_ui import kit as _ui_kit
from cardinal.tg_ui.kit import (
    STARVELL_VERSION,
    _btn,
    _esc,
    _fmt_price_rub,
    _trim_text,
    _truncate_html,
    period_cutoffs,
    render_dashboard_card,
    rich_data_table,
    rich_divider,
    rich_kv_table,
    rich_to_plain_html,
)

from cardinal.tg_ui.screens_hold import (  # noqa: F401 — compatibility re-exports for tests
    HOLD_SCHEDULE_MAX_DISPLAY,
    _HOLD_ITEMS_PER_PAGE,
    _format_hold_countdown,
    _format_hold_release_dt,
    _format_hold_schedule_block,
    _parse_hold_target_rub,
    _resolve_available_kopeks,
    calculate_hold_target_date,
)

log = logging.getLogger("starvell.tg_ui.main")

_CPU_SNAPSHOTS: dict[int, tuple[float, float]] = {}

PROFILE_CAPTION_LIMIT = 1024
PROFILE_TEXT_FALLBACK_LIMIT = 4096

def _collect_system_metrics(cardinal: Any) -> dict[str, Any]:
    """Собирает системные метрики процесса средствами стандартной библиотеки."""
    ram_mb = 0.0
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        ram_mb = round(int(parts[1]) / 1024.0, 1)
                    break
    except Exception:
        pass
    if ram_mb <= 0.0 and sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            counters = _PROCESS_MEMORY_COUNTERS()
            counters.cb = ctypes.sizeof(counters)
            proc = ctypes.windll.kernel32.GetCurrentProcess()
            if ctypes.windll.psapi.GetProcessMemoryInfo(proc, ctypes.byref(counters), counters.cb):
                ram_mb = round(counters.WorkingSetSize / (1024.0 * 1024.0), 1)
        except Exception:
            ram_mb = 0.0
    if ram_mb <= 0.0:
        try:
            import resource

            rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            divisor = (1024.0 * 1024.0) if sys.platform == "darwin" else 1024.0
            ram_mb = round(rss / divisor, 1)
        except Exception:
            ram_mb = 0.0

    t = os.times()
    cpu_now = float(t.user + t.system)
    mono_now = time.monotonic()
    key = id(cardinal)
    prev = _CPU_SNAPSHOTS.get(key)
    if prev is not None:
        dt = mono_now - prev[1]
        if dt > 0.01:
            max_pct = 100.0 * (os.cpu_count() or 1)
            cpu_pct = max(0.0, min(max_pct, ((cpu_now - prev[0]) / dt) * 100.0))
        else:
            cpu_pct = 0.0
    else:
        cpu_pct = 0.0
    if len(_CPU_SNAPSHOTS) > 64 and key not in _CPU_SNAPSHOTS:
        _CPU_SNAPSHOTS.pop(next(iter(_CPU_SNAPSHOTS)), None)
    _CPU_SNAPSHOTS[key] = (cpu_now, mono_now)
    cpu_pct = round(cpu_pct, 1)

    start_mono = getattr(cardinal, "_start_monotonic", None)
    uptime_sec = max(0, int(mono_now - float(start_mono))) if start_mono is not None else 0
    days, rem = divmod(uptime_sec, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    uptime_str = f"{days}d {hours}h {mins}m" if days > 0 else f"{hours}h {mins}m"

    poll_ms = round(float(getattr(cardinal, "last_poll_ms", 0.0) or 0.0), 1)
    return {
        "ram_mb": ram_mb,
        "cpu_pct": cpu_pct,
        "uptime_sec": uptime_sec,
        "uptime_str": uptime_str,
        "threads": threading.active_count(),
        "poll_ms": poll_ms,
    }


class MainScreensMixin:
    """Миксин главного меню, профиля аккаунта, справки и навигации отмены."""

    def _get_balance_snapshot(self, ttl: float = 60.0) -> tuple[dict[str, Any] | None, bool]:
        """Мгновенно читает кэш баланса из памяти без сетевых запросов.

        Возвращает (balance_dict | None, is_stale).
        """
        now = time.monotonic()
        raw_cache = None
        c_lock = getattr(self.cardinal, "_cache_lock", None)
        if c_lock is not None:
            try:
                with c_lock:
                    raw_cache = getattr(self.cardinal, "_balance_cache", None)
            except Exception:
                raw_cache = getattr(self.cardinal, "_balance_cache", None)
        else:
            raw_cache = getattr(self.cardinal, "_balance_cache", None)

        if isinstance(raw_cache, tuple) and len(raw_cache) == 2 and isinstance(raw_cache[1], dict):
            try:
                ts = float(raw_cache[0])
                return dict(raw_cache[1]), (now - ts) >= ttl
            except (TypeError, ValueError):
                pass

        w_lock = getattr(self, "_main_warmup_lock", None)
        if w_lock is not None:
            with w_lock:
                local_snap = getattr(self, "_main_balance_snapshot", None)
        else:
            local_snap = getattr(self, "_main_balance_snapshot", None)
        if isinstance(local_snap, tuple) and len(local_snap) == 2 and isinstance(local_snap[1], dict):
            try:
                ts = float(local_snap[0])
                return dict(local_snap[1]), (now - ts) >= ttl
            except (TypeError, ValueError):
                pass

        return None, True

    def _is_orders_history_stale(self, ttl: float = 120.0) -> bool:
        """Проверяет, устарела ли синхронизация истории заказов без запуска сетевых запросов."""
        if not callable(getattr(self.cardinal, "sync_orders_history", None)):
            return False
        last_ts = float(getattr(self.cardinal, "_orders_sync_ts", 0.0) or 0.0)
        if last_ts <= 0.0:
            return True
        return (time.monotonic() - last_ts) >= ttl

    def _trigger_main_bg_warmup(
        self,
        chat_id: int,
        msg_id: int | None = None,
        *,
        msg: Any = None,
        force: bool = False,
    ) -> bool:
        """Запускает дедуплицированный фоновый прогрев баланса и истории заказов с обновлением карточки."""
        if self._is_headless():
            return False
        if not getattr(self.cardinal, "api", None):
            return False

        lock = getattr(self, "_main_warmup_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._main_warmup_lock = lock
        with lock:
            if getattr(self, "_main_warmup_inflight", False):
                return False
            self._main_warmup_inflight = True

        def _worker() -> None:
            updated = False
            try:
                try:
                    bal = self._get_balance_cached(ttl=60.0, force=force)
                    if isinstance(bal, dict) and bal:
                        with lock:
                            self._main_balance_snapshot = (time.monotonic(), dict(bal))
                        updated = True
                except Exception as exc:
                    log.debug("main bg warmup balance err: %s", exc)

                sync_fn = getattr(self.cardinal, "sync_orders_history", None)
                if callable(sync_fn):
                    try:
                        _, week_ts = period_cutoffs()
                        sync_fn(
                            max_pages=3,
                            ttl=120.0,
                            force=force,
                            stop_before_ts=week_ts - 86400,
                        )
                        updated = True
                    except Exception as exc:
                        log.debug("main bg warmup sync_orders_history err: %s", exc)

                if msg_id is not None and (updated or force) and not self._is_headless():
                    try:
                        png_bytes, caption_html, kb, fallback_text = self.main_card_and_kb(refresh=False)
                        self._deliver_rich_card(
                            chat_id,
                            caption_html,
                            reply_markup=kb,
                            photo_bytes=png_bytes,
                            fallback_html=fallback_text,
                            msg=msg,
                            msg_id=msg_id,
                        )
                    except Exception as exc:
                        log.debug("main bg warmup card edit err: %s", exc)
            finally:
                with lock:
                    self._main_warmup_inflight = False

        threading.Thread(target=_worker, daemon=True, name="sv-main-warmup").start()
        return True

    def _build_main_menu_data(self, refresh: bool = False) -> dict[str, Any]:
        from telebot.types import InlineKeyboardMarkup

        has_api = bool(getattr(self.cardinal, "api", None))
        has_web = bool(getattr(self.cardinal, "web", None))
        if has_api and has_web:
            badge_text, badge_color = "В СЕТИ", "#22C55E"
        elif has_api:
            badge_text, badge_color = "БАЗОВЫЙ РЕЖИМ", "#F59E0B"
        else:
            badge_text, badge_color = "НЕ В СЕТИ", "#EF4444"

        today_orders = 0
        week_orders = 0
        today_rev = 0.0
        week_rev = 0.0
        if hasattr(self.store, "order_period_stats"):
            try:
                today_ts, week_ts = period_cutoffs()
                if refresh:
                    sync_fn = getattr(self.cardinal, "sync_orders_history", None)
                    if callable(sync_fn):
                        try:
                            sync_fn(
                                max_pages=3,
                                ttl=120.0,
                                force=True,
                                stop_before_ts=week_ts - 86400,
                            )
                        except Exception as sync_exc:
                            log.debug("main_card sync_orders_history err: %s", sync_exc)
                st = self.store.order_period_stats(today_ts, week_ts) or {}
                today_orders = int(st.get("today_orders", 0) or 0)
                week_orders = int(st.get("week_orders", 0) or 0)
                today_rev = float(st.get("today_rev_rub", 0.0) or 0.0)
                week_rev = float(st.get("week_rev_rub", 0.0) or 0.0)
            except Exception as exc:
                log.debug("order_period_stats err: %s", exc)

        if self._offers_cache:
            total_lots = len(self._offers_cache)
            active_lots = sum(1 for o in self._offers_cache if o.get("isActive"))
        else:
            try:
                mirror_offers = self.store.offers() if hasattr(self.store, "offers") else []
            except Exception:
                mirror_offers = []
            total_lots = len(mirror_offers)
            active_lots = sum(1 for o in mirror_offers if o.get("is_active"))

        chats_cnt = len(self._chats_cache)
        unread_cnt = sum(
            int(c.get("unreadMessageCount") or c.get("unread") or 0)
            for c in self._chats_cache
            if isinstance(c, dict)
        )

        if refresh:
            try:
                bal = self._get_balance_cached(ttl=60.0, force=True)
                if isinstance(bal, dict) and bal:
                    w_lock = getattr(self, "_main_warmup_lock", None)
                    if w_lock is not None:
                        with w_lock:
                            self._main_balance_snapshot = (time.monotonic(), dict(bal))
                    else:
                        self._main_balance_snapshot = (time.monotonic(), dict(bal))
                bal_str = (
                    f"{kopeks_to_rub(bal.get('rubBalance'))} ₽ "
                    f"(холд {kopeks_to_rub(bal.get('heldRubBalance'))} ₽)"
                )
            except Exception:
                bal_str = "—"
        else:
            bal, _ = self._get_balance_snapshot(ttl=60.0)
            if isinstance(bal, dict) and (bal.get("rubBalance") is not None or bal.get("heldRubBalance") is not None):
                try:
                    bal_str = (
                        f"{kopeks_to_rub(bal.get('rubBalance'))} ₽ "
                        f"(холд {kopeks_to_rub(bal.get('heldRubBalance'))} ₽)"
                    )
                except Exception:
                    bal_str = "—"
            else:
                bal_str = "—"

        active_plg = len([p for p in self.plugins_dir.glob("*.py") if not p.name.startswith("_")])
        disabled_plg = len([p for p in self.disabled_dir.glob("*.py") if not p.name.startswith("_")])
        total_plg = active_plg + disabled_plg
        mod_parts = []
        if self._flag("eternal_online"):
            mod_parts.append("Онлайн")
        if self._flag("auto_bump"):
            mod_parts.append("Поднятие")
        if self._flag("auto_reply"):
            mod_parts.append("Приветствие")
        if self._flag("auto_review_reply"):
            mod_parts.append("Отзывы")
        mod_parts.append(f"Плагины {active_plg}/{total_plg}")
        modules_str = " · ".join(mod_parts)

        sales_tbl = rich_data_table(
            ("", "Сегодня", "7 дней"),
            (
                ("📦 Заказы", f"<b>{today_orders}</b>", f"<b>{week_orders}</b>"),
                ("💰 Выручка", f"<b>{_fmt_price_rub(today_rev)}</b>", f"<b>{_fmt_price_rub(week_rev)}</b>"),
                ("📦 Лоты", f"<b>{active_lots}</b>", f"из {total_lots}"),
                ("💬 Чаты", f"<b>{chats_cnt}</b>", f"{unread_cnt} нов."),
            ),
            alignments=("left", "right", "right"),
            striped=True,
            bordered=False,
            compact=True,
        )
        acc_kv = rich_kv_table([
            ("Профиль", f"<code>{_esc(getattr(self.cardinal, 'username', '') or '—')}</code>"),
            ("Баланс", f"<b>{_esc(bal_str)}</b>"),
            ("Подключение", f"{'🟢' if has_api else '🔴'} · Сайт {'🟢' if has_web else '🔴'}"),
            ("Плагины", f"<b>{active_plg}/{total_plg}</b>"),
        ])
        caption_html = (
            f"🌟 <b>Starvell Cardinal v{_esc(STARVELL_VERSION)}</b>\n"
            f"{rich_divider()}\n"
            f"📊 <b>Обзор продаж</b>\n{sales_tbl}\n"
            f"{rich_divider()}\n"
            f"👤 <b>Аккаунт Starvell</b>\n{acc_kv}"
        )

        kb = InlineKeyboardMarkup(row_width=2)
        kb.add(
            _btn("📦 Лоты", "sc:offers", style="primary"),
            _btn("💬 Чаты", "sc:chats", style="primary"),
        )
        kb.add(
            _btn("🧩 Плагины", "sc:plugins"),
            _btn("⚙️ Настройки", "sc:cfg"),
        )
        kb.add(
            _btn("📊 Профиль", "sc:sys"),
            _btn("🔄 Обновить", "sc:main:r"),
        )
        kb.row(_btn("❓ Справка", "sc:help"))

        return {
            "badge_text": badge_text,
            "badge_color": badge_color,
            "today_orders": today_orders,
            "week_orders": week_orders,
            "today_rev": today_rev,
            "week_rev": week_rev,
            "active_lots": active_lots,
            "total_lots": total_lots,
            "chats_cnt": chats_cnt,
            "unread_cnt": unread_cnt,
            "bal_str": bal_str,
            "modules_str": modules_str,
            "caption_html": caption_html,
            "kb": kb,
        }

    def main_text_and_kb(self, refresh: bool = False) -> tuple[str, Any]:
        data = self._build_main_menu_data(refresh=refresh)
        return data["caption_html"], data["kb"]

    def main_card_and_kb(self, refresh: bool = False) -> tuple[bytes | None, str, Any, str]:
        data = self._build_main_menu_data(refresh=refresh)
        png_bytes = render_dashboard_card(
            title=f"Starvell Cardinal v{STARVELL_VERSION}",
            badge_text=data["badge_text"],
            badge_color=data["badge_color"],
            table_title="Обзор продаж",
            table_headers=("Сегодня", "7 дней"),
            table_rows=(
                ("Заказы", str(data["today_orders"]), str(data["week_orders"])),
                ("Выручка", _fmt_price_rub(data["today_rev"]), _fmt_price_rub(data["week_rev"]), "#22C55E"),
                ("Активные лоты", str(data["active_lots"]), f"из {data['total_lots']}"),
                ("Чаты", str(data["chats_cnt"]), f"{data['unread_cnt']} нов."),
            ),
            kv_title="Аккаунт Starvell",
            kv_rows=(
                ("Профиль", str(getattr(self.cardinal, "username", "") or "—")),
                ("Баланс", data["bal_str"], "#22C55E"),
                ("Модули", data["modules_str"]),
            ),
            footer_text=f"Starvell Cardinal v{STARVELL_VERSION} · {time.strftime('%H:%M')}",
            bg_theme="cardinal",
        )
        caption_html = data["caption_html"]
        return png_bytes, caption_html, data["kb"], rich_to_plain_html(caption_html)

    def _send_main_card(
        self,
        chat_id: int,
        *,
        refresh: bool = False,
        msg: Any = None,
        msg_id: int | None = None,
        call_id: str | None = None,
    ) -> None:
        if self._is_headless():
            return
        png_bytes, caption_html, kb, fallback_text = self.main_card_and_kb(refresh=refresh)
        sent = self._deliver_rich_card(
            chat_id,
            caption_html,
            reply_markup=kb,
            photo_bytes=png_bytes,
            fallback_html=fallback_text,
            msg=msg,
            msg_id=msg_id,
            call_id=call_id,
        )
        if not refresh:
            _, bal_stale = self._get_balance_snapshot(ttl=60.0)
            if bal_stale or self._is_orders_history_stale(ttl=120.0):
                target_mid = msg_id if msg_id is not None else getattr(sent, "message_id", None)
                target_msg = sent if sent is not None else msg
                self._trigger_main_bg_warmup(chat_id, target_mid, msg=target_msg, force=False)

    def _send_section_card(
        self,
        chat_id: int,
        text: str,
        kb: Any,
        *,
        bg_theme: str,
        title: str,
        badge_text: str = "",
        brand: str = "STARVELL CARDINAL",
        rows: Sequence[tuple[Any, ...]] = (),
        msg: Any = None,
        msg_id: int | None = None,
        call_id: str | None = None,
        overflow_mode: str = "truncate",
    ) -> None:
        if self._is_headless():
            return
        png_bytes: bytes | None = None
        render_fn = getattr(_ui_kit, "render_section_banner", None)
        if callable(render_fn):
            try:
                png_bytes = render_fn(
                    bg_theme=bg_theme,
                    brand=brand,
                    title=title,
                    badge_text=badge_text,
                    rows=rows,
                )
            except Exception as exc:
                log.debug("render_section_banner(%s) err: %s", bg_theme, exc)
                png_bytes = None

        plain_text = _truncate_html(rich_to_plain_html(text), 4096)
        self._deliver_rich_card(
            chat_id,
            text,
            reply_markup=kb,
            photo_bytes=png_bytes,
            fallback_html=plain_text,
            msg=msg,
            msg_id=msg_id,
            call_id=call_id,
        )

    def _collect_profile_summary(self, refresh: bool = False) -> dict[str, Any]:
        get_summary = getattr(self.cardinal, "get_profile_summary", None)
        if callable(get_summary):
            try:
                res = get_summary(ttl=120.0, force=refresh)
                if isinstance(res, dict):
                    return res
            except Exception as exc:
                log.debug("get_profile_summary err: %s", exc)

        rub_k: int | None = None
        held_k: int | None = None
        withdrawable_k: int | None = None
        try:
            bal = self._get_balance_cached(ttl=60.0, force=refresh)
            if isinstance(bal, dict):
                if bal.get("rubBalance") is not None:
                    rub_k = int(bal["rubBalance"])
                if bal.get("heldRubBalance") is not None:
                    held_k = int(bal["heldRubBalance"])
                if bal.get("withdrawableRubBalance") is not None:
                    withdrawable_k = int(bal["withdrawableRubBalance"])
        except Exception:
            pass

        rate_val: Any = None
        try:
            ex = self._get_exchange_rate_cached(kind="usdt-rub-payout", ttl=300.0, force=refresh)
            if isinstance(ex, dict):
                for rk in ("course", "rate", "value", "price", "buyRate", "sellRate", "usdtRub"):
                    if ex.get(rk) is not None:
                        rate_val = ex[rk]
                        break
        except Exception:
            pass

        hold_schedule: dict[str, Any] | None = None
        get_holds = getattr(self.cardinal, "get_hold_schedule", None)
        if callable(get_holds):
            try:
                hs = get_holds(force=refresh)
                if isinstance(hs, dict) and "available" in hs:
                    hold_schedule = hs
            except Exception as exc:
                log.debug("_collect_profile_summary hold_schedule err: %s", exc)

        return {
            "username": str(getattr(self.cardinal, "username", "") or ""),
            "public_id": str(getattr(self.cardinal, "public_id", "") or ""),
            "rating": None,
            "reviews_count": None,
            "reviews_truncated": False,
            "completed_orders_total": None,
            "orders_truncated": False,
            "avatar_url": "",
            "rub_kopeks": rub_k,
            "held_kopeks": held_k,
            "withdrawable_kopeks": withdrawable_k,
            "usdt_rub_rate": rate_val,
            "hold_schedule": hold_schedule,
        }

    def _format_profile_caption_and_kb(self, summary: dict[str, Any]) -> tuple[str, Any]:
        from telebot.types import InlineKeyboardMarkup

        username = str(summary.get("username") or getattr(self.cardinal, "username", "") or "—")
        username_esc = _esc(username)

        reviews_count = summary.get("reviews_count")
        rating = summary.get("rating")
        reviews_truncated = bool(summary.get("reviews_truncated", False))
        if reviews_count is None:
            reviews_line = "<b>—</b>"
        else:
            rc_int = max(0, int(reviews_count))
            rc_str = f"{rc_int:,}".replace(",", " ") + ("+" if reviews_truncated else "")
            if rc_int > 0 and rating is not None:
                reviews_line = f"<b>{rc_str}</b> (⭐ <b>{float(rating):.2f}</b>)"
            else:
                reviews_line = f"<b>{rc_str}</b>"

        completed_total = summary.get("completed_orders_total")
        orders_truncated = bool(summary.get("orders_truncated", False))
        if completed_total is None:
            completed_str = "—"
        else:
            completed_str = f"{max(0, int(completed_total)):,}".replace(",", " ") + (
                "+" if orders_truncated else ""
            )

        rub_k = summary.get("rub_kopeks")
        held_k = summary.get("held_kopeks")
        withdrawable_k = summary.get("withdrawable_kopeks")
        avail_k = withdrawable_k if withdrawable_k is not None else rub_k
        total_k = self._resolve_total_balance_kopeks(summary)
        total_str = f"{kopeks_to_rub(total_k):.2f} ₽" if total_k is not None else "—"
        withdrawable_str = f"{kopeks_to_rub(avail_k):.2f} ₽" if avail_k is not None else "—"

        rate = summary.get("usdt_rub_rate")
        rate_str = f"{_esc(str(rate))} ₽" if rate is not None else "—"

        profile_kv = rich_kv_table([
            ("Аккаунт", f"<code>{username_esc}</code>"),
            ("Отзывы", reviews_line),
            ("Заказы", f"<b>{completed_str}</b>"),
            ("Общий баланс", f"<b>{total_str}</b>"),
            ("К выводу", f"<b>{withdrawable_str}</b>"),
            ("USDT/RUB", f"<b>{rate_str}</b>"),
        ])
        base_caption = f"👤 <b>Профиль Starvell</b>\n{rich_divider()}\n{profile_kv}"

        caption = base_caption
        fitted = False
        for k in range(HOLD_SCHEDULE_MAX_DISPLAY, 0, -1):
            block = _format_hold_schedule_block(summary, max_items=k, rich=True)
            if not block:
                caption = base_caption
                fitted = True
                break
            candidate = base_caption + block
            if len(candidate) <= PROFILE_CAPTION_LIMIT:
                caption = candidate
                fitted = True
                break

        if not fitted:
            schedule = summary.get("hold_schedule")
            raw_items = schedule.get("items") if isinstance(schedule, dict) else None
            items = [it for it in raw_items if isinstance(it, dict)] if isinstance(raw_items, list) else []
            if isinstance(schedule, dict) and schedule.get("available") and items:
                first = items[0]
                amt_str = f"{kopeks_to_rub(int(first.get('amount_kopeks') or 0)):.2f} ₽"
                eff_now = time.time() + float(schedule.get("clock_offset_sec") or 0.0)
                rem_sec = max(0, int(float(first.get("release_ts") or 0.0) - eff_now))
                cd_esc = _esc(_format_hold_countdown(rem_sec))
                compact = f"\n\n⏳ Ближайшая разморозка: <b>{amt_str}</b> (через {cd_esc})"
                if len(base_caption + compact) <= PROFILE_CAPTION_LIMIT:
                    caption = base_caption + compact
                else:
                    caption = base_caption
            else:
                caption = base_caption

        caption = _truncate_html(caption, PROFILE_CAPTION_LIMIT)
        if len(caption) > PROFILE_CAPTION_LIMIT:
            vis_budget = PROFILE_CAPTION_LIMIT
            for _ in range(12):
                if len(caption) <= PROFILE_CAPTION_LIMIT:
                    break
                overflow = len(caption) - PROFILE_CAPTION_LIMIT
                prev_len = len(caption)
                vis_budget = max(1, vis_budget - max(16, overflow))
                caption = _truncate_html(caption, vis_budget)
                if len(caption) >= prev_len and vis_budget > 1:
                    vis_budget = max(1, vis_budget // 2)
                    caption = _truncate_html(caption, vis_budget)

        held_val: int | None = None
        if held_k is not None and not isinstance(held_k, bool):
            try:
                held_val = int(held_k)
            except (TypeError, ValueError):
                held_val = None
        hold_sched = summary.get("hold_schedule")
        raw_hold_items = hold_sched.get("items") if isinstance(hold_sched, dict) else None
        hold_items = [it for it in raw_hold_items if isinstance(it, dict)] if isinstance(raw_hold_items, list) else []
        hold_count = (
            len(hold_items)
            if (
                (held_val is None or held_val > 0)
                and isinstance(hold_sched, dict)
                and bool(hold_sched.get("available", False))
                and hold_items
            )
            else 0
        )

        kb = InlineKeyboardMarkup(row_width=2)
        if hold_count > 0:
            kb.row(
                _btn(f"⏳ Весь холд ({hold_count})", "sc:hold:0", style="primary"),
                _btn("🎯 Расчёт вывода", "sc:hold:calc"),
            )
        kb.row(
            _btn("📊 Статистика", "sc:st:7d:ov", style="primary"),
            _btn("🛒 Заказы", "sc:orders", style="primary"),
        )
        kb.row(
            _btn("🔄 Обновить", "sc:profile:r"),
            _btn("◀ Назад", "sc:main"),
        )
        return caption, kb

    def sys_text_and_kb(self, refresh: bool = False) -> tuple[str, Any]:
        summary = self._collect_profile_summary(refresh=refresh)
        return self._format_profile_caption_and_kb(summary)

    @staticmethod
    def _resolve_total_balance_kopeks(summary: dict[str, Any] | None) -> int | None:
        if not isinstance(summary, dict):
            return None
        rub_k = summary.get("rub_kopeks")
        held_k = summary.get("held_kopeks")
        withdrawable_k = summary.get("withdrawable_kopeks")
        base_k = rub_k if rub_k is not None else withdrawable_k
        if base_k is not None and held_k is not None:
            return int(base_k) + max(0, int(held_k))
        if base_k is not None:
            return int(base_k)
        if held_k is not None:
            return max(0, int(held_k))
        return None

    @classmethod
    def _build_profile_banner_rows(cls, summary: dict[str, Any] | None) -> list[tuple[Any, ...]]:
        if not isinstance(summary, dict):
            return []
        rows: list[tuple[Any, ...]] = []
        total_k = cls._resolve_total_balance_kopeks(summary)
        if total_k is not None:
            rows.append(("Баланс", f"{kopeks_to_rub(total_k):.2f} ₽", "#4ADE80"))
        rating = summary.get("rating")
        reviews_count = summary.get("reviews_count")
        if reviews_count is not None:
            rc_int = max(0, int(reviews_count))
            rc_str = f"{rc_int:,}".replace(",", " ") + ("+" if summary.get("reviews_truncated") else "")
            if rc_int > 0 and rating is not None:
                rows.append(("Рейтинг", f"{float(rating):.2f} ({rc_str})", "#E2C275"))
            else:
                rows.append(("Отзывы", rc_str))
        completed_total = summary.get("completed_orders_total")
        if completed_total is not None:
            co_str = f"{max(0, int(completed_total)):,}".replace(",", " ") + (
                "+" if summary.get("orders_truncated") else ""
            )
            rows.append(("Заказы", co_str))
        return rows[:3]

    def profile_card_and_kb(self, refresh: bool = False) -> tuple[str, Any, bytes | None]:
        summary = self._collect_profile_summary(refresh=refresh)
        self._last_profile_summary = summary
        caption, kb = self._format_profile_caption_and_kb(summary)
        avatar_bytes: bytes | None = None
        get_avatar = getattr(self.cardinal, "get_profile_avatar", None)
        if callable(get_avatar):
            try:
                av_url = str(summary.get("avatar_url") or "").strip() or None
                avatar_bytes = get_avatar(ttl=300.0, force=refresh, avatar_url=av_url)
            except Exception as exc:
                log.debug("get_profile_avatar err: %s", exc)
                avatar_bytes = None
        return caption, kb, avatar_bytes

    def _send_profile_card(
        self,
        chat_id: int,
        *,
        refresh: bool = False,
        msg: Any = None,
        msg_id: int | None = None,
        call_id: str | None = None,
    ) -> None:
        if self._is_headless():
            return
        caption_html, kb, avatar_bytes = self.profile_card_and_kb(refresh=refresh)
        summary = getattr(self, "_last_profile_summary", None)
        if not isinstance(summary, dict):
            summary = None

        username = str((summary or {}).get("username") or getattr(self.cardinal, "username", "") or "Starvell")
        has_api = bool(getattr(self.cardinal, "api", None))
        has_web = bool(getattr(self.cardinal, "web", None))
        if has_api and has_web:
            badge_text, badge_tone = "В СЕТИ", "success"
        elif has_api:
            badge_text, badge_tone = "БАЗОВЫЙ РЕЖИМ", "warning"
        else:
            badge_text, badge_tone = "НЕ В СЕТИ", "danger"

        banner_rows = self._build_profile_banner_rows(summary)
        photo_bytes: bytes | None = None
        render_profile_fn = getattr(_ui_kit, "render_profile_banner", None)
        if callable(render_profile_fn):
            try:
                photo_bytes = render_profile_fn(
                    avatar_bytes,
                    username=username,
                    badge_text=badge_text,
                    badge_tone=badge_tone,
                    bg_theme="accounts",
                    rows=banner_rows,
                )
            except Exception as exc:
                log.debug("profile render_profile_banner err: %s", exc)
                photo_bytes = None

        if photo_bytes is None:
            render_fn = getattr(_ui_kit, "render_section_banner", None)
            if callable(render_fn):
                try:
                    photo_bytes = render_fn(
                        bg_theme="accounts",
                        title="Профиль",
                        badge_text=str(getattr(self.cardinal, "username", "") or f"v{STARVELL_VERSION}"),
                    )
                except Exception as exc:
                    log.debug("profile fallback render_section_banner err: %s", exc)
                    photo_bytes = None

        self._deliver_rich_card(
            chat_id,
            caption_html,
            reply_markup=kb,
            photo_bytes=photo_bytes,
            fallback_html=_truncate_html(rich_to_plain_html(caption_html), 4096),
            msg=msg,
            msg_id=msg_id,
            call_id=call_id,
        )

    def help_text_and_kb(self) -> tuple[str, Any]:
        from telebot.types import InlineKeyboardMarkup

        sections_kv = rich_kv_table([
            ("📦 Лоты", "просмотр, вкл/выкл и поднятие"),
            ("🛒 Заказы и 💬 Чаты", "статистика, переписка, возвраты"),
            ("🤖 Автоматизация", "онлайн, поднятие, автоответ, отзывы"),
            ("🧩 Плагины", "загрузка, вкл/выкл и удаление"),
            ("⚙️ Настройки", "модули, уведомления, блок-лист"),
        ])
        lines = [
            f"❓ <b>Справка · Starvell Cardinal v{_esc(STARVELL_VERSION)}</b>",
            rich_divider(),
            "<b>Основные разделы панели</b>",
            sections_kv,
            rich_divider(),
            "<b>Подключённые плагины</b>",
        ]

        plugin_entries: list[str] = []
        accounted_cmds: set[str] = {"start", "menu", "profile", "help", "cancel", "plugins", "restart", "update", "update_check"}

        host = getattr(self.cardinal, "host", None)
        loaded_plugins = list(getattr(host, "plugins", []) or []) if host is not None else []
        for mod in loaded_plugins:
            mod_file = getattr(mod, "__file__", "") or ""
            fname = Path(mod_file).name if mod_file else ""
            plg_name = _trim_text(getattr(mod, "NAME", None) or (Path(fname).stem if fname else "Плагин"), 48)
            plg_uuid = str(getattr(mod, "UUID", "") or "")
            cmds = self._extract_plugin_commands(module=mod, plugin_uuid=plg_uuid)
            for c, _ in cmds:
                accounted_cmds.add(str(c or "").lstrip("/").strip().lower())
            main_cmd = next((c for c, _ in cmds if "help" not in c.lower()), None)
            help_cmd = next((c for c, _ in cmds if "help" in c.lower()), None)
            if main_cmd and help_cmd:
                plugin_entries.append(
                    f"• <b>{_esc(plg_name)}</b> — <code>/{_esc(main_cmd)}</code> (справка: <code>/{_esc(help_cmd)}</code>)"
                )
            elif main_cmd:
                plugin_entries.append(f"• <b>{_esc(plg_name)}</b> — <code>/{_esc(main_cmd)}</code>")
            elif help_cmd:
                plugin_entries.append(f"• <b>{_esc(plg_name)}</b> — справка: <code>/{_esc(help_cmd)}</code>")
            else:
                plugin_entries.append(f"• <b>{_esc(plg_name)}</b> — активен")

        tg_cmds = getattr(self.tg, "commands", None) or {}
        for raw_c, desc in tg_cmds.items():
            c = str(raw_c or "").lstrip("/").strip().lower()
            if c and c not in accounted_cmds:
                accounted_cmds.add(c)
                desc_part = f" — {_esc(_trim_text(desc, 60))}" if desc else ""
                plugin_entries.append(f"• <code>/{_esc(c)}</code>{desc_part}")

        if plugin_entries:
            lines.extend(plugin_entries)
        else:
            lines.append("Активных плагинов пока нет. Установить их можно в разделе «🧩 Плагины».")

        lines.append(rich_divider())
        lines.append(
            rich_kv_table([
                ("<code>/menu</code>", "главное меню"),
                ("<code>/profile</code>", "профиль и баланс"),
                ("<code>/help</code>", "справка по разделам"),
                ("<code>/update</code>", "проверить/обновить бота"),
                ("<code>/update_check</code>", "проверить обновления"),
                ("<code>/restart</code>", "перезапуск бота"),
                ("<code>/cancel</code>", "отменить ввод"),
            ])
        )

        kb = InlineKeyboardMarkup(row_width=1)
        kb.add(_btn("◀ Назад", "sc:main"))
        return "\n".join(lines), kb

    def _register_main_commands(self, bot: Any) -> None:
        @bot.message_handler(commands=["start", "menu"])
        def _cmd_menu(msg):
            if not self._is_admin(msg):
                return

            def _run() -> None:
                uid = self._extract_user_id(msg, msg.chat.id)
                self._clear_state(msg.chat.id, uid)
                self._send_main_card(msg.chat.id, refresh=False)

            self._guard_message_handler("cmd_menu", msg, _run)

        @bot.message_handler(commands=["profile"])
        def _cmd_profile(msg):
            if not self._is_admin(msg):
                return

            def _run() -> None:
                uid = self._extract_user_id(msg, msg.chat.id)
                self._clear_state(msg.chat.id, uid)
                self._send_profile_card(msg.chat.id, refresh=False)

            self._guard_message_handler("cmd_profile", msg, _run)

        @bot.message_handler(commands=["help"])
        def _cmd_help(msg):
            if not self._is_admin(msg):
                return

            def _run() -> None:
                uid = self._extract_user_id(msg, msg.chat.id)
                self._clear_state(msg.chat.id, uid)
                text, kb = self.help_text_and_kb()
                self._safe_send(msg.chat.id, text, reply_markup=kb)

            self._guard_message_handler("cmd_help", msg, _run)

        @bot.message_handler(commands=["plugins"])
        def _cmd_plugins(msg):
            if not self._is_admin(msg):
                return

            def _run() -> None:
                uid = self._extract_user_id(msg, msg.chat.id)
                self._clear_state(msg.chat.id, uid)
                text, kb = self.plugins_text_and_kb(page=0)
                self._safe_send(msg.chat.id, text, reply_markup=kb)

            self._guard_message_handler("cmd_plugins", msg, _run)

        @bot.message_handler(commands=["cancel"])
        def _cmd_cancel(msg):
            if not self._is_admin(msg):
                return

            def _run() -> None:
                uid = self._extract_user_id(msg, msg.chat.id)
                had_core = self._clear_state(msg.chat.id, uid)
                had_plugin = False
                tg = getattr(self.cardinal, "telegram", None)
                if tg is not None:
                    try:
                        if hasattr(tg, "get_state") and tg.get_state(msg.chat.id, uid):
                            had_plugin = True
                            tg.clear_state(msg.chat.id, uid)
                    except Exception:
                        pass
                if had_core or had_plugin:
                    from telebot.types import InlineKeyboardMarkup

                    kb = InlineKeyboardMarkup(row_width=1)
                    kb.add(_btn("◀ В меню", "sc:main"))
                    self._safe_reply(msg, "✅ Ввод отменён.", reply_markup=kb)
                else:
                    self._safe_reply(msg, "Нет активного ввода.")

            self._guard_message_handler("cmd_cancel", msg, _run)

        @bot.message_handler(commands=["restart"])
        def _cmd_restart(msg):
            if not self._is_admin(msg):
                return

            def _run() -> None:
                uid = self._extract_user_id(msg, msg.chat.id)
                self._clear_state(msg.chat.id, uid)
                text, kb = self.restart_confirm_text_and_kb(back_cb="sc:main")
                self._send_section_card(
                    msg.chat.id,
                    text,
                    kb,
                    bg_theme="settings",
                    title="Перезапуск",
                    badge_text="ПЕРЕЗАПУСК",
                    overflow_mode="text_fallback",
                )

            self._guard_message_handler("cmd_restart", msg, _run)

        @bot.message_handler(commands=["update", "update_check"])
        def _cmd_update(msg):
            if not self._is_admin(msg):
                return

            def _run() -> None:
                uid = self._extract_user_id(msg, msg.chat.id)
                self._clear_state(msg.chat.id, uid)
                raw_txt = str(getattr(msg, "text", "") or "").strip()
                parts = raw_txt.split(maxsplit=1)
                cmd_name = parts[0].lstrip("/").split("@", 1)[0].lower() if parts else "update"
                arg_str = parts[1].strip().lower() if len(parts) > 1 else ""
                # Both /update_check, /update check, and /update (or /update apply) open
                # the Updates card via a non-blocking check without mutating silently.
                _is_check_only = (cmd_name == "update_check") or arg_str.startswith("check")
                self._start_update_check(msg.chat.id, msg=None, msg_id=None, check_only=_is_check_only)

            self._guard_message_handler("cmd_update", msg, _run)

    def _handle_main_cb(self, call: Any, data: str, cid: int, mid: int, uid: int) -> bool:
        if data == "sc:main":
            self._send_main_card(cid, refresh=False, msg=call.message, msg_id=mid, call_id=call.id)
            return True

        if data == "sc:main:r":
            if not getattr(self.cardinal, "api", None):
                self._send_main_card(cid, refresh=False, msg=call.message, msg_id=mid, call_id=call.id)
                return True
            started = self._trigger_main_bg_warmup(cid, mid, msg=call.message, force=True)
            self._safe_answer(call.id, "🔄 Обновляю..." if started else "⏳ Уже обновляю...")
            return True

        if data == "sc:help":
            text, kb = self.help_text_and_kb()
            self._safe_edit(text, cid, mid, reply_markup=kb, call_id=call.id, msg=call.message)
            return True

        if data in ("sc:sys", "sc:profile"):
            self._submit_ui_task(
                cid,
                "profile",
                lambda: self._send_profile_card(cid, refresh=False, msg=call.message, msg_id=mid),
                call_id=call.id,
                answer_text="⏳ Загружаю профиль…",
                msg=call.message,
                msg_id=mid,
            )
            return True

        if data in ("sc:sys:r", "sc:profile:r"):
            self._submit_ui_task(
                cid,
                "profile:r",
                lambda: self._send_profile_card(cid, refresh=True, msg=call.message, msg_id=mid),
                call_id=call.id,
                answer_text="⏳ Обновляю профиль…",
                msg=call.message,
                msg_id=mid,
            )
            return True

        if data.startswith("sc:cancel:"):
            target = data.split(":", 2)[2]
            self._clear_state(cid, uid)
            _known_card_targets = {
                "offers", "chats", "plugins", "sys", "profile",
                "orders", "fees", "auto", "cfg", "settings",
                "tech", "diag", "tech:diag",
            }
            _known_text_targets = {
                "help", "upd", "rev", "rules", "ntf", "bl", "creds",
            }
            if (
                target == "main"
                or (
                    target not in _known_card_targets
                    and target not in _known_text_targets
                    and not target.startswith(("ch:", "pv:"))
                )
            ):
                self._send_main_card(cid, refresh=False, msg=call.message, msg_id=mid, call_id=call.id)
                return True
            text, kb = self._screen_by_name(target)
            if target == "offers":
                total = len(self._offers_cache)
                active_cnt = sum(1 for o in self._offers_cache if o.get("isActive"))
                self._send_section_card(
                    cid,
                    text,
                    kb,
                    bg_theme="reseller",
                    title="Лоты",
                    badge_text=f"{active_cnt} активных из {total}",
                    msg=call.message,
                    msg_id=mid,
                    call_id=call.id,
                )
                return True
            if target == "chats":
                self._send_section_card(
                    cid,
                    text,
                    kb,
                    bg_theme="chats",
                    title="Чаты",
                    badge_text=f"{len(self._chats_cache)} диалогов",
                    msg=call.message,
                    msg_id=mid,
                    call_id=call.id,
                )
                return True
            if target == "plugins":
                total_plg = len(self._plugins_cache)
                active_plg = sum(1 for _, is_act in self._plugins_cache if is_act)
                disabled_plg = total_plg - active_plg
                self._send_section_card(
                    cid,
                    text,
                    kb,
                    bg_theme="plugins",
                    title="Плагины",
                    badge_text=f"{active_plg} подключено",
                    rows=(
                        ("Всего плагинов", str(total_plg)),
                        ("Активных", f"{active_plg} / {total_plg}", "#4ADE80" if active_plg > 0 else "#CBD5E1"),
                        ("Отключённых", str(disabled_plg), "#F87171" if disabled_plg > 0 else "#CBD5E1"),
                    ),
                    msg=call.message,
                    msg_id=mid,
                    call_id=call.id,
                )
                return True
            if target in ("sys", "profile"):
                self._send_profile_card(cid, refresh=False, msg=call.message, msg_id=mid, call_id=call.id)
                return True
            if target == "orders":
                self._send_section_card(
                    cid,
                    text,
                    kb,
                    bg_theme="orders",
                    title="Заказы",
                    badge_text="",
                    msg=call.message,
                    msg_id=mid,
                    call_id=call.id,
                )
                return True
            if target == "fees":
                recs = self.cardinal.commissions.list_all() if getattr(self.cardinal, "commissions", None) else []
                self._send_section_card(
                    cid,
                    text,
                    kb,
                    bg_theme="stats",
                    title="Комиссии",
                    badge_text=f"{len(recs)} категорий",
                    msg=call.message,
                    msg_id=mid,
                    call_id=call.id,
                )
                return True
            if target == "auto":
                cfg_rows_fn = getattr(self, "_settings_banner_rows", None)
                cfg_rows = cfg_rows_fn() if callable(cfg_rows_fn) else ()
                self._send_section_card(
                    cid,
                    text,
                    kb,
                    bg_theme="settings",
                    title="Автоматика",
                    badge_text="АВТО",
                    rows=cfg_rows,
                    msg=call.message,
                    msg_id=mid,
                    call_id=call.id,
                )
                return True
            if target in ("cfg", "settings"):
                cfg_rows_fn = getattr(self, "_settings_banner_rows", None)
                cfg_rows = cfg_rows_fn() if callable(cfg_rows_fn) else ()
                self._send_section_card(
                    cid,
                    text,
                    kb,
                    bg_theme="settings",
                    title="Настройки",
                    badge_text=f"v{STARVELL_VERSION}",
                    rows=cfg_rows,
                    msg=call.message,
                    msg_id=mid,
                    call_id=call.id,
                )
                return True
            if target == "tech":
                self._send_section_card(
                    cid,
                    text,
                    kb,
                    bg_theme="settings",
                    title="Тех. раздел",
                    badge_text="ТЕХ",
                    msg=call.message,
                    msg_id=mid,
                    call_id=call.id,
                )
                return True
            if target in ("diag", "tech:diag"):
                self._send_section_card(
                    cid,
                    text,
                    kb,
                    bg_theme="settings",
                    title="Диагностика",
                    badge_text="СИСТЕМА",
                    msg=call.message,
                    msg_id=mid,
                    call_id=call.id,
                )
                return True
            self._safe_edit(text, cid, mid, reply_markup=kb, call_id=call.id, msg=call.message)
            return True

        return False
