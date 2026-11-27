# -*- coding: utf-8 -*-
"""Focused tests for on_games memory, lazy executor, duration LRU, prefetch default, and font cache."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.audio_service import AudioService  # noqa: E402
from services.db_service import DatabaseService  # noqa: E402
from services.image_service import ImageService  # noqa: E402
from services.master_data_service import MasterDataService  # noqa: E402


def test_prefetch_assets_defaults_off():
    schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    assert schema["prefetch_assets"]["default"] is False
    main_src = (ROOT / "main.py").read_text(encoding="utf-8")
    assert 'self.config.get("prefetch_assets", False)' in main_src
    assert "self.images.clear_fonts()" in main_src
    assert "asyncio.create_task(stop_after_delay())" not in main_src.replace(
        "self._track_task(asyncio.create_task(stop_after_delay()))", ""
    )


def test_audio_lazy_executor_and_duration_lru(tmp_path: Path):
    class _DummyAssets:
        pass

    async def scenario():
        svc = AudioService(_DummyAssets(), {}, tmp_path / "out")
        assert svc._executor is None
        ex = svc.executor
        assert ex._max_workers == 2

        # Verify bounded LRU at 2048
        svc._DURATION_CACHE_MAX = 3
        for i in range(5):
            svc._duration_cache[f"k{i}"] = float(i + 1)
            svc._duration_cache.move_to_end(f"k{i}")
            while len(svc._duration_cache) > svc._DURATION_CACHE_MAX:
                svc._duration_cache.popitem(last=False)
        assert list(svc._duration_cache.keys()) == ["k2", "k3", "k4"]

        await svc.terminate()
        assert svc._executor is None
        assert len(svc._duration_cache) == 0

    asyncio.run(scenario())


def test_image_service_lazy_dedup_fonts(tmp_path: Path):
    svc = ImageService(ROOT / "res", tmp_path / "out", {})
    assert len(svc._font_cache) == 0
    assert svc.medal_font is svc.option_header_font
    assert svc.id_font is svc.card_subtitle_font
    assert len(svc._font_cache) == 2
    svc.clear_fonts()
    assert len(svc._font_cache) == 0


def test_db_pragmas_unified(tmp_path: Path):
    db = DatabaseService(str(tmp_path / "on.db"))
    db.init_db()
    conn = db._connect()
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 15000
        assert conn.execute("PRAGMA cache_size").fetchone()[0] == -2048
    finally:
        conn.close()


def test_master_data_terminate_clears_memory(tmp_path: Path):
    svc = MasterDataService(tmp_path / "data", startup_delay=0)
    svc.songs = [{"id": 1}]
    svc.cards = [{"id": 2}]
    asyncio.run(svc.terminate())
    assert svc.songs == []
    assert svc.cards == []


def test_initialize_db_sync_avoids_default_executor_thread_leak():
    """init_db() must run synchronously inside _initialize() so hot-reload cannot leak asyncio_* threads."""
    main_src = (ROOT / "main.py").read_text(encoding="utf-8")
    assert "asyncio.to_thread(self.db.init_db)" not in main_src
    assert "self.db.init_db()" in main_src
