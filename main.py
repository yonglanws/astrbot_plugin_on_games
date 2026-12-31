
from __future__ import annotations

import asyncio
import json
import random
import re
import threading
import time
import unicodedata
import weakref
from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Callable, ClassVar, Optional
from urllib.parse import quote, unquote

from astrbot.api import logger
from PIL import Image

try:
    from pypinyin import Style, lazy_pinyin

    PYPINYIN_AVAILABLE = True
except ImportError:  # 可选依赖：没有 pypinyin 时仍可用模糊匹配
    Style = None  # type: ignore
    lazy_pinyin = None  # type: ignore
    PYPINYIN_AVAILABLE = False

try:
    import astrbot.api.message_components as Comp
    from astrbot.api import AstrBotConfig
    from astrbot.api.event import AstrMessageEvent, filter
    from astrbot.api.star import Context, Star, StarTools, register
    from astrbot.core.utils.session_waiter import (
        SessionController,
        SessionFilter,
        session_waiter,
    )
except ImportError:  # 兼容旧版 AstrBot
    logger.error("Failed to import from astrbot.api, attempting fallback.")
    import astrbot.core.message_components as Comp  # type: ignore
    from astrbot.core.plugin import AstrMessageEvent, Context, filter, register
    from astrbot.core.plugin import Plugin as Star  # type: ignore
    from astrbot.core.utils.session_waiter import (  # type: ignore
        SessionController,
        SessionFilter,
        session_waiter,
    )

    class StarTools:  # type: ignore
        @staticmethod
        def get_data_dir(plugin_name: str) -> Path:
            return Path(__file__).parent.parent.parent.parent / "data" / "plugins_data" / plugin_name


try:
    from .services import (
        GAME_LABELS,
        GAMES,
        AssetService,
        AudioService,
        DatabaseService,
        HttpClient,
        ImageService,
        MasterDataService,
    )
    from .services.db_service import (
        DEFAULT_PLATFORM_NAME,
        OFFICIAL_PLATFORM_NAME,
        OFFICIAL_PLATFORM_NAMES,
    )
    from .services.master_data_service import MIN_CARD_RARITY
except ImportError:  # 以脚本方式加载（单测）时
    from services import (  # type: ignore
        GAME_LABELS,
        GAMES,
        AssetService,
        AudioService,
        DatabaseService,
        HttpClient,
        ImageService,
        MasterDataService,
    )
    from services.db_service import (  # type: ignore
        DEFAULT_PLATFORM_NAME,
        OFFICIAL_PLATFORM_NAME,
        OFFICIAL_PLATFORM_NAMES,
    )
    from services.master_data_service import MIN_CARD_RARITY  # type: ignore

try:
    from .services.html_renderer import HtmlRenderer
    from .services.qq_buttons import (
        NativeKeyboardSender,
        _strip_on_prefix,
        can_use_native_keyboard,
        menu_or_score_buttons,
        round_intro_buttons,
        round_settlement_buttons,
    )
    from .services.runtime_state import (
        MAX_SNAPSHOT_AGE_SEC,
        RuntimeStateStore,
        clear_stale_waiters,
        decode_user_key,
        encode_user_key,
    )
except ImportError:
    from services.html_renderer import HtmlRenderer  # type: ignore
    from services.qq_buttons import (  # type: ignore
        NativeKeyboardSender,
        _strip_on_prefix,
        can_use_native_keyboard,
        menu_or_score_buttons,
        round_intro_buttons,
        round_settlement_buttons,
    )
    from services.runtime_state import (  # type: ignore
        MAX_SNAPSHOT_AGE_SEC,
        RuntimeStateStore,
        clear_stale_waiters,
        decode_user_key,
        encode_user_key,
    )

try:
    from astrbot.core.message.message_event_result import MessageChain
except ImportError:  # pragma: no cover
    MessageChain = None  # type: ignore

_ON_PLUGIN_REF: Optional["weakref.ref[OnGamesPlugin]"] = None
_OnCustomFilterBase = getattr(filter, "CustomFilter", object)


def _register_on_custom_filter(cls):
    if hasattr(filter, "custom_filter"):
        return filter.custom_filter(cls, False, priority=5)
    return lambda fn: fn

try:
    from .binding_adapter import BindingAdapter
except ImportError:  # 以脚本方式加载（单测）时
    from binding_adapter import BindingAdapter  # type: ignore


# --- 插件元数据 ---
PLUGIN_NAME = "astrbot_plugin_on_games"
PLUGIN_AUTHOR = "慵懒午睡"
PLUGIN_DESCRIPTION = "OurNotes/MoeNotes 猜歌、猜卡面、猜曲绘三合一娱乐插件"
PLUGIN_VERSION = "1.1.0"
PLUGIN_REPO_URL = "https://github.com/yonglanws/astrbot_plugin_on_games"

# 开局准备阶段总超时与答案揭示图超时（秒），防止慢源长时间锁死群会话
SONG_PREPARE_TIMEOUT = 90
CARD_PREPARE_TIMEOUT = 60
JACKET_PREPARE_TIMEOUT = 60
REVEAL_IMAGE_TIMEOUT = 20

GAME_SONG = "song"
GAME_CARD = "card"
GAME_JACKET = "jacket"

GAME_EMOJI = {
    GAME_SONG: "🎵",
    GAME_CARD: "🃏",
    GAME_JACKET: "🖼️",
}

# 官机 markdown 指令连接模板（与原插件一致）
DEFAULT_CONNECT_TEMPLATE = '<qqbot-cmd-input text="{encoded_command}" show="{encoded_name}" />'
_LEGACY_TEMPLATE_MARKERS = ("{encoded_at_text}", "mqqapi://")

# 角色别名库文件名（中文变体、罗马音与缩写；不含日文，日文名由 master 提供）
CHARACTER_ALIAS_FILE = "character_aliases.json"


def _normalized_session_id(event: AstrMessageEvent) -> str:
    """标准化会话 ID，处理部分适配器在群会话中带 user_id 前缀的情况。"""
    group_id = event.get_group_id()
    original = str(event.unified_msg_origin or "")
    parts = original.split(":", 2)
    if group_id and len(parts) == 3:
        return f"{parts[0]}:{parts[1]}:{group_id}"
    if len(parts) == 3 and "_" in parts[2]:
        return f"{parts[0]}:{parts[1]}:{parts[2].rsplit('_', 1)[-1]}"
    return original


def _normalize_answer(text: str) -> str:
    """答案归一化：全半角、大小写、空白与常见标点。"""
    value = unicodedata.normalize("NFKC", str(text or "")).strip().lower()
    value = value.lstrip("!！")
    value = re.sub(
        r"[\s\-_·・,，.。!！?？'\"“”‘’()（）\[\]【】<>《》「」『』~～:：;；/\\|]+",
        "",
        value,
    )
    return value


# 指令/唤醒前缀。不同 AstrBot 版本与适配器对 message_str 是否已剥离前缀处理不一，
# 这里统一再剥一次，保证 /猜歌、/1、/高松灯、/确认 都能正常使用。
_COMMAND_PREFIXES = ("/", "／", "!", "！")


def _strip_command_prefix(text: str) -> str:
    """去掉开头的一个或多个指令前缀（/、／、!、！）。"""
    value = str(text or "").strip()
    while value:
        for prefix in _COMMAND_PREFIXES:
            if value.startswith(prefix):
                value = value[len(prefix) :].lstrip()
                break
        else:
            break
    return value


def _command_aliases(*names: str) -> set[str]:
    """生成指令别名集合，同时提供带 / 前缀的写法。"""
    aliases: set[str] = set()
    for name in names:
        aliases.add(name)
        aliases.add(f"/{name}")
    return aliases


# 中文/日文短名（1-2 个字）也可以作为答案，英文名至少 3 个字符。
_CJK_NAME_PATTERN = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff]")


def _strip_answer_prefix(text: str) -> str:
    s = str(text or "").strip()
    if len(s) >= 2 and s[0] == "答" and s[1] in (" ", "　", ":", "："):
        return s[2:].strip()
    return s


class GameSessionFilter(SessionFilter):
    """只接收同一会话（群/私聊）中属于本轮游戏的有效作答或退出控制消息。

    1. 使用独立插件命名空间 `on_games:` 避免与其他插件共享进程全局 USER_SESSIONS 键冲突。
    2. AstrBot 4.30 的 WakingCheckStage 会在 SessionWaiter 之前计算 `activated_handlers`：
       若消息命中其它插件的 CommandFilter / CommandGroupFilter（或非纯数字答案的斜杠
       RegexFilter），返回 skip 键放行，避免吞掉无关指令。
    3. 结合各游戏的候选判定（猜歌仅 1..N、猜卡面仅已知角色、猜曲绘仅候选曲名）与官机
       @bot 校验，让无关群聊消息与其它插件指令正常通过。
    """

    SESSION_PREFIX: ClassVar[str] = "on_games"
    CONTROL_WORDS: ClassVar[frozenset[str]] = frozenset({"退出本局", "仅退出本局"})
    MAX_ANSWER_LEN: ClassVar[int] = 60

    def __init__(
        self,
        *,
        target_session: Optional[str] = None,
        origin_event: Optional[AstrMessageEvent] = None,
        is_official: bool = False,
        is_at_bot_fn: Optional[Callable[[AstrMessageEvent], bool]] = None,
        answer_matcher: Optional[Callable[[str], bool]] = None,
        numeric_max: Optional[int] = None,
    ) -> None:
        self._registered = False
        self._target_session = target_session
        self._origin_event = origin_event
        self._is_official = is_official
        self._is_at_bot_fn = is_at_bot_fn
        self._answer_matcher = answer_matcher
        self._numeric_max = numeric_max

    @staticmethod
    def _has_unrelated_command_handler(
        event: AstrMessageEvent, raw_text: str, stripped: str
    ) -> bool:
        getter = getattr(event, "get_extra", None)
        if not callable(getter):
            return False
        try:
            handlers = getter("activated_handlers")
        except Exception:
            return False
        if not handlers:
            return False
        is_slash_text = raw_text.startswith(("/", "／"))
        is_bare_numeric_answer = (
            stripped.isascii() and stripped.isdigit() and 1 <= int(stripped) <= 12
        )
        for handler in handlers:
            filters = getattr(handler, "event_filters", None) or ()
            for flt in filters:
                cls_name = type(flt).__name__
                if cls_name in ("CommandFilter", "CommandGroupFilter"):
                    return True
                if (
                    cls_name == "RegexFilter"
                    and is_slash_text
                    and not is_bare_numeric_answer
                ):
                    return True
        return False

    def filter(self, event: AstrMessageEvent) -> str:
        base = _normalized_session_id(event)
        namespaced = f"{self.SESSION_PREFIX}:{base}"
        if not self._registered or (
            self._origin_event is not None and event is self._origin_event
        ):
            self._registered = True
            if self._target_session is None:
                self._target_session = base
            return namespaced

        # AstrBot 会遍历全局 FILTERS 并用返回值查 USER_SESSIONS：
        # 非本局会话必须返回不命中的 skip 键，防止误触发另一并发群的对局等待器。
        if self._target_session is not None and base != self._target_session:
            return f"{self.SESSION_PREFIX}:skip:{id(event)}"

        if (
            self._is_official
            and self._is_at_bot_fn is not None
            and not self._is_at_bot_fn(event)
        ):
            return f"{self.SESSION_PREFIX}:skip:{id(event)}"

        raw_text = (event.message_str or "").strip()
        stripped = _strip_command_prefix(raw_text)
        if stripped in self.CONTROL_WORDS:
            return namespaced

        if self._has_unrelated_command_handler(event, raw_text, stripped):
            return f"{self.SESSION_PREFIX}:skip:{id(event)}"

        if not stripped or len(stripped) > self.MAX_ANSWER_LEN:
            return f"{self.SESSION_PREFIX}:skip:{id(event)}"

        if self._numeric_max is not None:
            if (
                stripped.isascii()
                and stripped.isdigit()
                and 1 <= int(stripped) <= self._numeric_max
            ):
                return namespaced
            return f"{self.SESSION_PREFIX}:skip:{id(event)}"

        if self._answer_matcher is not None:
            if not self._answer_matcher(_strip_answer_prefix(stripped)):
                return f"{self.SESSION_PREFIX}:skip:{id(event)}"

        return namespaced


class OnGameInputFilter(_OnCustomFilterBase):  # type: ignore[misc]
    """仅在当前会话有活跃对局且消息是有效作答或退出指令时唤醒插件，避免唤醒无关群聊。"""

    def filter(self, event: AstrMessageEvent, cfg=None) -> bool:  # type: ignore[override]
        plugin = _ON_PLUGIN_REF() if _ON_PLUGIN_REF is not None else None
        if plugin is None or plugin._stopping:
            return False
        try:
            if callable(getattr(event, "is_stopped", None)) and event.is_stopped():
                return False
            try:
                if str(event.get_sender_id()) == str(event.get_self_id()):
                    return False
            except Exception:
                pass
            sid = _normalized_session_id(event)
            r = plugin._rounds.get(sid)
            if not r:
                return False
            raw_text = (getattr(event, "message_str", "") or "").strip()
            stripped = _strip_command_prefix(raw_text)
            if not stripped or len(stripped) > GameSessionFilter.MAX_ANSWER_LEN:
                return False
            if r.get("is_official") and not plugin._is_at_bot(event):
                return False
            if stripped in GameSessionFilter.CONTROL_WORDS:
                return True
            game = r.get("game")
            if game == GAME_SONG:
                n = len(r.get("options") or ())
                return stripped.isascii() and stripped.isdigit() and 1 <= int(stripped) <= n
            ans = _strip_answer_prefix(stripped)
            if not ans:
                return False
            if game == GAME_CARD:
                return plugin._is_known_character_answer(ans)
            if game == GAME_JACKET:
                return plugin._is_known_song_answer(ans)
            return False
        except Exception as exc:
            logger.warning(f"[OurNotes] 输入过滤器异常: {exc}")
            return False


@dataclass
class Round:
    """一轮游戏的状态。"""

    game: str
    score: int
    effect_name: str = ""
    song: Optional[dict] = None
    card: Optional[dict] = None
    mode_key: str = "normal"
    game_type: str = ""
    correct_answer_num: int = 0
    options: list[dict] = field(default_factory=list)
    display_answer: str = ""
    reveal_key: str = ""
    reveal_fallback_key: str = ""


@register(PLUGIN_NAME, PLUGIN_AUTHOR, PLUGIN_DESCRIPTION, PLUGIN_VERSION, PLUGIN_REPO_URL)
class OnGamesPlugin(Star):  # type: ignore
    """OurNotes 三合一娱乐插件。"""

    def __init__(self, context: Context, config: "AstrBotConfig"):
        super().__init__(context)
        self.config = config
        self.plugin_dir = Path(__file__).parent
        self.resources_dir = self.plugin_dir / "res"

        self.data_dir = Path(StarTools.get_data_dir(PLUGIN_NAME))
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.output_dir = self.data_dir / "output"
        self.output_dir.mkdir(parents=True, exist_ok=True)

        # --- 网络 / 题库 / 资源 / 数据库 ---
        self.http = HttpClient(
            timeout=int(config.get("request_timeout", 60) or 60),
            concurrency=int(config.get("download_concurrency", 4) or 4),
            retries=int(config.get("download_retries", 3) or 3),
        )
        self.master_data = MasterDataService(
            self.data_dir,
            update_interval_hours=int(config.get("update_interval_hours", 24) or 24),
            request_timeout=int(config.get("request_timeout", 60) or 60),
            retries=int(config.get("download_retries", 3) or 3),
            shared_cache_dir=config.get("shared_masterdata_dir"),
        )
        self.master_data.on_updated = self._on_master_updated

        self.assets = AssetService(self.data_dir, config, self.http)
        self.db = DatabaseService(str(self.data_dir / "on_games.db"))
        self.audio = AudioService(self.assets, config, self.output_dir)
        self.images = ImageService(
            self.resources_dir,
            self.output_dir,
            config,
            self._get_display_name,
        )
        self.html_renderer = HtmlRenderer(Path(__file__).parent / "templates")
        self.qq_buttons = NativeKeyboardSender()

        # --- 题库索引 ---
        self.songs: list[dict] = []
        self.cards: list[dict] = []
        self.characters: list[dict] = []
        self._character_alias_map: dict[str, set[int]] = {}
        self._character_extra_aliases: dict[int, list[str]] = {}
        self._song_exact_map: dict[str, set[int]] = {}
        self._song_search_names: dict[int, list[str]] = {}
        self._data_ready = False

        # --- 游戏状态（持久化状态机，支持热重载不断局） ---
        global _ON_PLUGIN_REF
        _ON_PLUGIN_REF = weakref.ref(self)
        self.runtime_store = RuntimeStateStore(self.data_dir / "runtime_state.json")
        self.active_sessions: set[str] = set()
        self.session_locks: dict[str, asyncio.Lock] = {}
        self.last_game_end_time: dict[str, float] = {}
        self.game_sessions: dict[str, Round] = {}
        self._rounds: dict[str, dict] = {}
        self._round_events: dict[str, list[tuple[float, AstrMessageEvent]]] = {}
        self._runtime_restored = False
        self._recent_ids: dict[tuple[str, str], deque[int]] = {}
        self._pick_session_var: ContextVar[str] = ContextVar("on_games_pick_session", default="")

        self._background_tasks: set[asyncio.Task] = set()
        self._init_task: Optional[asyncio.Task] = None
        self._cleanup_task: Optional[asyncio.Task] = None
        self._watchdog_task: Optional[asyncio.Task] = None
        self._watchdog_event: Optional[asyncio.Event] = None
        self._stopping = False

        try:
            asyncio.get_running_loop()
            self._watchdog_event = asyncio.Event()
            self._init_task = self._track_task(asyncio.create_task(self._initialize()))
            self._cleanup_task = self._track_task(
                asyncio.create_task(self._periodic_cleanup())
            )
            self._watchdog_task = self._track_task(
                asyncio.create_task(self._round_watchdog_loop())
            )
        except RuntimeError:
            pass

        self.binding_adapter = BindingAdapter(self)

        logger.info(f"OurNotes 娱乐插件已初始化 (v{PLUGIN_VERSION})")

    # ---------- 生命周期 ----------

    def _track_task(self, task: asyncio.Task) -> asyncio.Task:
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    def _load_character_aliases(self) -> dict[int, list[str]]:
        """从 res/character_aliases.json 读取角色别名（中文变体、罗马音与缩写）。"""
        path = self.resources_dir / CHARACTER_ALIAS_FILE
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[OurNotes] 角色别名文件解析失败: {exc}")
            return {}
        raw = data.get("characters") if isinstance(data, dict) else None
        if not isinstance(raw, dict):
            return {}
        result: dict[int, list[str]] = {}
        for key, value in raw.items():
            try:
                char_id = int(key)
            except (TypeError, ValueError):
                continue
            if isinstance(value, str):
                value = [value]
            if not isinstance(value, list):
                continue
            names = [str(v).strip() for v in value if str(v).strip()]
            if names:
                result[char_id] = names
        return result

    async def _initialize(self) -> None:
        try:
            if self._stopping:
                return
            await self.http.start()
            if self._stopping:
                return
            # SQLite 建表 DDL 极轻量（<1ms），直接同步执行避免在热重载时通过
            # asyncio.to_thread 向默认线程池提交不可取消的建表任务导致线程泄漏。
            self.db.init_db()
            if self._stopping:
                return
            # 先清理旧等待器并恢复运行态，再启动 master_data（其 start() 会同步触发 _rebuild_indexes 设置 _data_ready）。
            clear_stale_waiters(("on_games:",))
            self._restore_runtime_state()
            await self.master_data.start()
            if self._stopping:
                return
            if not self._data_ready and self.master_data.is_ready():
                await asyncio.to_thread(self._rebuild_indexes)

            if (
                not self._stopping
                and self._data_ready
                and bool(self.config.get("prefetch_assets", False))
            ):
                keys: list[str] = []
                keys.extend(
                    s["jacket_key"] for s in self.songs if s.get("jacket_key")
                )
                keys.extend(c["image_key"] for c in self.cards if c.get("image_key"))
                self.assets.start_prefetch(keys)

            logger.info(
                f"[OurNotes] 数据就绪：{len(self.songs)} 首歌 / {len(self.cards)} 张卡 / "
                f"{len(self.characters)} 个角色"
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[OurNotes] 初始化失败: {exc}", exc_info=True)

    def _prune_session_maps(self) -> None:
        """定期回收空闲会话锁与过期冷却记录，防止长期运行字典无界增长。"""
        idle_locks = [
            sid
            for sid, lock in list(self.session_locks.items())
            if sid not in self.active_sessions and not lock.locked()
        ]
        for sid in idle_locks:
            self.session_locks.pop(sid, None)

        cooldown = max(60, int(self.config.get("game_cooldown_seconds", 10) or 0) * 2)
        now = time.time()
        expired = [
            sid
            for sid, ts in list(self.last_game_end_time.items())
            if sid not in self.active_sessions and now - ts > cooldown
        ]
        for sid in expired:
            self.last_game_end_time.pop(sid, None)

    async def _periodic_cleanup(self) -> None:
        while not self._stopping:
            await asyncio.sleep(900)
            if self._stopping:
                break
            try:
                await asyncio.to_thread(self.assets.cleanup_output, self.output_dir)
                await asyncio.to_thread(self.audio.cleanup_output)
                await asyncio.to_thread(self.assets.cleanup_cache)
                self._prune_session_maps()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[OurNotes] 周期清理失败: {exc}")

    async def initialize(self) -> None:
        self._stopping = False
        if hasattr(self.master_data, "_stopping"):
            self.master_data._stopping = False
        if hasattr(self.assets, "_stopping"):
            self.assets._stopping = False
        if self._init_task is None:
            self._init_task = self._track_task(asyncio.create_task(self._initialize()))
        if self._cleanup_task is None:
            self._cleanup_task = self._track_task(
                asyncio.create_task(self._periodic_cleanup())
            )
        if self._watchdog_event is None:
            self._watchdog_event = asyncio.Event()
        if self._watchdog_task is None or self._watchdog_task.done():
            self._watchdog_task = self._track_task(
                asyncio.create_task(self._round_watchdog_loop())
            )

    async def init(self) -> None:
        await self.initialize()

    async def terminate(self) -> None:
        logger.info("[OurNotes] 正在关闭插件…")
        self._stopping = True
        if self._runtime_restored:
            self._save_runtime_state()
        if self._watchdog_event is not None:
            self._watchdog_event.set()
        tasks = [t for t in self._background_tasks if t is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._background_tasks.clear()
        self._init_task = None
        self._cleanup_task = None
        self._watchdog_task = None
        self._rounds.clear()
        self._round_events.clear()
        self._runtime_restored = False
        self.active_sessions.clear()
        self.session_locks.clear()
        self.game_sessions.clear()
        self.last_game_end_time.clear()
        self.songs.clear()
        self.cards.clear()
        self.characters.clear()
        self._character_alias_map.clear()
        self._character_extra_aliases.clear()
        self._song_exact_map.clear()
        self._song_search_names.clear()
        self._data_ready = False

        await self.master_data.terminate()
        await self.audio.terminate()
        self.images.clear_fonts()
        await self.assets.close()
        await self.http.close()

    # ---------- 题库索引 ----------

    def _on_master_updated(self) -> None:
        try:
            self._rebuild_indexes()
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[OurNotes] 重建题库索引失败: {exc}", exc_info=True)

    @staticmethod
    def _pinyin_variants(title: str) -> set[str]:
        """从官方中文标题机械生成拼音全拼/首字母，仅用于匹配，不作为显示名。"""
        if not PYPINYIN_AVAILABLE or not title:
            return set()
        if not re.search(r"[\u4e00-\u9fff]", title):
            return set()
        # 含假名/谚文的标题不生成拼音（与 MoeNotes 的判定一致）。
        if re.search(r"[\u3040-\u30ff\uac00-\ud7af]", title):
            return set()
        try:
            full = "".join(lazy_pinyin(title))
            initials = "".join(lazy_pinyin(title, style=Style.FIRST_LETTER))
        except Exception:
            return set()
        variants: set[str] = set()
        norm_full = _normalize_answer(full)
        if len(norm_full) >= 2:
            variants.add(norm_full)
        # 1-2 字母首字母容易在日常群聊中误命中（如 ok/s），仅保留 3 字母以上。
        norm_initials = _normalize_answer(initials)
        if len(norm_initials) >= 3:
            variants.add(norm_initials)
        return variants

    def _rebuild_indexes(self) -> None:
        songs = self.master_data.get_songs()
        cards = self.master_data.get_cards()
        characters = self.master_data.get_characters()
        if not (songs and cards and characters):
            return

        self.songs = [
            s for s in songs if s.get("jacket_key") and s.get("audio_key")
        ] or list(songs)
        # 猜卡面卡池只保留 SR 以上；对旧版派生数据再做一次兜底过滤。
        self.cards = [
            c
            for c in cards
            if c.get("image_key") and int(c.get("rarity") or 0) >= MIN_CARD_RARITY
        ] or [c for c in cards if c.get("image_key")]
        self.characters = list(characters)

        # 人物：master 官方名称/短名/英文名/繁中/日文，
        # 加上 res/character_aliases.json 里的中文变体、罗马音与缩写。
        # "Doloris / 三角初华" 这类官方组合名会按 "/" 拆成两个可接受答案；
        # 英文"姓 名"再拆成姓/名，只接受 3 个字符以上的部分（如 Tomori / Uika）。
        self._character_extra_aliases = self._load_character_aliases()
        alias_map: dict[str, set[int]] = {}
        for char in self.characters:
            raw_names = {
                char.get("name"),
                char.get("short_name"),
                char.get("en_name"),
                char.get("en_short_name"),
                char.get("name_traditional"),
                char.get("short_name_traditional"),
                char.get("name_japanese"),
                char.get("name_english"),
            }
            for part in char.get("en_name_parts") or []:
                raw_names.add(part)
            for extra in self._character_extra_aliases.get(char["id"]) or []:
                raw_names.add(extra)
            for raw_name in raw_names:
                if not raw_name:
                    continue
                for sub in re.split(r"[/／]", str(raw_name)):
                    key = _normalize_answer(sub)
                    # 中文/日文短名 1-2 个字，英文名至少 3 个字符。
                    if key and (
                        len(key) >= 3
                        or _CJK_NAME_PATTERN.search(key)
                    ):
                        alias_map.setdefault(key, set()).add(char["id"])
        self._character_alias_map = alias_map

        # 歌曲：官方各语言标题 + 假名读音 + 拼音（可选）。
        # 英文标题按空格/连字符拆分成单词（含主标题本身为英文、title_english 被去重置空的情形）。
        song_exact_map: dict[str, set[int]] = {}
        song_search_names: dict[int, list[str]] = {}
        for song in self.songs:
            names = {
                song.get("title"),
                song.get("title_ja"),
                song.get("title_traditional"),
                song.get("title_english"),
                song.get("phonetic"),
            }
            english_sources = [song.get("title_english") or ""]
            primary_title = str(song.get("title") or "")
            if not english_sources[0] and primary_title and not _CJK_NAME_PATTERN.search(primary_title):
                english_sources.append(primary_title)
            for english in english_sources:
                if not english:
                    continue
                names.update(
                    part.strip()
                    for part in re.split(r"[\s\-–—:：]+", english)
                    if len(part.strip()) >= 4 and re.fullmatch(r"[A-Za-z0-9']+", part.strip())
                )
            names |= self._pinyin_variants(song.get("title") or "")
            normalized = {_normalize_answer(n) for n in names if n}
            normalized.discard("")
            song_search_names[song["id"]] = sorted(normalized)
            for name in normalized:
                song_exact_map.setdefault(name, set()).add(song["id"])
        self._song_exact_map = song_exact_map
        self._song_search_names = song_search_names

        self._data_ready = bool(self.songs and self.cards and self.characters)
        logger.info(
            f"[OurNotes] 索引已重建：{len(self.songs)} 首歌 / {len(self.cards)} 张卡 / "
            f"{len(self.characters)} 个角色。"
        )

    # ---------- 答案判定 ----------

    def _is_known_character_answer(self, text: str) -> bool:
        return _normalize_answer(text) in self._character_alias_map

    @staticmethod
    def _similarity(a: str, b: str, *, min_score: float = 0.0) -> float:
        if not a or not b:
            return 0.0
        if a == b:
            return 1.0
        la, lb = len(a), len(b)
        shorter, longer = (la, lb) if la <= lb else (lb, la)
        if a in b or b in a:
            return shorter / max(1, longer)
        if min_score > 0.0 and (2.0 * shorter) / max(1, la + lb) < min_score:
            return 0.0
        matcher = SequenceMatcher(None, a, b)
        if min_score > 0.0 and matcher.quick_ratio() < min_score:
            return 0.0
        return matcher.ratio()

    def _match_song_text(self, text: str) -> tuple[set[int], set[int], float]:
        """返回 (精确命中的歌曲集合, 最佳模糊匹配歌曲集合, 相似度)。"""
        key = _normalize_answer(text)
        if not key:
            return set(), set(), 0.0
        exact = self._song_exact_map.get(key)
        if exact:
            return set(exact), set(), 1.0

        best_ids: set[int] = set()
        best_score = 0.0
        for song_id, names in self._song_search_names.items():
            song_best = 0.0
            for name in names:
                floor = max(best_score, song_best, 0.55)
                score = self._similarity(key, name, min_score=floor)
                if score > song_best:
                    song_best = score
            if song_best > best_score + 1e-9:
                best_score = song_best
                best_ids = {song_id}
            elif best_score > 0.0 and abs(song_best - best_score) <= 1e-9:
                best_ids.add(song_id)
        return set(), best_ids, best_score

    def _is_known_song_answer(self, text: str) -> bool:
        exact, best_ids, score = self._match_song_text(text)
        if exact:
            return True
        key = _normalize_answer(text)
        if len(key) < 2:
            return False
        # 与 _check_song_answer 判定阈值对齐，避免闲聊落入 0.62~0.72 被误记为失败作答
        threshold = 0.72 if len(key) >= 4 else 0.82
        return bool(best_ids) and score >= threshold

    def _check_card_answer(self, card: dict, text: str) -> bool:
        key = _normalize_answer(text)
        if not key:
            return False
        matched = self._character_alias_map.get(key)
        if not matched:
            return False
        return bool(matched & set(card.get("character_ids") or []))

    def _check_song_answer(self, song: dict, text: str) -> bool:
        exact, best_ids, score = self._match_song_text(text)
        if exact:
            # 精确命中其他歌曲时不能模糊算到当前歌曲。
            return song["id"] in exact
        key = _normalize_answer(text)
        if len(key) < 2:
            return False
        threshold = 0.72 if len(key) >= 4 else 0.82
        return song["id"] in best_ids and score >= threshold

    # ---------- 平台 / 账号 ----------

    @staticmethod
    def _get_event_platform_name(event: AstrMessageEvent) -> str:
        getter = getattr(event, "get_platform_name", None)
        try:
            platform_name = getter() if callable(getter) else DEFAULT_PLATFORM_NAME
        except Exception:  # noqa: BLE001
            platform_name = DEFAULT_PLATFORM_NAME
        name = str(platform_name or DEFAULT_PLATFORM_NAME).strip().lower()
        if name in OFFICIAL_PLATFORM_NAMES:
            return OFFICIAL_PLATFORM_NAME
        return name

    def _is_qq_official_event(self, event: AstrMessageEvent) -> bool:
        return self._get_event_platform_name(event) == OFFICIAL_PLATFORM_NAME

    @staticmethod
    def _norm_id(value: object) -> str:
        return str(value or "").strip().casefold()

    @staticmethod
    def _get_event_openid(event: AstrMessageEvent) -> str:
        """per_user_replace 后原始 openid 只在中央插件的 extra 里。"""
        getter = getattr(event, "get_extra", None)
        if callable(getter):
            try:
                return str(getter("mzkbot_openid") or "").strip()
            except Exception:
                return ""
        return ""

    async def _is_bound_qq_sender(self, event: AstrMessageEvent, user_id: str) -> bool:
        """判断官机事件是否已被中央绑定插件替换为绑定 QQ。"""
        openid = self._get_event_openid(event)
        if openid:
            return self._norm_id(openid) != self._norm_id(user_id)
        return await asyncio.to_thread(self.db.count_qq_bindings, user_id) > 0

    async def _get_account_identity(self, event: AstrMessageEvent) -> tuple[str, str]:
        platform_name = self._get_event_platform_name(event)
        raw_user_id = str(event.get_sender_id())
        if platform_name == OFFICIAL_PLATFORM_NAME and await self._is_bound_qq_sender(
            event, raw_user_id
        ):
            return raw_user_id, DEFAULT_PLATFORM_NAME
        resolved = await asyncio.to_thread(
            self.db.resolve_user_id, platform_name, raw_user_id
        )
        if str(resolved) != raw_user_id:
            return str(resolved), DEFAULT_PLATFORM_NAME
        return raw_user_id, platform_name

    def _is_at_bot(self, event: AstrMessageEvent) -> bool:
        """群聊要求 @ 机器人；私聊/C2C 直接放行。"""
        if not event.get_group_id():
            return True
        self_id = str(getattr(event.message_obj, "self_id", "") or "").strip()
        for comp in getattr(event.message_obj, "message", None) or []:
            if isinstance(comp, Comp.At):
                comp_qq = str(getattr(comp, "qq", ""))
                if not self_id or comp_qq == self_id:
                    return True
        return False

    # ---------- 权限 / 配置 ----------

    def _is_group_allowed(self, event: AstrMessageEvent) -> bool:
        whitelist = {str(x) for x in self.config.get("group_whitelist", [])}
        if not whitelist:
            return True
        group_id = event.get_group_id()
        return bool(group_id and str(group_id) in whitelist)

    def _get_whitelist_reject_message(self) -> Optional[str]:
        msg = self.config.get("whitelist_reject_message", "")
        if msg and str(msg).strip():
            return str(msg).strip()
        return None

    def _is_user_blacklisted(self, user_id: str) -> bool:
        uid = self._norm_id(user_id)
        if not uid:
            return False
        blacklist = {
            self._norm_id(x)
            for x in self.config.get("blacklist", [])
            if str(x or "").strip()
        }
        return uid in blacklist

    def _is_event_user_blacklisted(
        self, event: AstrMessageEvent, canonical_user_id: Optional[str] = None
    ) -> bool:
        # per_user_replace 后 sender 是绑定 QQ，黑名单里写 openid 时必须一起查。
        candidates = {self._norm_id(event.get_sender_id())}
        if canonical_user_id is not None:
            candidates.add(self._norm_id(canonical_user_id))
        openid = self._get_event_openid(event)
        if openid:
            candidates.add(self._norm_id(openid))
        candidates.discard("")
        return any(self._is_user_blacklisted(uid) for uid in candidates)

    def _is_super_user(self, user_id: str) -> bool:
        uid = self._norm_id(user_id)
        if not uid:
            return False
        super_users = {
            self._norm_id(x)
            for x in self.config.get("super_users", [])
            if str(x or "").strip()
        }
        return bool(super_users) and uid in super_users

    def _is_event_super_user(
        self, event: AstrMessageEvent, canonical_user_id: Optional[str] = None
    ) -> bool:
        candidates = {self._norm_id(event.get_sender_id())}
        if canonical_user_id is not None:
            candidates.add(self._norm_id(canonical_user_id))
        openid = self._get_event_openid(event)
        if openid:
            candidates.add(self._norm_id(openid))
        candidates.discard("")
        if any(self._is_super_user(uid) for uid in candidates):
            return True
        # 未配置 super_users 时兼容 AstrBot 原生管理员判定（event.is_admin()）
        has_configured = any(str(x or "").strip() for x in self.config.get("super_users", []))
        if not has_configured:
            fn = getattr(event, "is_admin", None)
            try:
                return bool(fn()) if callable(fn) else bool(fn)
            except Exception:
                return False
        return False

    def _get_display_name(self, user_id: str, original_name: Optional[str] = None) -> str:
        if self._is_user_blacklisted(user_id):
            return "[此用户已被BOT拉黑]"
        return original_name if original_name else "未知用户"

    def _get_quick_entries(self) -> list[str]:
        entries = self.config.get("quick_entries")
        if not entries:
            return []
        return [str(x).strip() for x in entries if str(x).strip()]

    # ---------- 官机 markdown ----------

    def _build_connect_link(
        self, command: str, self_id: str, show: Optional[str] = None
    ) -> str:
        template = self.config.get("connect_link_template")
        if template is None or any(
            marker in str(template) for marker in _LEGACY_TEMPLATE_MARKERS
        ):
            template = DEFAULT_CONNECT_TEMPLATE
        template = str(template).strip()
        if not template:
            return f"（连接：@{self_id} {command}）"
        display = show or command
        at_text = f"@{self_id} {command}"
        format_kwargs = {
            "name": display,
            "command": command,
            "self_id": self_id,
            "at_text": at_text,
            "encoded_command": quote(command, safe=""),
            "encoded_name": quote(display, safe=""),
            "encoded_at_text": quote(at_text, safe=""),
        }
        try:
            return template.format(**format_kwargs)
        except (KeyError, ValueError, IndexError) as exc:
            logger.warning(f"[OurNotes] 官机链接模板格式无效，已回退默认模板: {exc}")
            return DEFAULT_CONNECT_TEMPLATE.format(**format_kwargs)

    def _get_official_connect_id(self, event: AstrMessageEvent) -> str:
        return self._get_official_self_id(event)

    def _get_official_self_id(self, event: AstrMessageEvent) -> str:
        return str(getattr(event.message_obj, "self_id", "") or "").strip()

    async def _send_markdown_text(self, event: AstrMessageEvent, text: str) -> None:
        try:
            result = event.make_result()
            result.chain = [Comp.Plain(text)]
            result.use_markdown(True)
            await event.send(result)
        except Exception as exc:  # noqa: BLE001 - 官机无 markdown 权限时自动降级纯文本
            logger.warning(f"[OurNotes] 官机 Markdown 发送失败，降级纯文本: {exc}")
            plain = re.sub(
                r'<qqbot-cmd-input[^>]*show="([^"]+)"[^>]*/>',
                lambda m: f"[{unquote(m.group(1))}]",
                text,
            )
            await event.send(event.plain_result(plain))

    def _build_footer(self, event: AstrMessageEvent, game: Optional[str] = None) -> list[str]:
        """结算消息尾部：官机附当前游戏的个人分数、排行榜与快捷入口按钮。

        官机按钮一律不带 on 前缀（官机指令本身就是按钮形式），普通 QQ 不加按钮。
        """
        if self._get_event_platform_name(event) != OFFICIAL_PLATFORM_NAME:
            return []
        self_id = self._get_official_connect_id(event)
        if not self_id:
            return []

        game_key = game or GAME_SONG
        label = GAME_LABELS.get(game_key, "")
        rank_name = f"{label}排行榜" if label else "排行榜"
        score_name = f"{label}个人分数" if label else "分数"

        lines = [
            "  ".join(
                self._build_connect_link(name, self_id)
                for name in (score_name, rank_name)
            )
        ]
        entries = [_strip_on_prefix(e) for e in self._get_quick_entries()]
        entries = [e for e in entries if e]
        if entries:
            lines.append("快捷入口：")
            lines.append(
                "  ".join(
                    self._build_connect_link(name, self_id) for name in entries
                )
            )
        return lines

    def _append_official_buttons(
        self, text: str, event: AstrMessageEvent, include_answer: bool = True
    ) -> str:
        if self._get_event_platform_name(event) != OFFICIAL_PLATFORM_NAME:
            return text
        self_id = self._get_official_connect_id(event)
        if not self_id:
            return text
        parts = []
        if include_answer:
            parts.append(self._build_connect_link("答 ", self_id, show="点击回答"))
        parts.append(self._build_connect_link("退出本局", self_id))
        return text + "\n" + "  ".join(parts)

    # ---------- 开局条件 ----------

    def _session_lock(self, session_id: str) -> asyncio.Lock:
        lock = self.session_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self.session_locks[session_id] = lock
        return lock

    async def _check_start_conditions(
        self, event: AstrMessageEvent, game: str
    ) -> tuple[bool, Optional[str]]:
        if not self._is_group_allowed(event):
            return False, self._get_whitelist_reject_message()

        if not self._data_ready:
            return False, "题库还在初始化，请稍后再试"

        session_id = _normalized_session_id(event)
        if session_id in self.active_sessions:
            return False, "当前已有对局在进行，请先结束"

        debug_mode = bool(self.config.get("debug_mode", False))
        if not debug_mode:
            cooldown = int(self.config.get("game_cooldown_seconds", 10) or 0)
            elapsed = time.time() - self.last_game_end_time.get(session_id, 0)
            if elapsed < cooldown:
                remaining = cooldown - elapsed
                display = f"{remaining:.1f}" if remaining < 1 else str(int(remaining))
                return False, f"冷却中，请 {display} 秒后再试"

        user_id, platform = await self._get_account_identity(event)
        if self._is_event_user_blacklisted(event, user_id):
            return False, "你已被限制使用该功能"

        if not debug_mode:
            raw_limit = self.config.get("daily_play_limit", 10)
            daily_limit = 10 if raw_limit is None or raw_limit == "" else int(raw_limit)
            per_game = bool(self.config.get("daily_limit_per_game", False))
            can_play = await asyncio.to_thread(
                self.db.can_play_today,
                user_id,
                platform,
                game,
                daily_limit,
                per_game,
            )
            if not can_play:
                return (
                    False,
                    f"今日次数已用完（上限 {daily_limit} 次）",
                )
        return True, None

    async def _consume_daily_play(
        self, event: AstrMessageEvent, game: str, user_id: str, user_name: str, platform: str
    ) -> None:
        if bool(self.config.get("debug_mode", False)):
            return
        await asyncio.to_thread(
            self.db.update_user_play, user_id, user_name, platform, game
        )

    # ---------- 资源加载 ----------

    async def _load_card_image(self, card: dict) -> Optional[Image.Image]:
        return await self.assets.fetch_image(card["image_key"])

    def _pick_avoiding_recent(
        self, session_id: str, game: str, pool: list[dict]
    ) -> dict:
        if not session_id:
            return random.choice(pool)
        key = (session_id, game)
        dq = self._recent_ids.get(key)
        if dq is None:
            dq = deque(maxlen=20)
            self._recent_ids[key] = dq
        recent_set = set(dq)
        filtered = [item for item in pool if item["id"] not in recent_set]
        chosen = random.choice(filtered if filtered else pool)
        dq.append(chosen["id"])
        return chosen

    async def _load_random_card(self) -> Optional[tuple[dict, Image.Image]]:
        if not self.cards:
            return None
        session_id = self._pick_session_var.get()
        tried: set[int] = set()
        max_attempts = min(6, len(self.cards))
        for _ in range(max_attempts):
            candidates = [c for c in self.cards if c["id"] not in tried]
            if not candidates:
                break
            card = self._pick_avoiding_recent(session_id, GAME_CARD, candidates)
            tried.add(card["id"])
            try:
                # 单次尝试限制 30s，配合整体开局总超时防止慢源长期锁群。
                image = await asyncio.wait_for(
                    self._load_card_image(card), timeout=30
                )
            except asyncio.TimeoutError:
                image = None
            if image is not None:
                return card, image
        return None

    async def _load_jacket_image(self, song: dict) -> Optional[Image.Image]:
        return await self.assets.fetch_image(song["jacket_key"])

    async def _load_jacket_image_bounded(
        self, song: dict, timeout: int = 15
    ) -> Optional[Image.Image]:
        try:
            return await asyncio.wait_for(self._load_jacket_image(song), timeout=timeout)
        except asyncio.TimeoutError:
            return None

    async def _load_random_jacket_song(self) -> Optional[tuple[dict, Image.Image]]:
        if not self.songs:
            return None
        session_id = self._pick_session_var.get()
        tried: set[int] = set()
        max_attempts = min(6, len(self.songs))
        for _ in range(max_attempts):
            candidates = [s for s in self.songs if s["id"] not in tried]
            if not candidates:
                break
            song = self._pick_avoiding_recent(session_id, GAME_JACKET, candidates)
            tried.add(song["id"])
            try:
                image = await asyncio.wait_for(
                    self._load_jacket_image(song), timeout=25
                )
            except asyncio.TimeoutError:
                image = None
            if image is not None:
                return song, image
        return None

    async def _pick_song_and_clip(
        self, mode_key: str
    ) -> Optional[tuple[dict, str, int, str, str]]:
        """返回 (song, clip_path, score, game_type, effect_display)。"""
        if not self.songs:
            return None
        session_id = self._pick_session_var.get()
        tried: set[int] = set()
        max_attempts = min(5, len(self.songs))

        if mode_key == "random":
            speed, reverse, score, display = self.audio.get_random_mode()
            game_type = "guess_song_random"
        elif mode_key == "speed":
            speed, reverse, score, display = 2.0, False, int(
                self.config.get("song_2x_score", 1) or 1
            ), "2倍速"
            game_type = "guess_song_speed_2x"
        elif mode_key == "reverse":
            speed, reverse, score, display = 1.0, True, int(
                self.config.get("song_reverse_score", 1) or 1
            ), "倒放"
            game_type = "guess_song_reverse"
        else:
            speed, reverse, score, display = 1.0, False, 1, "普通"
            game_type = "guess_song_normal"

        for _ in range(max_attempts):
            candidates = [s for s in self.songs if s["id"] not in tried]
            if not candidates:
                break
            song = self._pick_avoiding_recent(session_id, GAME_SONG, candidates)
            tried.add(song["id"])
            try:
                clip_path = await asyncio.wait_for(
                    self.audio.get_song_clip(song, speed=speed, reverse=reverse),
                    timeout=45,
                )
            except asyncio.TimeoutError:
                logger.warning(f"[OurNotes] 音频处理超时，跳过歌曲 {song.get('title')}")
                clip_path = None
            if clip_path:
                return song, clip_path, score, game_type, display
        return None

    # ---------- 通用发送 ----------

    async def _send_intro(
        self,
        event: AstrMessageEvent,
        intro_text: str,
        *,
        options_count: int = 0,
        game: str = "",
    ) -> None:
        if self._get_event_platform_name(event) == OFFICIAL_PLATFORM_NAME:
            if bool(self.config.get("native_buttons_enabled", True)) and can_use_native_keyboard(event):
                sent = await self.qq_buttons.send_text(
                    self.context,
                    event,
                    intro_text,
                    round_intro_buttons(options_count=options_count, game=game),
                )
                if sent:
                    return
            await self._send_markdown_text(
                event,
                self._append_official_buttons(
                    intro_text, event, include_answer=(options_count == 0)
                ),
            )
        else:
            await event.send(event.plain_result(intro_text))

    async def _send_official_settlement(
        self,
        event: AstrMessageEvent,
        game: str,
        result_text: str,
    ) -> None:
        if bool(self.config.get("native_buttons_enabled", True)) and can_use_native_keyboard(event):
            cooldown = int(self.config.get("game_cooldown_seconds", 10) or 0)
            payload_text = (
                f"{result_text}\n冷却 {cooldown} 秒后可再来一局"
                if cooldown > 0
                else result_text
            )
            sent = await self.qq_buttons.send_text(
                self.context,
                event,
                payload_text,
                round_settlement_buttons(game, self._get_quick_entries()),
            )
            if sent:
                return
        footer = self._build_footer(event, game)
        md = result_text + ("\n" + "\n".join(footer) if footer else "")
        await self._send_markdown_text(event, md)

    async def _send_image_path(
        self, event: AstrMessageEvent, path: Optional[str]
    ) -> None:
        if path:
            await event.send(event.chain_result([Comp.Image(file=str(path))]))

    @staticmethod
    def _clean_effect_label(label: str) -> str:
        return label.replace("(", "·").replace(")", "").replace("（", "·").replace("）", "")

    async def _safe_send_plain(
        self, event: AstrMessageEvent, text: str
    ) -> bool:
        try:
            await event.send(event.plain_result(text))
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[OurNotes] 发送提示消息失败: {exc}")
            return False

    async def _send_reveal_image(
        self, event: AstrMessageEvent, round_data: Round
    ) -> None:
        def _compress_and_close(img: Image.Image) -> Optional[str]:
            try:
                return self.images.compress_image(img, 900, 90, "answer")
            finally:
                try:
                    img.close()
                except Exception:
                    pass

        async def _do_send() -> None:
            image = None
            try:
                if round_data.reveal_key:
                    image = await self.assets.fetch_image(
                        round_data.reveal_key, timeout=REVEAL_IMAGE_TIMEOUT
                    )
                if image is None and round_data.reveal_fallback_key:
                    image = await self.assets.fetch_image(
                        round_data.reveal_fallback_key, timeout=REVEAL_IMAGE_TIMEOUT
                    )
                if image is None:
                    return
                owned_image = image
                image = None
                compressed = await asyncio.to_thread(_compress_and_close, owned_image)
            finally:
                if image is not None:
                    try:
                        image.close()
                    except Exception:
                        pass
            if compressed:
                await event.send(event.chain_result([Comp.Image(file=compressed)]))

        try:
            await asyncio.wait_for(_do_send(), timeout=REVEAL_IMAGE_TIMEOUT)
        except asyncio.TimeoutError:
            logger.warning(f"[OurNotes] 答案图加载/发送超时 ({round_data.reveal_key})")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[OurNotes] 答案图发送失败: {exc}")

    # ---------- 持久化状态机（热重载不断局） ----------

    def _build_round_obj(self, r: dict) -> Round:
        game = r["game"]
        song = r.get("song")
        card = r.get("card")
        return Round(
            game=game,
            score=int(r.get("score", 0) or 0),
            effect_name=str(r.get("effect_name") or ""),
            song=song,
            card=card,
            mode_key=str(r.get("mode_key") or "normal"),
            game_type=str(r.get("game_type") or ""),
            correct_answer_num=int(r.get("correct_answer_num", 0) or 0),
            options=list(r.get("options") or ()),
            display_answer=str(r.get("display_answer") or ""),
            reveal_key=str(r.get("reveal_key") or ""),
            reveal_fallback_key=str(r.get("reveal_fallback_key") or ""),
        )

    def _save_runtime_state(self) -> None:
        if not self._runtime_restored and not self._rounds:
            return
        try:
            now = time.time()
            cooldown_keep = max(60, int(self.config.get("game_cooldown_seconds", 10) or 0) * 2)
            recent_serialized = {
                f"{sid}\t{game}": list(dq)
                for (sid, game), dq in self._recent_ids.items()
                if dq
            }
            payload = {
                "last_game_end_time": {
                    sid: float(ts)
                    for sid, ts in self.last_game_end_time.items()
                    if now - ts <= cooldown_keep
                },
                "recent_ids": recent_serialized,
                "rounds": self._rounds,
            }
            self.runtime_store.save_sync(payload)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[OurNotes] 序列化运行时状态失败: {exc}")

    def _restore_runtime_state(self) -> None:
        if self._runtime_restored:
            return
        self._runtime_restored = True
        data = self.runtime_store.load()
        if not data:
            return
        now = time.time()
        saved_at = float(data.get("saved_at", 0) or 0)
        cooldowns = data.get("last_game_end_time") or {}
        if isinstance(cooldowns, dict):
            cooldown_keep = max(60, int(self.config.get("game_cooldown_seconds", 10) or 0) * 2)
            for sid, ts in cooldowns.items():
                try:
                    t = float(ts)
                    if now - t <= cooldown_keep:
                        self.last_game_end_time[str(sid)] = t
                except (TypeError, ValueError):
                    pass
        recent = data.get("recent_ids") or {}
        if isinstance(recent, dict):
            maxlen = 25
            for raw_k, vals in recent.items():
                if "\t" not in str(raw_k) or not isinstance(vals, list):
                    continue
                sid, game = str(raw_k).split("\t", 1)
                dq = deque(maxlen=maxlen)
                for v in vals[-maxlen:]:
                    try:
                        dq.append(int(v))
                    except (TypeError, ValueError):
                        pass
                if dq:
                    self._recent_ids[(sid, game)] = dq

        restored_rounds = 0
        rounds = data.get("rounds") or {}
        if isinstance(rounds, dict) and (now - saved_at) <= MAX_SNAPSHOT_AGE_SEC:
            for sid, r in rounds.items():
                if not isinstance(r, dict) or r.get("game") not in GAMES:
                    continue
                sid_s = str(sid)
                if sid_s in self._rounds:
                    continue
                r["reloaded"] = True
                self._rounds[sid_s] = r
                self.active_sessions.add(sid_s)
                self.game_sessions[sid_s] = self._build_round_obj(r)
                restored_rounds += 1
        if restored_rounds:
            logger.info(f"[OurNotes] 已从快照恢复 {restored_rounds} 个进行中对局")
            self._wake_watchdog()

    def _wake_watchdog(self) -> None:
        if self._watchdog_event is not None:
            self._watchdog_event.set()

    def _remember_round_event(self, session_id: str, event: Optional[AstrMessageEvent]) -> None:
        if event is None:
            return
        bucket = self._round_events.setdefault(session_id, [])
        msg_obj = getattr(event, "message_obj", None)
        msg_id = str(getattr(msg_obj, "message_id", "") or "").strip() if msg_obj is not None else ""
        bucket[:] = [
            (ts, ev)
            for ts, ev in bucket
            if ev is not event
            and not (
                msg_id
                and str(getattr(getattr(ev, "message_obj", None), "message_id", "") or "").strip() == msg_id
            )
        ]
        bucket.append((time.time(), event))
        if len(bucket) > 6:
            del bucket[:-6]

    def _pick_settlement_event(self, session_id: str) -> Optional[AstrMessageEvent]:
        bucket = self._round_events.get(session_id)
        if not bucket:
            return None
        r = self._rounds.get(session_id)
        is_off = bool(r and r.get("is_official"))
        now = time.time()
        for ts, ev in reversed(bucket):
            if not is_off or (now - ts) < 270.0:
                return ev
        return None

    def _register_round(
        self,
        session_id: str,
        state: dict,
        round_data: Round,
        *,
        event: Optional[AstrMessageEvent] = None,
    ) -> None:
        self._rounds[session_id] = state
        self.active_sessions.add(session_id)
        self.game_sessions[session_id] = round_data
        self._remember_round_event(session_id, event)
        self._save_runtime_state()
        self._wake_watchdog()

    async def _round_watchdog_loop(self) -> None:
        while not self._stopping:
            try:
                if not self._rounds:
                    if self._watchdog_event is None:
                        await asyncio.sleep(0.5)
                        continue
                    self._watchdog_event.clear()
                    await self._watchdog_event.wait()
                    continue
                now = time.time()
                due: list[tuple[str, str]] = []
                for sid, r in list(self._rounds.items()):
                    if r.get("first_correct_time") is not None:
                        bd = float(r.get("bonus_deadline_ts") or 0)
                        if bd <= 0 or now >= bd:
                            due.append((sid, "bonus"))
                    else:
                        dd = float(r.get("deadline_ts") or 0)
                        if dd > 0 and now >= dd:
                            due.append((sid, "timeout"))
                for sid, reason in due:
                    if self._stopping:
                        break
                    settle_ev = self._pick_settlement_event(sid)
                    await self._finalize_round(sid, event=settle_ev, reason=reason)
                await asyncio.sleep(0.4)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[OurNotes] 对局看门狗异常: {exc}")
                await asyncio.sleep(1.0)

    async def _send_proactive_settlement(
        self, r: dict, result_text: str, round_data: Round
    ) -> None:
        if r.get("is_official"):
            tag = "重载后结算" if r.get("reloaded") else "结算跳过"
            logger.info(
                f"[OurNotes] 官机对局 {r.get('session_id')} {tag}（无可用被动回复 msg_id，战绩已落库）"
            )
            return
        send_fn = getattr(self.context, "send_message", None)
        if not callable(send_fn) or MessageChain is None:
            return
        chain_items: list = [Comp.Plain(result_text)]
        image = None
        try:
            if round_data.reveal_key:
                image = await self.assets.fetch_image(
                    round_data.reveal_key, timeout=REVEAL_IMAGE_TIMEOUT
                )
            if image is None and round_data.reveal_fallback_key:
                image = await self.assets.fetch_image(
                    round_data.reveal_fallback_key, timeout=REVEAL_IMAGE_TIMEOUT
                )
            if image is not None:
                compressed = await asyncio.to_thread(
                    self.images.compress_image, image, 900, 90, "answer"
                )
                if compressed:
                    chain_items.append(Comp.Image(file=compressed))
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[OurNotes] 主动结算答案图加载失败: {exc}")
        finally:
            if image is not None:
                try:
                    image.close()
                except Exception:
                    pass
        try:
            await send_fn(r["umo"], MessageChain(chain=chain_items))
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[OurNotes] 主动发送结算失败: {exc}")

    async def _finalize_round(
        self,
        session_id: str,
        *,
        event: Optional[AstrMessageEvent] = None,
        reason: str = "timeout",
    ) -> Optional[str]:
        lock = self._session_lock(session_id)
        async with lock:
            r = self._rounds.pop(session_id, None)
            if r is None:
                return None
            self._round_events.pop(session_id, None)
            self.active_sessions.discard(session_id)
            self.game_sessions.pop(session_id, None)
            self.last_game_end_time[session_id] = time.time()
            self._save_runtime_state()

        game = r["game"]
        score = int(r.get("score", 0) or 0)
        initiator_id = str(r.get("initiator_id") or "")
        initiator_name = str(r.get("initiator_name") or initiator_id)
        initiator_platform = str(r.get("initiator_platform") or DEFAULT_PLATFORM_NAME)
        correct_players: dict[str, dict] = dict(r.get("correct_players") or {})
        any_genuine_attempt = bool(r.get("any_genuine_attempt", False))
        total_guesses = int(r.get("total_guesses", 0) or 0)
        round_data = self._build_round_obj(r)

        if game == GAME_SONG:
            if not any_genuine_attempt and initiator_id:
                await asyncio.to_thread(
                    self.db.update_stats,
                    initiator_id,
                    initiator_name,
                    initiator_platform,
                    GAME_SONG,
                    0,
                    False,
                )
            song = r.get("song") or {}
            band_name = str(song.get("band_name") or "").strip()
            correct_name = f"{song.get('title', '')}（{band_name}）" if band_name else str(song.get("title", ""))
        else:
            batch_records: list[tuple[str, str, str, str, int, bool]] = []
            for failed in r.get("failed_attempters") or []:
                fkey = encode_user_key(failed["user_id"], failed["platform"])
                if fkey in correct_players:
                    continue
                batch_records.append(
                    (failed["user_id"], failed["name"], failed["platform"], game, 0, False)
                )
            for k, winner in correct_players.items():
                wuid, wplat = decode_user_key(k)
                batch_records.append((wuid, winner["name"], wplat, game, score, True))
            if not any_genuine_attempt and initiator_id:
                batch_records.append(
                    (initiator_id, initiator_name, initiator_platform, game, 0, False)
                )
            if batch_records:
                await asyncio.to_thread(self.db.update_stats_batch, batch_records)

            if game == GAME_CARD:
                card = r.get("card") or {}
                extra_tags = []
                if card.get("kind") == "support" and card.get("title"):
                    extra_tags.append(str(card["title"]))
                if card.get("rarity_label"):
                    extra_tags.append(str(card["rarity_label"]))
                extra_tags.append("成员卡" if card.get("kind") == "member" else "支援卡")
                correct_name = f"{round_data.display_answer}（{' · '.join(extra_tags)}）"
            else:
                song = r.get("song") or {}
                band_name = str(song.get("band_name") or "").strip()
                correct_name = f"{song.get('title', '')}（{band_name}）" if band_name else str(song.get("title", ""))

        if correct_players:
            names = "、".join(p["name"] for p in correct_players.values())
            if len(correct_players) == 1:
                result_text = f"{names}答对了（+{score} 分）\n答案是 {correct_name}"
            else:
                result_text = f"{names}答对了（每人 +{score} 分）\n答案是 {correct_name}"
        elif reason == "quit":
            result_text = f"本局已结束，答案是 {correct_name}"
        elif total_guesses > 0:
            result_text = f"没人答对，答案是 {correct_name}"
        else:
            result_text = f"时间到了，答案是 {correct_name}"

        if event is not None:
            if r.get("is_official"):
                await self._send_official_settlement(event, game, result_text)
            else:
                await self._safe_send_plain(event, result_text)
            await self._send_reveal_image(event, round_data)
        else:
            await self._send_proactive_settlement(r, result_text, round_data)
        return result_text

    async def _handle_round_input(self, answer_event: AstrMessageEvent) -> tuple[bool, Optional[str]]:
        session_id = _normalized_session_id(answer_event)
        lock = self._session_lock(session_id)
        finalize_reason: Optional[str] = None
        async with lock:
            r = self._rounds.get(session_id)
            if not r:
                return False, None
            game = r["game"]
            is_official = bool(r.get("is_official", False))
            if is_official and not self._is_at_bot(answer_event):
                return False, None

            raw_text = (getattr(answer_event, "message_str", "") or "").strip()
            stripped = _strip_command_prefix(raw_text)
            if not stripped:
                return False, None
            answer_text = stripped if game == GAME_SONG else _strip_answer_prefix(stripped)
            feedback_on = bool(self.config.get("wrong_answer_feedback", True)) and not is_official

            if stripped in ("仅退出本局", "退出本局"):
                user_id, _ = await self._get_account_identity(answer_event)
                if self._is_event_user_blacklisted(answer_event, user_id):
                    return True, None
                if r.get("correct_players"):
                    return True, None
                if user_id != str(r.get("initiator_id") or "") and not self._is_event_super_user(answer_event, user_id):
                    if feedback_on:
                        await self._safe_send_plain(answer_event, "只有发起者可以结束本局")
                    return True, None
                finalize_reason = "quit"
            elif game == GAME_SONG:
                if not (stripped.isascii() and stripped.isdigit()):
                    return False, None
                answer_num = int(stripped)
                options = r.get("options") or []
                if not (1 <= answer_num <= len(options)):
                    return False, None
                user_id, platform = await self._get_account_identity(answer_event)
                if self._is_event_user_blacklisted(answer_event, user_id):
                    return True, None
                self._remember_round_event(session_id, answer_event)
                key = encode_user_key(user_id, platform)
                correct_players = r.setdefault("correct_players", {})
                if key in correct_players:
                    return True, None
                guesses_per_user = int(r.get("guesses_per_user", 2) or 2)
                user_counts = r.setdefault("user_guess_counts", {})
                user_tried = r.setdefault("user_tried_nums", {})
                if user_counts.get(key, 0) >= guesses_per_user:
                    if feedback_on and r.get("first_correct_time") is None:
                        await self._safe_send_plain(
                            answer_event,
                            f"你本轮的 {guesses_per_user} 次机会已用完",
                        )
                    return True, None
                if answer_num in user_tried.get(key, []):
                    if feedback_on and r.get("first_correct_time") is None:
                        await self._safe_send_plain(
                            answer_event,
                            f"{answer_num} 号已经猜过了，换一个吧",
                        )
                    return True, None

                is_correct = answer_num == int(r.get("correct_answer_num", 0) or 0)
                user_name = answer_event.get_sender_name() or user_id
                now = time.time()
                score = int(r.get("score", 0) or 0)
                reward_valid_time = max(0, int(r.get("reward_valid_time", 0) or 0))
                max_guess_attempts = int(r.get("max_guess_attempts", 0) or 0)
                score_to_add = 0

                if is_correct:
                    if r.get("first_correct_time") is None:
                        r["first_correct_time"] = now
                        score_to_add = score
                        correct_players[key] = {"name": user_name, "score": score}
                        if reward_valid_time > 0:
                            r["bonus_deadline_ts"] = now + reward_valid_time
                            self._wake_watchdog()
                        else:
                            r["bonus_deadline_ts"] = now
                            finalize_reason = "win"
                    elif reward_valid_time > 0 and now - float(r["first_correct_time"]) <= reward_valid_time:
                        score_to_add = score
                        correct_players[key] = {"name": user_name, "score": score}
                    else:
                        return True, None
                elif r.get("first_correct_time") is not None:
                    return True, None

                user_tried.setdefault(key, []).append(answer_num)
                user_counts[key] = user_counts.get(key, 0) + 1
                r["total_guesses"] = int(r.get("total_guesses", 0) or 0) + 1
                r["any_genuine_attempt"] = True
                if max_guess_attempts > 0 and r["total_guesses"] >= max_guess_attempts and not correct_players:
                    finalize_reason = "max_attempts"

                self._save_runtime_state()
                try:
                    await asyncio.to_thread(
                        self.db.update_stats,
                        user_id,
                        user_name,
                        platform,
                        GAME_SONG,
                        score_to_add,
                        is_correct,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(f"[OurNotes] 更新猜歌战绩失败: {exc}")
                if not is_correct and feedback_on and r.get("first_correct_time") is None and finalize_reason is None:
                    rem = max(0, guesses_per_user - user_counts[key])
                    rem_tip = f"还剩 {rem} 次" if rem > 0 else "次数用完了"
                    await self._safe_send_plain(answer_event, f"没猜对，{rem_tip}")
            else:
                if not answer_text:
                    return False, None
                if game == GAME_CARD:
                    if not self._is_known_character_answer(answer_text):
                        return False, None
                else:
                    if not self._is_known_song_answer(answer_text):
                        return False, None
                user_id, platform = await self._get_account_identity(answer_event)
                if self._is_event_user_blacklisted(answer_event, user_id):
                    return True, None
                self._remember_round_event(session_id, answer_event)
                key = encode_user_key(user_id, platform)
                correct_players = r.setdefault("correct_players", {})
                if key in correct_players:
                    return True, None
                user_name = answer_event.get_sender_name() or user_id
                is_correct = (
                    self._check_card_answer(r["card"], answer_text)
                    if game == GAME_CARD
                    else self._check_song_answer(r["song"], answer_text)
                )
                now = time.time()
                reward_valid_time = max(0, int(r.get("reward_valid_time", 0) or 0))
                max_guess_attempts = int(r.get("max_guess_attempts", 0) or 0)

                saved = False
                if is_correct:
                    if r.get("first_correct_time") is None:
                        r["first_correct_time"] = now
                        correct_players[key] = {"name": user_name}
                        r["total_guesses"] = int(r.get("total_guesses", 0) or 0) + 1
                        r["any_genuine_attempt"] = True
                        if reward_valid_time > 0:
                            r["bonus_deadline_ts"] = now + reward_valid_time
                            self._wake_watchdog()
                        else:
                            r["bonus_deadline_ts"] = now
                            finalize_reason = "win"
                    elif reward_valid_time > 0 and now - float(r["first_correct_time"]) <= reward_valid_time:
                        correct_players[key] = {"name": user_name}
                        r["total_guesses"] = int(r.get("total_guesses", 0) or 0) + 1
                        r["any_genuine_attempt"] = True
                    else:
                        return True, None
                else:
                    if r.get("first_correct_time") is not None:
                        return True, None
                    r["total_guesses"] = int(r.get("total_guesses", 0) or 0) + 1
                    r["any_genuine_attempt"] = True
                    hits_limit = (
                        max_guess_attempts > 0
                        and r["total_guesses"] >= max_guess_attempts
                        and not correct_players
                    )
                    recorded = r.setdefault("recorded_attempts", [])
                    if key not in recorded:
                        recorded.append(key)
                        r.setdefault("failed_attempters", []).append(
                            {"user_id": user_id, "platform": platform, "name": user_name}
                        )
                    if hits_limit:
                        finalize_reason = "max_attempts"
                    self._save_runtime_state()
                    saved = True
                    if feedback_on and not hits_limit:
                        msg = (
                            f"不是「{answer_text}」"
                            if game == GAME_CARD
                            else f"不是《{answer_text}》"
                        )
                        await self._safe_send_plain(answer_event, msg)
                if not saved:
                    self._save_runtime_state()

        result_text: Optional[str] = None
        if finalize_reason is not None:
            result_text = await self._finalize_round(
                session_id, event=answer_event, reason=finalize_reason
            )
        return True, result_text

    @_register_on_custom_filter(OnGameInputFilter)
    async def on_game_input(self, event: AstrMessageEvent):
        raw_text = (getattr(event, "message_str", "") or "").strip()
        stripped = _strip_command_prefix(raw_text)
        if stripped not in GameSessionFilter.CONTROL_WORDS and GameSessionFilter._has_unrelated_command_handler(
            event, raw_text, stripped
        ):
            return
        handled, _ = await self._handle_round_input(event)
        if handled:
            event.stop_event()

    # ---------- 猜歌 ----------

    @filter.command(
        "on猜歌",
        alias=_command_aliases(
            "on猜歌", "ournotes猜歌", "moenotes猜歌", "猜歌",
            "on猜歌1", "on猜歌2", "2倍速猜歌", "倒放猜歌",
        ),
    )
    async def start_guess_song(self, event: AstrMessageEvent):
        text = _strip_command_prefix(event.message_str).lower()
        if "随机" in text:
            mode_key = "random"
        elif (
            "2倍速" in text
            or "二倍速" in text
            or re.search(r"猜歌\s*1\b", text)
            or re.search(r"(?:^|\s)1(?:\s|$)", text)
        ):
            mode_key = "speed"
        elif (
            "倒放" in text
            or re.search(r"猜歌\s*2\b", text)
            or re.search(r"(?:^|\s)2(?:\s|$)", text)
        ):
            mode_key = "reverse"
        else:
            mode_key = "normal"
        async for result in self._guess_song_impl(event, mode_key):
            yield result

    @filter.command(
        "随机猜歌",
        alias=_command_aliases(
            "随机猜歌", "on随机猜歌", "ournotes随机猜歌", "moenotes随机猜歌"
        ),
    )
    async def start_random_guess_song(self, event: AstrMessageEvent):
        async for result in self._guess_song_impl(event, "random"):
            yield result

    async def _try_t2i(
        self,
        template_name: str,
        data: dict,
        *,
        umo: Optional[str] = None,
    ) -> Optional[str]:
        if not bool(self.config.get("t2i_render_enabled", True)):
            return None
        render_fn = getattr(self, "html_render", None)
        if not callable(render_fn):
            return None
        timeout = float(self.config.get("t2i_timeout_seconds", 25.0) or 25.0)
        return await self.html_renderer.render_image(
            render_fn,
            template_name,
            data,
            viewport_width=860,
            umo=umo,
            timeout=timeout,
        )

    async def _prepare_song_round(self, mode_key: str):
        picked = await self._pick_song_and_clip(mode_key)
        if not picked:
            return None, "音频加载失败，请稍后再试。"
        song, clip_path, score, game_type, effect_display = picked

        pool = [s for s in self.songs if s["id"] != song["id"]]
        if len(pool) < 11:
            return None, "题库歌曲数量不足，无法生成选项。"
        options = [song] + random.sample(pool, 11)
        random.shuffle(options)
        correct_num = options.index(song) + 1

        jacket_images: list[Optional[Image.Image]] = []
        close_lock = threading.Lock()
        in_worker = False
        should_close = False

        def _close_images(imgs: list[Optional[Image.Image]]) -> None:
            for im in imgs:
                if im is not None:
                    try:
                        im.close()
                    except Exception:
                        pass

        def _build_options_data_safe():
            nonlocal in_worker
            try:
                return self.html_renderer.build_options_data(
                    options,
                    jacket_images,
                    mode_label=effect_display if effect_display != "普通" else "",
                )
            finally:
                with close_lock:
                    in_worker = False
                    do_close = should_close
                if do_close:
                    _close_images(jacket_images)

        def _create_options_image_safe():
            nonlocal in_worker
            try:
                return self.images.create_options_image(
                    options,
                    jacket_images,
                )
            finally:
                with close_lock:
                    in_worker = False
                    do_close = should_close
                if do_close:
                    _close_images(jacket_images)

        jacket_tasks = [
            asyncio.create_task(self._load_jacket_image_bounded(opt))
            for opt in options
        ]
        try:
            try:
                jacket_images = list(await asyncio.gather(*jacket_tasks))
            except BaseException:
                for t in jacket_tasks:
                    if not t.done():
                        t.cancel()
                results = await asyncio.gather(*jacket_tasks, return_exceptions=True)
                for res in results:
                    if isinstance(res, Image.Image):
                        try:
                            res.close()
                        except Exception:
                            pass
                raise
            with close_lock:
                in_worker = True
            opt_data = await asyncio.to_thread(_build_options_data_safe)
            options_image_path = await self._try_t2i(
                "options_card.html",
                opt_data,
                umo=self._pick_session_var.get() or None,
            )
            if not options_image_path:
                with close_lock:
                    in_worker = True
                options_image_path = await asyncio.to_thread(_create_options_image_safe)
        finally:
            with close_lock:
                should_close = True
                do_close = not in_worker
            if do_close:
                _close_images(jacket_images)

        if not options_image_path:
            return None, "生成选项图失败，请稍后再试。"
        return (
            song,
            clip_path,
            score,
            game_type,
            effect_display,
            options,
            correct_num,
            options_image_path,
        ), None

    async def _guess_song_impl(self, event: AstrMessageEvent, mode_key: str):
        session_id = _normalized_session_id(event)
        lock = self._session_lock(session_id)
        play_reserved = False
        reserved_play_date = ""
        initiator_id = ""
        initiator_platform = DEFAULT_PLATFORM_NAME
        initiator_name = ""
        async with lock:
            if self._stopping:
                return
            ok, message = await self._check_start_conditions(event, GAME_SONG)
            if not ok:
                if message:
                    yield event.plain_result(message)
                return
            initiator_id, initiator_platform = await self._get_account_identity(event)
            initiator_name = event.get_sender_name() or initiator_id
            if not bool(self.config.get("debug_mode", False)):
                raw_limit = self.config.get("daily_play_limit", 10)
                daily_limit = 10 if raw_limit is None or raw_limit == "" else int(raw_limit)
                per_game = bool(self.config.get("daily_limit_per_game", False))
                allowed, reserved_play_date = await asyncio.to_thread(
                    self.db.try_consume_daily_play,
                    initiator_id,
                    initiator_name,
                    initiator_platform,
                    GAME_SONG,
                    daily_limit,
                    per_game,
                )
                if not allowed:
                    yield event.plain_result(f"今日次数已用完（上限 {daily_limit} 次）")
                    return
                play_reserved = True
            self.active_sessions.add(session_id)

        game_started = False
        try:
            _tok = self._pick_session_var.set(session_id)
            try:
                prepared, err_msg = await asyncio.wait_for(
                    self._prepare_song_round(mode_key),
                    timeout=SONG_PREPARE_TIMEOUT,
                )
            except asyncio.TimeoutError:
                logger.warning("[OurNotes] 猜歌开局准备超时")
                yield event.plain_result("加载超时，请稍后重试")
                return
            finally:
                self._pick_session_var.reset(_tok)
            if prepared is None:
                yield event.plain_result(err_msg or "音频加载失败，请稍后再试。")
                return
            if self._stopping:
                return
            (
                song,
                clip_path,
                score,
                game_type,
                effect_display,
                options,
                correct_num,
                options_image_path,
            ) = prepared

            timeout_seconds = max(5, int(self.config.get("answer_timeout", 30) or 30))
            guesses_per_user = max(1, int(self.config.get("song_guesses_per_user", 2) or 2))
            max_guess_attempts = int(self.config.get("max_guess_attempts", 10) or 0)
            reward_valid_time = max(0, int(self.config.get("reward_valid_time", 5) or 0))
            is_official = self._get_event_platform_name(event) == OFFICIAL_PLATFORM_NAME

            eff_clean = self._clean_effect_label(effect_display)
            eff_tag = f"（{eff_clean}）" if mode_key != "normal" else ""
            intro = f"猜歌{eff_tag}，{timeout_seconds} 秒，每人 {guesses_per_user} 次"

            round_data = Round(
                game=GAME_SONG,
                score=score,
                effect_name=effect_display,
                song=song,
                mode_key=mode_key,
                game_type=game_type,
                correct_answer_num=correct_num,
                options=options,
                display_answer=song["title"],
                reveal_key=song["jacket_key"],
            )
            self.game_sessions[session_id] = round_data

            # 发送音频 → 开局文字/按钮 → 选项图
            try:
                await event.send(event.chain_result([Comp.Record(file=str(clip_path))]))
                await self._send_intro(event, intro, options_count=len(options))
                await self._send_image_path(event, options_image_path)
            except Exception as exc:  # noqa: BLE001
                logger.error(f"[OurNotes] 猜歌发送失败: {exc}", exc_info=True)
                yield event.plain_result("消息发送失败，本局已中断")
                return

            game_started = True

            if bool(self.config.get("debug_mode", False)):
                yield event.plain_result(
                    f"[调试模式] 正确答案：{correct_num}. {song['title']}"
                )
                await self._send_reveal_image(event, round_data)
                return

            if self._stopping:
                return
            now = time.time()
            state = {
                "game": GAME_SONG,
                "session_id": session_id,
                "umo": str(getattr(event, "unified_msg_origin", "") or session_id),
                "is_official": is_official,
                "score": score,
                "effect_name": effect_display,
                "song": song,
                "mode_key": mode_key,
                "game_type": game_type,
                "correct_answer_num": correct_num,
                "options": [{"title": o.get("title", ""), "band_name": o.get("band_name", "")} for o in options],
                "display_answer": song["title"],
                "reveal_key": song["jacket_key"],
                "reveal_fallback_key": "",
                "initiator_id": initiator_id,
                "initiator_name": initiator_name,
                "initiator_platform": initiator_platform,
                "guesses_per_user": guesses_per_user,
                "max_guess_attempts": max_guess_attempts,
                "reward_valid_time": reward_valid_time,
                "deadline_ts": now + timeout_seconds,
                "first_correct_time": None,
                "bonus_deadline_ts": 0.0,
                "user_guess_counts": {},
                "user_tried_nums": {},
                "correct_players": {},
                "total_guesses": 0,
                "any_genuine_attempt": False,
            }
            self._register_round(session_id, state, round_data, event=event)
            return
        finally:
            if play_reserved and not game_started:
                try:
                    await asyncio.to_thread(
                        self.db.refund_daily_play,
                        initiator_id,
                        initiator_platform,
                        GAME_SONG,
                        reserved_play_date,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(f"[OurNotes] 退还猜歌每日次数失败: {exc}")
            if session_id not in self._rounds:
                self.active_sessions.discard(session_id)
                self.game_sessions.pop(session_id, None)
                if game_started:
                    self.last_game_end_time[session_id] = time.time()
                    self._save_runtime_state()

    # ---------- 猜卡面 ----------

    @filter.command(
        "on猜卡面",
        alias=_command_aliases(
            "on猜卡面", "ournotes猜卡面", "moenotes猜卡面",
            "猜卡面", "猜卡", "on猜卡",
        ),
    )
    async def start_guess_card(self, event: AstrMessageEvent):
        async for result in self._guess_card_impl(event):
            yield result

    async def _prepare_card_round(self):
        picked = await self._load_random_card()
        if not picked:
            return None, "卡面加载失败，请稍后再试。"
        card, image = picked

        def _process_card_sync(img: Image.Image):
            processed: Optional[Image.Image] = None
            try:
                # 先缩放至 max_side=900 再做模糊/分块效果，避免 2K 原图大半径模糊拖慢线程池
                if max(img.size) > 900:
                    img.thumbnail((900, 900))
                effect_name, eff_display, diff = self.images.random_card_effect()
                processed = self.images.apply_card_effects(img, [effect_name])
                comp = self.images.compress_image(processed, 900, 90, "question")
                return eff_display, diff, comp
            finally:
                if processed is not None and processed is not img:
                    try:
                        processed.close()
                    except Exception:
                        pass
                try:
                    img.close()
                except Exception:
                    pass

        effect_display, difficulty, compressed = await asyncio.to_thread(
            _process_card_sync, image
        )

        if not compressed:
            return None, "处理卡面图片失败，请稍后再试。"
        return (card, effect_display, difficulty, compressed), None

    async def _guess_card_impl(self, event: AstrMessageEvent):
        session_id = _normalized_session_id(event)
        lock = self._session_lock(session_id)
        play_reserved = False
        reserved_play_date = ""
        initiator_id = ""
        initiator_platform = DEFAULT_PLATFORM_NAME
        initiator_name = ""
        async with lock:
            if self._stopping:
                return
            ok, message = await self._check_start_conditions(event, GAME_CARD)
            if not ok:
                if message:
                    yield event.plain_result(message)
                return
            initiator_id, initiator_platform = await self._get_account_identity(event)
            initiator_name = event.get_sender_name() or initiator_id
            if not bool(self.config.get("debug_mode", False)):
                raw_limit = self.config.get("daily_play_limit", 10)
                daily_limit = 10 if raw_limit is None or raw_limit == "" else int(raw_limit)
                per_game = bool(self.config.get("daily_limit_per_game", False))
                allowed, reserved_play_date = await asyncio.to_thread(
                    self.db.try_consume_daily_play,
                    initiator_id,
                    initiator_name,
                    initiator_platform,
                    GAME_CARD,
                    daily_limit,
                    per_game,
                )
                if not allowed:
                    yield event.plain_result(f"今日次数已用完（上限 {daily_limit} 次）")
                    return
                play_reserved = True
            self.active_sessions.add(session_id)

        game_started = False
        try:
            _tok = self._pick_session_var.set(session_id)
            try:
                prepared, err_msg = await asyncio.wait_for(
                    self._prepare_card_round(),
                    timeout=CARD_PREPARE_TIMEOUT,
                )
            except asyncio.TimeoutError:
                logger.warning("[OurNotes] 猜卡面开局准备超时")
                yield event.plain_result("卡面加载超时，请稍后重试")
                return
            finally:
                self._pick_session_var.reset(_tok)
            if prepared is None:
                yield event.plain_result(err_msg or "卡面加载失败，请稍后再试。")
                return
            if self._stopping:
                return
            card, effect_display, difficulty, compressed = prepared

            timeout_seconds = max(5, int(self.config.get("answer_timeout", 30) or 30))
            max_guess_attempts = int(self.config.get("max_guess_attempts", 10) or 0)
            reward_valid_time = max(0, int(self.config.get("reward_valid_time", 5) or 0))

            rarity_label = str(card.get("rarity_label") or "").strip()

            hints = []
            if random.choice([True, False]) and rarity_label:
                hints.append(rarity_label)
            if random.choice([True, False]):
                hints.append("成员卡" if card.get("kind") == "member" else "支援卡")

            is_official = self._get_event_platform_name(event) == OFFICIAL_PLATFORM_NAME
            eff_clean = self._clean_effect_label(effect_display)
            hint_tail = "，" + " / ".join(hints) if hints else ""
            intro = f"猜卡面（{eff_clean}，{difficulty} 分），{timeout_seconds} 秒{hint_tail}"
            if len(card.get("character_ids") or []) > 1:
                intro += f"\n这张卡有 {len(card['character_ids'])} 位角色，答出任意一位即可"

            round_data = Round(
                game=GAME_CARD,
                score=difficulty,
                effect_name=effect_display,
                card=card,
                display_answer=card.get("display_name") or "",
                reveal_key=card.get("full_key") or card.get("image_key", ""),
                reveal_fallback_key=card.get("image_key", ""),
            )
            self.game_sessions[session_id] = round_data

            try:
                await self._send_intro(event, intro, game=GAME_CARD)
                await self._send_image_path(event, compressed)
            except Exception as exc:  # noqa: BLE001
                logger.error(f"[OurNotes] 猜卡面发送失败: {exc}", exc_info=True)
                yield event.plain_result("消息发送失败，本局已中断")
                return

            game_started = True

            if bool(self.config.get("debug_mode", False)):
                yield event.plain_result(
                    f"[调试模式] 正确答案：{round_data.display_answer}"
                )
                await self._send_reveal_image(event, round_data)
                return

            if self._stopping:
                return
            now = time.time()
            state = {
                "game": GAME_CARD,
                "session_id": session_id,
                "umo": str(getattr(event, "unified_msg_origin", "") or session_id),
                "is_official": is_official,
                "score": difficulty,
                "effect_name": effect_display,
                "card": card,
                "display_answer": round_data.display_answer,
                "reveal_key": round_data.reveal_key,
                "reveal_fallback_key": round_data.reveal_fallback_key,
                "initiator_id": initiator_id,
                "initiator_name": initiator_name,
                "initiator_platform": initiator_platform,
                "max_guess_attempts": max_guess_attempts,
                "reward_valid_time": reward_valid_time,
                "deadline_ts": now + timeout_seconds,
                "first_correct_time": None,
                "bonus_deadline_ts": 0.0,
                "recorded_attempts": [],
                "failed_attempters": [],
                "correct_players": {},
                "total_guesses": 0,
                "any_genuine_attempt": False,
            }
            self._register_round(session_id, state, round_data, event=event)
            return
        finally:
            if play_reserved and not game_started:
                try:
                    await asyncio.to_thread(
                        self.db.refund_daily_play,
                        initiator_id,
                        initiator_platform,
                        GAME_CARD,
                        reserved_play_date,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(f"[OurNotes] 退还猜卡面每日次数失败: {exc}")
            if session_id not in self._rounds:
                self.active_sessions.discard(session_id)
                self.game_sessions.pop(session_id, None)
                if game_started:
                    self.last_game_end_time[session_id] = time.time()
                    self._save_runtime_state()

    # ---------- 猜曲绘 ----------

    @filter.command(
        "on猜曲绘",
        alias=_command_aliases(
            "on猜曲绘", "ournotes猜曲绘", "moenotes猜曲绘",
            "猜曲绘", "猜封面", "on猜封面",
        ),
    )
    async def start_guess_jacket(self, event: AstrMessageEvent):
        async for result in self._guess_jacket_impl(event):
            yield result

    async def _prepare_jacket_round(self):
        picked = await self._load_random_jacket_song()
        if not picked:
            return None, "曲绘加载失败，请稍后再试。"
        song, image = picked

        def _process_jacket_sync(img: Image.Image):
            processed: Optional[Image.Image] = None
            try:
                if max(img.size) > 900:
                    img.thumbnail((900, 900))
                effect_name, eff_display, _ = self.images.random_jacket_effect()
                processed, actual_diff = self.images.apply_jacket_effect(img, effect_name)
                comp = self.images.compress_image(processed, 900, 90, "question")
                return eff_display, actual_diff, comp
            finally:
                if processed is not None and processed is not img:
                    try:
                        processed.close()
                    except Exception:
                        pass
                try:
                    img.close()
                except Exception:
                    pass

        effect_display, actual_difficulty, compressed = await asyncio.to_thread(
            _process_jacket_sync, image
        )

        if not compressed:
            return None, "处理曲绘图片失败，请稍后再试。"
        return (song, effect_display, actual_difficulty, compressed), None

    async def _guess_jacket_impl(self, event: AstrMessageEvent):
        session_id = _normalized_session_id(event)
        lock = self._session_lock(session_id)
        play_reserved = False
        reserved_play_date = ""
        initiator_id = ""
        initiator_platform = DEFAULT_PLATFORM_NAME
        initiator_name = ""
        async with lock:
            if self._stopping:
                return
            ok, message = await self._check_start_conditions(event, GAME_JACKET)
            if not ok:
                if message:
                    yield event.plain_result(message)
                return
            initiator_id, initiator_platform = await self._get_account_identity(event)
            initiator_name = event.get_sender_name() or initiator_id
            if not bool(self.config.get("debug_mode", False)):
                raw_limit = self.config.get("daily_play_limit", 10)
                daily_limit = 10 if raw_limit is None or raw_limit == "" else int(raw_limit)
                per_game = bool(self.config.get("daily_limit_per_game", False))
                allowed, reserved_play_date = await asyncio.to_thread(
                    self.db.try_consume_daily_play,
                    initiator_id,
                    initiator_name,
                    initiator_platform,
                    GAME_JACKET,
                    daily_limit,
                    per_game,
                )
                if not allowed:
                    yield event.plain_result(f"今日次数已用完（上限 {daily_limit} 次）")
                    return
                play_reserved = True
            self.active_sessions.add(session_id)

        game_started = False
        try:
            _tok = self._pick_session_var.set(session_id)
            try:
                prepared, err_msg = await asyncio.wait_for(
                    self._prepare_jacket_round(),
                    timeout=JACKET_PREPARE_TIMEOUT,
                )
            except asyncio.TimeoutError:
                logger.warning("[OurNotes] 猜曲绘开局准备超时")
                yield event.plain_result("曲绘加载超时，请稍后重试")
                return
            finally:
                self._pick_session_var.reset(_tok)
            if prepared is None:
                yield event.plain_result(err_msg or "曲绘加载失败，请稍后再试。")
                return
            if self._stopping:
                return
            song, effect_display, actual_difficulty, compressed = prepared

            timeout_seconds = max(5, int(self.config.get("answer_timeout", 30) or 30))
            max_guess_attempts = int(self.config.get("max_guess_attempts", 10) or 0)
            reward_valid_time = max(0, int(self.config.get("reward_valid_time", 5) or 0))

            is_official = self._get_event_platform_name(event) == OFFICIAL_PLATFORM_NAME
            eff_clean = self._clean_effect_label(effect_display)
            intro = f"猜曲绘（{eff_clean}，{actual_difficulty} 分），{timeout_seconds} 秒"

            round_data = Round(
                game=GAME_JACKET,
                score=actual_difficulty,
                effect_name=effect_display,
                song=song,
                display_answer=song["title"],
                reveal_key=song["jacket_key"],
            )
            self.game_sessions[session_id] = round_data

            try:
                await self._send_intro(event, intro, game=GAME_JACKET)
                await self._send_image_path(event, compressed)
            except Exception as exc:  # noqa: BLE001
                logger.error(f"[OurNotes] 猜曲绘发送失败: {exc}", exc_info=True)
                yield event.plain_result("消息发送失败，本局已中断")
                return

            game_started = True

            if bool(self.config.get("debug_mode", False)):
                yield event.plain_result(f"[调试模式] 正确答案：{song['title']}")
                await self._send_reveal_image(event, round_data)
                return

            if self._stopping:
                return
            now = time.time()
            state = {
                "game": GAME_JACKET,
                "session_id": session_id,
                "umo": str(getattr(event, "unified_msg_origin", "") or session_id),
                "is_official": is_official,
                "score": actual_difficulty,
                "effect_name": effect_display,
                "song": song,
                "display_answer": song["title"],
                "reveal_key": song["jacket_key"],
                "reveal_fallback_key": "",
                "initiator_id": initiator_id,
                "initiator_name": initiator_name,
                "initiator_platform": initiator_platform,
                "max_guess_attempts": max_guess_attempts,
                "reward_valid_time": reward_valid_time,
                "deadline_ts": now + timeout_seconds,
                "first_correct_time": None,
                "bonus_deadline_ts": 0.0,
                "recorded_attempts": [],
                "failed_attempters": [],
                "correct_players": {},
                "total_guesses": 0,
                "any_genuine_attempt": False,
            }
            self._register_round(session_id, state, round_data, event=event)
            return
        finally:
            if play_reserved and not game_started:
                try:
                    await asyncio.to_thread(
                        self.db.refund_daily_play,
                        initiator_id,
                        initiator_platform,
                        GAME_JACKET,
                        reserved_play_date,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(f"[OurNotes] 退还猜曲绘每日次数失败: {exc}")
            if session_id not in self._rounds:
                self.active_sessions.discard(session_id)
                self.game_sessions.pop(session_id, None)
                if game_started:
                    self.last_game_end_time[session_id] = time.time()
                    self._save_runtime_state()

    # ---------- 帮助 ----------

    @filter.command(
        "on帮助",
        alias=_command_aliases(
            "on帮助", "ournotes帮助", "moenotes帮助", "on娱乐帮助",
            "猜歌帮助", "猜卡面帮助", "猜曲绘帮助",
        ),
    )
    async def show_help(self, event: AstrMessageEvent):
        if not self._is_group_allowed(event):
            reject = self._get_whitelist_reject_message()
            if reject:
                yield event.plain_result(reject)
            return

        card_effects = "、".join(
            f"{self.images.card_effects[e]['name']}({self.images.card_effects[e]['difficulty']}分)"
            for e in self.images.get_enabled_card_effects()
        ) or "无"
        jacket_effects = "、".join(
            f"{self.images.jacket_effects[e]['name']}({self.images.jacket_effects[e]['difficulty']}分)"
            for e in self.images.get_enabled_jacket_effects()
        ) or "无"

        help_text = (
            "OurNotes 娱乐指南\n\n"
            "【猜歌】\n"
            "on猜歌 / 猜歌 - 普通难度\n"
            "on猜歌 1 / 2倍速猜歌 - 2 倍速\n"
            "on猜歌 2 / 倒放猜歌 - 倒放\n"
            "随机猜歌 - 随机效果组合\n\n"
            "【猜卡面】\n"
            "on猜卡面 / 猜卡面 - 卡牌与支援卡统一卡池（SR 以上），猜出卡面上的角色\n"
            "支持输入中文名、简称、英文名与官方别名\n\n"
            "【猜曲绘】\n"
            "on猜曲绘 / 猜曲绘 - 根据处理后的曲绘猜歌名\n\n"
            "【账号与数据】\n"
            "退出本局 - 提前结束当前回合\n"
            "on分数 - 查看总分与三个游戏的详细数据\n"
            "on猜歌排行榜 - 猜歌排行榜\n"
            "on猜卡面排行榜 - 猜卡面排行榜\n"
            "on猜曲绘排行榜 - 猜曲绘排行榜\n"
            "on自定义名称 [名称] - 设置排行榜显示名（不带参数则清除）\n\n"
            "【管理员】\n"
            "on刷新题库 - 立即检查并更新 master 数据\n"
            "on题库状态 - 查看题库数量与资源源\n"
            "on重置次数 [QQ号] - 重置今日游戏次数\n\n"
            "【当前启用的猜卡面效果】\n"
            f"{card_effects}\n\n"
            "【当前启用的猜曲绘效果】\n"
            f"{jacket_effects}"
        )
        if (
            self._get_event_platform_name(event) == OFFICIAL_PLATFORM_NAME
            and bool(self.config.get("native_buttons_enabled", True))
            and can_use_native_keyboard(event)
        ):
            if await self.qq_buttons.send_text(
                self.context,
                event,
                help_text,
                menu_or_score_buttons(self._get_quick_entries()),
            ):
                return
        yield event.plain_result(help_text)

    # ---------- 分数 ----------

    @filter.command(
        "on分数",
        alias=_command_aliases(
            "on分数", "ournotes分数", "moenotes分数", "on个人分数",
            "猜歌分数", "猜卡面分数", "猜曲绘分数",
            "猜歌个人分数", "猜卡面个人分数", "猜曲绘个人分数",
        ),
    )
    async def show_user_score(self, event: AstrMessageEvent):
        if not self._is_group_allowed(event):
            reject = self._get_whitelist_reject_message()
            if reject:
                yield event.plain_result(reject)
            return

        raw_user_id = str(event.get_sender_id())
        raw_platform = self._get_event_platform_name(event)
        user_id, platform = await self._get_account_identity(event)
        if self._is_event_user_blacklisted(event, user_id):
            yield event.plain_result("你已被限制使用该功能")
            return

        text = _strip_command_prefix(event.message_str)
        game: Optional[str] = None
        if "猜歌" in text:
            game = GAME_SONG
        elif "猜卡" in text:
            game = GAME_CARD
        elif "猜曲绘" in text or "猜封面" in text:
            game = GAME_JACKET

        user_name = event.get_sender_name() or raw_user_id
        _, custom_name = await asyncio.to_thread(self.db.get_profile, user_id, platform)
        display_name = self._get_display_name(user_id, custom_name or user_name)
        platform_display = {
            OFFICIAL_PLATFORM_NAME: "QQ官方机器人",
            DEFAULT_PLATFORM_NAME: "QQ个人号",
        }.get(raw_platform, raw_platform)

        identity_lines = [f"平台：{platform_display}"]
        if (
            raw_platform == OFFICIAL_PLATFORM_NAME
            and platform == DEFAULT_PLATFORM_NAME
        ) or user_id != raw_user_id:
            identity_lines.append(f"🔗 统计账号: {user_id}")

        # 今日剩余（无论是否有战绩都展示）
        raw_limit = self.config.get("daily_play_limit", 10)
        daily_limit = 10 if raw_limit is None or raw_limit == "" else int(raw_limit)
        per_game = bool(self.config.get("daily_limit_per_game", False))
        if daily_limit < 0:
            daily_line = "📅 今日剩余: 无限次数"
        elif game:
            plays = await asyncio.to_thread(
                self.db.get_today_plays, user_id, platform, game if per_game else None
            )
            daily_line = f"📅 今日剩余: {max(0, daily_limit - plays)}次"
        elif per_game:
            parts = []
            for g in GAMES:
                plays = await asyncio.to_thread(
                    self.db.get_today_plays, user_id, platform, g
                )
                parts.append(f"{GAME_LABELS[g]} {max(0, daily_limit - plays)}次")
            daily_line = "📅 今日剩余: " + " / ".join(parts)
        else:
            plays = await asyncio.to_thread(
                self.db.get_today_plays, user_id, platform, None
            )
            daily_line = f"📅 今日剩余: {max(0, daily_limit - plays)}次"

        stats = await asyncio.to_thread(self.db.get_user_all_stats, user_id, platform)
        if not stats:
            yield event.plain_result(
                "\n".join(identity_lines)
                + f"\n\n{display_name}，还没有玩过 OurNotes，开一局试试吧\n{daily_line}"
            )
            return

        if game:
            row = stats.get(game)
            score, attempts, correct = (row if row else (0, 0, 0))
            rank = await asyncio.to_thread(
                self.db.get_user_rank,
                score,
                game,
                correct_attempts=correct,
                attempts=attempts,
            )
            accuracy = (correct * 100 / attempts) if attempts > 0 else 0
            game_label = GAME_LABELS.get(game, game)
            lines = [
                "\n".join(identity_lines),
                f"{display_name} 的{game_label}数据",
                f"总分：{score} 分",
                f"正确率：{accuracy:.1f}%（{correct}/{attempts}）",
                f"排名：{f'第 {rank} 名' if score > 0 and rank else '未上榜'}",
            ]
        else:
            score = sum(int(v[0] or 0) for v in stats.values())
            attempts = sum(int(v[1] or 0) for v in stats.values())
            correct = sum(int(v[2] or 0) for v in stats.values())
            accuracy = (correct * 100 / attempts) if attempts > 0 else 0
            lines = [
                "\n".join(identity_lines),
                f"{display_name} 的 OurNotes 战绩",
                f"总分：{score} 分",
                f"总正确率：{accuracy:.1f}%（{correct}/{attempts}）",
                "",
            ]
            for g in GAMES:
                g_score, g_attempts, g_correct = stats.get(g, (0, 0, 0))
                g_acc = (g_correct * 100 / g_attempts) if g_attempts > 0 else 0
                lines.append(
                    f"{GAME_LABELS[g]}：{g_score} 分，{g_correct}/{g_attempts}（{g_acc:.1f}%）"
                )

        lines.append(daily_line)

        score_text = "\n".join(lines)
        if (
            self._get_event_platform_name(event) == OFFICIAL_PLATFORM_NAME
            and bool(self.config.get("native_buttons_enabled", True))
            and can_use_native_keyboard(event)
        ):
            if await self.qq_buttons.send_text(
                self.context,
                event,
                score_text,
                menu_or_score_buttons(self._get_quick_entries(), game=game),
            ):
                return
        yield event.plain_result(score_text)

    # ---------- 排行榜 ----------

    @filter.command(
        "on排行榜",
        alias=_command_aliases(
            "on排行榜", "ournotes排行榜", "moenotes排行榜", "on排行",
            "猜歌排行榜", "猜卡面排行榜", "猜曲绘排行榜", "猜封面排行榜",
            "本地猜歌排行榜", "本地猜卡排行榜", "本地猜曲绘排行榜",
        ),
    )
    async def show_ranking(self, event: AstrMessageEvent):
        if not self._is_group_allowed(event):
            reject = self._get_whitelist_reject_message()
            if reject:
                yield event.plain_result(reject)
            return

        text = _strip_command_prefix(event.message_str)
        game: Optional[str] = None
        if "猜歌" in text:
            game = GAME_SONG
        elif "猜卡" in text:
            game = GAME_CARD
        elif "猜曲绘" in text or "猜封面" in text:
            game = GAME_JACKET

        if not game:
            # 三个游戏的排行榜相互独立，必须指定游戏。
            tip = (
                "猜歌、猜卡面、猜曲绘的排行榜是分开的，"
                "请发送「猜歌排行榜」「猜卡面排行榜」或「猜曲绘排行榜」。"
            )
            if (
                self._get_event_platform_name(event) == OFFICIAL_PLATFORM_NAME
                and bool(self.config.get("native_buttons_enabled", True))
                and can_use_native_keyboard(event)
            ):
                if await self.qq_buttons.send_text(
                    self.context,
                    event,
                    tip,
                    menu_or_score_buttons(self._get_quick_entries()),
                ):
                    return
            yield event.plain_result(tip)
            return

        count = int(self.config.get("ranking_display_count", 10) or 10)
        count = max(1, min(count, 50))
        rows = await asyncio.to_thread(self.db.get_ranking, count, game)
        if not rows:
            yield event.plain_result(
                f"{GAME_LABELS[game]}排行榜还没有记录"
            )
            return

        title = f"OurNotes {GAME_LABELS[game]}排行榜"
        rk_data = self.html_renderer.build_ranking_data(
            rows,
            title,
            GAME_LABELS[game],
            display_name_resolver=self._get_display_name,
        )
        path = await self._try_t2i(
            "ranking_card.html",
            rk_data,
            umo=_normalized_session_id(event),
        )
        if not path:
            path = await asyncio.to_thread(
                self.images.create_ranking_image, rows, title
            )
        if path:
            if (
                self._get_event_platform_name(event) == OFFICIAL_PLATFORM_NAME
                and bool(self.config.get("native_buttons_enabled", True))
                and can_use_native_keyboard(event)
            ):
                await self._send_image_path(event, path)
                await self.qq_buttons.send_text(
                    self.context,
                    event,
                    f"{GAME_LABELS[game]}排行",
                    menu_or_score_buttons(self._get_quick_entries(), game=game),
                )
            else:
                yield event.image_result(path)
        else:
            yield event.plain_result("排行榜渲染失败，请稍后重试")

    # ---------- 自定义名称 ----------

    @filter.command(
        "on自定义名称",
        alias=_command_aliases(
            "on自定义名称", "ournotes自定义名称", "moenotes自定义名称",
            "on昵称", "猜歌自定义名称", "猜卡面自定义名称", "猜曲绘自定义名称",
        ),
    )
    async def set_custom_name(self, event: AstrMessageEvent):
        if not self._is_group_allowed(event):
            reject = self._get_whitelist_reject_message()
            if reject:
                yield event.plain_result(reject)
            return

        user_id, platform = await self._get_account_identity(event)
        if self._is_event_user_blacklisted(event, user_id):
            yield event.plain_result("你已被限制使用该功能")
            return

        parts = _strip_command_prefix(event.message_str).split(maxsplit=1)
        if len(parts) > 1 and not parts[1].strip():
            yield event.plain_result("昵称不能为空，不带参数才会清除自定义昵称")
            return
        custom_name = parts[1].strip() if len(parts) > 1 else None
        if custom_name:
            if len(custom_name) > 20:
                yield event.plain_result("昵称最多 20 个字符")
                return
            if any(c in custom_name for c in ["\n", "\r", "\t", "\0"]):
                yield event.plain_result("昵称含非法字符，请重新输入")
                return
            await asyncio.to_thread(
                self.db.set_custom_name,
                user_id,
                event.get_sender_name() or user_id,
                custom_name,
                platform,
            )
            yield event.plain_result(
                f"昵称已设置为：{custom_name}"
            )
        else:
            cleared = await asyncio.to_thread(
                self.db.set_custom_name,
                user_id,
                event.get_sender_name() or user_id,
                None,
                platform,
            )
            if cleared:
                yield event.plain_result("已清除自定义昵称")
            else:
                yield event.plain_result("尚未设置自定义昵称")

    # ---------- 管理员 ----------

    @filter.command(
        "on重置次数",
        alias=_command_aliases(
            "on重置次数", "ournotes重置次数", "on重置",
            "重置猜歌次数", "重置猜卡面次数", "重置猜曲绘次数",
        ),
    )
    async def reset_daily_limit(self, event: AstrMessageEvent):
        canonical_id, _ = await self._get_account_identity(event)
        if not self._is_event_super_user(event, canonical_id):
            yield event.plain_result("仅管理员可用")
            return

        parts = _strip_command_prefix(event.message_str).split()
        cmd_text = parts[0] if parts else ""
        game: Optional[str] = None
        if "猜歌" in cmd_text:
            game = GAME_SONG
        elif "猜卡" in cmd_text:
            game = GAME_CARD
        elif "猜曲绘" in cmd_text or "猜封面" in cmd_text:
            game = GAME_JACKET
        raw_target = parts[1].strip() if len(parts) > 1 and parts[1].strip() else canonical_id
        target_id = await asyncio.to_thread(
            self.db.resolve_user_id, OFFICIAL_PLATFORM_NAME, raw_target
        )
        ok = await asyncio.to_thread(self.db.reset_daily_limit, target_id, game=game)
        scope_label = GAME_LABELS[game] if game else "游戏"
        if ok:
            yield event.plain_result(f"已重置用户 {target_id} 的今日{scope_label}次数。")
        else:
            yield event.plain_result(f"未找到用户 {target_id} 的今日{scope_label}记录。")

    @filter.command(
        "on刷新题库",
        alias=_command_aliases(
            "on刷新题库", "ournotes刷新题库",
            "刷新题库", "刷新本地数据", "重载题库",
        ),
    )
    async def refresh_master_data(self, event: AstrMessageEvent):
        if not self._is_group_allowed(event):
            reject = self._get_whitelist_reject_message()
            if reject:
                yield event.plain_result(reject)
            return
        canonical_id, _ = await self._get_account_identity(event)
        if not self._is_event_super_user(event, canonical_id):
            yield event.plain_result("仅管理员可用")
            return

        yield event.plain_result("正在检查题库更新，请稍候…")
        try:
            updated = await self.master_data.refresh_if_stale(force=True)
            if updated:
                yield event.plain_result(
                    "题库更新完成\n"
                    f"歌曲：{len(self.songs)}\n"
                    f"卡牌：{len(self.cards)}\n"
                    f"角色：{len(self.characters)}"
                )
            else:
                yield event.plain_result(
                    "题库刷新失败，继续使用本地缓存（详情见日志）"
                )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[OurNotes] 手动刷新题库失败: {exc}", exc_info=True)
            yield event.plain_result(f"刷新失败：{exc}")

    @filter.command(
        "on题库状态",
        alias=_command_aliases(
            "on题库状态", "ournotes题库状态", "题库状态", "题库信息"
        ),
    )
    async def show_master_status(self, event: AstrMessageEvent):
        if not self._is_group_allowed(event):
            reject = self._get_whitelist_reject_message()
            if reject:
                yield event.plain_result(reject)
            return

        member_cards = sum(1 for c in self.cards if c.get("kind") == "member")
        support_cards = sum(1 for c in self.cards if c.get("kind") == "support")
        yield event.plain_result(
            "OurNotes 题库状态\n"
            f"歌曲：{len(self.songs)}\n"
            f"卡牌：{len(self.cards)}（成员卡 {member_cards}，支援卡 {support_cards}）\n"
            f"角色：{len(self.characters)}\n"
            "数据源：moenotes-masterdata / hk-tw-mo\n"
            f"资源源：{self.assets.base_url}/{self.assets.language}"
        )
