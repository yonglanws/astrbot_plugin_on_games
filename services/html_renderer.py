"""HTML + Jinja2 + AstrBot t2i 渲染服务（复刻海龟汤日系印刷票据风）。

与 PJSK 娱乐插件共享同一视觉语言，OurNotes 使用海龟汤同款 #5140A8 紫靛主题色。
"""

from __future__ import annotations

import asyncio
import base64
import io
import re
import weakref
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

import jinja2
from PIL import Image

try:
    from astrbot.api import logger
except ImportError:  # pragma: no cover
    import logging

    logger = logging.getLogger("astrbot_plugin_on_games")

_REMOTE_JINJA_OPEN_RE = re.compile(r"\{(?=[{%#])")

OURNOTES_THEME: dict[str, str] = {
    "name": "Our Notes",
    "wordmark": "OUR NOTES",
    "accent": "#5140A8",
    "accent_dark": "#382A7B",
    "accent_soft": "#F0EDFA",
    "accent_ink": "#1A1533",
    "paper": "#FFFFFF",
    "paper_alt": "#F5F4F8",
    "canvas": "#EAE8F1",
    "ink": "#171620",
    "muted": "#615D72",
    "subtle": "#8D88A0",
    "line": "#DFDCE9",
    "tone_bg": "#5140A8",
    "tone_fg": "#FFFFFF",
}

_DEFAULT_OPTIONS = {
    "type": "png",
    "full_page": True,
    "viewport_width": 860,
    "viewport_height": 200,
}

_RENDER_LOCKS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = weakref.WeakKeyDictionary()


def _get_render_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _RENDER_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _RENDER_LOCKS[loop] = lock
    return lock


def _is_blank_image(path: Path) -> bool:
    """检测远端 t2i 在并发下偶发返回的纯白/纯色空图或损坏文件。"""
    try:
        with Image.open(path) as im:
            with im.convert("RGB") as rgb:
                extrema = rgb.getextrema()
        return all((hi - lo) <= 3 for lo, hi in extrema)
    except Exception:
        return True


def escape_remote_jinja(html: str) -> str:
    if not html:
        return ""
    return _REMOTE_JINJA_OPEN_RE.sub("&#123;", html)


def _mask_uid(uid: str) -> str:
    s = str(uid or "").strip()
    if len(s) == 32 and all(ch in "0123456789abcdefABCDEF" for ch in s):
        return f"{s[:4]}…{s[-4:]}"
    return s


def image_to_data_uri(img: Optional[Image.Image], max_side: int = 160, quality: int = 80) -> str:
    if img is None:
        return ""
    work = img.copy()
    owned: list[Image.Image] = [work]
    try:
        work.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        target = work
        if target.mode in ("RGBA", "LA", "P"):
            if target.mode == "P":
                conv = target.convert("RGBA")
                owned.append(conv)
                target = conv
            bg = Image.new("RGB", target.size, (255, 255, 255))
            owned.append(bg)
            if target.mode in ("RGBA", "LA"):
                alpha = target.getchannel("A")
                try:
                    bg.paste(target, mask=alpha)
                finally:
                    alpha.close()
            else:
                bg.paste(target)
            target = bg
        elif target.mode != "RGB":
            conv = target.convert("RGB")
            owned.append(conv)
            target = conv
        buf = io.BytesIO()
        target.save(buf, format="JPEG", quality=quality)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return f"data:image/jpeg;base64,{b64}"
    except Exception:
        return ""
    finally:
        for item in reversed(owned):
            try:
                item.close()
            except Exception:
                pass


class HtmlRenderer:
    def __init__(self, templates_dir: Path) -> None:
        self.templates_dir = Path(templates_dir)
        self.env = jinja2.Environment(
            loader=jinja2.FileSystemLoader(str(self.templates_dir)),
            autoescape=True,
            undefined=jinja2.StrictUndefined,
            trim_blocks=True,
            lstrip_blocks=True,
        )

    def render_html(self, template_name: str, data: dict[str, Any]) -> str:
        tpl = self.env.get_template(template_name)
        return escape_remote_jinja(tpl.render(**data))

    async def render_image(
        self,
        html_render_func: Any,
        template_name: str,
        data: dict[str, Any],
        *,
        viewport_width: int = 860,
        umo: Optional[str] = None,
        timeout: float = 25.0,
    ) -> Optional[str]:
        if not callable(html_render_func):
            return None
        try:
            html = self.render_html(template_name, data)
        except Exception as exc:
            logger.warning(f"[OurNotes] 模板渲染失败 ({template_name}): {exc}")
            return None

        opts = dict(_DEFAULT_OPTIONS)
        opts["viewport_width"] = int(viewport_width)
        lock = _get_render_lock()
        max_attempts = 2
        for attempt in range(1, max_attempts + 1):
            try:
                async with lock:
                    try:
                        coro = html_render_func(html, {}, return_url=False, options=opts, umo=umo)
                    except TypeError:
                        coro = html_render_func(html, {}, return_url=False, options=opts)
                    result = await asyncio.wait_for(coro, timeout=max(5.0, float(timeout)))
                if not result:
                    return None
                res_str = str(result)
                if res_str.startswith(("http://", "https://")):
                    return res_str
                res_path = Path(res_str)
                if not res_path.is_file():
                    return None
                is_blank = await asyncio.to_thread(_is_blank_image, res_path)
                if is_blank:
                    logger.warning(
                        f"[OurNotes] t2i 返回纯色空图 ({template_name}, 第 {attempt}/{max_attempts} 次): {res_path.name}"
                    )
                    try:
                        res_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    if attempt < max_attempts:
                        await asyncio.sleep(0.2)
                        continue
                    return None
                return res_str
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[OurNotes] t2i 渲染 {template_name} 失败，回退 Pillow: {type(exc).__name__}: {exc}")
                return None
        return None

    @staticmethod
    def build_options_data(
        options: list[dict[str, Any]],
        jackets: list[Optional[Image.Image]],
        *,
        mode_label: str = "",
    ) -> dict[str, Any]:
        items = []
        for idx, opt in enumerate(options):
            jk = jackets[idx] if idx < len(jackets) else None
            items.append(
                {
                    "title": str(opt.get("title") or ""),
                    "band_name": str(opt.get("band_name") or ""),
                    "cover_uri": image_to_data_uri(jk, max_side=160, quality=80),
                }
            )
        return {
            "theme": OURNOTES_THEME,
            "title": "猜歌选项",
            "subtitle": "根据音频片段选择正确曲目",
            "mode_label": mode_label,
            "options": items,
        }

    @staticmethod
    def build_ranking_data(
        rows: list[tuple],
        title: str,
        game_label: str,
        display_name_resolver: Optional[Callable[[str, Optional[str]], str]] = None,
    ) -> dict[str, Any]:
        norm_rows = []
        for i, row in enumerate(rows, 1):
            uid = str(row[0])
            user_name = str(row[1] or "").strip()
            custom_name = str(row[2]).strip() if len(row) > 2 and row[2] else None
            score = int(row[3] if len(row) > 3 and row[3] is not None else 0)
            attempts = int(row[4] if len(row) > 4 and row[4] is not None else 0)
            correct = int(row[5] if len(row) > 5 and row[5] is not None else 0)
            preferred = custom_name if custom_name else user_name
            display_name = (
                display_name_resolver(uid, preferred)
                if display_name_resolver
                else (preferred or "未知用户")
            )
            disp_uid = _mask_uid(uid)
            if (
                user_name
                and custom_name
                and display_name != user_name
                and display_name != "[此用户已被BOT拉黑]"
            ):
                sub_id = f"原名: {user_name} · ID: {disp_uid}"
            else:
                sub_id = f"ID: {disp_uid}" if disp_uid else ""
            acc = f"{(correct * 100.0 / attempts):.1f}%" if attempts > 0 else "—"
            norm_rows.append(
                {
                    "rank": i,
                    "display_name": display_name,
                    "sub_id": sub_id,
                    "score": score,
                    "attempts": attempts,
                    "correct": correct,
                    "accuracy": acc,
                }
            )
        return {
            "theme": OURNOTES_THEME,
            "title": title,
            "scope_label": f"全服总榜 · {game_label}",
            "rows": norm_rows,
            "colophon": f"OurNotes 娱乐 · {game_label}排行",
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
