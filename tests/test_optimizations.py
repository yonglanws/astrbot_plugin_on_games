"""回归测试：验证 astrbot_plugin_on_games v1.1.0 全部优化项。"""

from __future__ import annotations

import asyncio
import importlib
import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image

PLUGIN_DIR = Path(__file__).resolve().parent.parent


def test_asset_service_namespacing_and_audio_cleanup(tmp_path: Path):
    from services.asset_service import AssetService, DEFAULT_ASSET_BASE

    svc_default = AssetService(tmp_path, {"asset_language": "zh-Hans", "asset_cache_max_mb": 100}, http=object())
    p_def = svc_default.cache_path("Image/Jacket/j1/j1.webp")
    assert p_def == tmp_path / "assets" / "Image" / "Jacket" / "j1" / "j1.webp"

    svc_ja = AssetService(tmp_path, {"asset_language": "ja", "asset_base_url": DEFAULT_ASSET_BASE}, http=object())
    p_ja = svc_ja.cache_path("Image/Jacket/j1/j1.webp")
    assert p_ja != p_def
    assert "ja_" in str(p_ja)

    # 音频单独限额 + 空目录清理
    svc_cap = AssetService(
        tmp_path,
        {"asset_cache_max_mb": 0, "audio_cache_max_mb": 1},
        http=object(),
    )
    a1 = svc_cap.cache_path("Cri/Sound/s1/s1.m4a")
    a2 = svc_cap.cache_path("Cri/Sound/s2/s2.m4a")
    a1.parent.mkdir(parents=True, exist_ok=True)
    a2.parent.mkdir(parents=True, exist_ok=True)
    a1.write_bytes(b"0" * (700 * 1024))
    a2.write_bytes(b"0" * (700 * 1024))
    now = time.time()
    import os
    os.utime(a1, (now - 1000, now - 1000))
    os.utime(a2, (now - 10, now - 10))
    removed = svc_cap.cleanup_cache()
    assert removed >= 1
    assert not a1.exists()
    assert not a1.parent.exists()  # 空目录已清理


@pytest.mark.asyncio
async def test_asset_service_fetch_image_direct_open(tmp_path: Path):
    from services.asset_service import AssetService

    svc = AssetService(tmp_path, {"asset_language": "zh-Hans"}, http=object())
    key = "Image/Jacket/ok/ok.png"
    p = svc.cache_path(key)
    p.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (64, 64), (10, 20, 30)).save(p, format="PNG")
    img = await svc.fetch_image(key)
    assert img is not None
    assert img.size == (64, 64)
    img.close()


def test_audio_service_random_mode_respects_config(tmp_path: Path):
    from services.audio_service import AudioService

    class _DummyAssets:
        pass

    svc = AudioService(
        _DummyAssets(),
        {"song_2x_score": 3, "song_reverse_score": 4, "random_mode_decay_factor": 1.0},
        tmp_path,
    )
    seen = set()
    for _ in range(200):
        speed, rev, score, _ = svc.get_random_mode()
        seen.add((speed, rev, score))
    assert (1.0, False, 1) in seen
    assert (2.0, False, 3) in seen
    assert (1.0, True, 4) in seen
    assert (2.0, True, 7) in seen


def test_audio_service_ffmpeg_timeout_kills_process(tmp_path: Path):
    from services.audio_service import AudioService

    svc = AudioService(object(), {}, tmp_path)
    svc.ffmpeg = "fake-ffmpeg"
    out_file = tmp_path / "clip_partial.mp3"
    out_file.write_bytes(b"partial")

    class _FakeProc:
        def __init__(self, *a, **kw):
            self.killed = False
            self.returncode = -9

        def communicate(self, timeout=None):
            if not self.killed:
                raise subprocess.TimeoutExpired("fake-ffmpeg", timeout)
            return ("", "killed")

        def kill(self):
            self.killed = True

        def poll(self):
            return self.returncode if self.killed else None

    fake = _FakeProc()
    with patch("services.audio_service.subprocess.Popen", return_value=fake):
        ok = svc._run_ffmpeg_sync(["-i", "in.m4a", str(out_file)], timeout=1)
    assert ok is False
    assert fake.killed is True
    assert not out_file.exists()


@pytest.mark.asyncio
async def test_binding_adapter_force_default_false_and_quick_check_only_in_health(tmp_path: Path):
    from binding_adapter import BindingAdapter
    from services.db_service import DatabaseService

    db_path = tmp_path / "on_games.db"
    db = DatabaseService(str(db_path))
    db.init_db()

    class _Plugin:
        pass

    p = _Plugin()
    p.db = db
    p.db_path = str(db_path)
    adapter = BindingAdapter(p)

    # 绑定 2 个不同官机后，第 3 个在默认 force=False 下必须被拒绝
    r1 = await adapter.bind("qq_official", "A" * 32, "12345678")
    r2 = await adapter.bind("qq_official", "B" * 32, "12345678")
    r3 = await adapter.bind("qq_official", "C" * 32, "12345678")
    assert r1["status"] == "ok"
    assert r2["status"] == "ok"
    assert r3["status"] == "conflict"

    # preflight 不运行 quick_check，health 运行 quick_check
    pf = await adapter.preflight("qq_official", "D" * 32, "12345678")
    assert pf["details"]["would_hit_local_limit"] is True
    hl = await adapter.health()
    assert hl["status"] == "ok"
    assert hl["quick_check"] == "ok"


def test_http_client_cloudflare_403_helper():
    from services.http_client import _is_cloudflare_headers

    assert _is_cloudflare_headers({"Server": "cloudflare"}) is True
    assert _is_cloudflare_headers({"CF-Ray": "abc123"}) is True
    assert _is_cloudflare_headers({"Server": "nginx"}) is False


def test_schema_contains_new_keys_and_no_encoded_at_text():
    schema = json.loads((PLUGIN_DIR / "_conf_schema.json").read_text("utf-8"))
    assert "audio_cache_max_mb" in schema
    assert schema["audio_cache_max_mb"]["default"] == 256
    assert "wrong_answer_feedback" in schema
    assert "{encoded_at_text}" not in schema["connect_link_template"]["hint"]
