"""MoeNotes 资源服务：CF 友好的下载、磁盘缓存与后台预热。

资源 URL 规则（与 moenotes 源码一致）：
    {asset_base_url}[/{region}]/{language}/{key}
例如：
    https://storage-next.bdon.moe/moenotes-assets/current/zh-Hans/MemberCard/69/member_full/member_full.webp
    https://storage-next.bdon.moe/moenotes-assets/current/zh-Hans/Image/Jacket/jkt_001_100001/jkt_001_100001.webp
    https://storage-next.bdon.moe/moenotes-assets/current/zh-Hans/Cri/Sound/M_Mayoiuta/M_Mayoiuta.m4a

Cloudflare 首次回源可能较慢，之后边缘缓存会很快。插件侧再做一层磁盘缓存，
并通过后台预热把曲绘/完整卡面提前拉下来，避免玩家开局时等待。
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Iterable, Optional

from PIL import Image

try:
    from astrbot.api import logger
except ImportError:  # pragma: no cover
    import logging

    logger = logging.getLogger("astrbot_plugin_on_games")

from .http_client import HttpClient

DEFAULT_ASSET_BASE = "https://storage-next.bdon.moe/moenotes-assets/current"
DEFAULT_ASSET_LANGUAGE = "zh-Hans"
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_AUDIO_BYTES = 40 * 1024 * 1024


class AssetService:
    def __init__(self, data_dir: Path, config, http: Optional[HttpClient] = None):
        self.data_dir = Path(data_dir)
        self.cache_dir = self.data_dir / "assets"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.config = config
        self.http = http or HttpClient(
            timeout=int(config.get("request_timeout", 60) or 60),
            concurrency=int(config.get("download_concurrency", 4) or 4),
            retries=int(config.get("download_retries", 3) or 3),
        )
        self._owns_http = http is None
        self._locks: dict[str, asyncio.Lock] = {}
        self._lock_refs: dict[str, int] = {}
        self._prefetch_task: Optional[asyncio.Task] = None
        self._stopping = False

    # ---------- URL / 路径 ----------

    @property
    def base_url(self) -> str:
        value = str(self.config.get("asset_base_url", DEFAULT_ASSET_BASE) or DEFAULT_ASSET_BASE)
        return value.strip().rstrip("/")

    @property
    def language(self) -> str:
        value = str(
            self.config.get("asset_language", DEFAULT_ASSET_LANGUAGE)
            or DEFAULT_ASSET_LANGUAGE
        )
        return value.strip().strip("/")

    def get_url(self, key: str) -> str:
        key = str(key or "").strip().lstrip("/")
        return f"{self.base_url}/{self.language}/{key}"

    def cache_path(self, key: str) -> Path:
        parts = [p for p in str(key or "").replace("\\", "/").split("/") if p]
        # 防御路径穿越
        safe_parts = [p for p in parts if p not in (".", "..")]
        base_dir = self.cache_dir
        if self.language != DEFAULT_ASSET_LANGUAGE or self.base_url != DEFAULT_ASSET_BASE:
            url_tag = hashlib.sha1(self.base_url.encode("utf-8")).hexdigest()[:8]
            base_dir = self.cache_dir / f"{self.language}_{url_tag}"
        return base_dir.joinpath(*safe_parts)

    def is_cached(self, key: str) -> bool:
        path = self.cache_path(key)
        try:
            return path.exists() and path.stat().st_size > 0
        except OSError:
            return False

    async def start(self) -> None:
        if self._owns_http:
            await self.http.start()

    async def close(self) -> None:
        self._stopping = True
        if self._prefetch_task:
            self._prefetch_task.cancel()
            try:
                await self._prefetch_task
            except (asyncio.CancelledError, Exception):
                pass
            self._prefetch_task = None
        self._locks.clear()
        self._lock_refs.clear()
        if self._owns_http:
            await self.http.close()

    # ---------- 磁盘缓存读写（在工作线程中执行） ----------

    @staticmethod
    def _touch_mtime_throttled(path: Path, st_mtime: float) -> None:
        """按小时节流刷新 mtime，使 cleanup_cache 更贴近真实 LRU 淘汰。"""
        now = time.time()
        if now - st_mtime > 3600:
            try:
                os.utime(path, (now, now))
            except OSError:
                pass

    @classmethod
    def _read_cached_bytes_sync(cls, path: Path) -> Optional[bytes]:
        try:
            stat = path.stat()
            if stat.st_size <= 0:
                return None
            data = path.read_bytes()
            if not data:
                return None
            head = data[:64].lstrip().lower()
            if head.startswith((b"<!doctype", b"<html")):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
                return None
            cls._touch_mtime_throttled(path, stat.st_mtime)
            return data
        except OSError:
            return None

    @classmethod
    def _check_cached_audio_sync(cls, path: Path) -> bool:
        try:
            stat = path.stat()
            if stat.st_size <= 0:
                return False
            with path.open("rb") as f:
                head = f.read(64).lstrip().lower()
            if head.startswith((b"<!doctype", b"<html")):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
                return False
            cls._touch_mtime_throttled(path, stat.st_mtime)
            return True
        except OSError:
            return False

    @staticmethod
    def _write_cache_atomic_sync(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(
            f"{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
        )
        try:
            tmp.write_bytes(data)
            tmp.replace(path)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    @staticmethod
    def _decode_image_sync(data: bytes) -> Image.Image:
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            return image.copy()

    def invalidate_cache(self, key: str) -> bool:
        """删除损坏的缓存文件，供下次重新下载。"""
        path = self.cache_path(key)
        try:
            if path.exists():
                path.unlink(missing_ok=True)
                return True
        except OSError:
            pass
        return False

    def _acquire_key_lock(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        self._lock_refs[key] = self._lock_refs.get(key, 0) + 1
        return lock

    def _release_key_lock(self, key: str, lock: asyncio.Lock) -> None:
        remaining = self._lock_refs.get(key, 0) - 1
        if remaining <= 0:
            self._lock_refs.pop(key, None)
            if self._locks.get(key) is lock and not lock.locked():
                self._locks.pop(key, None)
        else:
            self._lock_refs[key] = remaining

    # ---------- 下载 ----------

    async def fetch_bytes(
        self,
        key: str,
        *,
        max_bytes: int = MAX_IMAGE_BYTES,
        timeout: Optional[int] = None,
    ) -> Optional[bytes]:
        path = self.cache_path(key)
        cached = await asyncio.to_thread(self._read_cached_bytes_sync, path)
        if cached is not None:
            return cached

        lock = self._acquire_key_lock(key)
        try:
            async with lock:
                # 等锁期间可能已被其它协程下载好
                cached = await asyncio.to_thread(self._read_cached_bytes_sync, path)
                if cached is not None:
                    return cached

                url = self.get_url(key)
                data = await self.http.get_bytes(
                    url,
                    retries=int(self.config.get("download_retries", 3) or 3),
                    timeout=timeout or int(self.config.get("request_timeout", 60) or 60),
                    max_bytes=max_bytes,
                    reject_html=True,
                )
                if not data:
                    return None

                try:
                    await asyncio.to_thread(self._write_cache_atomic_sync, path, data)
                except OSError as exc:
                    logger.warning(f"[OurNotes] 写入资源缓存失败 {path}: {exc}")
                return data
        finally:
            self._release_key_lock(key, lock)

    @classmethod
    def _open_cached_image_sync(cls, path: Path) -> Optional[Image.Image]:
        """缓存命中时直接从磁盘打开（仅读前 64B 拦截 HTML），避免整文件读入内存再 copy。"""
        try:
            stat = path.stat()
            if stat.st_size <= 0:
                return None
            with path.open("rb") as f:
                head = f.read(64).lstrip().lower()
            if head.startswith((b"<!doctype", b"<html")):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
                return None
            with Image.open(path) as image:
                image.load()
                copy_img = image.copy()
            cls._touch_mtime_throttled(path, stat.st_mtime)
            return copy_img
        except (Image.UnidentifiedImageError, SyntaxError):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            return None
        except (OSError, MemoryError, Image.DecompressionBombError):
            return None

    async def fetch_image(self, key: str, timeout: int = 30) -> Optional[Image.Image]:
        path = self.cache_path(key)
        cached_img = await asyncio.to_thread(self._open_cached_image_sync, path)
        if cached_img is not None:
            return cached_img
        data = await self.fetch_bytes(
            key, max_bytes=MAX_IMAGE_BYTES, timeout=timeout
        )
        if not data:
            return None
        try:
            return await asyncio.to_thread(self._decode_image_sync, data)
        except (MemoryError, Image.DecompressionBombError) as exc:
            logger.warning(f"[OurNotes] 图片解码资源超限 {key}: {exc}")
            return None
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[OurNotes] 图片解析失败 {key}: {exc}")
            # 损坏的缓存删除，下次重新下载
            await asyncio.to_thread(self.invalidate_cache, key)
            return None

    async def fetch_audio_path(self, key: str, timeout: int = 120) -> Optional[Path]:
        path = self.cache_path(key)
        if await asyncio.to_thread(self._check_cached_audio_sync, path):
            return path

        lock = self._acquire_key_lock(key)
        try:
            async with lock:
                if await asyncio.to_thread(self._check_cached_audio_sync, path):
                    return path

                url = self.get_url(key)
                data = await self.http.get_bytes(
                    url,
                    retries=int(self.config.get("download_retries", 3) or 3),
                    timeout=timeout or int(self.config.get("request_timeout", 60) or 60),
                    max_bytes=MAX_AUDIO_BYTES,
                    reject_html=True,
                )
                if not data:
                    return None
                try:
                    await asyncio.to_thread(self._write_cache_atomic_sync, path, data)
                except OSError as exc:
                    logger.warning(f"[OurNotes] 写入音频缓存失败 {path}: {exc}")
                    return None
                return path if await asyncio.to_thread(path.exists) else None
        finally:
            self._release_key_lock(key, lock)

    # ---------- 预热 ----------

    def start_prefetch(self, keys: Iterable[str]) -> None:
        if self._prefetch_task and not self._prefetch_task.done():
            return
        self._prefetch_task = asyncio.create_task(self._prefetch(list(dict.fromkeys(keys))))

    async def _prefetch(self, keys: list[str]) -> None:
        if not keys:
            return
        concurrency = max(1, int(self.config.get("prefetch_concurrency", 3) or 3))
        semaphore = asyncio.Semaphore(concurrency)
        done = 0
        failed = 0
        total = len(keys)

        async def one(key: str) -> None:
            nonlocal done, failed
            if self._stopping:
                return
            if await asyncio.to_thread(self.is_cached, key):
                done += 1
                return
            async with semaphore:
                data = await self.fetch_bytes(key)
                if data:
                    done += 1
                else:
                    failed += 1
                if (done + failed) % 25 == 0:
                    logger.info(
                        f"[OurNotes] 资源预热进度 {done + failed}/{total} "
                        f"(成功 {done}, 失败 {failed})"
                    )

        try:
            await asyncio.gather(*(one(key) for key in keys))
            logger.info(
                f"[OurNotes] 资源预热完成：成功 {done}/{total}，失败 {failed}。"
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[OurNotes] 资源预热异常: {exc}")

    # ---------- 缓存清理 ----------

    def cleanup_cache(self, max_mb: Optional[int] = None) -> int:
        """按 mtime 从旧到新删除缓存，直到低于上限的 80%。返回删除文件数。"""
        if max_mb is None:
            raw_max = self.config.get("asset_cache_max_mb", 1024)
            if raw_max is None or raw_max == "":
                max_mb = 1024
            else:
                try:
                    max_mb = int(raw_max)
                except (TypeError, ValueError):
                    max_mb = 1024
        if max_mb <= 0:
            total_only_audio = True
        else:
            total_only_audio = False

        raw_audio_max = self.config.get("audio_cache_max_mb", 256)
        if raw_audio_max is None or raw_audio_max == "":
            audio_max_mb = 256
        else:
            try:
                audio_max_mb = int(raw_audio_max)
            except (TypeError, ValueError):
                audio_max_mb = 256

        if total_only_audio and audio_max_mb <= 0:
            return 0

        now = time.time()
        files: list[tuple[float, int, Path]] = []
        audio_files: list[tuple[float, int, Path]] = []
        total = 0
        audio_total = 0
        try:
            for path in self.cache_dir.rglob("*"):
                if not path.is_file():
                    continue
                try:
                    stat = path.stat()
                except OSError:
                    continue
                if path.name.endswith(".tmp"):
                    # 仅清理遗留的孤立临时文件，避免误删正在写入的缓存。
                    if now - stat.st_mtime > 600:
                        try:
                            path.unlink(missing_ok=True)
                        except OSError:
                            pass
                    continue
                entry = (stat.st_mtime, stat.st_size, path)
                files.append(entry)
                total += stat.st_size
                if "cri/sound" in path.as_posix().lower():
                    audio_files.append(entry)
                    audio_total += stat.st_size
        except OSError:
            return 0

        removed = 0
        removed_paths: set[Path] = set()
        if audio_max_mb > 0 and audio_total > audio_max_mb * 1024 * 1024:
            a_target = int(audio_max_mb * 1024 * 1024 * 0.8)
            audio_files.sort(key=lambda item: item[0])
            for _, size, path in audio_files:
                if audio_total <= a_target:
                    break
                try:
                    path.unlink()
                    audio_total -= size
                    total -= size
                    removed += 1
                    removed_paths.add(path)
                except OSError:
                    continue

        if not total_only_audio:
            limit = max_mb * 1024 * 1024
            if total > limit:
                target = int(limit * 0.8)
                files.sort(key=lambda item: item[0])
                for _, size, path in files:
                    if path in removed_paths:
                        continue
                    if total <= target:
                        break
                    try:
                        path.unlink()
                        total -= size
                        removed += 1
                        removed_paths.add(path)
                    except OSError:
                        continue

        if removed:
            # 清理删除后残留的空目录
            try:
                dirs = sorted(
                    (p for p in self.cache_dir.rglob("*") if p.is_dir()),
                    key=lambda p: len(p.parts),
                    reverse=True,
                )
                for d in dirs:
                    if d == self.cache_dir:
                        continue
                    try:
                        d.rmdir()
                    except OSError:
                        pass
            except OSError:
                pass
            logger.info(
                f"[OurNotes] 资源缓存清理完成，删除 {removed} 个文件，"
                f"当前约 {total / 1024 / 1024:.1f} MB。"
            )
        return removed

    def cleanup_output(self, output_dir: Path, max_age_seconds: int = 3600) -> None:
        if not output_dir.exists():
            return
        now = time.time()
        try:
            for path in output_dir.iterdir():
                if path.is_file() and now - path.stat().st_mtime > max_age_seconds:
                    try:
                        path.unlink()
                    except OSError:
                        pass
        except OSError:
            pass
