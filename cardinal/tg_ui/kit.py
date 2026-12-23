"""UI Kit для Starvell Cardinal: OLED-карточки Pillow, кнопки Bot API 9.4+ style, переходы photo↔text."""
from __future__ import annotations

import datetime as _dt
import hashlib
import html as _html
import io
import json
import logging
import math
import os
import re
import struct
import threading
import time
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Sequence

from cardinal.core.env import redact_secrets as _env_redact_secrets
from cardinal.core.errors import format_user_error
from cardinal.core.paths import APP_VERSION as STARVELL_VERSION, ASSETS_DIR as _ASSETS_DIR

log = logging.getLogger("starvell.ui_kit")

__all__ = [
    "VALID_STYLES",
    "ProgressAnimator",
    "_get_tg_rich_session",
    "draw_chart_icon",
    "draw_star_icon",
    "draw_status_dot",
    "draw_warning_icon",
    "edit_progress_status",
    "edit_rich_card",
    "format_user_error",
    "is_photo_message",
    "make_button",
    "period_cutoffs",
    "render_dashboard_card",
    "render_profile_banner",
    "render_stats_banner",
    "render_section_banner",
    "rich_data_table",
    "rich_divider",
    "rich_kv_table",
    "rich_to_plain_html",
    "safe_edit_text",
    "send_or_edit_card",
    "send_rich_card",
    "strip_markup_styles",
    "truncate_tg_html",
]

VALID_STYLES: frozenset[str] = frozenset({"primary", "success", "danger"})


# Реэкспорт движка баннеров и палитры (100% обратная совместимость с плагинами и тестами)
from cardinal.tg_ui.kit_banners import (  # noqa: E402, F401
    _BADGE_TONE_COLORS,
    _BANNER_HEIGHT,
    _BANNER_WIDTH,
    _BG_IMAGE_CACHE,
    _BG_IMAGE_CACHE_MAX,
    _BG_MATTE,
    _BLADE_BASE_CACHE,
    _BLADE_BASE_CACHE_MAX,
    _BLADE_MASK_CACHE,
    _BLADE_MASK_CACHE_MAX,
    _BLADE_ZONE_X1,
    _BTN_SUBCLASS_CACHE,
    _CACHE_LOCK,
    _CARD_BG,
    _CARD_RADIUS,
    _CARD_WIDTH,
    _COLOR_AMBER,
    _COLOR_BLUE,
    _COLOR_GREEN,
    _COLOR_RED,
    _DIVIDER,
    _EMOJI_MAP,
    _FONT_BOLD_CANDIDATES,
    _FONT_CMAP_CACHE,
    _FONT_OBJ_CACHE,
    _FONT_PATH_CACHE,
    _FONT_REG_CANDIDATES,
    _GLYPH_FALLBACKS,
    _HTML_TAG_RE,
    _INNER_PAD_X,
    _INNER_PAD_Y,
    _MULTI_SPACE_RE,
    _NUM_EXTRACT_RE,
    _OUTER_PAD,
    _PROFILE_BANNER_CACHE,
    _PROFILE_BANNER_CACHE_MAX,
    _ROW_ALT_BG,
    _SECTION_BANNER_CACHE,
    _SECTION_BANNER_CACHE_MAX,
    _TEXT_BODY,
    _TEXT_MUTED,
    _TEXT_PRIMARY,
    _TG_CAPTION_LIMIT,
    _THEME_META,
    _THEME_SAFE_RE,
    _WIN_FONTS_DIR,
    _blend_hex,
    _collect_hud_rows,
    _create_fallback_emerald_canvas,
    _draw_centered_text,
    _draw_hud_rows_overlay,
    _draw_hud_rows_text,
    _draw_status_pill_overlay,
    _extract_first_number,
    _find_font_path,
    _get_active_font_codepoints,
    _get_blade_geometry,
    _get_font,
    _hex_to_rgb,
    _is_hex_color,
    _is_legacy_bitmap_font,
    _lift_banner_color,
    _load_split_blade_base,
    _load_theme_background,
    _normalize_hud_row,
    _read_ttf_cmap,
    _render_frosted_dashboard_card,
    _resolve_badge_tone_color,
    _sanitize_card_text,
    _sanitize_for_font,
    _text_metrics,
    _text_width,
    _truncate_px,
    _wrap_text_px,
    draw_chart_icon,
    draw_star_icon,
    draw_status_dot,
    draw_warning_icon,
    render_dashboard_card,
    render_profile_banner,
    render_stats_banner,
    render_section_banner,
)

_BTN_SUBCLASS_CACHE: dict[type, type] = {}

# ============================================================================
# Bot API 9.4+ InlineKeyboardButton с поддержкой style / icon / copy_text
# ============================================================================

def _get_styled_button_class(base_cls: type) -> type:
    with _CACHE_LOCK:
        cached = _BTN_SUBCLASS_CACHE.get(base_cls)
        if cached is not None:
            return cached

    class _StyledInlineKeyboardButton(base_cls):  # type: ignore[misc,valid-type]
        def __init__(
            self,
            text: str,
            *,
            callback_data: str | None = None,
            url: str | None = None,
            style: str | None = None,
            icon_custom_emoji_id: str | None = None,
            copy_text: str | dict[str, Any] | None = None,
        ) -> None:
            kwargs: dict[str, Any] = {}
            if callback_data is not None:
                kwargs["callback_data"] = callback_data
            if url is not None:
                kwargs["url"] = url
            try:
                super().__init__(text, **kwargs)
            except TypeError:
                # Поддержка строгих тестовых стабов вроде StrictButton(text, callback_data=None)
                if callback_data is not None:
                    super().__init__(text, callback_data=callback_data)
                else:
                    super().__init__(text)
                if url is not None and not hasattr(self, "url"):
                    self.url = url

            self._ui_text: str = str(text)
            self._ui_callback_data: str | None = callback_data
            self._ui_url: str | None = url
            self._ui_style: str | None = style if style in VALID_STYLES else None
            self._ui_icon_custom_emoji_id: str | None = (
                str(icon_custom_emoji_id) if icon_custom_emoji_id else None
            )
            if isinstance(copy_text, str):
                self._ui_copy_text: dict[str, Any] | None = {"text": copy_text}
            elif isinstance(copy_text, dict):
                self._ui_copy_text = dict(copy_text)
            else:
                self._ui_copy_text = None

            if not isinstance(getattr(self, "text", None), str):
                self.text = self._ui_text
            if callback_data is not None and not isinstance(getattr(self, "callback_data", None), str):
                self.callback_data = self._ui_callback_data
            if url is not None and not isinstance(getattr(self, "url", None), str):
                self.url = self._ui_url
            self.style = self._ui_style
            self.icon_custom_emoji_id = self._ui_icon_custom_emoji_id
            self.copy_text = self._ui_copy_text

        def to_dict(self) -> dict[str, Any]:
            data: dict[str, Any] | None = None
            parent_to_dict = getattr(super(), "to_dict", None)
            if callable(parent_to_dict):
                try:
                    res = parent_to_dict()
                    if isinstance(res, dict):
                        data = dict(res)
                except Exception:
                    data = None
            if data is None:
                data = {"text": self._ui_text}
                if self._ui_callback_data is not None:
                    data["callback_data"] = self._ui_callback_data
                if self._ui_url is not None:
                    data["url"] = self._ui_url

            if self._ui_style in VALID_STYLES:
                data["style"] = self._ui_style
            if self._ui_icon_custom_emoji_id:
                data["icon_custom_emoji_id"] = self._ui_icon_custom_emoji_id
            if self._ui_copy_text is not None:
                data["copy_text"] = dict(self._ui_copy_text)
            return data

    _StyledInlineKeyboardButton.__name__ = f"Styled{base_cls.__name__}"
    with _CACHE_LOCK:
        _BTN_SUBCLASS_CACHE[base_cls] = _StyledInlineKeyboardButton
    return _StyledInlineKeyboardButton


def make_button(
    text: str,
    *,
    callback_data: str | None = None,
    url: str | None = None,
    style: str | None = None,
    icon_custom_emoji_id: str | None = None,
    copy_text: str | dict[str, Any] | None = None,
) -> Any:
    """Создаёт InlineKeyboardButton с проверкой 64B callback_data и Bot API 9.4+ полями."""
    if not str(text if text is not None else "").strip():
        raise ValueError("button text cannot be empty")
    if callback_data is not None:
        cb_str = str(callback_data)
        if len(cb_str.encode("utf-8")) > 64:
            raise ValueError(f"callback_data exceeds 64 UTF-8 bytes ({len(cb_str.encode('utf-8'))}B): {cb_str!r}")
        callback_data = cb_str

    if copy_text is not None and (callback_data is not None or url is not None):
        log.warning(
            "make_button: copy_text is mutually exclusive with callback_data/url in Telegram Bot API (text=%r)",
            text,
        )

    import telebot.types as tb_types

    btn_cls = _get_styled_button_class(tb_types.InlineKeyboardButton)
    return btn_cls(
        str(text),
        callback_data=callback_data,
        url=url,
        style=style if style in VALID_STYLES else None,
        icon_custom_emoji_id=icon_custom_emoji_id,
        copy_text=copy_text,
    )


def strip_markup_styles(markup: Any, *, strip_copy_text: bool = False) -> Any:
    """Клонирует InlineKeyboardMarkup без style/icon_custom_emoji_id (и опционально copy_text) для fallback старых API."""
    if markup is None:
        return None
    rows = getattr(markup, "keyboard", None)
    if not isinstance(rows, (list, tuple)) or not rows:
        return markup

    import telebot.types as tb_types

    row_width = getattr(markup, "row_width", 3)
    cloned = tb_types.InlineKeyboardMarkup(row_width=row_width)
    for row in rows:
        new_row = []
        for btn in row:
            raw_text = getattr(btn, "_ui_text", None)
            if not isinstance(raw_text, str):
                raw_text = getattr(btn, "text", "")
            text = raw_text if isinstance(raw_text, str) else ""
            raw_cb = getattr(btn, "_ui_callback_data", None)
            if not isinstance(raw_cb, str):
                raw_cb = getattr(btn, "callback_data", None)
            cb = raw_cb if isinstance(raw_cb, str) else None
            raw_url = getattr(btn, "_ui_url", None)
            if not isinstance(raw_url, str):
                raw_url = getattr(btn, "url", None)
            url = raw_url if isinstance(raw_url, str) else None
            raw_copy = getattr(btn, "_ui_copy_text", None)
            if not isinstance(raw_copy, (str, dict)):
                raw_copy = getattr(btn, "copy_text", None)
            copy_text = None if strip_copy_text else (raw_copy if isinstance(raw_copy, (str, dict)) else None)
            if copy_text is not None:
                new_btn = make_button(text, callback_data=cb, url=url, style=None, copy_text=copy_text)
            else:
                kwargs: dict[str, Any] = {}
                if cb is not None:
                    kwargs["callback_data"] = cb
                if url is not None:
                    kwargs["url"] = url
                try:
                    new_btn = tb_types.InlineKeyboardButton(text, **kwargs)
                except TypeError:
                    new_btn = tb_types.InlineKeyboardButton(text, callback_data=cb)
            new_row.append(new_btn)
        if new_row:
            cloned.row(*new_row)
    return cloned


def period_cutoffs() -> tuple[int, int]:
    """Возвращает (today_ts, week_ts): локальная полночь сегодня и now - 7 дней."""
    now_dt = _dt.datetime.now()
    midnight = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    today_ts = int(midnight.timestamp())
    week_ts = int(time.time()) - 7 * 86400
    return today_ts, week_ts



# ============================================================================
# Безопасные переходы photo ↔ text и fallback при ошибках Telegram API
# ============================================================================

def is_photo_message(msg: Any) -> bool:
    """Возвращает True, если Telegram-сообщение является фото-карточкой."""
    if msg is None:
        return False
    if getattr(msg, "photo", None):
        return True
    return getattr(msg, "content_type", None) == "photo"


def _is_style_rejection(err_low: str) -> bool:
    return (
        "button_style" in err_low
        or "icon_custom_emoji_id" in err_low
        or ("style" in err_low and ("button" in err_low or "keyboard" in err_low or "reply_markup" in err_low))
        or ("inline keyboard" in err_low and "bad request" in err_low)
    )


def _answer_cb(bot: Any, call_id: str | None, text: str | None = None, show_alert: bool = False) -> None:
    if not call_id:
        return
    fn = getattr(bot, "answer_callback_query", None)
    if not callable(fn):
        return
    try:
        fn(call_id, text[:190] if text else None, show_alert=show_alert)
    except Exception:
        pass


_MSG_MEDIA_KIND_MAX = 2000
_MSG_MEDIA_KIND_LOCK = threading.Lock()
_MSG_MEDIA_KIND: dict[tuple[int, int], str] = {}

_HTML_TOKEN_RE = re.compile(
    r"</([a-zA-Z][a-zA-Z0-9-]*)[^>]*>"
    r"|<([a-zA-Z][a-zA-Z0-9-]*)(?:[^<>\"']|\"[^\"]*\"|'[^']*')*(/?)>"
    r"|(&(?:#[0-9]+|#[xX][0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9]*);)"
    r"|([^<&]+)"
    r"|(.)",
    re.DOTALL,
)
_HTML_VOID_TAGS: frozenset[str] = frozenset({"br", "hr", "img", "input", "meta", "link", "wbr"})


def _remember_msg_kind(chat_id: Any, message_id: Any, kind: str) -> None:
    if (
        not isinstance(chat_id, int)
        or isinstance(chat_id, bool)
        or not isinstance(message_id, int)
        or isinstance(message_id, bool)
    ):
        return
    key = (chat_id, message_id)
    with _MSG_MEDIA_KIND_LOCK:
        if key in _MSG_MEDIA_KIND:
            del _MSG_MEDIA_KIND[key]
        elif len(_MSG_MEDIA_KIND) >= _MSG_MEDIA_KIND_MAX:
            oldest = next(iter(_MSG_MEDIA_KIND))
            del _MSG_MEDIA_KIND[oldest]
        _MSG_MEDIA_KIND[key] = kind


def _get_msg_kind(chat_id: Any, message_id: Any) -> str | None:
    if (
        not isinstance(chat_id, int)
        or isinstance(chat_id, bool)
        or not isinstance(message_id, int)
        or isinstance(message_id, bool)
    ):
        return None
    with _MSG_MEDIA_KIND_LOCK:
        return _MSG_MEDIA_KIND.get((chat_id, message_id))


def _forget_msg_kind(chat_id: Any, message_id: Any) -> None:
    if (
        not isinstance(chat_id, int)
        or isinstance(chat_id, bool)
        or not isinstance(message_id, int)
        or isinstance(message_id, bool)
    ):
        return
    with _MSG_MEDIA_KIND_LOCK:
        _MSG_MEDIA_KIND.pop((chat_id, message_id), None)


def _delete_msg(bot: Any, chat_id: int, message_id: int | None) -> None:
    if message_id is None:
        return
    _forget_msg_kind(chat_id, message_id)
    fn = getattr(bot, "delete_message", None)
    if not callable(fn):
        return
    try:
        fn(chat_id, message_id)
    except Exception:
        pass


def _utf16_len(s: str) -> int:
    """Возвращает длину строки в UTF-16 code units (как считает лимиты Telegram Bot API)."""
    if not s:
        return 0
    return len(s.encode("utf-16-le")) // 2


def _visible_html_len(text_html: str) -> int:
    """Возвращает длину видимого текста в UTF-16 code units после удаления HTML-тегов и сущностей."""
    if not text_html:
        return 0
    return _utf16_len(_html.unescape(_HTML_TAG_RE.sub("", text_html)))


def truncate_tg_html(html_text: str, max_len: int = 1024) -> str:
    """Безопасно обрезает Telegram HTML до max_len в видимых UTF-16 code units,
    не разрывая теги, HTML-сущности и суррогатные пары, закрывая открытые теги в LIFO
    и не оставляя пустых тегов-обёрток вроде <b>…</b>."""
    if not html_text or max_len <= 0:
        return ""
    if _visible_html_len(html_text) <= max_len:
        return html_text

    out: list[str] = []
    # Храним (tag_name, index_in_out_where_open_tag_was_appended)
    open_tags: list[tuple[str, int]] = []
    vis_u16 = 0
    truncated = False
    ellipsis = "…"
    ellipsis_u16 = _utf16_len(ellipsis)  # 1

    for m in _HTML_TOKEN_RE.finditer(html_text):
        close_tag, open_tag, self_close, entity, text_run, single_ch = m.groups()
        tok = m.group(0)

        if close_tag is not None:
            tag_low = close_tag.lower()
            idx = -1
            for i in range(len(open_tags) - 1, -1, -1):
                if open_tags[i][0] == tag_low:
                    idx = i
                    break
            if idx == -1:
                continue
            to_close = open_tags[idx:]
            closing_str = "".join(f"</{t}>" for t, _ in reversed(to_close))
            out.append(closing_str)
            del open_tags[idx:]
        elif open_tag is not None:
            tag_low = open_tag.lower()
            is_void = bool(self_close) or tag_low in _HTML_VOID_TAGS
            if not is_void:
                open_tags.append((tag_low, len(out)))
            out.append(tok)
        elif entity is not None:
            ent_u16 = _utf16_len(_html.unescape(entity))
            if vis_u16 + ent_u16 + ellipsis_u16 <= max_len:
                out.append(entity)
                vis_u16 += ent_u16
            else:
                truncated = True
                break
        else:
            chunk = text_run if text_run is not None else (single_ch or "")
            avail_u16 = max_len - vis_u16 - ellipsis_u16
            if avail_u16 <= 0:
                truncated = True
                break
            chunk_u16 = _utf16_len(chunk)
            if chunk_u16 <= avail_u16:
                out.append(chunk)
                vis_u16 += chunk_u16
            else:
                # Аккуратно режем по границе символов с учётом UTF-16 code units (emoji = 2)
                acc_u16 = 0
                cut_chars = 0
                for ch in chunk:
                    ch_u16 = _utf16_len(ch)
                    if acc_u16 + ch_u16 > avail_u16:
                        break
                    acc_u16 += ch_u16
                    cut_chars += 1
                if cut_chars > 0:
                    out.append(chunk[:cut_chars])
                    vis_u16 += acc_u16
                truncated = True
                break

    if truncated:
        # Убираем висячие пустые открывающие теги, добавленные прямо перед обрезкой (чтобы не вышло <b>…</b>)
        while open_tags and len(out) == open_tags[-1][1] + 1:
            out.pop()
            open_tags.pop()
        if vis_u16 + ellipsis_u16 <= max_len:
            out.append(ellipsis)
    if open_tags:
        out.append("".join(f"</{t}>" for t, _ in reversed(open_tags)))
    return "".join(out)


def _call_send_message(
    bot: Any,
    chat_id: int,
    text_html: str,
    reply_markup: Any,
    *,
    silent: bool = False,
) -> Any:
    if silent:
        try:
            return bot.send_message(
                chat_id,
                text_html,
                reply_markup=reply_markup,
                parse_mode="HTML",
                disable_notification=True,
            )
        except TypeError:
            pass
    return bot.send_message(
        chat_id,
        text_html,
        reply_markup=reply_markup,
        parse_mode="HTML",
    )


def _send_text_with_style_fallback(
    bot: Any,
    chat_id: int,
    text_html: str,
    reply_markup: Any,
    *,
    silent: bool = False,
) -> Any:
    try:
        return _call_send_message(bot, chat_id, text_html, reply_markup, silent=silent)
    except Exception as exc:
        if reply_markup is not None and _is_style_rejection(str(exc).lower()):
            return _call_send_message(
                bot,
                chat_id,
                text_html,
                strip_markup_styles(reply_markup),
                silent=silent,
            )
        raise


def _call_send_photo(
    send_photo_fn: Any,
    chat_id: int,
    photo: io.BytesIO | str,
    caption_html: str,
    reply_markup: Any,
    *,
    silent: bool = False,
) -> Any:
    if silent:
        try:
            return send_photo_fn(
                chat_id,
                photo,
                caption=caption_html,
                reply_markup=reply_markup,
                parse_mode="HTML",
                disable_notification=True,
            )
        except TypeError:
            if hasattr(photo, "seek"):
                photo.seek(0)
    return send_photo_fn(
        chat_id,
        photo,
        caption=caption_html,
        reply_markup=reply_markup,
        parse_mode="HTML",
    )


def _try_edit_caption_in_place(
    bot: Any,
    chat_id: int,
    target_mid: int,
    text_html: str,
    reply_markup: Any,
    call_id: str | None,
) -> tuple[bool, Any]:
    """Пробует отредактировать подпись фото-сообщения на месте (без delete/send и вибрации)."""
    if _visible_html_len(text_html) > _TG_CAPTION_LIMIT:
        return False, None
    safe_caption = text_html
    edit_caption_fn = getattr(bot, "edit_message_caption", None)
    if not callable(edit_caption_fn):
        return False, None

    try:
        res = edit_caption_fn(
            caption=safe_caption,
            chat_id=chat_id,
            message_id=target_mid,
            parse_mode="HTML",
            reply_markup=reply_markup,
        )
        _remember_msg_kind(chat_id, target_mid, "photo")
        _answer_cb(bot, call_id)
        return True, res
    except Exception as cap_exc:
        cap_err = str(cap_exc).lower()
        if "message is not modified" in cap_err:
            _remember_msg_kind(chat_id, target_mid, "photo")
            _answer_cb(bot, call_id, "Актуально")
            return True, None
        if reply_markup is not None and _is_style_rejection(cap_err):
            try:
                res = edit_caption_fn(
                    caption=safe_caption,
                    chat_id=chat_id,
                    message_id=target_mid,
                    parse_mode="HTML",
                    reply_markup=strip_markup_styles(reply_markup, strip_copy_text="copy_text" in cap_err),
                )
                _remember_msg_kind(chat_id, target_mid, "photo")
                _answer_cb(bot, call_id)
                return True, res
            except Exception as cap_exc2:
                if "message is not modified" in str(cap_exc2).lower():
                    _remember_msg_kind(chat_id, target_mid, "photo")
                    _answer_cb(bot, call_id, "Актуально")
                    return True, None
                log.debug("edit_message_caption style-stripped retry failed: %s", cap_exc2)
                return False, None
        log.debug("edit_message_caption fallback to send_message: %s", cap_exc)
        return False, None


def safe_edit_text(
    bot: Any,
    chat_id: int,
    text_html: str,
    reply_markup: Any = None,
    *,
    msg: Any = None,
    msg_id: int | None = None,
    call_id: str | None = None,
) -> Any:
    """Редактирует сообщение на месте (edit_message_text / edit_message_caption) без delete/resend."""
    if msg is not None:
        _remember_msg_kind(
            chat_id,
            getattr(msg, "message_id", None),
            "photo" if is_photo_message(msg) else "text",
        )
    target_mid = msg_id if msg_id is not None else getattr(msg, "message_id", None)

    if target_mid is None:
        sent = _send_text_with_style_fallback(bot, chat_id, text_html, reply_markup, silent=False)
        _remember_msg_kind(chat_id, getattr(sent, "message_id", None), "text")
        _answer_cb(bot, call_id)
        return sent

    is_known_photo = is_photo_message(msg) or (
        msg is None and _get_msg_kind(chat_id, target_mid) == "photo"
    )
    if is_known_photo:
        handled, res = _try_edit_caption_in_place(
            bot, chat_id, target_mid, text_html, reply_markup, call_id
        )
        if handled:
            return res
        sent = None
        try:
            sent = _send_text_with_style_fallback(bot, chat_id, text_html, reply_markup, silent=True)
            _remember_msg_kind(chat_id, getattr(sent, "message_id", None), "text")
        except Exception as send_exc:
            log.debug("photo->text fallback send_message failed: %s", send_exc)
        if sent is not None:
            _delete_msg(bot, chat_id, target_mid)
        _answer_cb(bot, call_id)
        return sent

    try:
        res = bot.edit_message_text(
            text_html,
            chat_id,
            target_mid,
            reply_markup=reply_markup,
            parse_mode="HTML",
        )
        _remember_msg_kind(chat_id, target_mid, "text")
        _answer_cb(bot, call_id)
        return res
    except Exception as exc:
        err_low = str(exc).lower()
        if "message is not modified" in err_low:
            _remember_msg_kind(chat_id, target_mid, "text")
            _answer_cb(bot, call_id, "Актуально")
            return None
        is_no_text = (
            "there is no text in the message to edit" in err_low
            or "no text in the message" in err_low
        )
        if is_no_text:
            _remember_msg_kind(chat_id, target_mid, "photo")
            handled, res = _try_edit_caption_in_place(
                bot, chat_id, target_mid, text_html, reply_markup, call_id
            )
            if handled:
                return res
        if (
            is_no_text
            or "message to edit not found" in err_low
            or "message can't be edited" in err_low
        ):
            sent = None
            try:
                sent = _send_text_with_style_fallback(
                    bot, chat_id, text_html, reply_markup, silent=True
                )
                _remember_msg_kind(chat_id, getattr(sent, "message_id", None), "text")
            except Exception as send_exc:
                log.debug("fallback send_message failed: %s", send_exc)
            if is_no_text and sent is not None:
                _delete_msg(bot, chat_id, target_mid)
            _answer_cb(bot, call_id)
            return sent
        if reply_markup is not None and _is_style_rejection(err_low):
            try:
                res = bot.edit_message_text(
                    text_html,
                    chat_id,
                    target_mid,
                    reply_markup=strip_markup_styles(reply_markup, strip_copy_text="copy_text" in err_low),
                    parse_mode="HTML",
                )
                _remember_msg_kind(chat_id, target_mid, "text")
                _answer_cb(bot, call_id)
                return res
            except Exception as exc2:
                if "message is not modified" in str(exc2).lower():
                    _remember_msg_kind(chat_id, target_mid, "text")
                    _answer_cb(bot, call_id, "Актуально")
                    return None
                raise
        raise


def send_or_edit_card(
    bot: Any,
    chat_id: int,
    png_bytes: bytes | None,
    caption_html: str,
    reply_markup: Any = None,
    *,
    msg: Any = None,
    msg_id: int | None = None,
    call_id: str | None = None,
    fallback_html: str | None = None,
    overflow_mode: str = "truncate",
) -> Any:
    """Отправляет или обновляет PNG-карточку на месте через edit_message_media без вибрации."""
    if msg is not None:
        _remember_msg_kind(
            chat_id,
            getattr(msg, "message_id", None),
            "photo" if is_photo_message(msg) else "text",
        )
    send_photo_fn = getattr(bot, "send_photo", None)
    if png_bytes is None or not callable(send_photo_fn):
        return safe_edit_text(
            bot,
            chat_id,
            fallback_html or caption_html,
            reply_markup=reply_markup,
            msg=msg,
            msg_id=msg_id,
            call_id=call_id,
        )

    if overflow_mode == "text_fallback" and _visible_html_len(caption_html) > _TG_CAPTION_LIMIT:
        full_html = fallback_html or caption_html
        if _visible_html_len(full_html) > 4096:
            full_html = truncate_tg_html(full_html, 4096)
        return safe_edit_text(
            bot,
            chat_id,
            full_html,
            reply_markup=reply_markup,
            msg=msg,
            msg_id=msg_id,
            call_id=call_id,
        )

    target_mid = msg_id if msg_id is not None else getattr(msg, "message_id", None)
    safe_caption = caption_html
    if _visible_html_len(safe_caption) > _TG_CAPTION_LIMIT:
        safe_caption = truncate_tg_html(safe_caption, _TG_CAPTION_LIMIT)

    def _photo_bio() -> io.BytesIO:
        bio = io.BytesIO(png_bytes)
        bio.name = "dashboard.png" if png_bytes.startswith(b"\x89PNG\r\n\x1a\n") else "dashboard.jpg"
        return bio

    fid_key = _tg_file_id_key(bot, png_bytes)
    cached_fid = _tg_file_id_get(fid_key)

    def _photo_media() -> io.BytesIO | str:
        return cached_fid if cached_fid else _photo_bio()

    # photo -> photo (или когда msg не передан и сообщение не известно как text): редактируем медиа на месте
    known_kind = _get_msg_kind(chat_id, target_mid) if (msg is None and target_mid is not None) else None
    edit_media_fn = getattr(bot, "edit_message_media", None)
    can_try_edit_media = (
        target_mid is not None
        and callable(edit_media_fn)
        and (
            (msg is not None and is_photo_message(msg))
            or (msg is None and known_kind != "text")
        )
    )
    if can_try_edit_media:
        import telebot.types as tb_types

        media_cls = getattr(tb_types, "InputMediaPhoto", None)
        if media_cls is not None:
            try:
                media = media_cls(media=_photo_media(), caption=safe_caption, parse_mode="HTML")
                res = edit_media_fn(
                    media=media,
                    chat_id=chat_id,
                    message_id=target_mid,
                    reply_markup=reply_markup,
                )
                if fid_key is not None:
                    _tg_file_id_set(fid_key, _extract_tg_file_id(res))
                _remember_msg_kind(chat_id, target_mid, "photo")
                _answer_cb(bot, call_id)
                return res
            except Exception as exc:
                err_low = str(exc).lower()
                if "message is not modified" in err_low:
                    _remember_msg_kind(chat_id, target_mid, "photo")
                    _answer_cb(bot, call_id, "Актуально")
                    return None
                if cached_fid and _is_stale_file_id_error(err_low):
                    _tg_file_id_evict(fid_key)
                    cached_fid = None
                    try:
                        media = media_cls(media=_photo_bio(), caption=safe_caption, parse_mode="HTML")
                        res = edit_media_fn(
                            media=media,
                            chat_id=chat_id,
                            message_id=target_mid,
                            reply_markup=reply_markup,
                        )
                        if fid_key is not None:
                            _tg_file_id_set(fid_key, _extract_tg_file_id(res))
                        _remember_msg_kind(chat_id, target_mid, "photo")
                        _answer_cb(bot, call_id)
                        return res
                    except Exception as exc_stale:
                        err_low = str(exc_stale).lower()
                        if "message is not modified" in err_low:
                            _remember_msg_kind(chat_id, target_mid, "photo")
                            _answer_cb(bot, call_id, "Актуально")
                            return None
                        exc = exc_stale
                if reply_markup is not None and _is_style_rejection(err_low):
                    try:
                        media = media_cls(media=_photo_media(), caption=safe_caption, parse_mode="HTML")
                        res = edit_media_fn(
                            media=media,
                            chat_id=chat_id,
                            message_id=target_mid,
                            reply_markup=strip_markup_styles(reply_markup, strip_copy_text="copy_text" in err_low),
                        )
                        if fid_key is not None:
                            _tg_file_id_set(fid_key, _extract_tg_file_id(res))
                        _remember_msg_kind(chat_id, target_mid, "photo")
                        _answer_cb(bot, call_id)
                        return res
                    except Exception as exc2:
                        if "message is not modified" in str(exc2).lower():
                            _remember_msg_kind(chat_id, target_mid, "photo")
                            _answer_cb(bot, call_id, "Актуально")
                            return None
                        log.debug("edit_message_media style-stripped retry failed: %s", exc2)
                else:
                    log.debug("edit_message_media fallback to send_photo: %s", exc)

    # text -> photo (fallback с silent=True) или новая отправка /menu (silent=False)
    is_replace = target_mid is not None
    try:
        sent = _call_send_photo(
            send_photo_fn,
            chat_id,
            _photo_media(),
            safe_caption,
            reply_markup,
            silent=is_replace,
        )
    except Exception as exc:
        err_low = str(exc).lower()
        if cached_fid and _is_stale_file_id_error(err_low):
            _tg_file_id_evict(fid_key)
            cached_fid = None
            try:
                sent = _call_send_photo(
                    send_photo_fn,
                    chat_id,
                    _photo_bio(),
                    safe_caption,
                    reply_markup,
                    silent=is_replace,
                )
            except Exception as exc_stale:
                exc = exc_stale
                err_low = str(exc).lower()
            else:
                if fid_key is not None:
                    _tg_file_id_set(fid_key, _extract_tg_file_id(sent))
                _remember_msg_kind(chat_id, getattr(sent, "message_id", None), "photo")
                if target_mid is not None and sent is not None:
                    _delete_msg(bot, chat_id, target_mid)
                _answer_cb(bot, call_id)
                return sent
        if reply_markup is not None and _is_style_rejection(err_low):
            stripped_markup = strip_markup_styles(reply_markup)
            try:
                sent = _call_send_photo(
                    send_photo_fn,
                    chat_id,
                    _photo_media(),
                    safe_caption,
                    stripped_markup,
                    silent=is_replace,
                )
            except Exception as exc2:
                log.debug("send_photo style-stripped retry failed, falling back to safe_edit_text: %s", exc2)
                return safe_edit_text(
                    bot,
                    chat_id,
                    fallback_html or caption_html,
                    reply_markup=stripped_markup,
                    msg=msg,
                    msg_id=msg_id,
                    call_id=call_id,
                )
        else:
            log.debug("send_photo failed, falling back to safe_edit_text: %s", exc)
            return safe_edit_text(
                bot,
                chat_id,
                fallback_html or caption_html,
                reply_markup=reply_markup,
                msg=msg,
                msg_id=msg_id,
                call_id=call_id,
            )

    if fid_key is not None:
        _tg_file_id_set(fid_key, _extract_tg_file_id(sent))
    _remember_msg_kind(chat_id, getattr(sent, "message_id", None), "photo")
    if target_mid is not None and sent is not None:
        _delete_msg(bot, chat_id, target_mid)
    _answer_cb(bot, call_id)
    return sent




# Реэкспорт движка Telegram Bot API 10.2+ Rich Messages (100% обратная совместимость)
from cardinal.tg_ui.kit_rich import (  # noqa: E402, F401
    _RICH_BR_NL_DEDUP_RE,
    _RICH_BR_TAG_RE,
    _RICH_CELL_RE,
    _RICH_HR_TAG_RE,
    _RICH_IMG_TAG_RE,
    _RICH_LEFTOVER_TAG_RE,
    _RICH_MULTI_NL_RE,
    _RICH_NL_AFTER_BLOCK_RE,
    _RICH_NL_BEFORE_BLOCK_RE,
    _RICH_PRE_BLOCK_RE,
    _RICH_TABLE_RE,
    _RICH_TR_RE,
    _RICH_VALID_ALIGNS,
    _TG_FILE_ID_CACHE,
    _TG_FILE_ID_CACHE_LOCK,
    _TG_FILE_ID_CACHE_MAX,
    _TG_RICH_SESSION,
    _TG_RICH_SESSION_LOCK,
    _TG_RICH_TIMEOUT_SEC,
    _build_rich_message_payload,
    _convert_rich_table_to_plain,
    _extract_tg_file_id,
    _fallback_send_plain,
    _get_real_bot_token,
    _get_tg_rich_session,
    _is_stale_file_id_error,
    _normalize_rich_html_newlines,
    _parse_tg_message_result,
    _post_tg_rich_method,
    _serialize_reply_markup_dict,
    _tg_file_id_evict,
    _tg_file_id_get,
    _tg_file_id_key,
    _tg_file_id_set,
    edit_rich_card,
    rich_data_table,
    rich_divider,
    rich_kv_table,
    rich_to_plain_html,
    send_rich_card,
)

# ============================================================================
# Живой прогресс-индикатор для длительных операций (rate-limit-safe)
# ============================================================================

_PROGRESS_SPINNER_FRAMES: tuple[str, ...] = ("⏳", "✨", "⚡", "🔄")
_RETRY_AFTER_RE = re.compile(r"retry[\s_]*after[\s:=]*(\d+(?:\.\d+)?)", re.IGNORECASE)


def _render_progress_html(
    title: str,
    status_text: str,
    *,
    spinner: str = "⏳",
    step: int | None = None,
    total: int | None = None,
) -> str:
    safe_title = _html.escape(str(title or ""))
    safe_status = _html.escape(str(status_text or ""))
    if step is not None and total is not None and total > 0:
        clamped = max(0, min(int(step), int(total)))
        pct = int(round((clamped / float(total)) * 100.0))
        filled = int(round((clamped / float(total)) * 10.0))
        filled = max(0, min(10, filled))
        bar = "▓" * filled + "░" * (10 - filled)
        return (
            f"{spinner} <b>{safe_title}</b>\n"
            f"<code>{bar}</code> <b>{pct}%</b>\n"
            f"<i>{safe_status}</i>"
        )
    return f"{spinner} <b>{safe_title}</b>\n<i>{safe_status}</i>"


class ProgressAnimator:
    """Потокобезопасный rate-limit-safe аниматор прогресса поверх существующего сообщения."""

    SPINNER_FRAMES: tuple[str, ...] = _PROGRESS_SPINNER_FRAMES

    def __init__(
        self,
        bot: Any,
        chat_id: int,
        msg_id: int | None,
        title: str,
        *,
        msg: Any = None,
        reply_markup: Any = None,
        min_interval_sec: float = 0.85,
    ) -> None:
        self.bot = bot
        self.chat_id = chat_id
        self.msg_id = msg_id if msg_id is not None else getattr(msg, "message_id", None)
        self.msg = msg
        self.title = str(title or "")
        self.reply_markup = reply_markup
        self.min_interval_sec = max(0.0, float(min_interval_sec))
        self._lock = threading.Lock()
        self._in_flight: bool = False
        self._last_edit_ts: float = 0.0
        self._retry_after_until: float = 0.0
        self._last_html: str = ""
        self._last_state: tuple[str, int | None, int | None] | None = None
        self._frame_idx: int = 0

    def update(
        self,
        status_text: str,
        *,
        step: int | None = None,
        total: int | None = None,
        detail: str = "",
        force: bool = False,
    ) -> bool:
        if self.bot is None or (self.msg_id is None and self.msg is None):
            return False
        combined_status = str(status_text or "")
        if detail:
            combined_status = f"{combined_status} — {detail}" if combined_status else str(detail)

        with self._lock:
            if self._in_flight:
                return False
            now = time.monotonic()
            if self._retry_after_until > 0.0 and now < self._retry_after_until:
                return False
            if (
                not force
                and self._last_edit_ts > 0.0
                and (now - self._last_edit_ts) < self.min_interval_sec
            ):
                return False

            state = (combined_status, step, total)
            if state == self._last_state:
                spinner_idx = (self._frame_idx - 1) % len(self.SPINNER_FRAMES) if self._frame_idx > 0 else 0
            else:
                spinner_idx = self._frame_idx % len(self.SPINNER_FRAMES)
            spinner = self.SPINNER_FRAMES[spinner_idx]
            html_text = _render_progress_html(
                self.title,
                combined_status,
                spinner=spinner,
                step=step,
                total=total,
            )
            if html_text == self._last_html:
                return False

            cur_msg = self.msg
            cur_msg_id = self.msg_id
            self._in_flight = True

        res: Any = None
        retry_sec: float | None = None
        ok = False
        try:
            res = safe_edit_text(
                self.bot,
                self.chat_id,
                html_text,
                reply_markup=self.reply_markup,
                msg=cur_msg,
                msg_id=cur_msg_id,
            )
            ok = True
        except Exception as exc:
            log.debug("ProgressAnimator.update suppressed error: %s", exc)
            m_ra = _RETRY_AFTER_RE.search(str(exc))
            if m_ra:
                try:
                    retry_sec = max(0.5, min(60.0, float(m_ra.group(1))))
                except ValueError:
                    retry_sec = None
        finally:
            done_ts = time.monotonic()
            with self._lock:
                self._in_flight = False
                if ok:
                    self._last_edit_ts = done_ts
                    self._last_html = html_text
                    if state != self._last_state:
                        self._frame_idx += 1
                        self._last_state = state
                    if res is not None:
                        new_mid = getattr(res, "message_id", None)
                        if new_mid is not None:
                            self.msg = res
                            self.msg_id = new_mid
                elif retry_sec is not None:
                    self._retry_after_until = max(self._retry_after_until, done_ts + retry_sec)
                    self._last_edit_ts = max(self._last_edit_ts, done_ts + retry_sec)
        return ok


def edit_progress_status(
    bot: Any,
    chat_id: int,
    msg_id: int | None,
    title: str,
    status_text: str,
    *,
    msg: Any = None,
    step: int | None = None,
    total: int | None = None,
    reply_markup: Any = None,
) -> bool:
    """Однократное обновление статуса прогресса поверх существующего сообщения (photo или text)."""
    if bot is None or (msg_id is None and msg is None):
        return False
    html_text = _render_progress_html(
        title,
        status_text,
        spinner=_PROGRESS_SPINNER_FRAMES[0],
        step=step,
        total=total,
    )
    try:
        safe_edit_text(
            bot,
            chat_id,
            html_text,
            reply_markup=reply_markup,
            msg=msg,
            msg_id=msg_id,
        )
        return True
    except Exception as exc:
        log.debug("edit_progress_status suppressed error: %s", exc)
        return False


# ============================================================================
# Общие константы и чистые хелперы Telegram UI (реэкспортируются controller.py)
# ============================================================================

import hashlib as _hashlib

_OFFERS_PER_PAGE = 6
_CHATS_PER_PAGE = 6
_PLUGINS_PER_PAGE = 6
_RULES_PER_PAGE = 6
_BL_PER_PAGE = 6
_PLUGIN_MAX_BYTES = 2 * 1024 * 1024
_PLUGIN_FILENAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}\.py$")
_BUMP_INTERVAL_PRESETS: tuple[int, ...] = (60, 120, 240, 360)
_FSM_TTL_SEC = 600.0
_SECRET_INLINE_RE = re.compile(
    r"""(?i)(session|sid|api[_-]?key|token|authorization|cookie)\s*[:=]\s*[^\s;,"']+"""
)
_BOT_URL_TOKEN_RE = re.compile(r"/bot\d+:[A-Za-z0-9_-]{8,}")
_UUID_LIKE_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_TOGGLE_KEY_MAP: dict[str, str] = {
    "eo": "eternal_online",
    "ab": "auto_bump",
    "ar": "auto_reply",
    "arest": "auto_restore",
    "adis": "auto_disable",
    "arev": "auto_review_reply",
    "aresp": "auto_responder",
    "nm": "notify_messages",
    "nmo": "notify_outgoing_messages",
    "no": "notify_orders",
    "nr": "notify_reviews",
    "ne": "notify_errors",
}

_FALLBACK_CACHE_LOCK = threading.RLock()


def _esc(val: Any) -> str:
    return _html.escape(str(val if val is not None else ""), quote=True)


def _fmt_price_rub(offer_or_val: Any) -> str:
    """Форматирует цену в рублях без обнуления субрублёвых цен (0.15 ₽, 24.8 ₽, 1210 ₽)."""
    val = 0.0
    if isinstance(offer_or_val, dict):
        raw_price = offer_or_val.get("price")
        try:
            val = float(raw_price) if raw_price is not None and raw_price != "" else 0.0
        except (TypeError, ValueError):
            val = 0.0
        if not math.isfinite(val) or val <= 0.0:
            raw_base = offer_or_val.get("basePrice")
            if raw_base is not None and raw_base != "":
                try:
                    base_num = float(raw_base)
                    if math.isfinite(base_num) and base_num > 0.0:
                        val = base_num / 100.0
                except (TypeError, ValueError):
                    pass
    else:
        try:
            val = float(offer_or_val) if offer_or_val is not None and offer_or_val != "" else 0.0
        except (TypeError, ValueError):
            val = 0.0

    if not math.isfinite(val) or val <= 0.0:
        return "0 ₽"
    if 0.0 < val < 1.0:
        formatted = f"{val:.4f}".rstrip("0").rstrip(".")
        if not formatted or formatted == "0":
            formatted = f"{val:.6f}".rstrip("0").rstrip(".")
        return f"{formatted} ₽"
    if abs(val - round(val)) < 1e-6:
        return f"{int(round(val))} ₽"
    return f"{val:.2f}".rstrip("0").rstrip(".") + " ₽"


def _trim_text(val: Any, limit: int, *, single_line: bool = True) -> str:
    """Обрезает текст по границе слова с аккуратным многоточием без разрыва слов."""
    raw = str(val if val is not None else "")
    s = " ".join(raw.split()) if single_line else raw.strip()
    if limit <= 0 or len(s) <= limit:
        return s
    if limit == 1:
        return "…"
    cut = s[: limit - 1]
    sep = max(cut.rfind(" "), cut.rfind("\n"))
    if sep >= max(1, int((limit - 1) * 0.5)):
        cut = cut[:sep]
    cut = cut.rstrip(" ,;:-—–./\n")
    return f"{cut}…" if cut else f"{s[: limit - 1]}…"


def _btn(text: str, callback_data: str, style: str | None = None) -> Any:
    """Создаёт InlineKeyboardButton с проверкой 64 байт и безопасной поддержкой Bot API 9.4+ style."""
    return make_button(text, callback_data=callback_data, style=style)


def _url_btn(text: str, url: str) -> Any:
    return make_button(text, url=url)


def _truncate_html(text: str, limit: int = 4096) -> str:
    """Делегирует обрезку HTML в единый UTF-16-совместимый движок truncate_tg_html."""
    return truncate_tg_html(text, max_len=limit)


def _short_cb_key(raw: str) -> str:
    return _hashlib.sha1(str(raw).encode("utf-8")).hexdigest()[:10]


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        if val is None or val == "":
            return default
        return int(float(val))
    except (TypeError, ValueError):
        return default


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        if val is None or val == "":
            return default
        res = float(val)
        return res if math.isfinite(res) else default
    except (TypeError, ValueError):
        return default


def _redact_secrets(text: str) -> str:
    return _env_redact_secrets(text)


def _sanitize_pycompile_error(exc: Exception, display_name: str) -> str:
    """Извлекает безопасное описание синтаксической ошибки без внутренних путей ФС."""
    inner = getattr(exc, "exc_value", None)
    if isinstance(inner, SyntaxError):
        msg = inner.msg or "Синтаксическая ошибка"
        lineno = getattr(inner, "lineno", None)
        if lineno:
            return f"{display_name}, строка {lineno}: {msg}"
        return f"{display_name}: {msg}"
    raw = str(exc)
    raw = re.sub(r'File "[^"]+"', f'File "{display_name}"', raw)
    raw = re.sub(r"""/[^\s:"']+\.py""", display_name, raw)
    return _trim_text(_redact_secrets(raw), 240)


class _TTLStateStore(dict):
    """Потокобезопасное FSM-хранилище с TTL и изоляцией по (chat_id, user_id),
    обратно совместимое с dict-интерфейсом по chat_id."""

    def __init__(self, default_ttl: float = _FSM_TTL_SEC) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._default_ttl = float(default_ttl)
        self._entries: dict[tuple[int, int] | int, tuple[str, float]] = {}

    def _prune_locked(self, now: float) -> None:
        expired = [k for k, (_, exp) in self._entries.items() if exp <= now]
        for k in expired:
            self._entries.pop(k, None)

    def set_state(self, chat_id: int, user_id: int | None, state: str, ttl: float | None = None) -> None:
        exp = time.monotonic() + (self._default_ttl if ttl is None else float(ttl))
        uid = chat_id if user_id is None else user_id
        with self._lock:
            self._prune_locked(time.monotonic())
            self._entries[(chat_id, uid)] = (str(state), exp)
            self._entries.pop(chat_id, None)

    def get_state(self, chat_id: int, user_id: int | None = None) -> str | None:
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            if user_id is not None:
                item = self._entries.get((chat_id, user_id))
                if item is not None:
                    return item[0]
                legacy = self._entries.get(chat_id)
                return legacy[0] if legacy is not None else None
            item = self._entries.get((chat_id, chat_id))
            if item is not None:
                return item[0]
            legacy = self._entries.get(chat_id)
            if legacy is not None:
                return legacy[0]
            for k, v in self._entries.items():
                if isinstance(k, tuple) and k[0] == chat_id:
                    return v[0]
            return None

    def clear_state(self, chat_id: int, user_id: int | None = None) -> bool:
        removed = False
        with self._lock:
            if user_id is not None:
                if self._entries.pop((chat_id, user_id), None) is not None:
                    removed = True
                if self._entries.pop(chat_id, None) is not None:
                    removed = True
            else:
                if self._entries.pop(chat_id, None) is not None:
                    removed = True
                to_del = [k for k in self._entries if isinstance(k, tuple) and k[0] == chat_id]
                for k in to_del:
                    self._entries.pop(k, None)
                    removed = True
        return removed

    def __setitem__(self, key: Any, value: Any) -> None:
        exp = time.monotonic() + self._default_ttl
        with self._lock:
            if isinstance(key, tuple) and len(key) == 2:
                self._entries[(int(key[0]), int(key[1]))] = (str(value), exp)
            else:
                cid = int(key)
                self._entries[(cid, cid)] = (str(value), exp)

    def get(self, key: Any, default: Any = None) -> Any:
        if isinstance(key, tuple) and len(key) == 2:
            res = self.get_state(int(key[0]), int(key[1]))
        else:
            res = self.get_state(int(key), None)
        return default if res is None else res

    def __getitem__(self, key: Any) -> str:
        val = self.get(key, None)
        if val is None:
            raise KeyError(key)
        return val

    def __contains__(self, key: object) -> bool:
        try:
            return self.get(key, None) is not None
        except Exception:
            return False

    def pop(self, key: Any, default: Any = None) -> Any:
        prev = self.get(key, None)
        if isinstance(key, tuple) and len(key) == 2:
            self.clear_state(int(key[0]), int(key[1]))
        else:
            self.clear_state(int(key), None)
        return default if prev is None else prev

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
