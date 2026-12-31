"""QQ 官方机器人原生指令按钮（inline keyboard）发送器与预设布局。

优先通过 ``astrbot_plugin_qqoffice_expand`` SDK v1（``for_event(event).send_rich()``）发送，
未安装/不可用时自动回退直连 ``botpy``（``post_group_message`` / ``post_c2c_message``）。

官机按钮一律不带 ``on`` 前缀（与 OurNotes 既有规则一致）。
"""

from __future__ import annotations

import asyncio
import random
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

try:
    from astrbot.api import logger
except ImportError:  # pragma: no cover
    import logging

    logger = logging.getLogger("astrbot_plugin_on_games")

from .db_service import GAME_LABELS, OFFICIAL_PLATFORM_NAME, OFFICIAL_PLATFORM_NAMES

QQOFFICE_PLUGIN_NAME = "astrbot_plugin_qqoffice_expand"
_GUILD_RAW_CLASS_NAMES = frozenset({"Message", "DirectMessage"})
_CAPABILITY_CACHE_TTL = 600.0
_MAX_LABEL_CHARS = 14
_MAX_ROWS = 5
_MAX_PER_ROW = 5

_QQ_MD_ESCAPE_CHARS = frozenset("\\*_~`>#|")
_QQ_MD_REPLACEMENTS = str.maketrans({"[": "［", "]": "］"})
_HTTP_ERR_RE = re.compile(
    r"(?:\bhttp(?:\s+(?:error|status))?[\s:=]+|\bstatus[\s:=]+|\bcode[\s:=]+)(?:400|403|304)(?!\d)"
    r"|(?<!\d)(?:400|403|304)\s+(?:bad\s+request|forbidden|not\s+modified)\b",
    re.IGNORECASE,
)
_MESSAGE_SCOPED_CODE_RE = re.compile(r"(?<!\d)(?:40054\d{3}|400340\d{2}|400341\d{2})(?!\d)")
_TRANSIENT_HTTP_CODE_RE = re.compile(r"(?<!\d)(?:429|500|502|503|504)(?!\d)")


def escape_qq_markdown(text: str) -> str:
    if not text:
        return ""
    out: list[str] = []
    for ch in text.translate(_QQ_MD_REPLACEMENTS):
        out.append("\\" + ch if ch in _QQ_MD_ESCAPE_CHARS else ch)
    return "".join(out)


@dataclass(frozen=True, slots=True)
class NativeButton:
    """QQ 官方指令按钮（action.type=2）。"""

    label: str
    command: str
    enter: bool = True
    style: int = 0
    button_id: str = ""
    unsupport_tips: str = "请直接发送对应指令"


ButtonRows = tuple[tuple[NativeButton, ...], ...]


def _is_official_event(event: Any) -> bool:
    try:
        getter = getattr(event, "get_platform_name", None)
        if callable(getter):
            name = str(getter() or "").strip().lower()
            if name in OFFICIAL_PLATFORM_NAMES:
                return True
    except Exception:
        pass
    umo = str(getattr(event, "unified_msg_origin", "") or "").lower()
    if ":" in umo:
        prefix = umo.split(":", 1)[0].strip()
        if prefix in OFFICIAL_PLATFORM_NAMES or prefix == OFFICIAL_PLATFORM_NAME:
            return True
    return False


def is_guild_event(event: Any) -> bool:
    mo = getattr(event, "message_obj", None)
    raw = getattr(mo, "raw_message", None)
    if raw is None:
        return False
    if type(raw).__name__ in _GUILD_RAW_CLASS_NAMES:
        return True
    if getattr(raw, "scene", None) == "guild":
        return True
    guild_id = raw.get("guild_id") if isinstance(raw, dict) else getattr(raw, "guild_id", None)
    return bool(guild_id)


def can_use_native_keyboard(event: Any) -> bool:
    return _is_official_event(event) and not is_guild_event(event)


def _resolve_c2c_openid(event: Any) -> str:
    getter = getattr(event, "get_extra", None)
    if callable(getter):
        try:
            extra_oid = getter("mzkbot_openid")
            if extra_oid:
                return str(extra_oid).strip()
        except Exception:
            pass
    mo = getattr(event, "message_obj", None)
    sender = getattr(mo, "sender", None)
    orig = getattr(sender, "original_openid", None)
    if orig:
        return str(orig).strip()
    raw = getattr(mo, "raw_message", None)
    if raw is not None:
        author = raw.get("author") if isinstance(raw, dict) else getattr(raw, "author", None)
        oid = (
            (author.get("user_openid") if isinstance(author, dict) else getattr(author, "user_openid", None))
            if author is not None
            else None
        )
        if not oid:
            oid = raw.get("user_openid") if isinstance(raw, dict) else getattr(raw, "user_openid", None)
        if oid:
            return str(oid).strip()
    session_id = getattr(mo, "session_id", None)
    if session_id:
        return str(session_id).strip()
    get_sender = getattr(event, "get_sender_id", None)
    if callable(get_sender):
        try:
            return str(get_sender() or "").strip()
        except Exception:
            return ""
    return ""


def resolve_scene_and_target(event: Any) -> tuple[str, str]:
    if is_guild_event(event):
        return "", ""
    get_group = getattr(event, "get_group_id", None)
    if callable(get_group):
        try:
            gid = str(get_group() or "").strip()
        except Exception:
            gid = ""
        if gid:
            return "group", gid
    is_private = getattr(event, "is_private_chat", None)
    if callable(is_private):
        try:
            if is_private() is True:
                oid = _resolve_c2c_openid(event)
                return ("c2c", oid) if oid else ("", "")
        except Exception:
            return "", ""
    get_type = getattr(event, "get_message_type", None)
    if callable(get_type):
        try:
            mtype = get_type()
            val = getattr(mtype, "value", mtype)
            if val == "FriendMessage":
                oid = _resolve_c2c_openid(event)
                return ("c2c", oid) if oid else ("", "")
        except Exception:
            pass
    return "", ""


def build_keyboard_payload(rows: Sequence[Sequence[NativeButton]]) -> dict[str, Any] | None:
    built_rows: list[dict[str, Any]] = []
    idx = 1
    for row in rows[:_MAX_ROWS]:
        items: list[dict[str, Any]] = []
        for btn in row[:_MAX_PER_ROW]:
            label = (btn.label or "").strip()[:_MAX_LABEL_CHARS]
            cmd = btn.command or ""
            if not label or not cmd.strip():
                continue
            items.append(
                {
                    "id": btn.button_id or f"on_{idx}",
                    "render_data": {
                        "label": label,
                        "visited_label": label,
                        "style": int(btn.style),
                    },
                    "action": {
                        "type": 2,
                        "permission": {"type": 2},
                        "data": cmd,
                        "enter": bool(btn.enter),
                        "reply": False,
                        "unsupport_tips": btn.unsupport_tips,
                    },
                }
            )
            idx += 1
        if items:
            built_rows.append({"buttons": items})
    if not built_rows:
        return None
    return {"content": {"rows": built_rows}}


def _bot_key(event: Any) -> tuple[str, str]:
    pid = ""
    sid = ""
    for attr, is_pid in (("get_platform_id", True), ("get_self_id", False)):
        fn = getattr(event, attr, None)
        if callable(fn):
            try:
                val = str(fn() or "").strip()
            except Exception:
                val = ""
            if is_pid:
                pid = val
            else:
                sid = val
    return pid or "default", sid or "default"


def _safe_exc(exc: BaseException, *secrets: str) -> str:
    code = getattr(exc, "code", None) or getattr(exc, "status", None) or ""
    msg = str(exc)
    for sec in secrets:
        if sec:
            msg = msg.replace(sec, "***")
    msg = msg.replace("\n", " ")[:180]
    prefix = f"{type(exc).__name__}" + (f"(code={code})" if code else "")
    return f"{prefix}: {msg}" if msg else prefix


def _is_permanent_rejection(exc: BaseException) -> bool:
    text = str(exc).lower()
    code = getattr(exc, "code", None)
    code_str = str(code) if code is not None else ""
    if _MESSAGE_SCOPED_CODE_RE.search(code_str) or _MESSAGE_SCOPED_CODE_RE.search(text):
        return False
    if _TRANSIENT_HTTP_CODE_RE.search(text) or any(
        tok in text for tok in ("rate limit", "timeout", "timed out")
    ):
        return False
    status = (
        getattr(exc, "status", None)
        or getattr(exc, "http_status", None)
        or getattr(exc, "code_http", None)
    )
    if isinstance(status, int) and not isinstance(status, bool) and status > 0:
        return 400 <= status < 500 and status != 429
    if _HTTP_ERR_RE.search(text):
        return True
    return any(
        tok in text
        for tok in (
            "markdown",
            "keyboard",
            "permission",
            "forbidden",
            "not allow",
            "invalid",
            "不允许",
            "权限",
            "未开通",
        )
    )


class NativeKeyboardSender:
    """发送 QQ 官方原生指令按钮（md+kb 优先 → text+kb 降级）。"""

    def __init__(self, *, timeout: float = 6.0, capability_ttl: float = _CAPABILITY_CACHE_TTL) -> None:
        self.timeout = timeout
        self._ttl = capability_ttl
        self._blocked_until: dict[tuple[str, str, str], float] = {}

    def clear_cache(self) -> None:
        self._blocked_until.clear()

    def _is_blocked(self, bot_key: tuple[str, str], cap: str) -> bool:
        full_key = (bot_key[0], bot_key[1], cap)
        ts = self._blocked_until.get(full_key)
        if ts is None:
            return False
        if time.monotonic() >= ts:
            self._blocked_until.pop(full_key, None)
            return False
        return True

    def _mark_blocked(self, bot_key: tuple[str, str], cap: str) -> None:
        self._blocked_until[(bot_key[0], bot_key[1], cap)] = time.monotonic() + self._ttl

    def _get_qqoffice_service(self, context: Any) -> Any | None:
        if context is None:
            return None
        getter = getattr(context, "get_registered_star", None)
        if not callable(getter):
            return None
        try:
            meta = getter(QQOFFICE_PLUGIN_NAME)
        except Exception:
            return None
        if not (meta and getattr(meta, "activated", False) and getattr(meta, "star_cls", None)):
            return None
        get_service = getattr(meta.star_cls, "get_service", None)
        if not callable(get_service):
            return None
        try:
            service = get_service(api_version=1)
            status = service.get_status()
            if not (isinstance(status, dict) and status.get("ready")):
                return None
            return service
        except Exception:
            return None

    async def send_text(
        self,
        context: Any,
        event: Any,
        text: str,
        rows: Sequence[Sequence[NativeButton]],
        *,
        markdown_text: str | None = None,
    ) -> bool:
        if event is None or not can_use_native_keyboard(event):
            return False
        keyboard = build_keyboard_payload(rows)
        if keyboard is None:
            return False
        scene, target = resolve_scene_and_target(event)
        if not scene or not target:
            return False
        bot_key = _bot_key(event)
        if self._is_blocked(bot_key, "buttons"):
            return False

        md_blocked = self._is_blocked(bot_key, "markdown")
        active_md = markdown_text if markdown_text is not None else escape_qq_markdown(text)
        msg_id = str(getattr(getattr(event, "message_obj", None), "message_id", "") or "")

        qqoffice = self._get_qqoffice_service(context)
        if qqoffice is not None:
            delivered = await self._send_via_qqoffice(
                qqoffice,
                event,
                text,
                active_md,
                keyboard,
                bot_key,
                md_blocked=md_blocked,
                target=target,
                msg_id=msg_id,
            )
            if delivered is not None:
                return delivered

        return await self._send_via_botpy(
            event,
            scene,
            target,
            text,
            active_md,
            keyboard,
            bot_key,
            md_blocked=md_blocked,
            msg_id=msg_id,
        )

    async def _send_via_qqoffice(
        self,
        qqoffice: Any,
        event: Any,
        text: str,
        active_md: str,
        keyboard: dict[str, Any],
        bot_key: tuple[str, str],
        *,
        md_blocked: bool,
        target: str,
        msg_id: str,
    ) -> bool | None:
        try:
            qq = qqoffice.for_event(event)
        except Exception as exc:
            logger.warning(
                "[OurNotes] qqoffice_expand for_event 不可用，改走 botpy: %s",
                _safe_exc(exc, target, msg_id),
            )
            return None

        if not md_blocked and active_md:
            try:
                await asyncio.wait_for(
                    qq.send_rich(markdown=qqoffice.md(active_md), keyboard={"keyboard": keyboard}),
                    timeout=self.timeout,
                )
                return True
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "[OurNotes] qqoffice md+kb 发送失败 (bot=%s): %s",
                    bot_key[0],
                    _safe_exc(exc, target, msg_id),
                )
                if isinstance(exc, asyncio.TimeoutError):
                    return False
                if _is_permanent_rejection(exc):
                    self._mark_blocked(bot_key, "markdown")
                elif "not supported" in str(exc).lower() or type(exc).__name__ == "QQOfficeNotSupported":
                    pass
                else:
                    return False

        try:
            await asyncio.wait_for(
                qq.send_rich(content=text, keyboard={"keyboard": keyboard}),
                timeout=self.timeout,
            )
            logger.warning(
                "[OurNotes] keyboard 降级为 text+kb (qqoffice bot=%s，群聊客户端可能不显示按钮)",
                bot_key[0],
            )
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "[OurNotes] qqoffice text+kb 发送失败 (bot=%s): %s",
                bot_key[0],
                _safe_exc(exc, target, msg_id),
            )
            if _is_permanent_rejection(exc):
                self._mark_blocked(bot_key, "buttons")
            return False

    async def _send_via_botpy(
        self,
        event: Any,
        scene: str,
        target: str,
        text: str,
        active_md: str,
        keyboard: dict[str, Any],
        bot_key: tuple[str, str],
        *,
        md_blocked: bool,
        msg_id: str,
    ) -> bool:
        if scene == "group":
            api = getattr(getattr(event, "bot", None), "api", None)
            sender_fn = getattr(api, "post_group_message", None)
            id_key = "group_openid"
            always_seq = True
        else:
            sender_fn = getattr(event, "post_c2c_message", None)
            id_key = "openid"
            always_seq = False
        if not callable(sender_fn):
            logger.warning("[OurNotes] botpy 发送入口不可用 (scene=%s bot=%s)", scene, bot_key[0])
            return False

        base_seq = random.randint(10001, 65000)
        attempts: list[tuple[str, dict[str, Any]]] = []
        if not md_blocked and active_md:
            attempts.append(("md+kb", {"msg_type": 2, "markdown": {"content": active_md}}))
        attempts.append(("text+kb", {"msg_type": 0, "content": text}))

        for index, (mode, extra) in enumerate(attempts):
            payload: dict[str, Any] = {
                id_key: target,
                "keyboard": keyboard,
                **extra,
            }
            if msg_id:
                payload["msg_id"] = msg_id
            if always_seq or msg_id:
                payload["msg_seq"] = base_seq + index
            try:
                res = await asyncio.wait_for(sender_fn(**payload), timeout=self.timeout)
                if not res:
                    raise RuntimeError("QQ API returned empty result")
                if mode != "md+kb":
                    logger.warning(
                        "[OurNotes] keyboard 降级为 %s (botpy:%s bot=%s)",
                        mode,
                        scene,
                        bot_key[0],
                    )
                return True
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "[OurNotes] botpy %s(%s) 发送失败 (bot=%s): %s",
                    scene,
                    mode,
                    bot_key[0],
                    _safe_exc(exc, target, msg_id),
                )
                if not _is_permanent_rejection(exc):
                    return False
                if mode == "md+kb":
                    self._mark_blocked(bot_key, "markdown")

        self._mark_blocked(bot_key, "buttons")
        return False


# ---------- OurNotes 按钮预设（官机按钮一律不带 on 前缀） ----------


_ON_ENTRY_MAP: dict[str, str] = {
    "on猜歌": "猜歌",
    "on猜歌1": "2倍速猜歌",
    "on猜歌 1": "2倍速猜歌",
    "on猜歌2": "倒放猜歌",
    "on猜歌 2": "倒放猜歌",
    "on随机猜歌": "随机猜歌",
    "on猜卡面": "猜卡面",
    "on猜卡": "猜卡",
    "on猜曲绘": "猜曲绘",
    "on猜封面": "猜封面",
    "on刷新题库": "刷新题库",
    "on题库状态": "题库状态",
}


def _strip_on_prefix(cmd: str) -> str:
    s = str(cmd or "").strip().lstrip("/")
    return _ON_ENTRY_MAP.get(s.lower(), s)


def round_intro_buttons(*, options_count: int = 0, game: str = "") -> ButtonRows:
    rows: list[tuple[NativeButton, ...]] = []
    n = max(0, int(options_count))
    if 0 < n <= 20:
        per_row = 4 if n == 12 else (5 if n % 5 == 0 or n > 12 else 4)
        for start in range(1, n + 1, per_row):
            end = min(n, start + per_row - 1)
            rows.append(
                tuple(
                    NativeButton(str(i), f"/{i}", enter=True, style=0, button_id=f"on_opt_{i}")
                    for i in range(start, end + 1)
                )
            )
    ctrl: list[NativeButton] = []
    if n == 0 and game in ("card", "jacket"):
        input_label = "输入角色" if game == "card" else "输入歌名"
        ctrl.append(
            NativeButton(input_label, "/答 ", enter=False, style=1, button_id=f"on_input_{game}")
        )
    ctrl.append(NativeButton("退出本局", "/退出本局", enter=True, style=0, button_id="on_quit_round"))
    rows.append(tuple(ctrl))
    return tuple(rows)


def round_settlement_buttons(game: str, quick_entries: Sequence[str] = ()) -> ButtonRows:
    label = GAME_LABELS.get(game, "猜歌")
    row1 = (
        NativeButton("再来一局", f"/{label}", enter=True, style=1, button_id=f"on_again_{game}"),
        NativeButton(f"{label}分数", f"/{label}个人分数", enter=True, style=0, button_id=f"on_score_{game}"),
        NativeButton(f"{label}排行", f"/{label}排行榜", enter=True, style=0, button_id=f"on_rank_{game}"),
    )
    cleaned_entries = [_strip_on_prefix(e) for e in quick_entries if _strip_on_prefix(e)]
    if cleaned_entries:
        row2 = tuple(
            NativeButton(entry, f"/{entry}", enter=True, style=0, button_id=f"on_q_{i}")
            for i, entry in enumerate(cleaned_entries[:5], 1)
        )
        return (row1, row2)
    return (row1,)


def menu_or_score_buttons(quick_entries: Sequence[str] = (), *, game: str | None = None) -> ButtonRows:
    cleaned_entries = [_strip_on_prefix(e) for e in quick_entries if _strip_on_prefix(e)] or [
        "猜歌",
        "猜卡面",
        "猜曲绘",
    ]
    row1 = tuple(
        NativeButton(entry, f"/{entry}", enter=True, style=1 if i == 1 else 0, button_id=f"on_m_{i}")
        for i, entry in enumerate(cleaned_entries[:5], 1)
    )
    if game and game in GAME_LABELS:
        label = GAME_LABELS[game]
        row2 = (
            NativeButton(f"{label}排行", f"/{label}排行榜", enter=True, style=0, button_id=f"on_mr_{game}"),
            NativeButton(f"{label}分数", f"/{label}个人分数", enter=True, style=0, button_id=f"on_ms_{game}"),
        )
        return (row1, row2)
    row2 = (
        NativeButton("猜歌排行", "/猜歌排行榜", enter=True, style=0, button_id="on_rk_song"),
        NativeButton("猜卡排行", "/猜卡面排行榜", enter=True, style=0, button_id="on_rk_card"),
        NativeButton("曲绘排行", "/猜曲绘排行榜", enter=True, style=0, button_id="on_rk_jacket"),
    )
    return (row1, row2)
