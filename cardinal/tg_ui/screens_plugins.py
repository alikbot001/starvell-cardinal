"""Менеджер плагинов Telegram UI Starvell Cardinal: список, вкл/выкл, удаление, загрузка и перезапуск."""
from __future__ import annotations

import ast
import errno
import io
import logging
import math
import os
import py_compile
import shutil
import tempfile
from collections import OrderedDict
import threading
from pathlib import Path
from typing import Any

from cardinal.core.errors import format_user_error
from cardinal.tg_ui.kit import (
    _FALLBACK_CACHE_LOCK,
    _PLUGIN_FILENAME_RE,
    _PLUGIN_MAX_BYTES,
    _PLUGINS_PER_PAGE,
    _btn,
    _esc,
    _safe_int,
    _sanitize_pycompile_error,
    _short_cb_key,
    _trim_text,
    rich_divider,
    rich_kv_table,
)

log = logging.getLogger("starvell.tg_ui.plugins")

_PLUGIN_META_CACHE_LOCK = threading.RLock()
_PLUGIN_META_CACHE_MAX = 128
_PLUGIN_META_CACHE: OrderedDict[tuple[str, int, int], dict[str, Any]] = OrderedDict()


class PluginsScreensMixin:
    """Миксин управления плагинами (активные/отключённые, 2-шаговое удаление, загрузка .py, рестарт)."""

    def _safe_plugin_target(self, base_dir: Path, fname: str) -> Path | None:
        """Строгая проверка имени файла и защита от обхода каталогов (path traversal)."""
        if not isinstance(fname, str) or not fname:
            return None
        if Path(fname).name != fname or not fname.endswith(".py") or fname.startswith("."):
            return None
        if "/" in fname or "\\" in fname or "\x00" in fname:
            return None
        allowed_parents = {self.plugins_dir.resolve(), self.disabled_dir.resolve()}
        candidate = base_dir / fname
        try:
            resolved = candidate.resolve()
        except Exception:
            return None
        if resolved.parent not in allowed_parents:
            return None
        return candidate

    def _list_all_plugins(self) -> list[tuple[str, bool]]:
        active = sorted(
            p.name
            for p in self.plugins_dir.glob("*.py")
            if not p.name.startswith("_") and not p.name.startswith(".")
        )
        active_set = set(active)
        disabled = sorted(
            p.name
            for p in self.disabled_dir.glob("*.py")
            if not p.name.startswith("_") and not p.name.startswith(".") and p.name not in active_set
        )
        return [(name, True) for name in active] + [(name, False) for name in disabled]

    def _resolve_plugin_key(self, raw_key: str) -> str | None:
        with (getattr(self, "_cache_lock", None) or _FALLBACK_CACHE_LOCK):
            if not self._plugins_cache:
                items = self._list_all_plugins()
                self._plugins_cache = items
                self._plugin_key_map = {_short_cb_key(name): name for name, _ in items}
            target_name = self._plugin_key_map.get(raw_key)
            if target_name is None and raw_key.isdigit():
                idx = int(raw_key)
                if 0 <= idx < len(self._plugins_cache):
                    target_name = self._plugins_cache[idx][0]
            return target_name

    def _extract_plugin_commands(
        self,
        module: Any | None = None,
        plugin_uuid: str = "",
        ast_commands: Any = None,
    ) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        seen: set[str] = set()

        def _add(cmd_val: Any, desc_val: Any = "") -> None:
            c = str(cmd_val or "").lstrip("/").strip().lower()
            if c and c not in seen:
                seen.add(c)
                out.append((c, str(desc_val or "").strip()))

        plg_cmds_map = getattr(self.cardinal, "plugin_commands", None)
        if isinstance(plg_cmds_map, dict) and plugin_uuid:
            for item in plg_cmds_map.get(str(plugin_uuid), []) or []:
                if isinstance(item, (tuple, list)) and len(item) >= 1:
                    _add(item[0], item[1] if len(item) >= 2 else "")

        raw_cmds = getattr(module, "COMMANDS", None) if module is not None else ast_commands
        if isinstance(raw_cmds, dict):
            for k, v in raw_cmds.items():
                _add(k, v)
        elif isinstance(raw_cmds, (list, tuple)):
            for item in raw_cmds:
                if isinstance(item, (tuple, list)) and len(item) >= 1:
                    _add(item[0], item[1] if len(item) >= 2 else "")
                elif isinstance(item, str):
                    _add(item, "")
        return out

    def _read_plugin_meta(self, fname: str) -> dict[str, Any]:
        """Безопасно читает метаданные плагина из загруженного модуля или через AST без выполнения кода."""
        act_path = self._safe_plugin_target(self.plugins_dir, fname)
        dis_path = self._safe_plugin_target(self.disabled_dir, fname)
        is_active = bool(act_path and act_path.exists())
        target_path = act_path if is_active else (dis_path if (dis_path and dis_path.exists()) else None)

        loaded_mod = None
        host = getattr(self.cardinal, "host", None)
        if host is not None:
            getter = getattr(host, "get_loaded_by_filename", None)
            if callable(getter):
                loaded_mod = getter(fname)
            else:
                for m in getattr(host, "plugins", []) or []:
                    mf = getattr(m, "__file__", "") or ""
                    if mf and Path(mf).name == fname:
                        loaded_mod = m
                        break

        meta: dict[str, Any] = {}
        if loaded_mod is not None:
            for k in ("NAME", "VERSION", "DESCRIPTION", "CREDITS", "UUID", "COMMANDS"):
                val = getattr(loaded_mod, k, None)
                if val is not None:
                    meta[k] = val
        elif target_path is not None:
            cache_key: tuple[str, int, int] | None = None
            try:
                st = target_path.stat()
                cache_key = (str(target_path), st.st_mtime_ns, st.st_size)
            except OSError:
                cache_key = None
            cached_meta: dict[str, Any] | None = None
            if cache_key is not None:
                with _PLUGIN_META_CACHE_LOCK:
                    hit = _PLUGIN_META_CACHE.get(cache_key)
                    if hit is not None:
                        _PLUGIN_META_CACHE.move_to_end(cache_key)
                        cached_meta = dict(hit)
            if cached_meta is not None:
                meta = cached_meta
            else:
                try:
                    src_text = target_path.read_text(encoding="utf-8-sig", errors="ignore")
                    tree = ast.parse(src_text)
                    _meta_keys = ("NAME", "VERSION", "DESCRIPTION", "CREDITS", "UUID", "COMMANDS")
                    for node in tree.body:
                        if isinstance(node, ast.Assign):
                            for t in node.targets:
                                if isinstance(t, ast.Name) and t.id in _meta_keys:
                                    try:
                                        meta[t.id] = ast.literal_eval(node.value)
                                    except Exception:
                                        pass
                        elif isinstance(node, ast.AnnAssign):
                            if (
                                isinstance(node.target, ast.Name)
                                and node.target.id in _meta_keys
                                and node.value is not None
                            ):
                                try:
                                    meta[node.target.id] = ast.literal_eval(node.value)
                                except Exception:
                                    pass
                except Exception:
                    pass
                if cache_key is not None:
                    with _PLUGIN_META_CACHE_LOCK:
                        _PLUGIN_META_CACHE[cache_key] = dict(meta)
                        _PLUGIN_META_CACHE.move_to_end(cache_key)
                        while len(_PLUGIN_META_CACHE) > _PLUGIN_META_CACHE_MAX:
                            _PLUGIN_META_CACHE.popitem(last=False)

        plugin_uuid = str(meta.get("UUID") or "")
        commands = self._extract_plugin_commands(
            module=loaded_mod,
            plugin_uuid=plugin_uuid,
            ast_commands=meta.get("COMMANDS"),
        )
        return {
            "filename": fname,
            "name": str(meta.get("NAME") or Path(fname).stem),
            "version": str(meta.get("VERSION") or "—"),
            "description": str(meta.get("DESCRIPTION") or "Описание не указано."),
            "author": str(meta.get("CREDITS") or "—"),
            "uuid": plugin_uuid,
            "is_active": is_active,
            "exists": target_path is not None,
            "commands": commands,
        }

    @staticmethod
    def _atomic_move_plugin(src: Path, dst: Path) -> None:
        """Атомарно переносит файл плагина, безопасно перезаписывая существующий dst на Windows."""
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
        if dst.exists():
            dst.unlink()
        shutil.move(str(src), str(dst))

    def toggle_plugin_file(self, fname: str) -> tuple[bool, str]:
        """Переключает плагин между plugins/ и plugins_disabled/ со строгой проверкой пути."""
        self.plugins_dir.mkdir(parents=True, exist_ok=True)
        self.disabled_dir.mkdir(parents=True, exist_ok=True)
        act_path = self._safe_plugin_target(self.plugins_dir, fname)
        dis_path = self._safe_plugin_target(self.disabled_dir, fname)
        if act_path is None or dis_path is None:
            raise ValueError("Недопустимое имя файла плагина")
        if act_path.exists():
            self._atomic_move_plugin(act_path, dis_path)
            return False, "отключён"
        if dis_path.exists():
            self._atomic_move_plugin(dis_path, act_path)
            return True, "включён"
        raise FileNotFoundError(fname)

    def delete_plugin_file(self, fname: str) -> bool:
        """Безопасно удаляет .py-файл плагина только из plugins/ или plugins_disabled/."""
        act_path = self._safe_plugin_target(self.plugins_dir, fname)
        dis_path = self._safe_plugin_target(self.disabled_dir, fname)
        if act_path is None or dis_path is None:
            raise ValueError("Недопустимое имя файла плагина")
        allowed_parents = {self.plugins_dir.resolve(), self.disabled_dir.resolve()}
        deleted = False
        for target in (act_path, dis_path):
            if target.exists() and target.resolve().parent in allowed_parents:
                target.unlink()
                deleted = True
        return deleted

    def plugins_text_and_kb(self, page: int = 0) -> tuple[str, Any]:
        from telebot.types import InlineKeyboardMarkup

        items = self._list_all_plugins()
        active_cnt = sum(1 for _, is_act in items if is_act)
        disabled_cnt = len(items) - active_cnt

        total = len(items)
        pages = max(1, math.ceil(total / _PLUGINS_PER_PAGE))
        page = max(0, min(int(page), pages - 1))

        with (getattr(self, "_cache_lock", None) or _FALLBACK_CACHE_LOCK):
            self._plugins_cache = items
            self._plugins_page = page
            self._plugin_key_map = {_short_cb_key(name): name for name, _ in items}

        start = page * _PLUGINS_PER_PAGE
        chunk = items[start : start + _PLUGINS_PER_PAGE]

        page_suffix = f" · стр. {page + 1}/{pages}" if pages > 1 else ""
        header = f"🧩 <b>Плагины ({active_cnt} акт. / {disabled_cnt} откл.)</b>{page_suffix}"
        kv_rows: list[tuple[str, str]] = []
        kb = InlineKeyboardMarkup(row_width=1)

        for fname, is_act in chunk:
            icon = "🟢" if is_act else "🔴"
            meta = self._read_plugin_meta(fname)
            disp_name = _trim_text(meta["name"], 32)
            kv_rows.append((f"<b>{_esc(disp_name)}</b>", icon))
            pkey = _short_cb_key(fname)
            kb.add(_btn(f"{icon} {_trim_text(meta['name'], 28)}", f"sc:pv:{pkey}"))

        body = (
            rich_kv_table(kv_rows)
            if kv_rows
            else "Плагины не установлены. Нажмите «➕ Загрузить плагин» ниже."
        )

        if pages > 1:
            nav_btns = []
            if page > 0:
                nav_btns.append(_btn("◀", f"sc:plugins:p:{page - 1}"))
            nav_btns.append(_btn(f"{page + 1}/{pages}", "sc:noop"))
            if page + 1 < pages:
                nav_btns.append(_btn("▶", f"sc:plugins:p:{page + 1}"))
            kb.row(*nav_btns)

        kb.row(_btn("➕ Загрузить плагин", "sc:padd", style="success"))
        kb.row(_btn("◀ Назад", "sc:main"))
        return f"{header}\n{rich_divider()}\n{body}", kb

    def plugin_card_text_and_kb(self, fname: str, notice: str = "") -> tuple[str, Any]:
        from telebot.types import InlineKeyboardMarkup

        meta = self._read_plugin_meta(fname)
        if not meta["exists"]:
            kb = InlineKeyboardMarkup(row_width=1)
            kb.add(_btn("◀ Назад", "sc:plugins"))
            return "⚠️ Плагин не найден. Возможно, файл уже был удалён.", kb

        pkey = _short_cb_key(fname)
        with (getattr(self, "_cache_lock", None) or _FALLBACK_CACHE_LOCK):
            self._plugin_key_map[pkey] = fname

        status_str = "🟢 Активен" if meta["is_active"] else "🔴 Отключён"
        cmds = meta.get("commands") or []
        cmd_lines = ", ".join(f"<code>/{_esc(c)}</code>" for c, _ in cmds)

        kv_rows: list[tuple[str, str]] = [
            ("Статус", f"<b>{status_str}</b>"),
            ("Версия", f"<code>{_esc(_trim_text(meta['version'], 40))}</code>"),
            ("Автор", _esc(_trim_text(meta["author"], 80))),
        ]
        if cmd_lines:
            kv_rows.append(("Команды", cmd_lines))
        desc_esc = _esc(_trim_text(meta["description"], 400, single_line=False))
        desc_block = (
            f"<blockquote expandable>{desc_esc}</blockquote>"
            if (len(desc_esc) > 160 or "\n" in desc_esc)
            else f"<i>{desc_esc}</i>"
        )
        lines = [
            f"🧩 <b>{_esc(_trim_text(meta['name'], 120))}</b>",
            rich_divider(),
            rich_kv_table(kv_rows),
            rich_divider(),
            desc_block,
        ]
        if notice:
            lines.append(f"\n{notice}")

        kb = InlineKeyboardMarkup(row_width=2)
        toggle_btn = (
            _btn("🔴 Отключить", f"sc:pt:{pkey}", style="danger")
            if meta["is_active"]
            else _btn("🟢 Включить", f"sc:pt:{pkey}", style="success")
        )
        kb.row(
            toggle_btn,
            _btn("🗑 Удалить", f"sc:pd:{pkey}", style="danger"),
        )
        kb.row(_btn("📤 Отправить файл", f"sc:ps:{pkey}", style="primary"))
        if notice:
            kb.row(_btn("🔄 Перезапустить", "sc:rst:pl", style="danger"))
        kb.row(_btn("◀ Назад", "sc:plugins"))
        return "\n".join(lines), kb

    def plugin_delete_confirm_text_and_kb(self, fname: str) -> tuple[str, Any]:
        from telebot.types import InlineKeyboardMarkup

        meta = self._read_plugin_meta(fname)
        if not meta["exists"]:
            kb = InlineKeyboardMarkup(row_width=1)
            kb.add(_btn("◀ Назад", "sc:plugins"))
            return "⚠️ Плагин не найден.", kb

        pkey = _short_cb_key(fname)
        with (getattr(self, "_cache_lock", None) or _FALLBACK_CACHE_LOCK):
            self._plugin_key_map[pkey] = fname

        text = (
            "🗑 <b>Удаление плагина</b>\n\n"
            f"Вы точно хотите удалить плагин «<b>{_esc(_trim_text(meta['name'], 100))}</b>»?\n"
            "Плагин будет удалён безвозвратно."
        )
        kb = InlineKeyboardMarkup(row_width=2)
        kb.row(
            _btn("🗑 Да, удалить", f"sc:pd:ok:{pkey}", style="danger"),
            _btn("❌ Отмена", f"sc:pv:{pkey}"),
        )
        return text, kb

    def restart_confirm_text_and_kb(self, back_cb: str = "sc:main") -> tuple[str, Any]:
        from telebot.types import InlineKeyboardMarkup

        text = (
            f"🔄 <b>Перезапуск Starvell Cardinal</b>\n"
            f"{rich_divider()}\n"
            "Вы уверены, что хотите перезапустить бота?\n"
            "Он вернётся в сеть через несколько секунд."
        )
        kb = InlineKeyboardMarkup(row_width=2)
        kb.add(
            _btn("🔄 Перезапуск", "sc:rst:ok", style="danger"),
            _btn("❌ Отмена", back_cb),
        )
        return text, kb

    def _handle_plugins_cb(self, call: Any, data: str, cid: int, mid: int, uid: int) -> bool:
        if data == "sc:plugins" or data.startswith("sc:plugins:p:"):
            page = 0
            if data.startswith("sc:plugins:p:"):
                try:
                    page = int(data.split(":", 3)[3])
                except ValueError:
                    page = 0
            text, kb = self.plugins_text_and_kb(page=page)
            with (getattr(self, "_cache_lock", None) or _FALLBACK_CACHE_LOCK):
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

        if data.startswith("sc:pv:"):
            raw_key = data.split(":", 2)[2]
            target_name = self._resolve_plugin_key(raw_key)
            if not target_name:
                self._safe_answer(call.id, "⚠️ Плагин не найден")
                text, kb = self.plugins_text_and_kb(page=self._plugins_page)
                self._safe_edit(text, cid, mid, reply_markup=kb, msg=call.message)
                return True
            text, kb = self.plugin_card_text_and_kb(target_name)
            self._safe_edit(text, cid, mid, reply_markup=kb, call_id=call.id, msg=call.message)
            return True

        if data.startswith("sc:ps:"):
            raw_key = data.split(":", 2)[2]
            target_name = self._resolve_plugin_key(raw_key)
            if not target_name:
                self._safe_answer(call.id, "⚠️ Плагин не найден")
                text, kb = self.plugins_text_and_kb(page=self._plugins_page)
                self._safe_edit(text, cid, mid, reply_markup=kb, msg=call.message)
                return True

            act_path = self._safe_plugin_target(self.plugins_dir, target_name)
            dis_path = self._safe_plugin_target(self.disabled_dir, target_name)
            if act_path is None and dis_path is None:
                self._safe_answer(call.id, "⛔ Недопустимый путь плагина", show_alert=True)
                return True

            allowed_parents = {self.plugins_dir.resolve(), self.disabled_dir.resolve()}
            file_path: Path | None = None
            for cand in (act_path, dis_path):
                if cand is None:
                    continue
                try:
                    resolved = cand.resolve()
                except OSError:
                    continue
                if (
                    resolved.parent in allowed_parents
                    and resolved.is_file()
                    and resolved.suffix == ".py"
                ):
                    file_path = resolved
                    break

            if file_path is None:
                self._safe_answer(call.id, "⚠️ Файл плагина не найден")
                text, kb = self.plugins_text_and_kb(page=self._plugins_page)
                self._safe_edit(text, cid, mid, reply_markup=kb, msg=call.message)
                return True

            if self._is_headless():
                return True

            send_lock = getattr(self, "_plugin_send_lock", None)
            if send_lock is None:
                send_lock = threading.Lock()
                self._plugin_send_lock = send_lock
            inflight = getattr(self, "_plugin_send_inflight", None)
            if inflight is None:
                inflight = set()
                self._plugin_send_inflight = inflight

            inflight_key = (int(cid), target_name)
            with send_lock:
                if inflight_key in inflight:
                    self._safe_answer(call.id, "⏳ Файл уже отправляется...")
                    return True
                inflight.add(inflight_key)

            self._safe_answer(call.id, "📤 Отправляю файл...")
            meta = self._read_plugin_meta(target_name)
            caption = (
                f"🧩 <b>{_esc(_trim_text(meta['name'], 100))}</b> "
                f"(<code>{_esc(meta['version'])}</code>)\n"
                f"📄 <code>{_esc(target_name)}</code>"
            )

            def _send_worker() -> None:
                try:
                    raw_bytes = file_path.read_bytes()
                    doc_buf = io.BytesIO(raw_bytes)
                    doc_buf.name = target_name
                    try:
                        self.bot.send_document(
                            cid,
                            doc_buf,
                            visible_file_name=target_name,
                            caption=caption,
                            parse_mode="HTML",
                        )
                    except TypeError:
                        doc_buf.seek(0)
                        self.bot.send_document(
                            cid,
                            doc_buf,
                            caption=caption,
                            parse_mode="HTML",
                        )
                except Exception as exc:
                    log.warning("send_plugin_file(%s) err: %s", target_name, exc)
                    try:
                        self._safe_send(
                            cid,
                            f"❌ Не удалось отправить файл плагина <code>{_esc(target_name)}</code>: "
                            f"{_esc(format_user_error(exc))}",
                        )
                    except Exception:
                        pass
                finally:
                    with send_lock:
                        inflight.discard(inflight_key)

            threading.Thread(target=_send_worker, daemon=True, name="sv-plg-send").start()
            return True

        if data.startswith("sc:pt:"):
            raw_key = data.split(":", 2)[2]
            target_name = self._resolve_plugin_key(raw_key)
            if not target_name:
                self._safe_answer(call.id, "⚠️ Плагин не найден")
                text, kb = self.plugins_text_and_kb(page=self._plugins_page)
                self._safe_edit(text, cid, mid, reply_markup=kb, msg=call.message)
                return True
            try:
                is_now_active, state_word = self.toggle_plugin_file(target_name)
            except ValueError:
                self._safe_answer(call.id, "⛔ Недопустимый путь плагина", show_alert=True)
                return True
            except FileNotFoundError:
                self._safe_answer(call.id, "⚠️ Файл плагина не найден")
                text, kb = self.plugins_text_and_kb(page=self._plugins_page)
                self._safe_edit(text, cid, mid, reply_markup=kb, msg=call.message)
                return True
            except PermissionError:
                self._safe_answer(
                    call.id,
                    "🔒 Файл плагина занят другой программой или нет прав доступа. Закройте его и повторите попытку.",
                    show_alert=True,
                )
                return True
            except OSError as exc:
                log.warning("toggle_plugin_file(%s) OSError: %s", target_name, exc)
                self._safe_answer(
                    call.id,
                    "❌ Не удалось переместить файл плагина. Проверьте права доступа к папке.",
                    show_alert=True,
                )
                return True
            notice = (
                f"✅ Плагин <b>{_esc(state_word)}</b>. "
                "Изменения вступят в силу после перезапуска Starvell Cardinal."
            )
            self._safe_answer(call.id, "🟢 Включён" if is_now_active else "🔴 Отключён")
            text, kb = self.plugin_card_text_and_kb(target_name, notice=notice)
            self._safe_edit(text, cid, mid, reply_markup=kb, msg=call.message)
            return True

        if data.startswith("sc:pd:ok:"):
            raw_key = data.split(":", 3)[3]
            target_name = self._resolve_plugin_key(raw_key)
            if not target_name:
                self._safe_answer(call.id, "⚠️ Плагин не найден")
                text, kb = self.plugins_text_and_kb(page=self._plugins_page)
                self._safe_edit(text, cid, mid, reply_markup=kb, msg=call.message)
                return True
            meta = self._read_plugin_meta(target_name)
            try:
                deleted = self.delete_plugin_file(target_name)
            except ValueError:
                self._safe_answer(call.id, "⛔ Недопустимый путь плагина", show_alert=True)
                return True
            except PermissionError:
                self._safe_answer(
                    call.id,
                    "🔒 Не удалось удалить плагин: файл занят другой программой или нет прав доступа.",
                    show_alert=True,
                )
                return True
            except OSError as exc:
                log.warning("delete_plugin_file(%s) OSError: %s", target_name, exc)
                self._safe_answer(
                    call.id,
                    "❌ Ошибка файловой системы при удалении плагина.",
                    show_alert=True,
                )
                return True
            from telebot.types import InlineKeyboardMarkup

            kb = InlineKeyboardMarkup(row_width=1)
            if deleted:
                self._safe_answer(call.id, "🗑 Плагин удалён")
                kb.add(_btn("🔄 Перезапустить", "sc:rst:pl", style="danger"))
                kb.add(_btn("◀ Назад", "sc:plugins"))
                msg_text = (
                    f"✅ Плагин «<b>{_esc(_trim_text(meta['name'], 100))}</b>» удалён.\n\n"
                    "⚠️ Изменения вступят в силу после перезапуска Starvell Cardinal."
                )
            else:
                self._safe_answer(call.id, "⚠️ Файл уже удалён")
                kb.add(_btn("◀ Назад", "sc:plugins"))
                msg_text = "⚠️ Файл плагина не найден."
            self._safe_edit(msg_text, cid, mid, reply_markup=kb, msg=call.message)
            return True

        if data.startswith("sc:pd:"):
            raw_key = data.split(":", 2)[2]
            target_name = self._resolve_plugin_key(raw_key)
            if not target_name:
                self._safe_answer(call.id, "⚠️ Плагин не найден")
                text, kb = self.plugins_text_and_kb(page=self._plugins_page)
                self._safe_edit(text, cid, mid, reply_markup=kb, msg=call.message)
                return True
            text, kb = self.plugin_delete_confirm_text_and_kb(target_name)
            self._safe_edit(text, cid, mid, reply_markup=kb, call_id=call.id, msg=call.message)
            return True

        if data == "sc:padd":
            self._set_state(cid, "plg_upload", uid)
            self._safe_edit(
                "📎 Отправьте файл плагина в этот чат.",
                cid,
                mid,
                reply_markup=self._cancel_kb("plugins"),
                call_id=call.id,
                msg=call.message,
            )
            return True

        if data == "sc:rst:ok":
            lock = getattr(self, "_restart_lock", None)
            if lock is None:
                lock = threading.Lock()
                self._restart_lock = lock
            with lock:
                if getattr(self, "_restart_inflight", False):
                    self._safe_answer(call.id, "⏳ Перезапуск уже выполняется...")
                    return True
                self._restart_inflight = True
            self._safe_answer(call.id, "🔄 Перезапускаю...")
            self._safe_edit(
                f"🔄 <b>Перезапускаю бота...</b>\n{rich_divider()}\n"
                "Через 5–10 секунд он снова выйдет на связь.",
                cid,
                mid,
                msg=call.message,
            )
            threading.Timer(1.0, self._perform_restart).start()
            return True

        if data == "sc:rst" or data.startswith("sc:rst:"):
            target = data.split(":", 2)[2] if data.startswith("sc:rst:") else "main"
            back_map = {
                "pl": "sc:plugins",
                "plugins": "sc:plugins",
                "upd": "sc:upd",
                "update": "sc:upd",
                "tech": "sc:tech",
                "cfg": "sc:cfg",
                "settings": "sc:cfg",
                "main": "sc:main",
            }
            back_cb = back_map.get(target, "sc:main")
            text, kb = self.restart_confirm_text_and_kb(back_cb=back_cb)
            self._send_section_card(
                cid,
                text,
                kb,
                bg_theme="settings",
                title="Перезапуск",
                badge_text="ПЕРЕЗАПУСК",
                msg=call.message,
                msg_id=mid,
                call_id=call.id,
                overflow_mode="text_fallback",
            )
            return True

        return False

    def _register_plugins_fsm(self, bot: Any, _msg_state: Any) -> None:
        @bot.message_handler(
            content_types=["document"],
            func=lambda m: _msg_state(m) == "plg_upload",
        )
        def _on_plugin_doc(msg):
            if not self._is_admin(msg):
                return

            def _run() -> None:
                uid = self._extract_user_id(msg, msg.chat.id)
                doc = msg.document
                raw_fname = str(getattr(doc, "file_name", "") or "")
                fname = Path(raw_fname).name
                if (
                    raw_fname != fname
                    or fname.startswith(".")
                    or not _PLUGIN_FILENAME_RE.fullmatch(fname)
                    or self._safe_plugin_target(self.plugins_dir, fname) is None
                ):
                    self._safe_reply(
                        msg,
                        "❌ Недопустимое имя файла плагина. Используйте латинские буквы и цифры.",
                        reply_markup=self._cancel_kb("plugins"),
                    )
                    return
                file_size = _safe_int(getattr(doc, "file_size", 0), 0)
                if file_size > _PLUGIN_MAX_BYTES:
                    self._safe_reply(
                        msg,
                        "❌ Файл слишком большой (максимум 2 МБ).",
                        reply_markup=self._cancel_kb("plugins"),
                    )
                    return
                tmp_path: Path | None = None
                tmp_pyc: Path | None = None
                try:
                    finfo = bot.get_file(doc.file_id)
                    raw = bot.download_file(finfo.file_path)
                    if len(raw) > _PLUGIN_MAX_BYTES:
                        self._safe_reply(
                            msg,
                            "❌ Файл слишком большой (максимум 2 МБ).",
                            reply_markup=self._cancel_kb("plugins"),
                        )
                        return
                    self.plugins_dir.mkdir(parents=True, exist_ok=True)
                    dst = self.plugins_dir / fname
                    with tempfile.NamedTemporaryFile(
                        mode="wb", prefix=".plg_tmp_", suffix=".py", dir=self.plugins_dir, delete=False
                    ) as tf:
                        tf.write(raw)
                        tmp_path = Path(tf.name)
                    tmp_pyc = Path(str(tmp_path) + "c")
                    py_compile.compile(str(tmp_path), cfile=str(tmp_pyc), doraise=True)
                    os.replace(tmp_path, dst)
                    tmp_path = None
                    try:
                        (self.disabled_dir / fname).unlink(missing_ok=True)
                    except OSError as dup_exc:
                        log.warning("не удалось удалить дубликат %s из plugins_disabled: %s", fname, dup_exc)
                    self._clear_state(msg.chat.id, uid)
                    from telebot.types import InlineKeyboardMarkup

                    rst_kb = InlineKeyboardMarkup(row_width=1)
                    rst_kb.add(_btn("🔄 Перезапустить", "sc:rst:pl", style="danger"))
                    rst_kb.add(_btn("◀ К плагинам", "sc:plg"))
                    saved_meta = self._read_plugin_meta(fname)
                    self._safe_reply(
                        msg,
                        f"✅ Плагин «<b>{_esc(_trim_text(saved_meta['name'], 100))}</b>» сохранён и проверен.\n"
                        "Изменения вступят в силу после перезапуска Starvell Cardinal.",
                        reply_markup=rst_kb,
                    )
                except py_compile.PyCompileError as exc:
                    safe_err = _sanitize_pycompile_error(exc, fname)
                    log.warning("plugin syntax error (%s): %s", fname, safe_err)
                    self._safe_reply(
                        msg,
                        "❌ Файл плагина повреждён или содержит ошибку. Проверьте файл и попробуйте снова.",
                        reply_markup=self._cancel_kb("plugins"),
                    )
                except PermissionError:
                    self._safe_reply(
                        msg,
                        "❌ Не удалось сохранить плагин: файл занят другой программой или нет прав на запись.",
                        reply_markup=self._cancel_kb("plugins"),
                    )
                except Exception as exc:
                    log.warning("plugin upload err: %s", exc)
                    self._safe_reply(
                        msg,
                        f"❌ Ошибка проверки плагина: {_esc(format_user_error(exc))}",
                        reply_markup=self._cancel_kb("plugins"),
                    )
                finally:
                    if tmp_path is not None:
                        try:
                            tmp_path.unlink(missing_ok=True)
                        except OSError:
                            pass
                    if tmp_pyc is not None:
                        try:
                            tmp_pyc.unlink(missing_ok=True)
                        except OSError:
                            pass

            self._guard_message_handler("plg_upload", msg, _run, clear_state_on_error=True)
