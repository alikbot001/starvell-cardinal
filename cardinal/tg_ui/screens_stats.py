"""Экран подробной статистики продаж Starvell Cardinal (кнопка из Профиля)."""
from __future__ import annotations

import logging
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

from cardinal.core.compat import kopeks_to_rub, offer_title, parse_iso_ts
from cardinal.tg_ui import kit as _ui_kit
from cardinal.tg_ui.kit import (
    _btn,
    _esc,
    _truncate_html,
    rich_divider,
    rich_kv_table,
    rich_to_plain_html,
)

log = logging.getLogger("starvell.tg_ui")

STATS_CACHE_TTL_SEC = 120.0
STATS_MAX_ORDERS = 5000
STATS_MAX_PAGES = 50
STATS_CAPTION_LIMIT = 1020

_PERIOD_LABELS = {
    "7d": "7 дней",
    "30d": "30 дней",
    "all": "Всё время",
}
_TAB_LABELS = {
    "ov": "Обзор",
    "cat": "Категории",
    "cli": "Клиенты",
}
_WEEKDAYS_RU = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
_MONTHS_RU = (
    "Янв", "Фев", "Мар", "Апр", "Май", "Июн",
    "Июл", "Авг", "Сен", "Окт", "Ноя", "Дек",
)


def _extract_name(val: Any) -> str:
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, dict):
        for k in ("nameRu", "name_ru", "ru", "name", "title", "displayName", "slug"):
            v = val.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
            if isinstance(v, dict):
                sub = v.get("ru") or v.get("en") or ""
                if isinstance(sub, str) and sub.strip():
                    return sub.strip()
    return ""


def _extract_order_category(details: Any) -> str:
    """Извлекает читаемое название игры/категории из offerDetails."""
    if not isinstance(details, dict):
        return "Прочее"
    game = _extract_name(details.get("game") or details.get("gameName"))
    cat = _extract_name(
        details.get("category")
        or details.get("subCategory")
        or details.get("categoryName")
        or details.get("offerCategory")
    )
    if game and cat and game.lower() != cat.lower():
        return f"{game} · {cat}"
    if game:
        return game
    if cat:
        return cat
    title = offer_title(details)
    if title:
        # Fallback: первое осмысленное слово/префикс до разделителя
        for sep in ("|", "—", " - ", "/", "•"):
            if sep in title:
                part = title.split(sep, 1)[0].strip()
                if 2 <= len(part) <= 28:
                    return part
        return title[:28].strip()
    return "Прочее"


def _extract_order_kopeks(item: dict[str, Any]) -> int:
    for key in ("basePrice", "price", "totalPrice"):
        val = item.get(key)
        if val is None or isinstance(val, bool):
            continue
        try:
            k = int(val)
            if k >= 0:
                return k
        except (TypeError, ValueError):
            continue
    return 0


def _normalize_order_record(item: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    oid = str(item.get("id") or "").strip()
    if not oid:
        return None
    status = str(item.get("status") or "").strip().upper()
    ts = parse_iso_ts(item.get("createdAt") or item.get("created_at"))
    kopeks = _extract_order_kopeks(item)
    try:
        qty = max(1, int(item.get("quantity") or 1))
    except (TypeError, ValueError):
        qty = 1
    details = item.get("offerDetails")
    category = _extract_order_category(details)
    title = offer_title(details) or category
    buyer_obj = item.get("buyer") or {}
    buyer = ""
    if isinstance(buyer_obj, dict):
        buyer = str(buyer_obj.get("username") or buyer_obj.get("publicId") or "").strip()
    return {
        "id": oid,
        "ts": ts,
        "status": status,
        "kopeks": kopeks,
        "qty": qty,
        "category": category[:48],
        "title": title[:64],
        "buyer": buyer[:40],
    }


def _fmt_rub(kopeks: int) -> str:
    rub = kopeks_to_rub(int(kopeks))
    if abs(rub - round(rub)) < 0.005:
        return f"{int(round(rub)):,}".replace(",", " ") + " ₽"
    return f"{rub:,.2f}".replace(",", " ") + " ₽"


def _fmt_rub_compact(kopeks: int) -> str:
    rub = kopeks_to_rub(int(kopeks))
    if rub >= 10000:
        return f"{rub / 1000.0:.1f}k"
    return f"{int(round(rub))}"


def _build_time_bars(
    completed: list[dict[str, Any]],
    period: str,
    now_dt: datetime,
) -> list[tuple[str, int, int]]:
    """Строит столбцы выручки (label, revenue_kopeks, count) для PNG-графика."""
    tz = now_dt.tzinfo or timezone.utc
    if period == "7d":
        today = now_dt.date()
        buckets: dict[Any, list[int]] = {}
        days = [today - timedelta(days=i) for i in range(6, -1, -1)]
        for d in days:
            buckets[d] = [0, 0]
        for r in completed:
            if r["ts"] <= 0:
                continue
            d = datetime.fromtimestamp(r["ts"], tz=tz).date()
            if d in buckets:
                buckets[d][0] += r["kopeks"]
                buckets[d][1] += 1
        return [(_WEEKDAYS_RU[d.weekday()], buckets[d][0], buckets[d][1]) for d in days]

    if period == "30d":
        today = now_dt.date()
        # 6 бакетов по 5 дней (30 дней ровно)
        out: list[tuple[str, int, int]] = []
        for idx in range(5, -1, -1):
            end_d = today - timedelta(days=idx * 5)
            start_d = end_d - timedelta(days=4)
            rev = 0
            cnt = 0
            for r in completed:
                if r["ts"] <= 0:
                    continue
                d = datetime.fromtimestamp(r["ts"], tz=tz).date()
                if start_d <= d <= end_d:
                    rev += r["kopeks"]
                    cnt += 1
            out.append((end_d.strftime("%d.%m"), rev, cnt))
        return out

    # period == "all": последние 6 месяцев
    cur_y, cur_m = now_dt.year, now_dt.month
    months: list[tuple[int, int]] = []
    for back in range(5, -1, -1):
        m = cur_m - back
        y = cur_y
        while m <= 0:
            m += 12
            y -= 1
        months.append((y, m))
    m_buckets: dict[tuple[int, int], list[int]] = {ym: [0, 0] for ym in months}
    for r in completed:
        if r["ts"] <= 0:
            continue
        dt = datetime.fromtimestamp(r["ts"], tz=tz)
        ym = (dt.year, dt.month)
        if ym in m_buckets:
            m_buckets[ym][0] += r["kopeks"]
            m_buckets[ym][1] += 1
    return [(_MONTHS_RU[m - 1], m_buckets[(y, m)][0], m_buckets[(y, m)][1]) for y, m in months]


def compute_stats_snapshot(
    records: list[dict[str, Any]],
    period: str = "7d",
    *,
    now_ts: float | None = None,
    truncated: bool = False,
) -> dict[str, Any]:
    """Чистая функция агрегации статистики продаж (удобна для юнит-тестов)."""
    if period not in _PERIOD_LABELS:
        period = "7d"
    now = float(now_ts if now_ts is not None else time.time())
    local_tz = datetime.now().astimezone().tzinfo or timezone.utc
    now_dt = datetime.fromtimestamp(now, tz=local_tz)

    window_sec = 7 * 86400 if period == "7d" else (30 * 86400 if period == "30d" else None)
    cur_start = (now - window_sec) if window_sec is not None else 0.0
    prev_start = (cur_start - window_sec) if window_sec is not None else None

    cur_records: list[dict[str, Any]] = []
    prev_rev = 0
    for r in records:
        ts = int(r.get("ts") or 0)
        if window_sec is None:
            cur_records.append(r)
        else:
            if ts >= cur_start:
                cur_records.append(r)
            elif prev_start is not None and prev_start <= ts < cur_start:
                if r.get("status") == "COMPLETED":
                    prev_rev += int(r.get("kopeks") or 0)

    completed = [r for r in cur_records if r.get("status") == "COMPLETED"]
    refunded = [r for r in cur_records if r.get("status") in ("REFUNDED", "CANCELLED", "CANCELED")]
    active = [r for r in cur_records if r.get("status") not in ("COMPLETED", "REFUNDED", "CANCELLED", "CANCELED")]

    rev_k = sum(int(r["kopeks"]) for r in completed)
    comp_cnt = len(completed)
    ref_cnt = len(refunded)
    act_cnt = len(active)
    closed_cnt = comp_cnt + ref_cnt
    refund_pct = (ref_cnt * 100.0 / closed_cnt) if closed_cnt > 0 else 0.0
    avg_k = (rev_k // comp_cnt) if comp_cnt > 0 else 0

    delta_pct: float | None = None
    if window_sec is not None and prev_rev > 0:
        delta_pct = (rev_k - prev_rev) * 100.0 / prev_rev

    # Лучший день
    day_totals: dict[Any, list[int]] = defaultdict(lambda: [0, 0])
    for r in completed:
        if r["ts"] > 0:
            d = datetime.fromtimestamp(r["ts"], tz=local_tz).date()
            day_totals[d][0] += r["kopeks"]
            day_totals[d][1] += 1
    best_day_label = "—"
    best_day_k = 0
    best_day_cnt = 0
    if day_totals:
        bd, (bk, bc) = max(day_totals.items(), key=lambda kv: (kv[1][0], kv[1][1]))
        best_day_label = f"{bd.strftime('%d.%m')} ({_WEEKDAYS_RU[bd.weekday()]})"
        best_day_k = bk
        best_day_cnt = bc

    # Категории
    cat_agg: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for r in completed:
        cat_agg[r["category"]][0] += r["kopeks"]
        cat_agg[r["category"]][1] += 1
    categories = []
    for name, (ck, cc) in sorted(cat_agg.items(), key=lambda kv: (-kv[1][0], -kv[1][1], kv[0])):
        share = (ck * 100.0 / rev_k) if rev_k > 0 else 0.0
        categories.append({
            "name": name,
            "kopeks": ck,
            "count": cc,
            "share_pct": share,
        })

    # Топ-лоты
    lot_agg: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for r in completed:
        lot_agg[r["title"]][0] += r["kopeks"]
        lot_agg[r["title"]][1] += 1
    top_lots = [
        {"title": t, "kopeks": lk, "count": lc}
        for t, (lk, lc) in sorted(lot_agg.items(), key=lambda kv: (-kv[1][0], -kv[1][1], kv[0]))[:10]
    ]

    # Клиенты и пиковые часы (6 блоков по 4 часа)
    buyer_agg: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    hour_blocks = [0] * 6  # 00-04, 04-08, 08-12, 12-16, 16-20, 20-24
    for r in completed:
        b = r.get("buyer") or ""
        if b:
            buyer_agg[b][0] += r["kopeks"]
            buyer_agg[b][1] += 1
        if r["ts"] > 0:
            hr = datetime.fromtimestamp(r["ts"], tz=local_tz).hour
            hour_blocks[min(5, hr // 4)] += 1

    unique_buyers = len(buyer_agg)
    repeat_buyers = sum(1 for _, (_, bc) in buyer_agg.items() if bc >= 2)
    repeat_pct = (repeat_buyers * 100.0 / unique_buyers) if unique_buyers > 0 else 0.0
    top_buyers = [
        {"buyer": b, "kopeks": bk, "count": bc}
        for b, (bk, bc) in sorted(buyer_agg.items(), key=lambda kv: (-kv[1][0], -kv[1][1], kv[0]))[:10]
    ]
    hour_labels = ("00–04", "04–08", "08–12", "12–16", "16–20", "20–24")
    peak_hour_label = "—"
    if any(hour_blocks):
        pi = max(range(6), key=lambda i: hour_blocks[i])
        peak_hour_label = hour_labels[pi]
    hour_bars = [(hour_labels[i], hour_blocks[i], hour_blocks[i]) for i in range(6)]

    bars = _build_time_bars(completed, period, now_dt)

    return {
        "period": period,
        "period_label": _PERIOD_LABELS[period],
        "revenue_kopeks": rev_k,
        "prev_revenue_kopeks": prev_rev,
        "delta_pct": delta_pct,
        "completed_count": comp_cnt,
        "refunded_count": ref_cnt,
        "active_count": act_cnt,
        "total_count": len(cur_records),
        "refund_pct": refund_pct,
        "avg_kopeks": avg_k,
        "best_day_label": best_day_label,
        "best_day_kopeks": best_day_k,
        "best_day_count": best_day_cnt,
        "bars": bars,
        "categories": categories,
        "top_lots": top_lots,
        "unique_buyers": unique_buyers,
        "repeat_buyers": repeat_buyers,
        "repeat_pct": repeat_pct,
        "top_buyers": top_buyers,
        "peak_hour_label": peak_hour_label,
        "hour_bars": hour_bars,
        "truncated": truncated,
    }


def _safe_expandable_block(lines: list[str], budget: int) -> str:
    """Собирает <blockquote expandable>...</> в рамках оставшегося лимита символов."""
    if not lines or budget < 60:
        return ""
    open_tag = "\n<blockquote expandable>"
    close_tag = "</blockquote>"
    inner_budget = budget - len(open_tag) - len(close_tag) - 24
    if inner_budget < 20:
        return ""
    kept: list[str] = []
    used = 0
    for idx, ln in enumerate(lines):
        add = len(ln) + (1 if kept else 0)
        if used + add > inner_budget:
            rem = len(lines) - idx
            if rem > 0:
                kept.append(f"<i>… и ещё {rem}</i>")
            break
        kept.append(ln)
        used += add
    if not kept:
        return ""
    return f"{open_tag}{chr(10).join(kept)}{close_tag}"


class StatsScreensMixin:
    """Подробная статистика продаж (доступна из экрана Профиля без лишних команд)."""

    def _stats_lock(self) -> threading.Lock:
        lock = getattr(self, "_stats_cache_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._stats_cache_lock = lock
        return lock

    def _is_stats_cache_warm(self) -> bool:
        with self._stats_lock():
            entry = getattr(self, "_stats_orders_cache", None)
            if not entry:
                return False
            return (time.monotonic() - entry[0]) < STATS_CACHE_TTL_SEC

    def _collect_stats_orders(self, *, refresh: bool = False) -> tuple[list[dict[str, Any]], bool, str]:
        """Собирает заказы через SellerAPI.orders_list с TTL-кешем и single-flight."""
        lock = self._stats_lock()
        stale_records: list[dict[str, Any]] = []
        stale_trunc = False
        wait_event: threading.Event | None = None
        is_leader = False

        for _ in range(2):
            now = time.monotonic()
            with lock:
                cached = getattr(self, "_stats_orders_cache", None)
                if cached is not None:
                    stale_records = list(cached[1])
                    stale_trunc = bool(cached[2])
                    if not refresh and (now - cached[0]) < STATS_CACHE_TTL_SEC:
                        return stale_records, stale_trunc, ""
                inflight = getattr(self, "_stats_inflight_event", None)
                if inflight is not None:
                    wait_event = inflight
                else:
                    wait_event = threading.Event()
                    self._stats_inflight_event = wait_event
                    is_leader = True
                    break

            wait_event.wait(timeout=25.0)
            now = time.monotonic()
            with lock:
                cached = getattr(self, "_stats_orders_cache", None)
                if cached is not None and (now - cached[0]) < max(STATS_CACHE_TTL_SEC, 5.0):
                    return list(cached[1]), bool(cached[2]), ""
            refresh = False

        if not is_leader:
            return stale_records, stale_trunc, ""

        records: list[dict[str, Any]] = []
        truncated = False
        err_msg = ""
        try:
            api = getattr(self.cardinal, "api", None)
            if api is None or not callable(getattr(api, "orders_list", None)):
                err_msg = "API Starvell не подключён"
            else:
                offset = 0
                seen_ids: set[str] = set()
                for page_num in range(STATS_MAX_PAGES):
                    page = api.orders_list(limit=100, offset=offset)
                    batch = (page or {}).get("data") or []
                    if not batch:
                        break
                    for item in batch:
                        rec = _normalize_order_record(item)
                        if rec is None or rec["id"] in seen_ids:
                            continue
                        seen_ids.add(rec["id"])
                        records.append(rec)
                        if len(records) >= STATS_MAX_ORDERS:
                            truncated = True
                            break
                    if truncated or not (page or {}).get("hasMore"):
                        break
                    offset += 100
                    if page_num + 1 >= STATS_MAX_PAGES:
                        truncated = True
        except Exception as exc:
            log.warning("stats orders_list error: %s", exc)
            err_msg = "Не удалось обновить заказы, показаны сохранённые данные"
        finally:
            with lock:
                if not err_msg:
                    self._stats_orders_cache = (time.monotonic(), records, truncated)
                elif stale_records:
                    records = stale_records
                    truncated = stale_trunc
                ev = getattr(self, "_stats_inflight_event", None)
                self._stats_inflight_event = None
                if ev is not None:
                    ev.set()

        return records, truncated, err_msg

    def _build_stats_kb(self, period: str, tab: str) -> Any:
        from telebot.types import InlineKeyboardMarkup

        kb = InlineKeyboardMarkup(row_width=3)
        p_btns = []
        for p_key, p_lbl in (("7d", "7 дней"), ("30d", "30 дней"), ("all", "Всё время")):
            active = p_key == period
            lbl = f"• {p_lbl}" if active else p_lbl
            cb = "sc:noop" if active else f"sc:st:{p_key}:{tab}"
            p_btns.append(
                _btn(lbl, cb, style="success" if active else "default")
            )
        kb.row(*p_btns)

        t_btns = []
        for t_key, t_lbl in (("ov", "📈 Обзор"), ("cat", "🏆 Категории"), ("cli", "👥 Клиенты")):
            active = t_key == tab
            cb = f"sc:st:noop:{t_key}" if active else f"sc:st:{period}:{t_key}"
            t_btns.append(
                _btn(t_lbl, cb, style="primary" if active else "default")
            )
        kb.row(*t_btns)

        kb.row(
            _btn("🔄 Обновить", f"sc:st:r:{period}:{tab}"),
            _btn("◀ Профиль", "sc:profile"),
        )
        return kb

    def _format_stats_caption(self, snap: dict[str, Any], tab: str, warn_msg: str = "") -> str:
        p_lbl = _esc(snap["period_label"])
        rev_str = _fmt_rub(snap["revenue_kopeks"])
        delta = snap.get("delta_pct")
        if delta is not None:
            sign = "+" if delta >= 0 else ""
            delta_str = f" ({sign}{delta:.0f}%)"
        else:
            delta_str = ""
        trunc_note = " <i>(посл. 5 000)</i>" if snap.get("truncated") else ""
        warn_line = f"\n⚠️ <i>{_esc(warn_msg)}</i>" if warn_msg else ""

        if tab == "ov":
            best_str = (
                f"{_esc(snap['best_day_label'])} · {_fmt_rub(snap['best_day_kopeks'])}"
                if snap["best_day_kopeks"] > 0
                else "—"
            )
            kv = rich_kv_table([
                ("Выручка", f"<b>{rev_str}</b>{delta_str}"),
                ("Выполнено", f"<b>{snap['completed_count']}</b>"),
                ("Средний чек", f"<b>{_fmt_rub(snap['avg_kopeks'])}</b>"),
                ("Возвраты", f"<b>{snap['refunded_count']}</b> ({snap['refund_pct']:.1f}%)"),
                ("Лучший день", f"<b>{best_str}</b>"),
            ])
            base = f"📊 <b>Статистика продаж · {p_lbl}</b>{trunc_note}\n{rich_divider()}\n{kv}{warn_line}"
            cats = snap.get("categories") or []
            if cats:
                extra_lines = [
                    f"<b>{i}.</b> {_esc(c['name'])} — <b>{_fmt_rub(c['kopeks'])}</b> ({c['count']} · {c['share_pct']:.0f}%)"
                    for i, c in enumerate(cats, 1)
                ]
                base += _safe_expandable_block(
                    ["<b>Топ категорий (нажми, чтобы раскрыть):</b>"] + extra_lines,
                    STATS_CAPTION_LIMIT - len(base),
                )
            return _truncate_html(base, STATS_CAPTION_LIMIT)

        if tab == "cat":
            cats = snap.get("categories") or []
            lots = snap.get("top_lots") or []
            if not cats:
                base = (
                    f"🏆 <b>Категории и лоты · {p_lbl}</b>\n{rich_divider()}\n"
                    f"За этот период завершённых продаж пока нет.{warn_line}"
                )
                return _truncate_html(base, STATS_CAPTION_LIMIT)

            top_visible = cats[:3]
            kv_rows = [
                (
                    f"{i}. {_esc(c['name'][:22])}",
                    f"<b>{_fmt_rub(c['kopeks'])}</b> · {c['share_pct']:.0f}% ({c['count']})",
                )
                for i, c in enumerate(top_visible, 1)
            ]
            base = (
                f"🏆 <b>Категории и лоты · {p_lbl}</b>{trunc_note}\n"
                f"{rich_divider()}\n"
                f"{rich_kv_table(kv_rows)}{warn_line}"
            )
            expand_lines: list[str] = []
            if len(cats) > 3:
                expand_lines.append("<b>Остальные категории:</b>")
                for i, c in enumerate(cats[3:], 4):
                    expand_lines.append(
                        f"{i}. {_esc(c['name'])} — <b>{_fmt_rub(c['kopeks'])}</b> ({c['count']} · {c['share_pct']:.0f}%)"
                    )
            if lots:
                if expand_lines:
                    expand_lines.append("")
                expand_lines.append("<b>Топ лотов по выручке:</b>")
                for i, lt in enumerate(lots[:8], 1):
                    expand_lines.append(
                        f"{i}. {_esc(lt['title'][:36])} — <b>{_fmt_rub(lt['kopeks'])}</b> ({lt['count']})"
                    )
            if expand_lines:
                base += _safe_expandable_block(expand_lines, STATS_CAPTION_LIMIT - len(base))
            return _truncate_html(base, STATS_CAPTION_LIMIT)

        # tab == "cli"
        kv = rich_kv_table([
            ("Уникальных", f"<b>{snap['unique_buyers']}</b>"),
            ("Повторных", f"<b>{snap['repeat_buyers']}</b> ({snap['repeat_pct']:.0f}%)"),
            ("Пик продаж", f"<b>{_esc(snap['peak_hour_label'])}</b>"),
            ("Всего заказов", f"<b>{snap['completed_count']}</b>"),
        ])
        base = f"👥 <b>Клиенты и активность · {p_lbl}</b>{trunc_note}\n{rich_divider()}\n{kv}{warn_line}"
        buyers = snap.get("top_buyers") or []
        if buyers:
            b_lines = ["<b>Топ покупателей:</b>"] + [
                f"{i}. <code>{_esc(b['buyer'])}</code> — <b>{_fmt_rub(b['kopeks'])}</b> ({b['count']} зак.)"
                for i, b in enumerate(buyers, 1)
            ]
            base += _safe_expandable_block(b_lines, STATS_CAPTION_LIMIT - len(base))
        return _truncate_html(base, STATS_CAPTION_LIMIT)

    def _render_stats_photo(self, snap: dict[str, Any], tab: str) -> bytes | None:
        render_fn = getattr(_ui_kit, "render_stats_banner", None)
        if callable(render_fn):
            try:
                return render_fn(snap, tab=tab)
            except Exception as exc:
                log.debug("render_stats_banner err: %s", exc)
        fallback_fn = getattr(_ui_kit, "render_section_banner", None)
        if callable(fallback_fn):
            try:
                return fallback_fn(
                    bg_theme="stats",
                    title=f"Статистика · {snap['period_label']}",
                    badge_text=_fmt_rub(snap["revenue_kopeks"]),
                )
            except Exception as exc:
                log.debug("stats fallback banner err: %s", exc)
        return None

    def _send_stats_card(
        self,
        chat_id: int,
        *,
        period: str = "7d",
        tab: str = "ov",
        refresh: bool = False,
        msg: Any = None,
        msg_id: int | None = None,
        call_id: str | None = None,
    ) -> None:
        if self._is_headless():
            return
        if period not in _PERIOD_LABELS:
            period = "7d"
        if tab not in _TAB_LABELS:
            tab = "ov"

        records, truncated, warn_msg = self._collect_stats_orders(refresh=refresh)
        snap = compute_stats_snapshot(records, period=period, truncated=truncated)
        caption_html = self._format_stats_caption(snap, tab, warn_msg=warn_msg)
        kb = self._build_stats_kb(period, tab)
        photo_bytes = self._render_stats_photo(snap, tab)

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

    def _handle_stats_cb(self, call: Any, data: str, cid: int, mid: int, uid: int) -> bool:
        if not data.startswith("sc:st:"):
            return False
        if data.startswith("sc:st:noop:"):
            self._safe_answer(call.id)
            return True

        parts = data.split(":")
        # sc:st:<period>:<tab>  или  sc:st:r:<period>:<tab>
        is_refresh = len(parts) >= 5 and parts[2] == "r"
        if is_refresh:
            period = parts[3] if len(parts) > 3 else "7d"
            tab = parts[4] if len(parts) > 4 else "ov"
        else:
            period = parts[2] if len(parts) > 2 else "7d"
            tab = parts[3] if len(parts) > 3 else "ov"

        if period not in _PERIOD_LABELS:
            period = "7d"
        if tab not in _TAB_LABELS:
            tab = "ov"

        warm = (not is_refresh) and self._is_stats_cache_warm()
        answer_text = "" if warm else ("🔄 Обновляю статистику…" if is_refresh else "⏳ Собираю статистику…")
        task_key = f"stats:{'r:' if is_refresh else ''}{period}:{tab}"

        self._submit_ui_task(
            cid,
            task_key,
            lambda: self._send_stats_card(
                cid,
                period=period,
                tab=tab,
                refresh=is_refresh,
                msg=call.message,
                msg_id=mid,
            ),
            call_id=call.id,
            answer_text=answer_text,
            msg=call.message,
            msg_id=mid,
        )
        return True
