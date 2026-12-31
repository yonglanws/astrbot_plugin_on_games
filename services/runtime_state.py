"""持久化运行时状态（热重载 / 部署不丢进行中对局、冷却与防重复队列）。"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

try:
    from astrbot.api import logger
except ImportError:  # pragma: no cover
    import logging

    logger = logging.getLogger("astrbot_plugin_on_games")

SCHEMA_VERSION = 1
MAX_SNAPSHOT_AGE_SEC = 600.0


def encode_user_key(user_id: str, platform: str) -> str:
    return f"{user_id}\t{platform}"


def decode_user_key(raw: str) -> tuple[str, str]:
    if "\t" in raw:
        uid, plat = raw.split("\t", 1)
        return uid, plat
    return raw, "aiocqhttp"


def clear_stale_waiters(prefixes: tuple[str, ...]) -> int:
    """清理旧版 session_waiter 遗留在 AstrBot 核心全局表中的残留闭包。"""
    removed = 0
    try:
        from astrbot.core.utils import session_waiter as sw
    except Exception:
        return 0
    try:
        for key in list(getattr(sw, "USER_SESSIONS", {}).keys()):
            if any(str(key).startswith(p) for p in prefixes):
                sess = sw.USER_SESSIONS.pop(key, None)
                ctrl = getattr(sess, "session_controller", None)
                if ctrl is not None and hasattr(ctrl, "stop"):
                    try:
                        ctrl.stop()
                    except Exception:
                        pass
                removed += 1
        flt_list = getattr(sw, "FILTERS", None)
        if isinstance(flt_list, list):
            kept = []
            for flt in flt_list:
                ns = str(getattr(flt, "SESSION_PREFIX", "") or getattr(flt, "_ns", "") or "")
                if any(ns == p.rstrip(":") or ns.startswith(p) for p in prefixes):
                    removed += 1
                else:
                    kept.append(flt)
            if len(kept) != len(flt_list):
                flt_list[:] = kept
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"[OurNotes] 清理残留 session_waiter 失败: {exc}")
    return removed


class RuntimeStateStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def load(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[OurNotes] 运行时状态快照损坏，已忽略: {exc}")
            return {}
        ver = data.get("version") if isinstance(data, dict) else None
        if (
            not isinstance(data, dict)
            or not isinstance(ver, int)
            or isinstance(ver, bool)
            or ver != SCHEMA_VERSION
        ):
            return {}
        return data

    def save_sync(self, payload: dict[str, Any]) -> None:
        doc = {
            "version": SCHEMA_VERSION,
            "saved_at": time.time(),
            **payload,
        }
        tmp = self.path.with_name(
            f"{self.path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
        )
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.path)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[OurNotes] 保存运行时状态快照失败: {exc}")
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
