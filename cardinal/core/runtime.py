"""Рантайм Starvell: Seller API + Web-сессия (создание/удаление лотов), плагины FPC, опциональный Telegram-бот."""
from __future__ import annotations

import datetime
import importlib.util
import inspect
import logging
import os
import re
import subprocess
import sys
import threading
import time
import traceback
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FuturesTimeoutError, wait as futures_wait
from pathlib import Path
from typing import Any, Callable

import requests

from cardinal.api.bindings import Store
from cardinal.api.commission import CommissionManager
from cardinal.api.seller_api import SellerAPI, SellerApiError, kopeks_to_rub, rub_str, rub_to_kopeks
from cardinal.api.web_client import (
    StarvellWeb,
    StarvellWebError,
    extract_avatar_url,
    fetch_avatar_image,
    resolve_avatar_url,
)
from cardinal.core.compat import (
    Category,
    ChatShortcut,
    Lot,
    LotFields,
    Message,
    MessageTypes,
    NewMessageEvent,
    NewOrderEvent,
    Order,
    OrderStatusChangedEvent,
    StarvellTelegram,
    SubCategory,
    chat_peer,
    install_stubs,
    message_from_api,
    order_from_api,
)
from cardinal.core.errors import StarvellErrorCode
from cardinal.core.features import FeatureEngine
from cardinal.core.paths import APP_VERSION, PLUGINS_DIR, RUNTIME_DB_PATH
from cardinal.tg_ui.controller import StarvellTGControl

log = logging.getLogger("starvell.runtime")
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
DEFAULT_GAME_SLUGS = (
    "telegram",
    "chatgpt",
    "discord",
    "tiktok",
    "spotify",
    "youtube",
    "instagram",
    "vk",
    "steam",
)
_WEB_RICH_UPDATE_KEYS = (
    "descriptions",
    "basicAttributes",
    "numericAttributes",
    "deliveryTime",
    "postPaymentMessage",
    "goodsInstruction",
    "images",
    "autoDelivery",
    "instantDelivery",
)
_RETRYABLE_STARTUP_STATUSES = frozenset({429, 500, 502, 503, 504})
HOLD_SCHEDULE_CACHE_TTL = 60.0
HOLD_SCHEDULE_ERROR_TTL = 15.0


def restart_current_process() -> None:
    """Безопасно перезапускает текущий процесс на Linux/macOS (os.execv) и Windows (subprocess.Popen)."""
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            try:
                stream.flush()
            except Exception:
                pass
    try:
        logging.shutdown()
    except Exception:
        pass
    cmd = [sys.executable, *sys.argv]
    if os.environ.get("STARVELL_LAUNCHER", "").strip() == "1":
        os._exit(42)
    if sys.platform == "win32":
        try:
            subprocess.Popen(cmd, close_fds=True)
        except Exception:
            os._exit(1)
            return
        os._exit(0)
        return
    os.execv(sys.executable, cmd)


from cardinal.api.web_client import _parse_iso_ts_float  # noqa: E402


def _parse_iso_ts(value: Any) -> int | None:
    """Парсит ISO-8601 строку (например 2026-12-12T10:15:30.123Z) в epoch seconds."""
    ts = _parse_iso_ts_float(value)
    return int(ts) if ts is not None else None


def _chat_last_msg_id(chat: dict) -> str:
    lm = chat.get("lastMessage")
    if isinstance(lm, dict):
        return str(lm.get("id") or "")
    return str(chat.get("lastMessageId") or "")


def _chat_remote_updated_at(chat: dict) -> str:
    return str(chat.get("updatedAt") or chat.get("lastMessageAt") or "")


class LotCreateUnsupported(RuntimeError):
    """Создание лотов недоступно (нет веб-кук STARVELL_SESSION/STARVELL_SID)."""


class FunPayPageUnsupported(RuntimeError):
    """Скрейпинг HTML-страниц FunPay в Starvell не поддерживается."""


class StarvellAccount:
    """Шим cardinal.account: Seller API + StarvellWeb (создание/удаление лотов и категории)."""

    currency = "RUB"
    csrf_token: str = ""

    def __init__(self, cardinal: "StarvellCardinal"):
        self.cardinal = cardinal
        self.api = cardinal.api
        self.web = cardinal.web
        self.store = cardinal.store
        self.csrf_token: str = ""
        self._categories: list[Category] | None = None
        self._categories_ts: float = 0.0
        self._last_sync_ts: float = 0.0
        self._last_sync_offers: list[dict[str, Any]] = []

    @property
    def id(self) -> str:
        return self.cardinal.public_id

    @property
    def username(self) -> str:
        return self.cardinal.username

    @property
    def categories(self) -> list[Category]:
        with self.cardinal._cache_lock:
            cached = self._categories
        if cached is None:
            return self.load_categories()
        return cached

    def load_categories(
        self,
        force: bool = False,
        ttl: float = 1800.0,
        game_slugs: tuple[str, ...] = DEFAULT_GAME_SLUGS,
    ) -> list[Category]:
        if not self.web:
            return []
        now = time.monotonic()
        if not force:
            with self.cardinal._cache_lock:
                if self._categories is not None and (now - self._categories_ts) < ttl:
                    return list(self._categories)

        def _fetch_slug(slug: str) -> Category | None:
            try:
                rows = self.web.list_game_categories(slug)
                if not rows:
                    return None
                cat = Category(id=int(rows[0]["game_id"] or 0), name=rows[0]["game_name"], slug=slug)
                cat.subcategories = [
                    SubCategory(id=int(r["id"]), name=r["name"], category=cat)
                    for r in rows if r.get("id") is not None
                ]
                return cat
            except Exception as exc:
                log.debug("не удалось загрузить категории %s: %s", slug, exc)
                return None

        out: list[Category] = []
        with ThreadPoolExecutor(max_workers=6) as pool:
            for cat in pool.map(_fetch_slug, game_slugs):
                if cat is not None:
                    out.append(cat)

        with self.cardinal._cache_lock:
            if out:
                self._categories = out
                self._categories_ts = time.monotonic()
            elif self._categories is None:
                self._categories = []
                # Do NOT cache empty failure for 30 minutes
                self._categories_ts = 0.0
        return out

    def get_subcategory(self, sub_type: Any = None, sub_id: Any = None) -> SubCategory | None:
        target = sub_id if sub_id is not None else sub_type
        for cat in self.categories:
            for sub in cat.subcategories:
                if str(sub.id) == str(target):
                    return sub
        return None

    def get_my_subcategories(self, *args, **kwargs) -> list[SubCategory]:
        return [sub for cat in self.categories for sub in cat.subcategories]

    def get_order(self, order_id: str) -> Order:
        data = self.api.order(order_id)
        order = order_from_api(data)
        order.chat_id = self.cardinal.find_chat_by_buyer(order.buyer_id)
        return order

    def refund(self, order_id: str) -> dict:
        return self.api.refund(order_id)

    def mark_completed(self, order_id: str) -> dict:
        return self.api.mark_seller_completed(order_id)

    def sync_from_web(self, ttl: float = 45.0, force: bool = False) -> list[dict[str, Any]]:
        if not self.web:
            return []
        now = time.monotonic()
        if not force:
            with self.cardinal._cache_lock:
                if self._last_sync_ts > 0 and (now - self._last_sync_ts) < ttl:
                    return list(self._last_sync_offers)

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_active = pool.submit(self.web.list_my_offers, "ACTIVE")
            f_inactive = pool.submit(self.web.list_my_offers, "INACTIVE")
            active_offers = f_active.result()
            inactive_offers = f_inactive.result()
            all_offers = active_offers + inactive_offers

        rows: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for o in all_offers:
            oid = o.get("publicId")
            if not oid:
                continue
            seen_ids.add(str(oid))
            title = o.get("briefDescription") or (o.get("description") or "")[:80]
            rows.append({
                "offer_id": oid,
                "title": title,
                "node": str(o.get("categoryId") or ""),
                "price_kopeks": rub_to_kopeks(o.get("price") or 0),
                "availability": o.get("availability"),
                "is_active": bool(o.get("isActive", True)),
                "extra": {"gameId": o.get("gameId"), "categoryId": o.get("categoryId")},
            })
        self.store.bind_offers_batch(rows)
        self.store.prune_offers_except(seen_ids)
        with self.cardinal._cache_lock:
            self._last_sync_offers = list(all_offers)
            self._last_sync_ts = time.monotonic()
        return all_offers

    def get_seller_lots(self) -> list[Lot]:
        return self._mirror()

    def get_my_subcategory_lots(self, subcategory_id: Any = None) -> list[Lot]:
        lots = self._mirror()
        if subcategory_id is None:
            return lots
        return [lot for lot in lots if str(lot.subcategory_id) == str(subcategory_id)]

    def get_lot_fields(self, lot_id: Any) -> LotFields:
        row = self.store.offer(str(lot_id)) or {}
        return LotFields(lot_id, {
            "offerId": str(lot_id),
            "price": rub_str(kopeks_to_rub(row.get("price_kopeks", 0))),
            "availability": row.get("availability"),
            "isActive": row.get("is_active", True),
            "title": row.get("title", ""),
            "node_id": row.get("node", ""),
        })

    def save_lot(self, fields: Any) -> str | bool:
        data = dict(fields.fields) if isinstance(fields, LotFields) else dict(fields or {})
        offer_id = str(data.get("offerId") or data.get("offer_id") or "")
        if not offer_id and getattr(fields, "id", 0):
            offer_id = str(getattr(fields, "id"))

        if not UUID_RE.match(offer_id):
            if not self.web:
                raise LotCreateUnsupported("Для создания лотов задайте STARVELL_SESSION и STARVELL_SID в .env")
            cat_id = data.get("categoryId") or data.get("node_id") or getattr(getattr(fields, "subcategory", None), "id", None)
            if not cat_id:
                raise ValueError("Не указан categoryId / node_id для создания лота Starvell")
            brief = data.get("fields[summary][ru]") or data.get("briefDescription") or data.get("title") or ""
            desc = data.get("fields[desc][ru]") or data.get("description") or brief
            price = data["price"] if data.get("price") is not None else 10
            if data.get("availability") is not None:
                avail = int(data["availability"])
            elif data.get("amount") is not None:
                avail = int(data["amount"])
            else:
                avail = 1
            if "isActive" in data and data["isActive"] is not None:
                is_active = bool(data["isActive"])
            elif "active" in data and data["active"] is not None:
                is_active = bool(data["active"])
            else:
                is_active = True
            created = self.web.create_offer(
                category_id=int(cat_id),
                price=price,
                description=str(desc),
                brief_description=str(brief),
                availability=avail,
                is_active=is_active,
                basic_attributes=data.get("basicAttributes"),
                numeric_attributes=data.get("numericAttributes"),
                sub_category_id=data.get("subCategoryId"),
                goods_instruction=data.get("goodsInstruction"),
                post_payment_message=data.get("postPaymentMessage"),
                delivery_time=data.get("deliveryTime"),
                images=data.get("images"),
                auto_delivery=bool(data.get("autoDelivery") or data.get("auto_delivery") or False),
                instant_delivery=bool(data.get("instantDelivery") or data.get("instant_delivery") or False),
            )
            new_id = created.get("publicId")
            if new_id:
                self.store.bind_offer(
                    new_id,
                    title=str(brief or desc[:80]),
                    node=str(cat_id),
                    price_kopeks=rub_to_kopeks(price),
                    availability=avail,
                    is_active=is_active,
                    extra={"url": created.get("url")},
                )
            return new_id or True

        payload: dict[str, Any] = {}
        if data.get("price") is not None:
            payload["price"] = rub_str(data["price"])
        if data.get("availability") is not None:
            payload["availability"] = int(data["availability"])
        elif data.get("amount") is not None:
            payload["availability"] = int(data["amount"])
        if "isActive" in data and data["isActive"] is not None:
            payload["isActive"] = bool(data["isActive"])
        elif "active" in data and data["active"] is not None:
            payload["isActive"] = bool(data["active"])
        if payload:
            self.api.offer_partial_update(offer_id, **payload)
            if self.web and hasattr(self.web, "invalidate_offers_cache"):
                try:
                    self.web.invalidate_offers_cache()
                except Exception:
                    pass

        web_fields = {k: data[k] for k in _WEB_RICH_UPDATE_KEYS if k in data}
        if web_fields:
            if self.web:
                self.web.partial_update_offer(offer_id, **web_fields)
            else:
                log.warning(
                    "save_lot(%s): веб-поля %s пропущены, т.к. веб-сессия Starvell не подключена",
                    offer_id,
                    list(web_fields.keys()),
                )

        row = self.store.offer(offer_id) or {}
        rus_desc = (data.get("descriptions") or {}).get("rus") if isinstance(data.get("descriptions"), dict) else None
        desc_title = rus_desc.get("briefDescription") if isinstance(rus_desc, dict) else None
        title = data.get("title") or desc_title or row.get("title", "")
        price = data.get("price")
        price_k = rub_to_kopeks(price) if price is not None else row.get("price_kopeks", 0)
        availability = payload.get("availability", row.get("availability"))
        is_active = payload.get("isActive", row.get("is_active", True))
        self.store.bind_offer(
            offer_id, title=title, node=row.get("node", ""), price_kopeks=price_k,
            availability=availability, is_active=is_active, extra=row.get("extra")
        )
        return offer_id

    def delete_lot(self, lot_id: Any) -> bool:
        offer_id = str(lot_id)
        if not UUID_RE.match(offer_id):
            raise LotCreateUnsupported("В Starvell для удаления нужен UUID лота (offerId).")
        if self.web:
            self.web.delete_offer(offer_id)
        else:
            self.api.offer_partial_update(offer_id, isActive=False)
        self.store.unbind_offer(offer_id)
        return True

    def _mirror(self) -> list[Lot]:
        return [
            Lot(
                id=row["offer_id"],
                title=row.get("title", ""),
                description=row.get("title", ""),
                price=kopeks_to_rub(row.get("price_kopeks", 0)),
                amount=int(row.get("availability") or 0),
                subcategory_id=row.get("node") or None,
                active=bool(row.get("is_active", True)),
            )
            for row in self.store.offers()
        ]

    def get_chat(self, chat_id: Any, full: bool = False) -> ChatShortcut:
        cid = str(chat_id)
        for chat in self.cardinal.scan_chats():
            if chat.get("id") == cid:
                peer = chat_peer(chat, self.cardinal.public_id)
                return ChatShortcut(
                    id=cid,
                    name=(peer or {}).get("username", ""),
                    unread=int(chat.get("unreadMessageCount") or 0),
                    participants=chat.get("participants") or [],
                )
        raise LookupError(f"чат {cid} не найден")

    def get_order_chat(self, order_id: str) -> str | None:
        buyer = self.api.order(order_id).get("buyer", {}).get("publicId")
        return self.cardinal.find_chat_by_buyer(buyer) if buyer else None

    def method(self, *args, **kwargs):
        raise FunPayPageUnsupported("account.method (HTML FunPay) в Starvell не поддерживается; используйте cardinal.web / save_lot.")


class PluginHost:
    def __init__(self, cardinal: "StarvellCardinal", plugins_dir: str | Path, async_dispatch: bool = True):
        self.cardinal = cardinal
        self.plugins_dir = Path(plugins_dir)
        self.plugins: list[Any] = []
        self.async_dispatch = bool(async_dispatch)
        self._exec_lock = threading.Lock()
        self._executor: ThreadPoolExecutor | None = None
        self._pending_futures: set[Future] = set()
        self._max_pending_futures: int = 256
        self._shutdown: bool = False

    def _get_executor(self) -> ThreadPoolExecutor | None:
        with self._exec_lock:
            if self._shutdown:
                return None
            if self._executor is None:
                self._executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="sv-dispatch")
            return self._executor

    def _on_future_done(self, fut: Future) -> None:
        with self._exec_lock:
            self._pending_futures.discard(fut)

    def _submit_async(self, module: Any, fn: Any, *args) -> None:
        with self._exec_lock:
            if self._shutdown:
                return
            if len(self._pending_futures) >= self._max_pending_futures:
                log.warning(
                    "PluginHost._submit_async: очередь задач переполнена (%d >= %d), пропускаю %s.%s",
                    len(self._pending_futures),
                    self._max_pending_futures,
                    getattr(module, "NAME", "?"),
                    getattr(fn, "__name__", fn),
                )
                return
            if self._executor is None:
                self._executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="sv-dispatch")
            fut = self._executor.submit(self._safe, module, fn, self.cardinal, *args)
            self._pending_futures.add(fut)
        fut.add_done_callback(self._on_future_done)

    def shutdown(self, timeout: float = 4.0) -> None:
        with self._exec_lock:
            self._shutdown = True
            ex = self._executor
            self._executor = None
            pending = list(self._pending_futures)
        if pending:
            try:
                _, not_done = futures_wait(pending, timeout=max(0.0, float(timeout)))
                if not_done:
                    log.warning("PluginHost.shutdown: %d задач(и) не завершились за %.1fs", len(not_done), timeout)
            except Exception:
                pass
        if ex is not None:
            try:
                ex.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass

    def load_all(self) -> list[str]:
        loaded = []
        if not self.plugins_dir.exists():
            return loaded
        for path in sorted(self.plugins_dir.glob("*.py")):
            if path.name.startswith("_") or path.name.startswith("."):
                continue
            try:
                self.load_file(path)
                loaded.append(path.name)
            except Exception:
                log.error("не удалось загрузить %s:\n%s", path.name, traceback.format_exc())
        return loaded

    def list_plugin_files(self, disabled_dir: str | Path | None = None) -> list[tuple[str, bool]]:
        """Возвращает список (имя_файла, активен) для plugins/ и plugins_disabled/."""
        dis_dir = Path(disabled_dir) if disabled_dir is not None else (self.plugins_dir.parent / "plugins_disabled")
        active = (
            sorted(
                p.name
                for p in self.plugins_dir.glob("*.py")
                if not p.name.startswith("_") and not p.name.startswith(".")
            )
            if self.plugins_dir.exists()
            else []
        )
        active_set = set(active)
        disabled = (
            sorted(
                p.name
                for p in dis_dir.glob("*.py")
                if not p.name.startswith("_") and not p.name.startswith(".") and p.name not in active_set
            )
            if dis_dir.exists()
            else []
        )
        return [(name, True) for name in active] + [(name, False) for name in disabled]

    def get_loaded_by_filename(self, filename: str) -> Any | None:
        """Возвращает загруженный модуль плагина по имени .py-файла."""
        target = Path(filename).name
        for module in self.plugins:
            mod_file = getattr(module, "__file__", "") or ""
            if mod_file and Path(mod_file).name == target:
                return module
        return None

    def load_file(self, path: str | Path) -> Any:
        path = Path(path)
        name = f"starvell_plugin_{path.stem}"
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            raise ImportError(f"не удалось загрузить {path}")
        module = importlib.util.module_from_spec(spec)
        module.__file__ = str(path)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(name, None)
            raise
        target_file = str(path)
        try:
            target_resolved = str(path.resolve())
        except Exception:
            target_resolved = target_file
        replaced = False
        for idx, existing in enumerate(self.plugins):
            existing_file = getattr(existing, "__file__", "") or ""
            if not existing_file:
                continue
            try:
                existing_resolved = str(Path(existing_file).resolve())
            except Exception:
                existing_resolved = existing_file
            if existing_file == target_file or existing_resolved == target_resolved:
                self.plugins[idx] = module
                replaced = True
                break
        if not replaced:
            self.plugins.append(module)
        log.info("плагин загружен: %s (%s)", getattr(module, "NAME", path.stem), getattr(module, "VERSION", "?"))
        return module

    def handlers(self, attr: str) -> list[tuple[Any, Any]]:
        found = []
        for module in self.plugins:
            value = getattr(module, attr, None)
            if not value:
                continue
            if callable(value):
                value = [value]
            for fn in value:
                if callable(fn):
                    found.append((module, fn))
        return found

    def _safe(self, module: Any, fn: Any, *args) -> None:
        plugin_name = str(getattr(module, "NAME", "?"))
        try:
            fn(*args)
        except (LotCreateUnsupported, FunPayPageUnsupported, StarvellWebError) as exc:
            log.warning("[%s] %s", plugin_name, exc)
        except Exception as exc:
            log.error("[%s] ошибка в %s:\n%s", plugin_name, getattr(fn, "__name__", fn), traceback.format_exc())
            features = getattr(self.cardinal, "features", None)
            if features is not None:
                features.notify_error(plugin_name, exc)

    def init(self) -> None:
        lifecycle = (
            ("BIND_TO_PRE_INIT", "pre_init_handlers"),
            ("BIND_TO_INIT", "init_handlers"),
            ("BIND_TO_POST_INIT", "post_init_handlers"),
        )
        for attr, dyn_attr in lifecycle:
            seen: set[int] = set()
            for module, fn in self.handlers(attr):
                seen.add(id(fn))
                self._safe(module, fn, self.cardinal)
            for fn in list(getattr(self.cardinal, dyn_attr, []) or []):
                if callable(fn) and id(fn) not in seen:
                    seen.add(id(fn))
                    self._safe(type("_Dyn", (), {"NAME": getattr(fn, "__name__", "dynamic")})(), fn, self.cardinal)
        log.info("инициализировано плагинов: %s", len(self.plugins))

    def dispatch(self, attr: str, *args, sync: bool | None = None) -> int:
        count = 0
        seen: set[int] = set()
        use_async = (
            self.async_dispatch
            and not sync
            and attr in ("BIND_TO_NEW_ORDER", "BIND_TO_NEW_MESSAGE", "BIND_TO_ORDER_STATUS_CHANGED")
        )

        def _invoke(module: Any, fn: Any) -> None:
            if use_async:
                self._submit_async(module, fn, *args)
            else:
                self._safe(module, fn, self.cardinal, *args)

        for module, fn in self.handlers(attr):
            seen.add(id(fn))
            _invoke(module, fn)
            count += 1
        dyn_map = {
            "BIND_TO_NEW_ORDER": getattr(self.cardinal, "new_order_handlers", []),
            "BIND_TO_NEW_MESSAGE": getattr(self.cardinal, "new_message_handlers", []),
            "BIND_TO_ORDER_STATUS_CHANGED": getattr(self.cardinal, "order_status_changed_handlers", []),
            "BIND_TO_POST_START": getattr(self.cardinal, "post_start_handlers", []),
        }
        for fn in list(dyn_map.get(attr, []) or []):
            if callable(fn) and id(fn) not in seen:
                seen.add(id(fn))
                _invoke(type("_Dyn", (), {"NAME": getattr(fn, "__name__", "dynamic")})(), fn)
                count += 1
        return count

    def delete_all(self) -> None:
        for module, fn in self.handlers("BIND_TO_DELETE"):
            takes_arg = False
            try:
                sig = inspect.signature(fn)
                for param in sig.parameters.values():
                    if param.kind in (
                        inspect.Parameter.POSITIONAL_ONLY,
                        inspect.Parameter.POSITIONAL_OR_KEYWORD,
                        inspect.Parameter.VAR_POSITIONAL,
                    ):
                        takes_arg = True
                        break
            except (ValueError, TypeError):
                takes_arg = False
            if takes_arg:
                self._safe(module, fn, self.cardinal)
            else:
                self._safe(module, fn)


class StarvellCardinal:
    """Аналог Cardinal для Starvell: .api, .web, .commissions, .account, .features, .telegram, .send_message, .store."""

    VERSION = APP_VERSION

    def __init__(self, api_key: str | None = None, db_path: str | Path = RUNTIME_DB_PATH,
                 plugins_dir: str | Path = PLUGINS_DIR, telegram: Any = None):
        install_stubs()
        self._start_monotonic = time.monotonic()
        self._cache_lock = threading.Lock()
        self._cred_lock = threading.RLock()
        self._stop_event = threading.Event()
        self._stop_lock = threading.RLock()
        self._stopped = False
        self.last_poll_ms: float = 0.0
        self._balance_cache: tuple[float, dict] | None = None
        self._rate_cache: OrderedDict[str, tuple[float, dict]] = OrderedDict()
        self._rate_cache_max: int = 32
        self._chats_cache: tuple[float, list] | None = None
        self._orders_sync_lock = threading.Lock()
        self._orders_sync_running: bool = False
        self._orders_sync_ts: float = 0.0
        self._orders_sync_summary: dict[str, int] = {"synced": 0, "pages": 0, "error": 0}
        self._profile_summary_cache: tuple[float, dict[str, Any]] | None = None
        self._profile_inflight_event: threading.Event | None = None
        self._avatar_cache: tuple[float, str, bytes | None] | None = None
        self._hold_schedule_cache: tuple[float, float, dict[str, Any]] | None = None
        self._sent_msg_origins: OrderedDict[str, tuple[float, str]] = OrderedDict()
        self._sent_text_sigs: OrderedDict[tuple[str, str], list[tuple[float, str]]] = OrderedDict()

        self.api = SellerAPI(api_key)
        try:
            me = self._fetch_me_with_retry(self.api)
        except SellerApiError as exc:
            self.api.close()
            if exc.status in (401, 403):
                log.error(
                    "Ошибка авторизации Starvell (HTTP %s): недействительный STARVELL_API_KEY. "
                    "Проверьте ключ продавца в файле .env (раздел API на starvell.com).",
                    exc.status,
                )
            elif exc.status == 0:
                log.error(
                    "Не удалось подключиться к Starvell API (%s). "
                    "Проверьте интернет-соединение, VPN/прокси или доступность api-seller.starvell.com.",
                    exc.message or exc.code,
                )
            else:
                log.error("Ошибка проверки аккаунта Starvell (HTTP %s %s): %s", exc.status, exc.code, exc.message)
            raise
        except requests.RequestException as exc:
            self.api.close()
            log.error(
                "Сетевая ошибка при подключении к Starvell API (%s). "
                "Проверьте интернет-соединение и доступность api-seller.starvell.com.",
                exc,
            )
            raise
        except Exception:
            self.api.close()
            raise

        self.me: dict[str, Any] = dict(me)
        self.public_id: str = me["publicId"]
        self.username: str = me["username"]
        self.web: StarvellWeb | None = None
        sess_cookie = os.environ.get("STARVELL_SESSION", "").strip()
        sid_cookie = os.environ.get("STARVELL_SID", "").strip()
        if sess_cookie and sid_cookie:
            try:
                self.web = StarvellWeb(session_cookie=sess_cookie, sid_cookie=sid_cookie)
            except Exception as exc:
                log.warning(
                    "Веб-сессия Starvell не инициализирована (%s) — запуск продолжится в режиме API-only.",
                    exc,
                )
        else:
            log.warning(
                "Веб-куки STARVELL_SESSION / STARVELL_SID не заданы — запуск в режиме API-only "
                "(создание/удаление лотов и автоподнятие отключены)."
            )

        self.store = Store(db_path)
        try:
            self.commissions = CommissionManager(self.store, web=self.web, api=self.api)
            self.account = StarvellAccount(self)
            self.features = FeatureEngine(self)
            self.features.init_defaults()
            if telegram is None:
                tg_token = os.environ.get("TG_BOT_TOKEN", "").strip()
                tg_admin = os.environ.get("TG_ADMIN_ID", "").strip()
                admin_int = int(tg_admin) if tg_admin.isdigit() else None
                if tg_token and ":" not in tg_token:
                    log.error(
                        "Некорректный формат TG_BOT_TOKEN (токен от @BotFather должен содержать ':'). "
                        "Проверьте .env — Telegram-управление отключено."
                    )
                    tg_token = ""
                elif tg_token and admin_int is None:
                    log.warning(
                        "TG_ADMIN_ID не задан или содержит нечисловое значение (%r) — "
                        "укажите ваш числовой Telegram ID в .env, иначе бот будет отклонять команды.",
                        tg_admin,
                    )
                self.telegram = StarvellTelegram(tg_token, admin_int)
            else:
                self.telegram = telegram
        except Exception:
            try:
                self.store.close()
            except Exception:
                pass
            if self.web is not None:
                try:
                    self.web.close()
                except Exception:
                    pass
            try:
                self.api.close()
            except Exception:
                pass
            raise
        self.MAIN_CFG: dict[str, Any] = {"Telegram": {"enabled": "1" if self.telegram.enabled else "0"}}
        self.pre_init_handlers: list[Any] = []
        self.init_handlers: list[Any] = []
        self.post_init_handlers: list[Any] = []
        self.new_order_handlers: list[Any] = []
        self.new_message_handlers: list[Any] = []
        self.order_status_changed_handlers: list[Any] = []
        self.post_start_handlers: list[Any] = []
        self.stop_handlers: list[Any] = []
        self.VERSION = self.VERSION
        self.plugin_commands: dict[str, list[tuple[str, str]]] = {}
        self.plugin_menu_commands: dict[str, list[tuple[str, str]]] = {}
        self._chat_busy_checkers: list[Callable[[str], bool]] = []
        self.host = PluginHost(self, plugins_dir)

    @staticmethod
    def _fetch_me_with_retry(api: SellerAPI, attempts: int = 3) -> dict[str, Any]:
        delays = (1.0, 2.0)
        for attempt in range(attempts):
            try:
                return api.me()
            except SellerApiError as exc:
                if exc.status not in _RETRYABLE_STARTUP_STATUSES or attempt >= attempts - 1:
                    raise
                delay = delays[min(attempt, len(delays) - 1)]
                log.warning("api.me() ошибка (%s), повтор через %.0fs...", exc, delay)
                time.sleep(delay)
            except requests.RequestException as exc:
                if attempt >= attempts - 1:
                    raise
                delay = delays[min(attempt, len(delays) - 1)]
                log.warning("api.me() сетевая ошибка (%s), повтор через %.0fs...", exc, delay)
                time.sleep(delay)
        return api.me()  # pragma: no cover

    def get_balance_cached(self, ttl: float = 60.0, force: bool = False) -> dict:
        now = time.monotonic()
        if not force:
            with self._cache_lock:
                if self._balance_cache is not None and now - self._balance_cache[0] < ttl:
                    return dict(self._balance_cache[1])
        data = self.api.balance()
        with self._cache_lock:
            self._balance_cache = (time.monotonic(), dict(data))
        return data

    def balance_cache_age(self) -> float:
        with self._cache_lock:
            if self._balance_cache is None:
                return -1.0
            return max(0.0, time.monotonic() - self._balance_cache[0])

    def get_exchange_rate_cached(self, kind: str = "usdt-rub-payout", ttl: float = 300.0, force: bool = False) -> dict:
        now = time.monotonic()
        if not force:
            with self._cache_lock:
                cached = self._rate_cache.get(kind)
                if cached is not None and now - cached[0] < ttl:
                    if isinstance(self._rate_cache, OrderedDict):
                        self._rate_cache.move_to_end(kind)
                    return dict(cached[1])
        data = self.api.exchange_rate(kind)
        with self._cache_lock:
            self._rate_cache[kind] = (time.monotonic(), dict(data))
            max_sz = getattr(self, "_rate_cache_max", 32)
            if isinstance(self._rate_cache, OrderedDict):
                self._rate_cache.move_to_end(kind)
                while len(self._rate_cache) > max_sz:
                    self._rate_cache.popitem(last=False)
            else:
                while len(self._rate_cache) > max_sz:
                    self._rate_cache.pop(next(iter(self._rate_cache)), None)
        return data

    def _record_order_meta(self, order: Order, fallback_status: str = "CREATED") -> None:
        oid = str(getattr(order, "id", "") or "").strip()
        if not oid:
            return
        created_ts = int(getattr(order, "created_ts", 0) or 0)
        try:
            self.store.order_short_id(
                oid,
                buyer_id=str(getattr(order, "buyer_id", "") or ""),
                buyer_username=str(getattr(order, "buyer_username", "") or ""),
                chat_id=str(getattr(order, "chat_id", "") or ""),
                title=str(getattr(order, "title", "") or getattr(order, "description", "") or ""),
                amount=int(getattr(order, "amount", 1) or 1),
                price=float(getattr(order, "price", 0.0) or 0.0),
                display_id=str(getattr(order, "short_id", "") or oid),
                status=str(getattr(order, "status", "") or fallback_status or "CREATED"),
                created_ts=created_ts if created_ts > 0 else None,
                overwrite_created_ts=bool(created_ts > 0),
            )
        except Exception as exc:
            log.debug("не удалось записать заказ %s в order_short_ids: %s", oid, exc)

    def sync_orders_history(
        self,
        *,
        max_pages: int = 5,
        page_size: int = 100,
        ttl: float = 120.0,
        force: bool = False,
        stop_before_ts: int | None = None,
    ) -> dict[str, int]:
        """Синхронизирует историю заказов из SellerAPI в order_short_ids без дублирования BIND_TO_NEW_ORDER."""
        lock = getattr(self, "_orders_sync_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._orders_sync_lock = lock

        with lock:
            now = time.monotonic()
            last_ts = float(getattr(self, "_orders_sync_ts", 0.0) or 0.0)
            if not force and last_ts > 0.0 and (now - last_ts) < ttl:
                return dict(getattr(self, "_orders_sync_summary", {"synced": 0, "pages": 0, "error": 0}))
            if getattr(self, "_orders_sync_running", False):
                return dict(getattr(self, "_orders_sync_summary", {"synced": 0, "pages": 0, "error": 0}))
            self._orders_sync_running = True

        synced = 0
        pages = 0
        offset = 0
        step = max(1, min(int(page_size or 100), 100))
        limit_pages = max(1, int(max_pages or 1))
        had_error = 0

        try:
            for _ in range(limit_pages):
                page = self.api.orders_list(limit=step, offset=offset)
                batch = (page or {}).get("data") or []
                pages += 1
                if not batch:
                    break
                page_all_older = stop_before_ts is not None
                page_has_ts = False
                for item in batch:
                    if not isinstance(item, dict):
                        continue
                    oid = str(item.get("id") or "").strip()
                    if not oid:
                        continue
                    order = order_from_api(item)
                    self._record_order_meta(order, fallback_status=order.status or "CREATED")
                    if self.store.is_order_seen(oid):
                        old_st = self.store.get_order_status(oid)
                        if order.status and order.status != old_st:
                            self.store.update_order_status(oid, order.status)
                    synced += 1
                    if stop_before_ts is not None and order.created_ts > 0:
                        page_has_ts = True
                        if order.created_ts >= stop_before_ts:
                            page_all_older = False
                if stop_before_ts is not None and page_has_ts and page_all_older:
                    break
                if not (page or {}).get("hasMore"):
                    break
                offset += step
        except (SellerApiError, requests.RequestException) as exc:
            had_error = 1
            log.warning("sync_orders_history ошибка API/сети (synced=%s, pages=%s): %s", synced, pages, exc)
        except Exception as exc:
            had_error = 1
            log.warning("sync_orders_history ошибка (synced=%s, pages=%s): %s", synced, pages, exc)
        finally:
            summary = {"synced": synced, "pages": pages, "error": had_error}
            with lock:
                if had_error == 0 or synced > 0:
                    self._orders_sync_ts = time.monotonic()
                    self._orders_sync_summary = dict(summary)
                self._orders_sync_running = False
        return summary

    def get_profile_summary(self, *, ttl: float = 120.0, force: bool = False) -> dict[str, Any]:
        """Агрегирует данные профиля Starvell (аккаунт, отзывы, заказы, баланс, курс, аватар) с TTL-кешем."""
        prev_summary: dict[str, Any] | None = None
        wait_event: threading.Event | None = None
        is_leader = False

        for _ in range(2):
            now = time.monotonic()
            with self._cache_lock:
                cached = getattr(self, "_profile_summary_cache", None)
                if cached is not None:
                    prev_summary = dict(cached[1])
                    if not force and (now - cached[0]) < ttl:
                        return dict(cached[1])
                inflight = getattr(self, "_profile_inflight_event", None)
                if inflight is not None:
                    wait_event = inflight
                else:
                    wait_event = threading.Event()
                    self._profile_inflight_event = wait_event
                    is_leader = True
                    break

            finished = wait_event.wait(timeout=30.0)
            now = time.monotonic()
            with self._cache_lock:
                cached = getattr(self, "_profile_summary_cache", None)
                if cached is not None and (now - cached[0]) < max(ttl, 5.0):
                    return dict(cached[1])
            if not finished and prev_summary is not None:
                return dict(prev_summary)

        try:
            return self._fetch_profile_summary_uncached(ttl=ttl, force=force, prev_summary=prev_summary)
        finally:
            if is_leader and wait_event is not None:
                with self._cache_lock:
                    if getattr(self, "_profile_inflight_event", None) is wait_event:
                        self._profile_inflight_event = None
                wait_event.set()

    def _fetch_profile_summary_uncached(
        self,
        *,
        ttl: float,
        force: bool,
        prev_summary: dict[str, Any] | None,
    ) -> dict[str, Any]:
        me_data: dict[str, Any] = dict(getattr(self, "me", None) or {})
        if force or not me_data:
            try:
                fresh_me = self.api.me()
                if isinstance(fresh_me, dict) and fresh_me:
                    me_data = dict(fresh_me)
                    self.me = dict(fresh_me)
            except Exception as exc:
                log.debug("get_profile_summary api.me() err: %s", exc)

        web_user: dict[str, Any] | None = None
        if self.web is not None:
            try:
                wu = self.web.me()
                if isinstance(wu, dict):
                    web_user = wu
            except Exception as exc:
                log.debug("get_profile_summary web.me() err: %s", exc)

        username = str(
            me_data.get("username")
            or (web_user or {}).get("username")
            or getattr(self, "username", "")
            or ""
        )
        public_id = str(
            me_data.get("publicId")
            or (web_user or {}).get("publicId")
            or getattr(self, "public_id", "")
            or ""
        )
        avatar_url = extract_avatar_url(web_user, me_data)

        # Reviews count & average rating: check web_user / me_data first, fallback/verify via SellerAPI.reviews_list
        def _extract_reviews_meta(src: dict[str, Any] | None) -> tuple[int | None, float | None]:
            if not isinstance(src, dict):
                return None, None
            rc: int | None = None
            for k in ("reviewsCount", "reviewCount", "totalReviews"):
                v = src.get(k)
                if v is not None and not isinstance(v, bool):
                    try:
                        rc = max(0, int(v))
                        break
                    except (TypeError, ValueError):
                        pass
            rt: float | None = None
            for k in ("rating", "averageRating", "avgRating"):
                v = src.get(k)
                if v is not None and not isinstance(v, bool):
                    try:
                        val = float(v)
                        if val > 0:
                            rt = round(val, 2)
                            break
                    except (TypeError, ValueError):
                        pass
            return rc, rt

        w_rc, w_rt = _extract_reviews_meta(web_user)
        m_rc, m_rt = _extract_reviews_meta(me_data)
        reviews_count: int | None = w_rc if w_rc is not None else m_rc
        rating: float | None = w_rt if w_rt is not None else m_rt
        reviews_truncated = False

        if reviews_count is None or (reviews_count > 0 and rating is None):
            try:
                rev_offset = 0
                rev_count_acc = 0
                rating_sum = 0.0
                rated_cnt = 0
                rev_max_pages = 20
                rev_total_hint: int | None = None
                for page_idx in range(rev_max_pages):
                    rev_page = self.api.reviews_list(limit=30, offset=rev_offset)
                    if not isinstance(rev_page, dict):
                        break
                    if page_idx == 0:
                        for tk in ("total", "count", "totalCount"):
                            tv = rev_page.get(tk)
                            if tv is not None and not isinstance(tv, bool):
                                try:
                                    rev_total_hint = max(0, int(tv))
                                    break
                                except (TypeError, ValueError):
                                    pass
                        if rev_total_hint is not None and rating is not None:
                            reviews_count = rev_total_hint
                            break
                    batch = rev_page.get("data") or []
                    for r in batch:
                        if not isinstance(r, dict):
                            continue
                        rev_count_acc += 1
                        rv = r.get("rating") if r.get("rating") is not None else r.get("stars")
                        if rv is not None and not isinstance(rv, bool):
                            try:
                                rval = float(rv)
                                if rval > 0:
                                    rating_sum += rval
                                    rated_cnt += 1
                            except (TypeError, ValueError):
                                pass
                    has_more = bool(rev_page.get("hasMore"))
                    if not has_more or not batch:
                        break
                    if page_idx == rev_max_pages - 1 and has_more:
                        reviews_truncated = True
                        break
                    rev_offset += len(batch)
                if reviews_count is None:
                    reviews_count = rev_total_hint if rev_total_hint is not None else rev_count_acc
                if rating is None and rated_cnt > 0:
                    rating = round(rating_sum / rated_cnt, 2)
            except Exception as exc:
                log.debug("get_profile_summary reviews_list err: %s", exc)
                if reviews_count is None and prev_summary is not None:
                    reviews_count = prev_summary.get("reviews_count")
                    rating = prev_summary.get("rating")
                    reviews_truncated = bool(prev_summary.get("reviews_truncated", False))

        # All-time completed orders count via paginated SellerAPI.orders_list (max 50 pages = 5,000 orders)
        completed_orders_total: int | None = 0
        orders_truncated = False
        ord_offset = 0
        ord_pages = 0
        ord_max_pages = 50
        try:
            for page_idx in range(ord_max_pages):
                ord_page = self.api.orders_list(limit=100, offset=ord_offset)
                if not isinstance(ord_page, dict):
                    break
                batch = ord_page.get("data") or []
                ord_pages += 1
                for item in batch:
                    if isinstance(item, dict) and str(item.get("status") or "").upper() == "COMPLETED":
                        completed_orders_total += 1
                has_more = bool(ord_page.get("hasMore"))
                if not has_more or not batch:
                    break
                if page_idx == ord_max_pages - 1 and has_more:
                    orders_truncated = True
                    break
                ord_offset += 100
        except Exception as exc:
            log.warning("get_profile_summary orders_list err (pages=%s): %s", ord_pages, exc)
            if prev_summary is not None and prev_summary.get("completed_orders_total") is not None:
                completed_orders_total = prev_summary.get("completed_orders_total")
                orders_truncated = bool(prev_summary.get("orders_truncated", False))
            elif ord_pages > 0:
                orders_truncated = True
            else:
                completed_orders_total = None

        # Balances (raw kopeks)
        rub_kopeks: int | None = None
        held_kopeks: int | None = None
        withdrawable_kopeks: int | None = None
        try:
            bal = self.get_balance_cached(ttl=60.0, force=force)
            if isinstance(bal, dict):
                if bal.get("rubBalance") is not None:
                    rub_kopeks = int(bal["rubBalance"])
                if bal.get("heldRubBalance") is not None:
                    held_kopeks = int(bal["heldRubBalance"])
                if bal.get("withdrawableRubBalance") is not None:
                    withdrawable_kopeks = int(bal["withdrawableRubBalance"])
        except Exception as exc:
            log.debug("get_profile_summary balance err: %s", exc)

        # Exchange rate USDT/RUB
        usdt_rub_rate: float | str | None = None
        try:
            ex = self.get_exchange_rate_cached(kind="usdt-rub-payout", ttl=300.0, force=force)
            if isinstance(ex, dict):
                for rk in ("course", "rate", "value", "price", "buyRate", "sellRate", "usdtRub"):
                    if ex.get(rk) is not None:
                        usdt_rub_rate = ex[rk]
                        break
        except Exception as exc:
            log.debug("get_profile_summary exchange_rate err: %s", exc)

        hold_schedule: dict[str, Any] | None = None
        get_holds = getattr(self, "get_hold_schedule", None)
        if callable(get_holds):
            try:
                hs = get_holds(ttl=min(ttl, HOLD_SCHEDULE_CACHE_TTL), force=force)
                if isinstance(hs, dict) and "available" in hs:
                    hold_schedule = hs
            except Exception as exc:
                log.debug("get_profile_summary hold_schedule err: %s", exc)

        fetched_at = time.monotonic()
        summary: dict[str, Any] = {
            "username": username,
            "public_id": public_id,
            "rating": rating,
            "reviews_count": reviews_count,
            "reviews_truncated": reviews_truncated,
            "completed_orders_total": completed_orders_total,
            "orders_truncated": orders_truncated,
            "avatar_url": avatar_url,
            "rub_kopeks": rub_kopeks,
            "held_kopeks": held_kopeks,
            "withdrawable_kopeks": withdrawable_kopeks,
            "usdt_rub_rate": usdt_rub_rate,
            "hold_schedule": hold_schedule,
            "fetched_at": fetched_at,
        }
        with self._cache_lock:
            self._profile_summary_cache = (fetched_at, dict(summary))
        return summary

    def get_hold_schedule(
        self,
        *,
        ttl: float = HOLD_SCHEDULE_CACHE_TTL,
        force: bool = False,
    ) -> dict[str, Any]:
        """Возвращает расписание разморозки холда с TTL-кешем и безопасной деградацией (никогда не бросает исключений)."""
        def _copy_schedule(payload: dict[str, Any]) -> dict[str, Any]:
            out = dict(payload)
            raw_items = out.get("items")
            out["items"] = [
                dict(it) if isinstance(it, dict) else it
                for it in raw_items
            ] if isinstance(raw_items, list) else []
            return out

        def _empty_schedule(source: str, error: str = "") -> dict[str, Any]:
            return {
                "available": False,
                "source": source,
                "server_now_ts": time.time(),
                "clock_offset_sec": 0.0,
                "items": [],
                "count": 0,
                "total_kopeks": 0,
                "total_rub": 0.0,
                "next_release_ts": None,
                "next_release_kopeks": 0,
                "fetched_at": time.monotonic(),
                "error": error,
            }

        web = getattr(self, "web", None)
        if web is None:
            return _empty_schedule("unavailable", "")

        now_mono = time.monotonic()
        cache_lock = getattr(self, "_cache_lock", None)
        eff_req_ttl = max(0.0, float(ttl))
        if not force:
            if cache_lock is not None:
                with cache_lock:
                    cached = getattr(self, "_hold_schedule_cache", None)
            else:
                cached = getattr(self, "_hold_schedule_cache", None)
            if cached is not None:
                cached_ts, stored_ttl, payload = cached
                if (now_mono - cached_ts) < min(eff_req_ttl, float(stored_ttl)):
                    return _copy_schedule(payload)

        try:
            data = web.get_wallet_holds()
            if not isinstance(data, dict) or "items" not in data:
                raise StarvellWebError(
                    "Некорректный формат ответа get_wallet_holds",
                    code=StarvellErrorCode.TRANSIENT,
                )
            result = _copy_schedule(data)
            result["available"] = bool(result.get("available", True))
            result.setdefault("source", "web_wallet")
            result["fetched_at"] = time.monotonic()
            result.setdefault("error", "")
            if cache_lock is not None:
                with cache_lock:
                    self._hold_schedule_cache = (result["fetched_at"], eff_req_ttl, _copy_schedule(result))
            else:
                self._hold_schedule_cache = (result["fetched_at"], eff_req_ttl, _copy_schedule(result))
            return result
        except StarvellWebError as exc:
            is_auth = (
                getattr(exc, "code", None) == StarvellErrorCode.AUTH_EXPIRED
                or getattr(exc, "http_status", None) in (401, 403)
                or getattr(exc, "status", None) in (401, 403)
            )
            src = "auth_expired" if is_auth else "error"
            code_val = getattr(getattr(exc, "code", None), "value", None) or str(getattr(exc, "code", "error"))
            err_msg = "auth_expired" if is_auth else f"web_error:{code_val}"
            log.debug("get_hold_schedule StarvellWebError (%s): %s", src, exc)
            err_res = _empty_schedule(src, err_msg)
            err_ttl = min(eff_req_ttl, HOLD_SCHEDULE_ERROR_TTL)
            if cache_lock is not None:
                with cache_lock:
                    self._hold_schedule_cache = (err_res["fetched_at"], err_ttl, _copy_schedule(err_res))
            else:
                self._hold_schedule_cache = (err_res["fetched_at"], err_ttl, _copy_schedule(err_res))
            return err_res
        except Exception as exc:
            log.debug("get_hold_schedule unexpected error: %s", exc)
            err_res = _empty_schedule("error", type(exc).__name__)
            err_ttl = min(eff_req_ttl, HOLD_SCHEDULE_ERROR_TTL)
            if cache_lock is not None:
                with cache_lock:
                    self._hold_schedule_cache = (err_res["fetched_at"], err_ttl, _copy_schedule(err_res))
            else:
                self._hold_schedule_cache = (err_res["fetched_at"], err_ttl, _copy_schedule(err_res))
            return err_res

    def get_profile_avatar(
        self,
        *,
        ttl: float = 300.0,
        force: bool = False,
        avatar_url: str | None = None,
    ) -> bytes | None:
        """Загружает и кеширует (300с) динамический аватар Starvell с защитой от SSRF."""
        now = time.monotonic()
        if not force:
            with self._cache_lock:
                cached = getattr(self, "_avatar_cache", None)
                if cached is not None:
                    cached_ts, cached_url, cached_bytes = cached
                    if (now - cached_ts) < ttl and (avatar_url is None or resolve_avatar_url(avatar_url) == cached_url):
                        return cached_bytes

        url = ""
        if avatar_url is not None:
            url = resolve_avatar_url(avatar_url)
        else:
            web_user: dict[str, Any] | None = None
            if self.web is not None:
                try:
                    wu = self.web.me()
                    if isinstance(wu, dict):
                        web_user = wu
                except Exception as exc:
                    log.debug("get_profile_avatar web.me() err: %s", exc)
            me_data: dict[str, Any] = dict(getattr(self, "me", None) or {})
            if force or not me_data:
                try:
                    fresh_me = self.api.me()
                    if isinstance(fresh_me, dict) and fresh_me:
                        me_data = dict(fresh_me)
                        self.me = dict(fresh_me)
                except Exception as exc:
                    log.debug("get_profile_avatar api.me() err: %s", exc)
            url = extract_avatar_url(web_user, me_data)

        if not url:
            with self._cache_lock:
                self._avatar_cache = (time.monotonic(), "", None)
            return None

        web_sess = getattr(self.web, "http", None) if self.web is not None else None
        img_bytes = fetch_avatar_image(url, session=web_sess, timeout=(5.0, 10.0))
        with self._cache_lock:
            self._avatar_cache = (time.monotonic(), url, img_bytes)
        return img_bytes

    def reload_credentials(
        self,
        api_key: str | None = None,
        session_cookie: str | None = None,
        sid_cookie: str | None = None,
    ) -> dict[str, Any]:
        """Валидирует новые учётные данные ДО подмены живых клиентов api/web."""
        result: dict[str, Any] = {
            "api_updated": False,
            "web_updated": False,
            "username": self.username,
            "public_id": self.public_id,
            "web_user": None,
        }

        new_api: SellerAPI | None = None
        new_me: dict[str, Any] | None = None
        if api_key is not None:
            clean_key = api_key.strip()
            if not clean_key:
                raise ValueError("Пустой STARVELL_API_KEY")
            candidate_api = SellerAPI(clean_key)
            try:
                new_me = candidate_api.me()
            except Exception:
                if hasattr(candidate_api, "close"):
                    try:
                        candidate_api.close()
                    except Exception:
                        pass
                raise
            new_api = candidate_api

        new_web: StarvellWeb | None = None
        web_user: dict[str, Any] | None = None
        if session_cookie is not None or sid_cookie is not None:
            cur_session = self.web.session_cookie if self.web else os.environ.get("STARVELL_SESSION", "")
            cur_sid = self.web.sid_cookie if self.web else os.environ.get("STARVELL_SID", "")
            cand_session = (session_cookie if session_cookie is not None else cur_session).strip()
            cand_sid = (sid_cookie if sid_cookie is not None else cur_sid).strip()
            candidate_web = StarvellWeb(session_cookie=cand_session, sid_cookie=cand_sid)
            try:
                web_user = candidate_web.me()
            except Exception:
                if hasattr(candidate_web, "close"):
                    try:
                        candidate_web.close()
                    except Exception:
                        pass
                raise
            new_web = candidate_web

        old_api: Any = None
        old_web: Any = None
        switched_account = False

        with self._cred_lock:
            old_public_id = self.public_id
            if new_api is not None and new_me is not None:
                old_api = self.api
                self.api = new_api
                self.account.api = new_api
                self.commissions.api = new_api
                self.public_id = new_me["publicId"]
                self.username = new_me["username"]
                if old_public_id and self.public_id != old_public_id:
                    switched_account = True
                with self._cache_lock:
                    self._balance_cache = None
                    self._rate_cache.clear()
                    self._chats_cache = None
                    self.account._last_sync_offers = []
                    self.account._last_sync_ts = 0.0
                    self._profile_summary_cache = None
                    self._avatar_cache = None
                    self._hold_schedule_cache = None
                if isinstance(new_me, dict):
                    self.me = dict(new_me)
                result["api_updated"] = True
                result["username"] = self.username
                result["public_id"] = self.public_id

            if new_web is not None:
                old_web = self.web
                self.web = new_web
                self.account.web = new_web
                self.commissions.web = new_web
                with self._cache_lock:
                    self.account._categories = None
                    self.account._categories_ts = 0.0
                    self.account._last_sync_ts = 0.0
                    self.account._last_sync_offers = []
                    self._profile_summary_cache = None
                    self._avatar_cache = None
                    self._hold_schedule_cache = None
                result["web_updated"] = True
                result["web_user"] = web_user

        if switched_account:
            log.warning(
                "смена аккаунта Starvell (%s -> %s): сбрасываю warmup_done для корректного прогрева",
                old_public_id,
                self.public_id,
            )
            self.store.set("warmup_done", "0")

        for old_client in (old_api, old_web):
            if old_client is not None and hasattr(old_client, "close"):
                try:
                    old_client.close()
                except Exception:
                    pass

        return result

    def scan_chats(self, limit: int = 50, ttl: float = 0.0, max_pages: int | None = None) -> list[dict]:
        if ttl > 0:
            now = time.monotonic()
            with self._cache_lock:
                if self._chats_cache is not None and now - self._chats_cache[0] < ttl:
                    return list(self._chats_cache[1])
        chats: list[dict] = []
        batch_rows: list[tuple[str, str, str, str, str]] = []
        offset = 0
        pages = 0
        step = max(1, min(int(limit or 50), 50))
        while offset <= 1200:
            page = self.api.chats_list(step, offset)
            data = page.get("data") or []
            chats.extend(data)
            for chat in data:
                peer = chat_peer(chat, self.public_id)
                if peer and chat.get("id"):
                    batch_rows.append((
                        str(chat["id"]),
                        str(peer.get("publicId") or ""),
                        str(peer.get("username") or ""),
                        _chat_last_msg_id(chat),
                        _chat_remote_updated_at(chat),
                    ))
            pages += 1
            if max_pages is not None and pages >= max_pages:
                break
            if not page.get("hasMore"):
                break
            offset += step
        if batch_rows:
            self.store.save_chats_batch(batch_rows)
        with self._cache_lock:
            self._chats_cache = (time.monotonic(), list(chats))
        return chats

    def find_chat_by_buyer(self, buyer_public_id: str) -> str | None:
        if not buyer_public_id:
            return None
        return self.store.chat_by_peer(buyer_public_id) or self._find_chat(lambda peer: peer.get("publicId") == buyer_public_id)

    def find_chat_by_username(self, username: str) -> str | None:
        if not username:
            return None
        return self._find_chat(lambda peer: peer.get("username", "").lower() == username.lower())

    def _find_chat(self, predicate) -> str | None:
        for chat in self.scan_chats(ttl=5.0):
            peer = chat_peer(chat, self.public_id)
            if peer and predicate(peer):
                self.store.save_chat(
                    chat["id"],
                    peer.get("publicId", ""),
                    peer.get("username", ""),
                    last_msg_id=_chat_last_msg_id(chat),
                    remote_updated_at=_chat_remote_updated_at(chat),
                )
                return chat["id"]

        # Fresh top-page lookup fallback for brand-new buyers not yet in 5s cache
        try:
            fresh = self.api.chats_list(50, 0).get("data") or []
        except (SellerApiError, requests.RequestException) as exc:
            log.debug("_find_chat fresh top-page fallback error: %s", exc)
            return None

        for chat in fresh:
            peer = chat_peer(chat, self.public_id)
            if peer and predicate(peer):
                self.store.save_chat(
                    chat["id"],
                    peer.get("publicId", ""),
                    peer.get("username", ""),
                    last_msg_id=_chat_last_msg_id(chat),
                    remote_updated_at=_chat_remote_updated_at(chat),
                )
                return chat["id"]
        return None

    def resolve_chat(self, chat_id: Any, author: Any = None) -> str:
        cid = str(chat_id or "")
        if UUID_RE.match(cid):
            return cid
        if author:
            found = self.find_chat_by_username(str(author))
            if found:
                return found
        raise ValueError(f"не удалось определить чат Starvell: chat_id={chat_id!r}, author={author!r}")

    @staticmethod
    def _extract_sent_msg_id(api_response: Any) -> str:
        if not isinstance(api_response, dict):
            return ""
        for key in ("id", "messageId", "message_id"):
            val = api_response.get(key)
            if val is not None and str(val).strip():
                return str(val).strip()
        for nested_key in ("data", "message"):
            nested = api_response.get(nested_key)
            if isinstance(nested, dict):
                for key in ("id", "messageId", "message_id"):
                    val = nested.get(key)
                    if val is not None and str(val).strip():
                        return str(val).strip()
        return ""

    @staticmethod
    def _norm_sent_text(text: Any) -> str:
        return " ".join(str(text or "").split())

    def _prune_sent_trackers_locked(self, now_mono: float) -> None:
        origins = getattr(self, "_sent_msg_origins", None)
        if origins is not None:
            while origins:
                k, (ts, _) = next(iter(origins.items()))
                if now_mono - ts > 600.0 or len(origins) > 512:
                    origins.popitem(last=False)
                else:
                    break
        sigs = getattr(self, "_sent_text_sigs", None)
        if sigs is not None:
            expired_keys: list[tuple[str, str]] = []
            for k, entries in list(sigs.items()):
                fresh = [(ts, s) for ts, s in entries if now_mono - ts <= 45.0]
                if fresh:
                    sigs[k] = fresh
                else:
                    expired_keys.append(k)
            for k in expired_keys:
                sigs.pop(k, None)
            while len(sigs) > 256:
                sigs.popitem(last=False)

    def record_outgoing_message(
        self,
        chat_id: str,
        text: str,
        *,
        source: str = "bot",
        api_response: Any = None,
        images: list[str] | None = None,
    ) -> str:
        cid = str(chat_id or "").strip()
        src = str(source or "bot").strip().lower() or "bot"
        mid = self._extract_sent_msg_id(api_response)
        now_mono = time.monotonic()
        norm = self._norm_sent_text(text)

        cache_lock = getattr(self, "_cache_lock", None)
        if cache_lock is not None:
            with cache_lock:
                if not hasattr(self, "_sent_msg_origins"):
                    self._sent_msg_origins = OrderedDict()
                if not hasattr(self, "_sent_text_sigs"):
                    self._sent_text_sigs = OrderedDict()
                self._prune_sent_trackers_locked(now_mono)
                if mid:
                    self._sent_msg_origins[mid] = (now_mono, src)
                    self._sent_msg_origins.move_to_end(mid)
                    while len(self._sent_msg_origins) > 512:
                        self._sent_msg_origins.popitem(last=False)
                if cid and norm:
                    sig = (cid, norm)
                    bucket = [
                        (ts, s)
                        for ts, s in self._sent_text_sigs.get(sig, [])
                        if now_mono - ts <= 45.0
                    ]
                    bucket.append((now_mono, src))
                    self._sent_text_sigs[sig] = bucket[-16:]
                    self._sent_text_sigs.move_to_end(sig)
                    while len(self._sent_text_sigs) > 256:
                        self._sent_text_sigs.popitem(last=False)

        store = getattr(self, "store", None)
        if mid and cid and store is not None and hasattr(store, "record_chat_message"):
            try:
                store.record_chat_message(
                    mid,
                    cid,
                    author_id=str(getattr(self, "public_id", "") or ""),
                    author_name=str(getattr(self, "username", "") or ""),
                    direction="out",
                    source=src,
                    content=str(text or ""),
                    images=images,
                    created_ts=int(time.time()),
                )
            except Exception as exc:
                log.debug("record_outgoing_message store err: %s", exc)
        return mid

    def consume_sent_origin(self, mid: str, chat_id: str, content: str) -> str | None:
        now_mono = time.monotonic()
        mid_s = str(mid or "").strip()
        cid = str(chat_id or "").strip()
        norm = self._norm_sent_text(content)
        cache_lock = getattr(self, "_cache_lock", None)
        if cache_lock is None:
            return None
        with cache_lock:
            self._prune_sent_trackers_locked(now_mono)
            origins = getattr(self, "_sent_msg_origins", None)
            sigs = getattr(self, "_sent_text_sigs", None)
            if mid_s and origins is not None and mid_s in origins:
                _, src = origins.pop(mid_s)
                if cid and norm and sigs is not None and (cid, norm) in sigs:
                    bucket = sigs.get((cid, norm), [])
                    for idx, (_, b_src) in enumerate(bucket):
                        if b_src == src:
                            bucket.pop(idx)
                            break
                    if not bucket:
                        sigs.pop((cid, norm), None)
                return src
            if cid and norm and sigs is not None and (cid, norm) in sigs:
                bucket = sigs.get((cid, norm), [])
                if bucket:
                    _, src = bucket.pop(0)
                    if not bucket:
                        sigs.pop((cid, norm), None)
                    return src
        return None

    def send_message(self, chat_id: Any, text: str, author: Any = None, **kwargs) -> dict:
        _source = str(kwargs.pop("_source", "bot") or "bot").strip().lower() or "bot"
        cid = self.resolve_chat(chat_id, author)
        res = self.api.send_message(cid, text)
        mid = self.record_outgoing_message(cid, text, source=_source, api_response=res)
        if _source == "bot":
            tg_ui = getattr(self, "tg_ui", None)
            if tg_ui is not None and hasattr(tg_ui, "notify_outgoing_message"):
                peer_username = str(author or "").strip()
                if not peer_username:
                    store = getattr(self, "store", None)
                    if store is not None and hasattr(store, "chat_info"):
                        try:
                            info = store.chat_info(cid)
                            if isinstance(info, dict):
                                peer_username = str(info.get("peer_username") or "").strip()
                        except Exception:
                            pass
                msg = Message(
                    id=mid,
                    chat_id=cid,
                    author=str(getattr(self, "username", "") or ""),
                    author_id=str(getattr(self, "public_id", "") or ""),
                    text=str(text or ""),
                    type=MessageTypes.NON_SYSTEM,
                    images=[],
                    is_outgoing=True,
                    source="bot",
                    peer_username=peer_username,
                    created_ts=int(time.time()),
                )
                try:
                    tg_ui.notify_outgoing_message(msg)
                except Exception as exc:
                    log.debug("notify_outgoing_message(bot, %s) err: %s", cid, exc)
        return res

    def deliver(self, chat_id: Any, text: str, order_id: str | None = None, author: Any = None) -> dict:
        result = self.send_message(chat_id, text, author)
        res = dict(result) if isinstance(result, dict) else {"message": result}
        if order_id:
            try:
                self.api.mark_seller_completed(order_id)
                res["completed"] = True
            except Exception as exc:
                log.warning("не удалось отметить заказ %s выполненным: %s", order_id, exc)
                res["completed"] = False
                res["complete_error"] = str(exc)
        return res

    def sync_offer(self, offer_id: str) -> None:
        row = self.store.offer(offer_id)
        if not row:
            raise LookupError(f"лот {offer_id} не привязан")
        self.api.offer_partial_update(
            offer_id,
            price=rub_str(kopeks_to_rub(row["price_kopeks"])),
            availability=row.get("availability"),
            isActive=bool(row.get("is_active", True)),
        )
        if self.web and hasattr(self.web, "invalidate_offers_cache"):
            try:
                self.web.invalidate_offers_cache()
            except Exception as exc:
                log.debug("sync_offer(%s) invalidate_offers_cache err: %s", offer_id, exc)

    def add_telegram_commands(self, plugin_uuid: str, commands: list[tuple[str, str, bool]] | Any = None, *args, **kwargs):
        if isinstance(commands, dict):
            entries: list[tuple[Any, Any, bool]] = [(k, v, True) for k, v in commands.items()]
        elif isinstance(commands, (list, tuple)):
            entries = []
            for item in commands:
                if isinstance(item, (tuple, list)) and len(item) >= 2:
                    add_to_menu = bool(item[2]) if len(item) >= 3 else True
                    entries.append((item[0], item[1], add_to_menu))
        else:
            return

        key = str(plugin_uuid or "")
        bucket = self.plugin_commands.setdefault(key, [])
        existing = {str(c).lstrip("/").strip().lower() for c, _ in bucket}
        menu_bucket = self.plugin_menu_commands.setdefault(key, [])
        existing_menu = {str(c).lstrip("/").strip().lower() for c, _ in menu_bucket}

        tg_cmds = getattr(self.telegram, "commands", None)
        hidden_cmds = getattr(self.telegram, "hidden_commands", None)
        if not isinstance(hidden_cmds, set):
            hidden_cmds = set()
            try:
                self.telegram.hidden_commands = hidden_cmds
            except Exception:
                pass

        for cmd_raw, desc_raw, add_to_menu in entries:
            cmd_norm = str(cmd_raw or "").lstrip("/").strip().lower()
            if not cmd_norm or not re.fullmatch(r"[a-z0-9_]{1,32}", cmd_norm):
                continue
            desc = str(desc_raw or "").strip()

            if cmd_norm not in existing:
                existing.add(cmd_norm)
                bucket.append((cmd_norm, desc))

            if add_to_menu:
                if isinstance(tg_cmds, dict):
                    existing_desc = None
                    legacy_keys = [
                        k for k in list(tg_cmds.keys())
                        if str(k or "").lstrip("/").strip().lower() == cmd_norm
                    ]
                    for lk in legacy_keys:
                        if existing_desc is None:
                            existing_desc = tg_cmds.get(lk)
                        if lk != cmd_norm:
                            tg_cmds.pop(lk, None)
                    if cmd_norm not in tg_cmds:
                        tg_cmds[cmd_norm] = existing_desc if existing_desc is not None else desc
                if cmd_norm not in existing_menu:
                    existing_menu.add(cmd_norm)
                    menu_bucket.append((cmd_norm, desc))
            else:
                if not (
                    isinstance(tg_cmds, dict)
                    and any(str(k or "").lstrip("/").strip().lower() == cmd_norm for k in tg_cmds)
                ):
                    hidden_cmds.add(cmd_norm)

    def clear_plugin_commands(self, plugin_uuid: str) -> None:
        key = str(plugin_uuid or "")
        removed_all = self.plugin_commands.pop(key, [])
        removed_menu = self.plugin_menu_commands.pop(key, [])

        still_menu = {
            str(c).lstrip("/").strip().lower()
            for cmds in self.plugin_menu_commands.values()
            for c, _ in cmds
        }
        tg_cmds = getattr(self.telegram, "commands", None)
        if isinstance(tg_cmds, dict):
            removed_menu_names = {str(c).lstrip("/").strip().lower() for c, _ in removed_menu}
            for k in list(tg_cmds.keys()):
                norm_k = str(k or "").lstrip("/").strip().lower()
                if norm_k in removed_menu_names and norm_k not in still_menu:
                    tg_cmds.pop(k, None)

        hidden_cmds = getattr(self.telegram, "hidden_commands", None)
        if isinstance(hidden_cmds, set):
            still_hidden = {
                str(c).lstrip("/").strip().lower()
                for cmds in self.plugin_commands.values()
                for c, _ in cmds
            } - still_menu
            for c, _ in removed_all:
                norm_c = str(c).lstrip("/").strip().lower()
                if norm_c not in still_hidden:
                    hidden_cmds.discard(norm_c)

    def add_plugin_commands(self, *args, **kwargs):
        return None

    def register_chat_busy_checker(self, fn: Callable[[str], bool]) -> None:
        if callable(fn) and fn not in self._chat_busy_checkers:
            self._chat_busy_checkers.append(fn)

    def is_chat_handled_by_plugin(self, chat_id: str) -> bool:
        cid = str(chat_id or "").strip()
        if not cid:
            return False
        for fn in list(self._chat_busy_checkers):
            try:
                if fn(cid):
                    return True
            except Exception as exc:
                log.debug("chat_busy_checker error: %s", exc)
        return False

    def load_plugins(self) -> list[str]:
        return self.host.load_all()

    def start(self, interval: float = 10.0, once: bool = False) -> None:
        self._stop_event.clear()
        self._stopped = False
        if hasattr(self.host, "_shutdown"):
            self.host._shutdown = False
        self.host.async_dispatch = not once
        self.tg_ui = StarvellTGControl(self)
        if self.telegram.enabled:
            self.tg_ui.register()
        self.load_plugins()
        self.host.init()
        if self.telegram.enabled:
            if self.tg_ui.set_bot_commands() is False:
                log.error(
                    "Telegram-бот отключён из-за недействительного TG_BOT_TOKEN. "
                    "Проверьте токен от @BotFather в .env и перезапустите бота."
                )
                self.telegram.enabled = False
                self.MAIN_CFG.setdefault("Telegram", {})["enabled"] = "0"
        if not once:
            self.tg_ui.start_background_tasks()
            if self.telegram.enabled:
                self.telegram.start_polling_background()
        self.host.dispatch("BIND_TO_POST_START", sync=True)
        Runtime(self, self.host, interval).run(once=once)

    def stop(self) -> None:
        stop_lock = getattr(self, "_stop_lock", None)
        if stop_lock is not None:
            with stop_lock:
                if self._stopped:
                    return
                self._stopped = True
        else:
            if self._stopped:
                return
            self._stopped = True
        self._stop_event.set()

        for fn in list(self.stop_handlers):
            if callable(fn):
                try:
                    fn(self)
                except Exception as exc:
                    log.warning("stop_handler error: %s", exc)

        try:
            self.host.delete_all()
        except Exception as exc:
            log.warning("host.delete_all error: %s", exc)
        self.host.shutdown()

        tg_ui = getattr(self, "tg_ui", None)
        if tg_ui is not None and hasattr(tg_ui, "stop_background_tasks"):
            try:
                tg_ui.stop_background_tasks()
            except Exception as exc:
                log.warning("tg_ui.stop_background_tasks error: %s", exc)

        if hasattr(self.telegram, "stop_polling"):
            try:
                self.telegram.stop_polling()
            except Exception as exc:
                log.warning("telegram.stop_polling error: %s", exc)

        for client in (self.api, self.web):
            if client is not None and hasattr(client, "close"):
                try:
                    client.close()
                except Exception:
                    pass

        if hasattr(self.store, "close"):
            try:
                self.store.close()
            except Exception:
                pass

    def request_restart(self) -> None:
        """Корректно завершает подсистемы и перезапускает текущий процесс."""
        log.info("запрошен перезапуск Starvell Cardinal...")
        self.stop()
        restart_current_process()


class Runtime:
    def __init__(self, cardinal: StarvellCardinal, host: PluginHost, interval: float = 10.0):
        self.cardinal = cardinal
        self.host = host
        self.interval = max(1.0, float(interval))
        self._stop_event = getattr(cardinal, "_stop_event", threading.Event())
        self._feature_exec_lock = threading.Lock()
        self._feature_executor: ThreadPoolExecutor | None = None
        self._feature_timeout: float = 15.0

    def _run_feature_bounded(self, label: str, fn: Callable[[], Any], *, timeout: float | None = None) -> tuple[bool, Any]:
        """Выполняет обработчик CoreFeatures с ограничением времени, чтобы не блокировать опрос."""
        if not getattr(self.host, "async_dispatch", True):
            return True, fn()
        wait_sec = self._feature_timeout if timeout is None else max(0.1, float(timeout))
        with self._feature_exec_lock:
            if self._feature_executor is None:
                self._feature_executor = ThreadPoolExecutor(max_workers=6, thread_name_prefix="sv-features")
            ex = self._feature_executor
        fut = ex.submit(fn)
        try:
            return True, fut.result(timeout=wait_sec)
        except FuturesTimeoutError:
            log.warning("%s превысил таймаут %.1fs — продолжаем цикл опроса", label, wait_sec)
            return False, None

    def _shutdown_feature_executor(self) -> None:
        with self._feature_exec_lock:
            ex = self._feature_executor
            self._feature_executor = None
        if ex is not None:
            try:
                ex.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass

    def warmup(self) -> bool:
        if self.cardinal.store.get("warmup_done") == "1":
            return False

        # 1. Paginate all pre-existing orders so none are replayed
        total_orders = 0
        offset = 0
        try:
            while offset <= 2000:
                page = self.cardinal.api.orders_list(limit=100, offset=offset)
                orders = page.get("data") or []
                for item in orders:
                    oid = item.get("id")
                    if oid:
                        self.cardinal.store.mark_order_seen(oid, status=str(item.get("status") or "CREATED"))
                        if hasattr(self.cardinal, "_record_order_meta"):
                            self.cardinal._record_order_meta(order_from_api(item))
                        total_orders += 1
                if not page.get("hasMore") or not orders:
                    break
                offset += 100
        except Exception as exc:
            log.warning("прогрев заказов пропущен из-за ошибки API/сети: %s", exc)

        # 2. Persist warmup timestamp before/during chat warmup to prevent historical replay storm
        self.cardinal.store.set("warmup_ts", str(int(time.time())))

        # 3. Record all chat watermarks and mark unread messages in chronological (reversed) order
        try:
            chats = self.cardinal.scan_chats()
        except Exception as exc:
            log.warning("прогрев чатов пропущен из-за ошибки API/сети: %s", exc)
            chats = []
        for chat in chats:
            if int(chat.get("unreadMessageCount") or 0) <= 0:
                continue
            try:
                msgs = self.cardinal.api.messages_list(chat["id"], 50).get("data") or []
            except (SellerApiError, requests.RequestException) as exc:
                log.warning("прогрев сообщений чата %s пропущен: %s", chat.get("id"), exc)
                continue
            for raw in reversed(msgs):
                if raw.get("id"):
                    self.cardinal.store.mark_message_seen(raw["id"], chat["id"])

        # 4. Paginate pre-existing reviews
        try:
            rev_offset = 0
            for _ in range(5):
                rev_page = self.cardinal.api.reviews_list(limit=30, offset=rev_offset)
                reviews = rev_page.get("data") or []
                for raw in reviews:
                    rid = str(raw.get("id") or raw.get("publicId") or "").strip()
                    if rid:
                        self.cardinal.store.mark_review_seen(rid)
                if not rev_page.get("hasMore") or not reviews:
                    break
                rev_offset += len(reviews)
        except Exception as exc:
            log.warning("прогрев отзывов пропущен: %s", exc)

        self.cardinal.store.set("warmup_done", "1")
        log.info("прогрев: %s заказов в истории помечены прочитанными", total_orders)
        return True

    def poll_orders(self) -> int:
        all_items: list[dict] = []
        offset = 0
        while offset <= 2000:
            page = self.cardinal.api.orders_list(limit=100, offset=offset)
            batch = page.get("data") or []
            if not batch:
                break
            all_items.extend(batch)

            # Stop early when an entire page contains only already-seen orders with unchanged statuses
            page_has_new_or_changed = False
            for item in batch:
                oid = item.get("id")
                if not oid:
                    continue
                if not self.cardinal.store.is_order_seen(oid):
                    page_has_new_or_changed = True
                    break
                old_st = self.cardinal.store.get_order_status(oid)
                new_st = str(item.get("status") or "")
                if new_st and old_st and new_st != old_st:
                    page_has_new_or_changed = True
                    break
            if not page_has_new_or_changed or not page.get("hasMore"):
                break
            offset += 100

        dispatched = 0
        for item in reversed(all_items):
            oid = item.get("id")
            if not oid:
                continue
            status = str(item.get("status") or "")

            if self.cardinal.store.is_order_seen(oid):
                old_status = self.cardinal.store.get_order_status(oid)
                if status and old_status and status != old_status:
                    self.cardinal.store.update_order_status(oid, status)
                    order = order_from_api(item)
                    order.chat_id = self.cardinal.find_chat_by_buyer(order.buyer_id)
                    if hasattr(self.cardinal, "_record_order_meta"):
                        self.cardinal._record_order_meta(order, fallback_status=status)
                    log.info("статус заказа %s изменён: %s -> %s", oid, old_status, status)
                    self.host.dispatch(
                        "BIND_TO_ORDER_STATUS_CHANGED",
                        OrderStatusChangedEvent(order, old_status=old_status, new_status=status),
                    )
                continue

            if status != "CREATED":
                if hasattr(self.cardinal, "_record_order_meta"):
                    self.cardinal._record_order_meta(order_from_api(item), fallback_status=status or "UNKNOWN")
                self.cardinal.store.mark_order_seen(oid, status=status or "UNKNOWN")
                continue

            # Fetch full order details BEFORE marking seen so transient API/network errors retry next tick
            try:
                full = self.cardinal.api.order(oid)
            except (SellerApiError, requests.RequestException) as exc:
                log.warning("заказ %s не получен (повторим на следующем тике): %s", oid, exc)
                continue

            final_status = str((full or {}).get("status") or status or "CREATED")
            if not self.cardinal.store.mark_order_seen(oid, status=final_status):
                continue
            if final_status != "CREATED":
                if hasattr(self.cardinal, "_record_order_meta"):
                    self.cardinal._record_order_meta(order_from_api(item, full), fallback_status=final_status)
                log.info("заказ %s уже в статусе %s до обработки — пропускаем BIND_TO_NEW_ORDER", oid, final_status)
                continue

            order = order_from_api(item, full)
            order.chat_id = self.cardinal.find_chat_by_buyer(order.buyer_id)
            if not order.chat_id and order.buyer_id:
                time.sleep(0.8)
                order.chat_id = self.cardinal.find_chat_by_buyer(order.buyer_id)
            if not order.chat_id and order.buyer_username:
                order.chat_id = self.cardinal.find_chat_by_username(order.buyer_username)
            if hasattr(self.cardinal, "_record_order_meta"):
                self.cardinal._record_order_meta(order, fallback_status=final_status)
            try:
                is_bl_fn = getattr(self.cardinal.store, "is_blacklisted", None)
                if callable(is_bl_fn):
                    order.is_blacklisted = bool(
                        is_bl_fn(
                            str(getattr(order, "buyer_id", "") or "").strip(),
                            str(getattr(order, "buyer_username", "") or ""),
                        )
                    )
            except Exception as exc:
                log.debug("pre-dispatch blacklist check(%s) error: %s", order.id, exc)
            log.info("новый заказ %s (%s x%s, %s ₽)", order.id, order.title, order.amount, order.price)
            dispatched += self.host.dispatch("BIND_TO_NEW_ORDER", NewOrderEvent(order))
            try:
                self._run_feature_bounded(
                    f"features.handle_order({order.id})",
                    lambda _o=order: self.cardinal.features.handle_order(_o),
                )
            except Exception as exc:
                log.error("features.handle_order(%s) error: %s", order.id, exc)
                self.cardinal.features.notify_error("features.order", exc)
        return dispatched

    def poll_messages(self) -> int:
        dispatched = 0
        # Scan recent chat pages (capped at 2 pages per normal tick; stops early when watermarks match)
        recent_chats: list[dict] = []
        offset = 0
        max_pages = 2
        prev_watermarks: dict[str, tuple[str, str]] = {}

        for _ in range(max_pages):
            try:
                page = self.cardinal.api.chats_list(50, offset)
            except (SellerApiError, requests.RequestException) as exc:
                log.warning("список чатов не получен (offset=%s): %s", offset, exc)
                break
            batch = page.get("data") or []
            if not batch:
                break
            cids = [str(c.get("id") or "") for c in batch if c.get("id")]
            wm = self.cardinal.store.chat_watermarks(cids)
            prev_watermarks.update(wm)
            recent_chats.extend(batch)

            page_changed = False
            for c in batch:
                cid = str(c.get("id") or "")
                unread = int(c.get("unreadMessageCount") or 0)
                if unread > 0:
                    page_changed = True
                    break
                old_lmid, old_upd = wm.get(cid, ("", ""))
                rem_lmid = _chat_last_msg_id(c)
                rem_upd = _chat_remote_updated_at(c)
                if (rem_lmid and rem_lmid != old_lmid) or (rem_upd and old_upd and rem_upd != old_upd):
                    page_changed = True
                    break
            if not page_changed or not page.get("hasMore"):
                break
            offset += 50

        if not recent_chats:
            return 0

        # Save idle chats immediately; defer watermark persistence for active chats until
        # messages_list() succeeds so failed fetches retry cleanly on the next poll tick.
        idle_rows: list[tuple[str, str, str, str, str]] = []
        active_chats: list[tuple[dict, dict | None, str, str, int]] = []
        for chat in recent_chats:
            cid = str(chat.get("id") or "")
            if not cid:
                continue
            peer = chat_peer(chat, self.cardinal.public_id)
            unread = int(chat.get("unreadMessageCount") or 0)
            old_lmid, old_upd = prev_watermarks.get(cid, ("", ""))
            rem_lmid = _chat_last_msg_id(chat)
            rem_upd = _chat_remote_updated_at(chat)

            has_new_activity = (
                unread > 0
                or (bool(rem_lmid) and rem_lmid != old_lmid)
                or (bool(rem_upd) and bool(old_upd) and rem_upd != old_upd)
            )
            if has_new_activity:
                active_chats.append((chat, peer, rem_lmid, rem_upd, unread))
            elif peer:
                idle_rows.append((
                    cid,
                    str(peer.get("publicId") or ""),
                    str(peer.get("username") or ""),
                    rem_lmid,
                    rem_upd,
                ))
        if idle_rows:
            self.cardinal.store.save_chats_batch(idle_rows)
        with self.cardinal._cache_lock:
            self.cardinal._chats_cache = (time.monotonic(), list(recent_chats))

        warmup_ts = 0
        try:
            warmup_ts = int(self.cardinal.store.get("warmup_ts") or "0")
        except ValueError:
            warmup_ts = 0

        for chat, peer, rem_lmid, rem_upd, unread in active_chats:
            cid = str(chat.get("id") or "")
            after = self.cardinal.store.last_message_id(cid)
            fetched_pages: list[list[dict]] = []
            cursor = after
            fetch_ok = True
            for _ in range(5):
                try:
                    page = self.cardinal.api.messages_list(cid, 50, after_id=cursor)
                except (SellerApiError, requests.RequestException) as exc:
                    log.warning("сообщения чата %s не получены: %s", cid, exc)
                    fetch_ok = False
                    break
                data = page.get("data") or []
                if not data:
                    break
                fetched_pages.append(data)
                if not page.get("hasMore"):
                    break
                next_cursor = str(data[0].get("id") or "")
                if not next_cursor or next_cursor == cursor:
                    break
                cursor = next_cursor

            if not fetch_ok:
                continue

            # Persist updated watermark only after messages_list succeeds for this chat
            self.cardinal.store.save_chats_batch([(
                cid,
                str((peer or {}).get("publicId") or ""),
                str((peer or {}).get("username") or ""),
                rem_lmid,
                rem_upd,
            )])

            if not fetched_pages:
                continue

            # Chronological order (oldest -> newest) across single or multiple pages
            page_ordered: list[dict] = []
            seen_mids: set[str] = set()
            for p_data in fetched_pages:
                for raw in reversed(p_data):
                    mid = str(raw.get("id") or "")
                    if mid:
                        if mid in seen_mids:
                            continue
                        seen_mids.add(mid)
                    page_ordered.append(raw)

            if len(fetched_pages) > 1:
                parsed_ts = [_parse_iso_ts_float(m.get("createdAt")) for m in page_ordered]
                if all(ts is not None for ts in parsed_ts):
                    ordered_msgs = [
                        m for _, _, m in sorted(
                            ((ts, idx, m) for idx, (ts, m) in enumerate(zip(parsed_ts, page_ordered))),
                            key=lambda item: (item[0], item[1]),
                        )
                    ]
                else:
                    ordered_msgs = page_ordered
            else:
                ordered_msgs = page_ordered

            # When after is None (previously-read chat), prevent 50-message historical replay storm
            unparseable_cutoff = 0
            if after is None:
                has_any_ts = any(_parse_iso_ts(m.get("createdAt")) is not None for m in ordered_msgs)
                if not has_any_ts:
                    keep_n = max(1, unread)
                    unparseable_cutoff = max(0, len(ordered_msgs) - keep_n)

            for idx, raw in enumerate(ordered_msgs):
                mid = raw.get("id")
                if not mid:
                    continue
                author = raw.get("authorPublicId")
                if author == self.cardinal.public_id:
                    if after is None:
                        msg_ts = _parse_iso_ts(raw.get("createdAt"))
                        if msg_ts is not None:
                            if warmup_ts > 0 and msg_ts < warmup_ts:
                                self.cardinal.store.mark_message_seen(mid, cid)
                                continue
                        elif idx < unparseable_cutoff:
                            self.cardinal.store.mark_message_seen(mid, cid)
                            continue
                    if not self.cardinal.store.mark_message_seen(mid, cid):
                        continue
                    content = str(raw.get("content") or "")
                    consume_fn = getattr(self.cardinal, "consume_sent_origin", None)
                    origin = consume_fn(mid, cid, content) if callable(consume_fn) else None
                    message = message_from_api(raw, chat, peer, self.cardinal.public_id)
                    message.source = origin or "web"
                    if hasattr(self.cardinal.store, "record_chat_message"):
                        try:
                            self.cardinal.store.record_chat_message(
                                message.id or str(mid),
                                cid,
                                author_id=message.author_id,
                                author_name=message.author or str(getattr(self.cardinal, "username", "") or ""),
                                direction="out",
                                source=message.source,
                                content=message.text,
                                images=message.images,
                                created_ts=message.created_ts,
                            )
                        except Exception as exc:
                            log.debug("record_chat_message(out, %s) err: %s", cid, exc)
                    # CRITICAL: NEVER dispatch BIND_TO_NEW_MESSAGE or features.handle_message for outgoing messages.
                    if origin is None:
                        tg_ui = getattr(self.cardinal, "tg_ui", None)
                        if tg_ui is not None and hasattr(tg_ui, "notify_outgoing_message"):
                            try:
                                self._run_feature_bounded(
                                    f"tg_ui.notify_outgoing_message({cid})",
                                    lambda _m=message, _c=chat: tg_ui.notify_outgoing_message(_m, chat=_c),
                                )
                            except Exception as exc:
                                log.warning("tg_ui.notify_outgoing_message(%s) error: %s", cid, exc)
                    continue

                if after is None:
                    msg_ts = _parse_iso_ts(raw.get("createdAt"))
                    if msg_ts is not None:
                        if warmup_ts > 0 and msg_ts < warmup_ts:
                            self.cardinal.store.mark_message_seen(mid, cid)
                            continue
                    elif idx < unparseable_cutoff:
                        self.cardinal.store.mark_message_seen(mid, cid)
                        continue

                if not self.cardinal.store.mark_message_seen(mid, cid):
                    continue
                message = message_from_api(raw, chat, peer, self.cardinal.public_id)
                if hasattr(self.cardinal.store, "record_chat_message"):
                    try:
                        self.cardinal.store.record_chat_message(
                            message.id or str(mid),
                            cid,
                            author_id=message.author_id,
                            author_name=message.author,
                            direction="in",
                            source=message.source,
                            content=message.text,
                            images=message.images,
                            created_ts=message.created_ts,
                        )
                    except Exception as exc:
                        log.debug("record_chat_message(in, %s) err: %s", cid, exc)
                log.info("сообщение в %s от %s: %s", cid, message.author or message.author_id, message.text[:60])
                dispatched += self.host.dispatch("BIND_TO_NEW_MESSAGE", NewMessageEvent(message))
                try:
                    self._run_feature_bounded(
                        f"features.handle_message({cid})",
                        lambda _m=message, _c=chat: self.cardinal.features.handle_message(_m, chat=_c),
                    )
                except Exception as exc:
                    log.error("features.handle_message(%s) error: %s", cid, exc)
                    self.cardinal.features.notify_error("features.message", exc)
        return dispatched

    def poll_reviews(self) -> int:
        all_reviews: list[dict] = []
        offset = 0
        for _ in range(3):
            try:
                page = self.cardinal.api.reviews_list(limit=30, offset=offset)
            except (SellerApiError, requests.RequestException) as exc:
                log.warning("отзывы не получены: %s", exc)
                break
            batch = page.get("data") or []
            if not batch:
                break
            all_reviews.extend(batch)
            page_has_unseen = False
            for raw in batch:
                if not isinstance(raw, dict):
                    continue
                rid = str(raw.get("id") or raw.get("publicId") or "").strip()
                if rid and not self.cardinal.store.is_review_seen(rid):
                    page_has_unseen = True
                    break
            if not page_has_unseen or not page.get("hasMore"):
                break
            offset += len(batch)

        count = 0
        for raw in reversed(all_reviews):
            rid = str(raw.get("id") or raw.get("publicId") or "").strip()
            if not rid or self.cardinal.store.is_review_seen(rid):
                continue
            try:
                completed, ok = self._run_feature_bounded(
                    f"features.handle_review({rid})",
                    lambda _r=raw: self.cardinal.features.handle_review(_r),
                )
                if not completed:
                    continue
            except Exception as exc:
                log.error("features.handle_review(%s) error: %s", rid, exc)
                self.cardinal.features.notify_error("features.review", exc)
                continue
            if ok is False:
                # Transient review reply failure: do not mark seen so next tick retries
                continue
            self.cardinal.store.mark_review_seen(rid)
            count += 1
        return count

    def poll_once(self) -> tuple[int, int]:
        t0 = time.monotonic()
        orders = self.poll_orders()
        messages = self.poll_messages()
        self.poll_reviews()
        self.cardinal.last_poll_ms = round((time.monotonic() - t0) * 1000.0, 1)
        return orders, messages

    def run(self, once: bool = False) -> None:
        try:
            try:
                warmed = self.warmup()
            except Exception as exc:
                log.warning("стартовый прогрев пропущен из-за ошибки: %s", exc)
                warmed = False
            if not warmed and hasattr(self.cardinal, "sync_orders_history"):
                try:
                    self.cardinal.sync_orders_history(
                        max_pages=3,
                        force=True,
                        stop_before_ts=int(time.time()) - 8 * 86400,
                    )
                except Exception as exc:
                    log.warning("стартовая синхронизация заказов пропущена: %s", exc)
            while not self._stop_event.is_set():
                try:
                    orders, messages = self.poll_once()
                    if orders or messages:
                        log.info("обработано: %s заказов, %s сообщений", orders, messages)
                except KeyboardInterrupt:
                    raise
                except Exception as exc:
                    log.error("ошибка опроса:\n%s", traceback.format_exc())
                    self.cardinal.features.notify_error("runtime.poll", exc)
                if once:
                    return
                self._stop_event.wait(self.interval)
        finally:
            self._shutdown_feature_executor()
            self.cardinal.stop()
