"""Экраны автоматизации: переключатели, отзывы, автоответчик, уведомления и ЧС Starvell Cardinal."""
from __future__ import annotations

import logging
import math
from typing import Any

from cardinal.tg_ui.kit import (
    _BL_PER_PAGE,
    _BUMP_INTERVAL_PRESETS,
    _FALLBACK_CACHE_LOCK,
    _RULES_PER_PAGE,
    _TOGGLE_KEY_MAP,
    _UUID_LIKE_RE,
    _btn,
    _esc,
    _safe_int,
    _short_cb_key,
    _trim_text,
    rich_data_table,
    rich_divider,
    rich_kv_table,
)

log = logging.getLogger("starvell.tg_ui.auto")


class AutoScreensMixin:
    """Миксин экранов автоприветствия, отзывов, правил автоответчика, уведомлений и ЧС."""

    def reviews_cfg_text_and_kb(self) -> tuple[str, Any]:
        from telebot.types import InlineKeyboardMarkup

        arev = self._flag("auto_review_reply")
        tpl_rows = []
        for s in range(1, 6):
            val = self._review_tpl(s)
            tpl_rows.append((f"{s}★", f"<code>{_esc(_trim_text(val, 64)) if val else '—'}</code>"))

        status_kv = rich_kv_table([("Автоответ", "🟢" if arev else "🔴")])
        tpl_kv = rich_kv_table(tpl_rows)
        text = (
            f"⭐ <b>Автоответ на отзывы</b>\n"
            f"{rich_divider()}\n"
            f"{status_kv}\n"
            f"{rich_divider()}\n"
            f"{tpl_kv}\n"
            f"<i>Подстановки: <code>{{username}}</code> — ник покупателя, <code>{{order_id}}</code> — номер заказа, <code>{{rating}}</code> — оценка (1–5).</i>\n"
            f"<i>Нажми на оценку (1★–5★), чтобы задать или изменить текст ответа.</i>"
        )
        kb = InlineKeyboardMarkup(row_width=5)
        kb.row(_btn(f"{'🟢' if arev else '🔴'} Автоответ на отзывы", "sc:tg:arev"))
        kb.row(*[_btn(f"{s}★", f"sc:rev:e:{s}") for s in range(1, 6)])
        kb.row(_btn("◀ Назад", "sc:cfg"))
        return text, kb

    def rules_text_and_kb(self, page: int = 0) -> tuple[str, Any]:
        from telebot.types import InlineKeyboardMarkup

        aresp = self._flag("auto_responder")
        rules = self.store.list_auto_rules() if hasattr(self.store, "list_auto_rules") else []
        total = len(rules)
        pages = max(1, math.ceil(total / _RULES_PER_PAGE))
        page = max(0, min(int(page), pages - 1))
        with (getattr(self, "_cache_lock", None) or _FALLBACK_CACHE_LOCK):
            self._rules_page = page

        start = page * _RULES_PER_PAGE
        chunk = rules[start : start + _RULES_PER_PAGE]

        if chunk:
            rule_rows = [
                (
                    str(start + i + 1),
                    f"<code>{_esc(_trim_text(r.get('trigger') or '', 28))}</code>",
                    _esc(_trim_text(r.get("response") or "", 48)),
                )
                for i, r in enumerate(chunk)
            ]
            body = rich_data_table(
                ("№", "Фраза", "Ответ"),
                rule_rows,
                alignments=("left", "left", "right"),
                striped=True,
                bordered=False,
                compact=True,
            )
        else:
            body = "Правил пока нет. Формат добавления: <code>фраза = ответ</code>."

        page_suffix = f" · стр. {page + 1}/{pages}" if pages > 1 else ""
        status_kv = rich_kv_table([("Автоответчик", "🟢" if aresp else "🔴")])
        text = (
            f"🤖 <b>Правила автоответчика ({total})</b>{page_suffix}\n"
            f"{rich_divider()}\n"
            f"{status_kv}\n"
            f"{rich_divider()}\n"
            f"{body}"
        )
        kb = InlineKeyboardMarkup(row_width=3)
        kb.row(_btn(f"{'🟢' if aresp else '🔴'} Автоответчик", "sc:tg:aresp"))
        kb.row(_btn("➕ Добавить", "sc:rule:add", style="primary"))
        del_btns = [
            _btn(f"🗑 {start + i + 1}", f"sc:rule:d:{r.get('id')}", style="danger")
            for i, r in enumerate(chunk)
            if r.get("id") is not None
        ]
        for i in range(0, len(del_btns), 3):
            kb.row(*del_btns[i : i + 3])
        if pages > 1:
            nav_btns = []
            if page > 0:
                nav_btns.append(_btn("◀", f"sc:rules:p:{page - 1}"))
            nav_btns.append(_btn(f"{page + 1}/{pages}", "sc:noop"))
            if page + 1 < pages:
                nav_btns.append(_btn("▶", f"sc:rules:p:{page + 1}"))
            kb.row(*nav_btns)
        kb.row(_btn("◀ Назад", "sc:cfg"))
        return text, kb

    def ntf_text_and_kb(self) -> tuple[str, Any]:
        from telebot.types import InlineKeyboardMarkup

        nm = self._flag("notify_messages")
        nmo = self._flag("notify_outgoing_messages")
        no = self._flag("notify_orders")
        nr = self._flag("notify_reviews")
        ne = self._flag("notify_errors")

        ntf_kv = rich_kv_table([
            ("💬 Сообщения", "🟢" if nm else "🔴"),
            ("📤 Ответы бота/сайта", "🟢" if nmo else "🔴"),
            ("🛒 Заказы", "🟢" if no else "🔴"),
            ("⭐ Отзывы", "🟢" if nr else "🔴"),
            ("⚠️ Ошибки", "🟢" if ne else "🔴"),
        ])
        text = (
            f"🔔 <b>Уведомления Telegram</b>\n"
            f"{rich_divider()}\n"
            f"{ntf_kv}\n"
            f"<i>Выбери события, о которых бот будет присылать уведомления в этот чат.</i>"
        )
        kb = InlineKeyboardMarkup(row_width=2)
        kb.add(
            _btn(f"{'🟢' if nm else '🔴'} Сообщения", "sc:tg:nm"),
            _btn(f"{'🟢' if no else '🔴'} Заказы", "sc:tg:no"),
        )
        kb.row(
            _btn(
                f"{'🟢' if nmo else '🔴'} Ответы бота/сайта",
                "sc:tg:nmo",
                style="success" if nmo else None,
            )
        )
        kb.add(
            _btn(f"{'🟢' if nr else '🔴'} Отзывы", "sc:tg:nr"),
            _btn(f"{'🟢' if ne else '🔴'} Ошибки", "sc:tg:ne"),
        )
        kb.add(_btn("◀ Назад", "sc:cfg"))
        return text, kb

    def blacklist_text_and_kb(self, page: int = 0) -> tuple[str, Any]:
        from telebot.types import InlineKeyboardMarkup

        entries = list(self.store.blacklist_list() if hasattr(self.store, "blacklist_list") else [])
        total = len(entries)
        pages = max(1, math.ceil(total / _BL_PER_PAGE))
        page = max(0, min(int(page), pages - 1))

        key_map: dict[str, dict[str, Any]] = {}
        for idx, e in enumerate(entries):
            raw_id = str(e.get("buyer_id") or e.get("username") or idx)
            key_map[_short_cb_key(raw_id)] = e

        with (getattr(self, "_cache_lock", None) or _FALLBACK_CACHE_LOCK):
            self._bl_cache = entries
            self._bl_page = page
            self._bl_key_map = key_map

        start = page * _BL_PER_PAGE
        chunk = entries[start : start + _BL_PER_PAGE]

        if chunk:
            bl_rows: list[tuple[str, str]] = []
            for local_i, e in enumerate(chunk):
                uname = str(e.get("username") or "")
                bid = str(e.get("buyer_id") or "")
                label = uname or bid or f"#{start + local_i + 1}"
                raw_reason = str(e.get("reason") or "").strip()
                reason = {"tg_chat": "Из чата", "tg_order": "Из заказа"}.get(raw_reason, raw_reason)
                r_val = _esc(_trim_text(reason, 36)) if reason else "—"
                bl_rows.append((f"<code>{_esc(label)}</code>", r_val))
            body = rich_kv_table(bl_rows)
        else:
            body = "Чёрный список пуст."

        page_suffix = f" · стр. {page + 1}/{pages}" if pages > 1 else ""
        text = f"🚫 <b>Чёрный список ({total})</b>{page_suffix}\n{rich_divider()}\n{body}"
        kb = InlineKeyboardMarkup(row_width=2)
        for local_i, e in enumerate(chunk):
            raw_id = str(e.get("buyer_id") or e.get("username") or (start + local_i))
            bkey = _short_cb_key(raw_id)
            label = str(e.get("username") or e.get("buyer_id") or f"#{start + local_i + 1}")
            kb.row(_btn(f"❌ {_trim_text(label, 28)}", f"sc:bl:d:{bkey}", style="danger"))
        if pages > 1:
            nav_btns = []
            if page > 0:
                nav_btns.append(_btn("◀", f"sc:bl:p:{page - 1}"))
            nav_btns.append(_btn(f"{page + 1}/{pages}", "sc:noop"))
            if page + 1 < pages:
                nav_btns.append(_btn("▶", f"sc:bl:p:{page + 1}"))
            kb.row(*nav_btns)
        kb.row(_btn("➕ Добавить", "sc:bl:add", style="primary"))
        kb.row(_btn("◀ Назад", "sc:cfg"))
        return text, kb

    def _handle_auto_cb(self, call: Any, data: str, cid: int, mid: int, uid: int) -> bool:
        if data.startswith("sc:tg:"):
            short = data.split(":", 2)[2]
            if short == "abi":
                cur_min = max(30, _safe_int(self.store.get("auto_bump_interval_min"), 240))
                next_min = _BUMP_INTERVAL_PRESETS[0]
                for preset in _BUMP_INTERVAL_PRESETS:
                    if preset > cur_min:
                        next_min = preset
                        break
                self.store.set("auto_bump_interval_min", str(next_min))
                text, kb = self.cfg_text_and_kb()
                self._safe_edit(text, cid, mid, reply_markup=kb, call_id=call.id, msg=call.message)
                return True
            store_key = _TOGGLE_KEY_MAP.get(short)
            if store_key:
                self._toggle(store_key)
            if short == "arev":
                text, kb = self.reviews_cfg_text_and_kb()
            elif short == "aresp":
                text, kb = self.rules_text_and_kb(self._rules_page)
            elif short in ("nm", "nmo", "no", "nr", "ne"):
                text, kb = self.ntf_text_and_kb()
            else:
                text, kb = self.cfg_text_and_kb()
            self._safe_edit(text, cid, mid, reply_markup=kb, call_id=call.id, msg=call.message)
            return True

        if data == "sc:edit:ar":
            self._set_state(cid, "ar_text", uid)
            cur = self.store.get("auto_reply_text") or ""
            self._safe_edit(
                f"✏️ Отправьте новый текст приветствия.\n"
                f"Можно вставить <code>{{username}}</code> — подставится ник покупателя.\n\n"
                f"Текущий:\n<code>{_esc(cur or '—')}</code>",
                cid,
                mid,
                reply_markup=self._cancel_kb("cfg"),
                call_id=call.id,
                msg=call.message,
            )
            return True

        if data == "sc:rev":
            text, kb = self.reviews_cfg_text_and_kb()
            self._safe_edit(text, cid, mid, reply_markup=kb, call_id=call.id, msg=call.message)
            return True

        if data.startswith("sc:rev:e:"):
            star_s = data.split(":", 3)[3]
            if star_s not in ("1", "2", "3", "4", "5"):
                self._safe_answer(call.id, "⚠️ Неверная оценка")
                return True
            cur = self._review_tpl(int(star_s))
            self._set_state(cid, f"review_tpl:{star_s}", uid)
            self._safe_edit(
                f"⭐ Отправьте шаблон ответа на отзыв <b>{star_s}★</b> "
                f"(или <code>-</code> чтобы очистить).\n\n"
                f"<b>Доступные подстановки:</b>\n"
                f"• <code>{{username}}</code> — ник покупателя\n"
                f"• <code>{{order_id}}</code> — номер заказа\n"
                f"• <code>{{rating}}</code> — оценка (1–5)\n\n"
                f"Текущий:\n<code>{_esc(cur or '—')}</code>",
                cid,
                mid,
                reply_markup=self._cancel_kb("rev"),
                call_id=call.id,
                msg=call.message,
            )
            return True

        if data == "sc:rules" or data.startswith("sc:rules:p:"):
            page = 0
            if data.startswith("sc:rules:p:"):
                try:
                    page = int(data.split(":", 3)[3])
                except ValueError:
                    page = 0
            text, kb = self.rules_text_and_kb(page=page)
            self._safe_edit(text, cid, mid, reply_markup=kb, call_id=call.id, msg=call.message)
            return True

        if data == "sc:rule:add":
            self._set_state(cid, "rule_add", uid)
            self._safe_edit(
                "🤖 Отправьте правило в формате:\n<code>фраза = ответ</code>\n\n"
                "<i>В ответе можно использовать <code>{username}</code> — подставится ник покупателя.</i>",
                cid,
                mid,
                reply_markup=self._cancel_kb("rules"),
                call_id=call.id,
                msg=call.message,
            )
            return True

        if data.startswith("sc:rule:d:"):
            try:
                rule_id = int(data.split(":", 3)[3])
            except ValueError:
                self._safe_answer(call.id, "⚠️ Неверный ID правила")
                return True
            ok = self.store.delete_auto_rule(rule_id)
            self._safe_answer(call.id, "🗑 Удалено" if ok else "Не найдено")
            text, kb = self.rules_text_and_kb(page=self._rules_page)
            self._safe_edit(text, cid, mid, reply_markup=kb, msg=call.message)
            return True

        if data == "sc:ntf":
            text, kb = self.ntf_text_and_kb()
            self._safe_edit(text, cid, mid, reply_markup=kb, call_id=call.id, msg=call.message)
            return True

        if data == "sc:bl" or data.startswith("sc:bl:p:"):
            page = 0
            if data.startswith("sc:bl:p:"):
                try:
                    page = int(data.split(":", 3)[3])
                except ValueError:
                    page = 0
            text, kb = self.blacklist_text_and_kb(page=page)
            self._safe_edit(text, cid, mid, reply_markup=kb, call_id=call.id, msg=call.message)
            return True

        if data == "sc:bl:add":
            self._set_state(cid, "bl_add", uid)
            self._safe_edit(
                "🚫 Отправьте ник покупателя (можно указать причину через пробел):",
                cid,
                mid,
                reply_markup=self._cancel_kb("bl"),
                call_id=call.id,
                msg=call.message,
            )
            return True

        if data.startswith("sc:bl:d:"):
            raw_key = data.split(":", 3)[3]
            entry: dict[str, Any] | None = None
            with (getattr(self, "_cache_lock", None) or _FALLBACK_CACHE_LOCK):
                if not self._bl_cache and hasattr(self.store, "blacklist_list"):
                    self._bl_cache = list(self.store.blacklist_list())
                    self._bl_key_map = {
                        _short_cb_key(str(e.get("buyer_id") or e.get("username") or i)): e
                        for i, e in enumerate(self._bl_cache)
                    }
                entry = self._bl_key_map.get(raw_key)
                if entry is None and raw_key.isdigit():
                    idx = int(raw_key)
                    if 0 <= idx < len(self._bl_cache):
                        entry = self._bl_cache[idx]
            if entry is not None:
                ident = str(entry.get("buyer_id") or entry.get("username") or "")
                if ident:
                    self.store.blacklist_remove(ident)
                self._safe_answer(call.id, "✅ Убран из ЧС")
            else:
                self._safe_answer(call.id, "Список обновлён")
            text, kb = self.blacklist_text_and_kb(page=self._bl_page)
            self._safe_edit(text, cid, mid, reply_markup=kb, msg=call.message)
            return True

        if data.startswith("sc:bl:c:"):
            try:
                sid = int(data.split(":", 3)[3])
            except ValueError:
                self._safe_answer(call.id, "⚠️ Неверный чат")
                return True
            chat_id = self.store.chat_id_by_short(sid)
            if not chat_id:
                self._safe_answer(call.id, "⚠️ Чат не найден")
                return True
            pid, uname = self._chat_peer_info(None, chat_id)
            ident = pid or uname
            if not ident:
                self._safe_answer(call.id, "⚠️ Покупатель не определён")
                return True
            if self.store.is_blacklisted(buyer_id=pid, username=uname):
                self.store.blacklist_remove(ident)
                self._safe_answer(call.id, "✅ Убран из ЧС")
            else:
                self.store.blacklist_add(ident, username=uname, reason="Из чата")
                self._safe_answer(call.id, "🚫 Добавлен в ЧС")
            orig_text = str(getattr(call.message, "text", "") or getattr(call.message, "caption", "") or "")
            if "Новое сообщение" not in orig_text:
                text, kb = self.chat_view_text_and_kb(sid)
                self._safe_edit(text, cid, mid, reply_markup=kb, msg=call.message)
            return True

        if data.startswith("sc:bl:o:"):
            try:
                osid = int(data.split(":", 3)[3])
            except ValueError:
                self._safe_answer(call.id, "⚠️ Неверный заказ")
                return True
            meta = self.store.order_meta_by_short(osid)
            if not meta:
                self._safe_answer(call.id, "⚠️ Заказ не найден")
                return True
            pid = str(meta.get("buyer_id") or "")
            uname = str(meta.get("buyer_username") or "")
            ident = pid or uname
            if not ident:
                self._safe_answer(call.id, "⚠️ Покупатель не определён")
                return True
            if self.store.is_blacklisted(buyer_id=pid, username=uname):
                self.store.blacklist_remove(ident)
                self._safe_answer(call.id, "✅ Убран из ЧС")
            else:
                self.store.blacklist_add(ident, username=uname, reason="Из заказа")
                self._safe_answer(call.id, "🚫 Добавлен в ЧС")
            text, kb = self._order_alert_text_and_kb(osid, meta)
            self._safe_edit(text, cid, mid, reply_markup=kb, msg=call.message)
            return True

        return False

    def _register_auto_fsm(self, bot: Any, _msg_state: Any) -> None:
        @bot.message_handler(
            content_types=["text"],
            func=lambda m: _msg_state(m) == "ar_text" and not (m.text or "").startswith("/"),
        )
        def _on_ar_text(msg):
            if not self._is_admin(msg):
                return

            def _run() -> None:
                uid = self._extract_user_id(msg, msg.chat.id)
                self.store.set("auto_reply_text", (msg.text or "").strip())
                self._clear_state(msg.chat.id, uid)
                text, kb = self.cfg_text_and_kb()
                self._safe_reply(msg, "✅ Текст приветствия обновлён.")
                self._safe_send(msg.chat.id, text, reply_markup=kb)

            self._guard_message_handler("ar_text", msg, _run, clear_state_on_error=True)

        @bot.message_handler(
            content_types=["text"],
            func=lambda m: _msg_state(m).startswith("review_tpl:")
            and not (m.text or "").startswith("/"),
        )
        def _on_review_tpl(msg):
            if not self._is_admin(msg):
                return

            def _run() -> None:
                uid = self._extract_user_id(msg, msg.chat.id)
                state = self._get_state(msg.chat.id, uid) or ""
                star_s = state.split(":", 1)[1]
                if star_s not in ("1", "2", "3", "4", "5"):
                    self._clear_state(msg.chat.id, uid)
                    return
                raw = (msg.text or "").strip()
                val = "" if raw == "-" else raw
                self._set_review_tpl(int(star_s), val)
                self._clear_state(msg.chat.id, uid)
                text, kb = self.reviews_cfg_text_and_kb()
                note = f"✅ Шаблон для {star_s}★ очищен." if not val else f"✅ Шаблон для {star_s}★ обновлён."
                self._safe_reply(msg, note)
                self._safe_send(msg.chat.id, text, reply_markup=kb)

            self._guard_message_handler("review_tpl", msg, _run, clear_state_on_error=True)

        @bot.message_handler(
            content_types=["text"],
            func=lambda m: _msg_state(m) == "rule_add" and not (m.text or "").startswith("/"),
        )
        def _on_rule_add(msg):
            if not self._is_admin(msg):
                return

            def _run() -> None:
                uid = self._extract_user_id(msg, msg.chat.id)
                raw = (msg.text or "").strip()
                if "=" not in raw:
                    self._safe_reply(
                        msg,
                        "❌ Используйте формат: <code>фраза = ответ</code>",
                        reply_markup=self._cancel_kb("rules"),
                    )
                    return
                trig, resp = raw.split("=", 1)
                trig = trig.strip()
                resp = resp.strip()
                if not trig or not resp:
                    self._safe_reply(
                        msg,
                        "❌ Фраза и ответ не могут быть пустыми.",
                        reply_markup=self._cancel_kb("rules"),
                    )
                    return
                self.store.upsert_auto_rule(trig, resp, match_mode="exact")
                self._clear_state(msg.chat.id, uid)
                text, kb = self.rules_text_and_kb()
                self._safe_reply(msg, "✅ Правило добавлено.")
                self._safe_send(msg.chat.id, text, reply_markup=kb)

            self._guard_message_handler("rule_add", msg, _run, clear_state_on_error=True)

        @bot.message_handler(
            content_types=["text"],
            func=lambda m: _msg_state(m) == "bl_add" and not (m.text or "").startswith("/"),
        )
        def _on_bl_add(msg):
            if not self._is_admin(msg):
                return

            def _run() -> None:
                uid = self._extract_user_id(msg, msg.chat.id)
                raw = (msg.text or "").strip()
                if not raw:
                    return
                parts = raw.split(None, 1)
                ident = parts[0].strip()
                reason = parts[1].strip() if len(parts) > 1 else ""
                if ident.isdigit() or _UUID_LIKE_RE.fullmatch(ident):
                    self.store.blacklist_add(ident, username="", reason=reason)
                else:
                    self.store.blacklist_add(ident, username=ident, reason=reason)
                self._clear_state(msg.chat.id, uid)
                text, kb = self.blacklist_text_and_kb()
                self._safe_reply(msg, f"🚫 <code>{_esc(ident)}</code> добавлен в ЧС.")
                self._safe_send(msg.chat.id, text, reply_markup=kb)

            self._guard_message_handler("bl_add", msg, _run, clear_state_on_error=True)
