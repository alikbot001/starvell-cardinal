"""Высокоуровневый рендеринг баннеров и OLED-дашбордов Starvell Cardinal."""
from __future__ import annotations

import hashlib
import io
import logging
import math
import os
from collections import OrderedDict
import re
from typing import Any, Sequence

from cardinal.tg_ui.kit_fonts import (  # noqa: F401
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
)

log = logging.getLogger("starvell.ui_kit")

_DASHBOARD_CARD_CACHE_MAX = 24
_DASHBOARD_CARD_CACHE: OrderedDict[tuple[Any, ...], bytes] = OrderedDict()


def _render_frosted_dashboard_card(
    *,
    bg_theme: str,
    clean_title: str,
    clean_subtitle: str,
    clean_badge: str,
    badge_color: str,
    clean_alert_title: str,
    alert_lines: list[str],
    alert_color: str,
    clean_table_title: str,
    clean_table_headers: list[str],
    table_rows: Sequence[tuple[Any, ...]],
    clean_kv_title: str,
    kv_rows: Sequence[tuple[Any, ...]],
    clean_footer: str,
) -> bytes | None:
    """Рендерит нативный Retina 1280x720 Split Blade («Скошенная шторка») Luxury Dashboard-баннер."""
    del clean_table_title, clean_table_headers, clean_kv_title, clean_footer  # Zero clutter on Split Blade
    from PIL import Image, ImageDraw

    width = _BANNER_WIDTH
    height = _BANNER_HEIGHT

    f_title_xl = _get_font(44, bold=True)
    if _is_legacy_bitmap_font(f_title_xl):
        return None

    canvas, meta = _load_split_blade_base(bg_theme, width, height, fallback_emerald=False)
    if canvas is None:
        return None

    accent_hex = str(meta.get("accent", "#E2C275"))
    gold_rgb = (226, 194, 117)
    blade_top_x = int(meta.get("blade_top_x", 568))
    zone_x0 = blade_top_x + 32
    zone_x1 = _BLADE_ZONE_X1
    zone_w = zone_x1 - zone_x0

    resolved_kicker = (clean_subtitle or _sanitize_card_text(meta.get("subtitle", ""))).upper()

    f_title_lg = _get_font(38, bold=True)
    f_title_md = _get_font(32, bold=True)
    f_kicker = _get_font(17, bold=True)
    f_badge = _get_font(19, bold=True)
    f_alert_t = _get_font(20, bold=True)
    f_alert_b = _get_font(16, bold=False)

    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)

    # Автоподбор шрифта заголовка в пределах zone_w
    f_title = f_title_xl
    if _text_width(od, clean_title, f_title) > zone_w:
        f_title = f_title_lg
    if _text_width(od, clean_title, f_title) > zone_w:
        f_title = f_title_md
    title_fit = _truncate_px(od, clean_title, f_title, zone_w)
    _, title_t, _, title_h = _text_metrics(od, title_fit, f_title)

    # Сбор реальных HUD-строк (до 4, без фабрикации)
    hud_rows = _collect_hud_rows(table_rows, kv_rows, max_rows=4)
    alert_text_single = " ".join(ln.strip() for ln in alert_lines if ln.strip())
    has_alert = bool(clean_alert_title or alert_text_single)

    # Расчёт вертикального ритма
    cur_y = 64
    kicker_y = cur_y
    if resolved_kicker:
        cur_y += 30

    title_y = int(round(cur_y - title_t))
    cur_y += max(44, title_h) + 18

    badge_info: tuple[tuple[int, int, int, int], str, str] | None = None
    if clean_badge:
        badge_info = _draw_status_pill_overlay(
            od,
            zone_x0,
            cur_y,
            clean_badge,
            f_badge,
            badge_color,
            zone_w,
            pill_h=42,
        )
        cur_y += 42 + 24
    else:
        cur_y += 8

    # Тонкий золотой hairline разделитель под шапкой
    divider_y = cur_y
    od.line([zone_x0, divider_y, zone_x1, divider_y], fill=(218, 190, 134, 65), width=1)
    od.line([zone_x0, divider_y, zone_x0 + 84, divider_y], fill=(gold_rgb[0], gold_rgb[1], gold_rgb[2], 225), width=2)
    cur_y = divider_y + 20

    # Опциональная компактная плашка предупреждения (ТОЛЬКО если alert_title или alert_body заданы)
    alert_box: list[int] | None = None
    if has_alert:
        alert_h = 56
        alert_box = [zone_x0, cur_y, zone_x1, cur_y + alert_h]
        ar, ag, ab = _hex_to_rgb(_lift_banner_color(alert_color))
        od.rounded_rectangle(
            alert_box,
            radius=14,
            fill=(10, 22, 18, 210),
            outline=(ar, ag, ab, 175),
            width=1,
        )
        od.rounded_rectangle(
            [alert_box[0] + 1, alert_box[1] + 1, alert_box[2] - 1, alert_box[3] - 1],
            radius=13,
            fill=(ar, ag, ab, 34),
        )
        od.rounded_rectangle(
            [alert_box[0] + 6, alert_box[1] + 10, alert_box[0] + 11, alert_box[3] - 10],
            radius=3,
            fill=(ar, ag, ab, 240),
        )
        cur_y += alert_h + 18

    # Разделители между табличными HUD-строками
    avail_h = max(60, (height - 56) - cur_y)
    row_h = min(84, max(58, avail_h // max(1, len(hud_rows)))) if hud_rows else 0
    rows_start_y = cur_y
    if hud_rows:
        _draw_hud_rows_overlay(od, zone_x0, zone_x1, rows_start_y, row_h, len(hud_rows))

    # Композитинг overlay поверх Split Blade базы
    canvas_prev = canvas
    canvas = Image.alpha_composite(canvas_prev, overlay)
    canvas_prev.close()
    overlay.close()
    draw = ImageDraw.Draw(canvas)

    # Текстовый слой
    if resolved_kicker:
        kicker_fit = _truncate_px(draw, resolved_kicker, f_kicker, zone_w)
        draw.text((zone_x0, kicker_y + 1), kicker_fit, font=f_kicker, fill=(2, 12, 8, 160))
        draw.text((zone_x0, kicker_y), kicker_fit, font=f_kicker, fill=accent_hex)

    draw.text((zone_x0, title_y + 3), title_fit, font=f_title, fill=(2, 12, 8, 185))
    draw.text((zone_x0, title_y), title_fit, font=f_title, fill="#FFFFFF")

    if badge_info is not None:
        (bx0, by0, bx1, by1), badge_fit, lifted_badge = badge_info
        draw_status_dot(draw, bx0 + 22, (by0 + by1) / 2.0, 5.5, fill=lifted_badge)
        badge_txt_col = _blend_hex(lifted_badge, "#FFFFFF", 0.74)
        _draw_centered_text(draw, bx0 + 38, by0, by1, badge_fit, f_badge, badge_txt_col)

    if alert_box is not None:
        lifted_alert = _lift_banner_color(alert_color)
        icon_cy = (alert_box[1] + alert_box[3]) / 2.0
        draw_warning_icon(
            draw,
            alert_box[0] + 30,
            icon_cy,
            10.5,
            fill=lifted_alert,
            inner_fill="#091511",
        )
        tx = alert_box[0] + 52
        t_max_w = max(140, alert_box[2] - tx - 14)
        if clean_alert_title and alert_text_single:
            t_fit = _truncate_px(draw, clean_alert_title, f_alert_t, t_max_w)
            b_fit = _truncate_px(draw, alert_text_single, f_alert_b, t_max_w)
            draw.text((tx, alert_box[1] + 6), t_fit, font=f_alert_t, fill=lifted_alert)
            draw.text((tx, alert_box[1] + 31), b_fit, font=f_alert_b, fill="#D8EAE2")
        elif clean_alert_title:
            t_fit = _truncate_px(draw, clean_alert_title, f_alert_t, t_max_w)
            _draw_centered_text(draw, tx, alert_box[1], alert_box[3], t_fit, f_alert_t, lifted_alert)
        else:
            b_fit = _truncate_px(draw, alert_text_single, f_alert_b, t_max_w)
            _draw_centered_text(draw, tx, alert_box[1], alert_box[3], b_fit, f_alert_b, "#D8EAE2")

    if hud_rows:
        _draw_hud_rows_text(draw, zone_x0, zone_x1, rows_start_y, row_h, hud_rows)

    out_rgb = canvas.convert("RGB")
    canvas.close()
    buf = io.BytesIO()
    out_rgb.save(buf, format="JPEG", quality=88, subsampling=0)
    out_rgb.close()
    return buf.getvalue()


def render_section_banner(
    *,
    brand: str = "STARVELL CARDINAL",
    title: str = "Starvell",
    badge_text: str = "",
    subtitle: str = "",
    badge_tone: str = "accent",
    bg_theme: str = "cardinal",
    footer_text: str = "",
    rows: Sequence[tuple[Any, ...]] = (),
) -> bytes | None:
    """Рендерит нативный Retina 1280x720 Split Blade luxury-баннер подменю с опциональными HUD-строками."""
    rows_key = tuple(tuple(str(c) for c in r) for r in (rows or ()))
    cache_key = (
        str(bg_theme or ""),
        str(brand or ""),
        str(title or ""),
        str(badge_text or ""),
        str(subtitle or ""),
        str(badge_tone or ""),
        str(footer_text or ""),
        rows_key,
    )
    with _CACHE_LOCK:
        cached_png = _SECTION_BANNER_CACHE.get(cache_key)
        if cached_png is not None:
            _SECTION_BANNER_CACHE.move_to_end(cache_key)
            return cached_png

    try:
        from PIL import Image, ImageDraw
    except Exception:
        return None

    f_brand_sm = _get_font(18, bold=True)
    if _is_legacy_bitmap_font(f_brand_sm):
        return None

    width = _BANNER_WIDTH
    height = _BANNER_HEIGHT

    canvas, meta = _load_split_blade_base(bg_theme, width, height, fallback_emerald=True)
    if canvas is None:
        return None

    accent_hex = str(meta.get("accent", "#E2C275"))
    gold_rgb = (226, 194, 117)
    blade_top_x = int(meta.get("blade_top_x", 568))
    zone_x0 = blade_top_x + 32
    zone_x1 = _BLADE_ZONE_X1
    zone_w = zone_x1 - zone_x0

    clean_brand = _sanitize_card_text(brand).upper()
    clean_title = _sanitize_card_text(title) or "Starvell"
    clean_sub = _sanitize_card_text(subtitle)
    clean_badge = _sanitize_card_text(badge_text)
    badge_color = _resolve_badge_tone_color(badge_tone, accent_hex=accent_hex)

    hud_rows = _collect_hud_rows(rows or (), (), max_rows=4)

    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)

    if hud_rows:
        # Режим с реальными HUD-строками (1-4 строки под золотым hairline)
        f_title_a = _get_font(54, bold=True)
        f_title_b = _get_font(44, bold=True)
        f_title_c = _get_font(36, bold=True)
        f_sub = _get_font(20, bold=False)
        f_badge = _get_font(20, bold=True)

        f_title = f_title_a
        if _text_width(od, clean_title, f_title) > zone_w:
            f_title = f_title_b
        if _text_width(od, clean_title, f_title) > zone_w:
            f_title = f_title_c
        title_fit = _truncate_px(od, clean_title, f_title, zone_w)
        _, title_t, _, title_h = _text_metrics(od, title_fit, f_title)

        cur_y = 66
        bar_y = cur_y
        od.rounded_rectangle(
            [zone_x0, bar_y, zone_x0 + 64, bar_y + 3],
            radius=2,
            fill=(gold_rgb[0], gold_rgb[1], gold_rgb[2], 230),
        )
        cur_y += 16

        brand_y = cur_y
        if clean_brand:
            cur_y += 28

        title_y = int(round(cur_y - title_t))
        cur_y += max(44, title_h) + 16

        sub_lines = _wrap_text_px(od, clean_sub, f_sub, zone_w, max_lines=1) if clean_sub else []
        sub_y0 = cur_y
        if sub_lines:
            cur_y += 30

        badge_info: tuple[tuple[int, int, int, int], str, str] | None = None
        if clean_badge:
            badge_info = _draw_status_pill_overlay(
                od,
                zone_x0,
                cur_y,
                clean_badge,
                f_badge,
                badge_color,
                zone_w,
                pill_h=44,
            )
            cur_y += 44 + 24
        else:
            cur_y += 10

        divider_y = cur_y
        od.line([zone_x0, divider_y, zone_x1, divider_y], fill=(218, 190, 134, 65), width=1)
        od.line([zone_x0, divider_y, zone_x0 + 84, divider_y], fill=(gold_rgb[0], gold_rgb[1], gold_rgb[2], 225), width=2)
        rows_start_y = divider_y + 18

        avail_h = max(60, (height - 56) - rows_start_y)
        row_h = min(84, max(58, avail_h // max(1, len(hud_rows))))
        _draw_hud_rows_overlay(od, zone_x0, zone_x1, rows_start_y, row_h, len(hud_rows))

        canvas_prev = canvas
        canvas = Image.alpha_composite(canvas_prev, overlay)
        canvas_prev.close()
        overlay.close()
        draw = ImageDraw.Draw(canvas)

        if clean_brand:
            brand_fit = _truncate_px(draw, clean_brand, f_brand_sm, zone_w)
            draw.text((zone_x0, brand_y + 1), brand_fit, font=f_brand_sm, fill=(2, 12, 8, 160))
            draw.text((zone_x0, brand_y), brand_fit, font=f_brand_sm, fill=accent_hex)

        draw.text((zone_x0, title_y + 3), title_fit, font=f_title, fill=(2, 12, 8, 190))
        draw.text((zone_x0, title_y), title_fit, font=f_title, fill="#FFFFFF")

        if sub_lines:
            draw.text((zone_x0, sub_y0), sub_lines[0], font=f_sub, fill="#B6CCC2")

        if badge_info is not None:
            (bx0, by0, bx1, by1), badge_fit, lifted_badge = badge_info
            draw_status_dot(draw, bx0 + 22, (by0 + by1) / 2.0, 5.5, fill=lifted_badge)
            badge_txt_col = _blend_hex(lifted_badge, "#FFFFFF", 0.74)
            _draw_centered_text(draw, bx0 + 38, by0, by1, badge_fit, f_badge, badge_txt_col)

        _draw_hud_rows_text(draw, zone_x0, zone_x1, rows_start_y, row_h, hud_rows)
    else:
        # Чистый вертикально отцентрированный luxury-заголовок без пустых блоков
        f_brand = _get_font(20, bold=True)
        f_title_xl = _get_font(76, bold=True)
        f_title_lg = _get_font(64, bold=True)
        f_title_md = _get_font(52, bold=True)
        f_title_sm = _get_font(42, bold=True)
        f_sub = _get_font(22, bold=False)
        f_badge = _get_font(24, bold=True)

        f_title = f_title_xl
        if _text_width(od, clean_title, f_title) > zone_w:
            f_title = f_title_lg
        if _text_width(od, clean_title, f_title) > zone_w:
            f_title = f_title_md
        if _text_width(od, clean_title, f_title) > zone_w:
            f_title = f_title_sm
        title_fit = _truncate_px(od, clean_title, f_title, zone_w)
        _, title_t, _, title_vis_h = _text_metrics(od, title_fit, f_title)

        sub_lines = _wrap_text_px(od, clean_sub, f_sub, zone_w, max_lines=2) if clean_sub else []

        bar_h = 3
        brand_h = 28 if clean_brand else 0
        sub_h = (len(sub_lines) * 32) if sub_lines else 0
        badge_h = 54 if clean_badge else 0

        gap_bar_brand = 16 if clean_brand else 0
        gap_brand_title = 18 if clean_brand else 0
        gap_title_sub = 20 if sub_lines else 0
        gap_to_badge = 30 if clean_badge else 0

        total_block_h = (
            bar_h
            + gap_bar_brand
            + brand_h
            + gap_brand_title
            + title_vis_h
            + gap_title_sub
            + sub_h
            + gap_to_badge
            + badge_h
        )
        cur_y = max(72.0, (height / 2.0) - total_block_h / 2.0)

        bar_y = int(round(cur_y))
        od.rounded_rectangle(
            [zone_x0, bar_y, zone_x0 + 72, bar_y + 3],
            radius=2,
            fill=(gold_rgb[0], gold_rgb[1], gold_rgb[2], 230),
        )
        cur_y += bar_h + gap_bar_brand

        brand_y = int(round(cur_y))
        if clean_brand:
            cur_y += brand_h + gap_brand_title

        title_y = int(round(cur_y - title_t))
        cur_y += title_vis_h + gap_title_sub

        sub_y0 = int(round(cur_y))
        if sub_lines:
            cur_y += sub_h + gap_to_badge
        elif clean_badge:
            cur_y += gap_to_badge

        badge_info_empty: tuple[tuple[int, int, int, int], str, str] | None = None
        if clean_badge:
            badge_info_empty = _draw_status_pill_overlay(
                od,
                zone_x0,
                int(round(cur_y)),
                clean_badge,
                f_badge,
                badge_color,
                zone_w,
                pill_h=badge_h,
            )

        canvas_prev = canvas
        canvas = Image.alpha_composite(canvas_prev, overlay)
        canvas_prev.close()
        overlay.close()
        draw = ImageDraw.Draw(canvas)

        if clean_brand:
            brand_fit = _truncate_px(draw, clean_brand, f_brand, zone_w)
            draw.text((zone_x0, brand_y + 2), brand_fit, font=f_brand, fill=(2, 12, 8, 160))
            draw.text((zone_x0, brand_y), brand_fit, font=f_brand, fill=accent_hex)

        draw.text((zone_x0, title_y + 4), title_fit, font=f_title, fill=(2, 12, 8, 200))
        draw.text((zone_x0, title_y), title_fit, font=f_title, fill="#FFFFFF")

        for idx, sln in enumerate(sub_lines):
            draw.text((zone_x0, sub_y0 + idx * 32), sln, font=f_sub, fill="#B6CCC2")

        if badge_info_empty is not None:
            (bx0, by0, bx1, by1), badge_fit, lifted_badge = badge_info_empty
            draw_status_dot(draw, bx0 + 22, (by0 + by1) / 2.0, 6.0, fill=lifted_badge)
            badge_txt_col = _blend_hex(lifted_badge, "#FFFFFF", 0.72)
            _draw_centered_text(draw, bx0 + 40, by0, by1, badge_fit, f_badge, badge_txt_col)

    out_rgb = canvas.convert("RGB")
    canvas.close()
    buf = io.BytesIO()
    out_rgb.save(buf, format="JPEG", quality=88, subsampling=0)
    out_rgb.close()
    png_bytes = buf.getvalue()
    with _CACHE_LOCK:
        _SECTION_BANNER_CACHE[cache_key] = png_bytes
        _SECTION_BANNER_CACHE.move_to_end(cache_key)
        while len(_SECTION_BANNER_CACHE) > _SECTION_BANNER_CACHE_MAX:
            _SECTION_BANNER_CACHE.popitem(last=False)
    return png_bytes


def render_profile_banner(
    avatar_bytes: bytes | None,
    *,
    username: str = "Starvell",
    subtitle: str = "STARVELL PROFILE",
    badge_text: str = "",
    badge_tone: str = "success",
    bg_theme: str = "accounts",
    rows: Sequence[tuple[Any, ...]] = (),
) -> bytes | None:
    """Рендерит 1280x720 (16:9) Split Blade баннер профиля с круглым аватаром в левой зоне."""
    fallback_badge = str(username or "")

    def _fallback() -> bytes | None:
        return render_section_banner(
            bg_theme=bg_theme,
            title="Профиль",
            badge_text=fallback_badge,
        )

    if not isinstance(avatar_bytes, (bytes, bytearray)) or not avatar_bytes:
        return _fallback()

    avatar_hash = hashlib.blake2b(avatar_bytes, digest_size=16).hexdigest()
    rows_key = tuple(tuple(str(c) for c in r) for r in (rows or ()))
    cache_key = (
        avatar_hash,
        str(bg_theme or ""),
        str(username or ""),
        str(subtitle or ""),
        str(badge_text or ""),
        str(badge_tone or ""),
        rows_key,
    )
    with _CACHE_LOCK:
        cached = _PROFILE_BANNER_CACHE.get(cache_key)
        if cached is not None:
            _PROFILE_BANNER_CACHE.move_to_end(cache_key)
            return cached

    try:
        from PIL import Image, ImageDraw, ImageFilter
    except Exception:
        return _fallback()

    f_brand_sm = _get_font(18, bold=True)
    if _is_legacy_bitmap_font(f_brand_sm):
        return _fallback()

    width = _BANNER_WIDTH
    height = _BANNER_HEIGHT
    to_close: list[Any] = []

    try:
        resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)

        with Image.open(io.BytesIO(avatar_bytes)) as raw_av:
            av_rgba = raw_av.convert("RGBA")
        to_close.append(av_rgba)

        aw, ah = av_rgba.size
        if aw <= 0 or ah <= 0:
            return _fallback()

        avatar_d = 376
        avatar_r = avatar_d // 2
        cx = 285
        cy = 360

        side = min(aw, ah)
        crop_left = (aw - side) // 2
        crop_top = (ah - side) // 2
        av_sq = av_rgba.crop((crop_left, crop_top, crop_left + side, crop_top + side))
        to_close.append(av_sq)

        av_resized = av_sq.resize((avatar_d, avatar_d), resample)
        to_close.append(av_resized)

        # Backing circle so transparent PNG avatars stay crisp on the dark emerald backdrop
        av_plate = Image.new("RGBA", (avatar_d, avatar_d), (10, 26, 20, 255))
        to_close.append(av_plate)
        av_opaque = Image.alpha_composite(av_plate, av_resized)
        to_close.append(av_opaque)

        ss = 2
        hi_d = avatar_d * ss
        hi_mask = Image.new("L", (hi_d, hi_d), 0)
        to_close.append(hi_mask)
        ImageDraw.Draw(hi_mask).ellipse([0, 0, hi_d - 1, hi_d - 1], fill=255)
        circ_mask = hi_mask.resize((avatar_d, avatar_d), resample)
        to_close.append(circ_mask)

        canvas, meta = _load_split_blade_base(bg_theme, width, height, fallback_emerald=True)
        if canvas is None:
            return _fallback()
        to_close.append(canvas)

        # Soft dark drop-shadow behind avatar
        shadow_raw = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        to_close.append(shadow_raw)
        sd = ImageDraw.Draw(shadow_raw)
        shadow_r = avatar_r + 14
        sd.ellipse(
            [cx - shadow_r, cy + 10 - shadow_r, cx + shadow_r, cy + 10 + shadow_r],
            fill=(2, 10, 8, 175),
        )
        shadow_blur = shadow_raw.filter(ImageFilter.GaussianBlur(radius=22))
        to_close.append(shadow_blur)

        canvas_shadowed = Image.alpha_composite(canvas, shadow_blur)
        to_close.append(canvas_shadowed)
        canvas = canvas_shadowed

        # Composite circular avatar at (cx, cy)
        canvas.paste(av_opaque, (cx - avatar_r, cy - avatar_r), circ_mask)

        # 2x supersampled champagne-gold (#E2C275, width 5) ring + inner dark hairline (#0A1A14)
        ring_pad = 24
        ring_box = avatar_d + ring_pad * 2
        hi_ring_box = ring_box * ss
        hi_ring = Image.new("RGBA", (hi_ring_box, hi_ring_box), (0, 0, 0, 0))
        to_close.append(hi_ring)
        rd = ImageDraw.Draw(hi_ring)
        pad_hi = ring_pad * ss
        # Subtle outer gold glow
        rd.ellipse(
            [pad_hi - 8, pad_hi - 8, pad_hi + hi_d + 8, pad_hi + hi_d + 8],
            outline=(226, 194, 117, 68),
            width=10,
        )
        # Main champagne-gold ring (#E2C275, width 5 at 1x -> 10 at 2x)
        rd.ellipse(
            [pad_hi - 5, pad_hi - 5, pad_hi + hi_d + 5, pad_hi + hi_d + 5],
            outline=(226, 194, 117, 245),
            width=10,
        )
        # Inner dark hairline (#0A1A14, width 2 at 1x -> 4 at 2x)
        rd.ellipse(
            [pad_hi + 2, pad_hi + 2, pad_hi + hi_d - 2, pad_hi + hi_d - 2],
            outline=(10, 26, 20, 240),
            width=4,
        )
        ring_layer = hi_ring.resize((ring_box, ring_box), resample)
        to_close.append(ring_layer)

        ring_full = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        to_close.append(ring_full)
        ring_full.paste(ring_layer, (cx - avatar_r - ring_pad, cy - avatar_r - ring_pad))
        canvas_ringed = Image.alpha_composite(canvas, ring_full)
        to_close.append(canvas_ringed)
        canvas = canvas_ringed

        # Right Zone Split Blade Typography (matching render_section_banner)
        accent_hex = str(meta.get("accent", "#E2C275"))
        gold_rgb = (226, 194, 117)
        blade_top_x = int(meta.get("blade_top_x", 614))
        zone_x0 = blade_top_x + 32
        zone_x1 = _BLADE_ZONE_X1
        zone_w = zone_x1 - zone_x0

        clean_brand = _sanitize_card_text("STARVELL CARDINAL").upper()
        clean_title = _sanitize_card_text(username) or "Starvell"
        clean_sub = _sanitize_card_text(subtitle)
        clean_badge = _sanitize_card_text(badge_text)
        badge_color = _resolve_badge_tone_color(badge_tone, accent_hex=accent_hex)
        hud_rows = _collect_hud_rows(rows or (), (), max_rows=3)

        overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        to_close.append(overlay)
        od = ImageDraw.Draw(overlay)

        if hud_rows:
            f_title_a = _get_font(54, bold=True)
            f_title_b = _get_font(44, bold=True)
            f_title_c = _get_font(36, bold=True)
            f_sub = _get_font(20, bold=False)
            f_badge = _get_font(20, bold=True)

            f_title = f_title_a
            if _text_width(od, clean_title, f_title) > zone_w:
                f_title = f_title_b
            if _text_width(od, clean_title, f_title) > zone_w:
                f_title = f_title_c
            title_fit = _truncate_px(od, clean_title, f_title, zone_w)
            _, title_t, _, title_h = _text_metrics(od, title_fit, f_title)

            cur_y = 66
            bar_y = cur_y
            od.rounded_rectangle(
                [zone_x0, bar_y, zone_x0 + 64, bar_y + 3],
                radius=2,
                fill=(gold_rgb[0], gold_rgb[1], gold_rgb[2], 230),
            )
            cur_y += 16

            brand_y = cur_y
            if clean_brand:
                cur_y += 28

            title_y = int(round(cur_y - title_t))
            cur_y += max(44, title_h) + 16

            sub_lines = _wrap_text_px(od, clean_sub, f_sub, zone_w, max_lines=1) if clean_sub else []
            sub_y0 = cur_y
            if sub_lines:
                cur_y += 30

            badge_info: tuple[tuple[int, int, int, int], str, str] | None = None
            if clean_badge:
                badge_info = _draw_status_pill_overlay(
                    od,
                    zone_x0,
                    cur_y,
                    clean_badge,
                    f_badge,
                    badge_color,
                    zone_w,
                    pill_h=44,
                )
                cur_y += 44 + 24
            else:
                cur_y += 10

            divider_y = cur_y
            od.line([zone_x0, divider_y, zone_x1, divider_y], fill=(218, 190, 134, 65), width=1)
            od.line(
                [zone_x0, divider_y, zone_x0 + 84, divider_y],
                fill=(gold_rgb[0], gold_rgb[1], gold_rgb[2], 225),
                width=2,
            )
            rows_start_y = divider_y + 18

            avail_h = max(60, (height - 56) - rows_start_y)
            row_h = min(84, max(58, avail_h // max(1, len(hud_rows))))
            _draw_hud_rows_overlay(od, zone_x0, zone_x1, rows_start_y, row_h, len(hud_rows))

            canvas_comp = Image.alpha_composite(canvas, overlay)
            to_close.append(canvas_comp)
            canvas = canvas_comp
            draw = ImageDraw.Draw(canvas)

            if clean_brand:
                brand_fit = _truncate_px(draw, clean_brand, f_brand_sm, zone_w)
                draw.text((zone_x0, brand_y + 1), brand_fit, font=f_brand_sm, fill=(2, 12, 8, 160))
                draw.text((zone_x0, brand_y), brand_fit, font=f_brand_sm, fill=accent_hex)

            draw.text((zone_x0, title_y + 3), title_fit, font=f_title, fill=(2, 12, 8, 190))
            draw.text((zone_x0, title_y), title_fit, font=f_title, fill="#FFFFFF")

            if sub_lines:
                draw.text((zone_x0, sub_y0), sub_lines[0], font=f_sub, fill="#B6CCC2")

            if badge_info is not None:
                (bx0, by0, bx1, by1), badge_fit, lifted_badge = badge_info
                draw_status_dot(draw, bx0 + 22, (by0 + by1) / 2.0, 5.5, fill=lifted_badge)
                badge_txt_col = _blend_hex(lifted_badge, "#FFFFFF", 0.74)
                _draw_centered_text(draw, bx0 + 38, by0, by1, badge_fit, f_badge, badge_txt_col)

            _draw_hud_rows_text(draw, zone_x0, zone_x1, rows_start_y, row_h, hud_rows)
        else:
            f_brand = _get_font(20, bold=True)
            f_title_xl = _get_font(76, bold=True)
            f_title_lg = _get_font(64, bold=True)
            f_title_md = _get_font(52, bold=True)
            f_title_sm = _get_font(42, bold=True)
            f_sub = _get_font(22, bold=False)
            f_badge = _get_font(24, bold=True)

            f_title = f_title_xl
            if _text_width(od, clean_title, f_title) > zone_w:
                f_title = f_title_lg
            if _text_width(od, clean_title, f_title) > zone_w:
                f_title = f_title_md
            if _text_width(od, clean_title, f_title) > zone_w:
                f_title = f_title_sm
            title_fit = _truncate_px(od, clean_title, f_title, zone_w)
            _, title_t, _, title_vis_h = _text_metrics(od, title_fit, f_title)

            sub_lines = _wrap_text_px(od, clean_sub, f_sub, zone_w, max_lines=2) if clean_sub else []

            bar_h = 3
            brand_h = 28 if clean_brand else 0
            sub_h = (len(sub_lines) * 32) if sub_lines else 0
            badge_h = 54 if clean_badge else 0

            gap_bar_brand = 16 if clean_brand else 0
            gap_brand_title = 18 if clean_brand else 0
            gap_title_sub = 20 if sub_lines else 0
            gap_to_badge = 30 if clean_badge else 0

            total_block_h = (
                bar_h
                + gap_bar_brand
                + brand_h
                + gap_brand_title
                + title_vis_h
                + gap_title_sub
                + sub_h
                + gap_to_badge
                + badge_h
            )
            cur_y = max(72.0, (height / 2.0) - total_block_h / 2.0)

            bar_y = int(round(cur_y))
            od.rounded_rectangle(
                [zone_x0, bar_y, zone_x0 + 72, bar_y + 3],
                radius=2,
                fill=(gold_rgb[0], gold_rgb[1], gold_rgb[2], 230),
            )
            cur_y += bar_h + gap_bar_brand

            brand_y = int(round(cur_y))
            if clean_brand:
                cur_y += brand_h + gap_brand_title

            title_y = int(round(cur_y - title_t))
            cur_y += title_vis_h + gap_title_sub

            sub_y0 = int(round(cur_y))
            if sub_lines:
                cur_y += sub_h + gap_to_badge
            elif clean_badge:
                cur_y += gap_to_badge

            badge_info_empty: tuple[tuple[int, int, int, int], str, str] | None = None
            if clean_badge:
                badge_info_empty = _draw_status_pill_overlay(
                    od,
                    zone_x0,
                    int(round(cur_y)),
                    clean_badge,
                    f_badge,
                    badge_color,
                    zone_w,
                    pill_h=badge_h,
                )

            canvas_comp = Image.alpha_composite(canvas, overlay)
            to_close.append(canvas_comp)
            canvas = canvas_comp
            draw = ImageDraw.Draw(canvas)

            if clean_brand:
                brand_fit = _truncate_px(draw, clean_brand, f_brand, zone_w)
                draw.text((zone_x0, brand_y + 2), brand_fit, font=f_brand, fill=(2, 12, 8, 160))
                draw.text((zone_x0, brand_y), brand_fit, font=f_brand, fill=accent_hex)

            draw.text((zone_x0, title_y + 4), title_fit, font=f_title, fill=(2, 12, 8, 200))
            draw.text((zone_x0, title_y), title_fit, font=f_title, fill="#FFFFFF")

            for idx, sln in enumerate(sub_lines):
                draw.text((zone_x0, sub_y0 + idx * 32), sln, font=f_sub, fill="#B6CCC2")

            if badge_info_empty is not None:
                (bx0, by0, bx1, by1), badge_fit, lifted_badge = badge_info_empty
                draw_status_dot(draw, bx0 + 22, (by0 + by1) / 2.0, 6.0, fill=lifted_badge)
                badge_txt_col = _blend_hex(lifted_badge, "#FFFFFF", 0.72)
                _draw_centered_text(draw, bx0 + 40, by0, by1, badge_fit, f_badge, badge_txt_col)

        out_rgb = canvas.convert("RGB")
        to_close.append(out_rgb)
        buf = io.BytesIO()
        out_rgb.save(buf, format="JPEG", quality=88, subsampling=0)
        out_bytes = buf.getvalue()
    except Exception as exc:
        log.debug("render_profile_banner failed: %s", exc)
        return _fallback()
    finally:
        for im in to_close:
            try:
                im.close()
            except Exception:
                pass

    with _CACHE_LOCK:
        _PROFILE_BANNER_CACHE[cache_key] = out_bytes
        _PROFILE_BANNER_CACHE.move_to_end(cache_key)
        while len(_PROFILE_BANNER_CACHE) > _PROFILE_BANNER_CACHE_MAX:
            _PROFILE_BANNER_CACHE.popitem(last=False)
    return out_bytes

def render_dashboard_card(
    *,
    title: str,
    badge_text: str = "",
    badge_color: str = _COLOR_GREEN,
    alert_title: str = "",
    alert_body: str = "",
    alert_color: str = _COLOR_AMBER,
    table_title: str = "",
    table_headers: Sequence[str] = (),
    table_rows: Sequence[tuple[Any, ...]] = (),
    kv_title: str = "",
    kv_rows: Sequence[tuple[Any, ...]] = (),
    footer_text: str = "",
    bg_theme: str = "",
    subtitle: str = "",
) -> bytes | None:
    """Рендерит 1280x720 Retina Luxury / OLED PNG-карточку. Возвращает None при отсутствии Pillow."""
    table_rows_key = tuple(tuple(str(c) for c in r) for r in (table_rows or ()))
    kv_rows_key = tuple(tuple(str(c) for c in r) for r in (kv_rows or ()))
    headers_key = tuple(str(h) for h in (table_headers or ()))
    cache_key = (
        str(bg_theme or ""),
        str(title or ""),
        str(subtitle or ""),
        str(badge_text or ""),
        str(badge_color or ""),
        str(alert_title or ""),
        str(alert_body or ""),
        str(alert_color or ""),
        str(table_title or ""),
        headers_key,
        table_rows_key,
        str(kv_title or ""),
        kv_rows_key,
        str(footer_text or ""),
    )
    with _CACHE_LOCK:
        cached_card = _DASHBOARD_CARD_CACHE.get(cache_key)
        if cached_card is not None:
            _DASHBOARD_CARD_CACHE.move_to_end(cache_key)
            return cached_card

    try:
        from PIL import Image, ImageDraw
    except Exception:
        return None

    clean_title = _sanitize_card_text(title) or "Starvell Cardinal"
    clean_subtitle = _sanitize_card_text(subtitle)
    clean_badge = _sanitize_card_text(badge_text)
    clean_alert_title = _sanitize_card_text(alert_title)
    clean_alert_body = _sanitize_card_text(alert_body)
    clean_table_title = _sanitize_card_text(table_title)
    clean_table_headers = [_sanitize_card_text(h) for h in (table_headers or ())]
    clean_kv_title = _sanitize_card_text(kv_title)
    clean_footer = _sanitize_card_text(footer_text)

    f_title = _get_font(36, bold=True)
    if _is_legacy_bitmap_font(f_title):
        return None
    f_badge = _get_font(22, bold=True)
    f_sec = _get_font(28, bold=True)
    f_hdr = _get_font(22, bold=False)
    f_row_lbl = _get_font(25, bold=False)
    f_row_val = _get_font(27, bold=True)
    f_kv_lbl = _get_font(24, bold=False)
    f_kv_val = _get_font(26, bold=True)
    f_alert_t = _get_font(27, bold=True)
    f_alert_b = _get_font(23, bold=False)
    f_footer = _get_font(19, bold=False)

    # Измерительный холст для расчёта переноса строк
    probe_img = Image.new("RGB", (10, 10), _BG_MATTE)
    probe_draw = ImageDraw.Draw(probe_img)

    card_x0 = _OUTER_PAD
    card_x1 = _CARD_WIDTH - _OUTER_PAD
    content_x0 = card_x0 + _INNER_PAD_X
    content_x1 = card_x1 - _INNER_PAD_X
    content_w = content_x1 - content_x0

    alert_lines: list[str] = []
    if clean_alert_body:
        alert_lines = _wrap_text_px(probe_draw, clean_alert_body, f_alert_b, content_w - 74, max_lines=3)
    probe_img.close()

    # Luxury Artwork + Frosted-Glass рендер при указании bg_theme (с безопасным fallback на OLED)
    if bg_theme:
        try:
            frosted_bytes = _render_frosted_dashboard_card(
                bg_theme=bg_theme,
                clean_title=clean_title,
                clean_subtitle=clean_subtitle,
                clean_badge=clean_badge,
                badge_color=badge_color,
                clean_alert_title=clean_alert_title,
                alert_lines=alert_lines,
                alert_color=alert_color,
                clean_table_title=clean_table_title,
                clean_table_headers=clean_table_headers,
                table_rows=table_rows,
                clean_kv_title=clean_kv_title,
                kv_rows=kv_rows,
                clean_footer=clean_footer,
            )
            if frosted_bytes is not None:
                with _CACHE_LOCK:
                    _DASHBOARD_CARD_CACHE[cache_key] = frosted_bytes
                    _DASHBOARD_CARD_CACHE.move_to_end(cache_key)
                    while len(_DASHBOARD_CARD_CACHE) > _DASHBOARD_CARD_CACHE_MAX:
                        _DASHBOARD_CARD_CACHE.popitem(last=False)
                return frosted_bytes
        except Exception as exc:
            log.warning("frosted render fallback to OLED (%s): %s", bg_theme, exc)

    # Предварительный расчёт высоты (классический OLED fallback)
    y = _OUTER_PAD + _INNER_PAD_Y
    y += 54  # header
    y += 22  # divider gap

    has_alert = bool(clean_alert_title or alert_lines)
    if has_alert:
        alert_h = 28 + (36 if clean_alert_title else 0) + len(alert_lines) * 31
        y += alert_h + 22

    has_table = bool(table_rows)
    if has_table:
        y += 48  # table title + headers
        y += len(table_rows) * 56
        y += 20

    has_kv = bool(kv_rows)
    if has_kv:
        if has_table:
            y += 16  # section divider
        if clean_kv_title:
            y += 46
        y += len(kv_rows) * 48
        y += 14

    has_footer = bool(clean_footer)
    if has_footer:
        y += 18  # divider
        y += 30

    total_h = y + _INNER_PAD_Y + _OUTER_PAD

    img = Image.new("RGB", (_CARD_WIDTH, total_h), _BG_MATTE)
    draw = ImageDraw.Draw(img)

    # Основная скруглённая карточка
    draw.rounded_rectangle(
        [card_x0, _OUTER_PAD, card_x1, total_h - _OUTER_PAD],
        radius=_CARD_RADIUS,
        fill=_CARD_BG,
        outline=_DIVIDER,
        width=1,
    )

    cy = _OUTER_PAD + _INNER_PAD_Y

    # 1. Заголовок + бейдж
    draw_star_icon(draw, content_x0 + 16, cy + 23, 16.0, fill=_COLOR_AMBER)
    max_title_w = content_w - 48
    if clean_badge:
        bw = _text_width(draw, clean_badge, f_badge) + 46
        max_title_w -= bw + 14
        bx1 = content_x1
        bx0 = bx1 - bw
        by0 = cy + 4
        by1 = cy + 44
        pill_bg = _blend_hex(badge_color, _CARD_BG, 0.18)
        pill_outline = _blend_hex(badge_color, _CARD_BG, 0.48)
        draw.rounded_rectangle([bx0, by0, bx1, by1], radius=20, fill=pill_bg, outline=pill_outline, width=1)
        draw_status_dot(draw, bx0 + 18, (by0 + by1) / 2.0, 5.5, fill=badge_color)
        draw.text((bx0 + 32, by0 + 7), clean_badge, font=f_badge, fill=badge_color)

    title_fit = _truncate_px(draw, clean_title, f_title, max_title_w)
    draw.text((content_x0 + 44, cy + 2), title_fit, font=f_title, fill=_TEXT_PRIMARY)
    cy += 54

    # Разделитель под заголовком
    draw.line([content_x0, cy + 8, content_x1, cy + 8], fill=_DIVIDER, width=1)
    cy += 22

    # 2. Опциональный блок предупреждения
    if has_alert:
        alert_h = 28 + (36 if clean_alert_title else 0) + len(alert_lines) * 31
        alert_bg = _blend_hex(alert_color, _CARD_BG, 0.14)
        alert_border = _blend_hex(alert_color, _CARD_BG, 0.40)
        draw.rounded_rectangle(
            [content_x0, cy, content_x1, cy + alert_h],
            radius=14,
            fill=alert_bg,
            outline=alert_border,
            width=1,
        )
        draw.rounded_rectangle(
            [content_x0, cy + 2, content_x0 + 6, cy + alert_h - 2],
            radius=3,
            fill=alert_color,
        )
        draw_warning_icon(draw, content_x0 + 28, cy + 28, 12.0, fill=alert_color, inner_fill=alert_bg)
        ay = cy + 12
        if clean_alert_title:
            draw.text((content_x0 + 52, ay), clean_alert_title, font=f_alert_t, fill=alert_color)
            ay += 36
        for line in alert_lines:
            draw.text((content_x0 + 52, ay), line, font=f_alert_b, fill=_TEXT_BODY)
            ay += 31
        cy += alert_h + 22

    # 3. Опциональная таблица
    if has_table:
        col2_right = content_x1 - 16
        col1_right = content_x1 - 230
        label_max_w = max(180, col1_right - content_x0 - 185)

        if clean_table_title:
            draw_chart_icon(draw, content_x0 + 13, cy + 16, 11.5, fill=_COLOR_BLUE)
            draw.text((content_x0 + 36, cy + 1), clean_table_title, font=f_sec, fill=_COLOR_BLUE)

        if len(clean_table_headers) >= 1:
            h1 = clean_table_headers[0]
            draw.text((col1_right - _text_width(draw, h1, f_hdr), cy + 7), h1, font=f_hdr, fill=_TEXT_MUTED)
        if len(clean_table_headers) >= 2:
            h2 = clean_table_headers[1]
            draw.text((col2_right - _text_width(draw, h2, f_hdr), cy + 7), h2, font=f_hdr, fill=_TEXT_MUTED)

        cy += 48

        for idx, raw_row in enumerate(table_rows):
            row_h = 50
            if idx % 2 == 0:
                draw.rounded_rectangle(
                    [content_x0, cy, content_x1, cy + row_h],
                    radius=12,
                    fill=_ROW_ALT_BG,
                )
            lbl = _sanitize_card_text(raw_row[0]) if len(raw_row) > 0 else ""
            c1 = _sanitize_card_text(raw_row[1]) if len(raw_row) > 1 else ""
            c2 = _sanitize_card_text(raw_row[2]) if len(raw_row) > 2 else ""
            val_color = str(raw_row[3]) if len(raw_row) > 3 and raw_row[3] else _TEXT_PRIMARY

            lbl_fit = _truncate_px(draw, lbl, f_row_lbl, label_max_w)
            draw.text((content_x0 + 16, cy + 11), lbl_fit, font=f_row_lbl, fill=_TEXT_MUTED)

            if c1:
                draw.text((col1_right - _text_width(draw, c1, f_row_val), cy + 10), c1, font=f_row_val, fill=val_color)
            if c2:
                draw.text((col2_right - _text_width(draw, c2, f_row_val), cy + 10), c2, font=f_row_val, fill=val_color)

            cy += 56

        cy += 20

    # 4. Опциональный KV-блок
    if has_kv:
        if has_table:
            draw.line([content_x0, cy - 8, content_x1, cy - 8], fill=_DIVIDER, width=1)
            cy += 16

        if clean_kv_title:
            draw.text((content_x0 + 2, cy + 1), clean_kv_title, font=f_sec, fill=_COLOR_BLUE)
            cy += 46

        for idx, raw_kv in enumerate(kv_rows):
            k_lbl = _sanitize_card_text(raw_kv[0]) if len(raw_kv) > 0 else ""
            k_val = _sanitize_card_text(raw_kv[1]) if len(raw_kv) > 1 else ""
            k_col = str(raw_kv[2]) if len(raw_kv) > 2 and raw_kv[2] else _TEXT_PRIMARY

            k_lbl_fit = _truncate_px(draw, k_lbl, f_kv_lbl, int(content_w * 0.40))
            val_max_w = content_w - _text_width(draw, k_lbl_fit, f_kv_lbl) - 24
            k_val_fit = _truncate_px(draw, k_val, f_kv_val, max(120, val_max_w))

            draw.text((content_x0 + 4, cy + 10), k_lbl_fit, font=f_kv_lbl, fill=_TEXT_MUTED)
            draw.text(
                (content_x1 - 4 - _text_width(draw, k_val_fit, f_kv_val), cy + 9),
                k_val_fit,
                font=f_kv_val,
                fill=k_col,
            )
            if idx < len(kv_rows) - 1:
                draw.line([content_x0 + 4, cy + 46, content_x1 - 4, cy + 46], fill=_DIVIDER, width=1)
            cy += 48

        cy += 14

    # 5. Футер
    if has_footer:
        draw.line([content_x0, cy + 2, content_x1, cy + 2], fill=_DIVIDER, width=1)
        cy += 18
        foot_fit = _truncate_px(draw, clean_footer, f_footer, content_w)
        draw.text((content_x0 + 2, cy), foot_fit, font=f_footer, fill=_TEXT_MUTED)

    if img.mode != "RGB":
        out_img = img.convert("RGB")
        img.close()
        img = out_img
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=88, subsampling=0)
    img.close()
    card_bytes = buf.getvalue()
    with _CACHE_LOCK:
        _DASHBOARD_CARD_CACHE[cache_key] = card_bytes
        _DASHBOARD_CARD_CACHE.move_to_end(cache_key)
        while len(_DASHBOARD_CARD_CACHE) > _DASHBOARD_CARD_CACHE_MAX:
            _DASHBOARD_CARD_CACHE.popitem(last=False)
    return card_bytes



_STATS_BANNER_CACHE: "OrderedDict[str, bytes]" = OrderedDict()
_STATS_BANNER_CACHE_MAX = 24


def render_stats_banner(
    snap: dict[str, Any],
    *,
    tab: str = "ov",
) -> bytes | None:
    """Рендерит фирменную PNG/JPEG карточку подробной статистики с графиками."""
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return None

    period_label = _sanitize_card_text(str(snap.get("period_label") or "7 дней"))
    tab_titles = {"ov": "Обзор", "cat": "Категории", "cli": "Клиенты"}
    tab_title = tab_titles.get(tab, "Обзор")
    rev_k = int(snap.get("revenue_kopeks") or 0)
    comp_cnt = int(snap.get("completed_count") or 0)
    avg_k = int(snap.get("avg_kopeks") or 0)
    ref_cnt = int(snap.get("refunded_count") or 0)
    ref_pct = float(snap.get("refund_pct") or 0.0)
    delta = snap.get("delta_pct")
    bars = list(snap.get("bars") or [])[:8]
    cats = list(snap.get("categories") or [])[:5]
    hour_bars = list(snap.get("hour_bars") or [])[:6]
    uniq = int(snap.get("unique_buyers") or 0)
    rep = int(snap.get("repeat_buyers") or 0)
    rep_pct = float(snap.get("repeat_pct") or 0.0)
    peak_hr = _sanitize_card_text(str(snap.get("peak_hour_label") or "—"))

    def _fmt_r(k: int) -> str:
        r = k / 100.0
        if abs(r - round(r)) < 0.005:
            return f"{int(round(r)):,}".replace(",", " ") + " ₽"
        return f"{r:,.2f}".replace(",", " ") + " ₽"

    def _fmt_short(k: int) -> str:
        r = k / 100.0
        if r >= 10000:
            return f"{r / 1000.0:.1f}k"
        return f"{int(round(r))}"

    key_payload = repr((
        tab, period_label, rev_k, comp_cnt, avg_k, ref_cnt, round(ref_pct, 1),
        None if delta is None else round(float(delta), 1),
        tuple((str(b[0]), int(b[1])) for b in bars),
        tuple((str(c.get("name", ""))[:20], int(c.get("kopeks", 0)), round(float(c.get("share_pct", 0.0)), 1)) for c in cats),
        tuple((str(h[0]), int(h[1])) for h in hour_bars),
        uniq, rep, peak_hr,
    ))
    cache_key = hashlib.sha256(key_payload.encode("utf-8")).hexdigest()[:24]
    with _CACHE_LOCK:
        cached = _STATS_BANNER_CACHE.get(cache_key)
        if cached is not None:
            _STATS_BANNER_CACHE.move_to_end(cache_key)
            return cached

    w, h = 960, 480
    bg = _load_theme_background("stats", w, h)
    if bg is None:
        bg = _create_fallback_emerald_canvas(w, h)
    else:
        bg = bg.copy()

    img = bg.convert("RGBA")
    bg.close()

    # Тёмно-изумрудная матовая вуаль для идеальной читаемости графиков
    overlay = Image.new("RGBA", (w, h), (7, 17, 14, 198))
    img = Image.alpha_composite(img, overlay)
    overlay.close()
    draw = ImageDraw.Draw(img)

    f_brand = _get_font(15, bold=True)
    f_title = _get_font(30, bold=True)
    f_pill = _get_font(16, bold=True)
    f_lbl = _get_font(16, bold=False)
    f_val = _get_font(26, bold=True)
    f_sub = _get_font(15, bold=False)
    f_axis = _get_font(15, bold=True)
    f_bar_lbl = _get_font(18, bold=True)

    c_gold = (232, 194, 102, 255)
    c_green = (74, 222, 128, 255)
    c_red = (248, 113, 113, 255)
    c_white = (245, 249, 252, 255)
    c_muted = (156, 178, 170, 255)
    c_panel = (11, 24, 20, 215)
    c_border = (212, 175, 55, 72)

    # Внешняя золотая рамка
    draw.rounded_rectangle([14, 14, w - 14, h - 14], radius=22, outline=c_border, width=2)

    # Заголовок
    draw.text((38, 30), "STARVELL ANALYTICS", font=f_brand, fill=c_gold)
    title_text = _sanitize_for_font(f"{tab_title} · {period_label}")
    draw.text((38, 52), _truncate_px(draw, title_text, f_title, 620), font=f_title, fill=c_white)

    # Бейдж справа сверху
    if delta is not None:
        sign = "+" if delta >= 0 else ""
        pill_txt = f"{sign}{delta:.0f}% к пред."
        pill_fg = c_green if delta >= 0 else c_red
        pill_bg = (22, 78, 48, 210) if delta >= 0 else (92, 26, 30, 210)
    else:
        pill_txt = f"{comp_cnt} заказов"
        pill_fg = c_gold
        pill_bg = (68, 54, 22, 210)
    pill_txt = _sanitize_for_font(pill_txt)
    pw = _text_width(draw, pill_txt, f_pill) + 28
    px0 = w - 38 - pw
    draw.rounded_rectangle([px0, 42, w - 38, 76], radius=17, fill=pill_bg, outline=pill_fg, width=1)
    draw.text((px0 + 14, 49), pill_txt, font=f_pill, fill=pill_fg)

    # Разделитель
    draw.line([38, 98, w - 38, 98], fill=(212, 175, 55, 55), width=1)

    if tab == "ov":
        # 2 KPI-плитки
        tiles = [
            ("ВЫРУЧКА (НА БАЛАНС)", _fmt_r(rev_k), f"Ср. чек: {_fmt_r(avg_k)}", c_green),
            ("ВЫПОЛНЕНО ЗАКАЗОВ", str(comp_cnt), f"Возвраты: {ref_cnt} ({ref_pct:.1f}%)", c_white),
        ]
        tw = (w - 76 - 18) // 2
        for idx, (lbl, val, sub, vc) in enumerate(tiles):
            tx0 = 38 + idx * (tw + 18)
            tx1 = tx0 + tw
            draw.rounded_rectangle([tx0, 114, tx1, 212], radius=16, fill=c_panel, outline=(255, 255, 255, 26), width=1)
            draw.text((tx0 + 18, 126), lbl, font=f_lbl, fill=c_muted)
            draw.text((tx0 + 18, 148), _truncate_px(draw, _sanitize_for_font(val), f_val, tw - 36), font=f_val, fill=vc)
            draw.text((tx0 + 18, 182), _truncate_px(draw, _sanitize_for_font(sub), f_sub, tw - 36), font=f_sub, fill=c_gold if idx == 0 else c_muted)

        # Панель графика
        gx0, gy0, gx1, gy1 = 38, 228, w - 38, h - 32
        draw.rounded_rectangle([gx0, gy0, gx1, gy1], radius=16, fill=c_panel, outline=c_border, width=1)
        draw.text((gx0 + 18, gy0 + 12), "Динамика выручки", font=f_lbl, fill=c_muted)

        if bars:
            max_v = max((int(b[1]) for b in bars), default=0)
            n = len(bars)
            plot_x0, plot_x1 = gx0 + 24, gx1 - 24
            plot_y0, plot_y1 = gy0 + 52, gy1 - 38
            plot_h = max(20, plot_y1 - plot_y0)
            slot_w = (plot_x1 - plot_x0) / max(1, n)
            bar_w = max(24, min(78, int(slot_w * 0.56)))

            # 2 горизонтальные направляющие
            for frac in (0.0, 0.5, 1.0):
                ly = int(plot_y1 - plot_h * frac)
                draw.line([plot_x0, ly, plot_x1, ly], fill=(255, 255, 255, 20), width=1)

            for i, b in enumerate(bars):
                lbl_b = _sanitize_for_font(str(b[0]))
                val_b = int(b[1])
                cx = int(plot_x0 + slot_w * (i + 0.5))
                bx0 = cx - bar_w // 2
                bx1 = bx0 + bar_w
                bh = max(6, int((val_b / max_v) * plot_h)) if max_v > 0 else 6
                by0 = plot_y1 - bh
                is_peak = max_v > 0 and val_b == max_v
                fill_col = (232, 194, 102, 245) if is_peak else (34, 197, 94, 215)
                draw.rounded_rectangle([bx0, by0, bx1, plot_y1], radius=8, fill=fill_col)
                if val_b > 0:
                    vtxt = _fmt_short(val_b)
                    vw = _text_width(draw, vtxt, f_sub)
                    draw.text((cx - vw // 2, max(gy0 + 30, by0 - 20)), vtxt, font=f_sub, fill=c_gold if is_peak else c_white)
                lw = _text_width(draw, lbl_b, f_axis)
                draw.text((cx - lw // 2, plot_y1 + 8), lbl_b, font=f_axis, fill=c_gold if is_peak else c_muted)
        else:
            draw.text((gx0 + 24, gy0 + 95), "Нет завершённых продаж за выбранный период", font=f_bar_lbl, fill=c_muted)

    elif tab == "cat":
        gx0, gy0, gx1, gy1 = 38, 114, w - 38, h - 32
        draw.rounded_rectangle([gx0, gy0, gx1, gy1], radius=16, fill=c_panel, outline=c_border, width=1)
        draw.text((gx0 + 22, gy0 + 16), "Топ категорий по выручке", font=f_lbl, fill=c_muted)
        tot_txt = _fmt_r(rev_k)
        draw.text((gx1 - 22 - _text_width(draw, tot_txt, f_bar_lbl), gy0 + 14), tot_txt, font=f_bar_lbl, fill=c_green)

        if cats:
            row_y = gy0 + 56
            row_h = 54
            track_x0 = gx0 + 280
            track_x1 = gx1 - 165
            track_w = max(80, track_x1 - track_x0)
            for idx, c in enumerate(cats[:5]):
                cname = _truncate_px(draw, _sanitize_for_font(str(c.get("name") or "Прочее")), f_bar_lbl, 245)
                pct = max(0.0, min(100.0, float(c.get("share_pct") or 0.0)))
                ck = int(c.get("kopeks") or 0)
                draw.text((gx0 + 22, row_y + 8), cname, font=f_bar_lbl, fill=c_white)
                draw.rounded_rectangle([track_x0, row_y + 12, track_x1, row_y + 30], radius=9, fill=(255, 255, 255, 26))
                fw = max(12, int(track_w * pct / 100.0)) if pct > 0 else 0
                if fw > 0:
                    bar_col = c_gold if idx == 0 else (34, 197, 94, 225)
                    draw.rounded_rectangle([track_x0, row_y + 12, track_x0 + fw, row_y + 30], radius=9, fill=bar_col)
                rtxt = f"{pct:.0f}% · {_fmt_short(ck)} ₽"
                draw.text((gx1 - 22 - _text_width(draw, rtxt, f_axis), row_y + 10), rtxt, font=f_axis, fill=c_gold if idx == 0 else c_white)
                row_y += row_h
        else:
            draw.text((gx0 + 24, gy0 + 130), "За этот период продаж по категориям нет", font=f_bar_lbl, fill=c_muted)

    else:
        # tab == "cli"
        tiles = [
            ("УНИКАЛЬНЫХ ПОКУПАТЕЛЕЙ", str(uniq), f"Повторных: {rep} ({rep_pct:.0f}%)", c_green),
            ("ПИКОВОЕ ВРЕМЯ ПРОДАЖ", peak_hr, f"Всего выполнено: {comp_cnt}", c_gold),
        ]
        tw = (w - 76 - 18) // 2
        for idx, (lbl, val, sub, vc) in enumerate(tiles):
            tx0 = 38 + idx * (tw + 18)
            tx1 = tx0 + tw
            draw.rounded_rectangle([tx0, 114, tx1, 212], radius=16, fill=c_panel, outline=(255, 255, 255, 26), width=1)
            draw.text((tx0 + 18, 126), lbl, font=f_lbl, fill=c_muted)
            draw.text((tx0 + 18, 148), _truncate_px(draw, _sanitize_for_font(val), f_val, tw - 36), font=f_val, fill=vc)
            draw.text((tx0 + 18, 182), _truncate_px(draw, _sanitize_for_font(sub), f_sub, tw - 36), font=f_sub, fill=c_muted)

        gx0, gy0, gx1, gy1 = 38, 228, w - 38, h - 32
        draw.rounded_rectangle([gx0, gy0, gx1, gy1], radius=16, fill=c_panel, outline=c_border, width=1)
        draw.text((gx0 + 18, gy0 + 12), "Активность покупок по часам (кол-во заказов)", font=f_lbl, fill=c_muted)

        max_h = max((int(hb[1]) for hb in hour_bars), default=0)
        if hour_bars:
            plot_x0, plot_x1 = gx0 + 24, gx1 - 24
            plot_y0, plot_y1 = gy0 + 52, gy1 - 38
            plot_h = max(20, plot_y1 - plot_y0)
            slot_w = (plot_x1 - plot_x0) / max(1, len(hour_bars))
            bar_w = max(28, min(74, int(slot_w * 0.54)))
            for i, hb in enumerate(hour_bars):
                lbl_h = _sanitize_for_font(str(hb[0]))
                cnt_h = int(hb[1])
                cx = int(plot_x0 + slot_w * (i + 0.5))
                bx0, bx1 = cx - bar_w // 2, cx + bar_w // 2
                bh = max(6, int((cnt_h / max_h) * plot_h)) if max_h > 0 else 6
                by0 = plot_y1 - bh
                is_peak = max_h > 0 and cnt_h == max_h
                draw.rounded_rectangle([bx0, by0, bx1, plot_y1], radius=8, fill=c_gold if is_peak else (34, 197, 94, 215))
                if cnt_h > 0:
                    ct = str(cnt_h)
                    draw.text((cx - _text_width(draw, ct, f_sub) // 2, max(gy0 + 30, by0 - 20)), ct, font=f_sub, fill=c_gold if is_peak else c_white)
                draw.text((cx - _text_width(draw, lbl_h, f_axis) // 2, plot_y1 + 8), lbl_h, font=f_axis, fill=c_gold if is_peak else c_muted)

    out = img.convert("RGB")
    img.close()
    buf = io.BytesIO()
    out.save(buf, format="JPEG", quality=88, subsampling=0)
    out.close()
    res = buf.getvalue()
    with _CACHE_LOCK:
        _STATS_BANNER_CACHE[cache_key] = res
        _STATS_BANNER_CACHE.move_to_end(cache_key)
        while len(_STATS_BANNER_CACHE) > _STATS_BANNER_CACHE_MAX:
            _STATS_BANNER_CACHE.popitem(last=False)
    return res
