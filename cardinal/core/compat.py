"""FunPay-совместимый слой: объекты и заглушки модулей.

Плагины FunPay Cardinal на уровне модуля делают импорты вида
``from FunPayAPI.updater.events import NewOrderEvent`` / ``from cardinal import Cardinal``
/ ``import telebot`` / ``from tg_bot import CBT``. Чтобы их файлы грузились без правок,
устанавливаем такие же модули-заглушки, а данные отдаём в тех же полях, что ждут плагины.
"""
from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timezone
import functools
import logging
import math
import sys
import threading
import time
import types
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

from cardinal.api.seller_api import kopeks_to_rub

log = logging.getLogger("starvell.compat")

_SAFE_TG_SEND_KWARGS = frozenset({
    "parse_mode",
    "disable_web_page_preview",
    "disable_notification",
    "protect_content",
    "reply_to_message_id",
})


# --------------------------------------------------------------- типы данных
@dataclass
class Lot:
    id: str
    title: str = ""
    description: str = ""
    price: float = 0.0
    amount: int = 1
    subcategory_id: Any = None
    active: bool = True

    def __str__(self) -> str:
        return self.description or self.title


class LotFields:
    """Аналог FunPayAPI.types.LotFields: контейнер полей лота."""

    def __init__(self, lot_id: Any = 0, fields: dict | None = None, subcategory: Any = None,
                 currency: Any = None, *args, **kwargs):
        self.id = lot_id
        self.fields = dict(fields or {})
        self.subcategory = subcategory
        self.currency = currency

    def __getitem__(self, key):
        return self.fields[key]

    def __setitem__(self, key, value):
        self.fields[key] = value

    def __iter__(self):
        return iter(self.fields.items())

    def __contains__(self, key):
        return key in self.fields

    def get(self, key, default=None):
        return self.fields.get(key, default)

    def __repr__(self) -> str:
        return f"LotFields(id={self.id!r}, fields={list(self.fields)[:6]})"


class MessageTypes:
    NON_SYSTEM = "non_system"
    SYSTEM = "system"
    ORDER_PURCHASED = "order_purchased"


class SubCategoryTypes:
    COMMON = "common"
    CURRENCY = "currency"


class Currency:
    RUB = "RUB"
    USD = "USD"
    EUR = "EUR"


class OrderStatuses:
    PAID = "CREATED"
    CLOSED = "COMPLETED"
    REFUND = "REFUND"
    REFUNDED = "REFUNDED"
    CANCELLED = "CANCELLED"
    CREATED = "CREATED"
    COMPLETED = "COMPLETED"


EXCLUDED_REVENUE_STATUSES: tuple[str, ...] = ("REFUND", "REFUNDED", "CANCELLED", "CANCELED")


@dataclass
class Message:
    id: str
    chat_id: str
    author: str = ""
    author_id: str = ""
    text: str = ""
    type: Any = MessageTypes.NON_SYSTEM
    images: list = field(default_factory=list)
    is_outgoing: bool = False
    source: str = "buyer"
    peer_username: str = ""
    created_ts: int = 0

    @property
    def chat_name(self) -> str:
        return self.author


@dataclass
class ChatShortcut:
    id: str
    name: str = ""
    last_message_id: str | None = None
    unread: int = 0
    participants: list = field(default_factory=list)
    looking_offer: Any = None


@dataclass
class Order:
    id: str
    description: str = ""
    title: str = ""
    buyer_username: str = ""
    buyer_id: str = ""
    chat_id: str | None = None
    price: float = 0.0
    amount: int = 1
    lot_id: str = ""
    currency: str = "RUB"
    html: str = ""
    status: str = ""
    short_id: str = ""
    args: list = field(default_factory=list)
    is_blacklisted: bool = False
    raw: dict = field(default_factory=dict)
    created_ts: int = 0


OrderShortcut = Order


class NewOrderEvent:
    def __init__(self, order: Order):
        self.order = order


class OrderStatusChangedEvent:
    def __init__(self, order: Order, old_status: str = "", new_status: str = ""):
        self.order = order
        self.old_status = old_status
        self.new_status = new_status or getattr(order, "status", "")


class NewMessageEvent:
    def __init__(self, message: Message):
        self.message = message


# --------------------------------------------------------------- трансляция
def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def offer_title(details: Any) -> str:
    """Название лота из снимка offerDetails (структура не документирована)."""
    if not isinstance(details, dict):
        return ""
    for key in ("title", "nameRu", "name", "briefDescription", "description"):
        value = details.get(key)
        if isinstance(value, dict):
            value = value.get("ru") or value.get("en") or ""
        text = _text(value)
        if text:
            return text
    for key in ("subCategory", "category", "game"):
        text = _text(details.get(key))
        if text:
            return text
    return ""


def parse_iso_ts(value: Any) -> int:
    """Парсит ISO-8601 UTC строку (или epoch) в целые секунды UTC; 0 при ошибке."""
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        if math.isfinite(value) and value > 0:
            return int(value)
        return 0
    raw = str(value).strip()
    if not raw:
        return 0
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ts = int(dt.timestamp())
        return ts if ts > 0 else 0
    except (ValueError, TypeError, OverflowError, OSError):
        return 0


def order_from_api(item: dict, full: dict | None = None) -> Order:
    data = dict(item or {})
    if full:
        data.update(full)
    buyer = data.get("buyer") or {}
    quantity = int(data.get("quantity") or 1)
    title = offer_title(data.get("offerDetails"))
    offer_id = _text(data.get("offerPublicId"))
    args = data.get("orderArgs") or []
    short_id = _text(data.get("shortId"))
    description = title
    if quantity > 1:
        description = f"{description}, {quantity} шт." if description else f"{quantity} шт."
    html = f'<a href="https://starvell.com/offers/{offer_id}">лот</a>' if offer_id else ""
    raw_kopeks: int | None = None
    for price_key in ("basePrice", "price", "totalPrice"):
        val = data.get(price_key)
        if val is None or isinstance(val, bool):
            continue
        try:
            raw_kopeks = int(val)
            break
        except (TypeError, ValueError):
            continue
    price_rub = kopeks_to_rub(raw_kopeks) if raw_kopeks is not None else 0.0
    created_ts = parse_iso_ts(data.get("createdAt") or data.get("created_at"))
    return Order(
        id=_text(data.get("id")),
        description=description,
        title=title,
        buyer_username=_text(buyer.get("username")),
        buyer_id=_text(buyer.get("publicId")),
        chat_id=None,
        price=price_rub,
        amount=quantity,
        lot_id=offer_id,
        currency="RUB",
        html=html,
        status=_text(data.get("status")),
        short_id=short_id,
        args=args,
        raw=data,
        created_ts=created_ts,
    )


_MSG_IMAGE_CONTAINER_KEYS: tuple[str, ...] = (
    "images",
    "attachments",
    "files",
    "media",
    "image",
    "imageUrl",
    "image_url",
)
_MSG_IMAGE_DICT_KEYS: tuple[str, ...] = (
    "url",
    "originalUrl",
    "original",
    "src",
    "fileUrl",
    "imageUrl",
    "image_url",
    "large",
    "medium",
    "path",
    "id",
)
_NON_IMAGE_TYPE_EXACT: frozenset[str] = frozenset({
    "video",
    "audio",
    "voice",
    "file",
    "document",
    "pdf",
    "archive",
    "text",
    "application",
})
_NON_IMAGE_MIME_PREFIXES: tuple[str, ...] = (
    "application/",
    "video/",
    "audio/",
    "text/",
    "font/",
    "model/",
    "multipart/",
)


def _normalize_message_image_url(raw_url: Any, *, allow_bare_id: bool = True) -> str:
    if not isinstance(raw_url, str):
        return ""
    s = raw_url.strip()
    if not s:
        return ""
    if s.startswith("//"):
        s = "https:" + s
    elif s.startswith("/"):
        s = "https://starvell.com" + s
    elif s.startswith("http://"):
        try:
            parsed = urlparse(s)
            host = (parsed.hostname or "").strip().lower().rstrip(".")
            if host == "starvell.com" or host.endswith(".starvell.com"):
                s = "https://" + s[len("http://"):]
        except Exception:
            pass
    elif not s.startswith("https://"):
        return ""
    try:
        parsed = urlparse(s)
        if (parsed.scheme or "").lower() not in ("http", "https") or not parsed.netloc:
            return ""
    except Exception:
        return ""
    return s


def _is_explicit_non_image_item(item: dict[str, Any]) -> bool:
    for mime_key in ("mimeType", "contentType", "mime_type", "content_type"):
        val = item.get(mime_key)
        if isinstance(val, str):
            norm = val.split(";", 1)[0].strip().lower()
            if norm and not norm.startswith("image/"):
                return True
    tval = item.get("type")
    if isinstance(tval, str):
        tnorm = tval.split(";", 1)[0].strip().lower()
        if tnorm:
            if tnorm in _NON_IMAGE_TYPE_EXACT:
                return True
            if any(tnorm.startswith(pref) for pref in _NON_IMAGE_MIME_PREFIXES):
                return True
    return False


def _extract_url_from_image_item(item: Any, depth: int = 0) -> str:
    if depth > 2 or item is None:
        return ""
    if isinstance(item, str):
        return _normalize_message_image_url(item)
    if isinstance(item, dict):
        if _is_explicit_non_image_item(item):
            return ""
        for key in _MSG_IMAGE_DICT_KEYS:
            if key not in item:
                continue
            val = item.get(key)
            if isinstance(val, str):
                norm = _normalize_message_image_url(val, allow_bare_id=(key != "id"))
                if norm:
                    return norm
            elif isinstance(val, dict):
                nested = _extract_url_from_image_item(val, depth=depth + 1)
                if nested:
                    return nested
    return ""


def extract_message_image_urls(raw: dict[str, Any] | None) -> list[str]:
    """Безопасно извлекает и нормализует до 10 уникальных URL изображений из сырого сообщения Starvell."""
    if not isinstance(raw, dict):
        return []
    result: list[str] = []
    seen: set[str] = set()
    try:
        for key in _MSG_IMAGE_CONTAINER_KEYS:
            if key not in raw:
                continue
            container = raw.get(key)
            if container is None:
                continue
            items = container if isinstance(container, (list, tuple)) else [container]
            for item in items:
                url = _extract_url_from_image_item(item)
                if url and url not in seen:
                    seen.add(url)
                    result.append(url)
                    if len(result) >= 10:
                        return result
    except Exception:
        return result
    return result


def message_from_api(raw: dict, chat: dict, peer: dict | None, my_public_id: str) -> Message:
    raw_d = raw if isinstance(raw, dict) else {}
    chat_d = chat if isinstance(chat, dict) else {}
    peer_d = peer if isinstance(peer, dict) else None
    author_id = _text(raw_d.get("authorPublicId"))
    is_system = raw_d.get("type") == "NOTIFICATION" or not author_id
    is_outgoing = bool(my_public_id) and author_id == str(my_public_id)
    text = _text(raw_d.get("content"))
    images = extract_message_image_urls(raw_d)
    peer_username = _text(peer_d.get("username")) if peer_d else ""
    username = ""
    if peer_d and peer_d.get("publicId") == author_id:
        username = peer_username
    elif is_outgoing:
        username = _text(raw_d.get("authorUsername"))
    if is_system:
        source = "system"
    elif is_outgoing:
        source = "web"
    else:
        source = "buyer"
    created_ts = parse_iso_ts(raw_d.get("createdAt") or raw_d.get("created_at"))
    return Message(
        id=_text(raw_d.get("id")),
        chat_id=_text(chat_d.get("id")),
        author=username,
        author_id=author_id,
        text=text,
        type=MessageTypes.SYSTEM if is_system else MessageTypes.NON_SYSTEM,
        images=images,
        is_outgoing=is_outgoing,
        source=source,
        peer_username=peer_username,
        created_ts=created_ts,
    )


def chat_peer(chat: dict, my_public_id: str) -> dict | None:
    for participant in chat.get("participants") or []:
        if participant.get("publicId") != my_public_id:
            return participant
    return None


# ----------------------------------------------------------------- заглушки
class _Dummy:
    """Универсальная заглушка для неиспользуемых частей telebot."""

    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs

    def __call__(self, *args, **kwargs):
        return _Dummy(*args, **kwargs)

    def add(self, *args, **kwargs):
        return None

    def row(self, *args, **kwargs):
        return self

    def __getattr__(self, name):
        return _Dummy()


class _FunPayAPIError(Exception):
    pass


class _RequestFailedError(_FunPayAPIError):
    pass


class _UnauthorizedError(_FunPayAPIError):
    pass


class _WithdrawError(_FunPayAPIError):
    pass


class _RaiseError(_FunPayAPIError):
    pass


class _LotParsingError(_FunPayAPIError):
    pass


class _LotSavingError(_FunPayAPIError):
    pass


class _RefundError(_FunPayAPIError):
    pass


def install_stubs() -> None:
    """Регистрирует FunPayAPI.*, cardinal, tg_bot.CBT и telebot, если их нет в окружении."""
    if "FunPayAPI" not in sys.modules:
        pkg = types.ModuleType("FunPayAPI")
        pkg.__path__ = []

        types_mod = types.ModuleType("FunPayAPI.types")
        types_mod.LotFields = LotFields
        types_mod.Lot = Lot
        types_mod.Category = Category
        types_mod.SubCategory = SubCategory
        types_mod.Order = Order
        types_mod.OrderShortcut = OrderShortcut
        types_mod.Message = Message
        types_mod.ChatShortcut = ChatShortcut
        types_mod.OrderStatuses = OrderStatuses

        common = types.ModuleType("FunPayAPI.common")
        common.__path__ = []
        enums = types.ModuleType("FunPayAPI.common.enums")
        enums.MessageTypes = MessageTypes
        enums.SubCategoryTypes = SubCategoryTypes
        enums.Currency = Currency
        enums.OrderStatuses = OrderStatuses

        exc_mod = types.ModuleType("FunPayAPI.common.exceptions")
        exc_mod.FunPayAPIError = _FunPayAPIError
        exc_mod.RequestFailedError = _RequestFailedError
        exc_mod.UnauthorizedError = _UnauthorizedError
        exc_mod.WithdrawError = _WithdrawError
        exc_mod.RaiseError = _RaiseError
        exc_mod.LotParsingError = _LotParsingError
        exc_mod.LotSavingError = _LotSavingError
        exc_mod.RefundError = _RefundError
        common.enums = enums
        common.exceptions = exc_mod

        updater = types.ModuleType("FunPayAPI.updater")
        updater.__path__ = []
        events = types.ModuleType("FunPayAPI.updater.events")
        events.NewOrderEvent = NewOrderEvent
        events.OrderStatusChangedEvent = OrderStatusChangedEvent
        events.NewMessageEvent = NewMessageEvent
        updater.events = events

        pkg.types = types_mod
        pkg.common = common
        pkg.updater = updater
        sys.modules.update({
            "FunPayAPI": pkg,
            "FunPayAPI.types": types_mod,
            "FunPayAPI.common": common,
            "FunPayAPI.common.enums": enums,
            "FunPayAPI.common.exceptions": exc_mod,
            "FunPayAPI.updater": updater,
            "FunPayAPI.updater.events": events,
        })

    if "cardinal" not in sys.modules:
        mod = types.ModuleType("cardinal")

        class Cardinal:  # только для TYPE_CHECKING-импортов в плагинах
            pass

        mod.Cardinal = Cardinal
        sys.modules["cardinal"] = mod
    elif not hasattr(sys.modules["cardinal"], "Cardinal"):
        class Cardinal:  # только для TYPE_CHECKING-импортов в плагинах
            pass

        setattr(sys.modules["cardinal"], "Cardinal", Cardinal)

    if "tg_bot" not in sys.modules:
        tg_pkg = types.ModuleType("tg_bot")
        tg_pkg.__path__ = []
        cbt_mod = types.ModuleType("tg_bot.CBT")
        cbt_mod.MAIN = "main"
        cbt_mod.CATEGORY = "cat"
        cbt_mod.PLUGIN_SETTINGS = "plugin_settings"
        cbt_mod.EDIT_PLUGIN = "edit_plugin"
        cbt_mod.EDIT_PLUGIN_SETTINGS = "edit_plugin_settings"
        cbt_mod.PLUGINS_LIST = "plugins_list"
        cbt_mod.TOGGLE_PLUGIN = "toggle_plugin"
        cbt_mod.DELETE_PLUGIN = "delete_plugin"
        cbt_mod.CLEAR_STATE = "clear_state"
        cbt_mod.EMPTY = "empty"
        tg_pkg.CBT = cbt_mod
        sys.modules["tg_bot"] = tg_pkg
        sys.modules["tg_bot.CBT"] = cbt_mod

    try:
        import telebot  # noqa: F401
    except Exception:
        tb = types.ModuleType("telebot")
        tb.__path__ = []
        tb._IS_STARVELL_STUB = True
        tb_types = types.ModuleType("telebot.types")

        for name in ("InlineKeyboardMarkup", "InlineKeyboardButton", "ReplyKeyboardMarkup",
                     "KeyboardButton", "Message", "CallbackQuery", "User", "Chat", "BotCommand"):
            setattr(tb_types, name, type(name, (_Dummy,), {}))

        class TeleBot:  # минимальный интерфейс на случай, если плагин его создаёт
            _IS_STARVELL_STUB = True

            def __init__(self, token=None, *args, **kwargs):
                self.token = token
                self.message_handlers: list[Any] = []
                self.callback_query_handlers: list[Any] = []

            def __getattr__(self, name):
                if isinstance(name, str) and name.endswith("_handler"):
                    return lambda *a, **k: (lambda fn: fn)
                return lambda *a, **k: None

        tb.TeleBot = TeleBot
        tb.types = tb_types
        sys.modules["telebot"] = tb
        sys.modules["telebot.types"] = tb_types


@dataclass
class SubCategory:
    id: int
    name: str
    type: Any = SubCategoryTypes.COMMON
    category: Any = None
    fullname: str = ""

    def __post_init__(self):
        if not self.fullname:
            cat_name = getattr(self.category, "name", "") if self.category else ""
            self.fullname = f"{cat_name}, {self.name}" if cat_name else self.name


@dataclass
class Category:
    id: int
    name: str
    slug: str = ""
    subcategories: list[SubCategory] = field(default_factory=list)

    def get_subcategories(self) -> list[SubCategory]:
        return list(self.subcategories)


class DummyBot:
    def __init__(self):
        self.message_handlers: list[Any] = []
        self.callback_query_handlers: list[Any] = []

    def __getattr__(self, name):
        if isinstance(name, str) and name.endswith("_handler"):
            def _decorator_factory(*args, **kwargs):
                return lambda fn: fn
            return _decorator_factory

        def _noop(*args, **kwargs):
            return None
        return _noop


def _chunk_text(text: str, limit: int = 4000) -> list[str]:
    s = str(text or "")
    if len(s) <= limit:
        return [s]
    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0
    for line in s.splitlines(keepends=True):
        if len(line) > limit:
            if cur:
                chunks.append("".join(cur))
                cur = []
                cur_len = 0
            for i in range(0, len(line), limit):
                chunks.append(line[i:i + limit])
            continue
        if cur_len + len(line) > limit and cur:
            chunks.append("".join(cur))
            cur = [line]
            cur_len = len(line)
        else:
            cur.append(line)
            cur_len += len(line)
    if cur:
        chunks.append("".join(cur))
    return chunks or [s[:limit]]


class StarvellTelegram:
    """Совместимый слой cardinal.telegram (реальный telebot при наличии TG_BOT_TOKEN или безопасная заглушка)."""

    def __init__(self, token: str | None = None, admin_id: int | None = None):
        self.token = (token or "").strip()
        self.authorized_users: dict[int, dict[str, Any]] = {}
        if admin_id:
            self.authorized_users[int(admin_id)] = {"username": "admin"}
        self.commands: dict[str, str] = {}
        self.hidden_commands: set[str] = set()
        self._registered_msg_keys: set[tuple[Any, ...]] = set()
        self._registered_cbq_keys: set[tuple[Any, ...]] = set()
        self._state_lock = threading.Lock()
        self._state_ttl: float = 3600.0
        self._state_max_size: int = 256
        self.user_states: OrderedDict[int, OrderedDict[int, dict[str, Any]]] = OrderedDict()
        self._state_index: OrderedDict[tuple[int, int], float] = OrderedDict()
        self._polling_lock = threading.Lock()
        self._polling_stop = threading.Event()
        self._polling_thread: threading.Thread | None = None
        self.enabled = False
        if self.token:
            try:
                import telebot
                if (
                    getattr(telebot, "_IS_STARVELL_STUB", False) is True
                    and getattr(getattr(telebot, "TeleBot", None), "_IS_STARVELL_STUB", False) is True
                ):
                    log.error(
                        "pyTelegramBotAPI не установлен (pip install pyTelegramBotAPI); "
                        "Telegram-управление отключено."
                    )
                    self.bot = DummyBot()
                else:
                    try:
                        apihelper = getattr(telebot, "apihelper", None)
                        if apihelper is not None:
                            apihelper.CONNECT_TIMEOUT = 5
                            apihelper.READ_TIMEOUT = 15
                            apihelper.SESSION_TIME_TO_LIVE = 300
                            sess = getattr(apihelper, "SESSION", None)
                            if sess is not None and hasattr(sess, "mount"):
                                from requests.adapters import HTTPAdapter
                                adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32)
                                sess.mount("https://", adapter)
                                sess.mount("http://", adapter)
                    except Exception as exc:
                        log.debug("не удалось настроить telebot.apihelper: %s", exc)
                    self.bot = telebot.TeleBot(self.token, parse_mode="HTML", num_threads=12)
                    self.enabled = True
            except Exception as exc:
                log.error("не удалось инициализировать Telegram-бота: %s", exc)
                self.bot = DummyBot()
        else:
            self.bot = DummyBot()

    # ------------------------------------------------- FunPay-совместимые FSM
    def _prune_states_locked(self, now: float) -> None:
        ttl = float(getattr(self, "_state_ttl", 3600.0))
        max_size = int(getattr(self, "_state_max_size", 256))
        while self._state_index:
            (cid, uid), ts = next(iter(self._state_index.items()))
            if (now - ts) > ttl or len(self._state_index) > max_size:
                self._state_index.popitem(last=False)
                chat_states = self.user_states.get(cid)
                if chat_states is not None:
                    chat_states.pop(uid, None)
                    if not chat_states:
                        self.user_states.pop(cid, None)
            else:
                break
        while len(self.user_states) > max_size:
            evicted_cid, _ = self.user_states.popitem(last=False)
            for k in [k for k in self._state_index if k[0] == evicted_cid]:
                self._state_index.pop(k, None)

    def set_state(self, chat_id: int, message_id: int | None, user_id: int, state: Any, data: dict | None = None) -> None:
        now = time.monotonic()
        cid = int(chat_id)
        uid = int(user_id)
        with self._state_lock:
            chat_states = self.user_states.get(cid)
            if chat_states is None:
                chat_states = OrderedDict()
                self.user_states[cid] = chat_states
            else:
                self.user_states.move_to_end(cid)
            chat_states[uid] = {
                "state": state,
                "id": message_id,
                "data": dict(data) if data is not None else {},
                "_ts": now,
            }
            if isinstance(chat_states, OrderedDict):
                chat_states.move_to_end(uid)
            self._state_index[(cid, uid)] = now
            self._state_index.move_to_end((cid, uid))
            self._prune_states_locked(now)

    def get_state(self, chat_id: int, user_id: int) -> dict[str, Any] | None:
        now = time.monotonic()
        cid = int(chat_id)
        uid = int(user_id)
        with self._state_lock:
            chat_states = self.user_states.get(cid)
            st = chat_states.get(uid) if chat_states is not None else None
            if st is None:
                return None
            ts = st.get("_ts")
            if ts is not None and (now - float(ts)) > float(getattr(self, "_state_ttl", 3600.0)):
                chat_states.pop(uid, None)
                if not chat_states:
                    self.user_states.pop(cid, None)
                self._state_index.pop((cid, uid), None)
                return None
            return {k: v for k, v in st.items() if k != "_ts"}

    def clear_state(self, chat_id: int, user_id: int, del_msg: bool = False) -> int | None:
        msg_id: int | None = None
        cid = int(chat_id)
        uid = int(user_id)
        with self._state_lock:
            self._state_index.pop((cid, uid), None)
            chat_states = self.user_states.get(cid)
            if chat_states and uid in chat_states:
                st = chat_states.pop(uid, None)
                if st:
                    msg_id = st.get("id")
                if not chat_states:
                    self.user_states.pop(cid, None)
        if del_msg and msg_id is not None and self.enabled:
            try:
                self.bot.delete_message(int(chat_id), msg_id)
            except Exception:
                pass
        return msg_id

    def check_state(self, chat_id: int, user_id: int, state: Any) -> bool:
        st = self.get_state(chat_id, user_id)
        return st is not None and st.get("state") == state

    # ------------------------------------------------------------ обработчики
    def _is_authorized(self, obj: Any) -> bool:
        user = getattr(obj, "from_user", None)
        return bool(self.authorized_users) and user is not None and user.id in self.authorized_users

    def msg_handler(self, handler, **kwargs):
        if not self.enabled:
            return

        if "commands" in kwargs and kwargs["commands"] is not None:
            raw_cmds = kwargs["commands"]
            if isinstance(raw_cmds, str):
                cmds_key = (raw_cmds.lstrip("/").strip().lower(),)
            else:
                cmds_key = tuple(sorted(str(c).lstrip("/").strip().lower() for c in raw_cmds))
            reg_key = (
                id(self.bot),
                getattr(handler, "__module__", ""),
                getattr(handler, "__qualname__", ""),
                cmds_key,
            )
            if reg_key in self._registered_msg_keys:
                return
            self._registered_msg_keys.add(reg_key)

        @functools.wraps(handler)
        def _guarded_msg(msg, *args, **kw):
            if not self._is_authorized(msg):
                return None
            return handler(msg, *args, **kw)

        self.bot.register_message_handler(_guarded_msg, **kwargs)

    def cbq_handler(self, handler, func=None, **kwargs):
        if not self.enabled:
            return

        @functools.wraps(handler)
        def _guarded_cbq(call, *args, **kw):
            if not self._is_authorized(call):
                try:
                    self.bot.answer_callback_query(call.id, "⛔ Доступ запрещён", show_alert=True)
                except Exception:
                    pass
                return None
            return handler(call, *args, **kw)

        self.bot.register_callback_query_handler(_guarded_cbq, func=func, **kwargs)

    def send_notification(self, text: str, keyboard=None, **kwargs):
        if not self.enabled:
            return
        chunks = _chunk_text(text, limit=4000)
        safe_kw = {k: v for k, v in kwargs.items() if k in _SAFE_TG_SEND_KWARGS}
        for uid in list(self.authorized_users):
            for idx, chunk in enumerate(chunks):
                markup = keyboard if idx == len(chunks) - 1 else None
                for _attempt in range(3):
                    try:
                        self.bot.send_message(uid, chunk, reply_markup=markup, **safe_kw)
                        break
                    except Exception as exc:
                        _err_text = str(exc).lower()
                        _retry_after = getattr(exc, "result_json", None)
                        _delay = None
                        if isinstance(_retry_after, dict):
                            _ra = (_retry_after.get("parameters") or {}).get("retry_after")
                            if isinstance(_ra, (int, float)) and _ra > 0:
                                _delay = min(15.0, float(_ra) + 0.5)
                        if _delay is None and ("429" in _err_text or "too many requests" in _err_text):
                            _delay = min(10.0, 2.0 * (2 ** _attempt))
                        elif _delay is None and any(k in _err_text for k in ("timed out", "timeout", "connection reset", "connection aborted", "temporarily unavailable")):
                            _delay = 1.0 * (2 ** _attempt)
                        if _delay is not None and _attempt < 2 and not self._polling_stop.is_set():
                            log.warning("Telegram send_notification(%s) transient error (retry %.1fs, attempt %d/3): %s", uid, _delay, _attempt + 1, exc)
                            self._polling_stop.wait(_delay)
                            continue
                        log.warning("Telegram send_notification(%s) error: %s", uid, exc)
                        break

    def start_polling_background(self):
        if not self.enabled:
            return
        with self._polling_lock:
            if self._polling_thread is not None and self._polling_thread.is_alive():
                return
            self._polling_stop.clear()

            def _supervised_poll() -> None:
                backoff = 2.0
                while not self._polling_stop.is_set():
                    try:
                        self.bot.infinity_polling(
                            skip_pending=True,
                            timeout=10,
                            long_polling_timeout=15,
                            allowed_updates=["message", "callback_query"],
                        )
                        if self._polling_stop.is_set():
                            break
                        backoff = 2.0
                    except Exception as exc:
                        if self._polling_stop.is_set():
                            break
                        log.error("Telegram polling error (retry in %.0fs): %s", backoff, exc)
                        self._polling_stop.wait(backoff)
                        backoff = min(30.0, backoff * 2.0)

            t = threading.Thread(target=_supervised_poll, name="sv-tg-polling", daemon=True)
            self._polling_thread = t
            t.start()

    def stop_polling(self) -> None:
        self._polling_stop.set()
        if self.enabled and hasattr(self.bot, "stop_polling"):
            try:
                self.bot.stop_polling()
            except Exception as exc:
                log.debug("stop_polling error: %s", exc)
        t = getattr(self, "_polling_thread", None)
        if t is not None and t.is_alive() and t is not threading.current_thread():
            try:
                t.join(timeout=5.0)
            except Exception as exc:
                log.debug("stop_polling join error: %s", exc)
