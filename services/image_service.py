"""图片效果与渲染服务。

- 猜卡面：7 种效果（模糊/分块/切割/截取）
- 猜曲绘：4 种效果（模糊/随机裁切/分块简易/分块困难）
- 猜歌：12 个曲绘选项图
- 排行榜：沿用原插件的横向表格 UI
"""

from __future__ import annotations

from collections import OrderedDict
import os
import random
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from PIL import Image, ImageDraw, ImageFilter, ImageFont

try:
    from PIL.Image import Resampling

    LANCZOS = Resampling.LANCZOS
except ImportError:  # pragma: no cover
    LANCZOS = 1

try:
    from pilmoji import Pilmoji
except Exception:  # noqa: BLE001
    Pilmoji = None  # type: ignore

try:
    from astrbot.api import logger
except ImportError:  # pragma: no cover
    import logging

    logger = logging.getLogger("astrbot_plugin_on_games")


CARD_DEFAULT_EFFECTS = {
    "light_blur": {
        "name": "轻度模糊",
        "description": "轻微高斯模糊",
        "enabled": True,
        "difficulty": 1,
        "blur_radius": 40,
    },
    "heavy_blur": {
        "name": "重度模糊",
        "description": "较强高斯模糊",
        "enabled": True,
        "difficulty": 2,
        "blur_radius": 80,
    },
    "shuffle_blocks_easy": {
        "name": "分块打乱(简易)",
        "description": "较大方块随机重排",
        "enabled": True,
        "difficulty": 1,
        "block_size": 128,
    },
    "shuffle_blocks_hard": {
        "name": "分块打乱(困难)",
        "description": "较小方块随机重排",
        "enabled": True,
        "difficulty": 3,
        "block_size": 48,
    },
    "horizontal_slice": {
        "name": "横向切割",
        "description": "横向长条随机重排",
        "enabled": True,
        "difficulty": 2,
        "slice_count": 16,
    },
    "vertical_slice": {
        "name": "纵向切割",
        "description": "纵向长条随机重排",
        "enabled": True,
        "difficulty": 2,
        "slice_count": 16,
    },
    "crop_area": {
        "name": "截取区域",
        "description": "随机显示一部分区域",
        "enabled": True,
        "difficulty": 1,
        "crop_ratio": 0.35,
    },
}

JACKET_DEFAULT_EFFECTS = {
    "blur": {
        "name": "模糊",
        "description": "高斯模糊",
        "enabled": True,
        "difficulty": 1,
        "blur_radius": 35,
    },
    "random_crop": {
        "name": "随机裁切",
        "description": "只显示封面的一小部分",
        "enabled": True,
        "difficulty": 1,
        "crop_ratio": 0.3,
    },
    "shuffle_blocks_easy": {
        "name": "分块打乱(简易)",
        "description": "较大方块随机重排",
        "enabled": True,
        "difficulty": 1,
        "block_size": 50,
    },
    "shuffle_blocks_hard": {
        "name": "分块打乱(困难)",
        "description": "较小方块随机重排",
        "enabled": True,
        "difficulty": 3,
        "block_size": 20,
    },
}


class ImageService:
    def __init__(
        self,
        resources_dir: Path,
        output_dir: Path,
        config,
        display_name_resolver: Optional[Callable[[str, Optional[str]], str]] = None,
    ):
        self.resources_dir = Path(resources_dir)
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.config = config
        self.display_name_resolver = display_name_resolver
        self.card_effects = self._build_effects(CARD_DEFAULT_EFFECTS, "card_effects")
        self.jacket_effects = self._build_effects(
            JACKET_DEFAULT_EFFECTS, "jacket_effects"
        )
        # 按 (font_path, size) 懒加载并去重缓存，避免启动期直接 mmap 8 份 .ttf
        self._font_cache: OrderedDict[tuple[str, int], object] = OrderedDict()
        self._font_cache_max = 16
        self._font_lock = threading.Lock()
        # Pilmoji 远端 CDN 异常熔断冷却（秒），避免 SSL/网络故障逐行阻塞或打挂排行榜渲染
        self._pilmoji_cooldown_seconds = 120.0
        self._pilmoji_disabled_until = 0.0
        self._pilmoji_lock = threading.Lock()

    # ---------- 配置 ----------

    @staticmethod
    def _deep_copy(effects: dict) -> dict:
        return {k: dict(v) for k, v in effects.items()}

    def _build_effects(self, defaults: dict, config_key: str) -> dict:
        effects = self._deep_copy(defaults)
        overrides = self.config.get(config_key, {}) if self.config else {}
        if not isinstance(overrides, dict):
            return effects
        for name, values in overrides.items():
            if name not in effects or not isinstance(values, dict):
                continue
            if "enabled" in values:
                effects[name]["enabled"] = bool(values["enabled"])
            if "difficulty" in values:
                try:
                    val = int(values["difficulty"])
                    effects[name]["difficulty"] = max(1, min(10, val))
                except (TypeError, ValueError):
                    pass
            for param in ("blur_radius", "block_size", "slice_count"):
                if param in values:
                    try:
                        effects[name][param] = max(1, int(values[param]))
                    except (TypeError, ValueError):
                        pass
            for param in ("crop_ratio",):
                if param in values:
                    try:
                        effects[name][param] = max(0.1, min(1.0, float(values[param])))
                    except (TypeError, ValueError):
                        pass
        return effects

    def get_enabled_card_effects(self) -> list[str]:
        return [k for k, v in self.card_effects.items() if v.get("enabled", True)]

    def get_enabled_jacket_effects(self) -> list[str]:
        return [k for k, v in self.jacket_effects.items() if v.get("enabled", True)]

    def random_card_effect(self) -> tuple[str, str, int]:
        enabled = self.get_enabled_card_effects()
        if not enabled:
            return "none", "无效果", 1
        name = random.choice(enabled)
        info = self.card_effects[name]
        return name, info["name"], int(info.get("difficulty", 1))

    def random_jacket_effect(self) -> tuple[str, str, int]:
        enabled = self.get_enabled_jacket_effects()
        if not enabled:
            # 全部效果关闭时也要给最低 1 分，否则答对得 0 分（卡面分支一直是 1）
            return "none", "无效果", 1
        name = random.choice(enabled)
        info = self.jacket_effects[name]
        return name, info["name"], int(info.get("difficulty", 1))

    # ---------- 字体 ----------

    def _get_font(self, size: int):
        font_path = self.resources_dir / "font.ttf"
        key = (str(font_path), int(size))
        with self._font_lock:
            cached = self._font_cache.get(key)
            if cached is not None:
                self._font_cache.move_to_end(key)
                return cached
        font = None
        try:
            if font_path.exists():
                font = ImageFont.truetype(str(font_path), int(size))
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[OurNotes] 字体加载失败: {exc}")
        if font is None:
            font = ImageFont.load_default()
        with self._font_lock:
            existing = self._font_cache.get(key)
            if existing is not None:
                self._font_cache.move_to_end(key)
                return existing
            self._font_cache[key] = font
            self._font_cache.move_to_end(key)
            while len(self._font_cache) > self._font_cache_max:
                self._font_cache.popitem(last=False)
            return font

    def clear_fonts(self) -> None:
        with self._font_lock:
            self._font_cache.clear()

    # ---------- Emoji / Pilmoji 安全绘制 ----------

    @staticmethod
    def _contains_emoji(text: str) -> bool:
        for ch in text:
            cp = ord(ch)
            if (
                cp > 0xFFFF
                or 0x2600 <= cp <= 0x27BF
                or 0x2300 <= cp <= 0x23FF
                or cp in (0x200D, 0xFE0E, 0xFE0F, 0x20E3)
            ):
                return True
        return False

    def _pilmoji_available(self) -> bool:
        if Pilmoji is None:
            return False
        with self._pilmoji_lock:
            return time.monotonic() >= self._pilmoji_disabled_until

    def _trip_pilmoji_breaker(self, exc: Exception) -> None:
        with self._pilmoji_lock:
            now = time.monotonic()
            was_active = now >= self._pilmoji_disabled_until
            self._pilmoji_disabled_until = now + self._pilmoji_cooldown_seconds
        if was_active:
            logger.warning(
                f"[OurNotes] Pilmoji 远端表情渲染失败，{int(self._pilmoji_cooldown_seconds)}秒内回退纯 PIL 文本渲染: {exc}"
            )

    @staticmethod
    def _pil_draw_text(
        draw: ImageDraw.ImageDraw,
        xy: tuple[float, float],
        text: str,
        *,
        font,
        fill,
        anchor: Optional[str] = None,
    ) -> None:
        try:
            if anchor:
                draw.text(xy, text, font=font, fill=fill, anchor=anchor)
            else:
                draw.text(xy, text, font=font, fill=fill)
        except ValueError:
            draw.text(xy, text, font=font, fill=fill)

    def _draw_text_safe(
        self,
        draw: ImageDraw.ImageDraw,
        pilmoji_holder: dict,
        img: Image.Image,
        xy: tuple[float, float],
        text: str,
        *,
        font,
        fill,
        anchor: Optional[str] = None,
        emoji_position_offset: tuple[int, int] = (0, 0),
    ) -> None:
        if not text:
            return
        if self._contains_emoji(text) and self._pilmoji_available():
            try:
                pilmoji_ctx = pilmoji_holder.get("ctx")
                if pilmoji_ctx is None:
                    pilmoji_ctx = Pilmoji(img)
                    pilmoji_ctx.__enter__()
                    pilmoji_holder["ctx"] = pilmoji_ctx
                kwargs = {
                    "font": font,
                    "fill": fill,
                    "emoji_position_offset": emoji_position_offset,
                }
                if anchor:
                    kwargs["anchor"] = anchor
                pilmoji_ctx.text(xy, text, **kwargs)
                return
            except Exception as exc:  # noqa: BLE001
                self._trip_pilmoji_breaker(exc)
        self._pil_draw_text(draw, xy, text, font=font, fill=fill, anchor=anchor)

    @staticmethod
    def _text_size(draw: ImageDraw.ImageDraw, text: str, font) -> tuple[int, int]:
        try:
            bbox = draw.textbbox((0, 0), text, font=font)
            return int(bbox[2] - bbox[0]), int(bbox[3] - bbox[1])
        except Exception:
            try:
                bbox = font.getbbox(text)
                return int(bbox[2] - bbox[0]), int(bbox[3] - bbox[1])
            except Exception:
                return len(text) * 10, 20

    @property
    def title_font(self):
        return self._get_font(48)

    @property
    def header_font(self):
        return self._get_font(28)

    @property
    def body_font(self):
        return self._get_font(26)

    @property
    def id_font(self):
        return self._get_font(16)

    @property
    def medal_font(self):
        return self._get_font(36)

    @property
    def option_header_font(self):
        return self._get_font(36)

    @property
    def card_title_font(self):
        return self._get_font(24)

    @property
    def card_subtitle_font(self):
        return self._get_font(16)

    # ---------- 基础效果 ----------

    @staticmethod
    def _shuffle_blocks(img: Image.Image, block_size: int = 50) -> Image.Image:
        try:
            w, h = img.size
            block_size = max(1, int(block_size))
            result = Image.new(img.mode, (w, h))
            positions = [
                (x, y)
                for y in range(0, h, block_size)
                for x in range(0, w, block_size)
            ]
            shuffled = positions.copy()
            random.shuffle(shuffled)
            for idx, (orig_x, orig_y) in enumerate(positions):
                current_w = min(block_size, w - orig_x)
                current_h = min(block_size, h - orig_y)
                block = img.crop((orig_x, orig_y, orig_x + current_w, orig_y + current_h))
                new_x, new_y = shuffled[idx]
                new_w = min(block_size, w - new_x)
                new_h = min(block_size, h - new_y)
                if current_w != new_w or current_h != new_h:
                    try:
                        resized = block.resize((new_w, new_h), LANCZOS)
                    except Exception:
                        resized = block.resize((new_w, new_h))
                    block.close()
                    block = resized
                result.paste(block, (new_x, new_y))
                block.close()
            return result
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[OurNotes] 分块打乱失败: {exc}", exc_info=True)
            return img

    @staticmethod
    def _horizontal_slice(img: Image.Image, slice_count: int = 8) -> Image.Image:
        try:
            w, h = img.size
            slice_count = max(2, min(int(slice_count), max(2, h)))
            slice_height = max(1, h // slice_count)
            slices = []
            for i in range(slice_count):
                y_start = i * slice_height
                if y_start >= h:
                    break
                y_end = (i + 1) * slice_height if i < slice_count - 1 else h
                slices.append(img.crop((0, y_start, w, y_end)))
            random.shuffle(slices)
            result = Image.new(img.mode, (w, h))
            y_offset = 0
            for piece in slices:
                result.paste(piece, (0, y_offset))
                y_offset += piece.size[1]
                piece.close()
            return result
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[OurNotes] 横向切割失败: {exc}", exc_info=True)
            return img

    @staticmethod
    def _vertical_slice(img: Image.Image, slice_count: int = 8) -> Image.Image:
        try:
            w, h = img.size
            slice_count = max(2, min(int(slice_count), max(2, w)))
            slice_width = max(1, w // slice_count)
            slices = []
            for i in range(slice_count):
                x_start = i * slice_width
                if x_start >= w:
                    break
                x_end = (i + 1) * slice_width if i < slice_count - 1 else w
                slices.append(img.crop((x_start, 0, x_end, h)))
            random.shuffle(slices)
            result = Image.new(img.mode, (w, h))
            x_offset = 0
            for piece in slices:
                result.paste(piece, (x_offset, 0))
                x_offset += piece.size[0]
                piece.close()
            return result
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[OurNotes] 纵向切割失败: {exc}", exc_info=True)
            return img

    @staticmethod
    def _crop_area(img: Image.Image, crop_ratio: float = 0.5) -> Image.Image:
        try:
            w, h = img.size
            crop_w = min(w, max(int(w * crop_ratio), 50))
            crop_h = min(h, max(int(h * crop_ratio), 50))
            max_x = max(0, w - crop_w)
            max_y = max(0, h - crop_h)
            x = random.randint(0, max_x) if max_x else 0
            y = random.randint(0, max_y) if max_y else 0
            return img.crop((x, y, x + crop_w, y + crop_h))
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[OurNotes] 截取区域失败: {exc}", exc_info=True)
            return img

    def _apply_card_effect(self, img: Image.Image, name: str) -> Image.Image:
        info = self.card_effects.get(name)
        if not info:
            return img
        if name == "light_blur":
            return img.filter(ImageFilter.GaussianBlur(radius=info.get("blur_radius", 40)))
        if name == "heavy_blur":
            return img.filter(ImageFilter.GaussianBlur(radius=info.get("blur_radius", 80)))
        if name in ("shuffle_blocks_easy", "shuffle_blocks_hard"):
            return self._shuffle_blocks(img, int(info.get("block_size", 128)))
        if name == "horizontal_slice":
            return self._horizontal_slice(img, int(info.get("slice_count", 16)))
        if name == "vertical_slice":
            return self._vertical_slice(img, int(info.get("slice_count", 16)))
        if name == "crop_area":
            return self._crop_area(img, float(info.get("crop_ratio", 0.35)))
        return img

    def apply_card_effects(self, img: Image.Image, names: list[str]) -> Image.Image:
        result = img.copy()
        for name in names:
            if name in self.card_effects:
                nxt = self._apply_card_effect(result, name)
                if nxt is not result:
                    result.close()
                    result = nxt
        return result

    def apply_jacket_effect(self, img: Image.Image, name: str) -> tuple[Image.Image, int]:
        info = self.jacket_effects.get(name)
        if not info:
            # "none" / 未知效果：与 random_jacket_effect 保持一致，最低 1 分
            return img, 1
        difficulty = int(info.get("difficulty", 1))
        if name == "blur":
            return (
                img.filter(ImageFilter.GaussianBlur(radius=info.get("blur_radius", 35))),
                difficulty,
            )
        if name == "random_crop":
            return self._crop_area(img, float(info.get("crop_ratio", 0.3))), difficulty
        if name in ("shuffle_blocks_easy", "shuffle_blocks_hard"):
            return self._shuffle_blocks(img, int(info.get("block_size", 50))), difficulty
        return img, difficulty

    # ---------- 选项图（两列卡片，封面在右、标题在左） ----------

    @staticmethod
    def _text_width(draw: ImageDraw.ImageDraw, text: str, font) -> int:
        try:
            return int(draw.textlength(text, font=font))
        except Exception:
            try:
                bbox = font.getbbox(text)
                return int(bbox[2] - bbox[0])
            except Exception:
                return len(text) * 10

    def _truncate_to_width(self, draw, text: str, font, max_width: int) -> str:
        if not text:
            return ""
        if self._text_width(draw, text, font) <= max_width:
            return text
        suffix = "..."
        while text and self._text_width(draw, text + suffix, font) > max_width:
            text = text[:-1]
        return (text + suffix) if text else ""

    @staticmethod
    def _square_cover(image: Image.Image, size: int) -> Image.Image:
        """居中裁成正方形并加圆角，先缩放再转 RGBA 节省瞬态内存。"""
        width, height = image.size
        side = min(width, height)
        left = (width - side) // 2
        top = (height - side) // 2
        cropped = image.crop((left, top, left + side, top + side))
        try:
            resized = cropped.resize((size, size), LANCZOS)
        finally:
            cropped.close()
        try:
            cover = resized.convert("RGBA")
        finally:
            resized.close()
        mask = Image.new("L", (size, size), 0)
        try:
            ImageDraw.Draw(mask).rounded_rectangle(
                [0, 0, size, size], radius=10, fill=255
            )
            output = Image.new("RGBA", (size, size), (0, 0, 0, 0))
            output.paste(cover, (0, 0))
            output.putalpha(mask)
            return output
        finally:
            cover.close()
            mask.close()

    def _wrap_to_width(
        self, draw: ImageDraw.ImageDraw, text: str, font, max_width: int, max_lines: int = 2
    ) -> list[str]:
        if not text:
            return []
        lines: list[str] = []
        remaining = str(text)
        while remaining and len(lines) < max_lines:
            if self._text_width(draw, remaining, font) <= max_width:
                lines.append(remaining)
                remaining = ""
                break
            if len(lines) == max_lines - 1:
                lines.append(self._truncate_to_width(draw, remaining, font, max_width))
                remaining = ""
                break
            cut = 0
            for idx in range(1, len(remaining) + 1):
                if self._text_width(draw, remaining[:idx], font) <= max_width:
                    cut = idx
                else:
                    break
            if cut <= 0:
                cut = 1
            # 优先在空格处换行（针对英文长歌名）
            space_idx = remaining.rfind(" ", 0, cut + 1)
            if space_idx >= max(1, cut // 2):
                lines.append(remaining[:space_idx].rstrip())
                remaining = remaining[space_idx:].lstrip()
            else:
                lines.append(remaining[:cut])
                remaining = remaining[cut:]
        return lines

    def create_options_image(
        self,
        options: list[dict],
        jackets: list[Optional[Image.Image]],
        output_dir: Optional[Path] = None,
    ) -> Optional[str]:
        output_dir = Path(output_dir or self.output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        img: Optional[Image.Image] = None
        try:
            columns = 2
            card_w, card_h = 480, 160
            gap, padding, cover_size = 20, 15, 130
            header_h = 80
            rows = max(1, (len(options) + columns - 1) // columns)
            img_w = columns * card_w + (columns + 1) * gap
            img_h = header_h + rows * card_h + (rows + 1) * gap

            img = Image.new("RGB", (img_w, img_h), (245, 247, 252))
            draw = ImageDraw.Draw(img)

            header = f"请发送正确答案 (1-{len(options)})"
            header_w = self._text_width(draw, header, self.option_header_font)
            draw.text(
                ((img_w - header_w) // 2, 22),
                header,
                font=self.option_header_font,
                fill=(79, 108, 224),
            )

            for i, option in enumerate(options[: columns * rows]):
                row_idx, col_idx = i // columns, i % columns
                x = gap + col_idx * (card_w + gap)
                y = header_h + gap + row_idx * (card_h + gap)

                draw.rounded_rectangle(
                    [x, y, x + card_w, y + card_h],
                    radius=15,
                    fill=(255, 255, 255),
                    outline=(222, 226, 236),
                    width=1,
                )

                cover_x = x + card_w - cover_size - padding
                cover_y = y + (card_h - cover_size) // 2
                jacket = jackets[i] if i < len(jackets) else None
                if jacket is not None:
                    try:
                        cover = self._square_cover(jacket, cover_size)
                        try:
                            img.paste(cover, (cover_x, cover_y), cover)
                        finally:
                            cover.close()
                    except Exception:
                        jacket = None
                if jacket is None:
                    draw.rounded_rectangle(
                        [
                            cover_x,
                            cover_y,
                            cover_x + cover_size,
                            cover_y + cover_size,
                        ],
                        radius=10,
                        fill=(233, 236, 239),
                    )
                    draw.text(
                        (cover_x + cover_size / 2, cover_y + cover_size / 2),
                        "?",
                        font=self.card_title_font,
                        fill=(173, 181, 189),
                        anchor="mm",
                    )

                num_x = x + padding
                title_x = num_x + 48
                # 严格扣除编号列宽度与封面间距，防止长标题撞到右侧封面
                max_text_w = max(80, cover_x - title_x - 14)

                title_lines = self._wrap_to_width(
                    draw,
                    str(option.get("title") or ""),
                    self.card_title_font,
                    max_text_w,
                    max_lines=2,
                )
                subtitle = self._truncate_to_width(
                    draw,
                    str(option.get("band_name") or ""),
                    self.card_subtitle_font,
                    max_text_w,
                )
                title_lh = 32
                block_h = len(title_lines) * title_lh + (26 if subtitle else 0)
                text_y = y + max(padding, (card_h - block_h) // 2)

                draw.text(
                    (num_x, text_y),
                    f"{i + 1}.",
                    font=self.card_title_font,
                    fill=(79, 108, 224),
                )
                for li, line in enumerate(title_lines):
                    draw.text(
                        (title_x, text_y + li * title_lh),
                        line,
                        font=self.card_title_font,
                        fill=(33, 37, 41),
                    )
                if subtitle:
                    # 乐队名副标题与黑色标题左对齐（同一 x 坐标）。
                    sub_y = text_y + len(title_lines) * title_lh + 4
                    draw.text(
                        (title_x, sub_y),
                        subtitle,
                        font=self.card_subtitle_font,
                        fill=(108, 117, 125),
                    )

            path = output_dir / f"song_options_{time.time_ns()}.png"
            img.save(path)
            return str(path)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[OurNotes] 生成选项图失败: {exc}", exc_info=True)
            return None
        finally:
            if img is not None:
                try:
                    img.close()
                except Exception:
                    pass

    # ---------- 排行榜 ----------

    def create_ranking_image(
        self,
        rows: list[tuple],
        title_text: str,
        output_dir: Optional[Path] = None,
    ) -> Optional[str]:
        output_dir = Path(output_dir or self.output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        img: Optional[Image.Image] = None
        pilmoji_holder: dict = {}
        try:
            width = 850
            base_height = 250
            item_height = 72
            display_count = max(1, len(rows))
            height = base_height + display_count * item_height

            bg_start = (232, 240, 255)
            bg_end = (206, 218, 244)
            base_bg = Image.new("RGB", (width, height), bg_start)
            try:
                draw_bg = ImageDraw.Draw(base_bg)
                for y in range(height):
                    ratio = y / height
                    color = tuple(
                        int(bg_start[i] + (bg_end[i] - bg_start[i]) * ratio)
                        for i in range(3)
                    )
                    draw_bg.line([(0, y), (width, y)], fill=color)
                rgba_bg = base_bg.convert("RGBA")
            finally:
                base_bg.close()

            white_overlay = Image.new("RGBA", rgba_bg.size, (255, 255, 255, 110))
            try:
                img = Image.alpha_composite(rgba_bg, white_overlay)
            finally:
                rgba_bg.close()
                white_overlay.close()

            draw = ImageDraw.Draw(img)

            font_color = (30, 34, 52)
            shadow_color = (180, 186, 200, 120)
            header_color = (82, 92, 122)
            score_color = (230, 112, 18)
            accuracy_color = (0, 130, 126)

            center_x, title_y = int(width / 2), 76
            self._draw_text_safe(
                draw,
                pilmoji_holder,
                img,
                (center_x + 2, title_y + 2),
                title_text,
                font=self.title_font,
                fill=shadow_color,
                anchor="mm",
                emoji_position_offset=(0, 6),
            )
            self._draw_text_safe(
                draw,
                pilmoji_holder,
                img,
                (center_x, title_y),
                title_text,
                font=self.title_font,
                fill=font_color,
                anchor="mm",
                emoji_position_offset=(0, 6),
            )

            headers = ["排名", "玩家", "总分", "正确率", "总次数"]
            col_positions = [40, 150, 500, 610, 720]
            title_height = self._text_size(draw, title_text, self.title_font)[1]
            current_y = title_y + int(title_height / 2) + 42
            for header, col_x in zip(headers, col_positions, strict=True):
                self._draw_text_safe(
                    draw,
                    pilmoji_holder,
                    img,
                    (col_x, current_y),
                    header,
                    font=self.header_font,
                    fill=header_color,
                )

            current_y += 50
            rank_icons = ["🥇", "🥈", "🥉"]
            medal_tints = [
                (255, 244, 214, 155),
                (238, 243, 250, 155),
                (250, 236, 224, 155),
            ]

            if not rows:
                draw.rounded_rectangle(
                    [30, current_y + 4, width - 30, current_y + 66],
                    radius=12,
                    fill=(255, 255, 255, 165),
                    outline=(205, 214, 232, 180),
                    width=1,
                )
                self._draw_text_safe(
                    draw,
                    pilmoji_holder,
                    img,
                    (center_x, current_y + 35),
                    "暂无上榜记录，快来玩一局吧！",
                    font=self.body_font,
                    fill=header_color,
                    anchor="mm",
                )
            else:
                for i, row in enumerate(rows):
                    user_id = str(row[0])
                    user_name = str(row[1] or "").strip()
                    custom_name = str(row[2]).strip() if len(row) > 2 and row[2] else None
                    score = str(row[3] if len(row) > 3 else 0)
                    attempts_raw = row[4] if len(row) > 4 else 0
                    correct_raw = row[5] if len(row) > 5 else 0

                    attempts = int(attempts_raw or 0)
                    correct = int(correct_raw or 0)
                    preferred = custom_name if custom_name else user_name
                    if self.display_name_resolver:
                        display_name = self.display_name_resolver(user_id, preferred)
                    else:
                        display_name = preferred or "未知用户"
                    accuracy = (
                        f"{(correct * 100 / attempts if attempts > 0 else 0):.1f}%"
                    )

                    row_bg = medal_tints[i] if i < 3 else (
                        (255, 255, 255, 150) if i % 2 == 0 else (246, 249, 255, 130)
                    )
                    draw.rounded_rectangle(
                        [28, current_y, width - 28, current_y + item_height - 8],
                        radius=12,
                        fill=row_bg,
                        outline=(212, 220, 236, 150),
                        width=1,
                    )

                    rank = i + 1
                    row_mid_y = current_y + (item_height - 8) // 2
                    rank_num_align_x = 128
                    if i < 3:
                        self._draw_text_safe(
                            draw,
                            pilmoji_holder,
                            img,
                            (col_positions[0] + 6, current_y - 12),
                            rank_icons[i],
                            font=self.medal_font,
                            fill=font_color,
                        )
                    self._draw_text_safe(
                        draw,
                        pilmoji_holder,
                        img,
                        (rank_num_align_x, row_mid_y),
                        str(rank),
                        font=self.body_font,
                        fill=font_color,
                        anchor="rm",
                    )

                    name_x = col_positions[1]
                    max_name_width = col_positions[2] - name_x - 20
                    raw_display_name = display_name
                    show_orig_name = (
                        bool(user_name and custom_name)
                        and raw_display_name != user_name
                        and raw_display_name != "[此用户已被BOT拉黑]"
                    )
                    display_name = self._truncate_to_width(
                        draw, raw_display_name, self.body_font, max_name_width
                    )
                    self._draw_text_safe(
                        draw,
                        pilmoji_holder,
                        img,
                        (name_x, current_y + 10),
                        display_name,
                        font=self.body_font,
                        fill=font_color,
                    )
                    disp_uid = (
                        f"{user_id[:4]}…{user_id[-4:]}"
                        if isinstance(user_id, str) and len(user_id) == 32 and all(ch in "0123456789abcdefABCDEF" for ch in user_id)
                        else user_id
                    )
                    if show_orig_name:
                        id_text = f"原名: {user_name} · ID: {disp_uid}"
                    else:
                        id_text = f"ID: {disp_uid}"
                    id_text = self._truncate_to_width(
                        draw, id_text, self.id_font, max_name_width
                    )
                    self._draw_text_safe(
                        draw,
                        pilmoji_holder,
                        img,
                        (col_positions[1], current_y + 40),
                        id_text,
                        font=self.id_font,
                        fill=header_color,
                    )
                    self._draw_text_safe(
                        draw,
                        pilmoji_holder,
                        img,
                        (col_positions[2], row_mid_y),
                        score,
                        font=self.body_font,
                        fill=score_color,
                        anchor="lm",
                    )
                    self._draw_text_safe(
                        draw,
                        pilmoji_holder,
                        img,
                        (col_positions[3], row_mid_y),
                        accuracy,
                        font=self.body_font,
                        fill=accuracy_color,
                        anchor="lm",
                    )
                    self._draw_text_safe(
                        draw,
                        pilmoji_holder,
                        img,
                        (col_positions[4], row_mid_y),
                        str(attempts),
                        font=self.body_font,
                        fill=font_color,
                        anchor="lm",
                    )

                    current_y += item_height

            footer_text = f"更新于 {datetime.now().strftime('%Y-%m-%d %H:%M')}"
            self._draw_text_safe(
                draw,
                pilmoji_holder,
                img,
                (center_x, height - 24),
                footer_text,
                font=self.id_font,
                fill=header_color,
                anchor="ms",
            )

            path = output_dir / f"ranking_{time.time_ns()}.png"
            img.save(path)
            return str(path)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[OurNotes] 渲染排行榜失败: {exc}", exc_info=True)
            return None
        finally:
            pilmoji_ctx = pilmoji_holder.get("ctx")
            if pilmoji_ctx is not None:
                try:
                    pilmoji_ctx.__exit__(None, None, None)
                except Exception:
                    pass
            if img is not None:
                try:
                    img.close()
                except Exception:
                    pass

    # ---------- 压缩 ----------

    def compress_image(
        self,
        img: Image.Image,
        max_size: int = 800,
        quality: int = 90,
        prefix: str = "answer",
    ) -> Optional[str]:
        owned: list[Image.Image] = []
        try:
            img.thumbnail((max_size, max_size), LANCZOS)
            target = img
            if target.mode in ("RGBA", "P", "LA"):
                background = Image.new("RGB", target.size, (255, 255, 255))
                owned.append(background)
                if target.mode == "P":
                    converted = target.convert("RGBA")
                    owned.append(converted)
                    target = converted
                if target.mode in ("RGBA", "LA"):
                    mask = target.getchannel("A")
                    try:
                        background.paste(target, mask=mask)
                    finally:
                        mask.close()
                else:
                    background.paste(target)
                target = background
            elif target.mode != "RGB":
                converted = target.convert("RGB")
                owned.append(converted)
                target = converted

            os.makedirs(self.output_dir, exist_ok=True)
            path = self.output_dir / f"{prefix}_{time.time_ns()}.jpg"
            target.save(path, format="JPEG", quality=quality)
            return str(path)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[OurNotes] 压缩图片失败: {exc}")
            return None
        finally:
            for item in owned:
                try:
                    item.close()
                except Exception:
                    pass
