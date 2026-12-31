# -*- coding: utf-8 -*-
"""Phase 2 regression tests for astrbot_plugin_on_games (v1.0.7).

Covers:
- Pilmoji SSL/network fallback + 120s circuit-breaker + plain text skip
- GameSessionFilter namespacing, activated_handlers command bypass, numeric-only & qq_official @bot filtering
- Waiter concurrency / round_closed / winner-vs-quit / winner-vs-failed / blacklist-before-quit / reward task cancel
- Overall prepare timeout + no cooldown on prepare failure + missing options image guard
- shared_masterdata_dir version verification, _rebuild_from_local_raw fallback, atomic tmp cleanup, no version logs
- SQLite WAL only in init_db, missing indexes, reset_daily_limit today-only, rank parity, custom_name clear
- show_user_score shared daily remaining & per_user_replace 统计账号 display, openid casefold, super_user canonical QQ
- Config 0 falsy traps (asset_cache_max_mb=0, clip_start_ratio_min=0.0), HTML rejection, corrupt audio cache invalidation
- Thread-safe OrderedDict LRU caches (_duration_cache, _font_cache)
"""

from __future__ import annotations

import asyncio
import json
import ssl
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests import test_game_flow as flow_mod  # noqa: E402

import main as plugin_main  # noqa: E402
from services.asset_service import AssetService  # noqa: E402
from services.audio_service import AudioService  # noqa: E402
from services.image_service import ImageService  # noqa: E402
from services.master_data_service import (  # noqa: E402
    DERIVED_RULE,
    MASTER_FILES,
    REGION,
    MasterDataService,
)


class _RichEvent(flow_mod.FakeEvent):
    """FakeEvent with extra storage (mzkbot_openid, activated_handlers)."""

    def __init__(self, *args, extras: dict | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self._extras = dict(extras or {})

    def get_extra(self, key: str, default=None):
        return self._extras.get(key, default)


def _make_minimal_plugin(tmp_path: Path, monkeypatch, **config_overrides):
    monkeypatch.setattr(
        plugin_main.StarTools, "get_data_dir", lambda name: tmp_path / name
    )
    cfg = flow_mod._config(**config_overrides)
    plugin = plugin_main.OnGamesPlugin(object(), cfg)
    plugin.db.init_db()
    # Populate offline deterministic masterdata so tests never touch the network.
    plugin.master_data.songs = [
        {
            "id": 100000 + i,
            "title": f"测试歌曲{i}" if i > 0 else "迷星叫",
            "title_ja": f"TestSongJa{i}" if i > 0 else "迷星叫",
            "title_traditional": "",
            "title_english": f"Alpha Beta{i}" if i == 2 else "",
            "phonetic": "",
            "band_id": 1,
            "band_name": "MyGO!!!!!",
            "jacket_asset": f"jkt_{i}",
            "jacket_key": f"Image/Jacket/jkt_{i}/jkt_{i}.webp",
            "audio_key": f"Cri/Sound/S_{i}/S_{i}.m4a",
        }
        for i in range(15)
    ]
    plugin.master_data.songs[3]["title"] = "Silhouette Dance"
    plugin.master_data.songs[3]["title_english"] = ""
    plugin.master_data.songs[4]["title"] = "影"  # 1-char CJK title -> 1-letter pinyin initial
    plugin.master_data.characters = [
        {
            "id": 1,
            "name": "高松灯",
            "short_name": "灯",
            "en_name": "Tomori Takamatsu",
            "en_name_parts": ["Tomori", "Takamatsu"],
            "en_short_name": "Tomori",
            "name_traditional": "",
            "short_name_traditional": "",
            "name_japanese": "高松燈",
            "name_english": "Tomori",
        },
        {
            "id": 2,
            "name": "千早爱音",
            "short_name": "爱音",
            "en_name": "Anon Chihaya",
            "en_name_parts": ["Anon", "Chihaya"],
            "en_short_name": "Anon",
            "name_traditional": "",
            "short_name_traditional": "",
            "name_japanese": "千早愛音",
            "name_english": "Anon",
        },
    ]
    plugin.master_data.cards = [
        {
            "id": 1,
            "kind": "member",
            "asset_id": 1,
            "character_ids": [1],
            "character_names": ["高松灯"],
            "display_name": "高松灯",
            "rarity": 4,
            "rarity_label": "SSR",
            "title": "星之声",
            "image_key": "MemberCard/1/member_full/member_full.webp",
            "full_key": "MemberCard/1/member_full/member_full.webp",
        }
    ]
    plugin._rebuild_indexes()
    return plugin


# ---------------------------------------------------------------- Pilmoji SSL fallback


def test_pilmoji_ssl_fallback_and_circuit_breaker(tmp_path: Path, monkeypatch):
    """Pilmoji SSLEOFError must not crash ranking rendering and must trip 120s breaker."""
    calls = {"text": 0}

    class _FailingPilmoji:
        def __init__(self, img):
            self.img = img

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def text(self, *args, **kwargs):
            calls["text"] += 1
            raise ssl.SSLEOFError("EOF occurred in violation of protocol")

    import services.image_service as img_mod

    monkeypatch.setattr(img_mod, "Pilmoji", _FailingPilmoji)
    svc = ImageService(ROOT / "res", tmp_path, {})

    rows = [
        ("10001", "玩家🎉A", None, 30, 10, 8, 0),
        ("10002", "玩家B", "自定义B", 20, 9, 6, 1),
        ("10003", "玩家🔥C", None, 10, 5, 3, 0),
    ]
    out1 = svc.create_ranking_image(rows, "OurNotes 猜歌排行榜", tmp_path)
    assert out1 and Path(out1).exists()
    # Must fail ONCE on the first emoji (🥇) and trip breaker for all remaining emojis.
    assert calls["text"] == 1

    # Second ranking render within cooldown must skip Pilmoji completely.
    out2 = svc.create_ranking_image(rows, "OurNotes 猜歌排行榜", tmp_path)
    assert out2 and Path(out2).exists()
    assert calls["text"] == 1


def test_pilmoji_skipped_for_plain_text(tmp_path: Path, monkeypatch):
    """Plain ASCII/CJK rows beyond top-3 medals (or when no emoji) must not call Pilmoji."""
    calls = {"init": 0}

    class _SpyPilmoji:
        def __init__(self, img):
            calls["init"] += 1

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def text(self, *args, **kwargs):
            return None

    import services.image_service as img_mod

    monkeypatch.setattr(img_mod, "Pilmoji", _SpyPilmoji)
    svc = ImageService(ROOT / "res", tmp_path, {})
    assert not svc._contains_emoji("OurNotes 猜歌排行榜 12345")
    assert svc._contains_emoji("🥇")
    assert svc._contains_emoji("玩家🎉")
    # Empty rows -> only title/headers/footer (no emoji) -> Pilmoji never instantiated.
    out = svc.create_ranking_image([], "OurNotes 猜歌排行榜", tmp_path)
    assert out and Path(out).exists()
    assert calls["init"] == 0


# ---------------------------------------------------------------- GameSessionFilter


def test_session_filter_namespacing_and_command_bypass():
    class CommandFilter:
        pass

    class CommandGroupFilter:
        pass

    class RegexFilter:
        pass

    origin = _RichEvent("on猜歌", group="100")
    flt = plugin_main.GameSessionFilter(
        target_session="aiocqhttp:GroupMessage:100",
        origin_event=origin,
        numeric_max=12,
    )
    reg_key = flt.filter(origin)
    assert reg_key == "on_games:aiocqhttp:GroupMessage:100"

    # Numeric answers (including /, ／, !, ！ prefixes) and quit words are captured.
    for msg in ("1", "/12", "／3", "!5", "！10", "退出本局", "/仅退出本局", "／退出本局"):
        ev = _RichEvent(msg, group="100")
        assert flt.filter(ev) == reg_key, msg

    # Out-of-range numbers, non-ASCII Unicode digits (e.g. "²"), and ordinary chat bypass waiter without crashing.
    for msg in ("0", "13", "²", "/²", "哈哈哈哈", "这是什么歌", "退出", "退出自动模式"):
        ev = _RichEvent(msg, group="100")
        assert flt.filter(ev) != reg_key, msg

    # Unrelated CommandFilter / CommandGroupFilter bypasses waiter.
    cmd_handler = SimpleNamespace(event_filters=[CommandFilter()])
    ev_cmd = _RichEvent(
        "/绑定QQ 123456", group="100", extras={"activated_handlers": [cmd_handler]}
    )
    assert flt.filter(ev_cmd) != reg_key

    grp_handler = SimpleNamespace(event_filters=[CommandGroupFilter()])
    ev_grp = _RichEvent(
        "/帮助", group="100", extras={"activated_handlers": [grp_handler]}
    )
    assert flt.filter(ev_grp) != reg_key

    # RegexFilter with / non-numeric (including non-ASCII "²") bypasses, but bare /1../12 stays captured.
    regex_handler = SimpleNamespace(event_filters=[RegexFilter()])
    for msg in ("/查卡 123", "/²"):
        ev_regex = _RichEvent(
            msg, group="100", extras={"activated_handlers": [regex_handler]}
        )
        assert flt.filter(ev_regex) != reg_key, msg
    ev_regex_num = _RichEvent(
        "/7", group="100", extras={"activated_handlers": [regex_handler]}
    )
    assert flt.filter(ev_regex_num) == reg_key

    # Other group gets a non-matching skip key and never triggers matcher or another group's waiter.
    matcher_called = {"count": 0}

    def _spy_matcher(text: str) -> bool:
        matcher_called["count"] += 1
        return text == "高松灯"

    origin_card = _RichEvent("on猜卡面", group="200", platform="qq_official")
    card_flt = plugin_main.GameSessionFilter(
        target_session="qq_official:GroupMessage:200",
        origin_event=origin_card,
        is_official=True,
        is_at_bot_fn=lambda e: bool(e.message_obj.message),
        answer_matcher=_spy_matcher,
    )
    card_key = card_flt.filter(origin_card)
    assert card_key == "on_games:qq_official:GroupMessage:200"

    # Different group: returns skip key and short-circuits before calling matcher.
    other_group = _RichEvent("高松灯", group="999", platform="qq_official")
    other_key = card_flt.filter(other_group)
    assert other_key.startswith("on_games:skip:")
    assert other_key != "on_games:qq_official:GroupMessage:999"
    assert matcher_called["count"] == 0

    # Two concurrent active groups simulating AstrBot's global FILTERS -> USER_SESSIONS loop:
    # Group A's filter MUST NOT match Group B's active waiter on Group B's unrelated command/chat.
    origin_a = _RichEvent("on猜歌", group="A")
    origin_b = _RichEvent("on猜歌", group="B")
    flt_a = plugin_main.GameSessionFilter(
        target_session="aiocqhttp:GroupMessage:A",
        origin_event=origin_a,
        numeric_max=12,
    )
    flt_b = plugin_main.GameSessionFilter(
        target_session="aiocqhttp:GroupMessage:B",
        origin_event=origin_b,
        numeric_max=12,
    )
    user_sessions = {flt_a.filter(origin_a): "waiter_A", flt_b.filter(origin_b): "waiter_B"}
    global_filters = [flt_a, flt_b]

    def _dispatch(ev):
        for sf in global_filters:
            sid = sf.filter(ev)
            if sid in user_sessions:
                return user_sessions[sid]
        return None

    # Casual chat & /绑定QQ in Group B must NOT be captured by flt_a OR flt_b!
    assert _dispatch(_RichEvent("随便聊天", group="B")) is None
    assert (
        _dispatch(
            _RichEvent(
                "/绑定QQ 123456",
                group="B",
                extras={"activated_handlers": [cmd_handler]},
            )
        )
        is None
    )
    # Valid numeric answers route strictly to their own group's waiter.
    assert _dispatch(_RichEvent("5", group="B")) == "waiter_B"
    assert _dispatch(_RichEvent("3", group="A")) == "waiter_A"

    # Official group without @bot bypasses waiter.
    no_at = _RichEvent("高松灯", group="200", platform="qq_official")
    assert card_flt.filter(no_at) != card_key

    # Official group with @bot + known character captured; non-character chat skipped.
    with_at_ok = _RichEvent("/高松灯", group="200", platform="qq_official")
    with_at_ok.message_obj.message = [plugin_main.Comp.At(qq="999999")]
    assert card_flt.filter(with_at_ok) == card_key

    with_at_chat = _RichEvent("随便聊聊", group="200", platform="qq_official")
    with_at_chat.message_obj.message = [plugin_main.Comp.At(qq="999999")]
    assert card_flt.filter(with_at_chat) != card_key


# ---------------------------------------------------------------- Waiter races / stats / quit / blacklist


@pytest.mark.asyncio
async def test_card_waiter_wrong_then_right_not_double_counted_and_quit_rules(
    tmp_path: Path, monkeypatch
):
    """
    1. Wrong guess then right guess by same player = 1 attempt / 1 correct (not 2 attempts).
    2. Blacklisted user (matched via casefold mzkbot_openid) cannot end round with 退出本局.
    3. 退出本局 during reward window does not hide winner or override winner message.
    """
    plugin = _make_minimal_plugin(
        tmp_path,
        monkeypatch,
        reward_valid_time=2,
        blacklist=["open_bad_user"],
    )
    try:
        # Mock image loading & reveal to avoid network calls.
        async def _fake_load_card():
            return plugin.cards[0], Image.new("RGB", (200, 200), (100, 100, 100))

        async def _noop_reveal(event, round_data):
            return None

        monkeypatch.setattr(plugin, "_load_random_card", _fake_load_card)
        monkeypatch.setattr(plugin, "_send_reveal_image", _noop_reveal)

        blacklisted_quit = _RichEvent(
            "退出本局",
            user_id="999999",
            name="拉黑者",
            group="555",
            platform="qq_official",
            extras={"mzkbot_openid": "OPEN_BAD_USER"},
        )
        wrong_guess = _RichEvent("爱音", user_id="20001", name="小明", group="555")
        right_guess = _RichEvent("高松灯", user_id="20001", name="小明", group="555")
        post_win_quit = _RichEvent("退出本局", user_id="30001", name="路人", group="555")

        answers = [blacklisted_quit, wrong_guess, right_guess, post_win_quit]
        initiator = _RichEvent("on猜卡面", user_id="10001", name="发起者", group="555")
        outputs = [item async for item in plugin._guess_card_impl(initiator)]
        sid = "aiocqhttp:GroupMessage:555"
        assert sid in plugin._rounds
        for ans in answers:
            if sid not in plugin._rounds:
                break
            await plugin._handle_round_input(ans)
        settled = await plugin._finalize_round(sid, event=right_guess, reason="bonus")
        if settled:
            outputs.append(("plain", settled))

        # Winner announcement must win over post-win quit.
        assert any(
            isinstance(x, tuple) and x[0] == "plain" and "小明答对了" in x[1]
            for x in outputs
        ), outputs

        stats = plugin.db.get_user_game_stats("20001", "aiocqhttp", "card")
        # 1 attempt, 1 correct (NOT 2 attempts!)
        assert stats is not None
        assert stats[1] == 1 and stats[2] == 1 and stats[0] >= 1, stats
        # Ensure reward_stop_task was cancelled and removed from _background_tasks.
        await asyncio.sleep(0)
        assert not any(
            not t.done()
            and t is not plugin._init_task
            and t is not plugin._cleanup_task
            and t is not plugin._watchdog_task
            for t in plugin._background_tasks
        )
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_song_waiter_commits_db_before_stop_and_ignores_post_stop_answers(
    tmp_path: Path, monkeypatch
):
    """When reward_valid_time==0, song_waiter commits DB before stop() and drops late answers."""
    plugin = _make_minimal_plugin(tmp_path, monkeypatch, reward_valid_time=0)
    try:
        clip_file = tmp_path / "dummy.mp3"
        clip_file.write_bytes(b"ID3dummy")
        opt_file = tmp_path / "opts.png"
        Image.new("RGB", (20, 20)).save(opt_file)

        async def _fake_prepare(mode_key: str):
            opts = plugin.songs[:12]
            return (
                opts[0],
                str(clip_file),
                1,
                "guess_song_normal",
                "普通",
                opts,
                1,
                str(opt_file),
            ), None

        async def _noop_reveal(event, round_data):
            return None

        monkeypatch.setattr(plugin, "_prepare_song_round", _fake_prepare)
        monkeypatch.setattr(plugin, "_send_reveal_image", _noop_reveal)

        order: list[str] = []
        orig_update_stats = plugin.db.update_stats

        def _spy_update_stats(*args, **kwargs):
            order.append(f"db:{args[0]}:{args[4]}:{args[5]}")
            return orig_update_stats(*args, **kwargs)

        monkeypatch.setattr(plugin.db, "update_stats", _spy_update_stats)

        initiator = _RichEvent("on猜歌", user_id="10001", name="发起者", group="666")
        outputs = [item async for item in plugin._guess_song_impl(initiator, "normal")]
        sid = "aiocqhttp:GroupMessage:666"
        assert sid in plugin._rounds
        ev_unicode = _RichEvent("²", user_id="20003", name="丙", group="666")
        ev1 = _RichEvent("1", user_id="20001", name="甲", group="666")
        ev2 = _RichEvent("1", user_id="20002", name="乙", group="666")
        await plugin._handle_round_input(ev_unicode)
        await asyncio.gather(
            plugin._handle_round_input(ev1),
            plugin._handle_round_input(ev2),
        )
        # Round already finalized synchronously on win (reward_valid_time=0)
        assert sid not in plugin._rounds
        assert any(
            isinstance(x, tuple) and x[0] == "plain" and "答对了" in x[1]
            for x in ev1.sent + ev2.sent
        ), (ev1.sent, ev2.sent)

        db_entries = [x for x in order if x.startswith("db:")]
        assert len(db_entries) == 1, order
        # Second concurrent player must NOT receive a 0-score correct_attempts row.
        assert plugin.db.get_user_game_stats("20002", "aiocqhttp", "song") is None
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_prepare_timeout_and_missing_options_do_not_trigger_cooldown(
    tmp_path: Path, monkeypatch
):
    plugin = _make_minimal_plugin(tmp_path, monkeypatch, game_cooldown_seconds=30)
    try:
        # 1) Prepare timeout releases active_sessions and does NOT set last_game_end_time.
        monkeypatch.setattr(plugin_main, "CARD_PREPARE_TIMEOUT", 0.05)

        async def _slow_prepare():
            await asyncio.sleep(1.0)
            return None, None

        monkeypatch.setattr(plugin, "_prepare_card_round", _slow_prepare)
        ev = _RichEvent("on猜卡面", user_id="10001", group="777")
        out = [item async for item in plugin._guess_card_impl(ev)]
        assert any("超时" in x[1] for x in out if isinstance(x, tuple)), out
        assert "aiocqhttp:GroupMessage:777" not in plugin.active_sessions
        assert "aiocqhttp:GroupMessage:777" not in plugin.last_game_end_time

        # 2) Song options image failure aborts without consuming daily play or cooldown.
        async def _fake_pick(mode_key: str):
            return plugin.songs[0], str(tmp_path / "x.mp3"), 1, "guess_song_normal", "普通"

        async def _fake_jacket(song, timeout=15):
            return None

        monkeypatch.setattr(plugin, "_pick_song_and_clip", _fake_pick)
        monkeypatch.setattr(plugin, "_load_jacket_image_bounded", _fake_jacket)
        monkeypatch.setattr(plugin.images, "create_options_image", lambda *a, **kw: None)

        ev2 = _RichEvent("on猜歌", user_id="10001", group="777")
        out2 = [item async for item in plugin._guess_song_impl(ev2, "normal")]
        assert any("选项图" in x[1] for x in out2 if isinstance(x, tuple)), out2
        assert plugin.db.get_today_plays("10001", "aiocqhttp", "song") == 0
        assert "aiocqhttp:GroupMessage:777" not in plugin.last_game_end_time
    finally:
        await plugin.terminate()


# ---------------------------------------------------------------- MasterData shared cache version


def _write_minimal_raw_master(target_dir: Path, song_title: str) -> None:
    target_dir.mkdir(parents=True, exist_ok=True)
    files = {
        "MasterText.json": {
            "_allData": [
                {"_id": 1, "_simplifiedChinese": "MyGO!!!!!"},
                {"_id": 2, "_simplifiedChinese": "高松灯"},
                {"_id": 3, "_simplifiedChinese": "灯"},
                {"_id": 4, "_japanese": "Tomori Takamatsu"},
                {"_id": 5, "_japanese": "Tomori"},
                {"_id": 6, "_simplifiedChinese": song_title},
                {"_id": 7, "_simplifiedChinese": "星之声"},
            ]
        },
        "MasterBand.json": {"_allData": [{"_id": 1, "_nameTextID": 1}]},
        "MasterCharacter.json": {
            "_allData": [
                {
                    "_id": 1,
                    "_nameTextID": 2,
                    "_shortNameTextID": 3,
                    "_enDisplayNameTextId": 4,
                    "_enDisplayShortNameTextId": 5,
                    "_bandID": 1,
                }
            ]
        },
        "MasterSound.json": {
            "_allData": [{"_id": 1, "_soundCueSheetID": 1, "_cueName": "M_Test"}]
        },
        "MasterSoundCueSheet.json": {
            "_allData": [{"_id": 1, "_cueSheetName": "M_Test"}]
        },
        "MasterLiveMusic.json": {
            "_allData": [
                {
                    "_id": 100001,
                    "_titleTextID": 6,
                    "_jacketAssetName": "jkt_001",
                    "_musicSoundID": 1,
                    "_bandIDs": [1],
                }
            ]
        },
        "MasterMemberCard.json": {
            "_allData": [
                {
                    "_id": 1,
                    "_rarity": 4,
                    "_assetID": 1,
                    "_characterID": 1,
                    "_subtitleTextID": 7,
                }
            ]
        },
        "MasterSupportCard.json": {"_allData": []},
    }
    assert set(files) == set(MASTER_FILES)
    for name, payload in files.items():
        (target_dir / name).write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )


@pytest.mark.asyncio
async def test_shared_masterdata_version_verification_and_rebuild_fallback(
    tmp_path: Path, monkeypatch
):
    shared_dir = tmp_path / "shared"
    _write_minimal_raw_master(shared_dir / REGION, "旧共享曲名")
    (shared_dir / "current_version.json").write_text(
        json.dumps({"regions": {REGION: {"version": "v1"}}}), encoding="utf-8"
    )

    svc = MasterDataService(
        tmp_path / "plugin_data",
        shared_cache_dir=shared_dir,
        startup_delay=0,
    )

    # 1) Remote is v2 while shared is v1 -> MUST reject stale shared & fall back to download.
    async def _remote_v2():
        return {"regions": {REGION: {"version": "v2"}}}

    downloaded = {"called": False}

    async def _fake_download_v2():
        downloaded["called"] = True
        tmp_raw = tmp_path / "dl"
        _write_minimal_raw_master(tmp_raw, "远端新曲名")
        return {
            name: json.loads((tmp_raw / name).read_text(encoding="utf-8"))
            for name in MASTER_FILES
        }

    monkeypatch.setattr(svc, "_fetch_remote_version", _remote_v2)
    monkeypatch.setattr(svc, "_download_all", _fake_download_v2)

    assert await svc.refresh_if_stale() is True
    assert downloaded["called"] is True
    assert svc.songs[0]["title"] == "远端新曲名"
    assert svc.meta["version"] == "v2"

    # 2) When shared version matches remote version (v3), load from shared without downloading.
    _write_minimal_raw_master(shared_dir / REGION, "共享v3曲名")
    (shared_dir / "current_version.json").write_text(
        json.dumps({"regions": {REGION: {"version": "v3"}}}), encoding="utf-8"
    )
    svc.meta["checked_at"] = 0
    downloaded["called"] = False

    async def _remote_v3():
        return {"regions": {REGION: {"version": "v3"}}}

    monkeypatch.setattr(svc, "_fetch_remote_version", _remote_v3)
    assert await svc.refresh_if_stale() is True
    assert downloaded["called"] is False
    assert svc.songs[0]["title"] == "共享v3曲名"
    assert svc.meta["version"] == "v3"

    # 3) _rebuild_from_local_raw falls back to shared cache when local raw dir is empty.
    for p in (svc.raw_dir / REGION).glob("*.json"):
        p.unlink()
    svc.meta["derived_rule"] = DERIVED_RULE - 1
    svc.meta["checked_at"] = 0
    assert await svc.refresh_if_stale() is True
    assert svc.meta["derived_rule"] == DERIVED_RULE
    assert svc.songs[0]["title"] == "共享v3曲名"

    # 4) MasterData logs must not print "版本 {self.version}".
    master_src = (ROOT / "services" / "master_data_service.py").read_text(encoding="utf-8")
    assert "版本 {self.version}" not in master_src

    await svc.terminate()


# ---------------------------------------------------------------- DB / Identity / Score / Reset


@pytest.mark.asyncio
async def test_db_wal_indexes_reset_date_rank_and_identity(tmp_path: Path, monkeypatch):
    plugin = _make_minimal_plugin(
        tmp_path,
        monkeypatch,
        daily_play_limit=10,
        daily_limit_per_game=False,
        super_users=["12345678", "ADMIN_OPENID"],
        blacklist=["BLOCKED_OPENID"],
    )
    try:
        db = plugin.db

        # 1) _connect() must NOT run PRAGMA journal_mode=WAL on every connection.
        db_src = (ROOT / "services" / "db_service.py").read_text(encoding="utf-8")
        connect_body = db_src.split("def _connect")[1].split("def _normalize_platform")[0]
        assert "journal_mode=WAL" not in connect_body

        # 2) Indexes exist (idx_bindings_qq & idx_stats_rank).
        conn = db._connect()
        try:
            indexes = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                )
            }
            assert "idx_bindings_qq" in indexes
            assert "idx_stats_rank" in indexes

            # 3) reset_daily_limit only deletes TODAY's rows, keeping past dates intact.
            conn.execute(
                "INSERT INTO daily_plays (user_id, platform_name, game, play_date, plays) "
                "VALUES ('u_hist', 'aiocqhttp', 'song', '2026-01-01', 5)"
            )
            conn.commit()
        finally:
            conn.close()

        assert db.reset_daily_limit("u_hist") is False
        db.update_user_play("u_hist", "历史用户", "aiocqhttp", "song")
        assert db.reset_daily_limit("u_hist") is True
        assert db.get_today_plays("u_hist", "aiocqhttp", "song") == 0
        conn = db._connect()
        try:
            past = conn.execute(
                "SELECT plays FROM daily_plays WHERE user_id='u_hist' AND play_date='2026-01-01'"
            ).fetchone()
            assert past == (5,)
        finally:
            conn.close()

        # 4) set_custom_name(None) returns False when custom_name is already NULL.
        assert db.set_custom_name("u_hist", "历史用户", None, "aiocqhttp") is False
        assert db.set_custom_name("u_hist", "历史用户", "新昵称", "aiocqhttp") is True
        assert db.set_custom_name("u_hist", "历史用户", None, "aiocqhttp") is True
        assert db.set_custom_name("u_hist", "历史用户", None, "aiocqhttp") is False

        # 5) get_user_rank excludes bound official rows and respects tie-breakers.
        db.update_stats("u_a", "甲", "aiocqhttp", "song", 10, True)
        db.update_stats("u_b", "乙", "aiocqhttp", "song", 10, True)
        db.update_stats("u_b", "乙", "aiocqhttp", "song", 0, False)  # 10 pts, 1/2
        # u_a: 10 pts, 1/1 -> rank 1; u_b: 10 pts, 1/2 -> rank 2.
        assert db.get_user_rank(10, "song", correct_attempts=1, attempts=1) == 1
        assert db.get_user_rank(10, "song", correct_attempts=1, attempts=2) == 2

        # 6) show_user_score shared daily remaining & per_user_replace 统计账号 display.
        db.update_stats("12345678", "玩家QQ", "aiocqhttp", "song", 10, True)
        for _ in range(10):
            db.update_user_play("12345678", "玩家QQ", "aiocqhttp", "song")

        ev_score = _RichEvent(
            "猜卡面个人分数",
            user_id="12345678",
            name="玩家QQ",
            platform="qq_official",
            extras={"mzkbot_openid": "OPENID_USER_1"},
        )
        score_out = [item async for item in plugin.show_user_score(ev_score)]
        score_text = "\n".join(x[1] for x in score_out if isinstance(x, tuple))
        assert "🔗 统计账号: 12345678" in score_text, score_text
        # Shared quota exhausted by 10 song plays -> remaining for card must be 0次, NOT 10次!
        assert "📅 今日剩余: 0次" in score_text, score_text

        # 7) Case-insensitive openid blacklist / super_user / _is_bound_qq_sender.
        ev_bl = _RichEvent(
            "on分数",
            user_id="88888",
            platform="qq_official",
            extras={"mzkbot_openid": "blocked_openid"},
        )
        assert plugin._is_event_user_blacklisted(ev_bl, "88888") is True

        ev_same_case_diff = _RichEvent(
            "on分数",
            user_id="abcDEF",
            platform="qq_official",
            extras={"mzkbot_openid": "abcdef"},
        )
        assert await plugin._is_bound_qq_sender(ev_same_case_diff, "abcDEF") is False

        # Bound admin QQ recognized via canonical identity even without per_user_replace.
        assert db.bind_official_account("qq_official", "ADMIN_BOUND_OID", "12345678")
        db.update_user_play("OPEN_TARGET_1", "官机玩家", "qq_official", "song")
        ev_reset = _RichEvent(
            "on重置次数 OPEN_TARGET_1",
            user_id="ADMIN_BOUND_OID",
            platform="qq_official",
        )
        reset_out = [item async for item in plugin.reset_daily_limit(ev_reset)]
        assert any("已重置用户 OPEN_TARGET_1" in x[1] for x in reset_out), reset_out
        assert db.get_today_plays("OPEN_TARGET_1", "qq_official", "song") == 0

        # 8) refresh_master_data reports failure (NOT "已是最新版本") when forced download fails.
        async def _fail_refresh(force=False):
            return False

        monkeypatch.setattr(plugin.master_data, "refresh_if_stale", _fail_refresh)
        ev_refresh = _RichEvent("on刷新题库", user_id="admin_openid", platform="qq_official")
        ref_out = [item async for item in plugin.refresh_master_data(ev_refresh)]
        ref_texts = "\n".join(x[1] for x in ref_out if isinstance(x, tuple))
        assert "刷新失败" in ref_texts and "已是最新版本" not in ref_texts, ref_texts

        # 9) Malformed connect_link_template falls back cleanly, and {name} uses display (`show`).
        plugin.config["connect_link_template"] = "{name}:{command}"
        assert plugin._build_connect_link(" ", "123456", show="点击回答") == "点击回答: "
        plugin.config["connect_link_template"] = "{invalid_placeholder}"
        link = plugin._build_connect_link("猜歌", "123456")
        assert "qqbot-cmd-input" in link

        # 10) Answer matching: 1-letter pinyin initial not in exact map; English primary title word-split.
        assert "y" not in plugin._song_exact_map  # "影" -> "y" excluded
        assert 100003 in (plugin._song_exact_map.get("silhouette") or set())
    finally:
        await plugin.terminate()


# ---------------------------------------------------------------- Config 0 falsy & corrupt audio & HTML & locks


@pytest.mark.asyncio
async def test_config_zero_falsy_html_reject_and_corrupt_audio_invalidation(
    tmp_path: Path, monkeypatch
):
    # 1) asset_cache_max_mb == 0 means unlimited (must NOT delete cached files).
    assets = AssetService(tmp_path / "a", {"asset_cache_max_mb": 0})
    cached = assets.cache_path("Image/Jacket/test/test.webp")
    cached.parent.mkdir(parents=True, exist_ok=True)
    cached.write_bytes(b"x" * (2 * 1024 * 1024))
    assert assets.cleanup_cache() == 0
    assert cached.exists()

    # 2) Cached HTML page is rejected & purged instead of returned.
    html_file = assets.cache_path("Cri/Sound/bad/bad.m4a")
    html_file.parent.mkdir(parents=True, exist_ok=True)
    html_file.write_bytes(b"<!DOCTYPE html><html><body>CF challenge</body></html>")
    assert assets._read_cached_bytes_sync(html_file) is None
    assert not html_file.exists()

    # 3) fetch_audio_path returns cached path without calling read_bytes.
    good_audio = assets.cache_path("Cri/Sound/ok/ok.m4a")
    good_audio.parent.mkdir(parents=True, exist_ok=True)
    good_audio.write_bytes(b"\x00\x00\x00\x20ftypM4A " + b"\x00" * 128)
    monkeypatch.setattr(
        Path,
        "read_bytes",
        lambda self: (_ for _ in ()).throw(AssertionError("should not read full audio")),
    )
    resolved = await assets.fetch_audio_path("Cri/Sound/ok/ok.m4a")
    assert resolved == good_audio

    # 4) AudioService clip_start_ratio_min=0.0 is NOT turned into 0.08.
    audio = AudioService(assets, {"clip_start_ratio_min": 0.0}, tmp_path / "out")
    assert audio._config_float(audio.config, "clip_start_ratio_min", 0.08) == 0.0

    # 5) Corrupt cached audio is invalidated + evicted from _duration_cache when decode fails.
    corrupt_audio = assets.cache_path("Cri/Sound/corrupt/corrupt.m4a")
    corrupt_audio.parent.mkdir(parents=True, exist_ok=True)
    corrupt_audio.write_bytes(b"NOT_A_VALID_AUDIO_STREAM_AT_ALL_1234567890")
    audio._duration_cache[str(corrupt_audio)] = 120.0
    monkeypatch.setattr(audio, "_run_ffmpeg_sync", lambda args, timeout=120: False)
    monkeypatch.setattr(audio, "_pydub_clip_sync", lambda *a, **kw: False)

    clip = await audio.get_song_clip(
        {"audio_key": "Cri/Sound/corrupt/corrupt.m4a", "title": "坏音频"}
    )
    assert clip is None
    assert not corrupt_audio.exists()
    assert str(corrupt_audio) not in audio._duration_cache

    await audio.terminate()
    await assets.close()


def test_thread_safe_lru_caches(tmp_path: Path):
    """Concurrent accesses to ImageService._font_cache & AudioService._duration_cache must not race."""
    img_svc = ImageService(ROOT / "res", tmp_path / "img_out", {})
    audio_svc = AudioService(object(), {}, tmp_path / "aud_out")
    errors: list[Exception] = []

    def _font_worker(tid: int):
        try:
            for i in range(60):
                _ = img_svc._get_font(12 + ((tid + i) % 20))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    def _dur_worker(tid: int):
        try:
            for i in range(60):
                key = f"song_{(tid + i) % 30}.m4a"
                with audio_svc._duration_lock:
                    audio_svc._duration_cache[key] = float(100 + i)
                    audio_svc._duration_cache.move_to_end(key)
                    while len(audio_svc._duration_cache) > 16:
                        audio_svc._duration_cache.popitem(last=False)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_font_worker, args=(t,)) for t in range(4)] + [
        threading.Thread(target=_dur_worker, args=(t,)) for t in range(4)
    ]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    assert not errors, errors
    assert len(img_svc._font_cache) <= img_svc._font_cache_max
    assert len(audio_svc._duration_cache) <= 16


@pytest.mark.asyncio
async def test_waiter_send_error_does_not_abort_and_bonus_calls_keep(tmp_path: Path, monkeypatch):
    """Wrong-answer send failure must not abort the round; first win calls keep() and sends notice."""
    assert plugin_main.PLUGIN_VERSION == "1.1.0"
    plugin = _make_minimal_plugin(tmp_path, monkeypatch, reward_valid_time=2)
    try:
        clip_file = tmp_path / "dummy.mp3"
        clip_file.write_bytes(b"ID3dummy")
        opt_file = tmp_path / "opts.png"
        Image.new("RGB", (20, 20)).save(opt_file)

        async def _fake_prepare(mode_key: str):
            opts = plugin.songs[:12]
            return (opts[0], str(clip_file), 1, "guess_song_normal", "普通", opts, 1, str(opt_file)), None

        async def _noop_reveal(event, round_data):
            return None

        monkeypatch.setattr(plugin, "_prepare_song_round", _fake_prepare)
        monkeypatch.setattr(plugin, "_send_reveal_image", _noop_reveal)

        sent_notices: list[str] = []
        kept_timeouts: list[int] = []

        class _FlakyWrongEvent(_RichEvent):
            async def send(self, res):
                raise RuntimeError("transient network error")

        class _RecordingWinEvent(_RichEvent):
            async def send(self, res):
                if isinstance(res, tuple) and res[0] == "plain":
                    sent_notices.append(res[1])

        wrong_ev = _FlakyWrongEvent("2", user_id="20001", name="甲", group="777")
        win_ev = _RecordingWinEvent("1", user_id="20002", name="乙", group="777")

        initiator = _RichEvent("on猜歌", user_id="10001", name="发起者", group="777")
        _ = [item async for item in plugin._guess_song_impl(initiator, "normal")]
        sid = "aiocqhttp:GroupMessage:777"
        assert sid in plugin._rounds
        await plugin._handle_round_input(wrong_ev)
        await plugin._handle_round_input(win_ev)
        r_cur = plugin._rounds[sid]
        assert r_cur["first_correct_time"] is not None
        assert r_cur["bonus_deadline_ts"] > r_cur["first_correct_time"]
        assert not any("答对了" in t or "猜中了" in t for t in sent_notices), sent_notices
        settled = await plugin._finalize_round(sid, event=win_ev, reason="bonus")
        assert settled and "乙答对了" in settled, settled
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_native_qq_buttons_strip_on_prefix_and_send_md_first(tmp_path: Path, monkeypatch):
    """OurNotes QQ Official buttons must strip 'on' prefix and send msg_type=2 + keyboard first."""
    from services.qq_buttons import (
        NativeKeyboardSender,
        build_keyboard_payload,
        menu_or_score_buttons,
        round_intro_buttons,
        round_settlement_buttons,
    )

    intro_p = build_keyboard_payload(round_intro_buttons(options_count=12))
    assert intro_p is not None and len(intro_p["content"]["rows"]) == 4
    assert intro_p["content"]["rows"][3]["buttons"][0]["action"]["data"] == "/退出本局"

    card_p = build_keyboard_payload(round_intro_buttons(game="card"))
    assert card_p is not None and [b["render_data"]["label"] for b in card_p["content"]["rows"][0]["buttons"]] == ["输入角色", "退出本局"]
    assert card_p["content"]["rows"][0]["buttons"][0]["action"]["data"] == "/答 "
    assert card_p["content"]["rows"][0]["buttons"][0]["action"]["enter"] is False
    assert plugin_main._strip_answer_prefix("答 高松灯") == "高松灯"
    assert plugin_main._strip_answer_prefix("答案是什么") == "答案是什么"

    for rows in (
        round_settlement_buttons("song", ["on猜歌", "猜卡面", "on猜曲绘"]),
        menu_or_score_buttons(["on猜歌", "on猜卡面", "on猜曲绘"]),
        menu_or_score_buttons(["猜歌"], game="card"),
    ):
        pl = build_keyboard_payload(rows)
        assert pl is not None
        for row in pl["content"]["rows"]:
            for btn in row["buttons"]:
                assert not btn["action"]["data"].lstrip("/").lower().startswith("on"), btn
                assert not btn["render_data"]["label"].lower().startswith("on"), btn
                assert btn["action"]["type"] == 2

    calls: list[dict] = []

    class _FakeApi:
        async def post_group_message(self, **kw):
            calls.append(kw)
            return {"id": "m1"}

    class _FakeOfficialEv:
        unified_msg_origin = "qq_official:GroupMessage:G9"
        bot = type("Bot", (), {"api": _FakeApi()})()
        message_obj = type("MO", (), {"message_id": "mid9", "raw_message": None})()
        def get_platform_name(self): return "qq_official"
        def get_platform_id(self): return "p9"
        def get_self_id(self): return "b9"
        def get_group_id(self): return "G9"

    sender = NativeKeyboardSender()
    assert await sender.send_text(None, _FakeOfficialEv(), "结算", round_settlement_buttons("song", ["猜歌", "猜卡面", "猜曲绘"])) is True
    assert len(calls) == 1
    assert calls[0]["msg_type"] == 2
    assert "keyboard" in calls[0]


@pytest.mark.asyncio
async def test_ux_custom_name_whitespace_and_score_ux(tmp_path: Path, monkeypatch):
    plugin = _make_minimal_plugin(tmp_path, monkeypatch, daily_play_limit=10)
    try:
        # New user sees 今日剩余 even with zero stats
        new_ev = _RichEvent("on分数", user_id="newbie1", name="新手")
        new_out = "\n".join(x[1] for x in [i async for i in plugin.show_user_score(new_ev)] if isinstance(x, tuple))
        assert "今日剩余" in new_out

        # Set custom name, verify show_user_score reflects custom_name and omits phantom combined 排名
        _ = [i async for i in plugin.set_custom_name(_RichEvent("on自定义名称 小灯", user_id="u_ux", name="原名"))]
        assert plugin.db.get_profile("u_ux", "aiocqhttp")[1] == "小灯"

        plugin.db.update_stats("u_ux", "原名", "aiocqhttp", "song", 5, True)
        sc_out = "\n".join(x[1] for x in [i async for i in plugin.show_user_score(_RichEvent("on分数", user_id="u_ux", name="原名"))] if isinstance(x, tuple))
        assert "小灯" in sc_out
        assert "排名：" not in sc_out
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_on_song_ux_order_nonstarter_quit_duplicate_and_toggle(tmp_path: Path, monkeypatch):
    plugin = _make_minimal_plugin(
        tmp_path,
        monkeypatch,
        wrong_answer_feedback=True,
        song_guesses_per_user=2,
        reward_valid_time=5,
        game_cooldown_seconds=0,
    )
    song_opts = [{"title": f"曲{i}", "band_name": "B", "jacket_key": ""} for i in range(12)]
    fake_clip = tmp_path / "clip.mp3"
    fake_clip.write_bytes(b"mp3")
    fake_opt = tmp_path / "opt.png"
    fake_opt.write_bytes(b"png")
    sent_order: list[str] = []
    sent_plain: list[str] = []

    async def _fake_prepare(_mode):
        return (song_opts[0], str(fake_clip), 1, "normal", "普通", song_opts, 1, str(fake_opt)), None

    class _OrderEv(_RichEvent):
        async def send(self, result):
            if isinstance(result, tuple):
                kind, payload = result[0], result[1]
                if kind == "chain":
                    if any(type(c).__name__ == "Record" for c in payload):
                        sent_order.append("audio")
                    elif any(type(c).__name__ == "Image" for c in payload):
                        sent_order.append("image")
                    else:
                        sent_plain.append(str(payload))
                elif kind == "plain":
                    if "猜歌" in payload and "秒" in payload:
                        sent_order.append("intro")
                    else:
                        sent_plain.append(payload)
                elif kind == "image":
                    sent_order.append("image")
            else:
                chain = getattr(result, "chain", None) or []
                if any(type(c).__name__ == "Record" for c in chain):
                    sent_order.append("audio")
                elif any(type(c).__name__ == "Image" for c in chain):
                    sent_order.append("image")
                else:
                    txt = "".join(getattr(c, "text", "") for c in chain)
                    if "猜歌" in txt and "秒" in txt:
                        sent_order.append("intro")
                    else:
                        sent_plain.append(txt)

    def _fake_waiter(timeout=30, **kwargs):
        def deco(func):
            async def wrapper(ev, session_filter=None, **kw):
                stopped = False
                class _Ctrl:
                    def keep(self, timeout=0): pass
                    def stop(self):
                        nonlocal stopped
                        stopped = True
                ctrl = _Ctrl()
                events = [
                    _OrderEv("退出本局", user_id="other", name="路人", group="888"),
                    _OrderEv("2", user_id="u1", name="甲", group="888"),
                    _OrderEv("2", user_id="u1", name="甲", group="888"),  # duplicate
                    _OrderEv("1", user_id="u1", name="甲", group="888"),  # 2nd real try -> win
                    _OrderEv("2", user_id="u2", name="乙", group="888"),  # wrong in bonus window
                ]
                for ae in events:
                    if stopped:
                        break
                    await func(ctrl, ae)
            return wrapper
        return deco

    async def _noop_reveal(*_a, **_kw):
        return None

    monkeypatch.setattr(plugin, "_prepare_song_round", _fake_prepare)
    monkeypatch.setattr(plugin, "_send_reveal_image", _noop_reveal)
    try:
        plugin._data_ready = True
        ev = _OrderEv("on猜歌", user_id="starter", name="发起", group="888")
        _ = [i async for i in plugin._guess_song_impl(ev, "normal")]
        sid = "aiocqhttp:GroupMessage:888"
        assert sid in plugin._rounds
        for ae in (
            _OrderEv("退出本局", user_id="other", name="路人", group="888"),
            _OrderEv("2", user_id="u1", name="甲", group="888"),
            _OrderEv("2", user_id="u1", name="甲", group="888"),  # duplicate
            _OrderEv("1", user_id="u1", name="甲", group="888"),  # 2nd real try -> win
            _OrderEv("2", user_id="u2", name="乙", group="888"),  # wrong in bonus window
        ):
            await plugin._handle_round_input(ae)
        out = await plugin._finalize_round(sid, event=ev, reason="bonus") or ""
        assert sent_order == ["audio", "intro", "image"], sent_order
        assert "甲答对了" in out, out
        assert any("只有发起者" in t for t in sent_plain), sent_plain
        assert any("已经猜过了" in t for t in sent_plain), sent_plain
        # u2 guessed wrong during bonus window -> must NOT be written to stats
        assert plugin.db.get_user_all_stats("u2", "aiocqhttp") == {}
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_on_games_hot_reload_preserves_round_cooldown_and_recent(tmp_path: Path, monkeypatch):
    import time

    sid = "aiocqhttp:GroupMessage:999"
    p1 = _make_minimal_plugin(
        tmp_path,
        monkeypatch,
        reward_valid_time=0,
        game_cooldown_seconds=30,
        song_guesses_per_user=2,
    )
    p1._data_ready = True
    p1.last_game_end_time["other_grp"] = time.time()
    p1._pick_avoiding_recent(sid, "song", p1.songs[:3])
    song_opts = p1.songs[:12]
    fake_clip = tmp_path / "c.mp3"
    fake_clip.write_bytes(b"mp3")
    fake_opt = tmp_path / "o.png"
    fake_opt.write_bytes(b"png")

    async def _fake_prepare(_mode):
        return (song_opts[0], str(fake_clip), 2, "guess_song_normal", "普通", song_opts, 1, str(fake_opt)), None

    async def _noop_reveal(*_a, **_kw):
        return None

    monkeypatch.setattr(p1, "_prepare_song_round", _fake_prepare)
    monkeypatch.setattr(p1, "_send_reveal_image", _noop_reveal)
    ev0 = _RichEvent("on猜歌", user_id="starter", name="发起", group="999")
    _ = [i async for i in p1._guess_song_impl(ev0, "normal")]
    assert sid in p1._rounds
    # Wrong guess before hot-reload must persist!
    await p1._handle_round_input(_RichEvent("2", user_id="u_rld", name="阿明", group="999"))
    assert p1._rounds[sid]["user_guess_counts"]["u_rld\taiocqhttp"] == 1
    await p1.terminate()

    # Fresh plugin instance #2 reloads snapshot from disk
    p2 = _make_minimal_plugin(
        tmp_path,
        monkeypatch,
        reward_valid_time=0,
        game_cooldown_seconds=30,
        song_guesses_per_user=2,
    )
    p2._data_ready = True
    monkeypatch.setattr(p2, "_send_reveal_image", _noop_reveal)
    p2._restore_runtime_state()
    try:
        assert sid in p2._rounds
        assert "other_grp" in p2.last_game_end_time
        assert len(p2._recent_ids[(sid, "song")]) == 1
        assert p2._rounds[sid]["user_guess_counts"]["u_rld\taiocqhttp"] == 1
        # Duplicate wrong guess after reload STILL blocked without burning last chance!
        dup_ev = _RichEvent("2", user_id="u_rld", name="阿明", group="999")
        await p2._handle_round_input(dup_ev)
        assert p2._rounds[sid]["user_guess_counts"]["u_rld\taiocqhttp"] == 1
        # Winning guess after reload settles immediately and awards score!
        win_ev = _RichEvent("1", user_id="u_rld", name="阿明", group="999")
        await p2._handle_round_input(win_ev)
        assert sid not in p2._rounds
        stats = p2.db.get_user_game_stats("u_rld", "aiocqhttp", "song")
        assert stats and stats[0] == 2 and stats[2] == 1, stats
        assert any(isinstance(x, tuple) and "阿明答对了" in x[1] for x in win_ev.sent), win_ev.sent
    finally:
        await p2.terminate()


@pytest.mark.asyncio
async def test_on_games_official_filter_and_bonus_watchdog_settlement(tmp_path: Path, monkeypatch):
    import time

    sid = "qq_official:GroupMessage:777"
    p = _make_minimal_plugin(
        tmp_path,
        monkeypatch,
        reward_valid_time=1,
        game_cooldown_seconds=0,
    )
    p._data_ready = True
    card = p.cards[0]
    char_name = card.get("character_name") or "高松灯"
    p._character_alias_map.setdefault(_normalize_test_key(char_name), set()).add(int(card.get("character_id") or 1))
    card["character_id"] = int(card.get("character_id") or 1)
    card["character_name"] = char_name

    async def _noop_reveal(*_a, **_kw):
        return None

    monkeypatch.setattr(p, "_send_reveal_image", _noop_reveal)

    def _mk_off(msg: str, msg_id: str, *, at_bot: bool = True):
        ev = _RichEvent(msg, user_id="u_off", name="小灯", group="777", platform="qq_official")
        ev.message_obj.message_id = msg_id
        ev.message_obj.message = [plugin_main.Comp.At(qq="999999")] if at_bot else []
        ev.is_at_or_wake_command = at_bot
        return ev

    start_ev = _mk_off("on猜卡面", "on_start")
    rd = plugin_main.Round(
        game=plugin_main.GAME_CARD,
        score=2,
        card=card,
        display_answer=char_name,
    )
    p._register_round(
        sid,
        {
            "game": plugin_main.GAME_CARD,
            "session_id": sid,
            "umo": sid,
            "is_official": True,
            "score": 2,
            "effect_name": "",
            "card": card,
            "display_answer": char_name,
            "reveal_key": "",
            "reveal_fallback_key": "",
            "initiator_id": "u_off",
            "initiator_name": "小灯",
            "initiator_platform": "qq_official",
            "max_guess_attempts": 10,
            "reward_valid_time": 1,
            "deadline_ts": time.time() + 30.0,
            "first_correct_time": None,
            "bonus_deadline_ts": 0.0,
            "recorded_attempts": [],
            "failed_attempters": [],
            "correct_players": {},
            "total_guesses": 0,
            "any_genuine_attempt": False,
        },
        rd,
        event=start_ev,
    )

    flt = plugin_main.OnGameInputFilter()
    assert flt.filter(_mk_off(char_name, "f1")) is True
    assert flt.filter(_mk_off(f"/答  {char_name}", "f2")) is True
    assert flt.filter(_mk_off(char_name, "f3", at_bot=False)) is False
    assert flt.filter(_mk_off("退出本局", "f4", at_bot=False)) is False
    assert flt.filter(_mk_off("退出本局", "f5", at_bot=True)) is True

    win_ev = _mk_off(f"/答  {char_name}", "on_win")
    try:
        handled, _ = await p._handle_round_input(win_ev)
        assert handled is True
        assert p._rounds[sid]["first_correct_time"] is not None
        assert not win_ev.sent

        picked = p._pick_settlement_event(sid)
        assert picked is win_ev
        out = await p._finalize_round(sid, event=picked, reason="bonus") or ""
        assert "小灯答对了（+2 分）" in out
        assert win_ev.sent
        assert sid not in p._round_events
        stats = p.db.get_user_game_stats("u_off", "qq_official", "card")
        assert stats and stats[0] == 2 and stats[2] == 1, stats
    finally:
        await p.terminate()


def _normalize_test_key(s: str) -> str:
    return plugin_main._normalize_answer(s)


# ---------------------------------------------------------------- Audit fix regressions


@pytest.mark.asyncio
async def test_watchdog_recovers_zero_bonus_deadline_and_song_db_error_still_finalizes(
    tmp_path: Path, monkeypatch
):
    import time

    plugin = _make_minimal_plugin(tmp_path, monkeypatch, reward_valid_time=0)
    try:
        sid = "aiocqhttp:GroupMessage:1201"
        song = plugin.songs[0]
        rd = plugin_main.Round(
            game=plugin_main.GAME_SONG,
            score=1,
            song=song,
            correct_answer_num=1,
            options=plugin.songs[:12],
            display_answer=song["title"],
        )
        plugin._register_round(
            sid,
            {
                "game": plugin_main.GAME_SONG,
                "session_id": sid,
                "umo": sid,
                "is_official": False,
                "score": 1,
                "effect_name": "普通",
                "song": song,
                "mode_key": "normal",
                "game_type": "guess_song_normal",
                "correct_answer_num": 1,
                "options": [{"title": o["title"], "band_name": ""} for o in plugin.songs[:12]],
                "display_answer": song["title"],
                "reveal_key": "",
                "reveal_fallback_key": "",
                "initiator_id": "u_init",
                "initiator_name": "发起",
                "initiator_platform": "aiocqhttp",
                "guesses_per_user": 2,
                "max_guess_attempts": 10,
                "reward_valid_time": 0,
                "deadline_ts": time.time() + 30.0,
                "first_correct_time": time.time(),
                "bonus_deadline_ts": 0.0,  # legacy/corrupt zero bonus deadline
                "user_guess_counts": {},
                "user_tried_nums": {},
                "correct_players": {"u1\taiocqhttp": {"name": "甲", "score": 1}},
                "total_guesses": 1,
                "any_genuine_attempt": True,
            },
            rd,
        )
        async def _noop_reveal(*_a, **_kw):
            return None

        monkeypatch.setattr(plugin, "_send_reveal_image", _noop_reveal)
        plugin._wake_watchdog()
        for _ in range(30):
            if sid not in plugin._rounds:
                break
            await asyncio.sleep(0.05)
        assert sid not in plugin._rounds, "watchdog must settle first_correct_time with bonus_deadline_ts == 0"

        # GAME_SONG update_stats failure must NOT block _finalize_round
        sid2 = "aiocqhttp:GroupMessage:1202"
        plugin._register_round(
            sid2,
            {
                "game": plugin_main.GAME_SONG,
                "session_id": sid2,
                "umo": sid2,
                "is_official": False,
                "score": 1,
                "effect_name": "普通",
                "song": song,
                "mode_key": "normal",
                "game_type": "guess_song_normal",
                "correct_answer_num": 1,
                "options": [{"title": o["title"], "band_name": ""} for o in plugin.songs[:12]],
                "display_answer": song["title"],
                "reveal_key": "",
                "reveal_fallback_key": "",
                "initiator_id": "u_init",
                "initiator_name": "发起",
                "initiator_platform": "aiocqhttp",
                "guesses_per_user": 2,
                "max_guess_attempts": 10,
                "reward_valid_time": 0,
                "deadline_ts": time.time() + 30.0,
                "first_correct_time": None,
                "bonus_deadline_ts": 0.0,
                "user_guess_counts": {},
                "user_tried_nums": {},
                "correct_players": {},
                "total_guesses": 0,
                "any_genuine_attempt": False,
            },
            rd,
        )

        def _boom_stats(*_a, **_kw):
            raise RuntimeError("sqlite busy")

        monkeypatch.setattr(plugin.db, "update_stats", _boom_stats)
        win_ev = _RichEvent("1", user_id="u_win", name="赢家", group="1202")
        handled, settled = await plugin._handle_round_input(win_ev)
        assert handled is True
        assert sid2 not in plugin._rounds
        assert settled and "赢家答对了" in settled
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_terminate_before_restore_preserves_runtime_snapshot(tmp_path: Path, monkeypatch):
    import time

    p = _make_minimal_plugin(tmp_path, monkeypatch)
    # Prevent background _initialize from racing _runtime_restored in this unit test
    if p._init_task is not None:
        p._init_task.cancel()
        try:
            await p._init_task
        except (asyncio.CancelledError, Exception):
            pass
    p._runtime_restored = False
    p._rounds.clear()
    snap_path = p.runtime_store.path
    original_doc = {
        "version": 1,
        "saved_at": time.time(),
        "last_game_end_time": {"grp_keep": time.time()},
        "recent_ids": {},
        "rounds": {
            "aiocqhttp:GroupMessage:keep": {
                "game": "song",
                "score": 1,
                "display_answer": "迷星叫",
            }
        },
    }
    snap_path.write_text(json.dumps(original_doc, ensure_ascii=False), encoding="utf-8")

    await p.terminate()
    assert p._runtime_restored is False
    loaded = json.loads(snap_path.read_text(encoding="utf-8"))
    assert "aiocqhttp:GroupMessage:keep" in loaded["rounds"]
    assert "grp_keep" in loaded["last_game_end_time"]


def test_is_blank_image_returns_true_on_corrupt_or_empty(tmp_path: Path):
    from services.html_renderer import _is_blank_image

    empty_file = tmp_path / "empty.png"
    empty_file.write_bytes(b"")
    assert _is_blank_image(empty_file) is True

    corrupt_file = tmp_path / "corrupt.png"
    corrupt_file.write_bytes(b"not a real image")
    assert _is_blank_image(corrupt_file) is True

    solid_file = tmp_path / "solid.png"
    Image.new("RGBA", (20, 20), (255, 255, 255, 255)).save(solid_file)
    assert _is_blank_image(solid_file) is True

    rich_file = tmp_path / "rich.png"
    im = Image.new("RGB", (20, 20), (0, 0, 0))
    im.putpixel((10, 10), (255, 0, 0))
    im.save(rich_file)
    im.close()
    assert _is_blank_image(rich_file) is False


def test_try_consume_daily_play_is_atomic_and_refund_uses_play_date(tmp_path: Path):
    from services.db_service import DatabaseService

    db = DatabaseService(str(tmp_path / "atomic.db"))
    db.init_db()

    barrier = threading.Barrier(6)
    results: list[tuple[bool, str]] = []
    res_lock = threading.Lock()

    def _worker():
        barrier.wait()
        ok, pdate = db.try_consume_daily_play("u_race", "玩家", "aiocqhttp", "song", 1, False)
        with res_lock:
            results.append((ok, pdate))

    threads = [threading.Thread(target=_worker) for _ in range(6)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    allowed = [r for r in results if r[0]]
    denied = [r for r in results if not r[0]]
    assert len(allowed) == 1
    assert len(denied) == 5
    play_date = allowed[0][1]
    assert db.get_today_plays("u_race", "aiocqhttp", "song") == 1

    # Refund with original play_date restores the slot
    assert db.refund_daily_play("u_race", "aiocqhttp", "song", play_date) is True
    assert db.get_today_plays("u_race", "aiocqhttp", "song") == 0
    assert db.refund_daily_play("u_race", "aiocqhttp", "song", play_date) is False


@pytest.mark.asyncio
async def test_qq_buttons_rejection_timeout_seq_and_strip_on_prefix():
    from services.qq_buttons import (
        NativeKeyboardSender,
        _is_permanent_rejection,
        _strip_on_prefix,
        round_settlement_buttons,
    )

    class _StatusCodeErr(Exception):
        def __init__(self, msg: str, *, status: int = 0, code: int = 0):
            super().__init__(msg)
            self.status = status
            self.code = code

    assert _is_permanent_rejection(_StatusCodeErr("bad msg", status=400, code=40034128)) is False
    assert _is_permanent_rejection(RuntimeError("error code 40034128")) is False
    assert _is_permanent_rejection(RuntimeError("connected to port 400")) is False
    assert _is_permanent_rejection(RuntimeError("HTTP 403 Forbidden")) is True
    assert _is_permanent_rejection(_StatusCodeErr("timeout", status=400)) is False

    # _strip_on_prefix preserves non-mapped on* commands and avoids leading double slash
    assert _strip_on_prefix("on猜歌1") == "2倍速猜歌"
    assert _strip_on_prefix("on猜歌2") == "倒放猜歌"
    assert _strip_on_prefix("/猜歌") == "猜歌"
    assert _strip_on_prefix("on分数") == "on分数"
    assert _strip_on_prefix("on排行") == "on排行"
    assert _strip_on_prefix("on帮助") == "on帮助"
    rows = round_settlement_buttons("song", ["/猜歌", "on猜歌1", "on分数"])
    assert [b.command for b in rows[1]] == ["/猜歌", "/2倍速猜歌", "/on分数"]

    # _send_via_qqoffice must NOT fall through to text+kb on TimeoutError
    qq_calls: list[dict] = []

    class _SlowQQ:
        async def send_rich(self, **kw):
            qq_calls.append(kw)
            raise asyncio.TimeoutError()

    class _FakeQQOffice:
        def for_event(self, _ev):
            return _SlowQQ()

        def md(self, content: str):
            return content

    sender = NativeKeyboardSender(timeout=1.0)
    delivered = await sender._send_via_qqoffice(
        _FakeQQOffice(),
        object(),
        "fallback",
        "md",
        {"content": {"rows": []}},
        ("p1", "b1"),
        md_blocked=False,
        target="G1",
        msg_id="m1",
    )
    assert delivered is False
    assert len(qq_calls) == 1

    # _send_via_botpy must use msg_seq > 10000
    botpy_calls: list[dict] = []

    class _FakeApi:
        async def post_group_message(self, **kw):
            botpy_calls.append(kw)
            return {"id": "ok"}

    class _FakeEv:
        bot = SimpleNamespace(api=_FakeApi())

    ok = await sender._send_via_botpy(
        _FakeEv(),
        "group",
        "G1",
        "hi",
        "md",
        {"content": {"rows": []}},
        ("p1", "b1"),
        md_blocked=False,
        msg_id="m1",
    )
    assert ok is True
    assert len(botpy_calls) == 1
    assert botpy_calls[0]["msg_seq"] > 10000


@pytest.mark.asyncio
async def test_markdown_fallback_unquote_and_song_intro_omits_answer_button(
    tmp_path: Path, monkeypatch
):
    plugin = _make_minimal_plugin(tmp_path, monkeypatch, native_buttons_enabled=False)
    try:
        class _FailMdEvent(_RichEvent):
            async def send(self, result):
                if getattr(result, "markdown", False):
                    raise RuntimeError("no markdown permission")
                self.sent.append(result)

        ev = _FailMdEvent("on猜歌", group="501", platform="qq_official")
        await plugin._send_intro(ev, "猜歌，30 秒", options_count=12)
        assert ev.sent
        plain_texts = [x[1] for x in ev.sent if isinstance(x, tuple) and x[0] == "plain"]
        assert plain_texts, ev.sent
        joined = "\n".join(plain_texts)
        assert "[退出本局]" in joined
        assert "点击回答" not in joined
        assert "%E9%80%80" not in joined

        # Card/jacket (options_count == 0) still includes 点击回答
        ev_card = _FailMdEvent("on猜卡面", group="501", platform="qq_official")
        await plugin._send_intro(ev_card, "猜卡面，30 秒", options_count=0, game="card")
        joined_card = "\n".join(x[1] for x in ev_card.sent if isinstance(x, tuple) and x[0] == "plain")
        assert "[点击回答]" in joined_card
        assert "[退出本局]" in joined_card
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_misc_phase2_audit_fixes(tmp_path: Path, monkeypatch):
    from binding_adapter import BindingAdapter
    from services.html_renderer import HtmlRenderer
    from services.http_client import HttpClient
    from services.runtime_state import RuntimeStateStore, clear_stale_waiters

    # 1) Ranking HTML template sort text + blacklisted 原名 leak suppression
    tpl = (ROOT / "templates" / "ranking_card.html").read_text(encoding="utf-8")
    assert "按总分 · 猜中数 · 作答次数排序" in tpl
    assert "按总分 · 正确率" not in tpl
    rk = HtmlRenderer.build_ranking_data(
        [("u_bad", "敏感原名", "自定义名", 10, 5, 3, 0)],
        "榜",
        "猜歌",
        display_name_resolver=lambda uid, pref: "[此用户已被BOT拉黑]" if uid == "u_bad" else str(pref),
    )
    assert "敏感原名" not in rk["rows"][0]["sub_id"]

    # 2) RuntimeStateStore rejects bool version and namespaces match exact prefix
    store = RuntimeStateStore(tmp_path / "rt.json")
    store.path.write_text(json.dumps({"version": True, "rounds": {}}), encoding="utf-8")
    assert store.load() == {}
    import astrbot.core.utils.session_waiter as sw

    orig_filters = getattr(sw, "FILTERS", None)
    try:
        other_flt = SimpleNamespace(SESSION_PREFIX="on_games_other")
        own_flt = SimpleNamespace(SESSION_PREFIX="on_games")
        own_ns_flt = SimpleNamespace(SESSION_PREFIX="on_games:group1")
        sw.FILTERS = [other_flt, own_flt, own_ns_flt]
        sw.USER_SESSIONS = {}
        assert clear_stale_waiters(("on_games:",)) == 2
        assert sw.FILTERS == [other_flt]
    finally:
        if orig_filters is None:
            if hasattr(sw, "FILTERS"):
                delattr(sw, "FILTERS")
        else:
            sw.FILTERS = orig_filters

    # 3) HttpClient retries CF 403 even when retries=1
    client = HttpClient(retries=1)
    call_count = {"n": 0}

    class _FakeResp:
        def __init__(self, status: int, headers: dict, body: bytes):
            self.status = status
            self.headers = headers
            self._body = body
            self.content = self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def iter_chunked(self, _n):
            yield self._body

    class _FakeSession:
        closed = False

        def get(self, *_a, **_kw):
            call_count["n"] += 1
            if call_count["n"] == 1:
                return _FakeResp(403, {"Server": "cloudflare"}, b"blocked")
            return _FakeResp(200, {}, b"ok-bytes")

    client._session = _FakeSession()  # type: ignore[assignment]
    with monkeypatch.context() as m:
        m.setattr(asyncio, "sleep", lambda *_a, **_kw: _noop_coro())
        assert await client.get_bytes("https://example.com/a.webp", retries=1) == b"ok-bytes"
    assert call_count["n"] == 2

    # 4) Corrupt cached image unlinked; generic OSError file NOT unlinked
    assets = AssetService(tmp_path / "assets_t", {})
    corrupt_img = assets.cache_path("Image/Jacket/bad/bad.webp")
    corrupt_img.parent.mkdir(parents=True, exist_ok=True)
    corrupt_img.write_bytes(b"NOT_AN_IMAGE_DATA")
    assert assets._open_cached_image_sync(corrupt_img) is None
    assert not corrupt_img.exists()

    oserr_img = assets.cache_path("Image/Jacket/oserr/oserr.webp")
    oserr_img.parent.mkdir(parents=True, exist_ok=True)
    oserr_img.write_bytes(b"keep-me")
    monkeypatch.setattr(Image, "open", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("temp io")))
    assert assets._open_cached_image_sync(oserr_img) is None
    assert oserr_img.exists()
    await assets.close()

    # 5) BindingAdapter unbind race returns skipped when binding disappeared
    plugin = _make_minimal_plugin(tmp_path / "ba", monkeypatch, super_users=["12345678"])
    try:
        plugin.db.bind_official_account("qq_official", "OID_RACE", "12345678")
        adapter = BindingAdapter(plugin)
        orig_unbind = plugin.db.unbind_official_account

        def _race_unbind(plat, oid):
            orig_unbind(plat, oid)
            return False

        monkeypatch.setattr(plugin.db, "unbind_official_account", _race_unbind)
        res = await adapter.unbind("qq_official", "OID_RACE")
        assert res["status"] == "skipped"

        # 6) reset_daily_limit resolves bound openid and honors game scope
        plugin.db.bind_official_account("qq_official", "OID_RESET", "87654321")
        plugin.db.update_user_play("87654321", "玩家", "aiocqhttp", "song")
        plugin.db.update_user_play("87654321", "玩家", "aiocqhttp", "card")
        ev_rst = _RichEvent("重置猜歌次数 OID_RESET", user_id="12345678")
        out = [x[1] for x in [i async for i in plugin.reset_daily_limit(ev_rst)] if isinstance(x, tuple)]
        assert any("已重置用户 87654321" in t for t in out), out
        assert plugin.db.get_today_plays("87654321", "aiocqhttp", "song") == 0
        assert plugin.db.get_today_plays("87654321", "aiocqhttp", "card") == 1
    finally:
        await plugin.terminate()


async def _noop_coro():
    return None

