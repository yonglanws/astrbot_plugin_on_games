"""猜歌音频服务：下载整曲、缓存、随机截取、倍速与倒放。

优先使用 ffmpeg（PATH 中的 ffmpeg，或 imageio-ffmpeg 自带的二进制）；
ffmpeg 不可用时回退 pydub。音频源为 MoeNotes 资源站的 m4a。
"""

from __future__ import annotations

import asyncio
import random
import re
import shutil
import subprocess
import threading
import uuid
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

try:
    from astrbot.api import logger
except ImportError:  # pragma: no cover
    import logging

    logger = logging.getLogger("astrbot_plugin_on_games")

try:
    from pydub import AudioSegment  # type: ignore

    PYDUB_AVAILABLE = True
except Exception:  # noqa: BLE001
    AudioSegment = None  # type: ignore
    PYDUB_AVAILABLE = False

from .asset_service import AssetService


def _find_ffmpeg() -> Optional[str]:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg  # type: ignore

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001
        return None


def _find_ffprobe() -> Optional[str]:
    return shutil.which("ffprobe")


class AudioService:
    _DURATION_CACHE_MAX = 2048

    def __init__(self, asset_service: AssetService, config, output_dir: Path):
        self.assets = asset_service
        self.config = config
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        # 懒创建线程池（max_workers=3），避免空闲时常驻工作线程
        self._executor: Optional[ThreadPoolExecutor] = None
        self.ffmpeg = _find_ffmpeg()
        self.ffprobe = _find_ffprobe()
        self._duration_cache: OrderedDict[tuple[str, int], float] = OrderedDict()
        self._duration_lock = threading.Lock()
        self._active_procs: set[subprocess.Popen] = set()
        self._procs_lock = threading.Lock()
        if PYDUB_AVAILABLE and AudioSegment is not None and self.ffmpeg:
            # 让 pydub 回退路径也能使用 imageio-ffmpeg 自带的二进制。
            try:
                AudioSegment.converter = self.ffmpeg
                if self.ffprobe:
                    AudioSegment.ffprobe = self.ffprobe
            except Exception:
                pass
        if not self.ffmpeg:
            logger.error(
                "[OurNotes] 未找到 ffmpeg。猜歌音频将尝试使用 pydub，"
                "请安装 ffmpeg 或 pip install imageio-ffmpeg。"
            )

    @property
    def executor(self) -> ThreadPoolExecutor:
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=3,
                thread_name_prefix="on-games-audio",
            )
        return self._executor

    @staticmethod
    def _config_float(config, key: str, default: float) -> float:
        if not config:
            return default
        raw = config.get(key, default)
        if raw is None or raw == "":
            return default
        try:
            return float(raw)
        except (TypeError, ValueError):
            return default

    # ---------- 音频时长 ----------

    def _duration_cache_key(self, path: Path) -> tuple[str, int]:
        """缓存键带 mtime_ns：同一路径的文件被替换（重新下载）后自动失效。"""
        try:
            mtime_ns = path.stat().st_mtime_ns
        except OSError:
            mtime_ns = 0
        return (str(path), mtime_ns)

    def _probe_duration_sync(self, path: Path) -> float:
        key = self._duration_cache_key(path)
        with self._duration_lock:
            cached = self._duration_cache.get(key)
            if cached:
                self._duration_cache.move_to_end(key)
                return cached

        duration = 0.0
        if self.ffprobe:
            try:
                result = subprocess.run(
                    [
                        self.ffprobe,
                        "-v",
                        "error",
                        "-show_entries",
                        "format=duration",
                        "-of",
                        "default=noprint_wrappers=1:nokey=1",
                        str(path),
                    ],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                )
                if result.returncode == 0 and result.stdout.strip():
                    duration = float(result.stdout.strip())
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[OurNotes] ffprobe 失败: {exc}")

        if duration <= 0 and self.ffmpeg:
            try:
                result = subprocess.run(
                    [self.ffmpeg, "-hide_banner", "-i", str(path)],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                )
                match = re.search(
                    r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)",
                    result.stderr or "",
                )
                if match:
                    hours, minutes, seconds = match.groups()
                    duration = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[OurNotes] ffmpeg 探测时长失败: {exc}")

        # 仅在系统无 ffmpeg/ffprobe 时才回退 pydub 探测，避免损坏文件触发整曲 PCM 内存解码。
        if (
            duration <= 0
            and not self.ffmpeg
            and not self.ffprobe
            and PYDUB_AVAILABLE
            and AudioSegment is not None
        ):
            try:
                duration = float(len(AudioSegment.from_file(str(path))) / 1000.0)
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[OurNotes] pydub 探测时长失败: {exc}")

        if duration > 0:
            with self._duration_lock:
                self._duration_cache[key] = duration
                self._duration_cache.move_to_end(key)
                while len(self._duration_cache) > self._DURATION_CACHE_MAX:
                    self._duration_cache.popitem(last=False)
        return duration

    # ---------- 截取 ----------

    @staticmethod
    def _remove_partial_output(path: Optional[Path]) -> None:
        if path is None:
            return
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    def _run_ffmpeg_sync(self, args: list[str], timeout: int = 40) -> bool:
        if not self.ffmpeg:
            return False
        # ffmpeg 约定最后一个参数为输出文件，用于超时/失败时清理半成品。
        output_path = Path(args[-1]) if args and not args[-1].startswith("-") else None
        proc: Optional[subprocess.Popen] = None
        try:
            proc = subprocess.Popen(
                [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-y", *args],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            with self._procs_lock:
                self._active_procs.add(proc)
            try:
                _, stderr = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.communicate(timeout=5)
                except Exception:  # noqa: BLE001
                    pass
                logger.warning(f"[OurNotes] ffmpeg 超时（{timeout}s），已终止进程")
                self._remove_partial_output(output_path)
                return False
            if proc.returncode != 0:
                logger.warning(
                    f"[OurNotes] ffmpeg 返回 {proc.returncode}: "
                    f"{(stderr or '').strip()[:500]}"
                )
                self._remove_partial_output(output_path)
                return False
            return True
        except Exception as exc:  # noqa: BLE001
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
            logger.warning(f"[OurNotes] ffmpeg 执行失败: {exc}")
            self._remove_partial_output(output_path)
            return False
        finally:
            if proc is not None:
                with self._procs_lock:
                    self._active_procs.discard(proc)
                if proc.poll() is None:
                    try:
                        proc.kill()
                    except Exception:  # noqa: BLE001
                        pass
                wait_fn = getattr(proc, "wait", None)
                if callable(wait_fn):
                    try:
                        wait_fn(timeout=5)
                    except Exception:  # noqa: BLE001
                        pass
                for pipe in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
                    if pipe is not None:
                        try:
                            pipe.close()
                        except Exception:  # noqa: BLE001
                            pass

    def _pydub_clip_sync(
        self,
        audio_path: Path,
        start_seconds: float,
        source_duration: float,
        speed: float,
        reverse: bool,
        output_path: Path,
    ) -> bool:
        if not PYDUB_AVAILABLE or AudioSegment is None:
            return False
        try:
            audio = AudioSegment.from_file(str(audio_path))
            start_ms = max(0, int(start_seconds * 1000))
            end_ms = min(len(audio), start_ms + int(source_duration * 1000))
            clip = audio[start_ms:end_ms]
            if speed != 1.0:
                orig_rate = clip.frame_rate
                clip = clip._spawn(
                    clip.raw_data,
                    overrides={"frame_rate": int(orig_rate * speed)},
                ).set_frame_rate(orig_rate)
            if reverse:
                clip = clip.reverse()
            clip.export(str(output_path), format="mp3", bitrate="128k")
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[OurNotes] pydub 截取失败: {exc}")
            return False

    async def get_song_clip(
        self,
        song: dict,
        *,
        speed: float = 1.0,
        reverse: bool = False,
    ) -> Optional[str]:
        audio_key = song.get("audio_key")
        if not audio_key:
            return None
        audio_path = await self.assets.fetch_audio_path(audio_key)
        if not audio_path:
            logger.warning(f"[OurNotes] 音频下载失败: {audio_key}")
            return None

        loop = asyncio.get_running_loop()
        total_duration = await loop.run_in_executor(
            self.executor, self._probe_duration_sync, audio_path
        )
        if total_duration <= 0:
            total_duration = 95.0

        clip_duration = max(3.0, self._config_float(self.config, "clip_duration_seconds", 10.0))
        speed = float(speed or 1.0)
        source_duration = clip_duration * max(1.0, speed)
        if source_duration > total_duration:
            source_duration = total_duration
            clip_duration = source_duration / max(1.0, speed)

        ratio_min = self._config_float(self.config, "clip_start_ratio_min", 0.08)
        ratio_max = self._config_float(self.config, "clip_start_ratio_max", 0.72)
        ratio_min = max(0.0, min(ratio_min, 0.95))
        ratio_max = max(ratio_min, min(ratio_max, 0.98))
        start_seconds = total_duration * random.uniform(ratio_min, ratio_max)
        max_start = max(0.0, total_duration - source_duration - 1.0)
        start_seconds = min(start_seconds, max_start)

        output_path = self.output_dir / f"clip_{uuid.uuid4().hex}.mp3"

        filters: list[str] = []
        if speed != 1.0:
            filters.append(f"atempo={speed:.3f}")
        if reverse:
            filters.append("areverse")

        args: list[str] = [
            "-ss",
            f"{start_seconds:.3f}",
            "-t",
            f"{source_duration:.3f}",
            "-i",
            str(audio_path),
            "-vn",
        ]
        if filters:
            args += ["-filter:a", ",".join(filters)]
        args += ["-c:a", "libmp3lame", "-b:a", "128k", str(output_path)]

        ok = await loop.run_in_executor(self.executor, self._run_ffmpeg_sync, args)
        if not ok:
            ok = await loop.run_in_executor(
                self.executor,
                self._pydub_clip_sync,
                audio_path,
                start_seconds,
                source_duration,
                speed,
                reverse,
                output_path,
            )
        if not ok or not output_path.exists() or output_path.stat().st_size == 0:
            logger.error(f"[OurNotes] 生成音频片段失败: {song.get('title')}")
            try:
                output_path.unlink(missing_ok=True)
            except OSError:
                pass
            # 若 ffmpeg 与 pydub 均无法解码，删除可能损坏的本地音频缓存供下次重新拉取。
            duration_key = self._duration_cache_key(audio_path)
            with self._duration_lock:
                self._duration_cache.pop(duration_key, None)
                self._duration_cache.pop(str(audio_path), None)
            invalidator = getattr(self.assets, "invalidate_cache", None)
            if callable(invalidator):
                removed = await asyncio.to_thread(invalidator, audio_key)
                if removed:
                    logger.warning(f"[OurNotes] 已清理可能损坏的音频缓存: {audio_key}")
            return None
        return str(output_path)

    # ---------- 随机模式 ----------

    def get_random_mode(self) -> tuple[float, bool, int, str]:
        """返回 (倍速, 倒放, 分数, 展示文本)。"""
        decay = self._config_float(self.config, "random_mode_decay_factor", 0.75)
        score_2x = int(self._config_float(self.config, "song_2x_score", 1))
        score_reverse = int(self._config_float(self.config, "song_reverse_score", 1))
        options = [
            (1.0, False, 1, "普通"),
            (2.0, False, max(1, score_2x), "2倍速"),
            (1.0, True, max(1, score_reverse), "倒放"),
            (2.0, True, max(1, score_2x + score_reverse), "2倍速+倒放"),
        ]
        weights = [max(0.01, decay ** (score - 1)) for _, _, score, _ in options]
        choice = random.choices(options, weights=weights, k=1)[0]
        speed, reverse, score, display = choice
        return speed, reverse, score, display

    def cleanup_output(self, max_age_seconds: int = 3600) -> None:
        import time

        now = time.time()
        try:
            for path in self.output_dir.iterdir():
                if (
                    path.is_file()
                    and path.name.startswith("clip_")
                    and now - path.stat().st_mtime > max_age_seconds
                ):
                    path.unlink(missing_ok=True)
        except OSError:
            pass

    async def terminate(self) -> None:
        with self._procs_lock:
            procs = list(self._active_procs)
            self._active_procs.clear()
        for proc in procs:
            if proc.poll() is None:
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        if self._executor is not None:
            self._executor.shutdown(wait=False)
            self._executor = None
        with self._duration_lock:
            self._duration_cache.clear()
