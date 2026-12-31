"""共享异步 HTTP 客户端：连接复用、超时、重试与多镜像回退。

这个游戏的两类网络资源特征不同：
- master 数据托管在 GitHub，国内直连 raw.githubusercontent.com 往往很慢，
  因此优先使用 jsDelivr CDN，再回退 GitHub raw / 镜像。
- 卡面、曲绘、音频托管在 Cloudflare（storage-next.bdon.moe）。首次请求需要回源，
  之后 CF 边缘节点会缓存；插件侧再做磁盘缓存，保证同一资源只下载一次。

所有下载都使用同一个 aiohttp 连接池（keep-alive），避免每张图重新建连。
"""

from __future__ import annotations

import asyncio
import random
import sys
from typing import Iterable, Optional

import aiohttp

try:  # AstrBot 环境
    from astrbot.api import logger
except ImportError:  # 独立运行 / 单元测试
    import logging

    logger = logging.getLogger("astrbot_plugin_on_games")

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

# 这些状态码值得重试；404/403 通常代表资源不存在或没有权限，重试没有意义
# （Cloudflare 边缘偶发的 403 例外，最多重试一次，见 get_bytes）。
_RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}


def _is_cloudflare_headers(headers) -> bool:
    """响应头是否来自 Cloudflare 边缘节点（Server 含 cloudflare 或带 CF-Ray）。"""
    normalized = {str(key).lower(): value for key, value in headers.items()}
    server = str(normalized.get("server") or "")
    return "cloudflare" in server.lower() or bool(normalized.get("cf-ray"))


class HttpClient:
    """带重试和镜像回退的轻量 HTTP 客户端。"""

    def __init__(
        self,
        *,
        timeout: int = 60,
        concurrency: int = 4,
        retries: int = 3,
        user_agent: str = DEFAULT_USER_AGENT,
    ):
        self.timeout = max(5, int(timeout))
        self.concurrency = max(1, int(concurrency))
        self.retries = max(1, int(retries))
        self.user_agent = user_agent
        self._session: Optional[aiohttp.ClientSession] = None
        self._session_loop: Optional[asyncio.AbstractEventLoop] = None
        self._session_lock = asyncio.Lock()
        self._session_lock_loop: Optional[asyncio.AbstractEventLoop] = None
        self._semaphore: Optional[asyncio.Semaphore] = None
        self._semaphore_loop: Optional[asyncio.AbstractEventLoop] = None

    async def start(self) -> None:
        await self._get_session()

    async def close(self) -> None:
        async with self._get_session_lock():
            session, self._session = self._session, None
            self._session_loop = None
            await self._close_session(session)

    def _get_session_lock(self) -> asyncio.Lock:
        """取当前事件循环对应的会话锁；循环变化时重建，避免跨 loop 复用报错。"""
        loop = asyncio.get_running_loop()
        if self._session_lock_loop is not loop:
            self._session_lock = asyncio.Lock()
            self._session_lock_loop = loop
        return self._session_lock

    def _get_semaphore(self) -> asyncio.Semaphore:
        """取当前事件循环对应的下载并发信号量；循环变化时重建。"""
        loop = asyncio.get_running_loop()
        if self._semaphore is None or self._semaphore_loop is not loop:
            self._semaphore = asyncio.Semaphore(self.concurrency)
            self._semaphore_loop = loop
        return self._semaphore

    async def _close_session(self, session: Optional[aiohttp.ClientSession]) -> None:
        """尽力关闭会话；旧事件循环已失效时忽略关闭异常。"""
        if session is None or session.closed:
            return
        try:
            await session.close()
        except Exception as exc:  # noqa: BLE001 - 旧循环已关闭时关闭会话可能失败
            logger.debug(f"[OurNotes] 关闭旧 HTTP 会话失败: {exc}")

    async def _get_session(self) -> aiohttp.ClientSession:
        loop = asyncio.get_running_loop()
        if self._session is not None and not self._session.closed:
            if self._session_loop is None or self._session_loop is loop:
                # 兼容外部注入的 _session（未记录创建循环），沿用当前循环。
                self._session_loop = loop
                return self._session
        async with self._get_session_lock():
            loop = asyncio.get_running_loop()
            if self._session is not None and (
                self._session.closed
                or (self._session_loop is not None and self._session_loop is not loop)
            ):
                old_session, self._session = self._session, None
                self._session_loop = None
                await self._close_session(old_session)
            if self._session is None:
                connector_kwargs = {
                    "limit": max(8, self.concurrency * 3),
                    "limit_per_host": max(4, self.concurrency * 2),
                    "ttl_dns_cache": 300,
                    "force_close": False,
                }
                if sys.version_info < (3, 12, 7):
                    connector_kwargs["enable_cleanup_closed"] = True
                connector = aiohttp.TCPConnector(**connector_kwargs)
                self._session = aiohttp.ClientSession(
                    connector=connector,
                    timeout=aiohttp.ClientTimeout(
                        total=self.timeout,
                        connect=min(20, self.timeout),
                        sock_read=self.timeout,
                    ),
                    headers={
                        "User-Agent": self.user_agent,
                        "Accept": "*/*",
                        "Accept-Language": "zh-CN,zh;q=0.9,ja;q=0.8,en;q=0.7",
                    },
                )
            self._session_loop = loop
        return self._session

    async def get_bytes(
        self,
        url: str,
        *,
        retries: Optional[int] = None,
        timeout: Optional[int] = None,
        headers: Optional[dict] = None,
        max_bytes: Optional[int] = None,
        reject_html: bool = False,
    ) -> Optional[bytes]:
        """下载 URL 的完整内容。404 返回 None；其它失败重试后返回 None。"""
        attempts = max(1, int(retries if retries is not None else self.retries))
        total_timeout = max(5, int(timeout if timeout is not None else self.timeout))
        cf_403_retried = False
        last_error: Optional[BaseException] = None
        attempt = 0
        async with self._get_semaphore():
            session = await self._get_session()
            while attempt < attempts:
                attempt += 1
                try:
                    async with session.get(
                        url,
                        headers=headers,
                        timeout=aiohttp.ClientTimeout(
                            total=total_timeout,
                            connect=min(20, total_timeout),
                            sock_read=total_timeout,
                        ),
                    ) as response:
                        if response.status == 404:
                            return None
                        if response.status == 403 and not cf_403_retried and _is_cloudflare_headers(response.headers):
                            cf_403_retried = True
                            attempt -= 1
                            last_error = RuntimeError("HTTP 403 (Cloudflare)")
                            await asyncio.sleep(0.8 + random.uniform(0, 0.4))
                            continue
                        if response.status != 200:
                            if response.status in _RETRYABLE_STATUS and attempt < attempts:
                                last_error = RuntimeError(f"HTTP {response.status}")
                            else:
                                logger.warning(
                                    f"[OurNotes] 下载失败 HTTP {response.status}: {url}"
                                )
                                return None
                        else:
                            if reject_html:
                                content_type = str(
                                    response.headers.get("Content-Type") or ""
                                ).lower()
                                if "text/html" in content_type:
                                    last_error = RuntimeError(
                                        f"Unexpected HTML response ({content_type})"
                                    )
                                    if attempt >= attempts:
                                        logger.warning(
                                            f"[OurNotes] 资源返回 HTML 页面，拒绝缓存: {url}"
                                        )
                                        return None
                                    raise last_error
                            if max_bytes is not None:
                                length = response.headers.get("Content-Length")
                                if length:
                                    try:
                                        parsed_length = int(length)
                                    except (TypeError, ValueError):
                                        parsed_length = 0
                                    if parsed_length > max_bytes:
                                        logger.warning(
                                            f"[OurNotes] 资源超过大小限制 {max_bytes}: {url}"
                                        )
                                        return None
                            chunks: list[bytes] = []
                            size = 0
                            async for chunk in response.content.iter_chunked(64 * 1024):
                                size += len(chunk)
                                if max_bytes is not None and size > max_bytes:
                                    logger.warning(
                                        f"[OurNotes] 资源超过大小限制 {max_bytes}: {url}"
                                    )
                                    return None
                                chunks.append(chunk)
                            data = b"".join(chunks)
                            if reject_html:
                                head = data[:64].lstrip().lower()
                                if head.startswith((b"<!doctype", b"<html")):
                                    last_error = RuntimeError("Unexpected HTML body")
                                    if attempt >= attempts:
                                        logger.warning(
                                            f"[OurNotes] 资源内容为 HTML 页面，拒绝缓存: {url}"
                                        )
                                        return None
                                    raise last_error
                            return data
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - 网络异常种类很多
                    last_error = exc

                if attempt < attempts:
                    delay = min(8.0, 0.6 * (2 ** (attempt - 1))) + random.uniform(0, 0.4)
                    logger.debug(
                        f"[OurNotes] 下载重试 {attempt}/{attempts} ({last_error}): {url}"
                    )
                    await asyncio.sleep(delay)

        if last_error is not None:
            logger.warning(f"[OurNotes] 下载最终失败: {url}: {last_error}")
        return None

    async def get_first(
        self,
        urls: Iterable[str],
        *,
        retries: int = 1,
        timeout: Optional[int] = None,
        max_bytes: Optional[int] = None,
    ) -> Optional[bytes]:
        """按顺序尝试多个镜像，返回第一个成功的内容。"""
        for url in urls:
            data = await self.get_bytes(
                url,
                retries=retries,
                timeout=timeout,
                max_bytes=max_bytes,
            )
            if data:
                return data
        return None

    async def get_json(
        self,
        url: str,
        *,
        retries: Optional[int] = None,
        timeout: Optional[int] = None,
        max_bytes: Optional[int] = None,
    ):
        import json

        data = await self.get_bytes(
            url,
            retries=retries,
            timeout=timeout,
            max_bytes=max_bytes,
        )
        if not data:
            return None
        try:
            return json.loads(data.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[OurNotes] JSON 解析失败: {url}: {exc}")
            return None
