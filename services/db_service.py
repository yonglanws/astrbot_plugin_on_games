"""统一 SQLite 数据层：三个游戏的分数、每日次数、自定义名称与官机绑定。

表结构：
- user_stats(user_id, platform_name, game, ...)  每个游戏独立统计
- user_profiles(user_id, platform_name, ...)     显示名 / 自定义名
- daily_plays(user_id, platform_name, game, date, plays)
- account_bindings(...)                          QQ 官机 -> 普通 QQ 绑定

绑定官机时会把该官机在三个游戏里的全部历史分数迁移到 QQ 号上。
"""

from __future__ import annotations

import sqlite3
import time
from datetime import date
from typing import Optional

try:
    from astrbot.api import logger
except ImportError:  # pragma: no cover
    import logging

    logger = logging.getLogger("astrbot_plugin_on_games")

GAMES = ("song", "card", "jacket")
GAME_LABELS = {
    "song": "猜歌",
    "card": "猜卡面",
    "jacket": "猜曲绘",
}

DEFAULT_PLATFORM_NAME = "aiocqhttp"
OFFICIAL_PLATFORM_NAME = "qq_official"
# 中央绑定插件同时接受 WebSocket / Webhook 两种官方适配器；插件内部统一
# 归一到 qq_official，避免同一个人在两种接入方式下被拆成两份数据。
OFFICIAL_PLATFORM_NAMES = frozenset({OFFICIAL_PLATFORM_NAME, "qq_official_webhook"})
MAX_BINDINGS_PER_QQ = 2


def _today() -> str:
    return date.today().isoformat()


class DatabaseService:
    def __init__(self, db_path: str):
        self.db_path = str(db_path)

    # ---------- 基础 ----------

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA mmap_size=0")
        conn.execute("PRAGMA temp_store=FILE")
        conn.execute("PRAGMA cache_size=-2048")
        conn.execute("PRAGMA journal_size_limit=67108864")
        return conn

    @staticmethod
    def _normalize_platform(platform_name: Optional[str]) -> str:
        value = str(platform_name or DEFAULT_PLATFORM_NAME).strip().lower()
        if value in OFFICIAL_PLATFORM_NAMES:
            return OFFICIAL_PLATFORM_NAME
        return value

    def init_db(self) -> None:
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            cursor = conn.cursor()
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS user_stats (
                    user_id TEXT NOT NULL,
                    platform_name TEXT NOT NULL,
                    game TEXT NOT NULL,
                    user_name TEXT,
                    score INTEGER DEFAULT 0,
                    attempts INTEGER DEFAULT 0,
                    correct_attempts INTEGER DEFAULT 0,
                    PRIMARY KEY (user_id, platform_name, game)
                )
                """
            )
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS user_profiles (
                    user_id TEXT NOT NULL,
                    platform_name TEXT NOT NULL,
                    user_name TEXT,
                    custom_name TEXT,
                    PRIMARY KEY (user_id, platform_name)
                )
                """
            )
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS daily_plays (
                    user_id TEXT NOT NULL,
                    platform_name TEXT NOT NULL,
                    game TEXT NOT NULL,
                    play_date TEXT NOT NULL,
                    plays INTEGER DEFAULT 0,
                    PRIMARY KEY (user_id, platform_name, game, play_date)
                )
                """
            )
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS account_bindings (
                    official_platform TEXT NOT NULL,
                    official_user_id TEXT NOT NULL,
                    qq_user_id TEXT NOT NULL,
                    bound_at TEXT NOT NULL,
                    PRIMARY KEY (official_platform, official_user_id)
                )
                """
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_stats_score "
                "ON user_stats(game, score DESC)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_stats_rank "
                "ON user_stats(game, score DESC, correct_attempts DESC, attempts ASC)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_daily_date "
                "ON daily_plays(play_date)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_bindings_qq "
                "ON account_bindings(official_platform, qq_user_id)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_bindings_qq_user "
                "ON account_bindings(qq_user_id)"
            )
            conn.commit()
        finally:
            conn.close()

    # ---------- 绑定 ----------

    def resolve_user_id(self, platform_name: str, user_id: str) -> str:
        platform = self._normalize_platform(platform_name)
        if platform != OFFICIAL_PLATFORM_NAME:
            return str(user_id)
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT qq_user_id FROM account_bindings "
                "WHERE official_platform = ? AND official_user_id = ?",
                (platform, str(user_id)),
            ).fetchone()
            return str(row[0]) if row else str(user_id)
        finally:
            conn.close()

    def is_official_account_bound(self, platform_name: str, user_id: str) -> bool:
        platform = self._normalize_platform(platform_name)
        if platform != OFFICIAL_PLATFORM_NAME:
            return False
        conn = self._connect()
        try:
            return (
                conn.execute(
                    "SELECT 1 FROM account_bindings "
                    "WHERE official_platform = ? AND official_user_id = ?",
                    (platform, str(user_id)),
                ).fetchone()
                is not None
            )
        finally:
            conn.close()

    def count_qq_bindings(self, qq_user_id: str) -> int:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM account_bindings "
                "WHERE official_platform = ? AND qq_user_id = ?",
                (OFFICIAL_PLATFORM_NAME, str(qq_user_id).strip()),
            ).fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()

    def bind_official_account(
        self,
        official_platform: str,
        official_user_id: str,
        qq_user_id: str,
        force: bool = False,
    ) -> bool:
        import re

        platform = self._normalize_platform(official_platform)
        source_id = str(official_user_id).strip()
        target_id = str(qq_user_id).strip()

        if (
            platform != OFFICIAL_PLATFORM_NAME
            or not source_id
            or not re.fullmatch(r"\d{5,12}", target_id)
            or source_id == target_id
        ):
            return False

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.cursor()

            if cursor.execute(
                "SELECT 1 FROM account_bindings "
                "WHERE official_platform = ? AND official_user_id = ?",
                (platform, source_id),
            ).fetchone():
                conn.rollback()
                return False

            bound_count = cursor.execute(
                "SELECT COUNT(*) FROM account_bindings "
                "WHERE official_platform = ? AND qq_user_id = ?",
                (platform, target_id),
            ).fetchone()
            if not force and int(bound_count[0] or 0) >= MAX_BINDINGS_PER_QQ:
                conn.rollback()
                return False

            # 1) 合并三个游戏的统计
            for game in GAMES:
                source = cursor.execute(
                    "SELECT user_name, score, attempts, correct_attempts "
                    "FROM user_stats WHERE user_id = ? AND platform_name = ? AND game = ?",
                    (source_id, platform, game),
                ).fetchone()
                target = cursor.execute(
                    "SELECT user_name, score, attempts, correct_attempts "
                    "FROM user_stats WHERE user_id = ? AND platform_name = ? AND game = ?",
                    (target_id, DEFAULT_PLATFORM_NAME, game),
                ).fetchone()

                if source and target:
                    cursor.execute(
                        "UPDATE user_stats SET "
                        "user_name = COALESCE(NULLIF(user_name, ''), ?), "
                        "score = score + ?, attempts = attempts + ?, "
                        "correct_attempts = correct_attempts + ? "
                        "WHERE user_id = ? AND platform_name = ? AND game = ?",
                        (
                            source[0],
                            int(source[1] or 0),
                            int(source[2] or 0),
                            int(source[3] or 0),
                            target_id,
                            DEFAULT_PLATFORM_NAME,
                            game,
                        ),
                    )
                elif source:
                    cursor.execute(
                        "INSERT INTO user_stats "
                        "(user_id, platform_name, game, user_name, score, attempts, correct_attempts) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            target_id,
                            DEFAULT_PLATFORM_NAME,
                            game,
                            source[0],
                            int(source[1] or 0),
                            int(source[2] or 0),
                            int(source[3] or 0),
                        ),
                    )

                cursor.execute(
                    "DELETE FROM user_stats "
                    "WHERE user_id = ? AND platform_name = ? AND game = ?",
                    (source_id, platform, game),
                )

            # 2) 合并每日次数（按日期累加）
            daily_rows = cursor.execute(
                "SELECT game, play_date, plays FROM daily_plays "
                "WHERE user_id = ? AND platform_name = ?",
                (source_id, platform),
            ).fetchall()
            for game, play_date, plays in daily_rows:
                cursor.execute(
                    "INSERT INTO daily_plays "
                    "(user_id, platform_name, game, play_date, plays) "
                    "VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(user_id, platform_name, game, play_date) DO UPDATE SET "
                    "plays = plays + excluded.plays",
                    (
                        target_id,
                        DEFAULT_PLATFORM_NAME,
                        game,
                        play_date,
                        int(plays or 0),
                    ),
                )
            cursor.execute(
                "DELETE FROM daily_plays WHERE user_id = ? AND platform_name = ?",
                (source_id, platform),
            )

            # 3) 合并显示名 / 自定义名
            source_profile = cursor.execute(
                "SELECT user_name, custom_name FROM user_profiles "
                "WHERE user_id = ? AND platform_name = ?",
                (source_id, platform),
            ).fetchone()
            target_profile = cursor.execute(
                "SELECT user_name, custom_name FROM user_profiles "
                "WHERE user_id = ? AND platform_name = ?",
                (target_id, DEFAULT_PLATFORM_NAME),
            ).fetchone()
            if source_profile and target_profile:
                cursor.execute(
                    "UPDATE user_profiles SET "
                    "user_name = COALESCE(NULLIF(user_name, ''), ?), "
                    "custom_name = COALESCE(NULLIF(custom_name, ''), ?) "
                    "WHERE user_id = ? AND platform_name = ?",
                    (
                        source_profile[0],
                        source_profile[1],
                        target_id,
                        DEFAULT_PLATFORM_NAME,
                    ),
                )
            elif source_profile:
                cursor.execute(
                    "INSERT INTO user_profiles "
                    "(user_id, platform_name, user_name, custom_name) "
                    "VALUES (?, ?, ?, ?)",
                    (
                        target_id,
                        DEFAULT_PLATFORM_NAME,
                        source_profile[0],
                        source_profile[1],
                    ),
                )
            cursor.execute(
                "DELETE FROM user_profiles WHERE user_id = ? AND platform_name = ?",
                (source_id, platform),
            )

            cursor.execute(
                "INSERT INTO account_bindings "
                "(official_platform, official_user_id, qq_user_id, bound_at) "
                "VALUES (?, ?, ?, ?)",
                (
                    platform,
                    source_id,
                    target_id,
                    time.strftime("%Y-%m-%d %H:%M:%S"),
                ),
            )
            conn.commit()
            return True
        except sqlite3.IntegrityError:
            conn.rollback()
            return False
        except Exception as exc:  # noqa: BLE001
            conn.rollback()
            logger.error(f"[OurNotes] 绑定官机失败: {exc}", exc_info=True)
            return False
        finally:
            conn.close()

    def unbind_official_account(self, official_platform: str, official_user_id: str) -> bool:
        platform = self._normalize_platform(official_platform)
        source_id = str(official_user_id).strip()
        if platform != OFFICIAL_PLATFORM_NAME or not source_id:
            return False
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.cursor()
            if not cursor.execute(
                "SELECT 1 FROM account_bindings "
                "WHERE official_platform = ? AND official_user_id = ?",
                (platform, source_id),
            ).fetchone():
                conn.rollback()
                return False
            cursor.execute(
                "DELETE FROM account_bindings "
                "WHERE official_platform = ? AND official_user_id = ?",
                (platform, source_id),
            )
            conn.commit()
            return True
        except Exception as exc:  # noqa: BLE001
            conn.rollback()
            logger.error(f"[OurNotes] 解绑官机失败: {exc}", exc_info=True)
            return False
        finally:
            conn.close()

    # ---------- 统计 ----------

    def update_stats(
        self,
        user_id: str,
        user_name: str,
        platform_name: str,
        game: str,
        score: int,
        correct: bool,
    ) -> None:
        self.update_stats_batch(
            [(user_id, user_name, platform_name, game, score, correct)]
        )

    def update_stats_batch(
        self,
        records: list[tuple[str, str, str, str, int, bool]],
    ) -> None:
        """在单个事务内批量更新统计与最新昵称，避免多赢家/多失败者逐条建连提交。"""
        if not records:
            return
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            for user_id, user_name, platform_name, game, score, correct in records:
                platform = self._normalize_platform(platform_name)
                uid = str(user_id)
                conn.execute(
                    "INSERT INTO user_stats "
                    "(user_id, platform_name, game, user_name, score, attempts, correct_attempts) "
                    "VALUES (?, ?, ?, ?, ?, 1, ?) "
                    "ON CONFLICT(user_id, platform_name, game) DO UPDATE SET "
                    "user_name = COALESCE(NULLIF(excluded.user_name, ''), user_stats.user_name), "
                    "score = user_stats.score + excluded.score, "
                    "attempts = user_stats.attempts + 1, "
                    "correct_attempts = user_stats.correct_attempts + excluded.correct_attempts",
                    (
                        uid,
                        platform,
                        game,
                        user_name,
                        int(score),
                        1 if correct else 0,
                    ),
                )
                if user_name:
                    conn.execute(
                        "INSERT INTO user_profiles (user_id, platform_name, user_name) "
                        "VALUES (?, ?, ?) "
                        "ON CONFLICT(user_id, platform_name) DO UPDATE SET "
                        "user_name = COALESCE(NULLIF(excluded.user_name, ''), user_profiles.user_name)",
                        (uid, platform, user_name),
                    )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def get_user_game_stats(
        self, user_id: str, platform_name: str, game: str
    ) -> Optional[tuple]:
        platform = self._normalize_platform(platform_name)
        conn = self._connect()
        try:
            return conn.execute(
                "SELECT score, attempts, correct_attempts FROM user_stats "
                "WHERE user_id = ? AND platform_name = ? AND game = ?",
                (str(user_id), platform, game),
            ).fetchone()
        finally:
            conn.close()

    def get_user_all_stats(self, user_id: str, platform_name: str) -> dict[str, tuple]:
        platform = self._normalize_platform(platform_name)
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT game, score, attempts, correct_attempts FROM user_stats "
                "WHERE user_id = ? AND platform_name = ?",
                (str(user_id), platform),
            ).fetchall()
            return {row[0]: (row[1], row[2], row[3]) for row in rows}
        finally:
            conn.close()

    def get_user_total_stats(self, user_id: str, platform_name: str) -> tuple[int, int, int]:
        stats = self.get_user_all_stats(user_id, platform_name)
        score = sum(int(v[0] or 0) for v in stats.values())
        attempts = sum(int(v[1] or 0) for v in stats.values())
        correct = sum(int(v[2] or 0) for v in stats.values())
        return score, attempts, correct

    def get_user_rank(
        self,
        score: int,
        game: Optional[str] = None,
        *,
        correct_attempts: Optional[int] = None,
        attempts: Optional[int] = None,
    ) -> int:
        """计算排名，口径与 get_ranking 一致（排除已绑定官机行并支持同分次序）。"""
        conn = self._connect()
        try:
            score_val = int(score)
            use_tiebreaker = correct_attempts is not None and attempts is not None
            if game:
                if use_tiebreaker:
                    correct_val = int(correct_attempts)
                    attempts_val = int(attempts)
                    row = conn.execute(
                        "SELECT COUNT(*) FROM user_stats AS s "
                        "LEFT JOIN account_bindings AS b "
                        "ON b.official_platform = s.platform_name "
                        "AND b.official_user_id = s.user_id "
                        "WHERE s.game = ? "
                        "AND (b.official_user_id IS NULL OR s.platform_name != ?) "
                        "AND ("
                        "  s.score > ? "
                        "  OR (s.score = ? AND s.correct_attempts > ?) "
                        "  OR (s.score = ? AND s.correct_attempts = ? AND s.attempts < ?)"
                        ")",
                        (
                            game,
                            OFFICIAL_PLATFORM_NAME,
                            score_val,
                            score_val,
                            correct_val,
                            score_val,
                            correct_val,
                            attempts_val,
                        ),
                    ).fetchone()
                else:
                    row = conn.execute(
                        "SELECT COUNT(*) FROM user_stats AS s "
                        "LEFT JOIN account_bindings AS b "
                        "ON b.official_platform = s.platform_name "
                        "AND b.official_user_id = s.user_id "
                        "WHERE s.game = ? "
                        "AND (b.official_user_id IS NULL OR s.platform_name != ?) "
                        "AND s.score > ?",
                        (game, OFFICIAL_PLATFORM_NAME, score_val),
                    ).fetchone()
            elif use_tiebreaker:
                correct_val = int(correct_attempts)
                attempts_val = int(attempts)
                row = conn.execute(
                    "SELECT COUNT(*) FROM ("
                    "  SELECT SUM(s.score) AS total_score, "
                    "         SUM(s.correct_attempts) AS total_correct, "
                    "         SUM(s.attempts) AS total_attempts "
                    "  FROM user_stats AS s "
                    "  LEFT JOIN account_bindings AS b "
                    "  ON b.official_platform = s.platform_name "
                    "  AND b.official_user_id = s.user_id "
                    "  WHERE (b.official_user_id IS NULL OR s.platform_name != ?) "
                    "  GROUP BY s.user_id, s.platform_name"
                    ") WHERE total_score > ? "
                    "  OR (total_score = ? AND total_correct > ?) "
                    "  OR (total_score = ? AND total_correct = ? AND total_attempts < ?)",
                    (
                        OFFICIAL_PLATFORM_NAME,
                        score_val,
                        score_val,
                        correct_val,
                        score_val,
                        correct_val,
                        attempts_val,
                    ),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) FROM ("
                    "  SELECT SUM(s.score) AS total FROM user_stats AS s "
                    "  LEFT JOIN account_bindings AS b "
                    "  ON b.official_platform = s.platform_name "
                    "  AND b.official_user_id = s.user_id "
                    "  WHERE (b.official_user_id IS NULL OR s.platform_name != ?) "
                    "  GROUP BY s.user_id, s.platform_name"
                    ") WHERE total > ?",
                    (OFFICIAL_PLATFORM_NAME, score_val),
                ).fetchone()
            return int(row[0]) + 1 if row else 1
        finally:
            conn.close()

    def get_ranking(self, limit: int, game: Optional[str] = None) -> list[tuple]:
        """返回 (user_id, user_name, custom_name, score, attempts, correct, unbound_official)。"""
        conn = self._connect()
        try:
            if game:
                return conn.execute(
                    "SELECT s.user_id, COALESCE(NULLIF(p.user_name, ''), s.user_name), "
                    "p.custom_name, s.score, "
                    "s.attempts, s.correct_attempts, "
                    "CASE WHEN s.platform_name = ? AND b.official_user_id IS NULL "
                    "THEN 1 ELSE 0 END AS is_unbound_official "
                    "FROM user_stats AS s "
                    "LEFT JOIN user_profiles AS p "
                    "ON p.user_id = s.user_id AND p.platform_name = s.platform_name "
                    "LEFT JOIN account_bindings AS b "
                    "ON b.official_platform = s.platform_name "
                    "AND b.official_user_id = s.user_id "
                    "WHERE s.game = ? "
                    "AND (b.official_user_id IS NULL OR s.platform_name != ?) "
                    "ORDER BY s.score DESC, s.correct_attempts DESC, s.attempts ASC "
                    "LIMIT ?",
                    (
                        OFFICIAL_PLATFORM_NAME,
                        game,
                        OFFICIAL_PLATFORM_NAME,
                        max(1, int(limit)),
                    ),
                ).fetchall()

            return conn.execute(
                "SELECT s.user_id, "
                "MAX(COALESCE(NULLIF(p.user_name, ''), s.user_name)), MAX(p.custom_name), "
                "SUM(s.score), SUM(s.attempts), SUM(s.correct_attempts), "
                "MAX(CASE WHEN s.platform_name = ? AND b.official_user_id IS NULL "
                "THEN 1 ELSE 0 END) AS is_unbound_official "
                "FROM user_stats AS s "
                "LEFT JOIN user_profiles AS p "
                "ON p.user_id = s.user_id AND p.platform_name = s.platform_name "
                "LEFT JOIN account_bindings AS b "
                "ON b.official_platform = s.platform_name "
                "AND b.official_user_id = s.user_id "
                "WHERE (b.official_user_id IS NULL OR s.platform_name != ?) "
                "GROUP BY s.user_id, s.platform_name "
                "ORDER BY SUM(s.score) DESC, SUM(s.correct_attempts) DESC, "
                "SUM(s.attempts) ASC LIMIT ?",
                (
                    OFFICIAL_PLATFORM_NAME,
                    OFFICIAL_PLATFORM_NAME,
                    max(1, int(limit)),
                ),
            ).fetchall()
        finally:
            conn.close()

    # ---------- 每日次数 ----------

    def get_today_plays(
        self, user_id: str, platform_name: str, game: Optional[str] = None
    ) -> int:
        platform = self._normalize_platform(platform_name)
        today = _today()
        conn = self._connect()
        try:
            if game:
                row = conn.execute(
                    "SELECT plays FROM daily_plays "
                    "WHERE user_id = ? AND platform_name = ? AND game = ? AND play_date = ?",
                    (str(user_id), platform, game, today),
                ).fetchone()
                return int(row[0]) if row else 0
            row = conn.execute(
                "SELECT COALESCE(SUM(plays), 0) FROM daily_plays "
                "WHERE user_id = ? AND platform_name = ? AND play_date = ?",
                (str(user_id), platform, today),
            ).fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()

    def can_play_today(
        self,
        user_id: str,
        platform_name: str,
        game: str,
        daily_limit: int,
        per_game: bool = False,
    ) -> bool:
        if daily_limit < 0:
            return True
        plays = self.get_today_plays(
            user_id, platform_name, game if per_game else None
        )
        return plays < daily_limit

    def update_user_play(
        self, user_id: str, user_name: str, platform_name: str, game: str
    ) -> None:
        platform = self._normalize_platform(platform_name)
        today = _today()
        conn = self._connect()
        try:
            conn.execute(
                "INSERT INTO user_profiles (user_id, platform_name, user_name) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(user_id, platform_name) DO UPDATE SET "
                "user_name = COALESCE(NULLIF(excluded.user_name, ''), user_name)",
                (str(user_id), platform, user_name),
            )
            conn.execute(
                "INSERT INTO daily_plays "
                "(user_id, platform_name, game, play_date, plays) "
                "VALUES (?, ?, ?, ?, 1) "
                "ON CONFLICT(user_id, platform_name, game, play_date) DO UPDATE SET "
                "plays = plays + 1",
                (str(user_id), platform, game, today),
            )
            conn.commit()
        finally:
            conn.close()

    def try_consume_daily_play(
        self,
        user_id: str,
        user_name: str,
        platform_name: str,
        game: str,
        daily_limit: int,
        per_game: bool = False,
    ) -> tuple[bool, str]:
        """原子校验并扣减今日次数；返回 (是否扣减成功, play_date)。"""
        platform = self._normalize_platform(platform_name)
        uid = str(user_id)
        today = _today()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if daily_limit >= 0:
                if per_game:
                    row = conn.execute(
                        "SELECT plays FROM daily_plays "
                        "WHERE user_id = ? AND platform_name = ? AND game = ? AND play_date = ?",
                        (uid, platform, game, today),
                    ).fetchone()
                    plays = int(row[0]) if row else 0
                else:
                    row = conn.execute(
                        "SELECT COALESCE(SUM(plays), 0) FROM daily_plays "
                        "WHERE user_id = ? AND platform_name = ? AND play_date = ?",
                        (uid, platform, today),
                    ).fetchone()
                    plays = int(row[0]) if row else 0
                if plays >= daily_limit:
                    conn.rollback()
                    return False, today
            conn.execute(
                "INSERT INTO user_profiles (user_id, platform_name, user_name) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(user_id, platform_name) DO UPDATE SET "
                "user_name = COALESCE(NULLIF(excluded.user_name, ''), user_name)",
                (uid, platform, user_name),
            )
            conn.execute(
                "INSERT INTO daily_plays "
                "(user_id, platform_name, game, play_date, plays) "
                "VALUES (?, ?, ?, ?, 1) "
                "ON CONFLICT(user_id, platform_name, game, play_date) DO UPDATE SET "
                "plays = plays + 1",
                (uid, platform, game, today),
            )
            conn.commit()
            return True, today
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def refund_daily_play(
        self,
        user_id: str,
        platform_name: str,
        game: str,
        play_date: Optional[str] = None,
    ) -> bool:
        """退还一次已预扣的每日次数（按原 play_date 防止跨午夜错退）。"""
        platform = self._normalize_platform(platform_name)
        uid = str(user_id)
        target_date = play_date or _today()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                "UPDATE daily_plays SET plays = plays - 1 "
                "WHERE user_id = ? AND platform_name = ? AND game = ? AND play_date = ? AND plays > 0",
                (uid, platform, game, target_date),
            )
            if cursor.rowcount <= 0:
                conn.rollback()
                return False
            conn.execute(
                "DELETE FROM daily_plays "
                "WHERE user_id = ? AND platform_name = ? AND game = ? AND play_date = ? AND plays <= 0",
                (uid, platform, game, target_date),
            )
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def reset_daily_limit(
        self, user_id: str, platform_name: Optional[str] = None, game: Optional[str] = None
    ) -> bool:
        today = _today()
        raw_uid = str(user_id)
        conn = self._connect()
        try:
            resolved_uid = raw_uid
            norm_platform = self._normalize_platform(platform_name) if platform_name else None
            if norm_platform is None or norm_platform == OFFICIAL_PLATFORM_NAME:
                bound_row = conn.execute(
                    "SELECT qq_user_id FROM account_bindings "
                    "WHERE official_platform = ? AND official_user_id = ?",
                    (OFFICIAL_PLATFORM_NAME, raw_uid),
                ).fetchone()
                if bound_row and bound_row[0]:
                    resolved_uid = str(bound_row[0])

            params: list = []
            if resolved_uid != raw_uid:
                if norm_platform == OFFICIAL_PLATFORM_NAME:
                    sql = (
                        "DELETE FROM daily_plays WHERE play_date = ? AND ("
                        "(user_id = ? AND platform_name = ?) OR "
                        "(user_id = ? AND platform_name = ?)"
                        ")"
                    )
                    params.extend(
                        [today, raw_uid, OFFICIAL_PLATFORM_NAME, resolved_uid, DEFAULT_PLATFORM_NAME]
                    )
                else:
                    sql = "DELETE FROM daily_plays WHERE play_date = ? AND user_id IN (?, ?)"
                    params.extend([today, raw_uid, resolved_uid])
                    if norm_platform:
                        sql += " AND platform_name = ?"
                        params.append(norm_platform)
            else:
                sql = "DELETE FROM daily_plays WHERE user_id = ? AND play_date = ?"
                params.extend([raw_uid, today])
                if norm_platform:
                    sql += " AND platform_name = ?"
                    params.append(norm_platform)
            if game:
                sql += " AND game = ?"
                params.append(game)
            cursor = conn.execute(sql, params)
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()

    # ---------- 显示名 ----------

    def set_custom_name(
        self,
        user_id: str,
        user_name: str,
        custom_name: Optional[str],
        platform_name: str,
    ) -> bool:
        platform = self._normalize_platform(platform_name)
        conn = self._connect()
        try:
            if custom_name:
                conn.execute(
                    "INSERT INTO user_profiles "
                    "(user_id, platform_name, user_name, custom_name) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(user_id, platform_name) DO UPDATE SET "
                    "user_name = COALESCE(NULLIF(excluded.user_name, ''), user_name), "
                    "custom_name = excluded.custom_name",
                    (str(user_id), platform, user_name, custom_name),
                )
                conn.commit()
                return True
            cursor = conn.execute(
                "UPDATE user_profiles SET custom_name = NULL "
                "WHERE user_id = ? AND platform_name = ? AND custom_name IS NOT NULL",
                (str(user_id), platform),
            )
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()

    def get_profile(self, user_id: str, platform_name: str) -> tuple[str, Optional[str]]:
        platform = self._normalize_platform(platform_name)
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT user_name, custom_name FROM user_profiles "
                "WHERE user_id = ? AND platform_name = ?",
                (str(user_id), platform),
            ).fetchone()
            if row:
                return str(row[0] or ""), row[1]
            return "", None
        finally:
            conn.close()
