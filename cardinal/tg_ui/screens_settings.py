"""Экраны настроек, обновлений, технического раздела, диагностики и ключей Starvell Cardinal."""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any

from cardinal.core import updater as _updater
from cardinal.core.env import mask_secret, parse_netscape_cookies, update_env_file
from cardinal.core.errors import format_user_error
from cardinal.tg_ui.kit import (
    STARVELL_VERSION,
    _BUMP_INTERVAL_PRESETS,
    _TOGGLE_KEY_MAP,
    _btn,
    _esc,
    _redact_secrets,
    _safe_int,
    _trim_text,
    rich_divider,
    rich_kv_table,
)
from cardinal.tg_ui.screens_main import _collect_system_metrics

log = logging.getLogger("starvell.tg_ui.settings")


class SettingsScreensMixin:
    """Миксин настроек, обновлений (sc:upd / sc:upd:go), тех. раздела, диагностики и ключей."""

    def cfg_text_and_kb(self) -> tuple[str, Any]:
        from telebot.types import InlineKeyboardMarkup

        eo = self._flag("eternal_online")
        ab = self._flag("auto_bump")
        ar = self._flag("auto_reply")
        arest = self._flag("auto_restore")
        adis = self._flag("auto_disable")
        bump_min = max(30, _safe_int(self.store.get("auto_bump_interval_min"), 240))

        cfg_kv = rich_kv_table([
            ("Вечный онлайн", "🟢" if eo else "🔴"),
            ("Автоподнятие", f"{'🟢' if ab else '🔴'} ({bump_min} мин)"),
            ("Приветствие", "🟢" if ar else "🔴"),
            ("Возврат лотов", "🟢" if arest else "🔴"),
            ("Скрыть пустые", "🟢" if adis else "🔴"),
        ])
        text = (
            f"⚙️ <b>Настройки Starvell Cardinal</b>\n"
            f"{rich_divider()}\n"
            f"{cfg_kv}\n"
            f"{rich_divider()}\n"
            f"<i>Автоматика — онлайн и лоты · Отзывы и Автоответ — шаблоны в чат · Тех. раздел — ключи и диагностика.</i>"
        )
        kb = InlineKeyboardMarkup(row_width=2)
        kb.add(
            _btn("🤖 Автоматика", "sc:auto", style="primary"),
            _btn("⭐ Отзывы", "sc:rev"),
        )
        kb.add(
            _btn("💬 Автоответ", "sc:rules"),
            _btn("🔔 Уведомления", "sc:ntf"),
        )
        kb.add(
            _btn("🚫 Блок-лист", "sc:bl"),
            _btn("🔧 Тех. раздел", "sc:tech"),
        )
        kb.add(_btn("⬆️ Обновления", "sc:upd"))
        kb.add(_btn("◀ Назад", "sc:main"))
        return text, kb

    def auto_text_and_kb(self) -> tuple[str, Any]:
        from telebot.types import InlineKeyboardMarkup

        eo = self._flag("eternal_online")
        ab = self._flag("auto_bump")
        ar = self._flag("auto_reply")
        arest = self._flag("auto_restore")
        adis = self._flag("auto_disable")
        ar_text = (self.store.get("auto_reply_text") or "").strip()
        bump_min = max(30, _safe_int(self.store.get("auto_bump_interval_min"), 240))

        auto_kv = rich_kv_table([
            ("Вечный онлайн", "🟢" if eo else "🔴"),
            ("Автоподнятие", f"{'🟢' if ab else '🔴'} ({bump_min} мин)"),
            ("Приветствие", "🟢" if ar else "🔴"),
            ("Возврат лотов", "🟢" if arest else "🔴"),
            ("Скрыть пустые", "🟢" if adis else "🔴"),
        ])
        ar_preview = _esc(_trim_text(ar_text, 100)) if ar_text else "—"
        text = (
            f"🤖 <b>Автоматика Starvell</b>\n"
            f"{rich_divider()}\n"
            f"{auto_kv}\n"
            f"{rich_divider()}\n"
            f"💬 <b>Приветствие:</b> <i>{ar_preview}</i>\n"
            f"<i>Возврат лотов — снова включает лот после продажи · Скрыть пустые — выключает при остатке 0.</i>"
        )
        kb = InlineKeyboardMarkup(row_width=2)
        kb.add(
            _btn(f"{'🟢' if eo else '🔴'} Вечный онлайн", "sc:tg:eo"),
            _btn(f"{'🟢' if ab else '🔴'} Автоподнятие", "sc:tg:ab"),
        )
        kb.add(
            _btn(f"⏱ Интервал: {bump_min}м", "sc:tg:abi"),
            _btn("✏️ Текст приветствия", "sc:edit:ar"),
        )
        kb.add(
            _btn(f"{'🟢' if ar else '🔴'} Приветствие", "sc:tg:ar"),
            _btn(f"{'🟢' if arest else '🔴'} Возврат лотов", "sc:tg:arest"),
        )
        kb.add(_btn(f"{'🟢' if adis else '🔴'} Скрыть пустые", "sc:tg:adis"))
        kb.add(_btn("◀ Назад", "sc:cfg"))
        return text, kb

    settings_text_and_kb = cfg_text_and_kb

    def _settings_banner_rows(self) -> tuple[tuple[str, str, str], ...]:
        """Возвращает реальные живые статусы переключателей настроек для Split Blade баннера."""
        eo = self._flag("eternal_online")
        ab = self._flag("auto_bump")
        ar = self._flag("auto_reply")
        arest = self._flag("auto_restore")
        bump_min = max(30, _safe_int(self.store.get("auto_bump_interval_min"), 240))
        return (
            ("Вечный онлайн", "Вкл" if eo else "Выкл", "#4ADE80" if eo else "#F87171"),
            ("Автоподнятие", f"Вкл ({bump_min} мин)" if ab else "Выкл", "#4ADE80" if ab else "#F87171"),
            ("Приветствие", "Вкл" if ar else "Выкл", "#4ADE80" if ar else "#F87171"),
            ("Автовосстановление", "Вкл" if arest else "Выкл", "#4ADE80" if arest else "#F87171"),
        )

    def update_text_and_kb(self, info: dict[str, Any] | None = None) -> tuple[str, Any]:
        from telebot.types import InlineKeyboardMarkup

        res = info if isinstance(info, dict) else _updater.check_for_updates(self.root)
        local_ver = str(res.get("local_version") or STARVELL_VERSION)
        kb = InlineKeyboardMarkup(row_width=1)

        if not res.get("ok"):
            err = _esc(res.get("error") or "Не удалось проверить обновления.")
            err_kv = rich_kv_table([("Текущая версия", f"<b>v{_esc(local_ver)}</b>")])
            text = (
                f"⬆️ <b>Обновления Starvell Cardinal</b>\n"
                f"{rich_divider()}\n"
                f"{err_kv}\n\n"
                f"❌ {err}"
            )
            kb.add(_btn("🔄 Проверить снова", "sc:upd"))
            kb.add(_btn("◀ Назад", "sc:cfg"))
            return text, kb

        remote_ver = str(res.get("remote_version") or local_ver)
        changelog = str(res.get("changelog") or "").strip()
        status_str = "⬆️ Доступно обновление" if res.get("update_available") else "✅ Актуальная версия"
        ver_kv = rich_kv_table([
            ("Текущая версия", f"<b>v{_esc(local_ver)}</b>"),
            ("Последняя версия", f"<b>v{_esc(remote_ver)}</b>"),
            ("Статус", status_str),
        ])
        lines = [
            "⬆️ <b>Обновления Starvell Cardinal</b>",
            rich_divider(),
            ver_kv,
        ]
        if changelog:
            chg_esc = _esc(_trim_text(changelog, 500, single_line=False))
            chg_body = (
                f"<blockquote expandable>{chg_esc}</blockquote>"
                if (len(chg_esc) > 160 or chg_esc.count("\n") >= 2)
                else chg_esc
            )
            lines.append(f"{rich_divider()}\n📝 <b>Что нового</b>\n{chg_body}")

        if res.get("update_available"):
            lines.append("\nНастройки, история и плагины сохранятся.")
            kb.add(_btn("⬇️ Обновить", "sc:upd:go", style="success"))
        else:
            kb.add(_btn("🔄 Проверить снова", "sc:upd"))
        kb.add(_btn("◀ Назад", "sc:cfg"))
        return "\n".join(lines), kb

    def _start_update_check(
        self,
        cid: int,
        *,
        msg: Any = None,
        msg_id: int | None = None,
        check_only: bool = False,
    ) -> None:
        """Показывает статус проверки мгновенно и запускает проверку GitHub в фоновом потоке."""
        from telebot.types import InlineKeyboardMarkup

        wait_kb = InlineKeyboardMarkup(row_width=1)
        wait_kb.add(_btn("◀ Назад", "sc:cfg"))
        wait_kv = rich_kv_table([
            ("Текущая версия", f"<b>v{_esc(STARVELL_VERSION)}</b>"),
            ("Статус", "⏳ Проверяю обновления..."),
        ])
        wait_text = f"⬆️ <b>Обновления Starvell Cardinal</b>\n{rich_divider()}\n{wait_kv}"

        target_msg = msg
        target_mid = msg_id
        if target_mid is not None:
            self._safe_edit(wait_text, cid, target_mid, reply_markup=wait_kb, msg=target_msg)
        else:
            sent = self._safe_send(cid, wait_text, reply_markup=wait_kb)
            target_msg = sent
            target_mid = getattr(sent, "message_id", None)

        check_lock = getattr(self, "_update_check_lock", None)
        if check_lock is None:
            check_lock = threading.Lock()
            self._update_check_lock = check_lock
        with check_lock:
            if getattr(self, "_update_check_inflight", False):
                return
            self._update_check_inflight = True

        def _worker() -> None:
            try:
                try:
                    res = _updater.check_for_updates(self.root)
                except Exception as exc:
                    res = {
                        "ok": False,
                        "update_available": False,
                        "local_version": STARVELL_VERSION,
                        "error": _redact_secrets(str(exc)),
                    }
                finally:
                    with check_lock:
                        self._update_check_inflight = False

                self._last_update_check = (time.monotonic(), res)
                text, kb = self.update_text_and_kb(info=res)
                try:
                    self._send_section_card(
                        cid,
                        text,
                        kb,
                        bg_theme="settings",
                        title="Обновления",
                        badge_text="ОБНОВЛЕНИЕ",
                        msg=target_msg,
                        msg_id=target_mid,
                    )
                except Exception as exc:
                    log.debug("tg update check edit err: %s", _redact_secrets(str(exc)))
            except Exception as exc:
                log.warning("sv-tg-upd-check worker error: %s", _redact_secrets(str(exc)))
            finally:
                with check_lock:
                    self._update_check_inflight = False

        threading.Thread(target=_worker, daemon=True, name="sv-tg-upd-check").start()

    def tech_text_and_kb(self) -> tuple[str, Any]:
        from telebot.types import InlineKeyboardMarkup

        api_st = "🟢 подключён" if getattr(self.cardinal, "api", None) else "🔴 нет"
        web_st = "🟢 активна" if getattr(self.cardinal, "web", None) else "🔴 не задана"
        tech_kv = rich_kv_table([
            ("Версия", f"<b>v{_esc(STARVELL_VERSION)}</b>"),
            ("API", api_st),
            ("Веб-сессия", web_st),
        ])
        text = (
            f"🔧 <b>Технический раздел</b>\n"
            f"{rich_divider()}\n"
            f"{tech_kv}\n"
            f"{rich_divider()}\n"
            "Ключи доступа, комиссии категорий, системная диагностика и перезапуск."
        )
        kb = InlineKeyboardMarkup(row_width=2)
        kb.add(
            _btn("🔑 API и Куки", "sc:creds", style="primary"),
            _btn("📊 Комиссии", "sc:fees"),
        )
        kb.add(
            _btn("🖥 Диагностика", "sc:tech:diag"),
            _btn("🔄 Перезапуск", "sc:rst:tech", style="danger"),
        )
        kb.add(_btn("◀ Назад", "sc:cfg"))
        return text, kb

    def diag_text_and_kb(self) -> tuple[str, Any]:
        from telebot.types import InlineKeyboardMarkup

        m = _collect_system_metrics(self.cardinal)
        web_st = "🟢 активна" if getattr(self.cardinal, "web", None) else "🔴 не задана"
        diag_kv = rich_kv_table([
            ("📦 Версия:", f"<b>v{_esc(STARVELL_VERSION)}</b>"),
            ("🧠 RAM:", f"<b>{m['ram_mb']} MB</b>"),
            ("⚙️ CPU:", f"<b>{m['cpu_pct']}%</b>"),
            ("⏱ Uptime:", f"<b>{_esc(m['uptime_str'])}</b>"),
            ("🧵 Потоки:", f"<b>{m['threads']}</b>"),
            ("📡 Poll:", f"<b>{m['poll_ms']} ms</b>"),
            ("🌐 Веб-сессия:", web_st),
        ])
        text = f"🖥 <b>Диагностика системы</b>\n{rich_divider()}\n{diag_kv}"
        kb = InlineKeyboardMarkup(row_width=2)
        kb.add(
            _btn("🔄 Обновить", "sc:tech:diag:r"),
            _btn("◀ Назад", "sc:tech"),
        )
        return text, kb

    def creds_text_and_kb(self) -> tuple[str, Any]:
        from telebot.types import InlineKeyboardMarkup

        api_mask = mask_secret(os.environ.get("STARVELL_API_KEY", ""))
        sess_mask = mask_secret(os.environ.get("STARVELL_SESSION", ""))
        sid_mask = mask_secret(os.environ.get("STARVELL_SID", ""))
        web_st = "🟢 активна" if self.cardinal.web else "🔴 не задана"

        creds_kv = rich_kv_table([
            ("API-ключ", f"<code>{_esc(api_mask)}</code>"),
            ("Session", f"<code>{_esc(sess_mask)}</code>"),
            ("SID", f"<code>{_esc(sid_mask)}</code>"),
            ("Веб-сессия", web_st),
        ])
        text = f"🔑 <b>API и Куки Starvell</b>\n{rich_divider()}\n{creds_kv}"
        kb = InlineKeyboardMarkup(row_width=2)
        kb.add(
            _btn("🔑 API-ключ", "sc:set:api", style="primary"),
            _btn("🍪 Куки", "sc:set:cookies", style="primary"),
        )
        kb.add(_btn("◀ Назад", "sc:tech"))
        return text, kb

    def _handle_settings_cb(self, call: Any, data: str, cid: int, mid: int, uid: int) -> bool:
        if data in ("sc:cfg", "sc:settings"):
            text, kb = self.cfg_text_and_kb()
            self._send_section_card(
                cid,
                text,
                kb,
                bg_theme="settings",
                title="Настройки",
                badge_text=f"v{STARVELL_VERSION}",
                rows=self._settings_banner_rows(),
                msg=call.message,
                msg_id=mid,
                call_id=call.id,
            )
            return True

        if data == "sc:auto":
            text, kb = self.auto_text_and_kb()
            self._send_section_card(
                cid,
                text,
                kb,
                bg_theme="settings",
                title="Автоматика",
                badge_text="АВТО",
                rows=self._settings_banner_rows(),
                msg=call.message,
                msg_id=mid,
                call_id=call.id,
            )
            return True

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
                text, kb = self.auto_text_and_kb()
                self._safe_edit(text, cid, mid, reply_markup=kb, call_id=call.id, msg=call.message)
                return True
            if short in ("eo", "ab", "ar", "arest", "adis"):
                store_key = _TOGGLE_KEY_MAP.get(short)
                if store_key:
                    self._toggle(store_key)
                text, kb = self.auto_text_and_kb()
                self._safe_edit(text, cid, mid, reply_markup=kb, call_id=call.id, msg=call.message)
                return True

        if data == "sc:edit:ar":
            self._set_state(cid, "ar_text", uid)
            cur = self.store.get("auto_reply_text") or ""
            self._safe_edit(
                f"✏️ Отправьте новый текст приветствия.\n\nТекущий:\n<code>{_esc(cur)}</code>",
                cid,
                mid,
                reply_markup=self._cancel_kb("auto"),
                call_id=call.id,
                msg=call.message,
            )
            return True

        if data == "sc:upd":
            self.safe_answer_cbq(call.id)
            self._start_update_check(cid, msg=call.message, msg_id=mid)
            return True

        if data == "sc:upd:go":
            with self._update_lock:
                if self._update_inflight:
                    self._safe_answer(call.id, "⏳ Обновление уже выполняется...", show_alert=True)
                    return True
                self._update_inflight = True
            self._safe_answer(call.id, "⬆️ Запускаю обновление...")
            self._safe_edit(
                f"⏳ <b>Устанавливаю обновление Starvell Cardinal...</b>\n{rich_divider()}\nПожалуйста, подождите.",
                cid,
                mid,
                msg=call.message,
            )

            def _run_tg_update() -> None:
                try:
                    from telebot.types import InlineKeyboardMarkup

                    try:
                        res = _updater.apply_update(self.root)
                    except Exception as exc:
                        res = {"ok": False, "error": _redact_secrets(str(exc))}
                    finally:
                        with self._update_lock:
                            self._update_inflight = False

                    if res.get("ok"):
                        rver = str(res.get("remote_version") or "")
                        cnt = int(res.get("updated_files") or 0)
                        chg = str(res.get("changelog") or "").strip()
                        upd_kv = rich_kv_table([
                            ("Версия", f"<b>v{_esc(rver)}</b>"),
                            ("Обновлено файлов", f"<b>{cnt}</b>"),
                        ])
                        msg_lines = [
                            "✅ <b>Обновление установлено!</b>",
                            rich_divider(),
                            upd_kv,
                        ]
                        if chg:
                            msg_lines.append(f"{rich_divider()}\n📝 {_esc(_trim_text(chg, 400, single_line=False))}")
                        msg_lines.append("\nНажмите «🔄 Перезапустить», чтобы применить изменения.")
                        rst_kb = InlineKeyboardMarkup(row_width=1)
                        rst_kb.add(_btn("🔄 Перезапустить", "sc:rst:upd", style="danger"))
                        rst_kb.add(_btn("◀ Назад", "sc:cfg"))
                        try:
                            self._safe_edit("\n".join(msg_lines), cid, mid, reply_markup=rst_kb, msg=call.message)
                        except Exception as exc:
                            log.debug("tg update success edit err: %s", _redact_secrets(str(exc)))
                    else:
                        err = _esc(_redact_secrets(str(res.get("error") or "Неизвестная ошибка при обновлении.")))
                        err_kb = InlineKeyboardMarkup(row_width=1)
                        err_kb.add(_btn("🔄 Проверить снова", "sc:upd"))
                        err_kb.add(_btn("◀ Назад", "sc:cfg"))
                        try:
                            self._safe_edit(
                                f"❌ <b>Не удалось установить обновление</b>\n{rich_divider()}\n{err}",
                                cid,
                                mid,
                                reply_markup=err_kb,
                                msg=call.message,
                            )
                        except Exception as exc:
                            log.debug("tg update error edit err: %s", _redact_secrets(str(exc)))
                except Exception as exc:
                    log.warning("sv-tg-updater worker error: %s", _redact_secrets(str(exc)))
                finally:
                    with self._update_lock:
                        self._update_inflight = False

            threading.Thread(target=_run_tg_update, daemon=True, name="sv-tg-updater").start()
            return True

        if data == "sc:tech":
            text, kb = self.tech_text_and_kb()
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

        if data in ("sc:tech:diag", "sc:tech:diag:r"):
            text, kb = self.diag_text_and_kb()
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

        if data == "sc:creds":
            text, kb = self.creds_text_and_kb()
            self._safe_edit(text, cid, mid, reply_markup=kb, call_id=call.id, msg=call.message)
            return True

        if data == "sc:set:api":
            self._set_state(cid, "set_api", uid)
            self._safe_edit(
                "🔑 Отправьте новый <code>STARVELL_API_KEY</code>.\n"
                "Сообщение с ключом будет удалено сразу после получения.",
                cid,
                mid,
                reply_markup=self._cancel_kb("creds"),
                call_id=call.id,
                msg=call.message,
            )
            return True

        if data == "sc:set:cookies":
            self._set_state(cid, "set_cookies", uid)
            self._safe_edit(
                "🍪 Отправьте куки Starvell (текстом Netscape / <code>Cookie: ...</code> / "
                "<code>session=...</code> и <code>sid=...</code>) или загрузите <code>cookies.txt</code>.\n"
                "Сообщение будет удалено сразу после получения.",
                cid,
                mid,
                reply_markup=self._cancel_kb("creds"),
                call_id=call.id,
                msg=call.message,
            )
            return True

        return False

    def _register_settings_fsm(self, bot: Any, _msg_state: Any) -> None:
        @bot.message_handler(
            content_types=["text"],
            func=lambda m: _msg_state(m) == "set_api" and not (m.text or "").startswith("/"),
        )
        def _on_set_api(msg):
            if not self._is_admin(msg):
                return

            def _run() -> None:
                uid = self._extract_user_id(msg, msg.chat.id)
                raw_key = (msg.text or "").strip()
                self._safe_delete(msg.chat.id, msg.message_id)
                if not raw_key:
                    self._safe_send(
                        msg.chat.id,
                        "❌ API-ключ не может быть пустым.",
                        reply_markup=self._cancel_kb("creds"),
                    )
                    return
                old_api_key = (
                    getattr(getattr(self.cardinal, "api", None), "api_key", None)
                    or os.environ.get("STARVELL_API_KEY")
                    or ""
                )
                try:
                    res = self.cardinal.reload_credentials(api_key=raw_key)
                    try:
                        update_env_file(self.env_path, {"STARVELL_API_KEY": raw_key})
                    except Exception:
                        if old_api_key and old_api_key != raw_key:
                            try:
                                self.cardinal.reload_credentials(api_key=old_api_key)
                            except Exception:
                                pass
                        raise
                    self._clear_state(msg.chat.id, uid)
                    text, kb = self.creds_text_and_kb()
                    uname = (res or {}).get("username") or getattr(self.cardinal, "username", "") or "—"
                    self._safe_send(
                        msg.chat.id,
                        f"✅ API-ключ обновлён (аккаунт: <code>{_esc(uname)}</code>).\n\n" + text,
                        reply_markup=kb,
                    )
                except Exception as exc:
                    log.warning("set_api err: %s", _redact_secrets(str(exc)))
                    self._safe_send(
                        msg.chat.id,
                        f"❌ Ключ не прошёл проверку: {_esc(_redact_secrets(format_user_error(exc)))}",
                        reply_markup=self._cancel_kb("creds"),
                    )

            self._guard_message_handler("set_api", msg, _run, clear_state_on_error=True)

        @bot.message_handler(
            content_types=["text", "document"],
            func=lambda m: _msg_state(m) == "set_cookies"
            and (m.content_type == "document" or not (m.text or "").startswith("/")),
        )
        def _on_set_cookies(msg):
            if not self._is_admin(msg):
                return

            def _run() -> None:
                uid = self._extract_user_id(msg, msg.chat.id)
                raw_text = ""
                if msg.content_type == "document" and getattr(msg, "document", None):
                    try:
                        finfo = bot.get_file(msg.document.file_id)
                        raw_bytes = bot.download_file(finfo.file_path)
                        raw_text = raw_bytes.decode("utf-8", errors="ignore")
                    except Exception as exc:
                        self._safe_delete(msg.chat.id, msg.message_id)
                        log.warning("set_cookies file read err: %s", _redact_secrets(str(exc)))
                        self._safe_send(
                            msg.chat.id,
                            f"❌ Не удалось прочитать файл: {_esc(_redact_secrets(format_user_error(exc)))}",
                            reply_markup=self._cancel_kb("creds"),
                        )
                        return
                else:
                    raw_text = msg.text or ""

                self._safe_delete(msg.chat.id, msg.message_id)
                parsed = parse_netscape_cookies(raw_text)
                if not parsed.get("session") and not parsed.get("sid"):
                    self._safe_send(
                        msg.chat.id,
                        "❌ Не найдены <code>session</code> / <code>sid</code> для starvell.com.",
                        reply_markup=self._cancel_kb("creds"),
                    )
                    return

                old_web = getattr(self.cardinal, "web", None)
                old_session = (getattr(old_web, "session_cookie", None) if old_web is not None else None) or os.environ.get("STARVELL_SESSION") or ""
                old_sid = (getattr(old_web, "sid_cookie", None) if old_web is not None else None) or os.environ.get("STARVELL_SID") or ""
                try:
                    self.cardinal.reload_credentials(
                        session_cookie=parsed.get("session"),
                        sid_cookie=parsed.get("sid"),
                    )
                    updates: dict[str, str] = {}
                    if parsed.get("session"):
                        updates["STARVELL_SESSION"] = parsed["session"]
                    if parsed.get("sid"):
                        updates["STARVELL_SID"] = parsed["sid"]
                    try:
                        update_env_file(self.env_path, updates)
                    except Exception:
                        if old_session or old_sid:
                            try:
                                self.cardinal.reload_credentials(
                                    session_cookie=old_session or None,
                                    sid_cookie=old_sid or None,
                                )
                            except Exception:
                                pass
                        raise
                    self._clear_state(msg.chat.id, uid)
                    text, kb = self.creds_text_and_kb()
                    self._safe_send(
                        msg.chat.id,
                        "✅ Веб-куки проверены и сохранены.\n\n" + text,
                        reply_markup=kb,
                    )
                except Exception as exc:
                    log.warning("set_cookies err: %s", _redact_secrets(str(exc)))
                    self._safe_send(
                        msg.chat.id,
                        f"❌ Куки не прошли проверку: {_esc(_redact_secrets(format_user_error(exc)))}",
                        reply_markup=self._cancel_kb("creds"),
                    )

            self._guard_message_handler("set_cookies", msg, _run, clear_state_on_error=True)
