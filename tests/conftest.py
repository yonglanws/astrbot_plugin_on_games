"""Offline test fixture for astrbot_plugin_on_games.

By default (unless ``ON_GAMES_LIVE_TESTS=1`` is set), intercepts outbound
requests to GitHub/jsDelivr/assets.bdon.moe inside ``HttpClient.get_bytes`` and
serves deterministic synthetic masterdata, WebP/PNG images, and valid >100 KB
audio so the entire 31-test suite runs 100% offline in a few seconds without
external network dependencies or 120s timeouts.
"""

from __future__ import annotations

import functools
import io
import json
import math
import os
import struct
import subprocess
import sys
import tempfile
import wave
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import aiohttp
import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_OFFLINE_HOSTS = frozenset(
    {
        "cdn.jsdelivr.net",
        "raw.githubusercontent.com",
        "raw.gitmirror.com",
        "assets.bdon.moe",
        "storage-next.bdon.moe",
    }
)


@functools.lru_cache(maxsize=1)
def _build_masterdata_blobs() -> dict[str, bytes]:
    alias_path = ROOT / "res" / "character_aliases.json"
    alias_raw = json.loads(alias_path.read_text(encoding="utf-8"))
    char_aliases: dict[str, list[str]] = alias_raw.get("characters", {})

    texts: list[dict[str, Any]] = []
    next_tid = 1000

    def add_text(sc: str, tc: str = "", ja: str = "", en: str = "") -> int:
        nonlocal next_tid
        tid = next_tid
        next_tid += 1
        texts.append(
            {
                "_id": tid,
                "_simplifiedChinese": sc,
                "_traditionalChinese": tc or sc,
                "_japanese": ja or sc,
                "_english": en or sc,
            }
        )
        return tid

    # Bands
    band_defs = [
        (1, "MyGO!!!!!", "#3388BB"),
        (2, "Ave Mujica", "#881144"),
        (3, "Mugendai Mewtype", "#FF6699"),
        (4, "OurNotes Stars", "#44AA88"),
    ]
    bands_data = [
        {
            "_id": bid,
            "_nameTextID": add_text(bname, bname, bname, bname),
            "_mainColorCode": color,
        }
        for bid, bname, color in band_defs
    ]

    # Characters (every ID in res/character_aliases.json -> 26 characters >= 20)
    special_en: dict[int, tuple[str, str]] = {
        1: ("Tomori Takamatsu", "Tomori"),
        2: ("Anon Chihaya", "Anon"),
        3: ("Rana Kaname", "Rana"),
        4: ("Soyo Nagasaki", "Soyo"),
        5: ("Taki Shiina", "Taki"),
        6: ("Doloris / Uika Misumi", "Doloris"),
        7: ("Mortis / Mutsumi Wakaba", "Mortis"),
        8: ("Timoris / Umiri Yahata", "Timoris"),
        9: ("Amoris / Nyamu Yutenji", "Amoris"),
        10: ("Oblivionis / Sakiko Togawa", "Oblivionis"),
        1001: ("Kanata Sawami", "Kanata"),
    }
    chars_data: list[dict[str, Any]] = []
    char_ids_sorted = sorted(int(k) for k in char_aliases)
    for idx, cid in enumerate(char_ids_sorted):
        names = char_aliases[str(cid)]
        full_name = names[0]
        short_name = names[1] if len(names) > 1 else full_name
        en_full, en_short = special_en.get(
            cid,
            (
                f"Member{cid} Family{cid}",
                f"Member{cid}",
            ),
        )
        chars_data.append(
            {
                "_id": cid,
                "_nameTextID": add_text(full_name, full_name, full_name, en_full),
                "_shortNameTextID": add_text(
                    short_name, short_name, short_name, en_short
                ),
                "_enDisplayNameTextId": add_text("", "", en_full, en_full),
                "_enDisplayShortNameTextId": add_text("", "", en_short, en_short),
                "_bandID": (idx % len(band_defs)) + 1,
                "_mainColorCode": "#7799CC",
            }
        )

    # Songs + sounds + cue sheets (85 songs >= 80)
    special_songs: dict[int, tuple[str, str, str, str, str, str]] = {
        100001: (
            "迷星叫",
            "迷星叫",
            "迷星叫",
            "Mayoiuta",
            "jkt_001_100001",
            "M_Mayoiuta",
        ),
        100002: (
            "碧天伴走",
            "碧天伴走",
            "碧天伴走",
            "Hekitenbansou",
            "jkt_001_100002",
            "M_Hekitenbansou",
        ),
        100019: (
            "查尔斯",
            "查爾斯",
            "シャルル",
            "Charles",
            "jkt_001_100019",
            "M_Charles",
        ),
        100041: (
            "残酷天使的行动纲领",
            "殘酷天使的行動綱領",
            "残酷な天使のテーゼ",
            "A Cruel Angel's Thesis",
            "jkt_001_100041",
            "M_CruelAngel",
        ),
    }
    songs_data: list[dict[str, Any]] = []
    sounds_data: list[dict[str, Any]] = []
    sheets_data: list[dict[str, Any]] = []
    for i in range(85):
        mid = 100001 + i
        if mid in special_songs:
            sc, tc, ja, en, jkt, cue = special_songs[mid]
        else:
            sc = f"星光旋律{i + 1}"
            tc = f"星光旋律{i + 1}"
            ja = f"スターライトメロディ{i + 1}"
            en = f"Starlight Melody {i + 1}"
            jkt = f"jkt_001_{mid}"
            cue = f"M_Track_{mid}"
        sheet_id = 5000 + i
        sound_id = 6000 + i
        sheets_data.append({"_id": sheet_id, "_cueSheetName": cue})
        sounds_data.append(
            {"_id": sound_id, "_soundCueSheetID": sheet_id, "_cueName": cue}
        )
        songs_data.append(
            {
                "_id": mid,
                "_titleTextID": add_text(sc, tc, ja, en),
                "_phoneticTextID": add_text(sc, tc, ja, en),
                "_jacketAssetName": jkt,
                "_musicSoundID": sound_id,
                "_bandIDs": [(i % len(band_defs)) + 1],
                "_startAt": "2025-01-01T00:00:00Z",
                "_musicType": 1,
            }
        )

    # Member cards (10 R cards excluded + 60 SR/SSR/EX/BD cards)
    rarities_high = (3, 4, 10, 20)
    member_cards: list[dict[str, Any]] = []
    for i in range(10):
        member_cards.append(
            {
                "_id": 9000 + i,
                "_assetID": 9000 + i,
                "_characterID": char_ids_sorted[i % len(char_ids_sorted)],
                "_rarity": 2,
                "_cardType": 1,
                "_subtitleTextID": add_text(f"普通卡{i + 1}"),
                "_startAt": "2025-01-01T00:00:00Z",
            }
        )
    for i in range(60):
        cid = char_ids_sorted[i % len(char_ids_sorted)]
        member_cards.append(
            {
                "_id": 1001 + i,
                "_assetID": 1001 + i,
                "_characterID": cid,
                "_rarity": rarities_high[i % len(rarities_high)],
                "_cardType": (i % 4) + 1,
                "_subtitleTextID": add_text(f"星耀卡面{i + 1}"),
                "_startAt": "2025-01-01T00:00:00Z",
            }
        )

    # Support cards (40 SR/SSR/EX/BD cards, including multi-character cards)
    support_cards: list[dict[str, Any]] = []
    for i in range(40):
        c1 = char_ids_sorted[i % len(char_ids_sorted)]
        c2 = char_ids_sorted[(i + 1) % len(char_ids_sorted)]
        cids = [c1, c2] if i % 2 == 0 else [c1]
        support_cards.append(
            {
                "_id": 2001 + i,
                "_assetID": 2001 + i,
                "_characterIDs": cids,
                "_rarity": rarities_high[i % len(rarities_high)],
                "_cardType": (i % 4) + 1,
                "_nameTextID": add_text(f"支援瞬间{i + 1}"),
                "_descriptionTextID": add_text(f"支援回忆{i + 1}"),
                "_startAt": "2025-01-01T00:00:00Z",
            }
        )

    def _dump(obj: Any) -> bytes:
        return json.dumps(obj, ensure_ascii=False).encode("utf-8")

    return {
        "current_version.json": _dump({"version": "2026.11.28-offline-fixture"}),
        "MasterText.json": _dump({"_allData": texts}),
        "MasterBand.json": _dump({"_allData": bands_data}),
        "MasterCharacter.json": _dump({"_allData": chars_data}),
        "MasterLiveMusic.json": _dump({"_allData": songs_data}),
        "MasterSound.json": _dump({"_allData": sounds_data}),
        "MasterSoundCueSheet.json": _dump({"_allData": sheets_data}),
        "MasterMemberCard.json": _dump({"_allData": member_cards}),
        "MasterSupportCard.json": _dump({"_allData": support_cards}),
    }


@functools.lru_cache(maxsize=1)
def _build_image_bytes() -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGBA", (320, 320), (88, 132, 210, 255))
    try:
        img.save(buf, format="WEBP")
    finally:
        img.close()
    return buf.getvalue()


@functools.lru_cache(maxsize=1)
def _build_audio_bytes() -> bytes:
    """Return a valid >100 KB audio file (12s 440 Hz tone) generated once per session."""
    from services.audio_service import _find_ffmpeg

    ffmpeg = _find_ffmpeg()
    if ffmpeg:
        with tempfile.TemporaryDirectory() as td:
            out_path = Path(td) / "fixture.mp3"
            proc = subprocess.run(
                [
                    ffmpeg,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:duration=12",
                    "-c:a",
                    "libmp3lame",
                    "-b:a",
                    "128k",
                    str(out_path),
                ],
                capture_output=True,
                check=False,
            )
            if proc.returncode == 0 and out_path.exists() and out_path.stat().st_size > 100_000:
                return out_path.read_bytes()

    # Pure-Python 12s 8 kHz 16-bit mono PCM WAV (~192 KB) fallback when ffmpeg is absent.
    sample_rate = 8000
    duration = 12
    total_samples = sample_rate * duration
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray(total_samples * 2)
        two_pi_f = 2.0 * math.pi * 440.0 / sample_rate
        for n in range(total_samples):
            val = int(16000 * math.sin(two_pi_f * n))
            struct.pack_into("<h", frames, n * 2, val)
        wf.writeframes(frames)
    return buf.getvalue()


@pytest.fixture(autouse=True)
def _offline_on_games_http(monkeypatch: pytest.MonkeyPatch) -> None:
    """Serve masterdata & assets offline unless ON_GAMES_LIVE_TESTS=1."""
    if os.environ.get("ON_GAMES_LIVE_TESTS") == "1":
        return

    from services.http_client import HttpClient
    from services.master_data_service import MasterDataService

    orig_init = MasterDataService.__init__

    def _fast_init(self: MasterDataService, *args: Any, **kwargs: Any) -> None:
        if kwargs.get("startup_delay") is None and len(args) < 6:
            kwargs["startup_delay"] = 0.0
        orig_init(self, *args, **kwargs)

    monkeypatch.setattr(MasterDataService, "__init__", _fast_init)

    orig_get_bytes = HttpClient.get_bytes

    async def _mock_get_bytes(
        self: HttpClient,
        url: str,
        *,
        retries: int | None = None,
        timeout: int | None = None,
        headers: dict | None = None,
        max_bytes: int | None = None,
        reject_html: bool = False,
    ) -> bytes | None:
        # Preserve unit tests that inject a fake _session to test HttpClient itself.
        if self._session is not None and not isinstance(
            self._session, aiohttp.ClientSession
        ):
            return await orig_get_bytes(
                self,
                url,
                retries=retries,
                timeout=timeout,
                headers=headers,
                max_bytes=max_bytes,
                reject_html=reject_html,
            )

        parsed = urlparse(str(url or ""))
        host = (parsed.hostname or "").lower()
        if host not in _OFFLINE_HOSTS:
            return await orig_get_bytes(
                self,
                url,
                retries=retries,
                timeout=timeout,
                headers=headers,
                max_bytes=max_bytes,
                reject_html=reject_html,
            )

        path = parsed.path or ""
        filename = path.rsplit("/", 1)[-1]
        blobs = _build_masterdata_blobs()
        if filename in blobs:
            return blobs[filename]

        lower = path.lower()
        if lower.endswith((".m4a", ".mp3", ".wav", ".ogg")):
            return _build_audio_bytes()
        if lower.endswith((".webp", ".png", ".jpg", ".jpeg")):
            return _build_image_bytes()
        return None

    monkeypatch.setattr(HttpClient, "get_bytes", _mock_get_bytes)
