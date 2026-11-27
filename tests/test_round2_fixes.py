# -*- coding: utf-8 -*-
"""Round 2 targeted tests for astrbot_plugin_on_games: busy_timeout, account_bindings indexes, SQLite pragmas, lock pruning, and async asset offload."""

from __future__ import annotations

import asyncio
import io
import sys
import threading
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import binding_adapter as ba_mod  # noqa: E402
from services.asset_service import AssetService  # noqa: E402
from services.db_service import DatabaseService  # noqa: E402


def test_on_games_binding_adapter_busy_timeout(tmp_path: Path):
    db_path = tmp_path / "on_games_ba.db"
    svc = DatabaseService(str(db_path))
    svc.init_db()

    ro = ba_mod.BindingAdapter._connect_readonly(str(db_path))
    try:
        assert ro.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    finally:
        ro.close()


def test_on_games_db_pragmas_and_account_bindings_indexes(tmp_path: Path):
    db_path = tmp_path / "on_games_r2.db"
    svc = DatabaseService(str(db_path))
    svc.init_db()

    conn = svc._connect()
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 15000
        assert conn.execute("PRAGMA mmap_size").fetchone()[0] == 0
        assert conn.execute("PRAGMA temp_store").fetchone()[0] == 1
        assert conn.execute("PRAGMA cache_size").fetchone()[0] == -2048
        assert conn.execute("PRAGMA journal_size_limit").fetchone()[0] == 67108864

        indexes = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert "idx_bindings_qq" in indexes
        assert "idx_bindings_qq_user" in indexes

        conn.executemany(
            "INSERT OR IGNORE INTO account_bindings(official_platform, official_user_id, qq_user_id, bound_at) "
            "VALUES ('qq_official', ?, ?, '2026-01-01')",
            [(f"OID_{i:04d}", str(100000 + (i % 200))) for i in range(500)],
        )
        conn.commit()
        conn.execute("ANALYZE")

        for sql, params in (
            (
                "SELECT COUNT(*) FROM account_bindings WHERE official_platform = 'qq_official' AND qq_user_id = ?",
                ("100050",),
            ),
            (
                "SELECT COUNT(*) FROM account_bindings WHERE qq_user_id = ?",
                ("100050",),
            ),
        ):
            plan = " | ".join(
                str(r[-1]) for r in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
            )
            assert "USING COVERING INDEX" in plan.upper() or "USING INDEX" in plan.upper(), plan
    finally:
        conn.close()


def test_on_games_asset_service_lock_pruning_and_offload(tmp_path: Path):
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), "purple").save(buf, format="PNG")
    png_bytes = buf.getvalue()

    class FakeHttp:
        def __init__(self):
            self.calls = 0

        async def get_bytes(self, url, **_kwargs):
            self.calls += 1
            await asyncio.sleep(0.02)
            return png_bytes

        async def start(self):
            pass

        async def close(self):
            pass

    async def scenario():
        loop_tid = threading.get_ident()
        decode_tids: list[int] = []
        http = FakeHttp()
        svc = AssetService(tmp_path, {}, http=http)

        orig_decode = svc._decode_image_sync

        def _spy_decode(data: bytes):
            decode_tids.append(threading.get_ident())
            return orig_decode(data)

        svc._decode_image_sync = _spy_decode  # type: ignore[method-assign]

        # Concurrent fetch on same key coalesces via singleflight & prunes lock dict after release
        imgs = await asyncio.gather(
            svc.fetch_image("Image/Jacket/test/a.png"),
            svc.fetch_image("Image/Jacket/test/a.png"),
            svc.fetch_image("Image/Jacket/test/b.png"),
        )
        for im in imgs:
            assert im is not None
            im.close()

        assert http.calls == 2
        assert svc._locks == {}
        assert svc._lock_refs == {}
        assert decode_tids and all(tid != loop_tid for tid in decode_tids)
        await svc.close()

    asyncio.run(scenario())
