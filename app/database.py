import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from .models import PlayerScore, ScoreResult, ScoreSubmission


class RequestIdConflict(Exception):
    """The request ID already belongs to another submission."""


def connect_database(db_path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(
        db_path, timeout=5.0, autocommit=sqlite3.LEGACY_TRANSACTION_CONTROL
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def initialize_database(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect_database(db_path)) as connection:
        connection.executescript(
            """
            BEGIN IMMEDIATE;

            CREATE TABLE IF NOT EXISTS player_scores (
                player_id TEXT PRIMARY KEY NOT NULL,
                best_score INTEGER NOT NULL CHECK (best_score BETWEEN 0 AND 1000000000)
            ) STRICT;

            CREATE INDEX IF NOT EXISTS player_scores_ranking
                ON player_scores (best_score DESC, player_id ASC);

            CREATE TABLE IF NOT EXISTS score_requests (
                request_id TEXT PRIMARY KEY NOT NULL,
                player_id TEXT NOT NULL,
                score INTEGER NOT NULL CHECK (score BETWEEN 0 AND 1000000000),
                best_score INTEGER NOT NULL CHECK (best_score BETWEEN score AND 1000000000),
                improved INTEGER NOT NULL CHECK (improved IN (0, 1))
            ) STRICT;

            CREATE TABLE IF NOT EXISTS outbox (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT NOT NULL UNIQUE,
                request_id TEXT NOT NULL UNIQUE REFERENCES score_requests(request_id),
                player_id TEXT NOT NULL,
                score INTEGER NOT NULL CHECK (score BETWEEN 0 AND 1000000000),
                source_node_id TEXT NOT NULL
            ) STRICT;

            -- 2号新增：发送端游标，按 peer 独立持久化
            CREATE TABLE IF NOT EXISTS replication_progress (
                peer_id TEXT PRIMARY KEY NOT NULL,
                last_sequence INTEGER NOT NULL DEFAULT 0
                    CHECK (last_sequence >= 0),
                updated_at TEXT NOT NULL
            ) STRICT;

            -- 2号新增：接收端去重表，event_id 为主键即幂等键
            CREATE TABLE IF NOT EXISTS received_events (
                event_id TEXT PRIMARY KEY NOT NULL,
                source_node_id TEXT NOT NULL,
                request_id TEXT NOT NULL,
                player_id TEXT NOT NULL,
                score INTEGER NOT NULL CHECK (score BETWEEN 0 AND 1000000000),
                received_at TEXT NOT NULL
            ) STRICT;

            CREATE TABLE IF NOT EXISTS cas_values (
                key TEXT PRIMARY KEY NOT NULL,
                value TEXT NOT NULL,
                version INTEGER NOT NULL CHECK (version > 0)
            ) STRICT;

            CREATE TABLE IF NOT EXISTS leaderboard_changes (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                player_id TEXT NOT NULL,
                best_score INTEGER NOT NULL
            ) STRICT;

            CREATE TRIGGER IF NOT EXISTS record_new_player
            AFTER INSERT ON player_scores
            BEGIN
                INSERT INTO leaderboard_changes (player_id, best_score)
                VALUES (NEW.player_id, NEW.best_score);
            END;

            CREATE TRIGGER IF NOT EXISTS record_improved_score
            AFTER UPDATE OF best_score ON player_scores
            WHEN NEW.best_score > OLD.best_score
            BEGIN
                INSERT INTO leaderboard_changes (player_id, best_score)
                VALUES (NEW.player_id, NEW.best_score);
            END;

            CREATE TABLE IF NOT EXISTS migration_progress (
                source TEXT PRIMARY KEY NOT NULL,
                phase TEXT NOT NULL CHECK (phase IN ('scan', 'tail')),
                after_player TEXT,
                sequence INTEGER NOT NULL CHECK (sequence >= 0)
            ) STRICT;

            COMMIT;
            """
        )


def merge_best_score(
    connection: sqlite3.Connection, player_id: str, score: int
) -> tuple[int, bool]:
    """Merge a validated score in the caller's transaction."""
    result = connection.execute(
        """
        INSERT INTO player_scores (player_id, best_score) VALUES (?, ?)
        ON CONFLICT (player_id) DO UPDATE SET best_score = excluded.best_score
        WHERE excluded.best_score > player_scores.best_score
        """,
        (player_id, score),
    )
    best_score = connection.execute(
        "SELECT best_score FROM player_scores WHERE player_id = ?", (player_id,)
    ).fetchone()[0]
    return best_score, result.rowcount == 1


def submit_score(db_path: Path, submission: ScoreSubmission, source_node_id: str) -> ScoreResult:
    with closing(connect_database(db_path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        previous = connection.execute(
            "SELECT player_id, score, best_score, improved FROM score_requests WHERE request_id = ?",
            (submission.request_id,),
        ).fetchone()
        if previous is not None:
            if (previous["player_id"], previous["score"]) != (submission.player_id, submission.score):
                raise RequestIdConflict
            return ScoreResult(
                **submission.model_dump(),
                best_score=previous["best_score"],
                improved=bool(previous["improved"]),
            )

        best_score, improved = merge_best_score(
            connection, submission.player_id, submission.score
        )
        connection.execute(
            """
            INSERT INTO score_requests (request_id, player_id, score, best_score, improved)
            VALUES (?, ?, ?, ?, ?)
            """,
            (submission.request_id, submission.player_id, submission.score, best_score, improved),
        )
        if improved:
            connection.execute(
                """
                INSERT INTO outbox (event_id, request_id, player_id, score, source_node_id)
                VALUES (?, ?, ?, ?, ?)
                """,
                (str(uuid4()), submission.request_id, submission.player_id, best_score, source_node_id),
            )
        return ScoreResult(**submission.model_dump(), best_score=best_score, improved=improved)


def get_player_score(db_path: Path, player_id: str) -> PlayerScore | None:
    with closing(connect_database(db_path)) as connection:
        row = connection.execute(
            "SELECT player_id, best_score FROM player_scores WHERE player_id = ?",
            (player_id,),
        ).fetchone()
    return PlayerScore(**row) if row is not None else None


def get_leaderboard(db_path: Path) -> list[PlayerScore]:
    with closing(connect_database(db_path)) as connection:
        rows = connection.execute(
            "SELECT player_id, best_score FROM player_scores ORDER BY best_score DESC, player_id ASC"
        ).fetchall()
    return [PlayerScore(**row) for row in rows]


def check_database(db_path: Path) -> None:
    with closing(connect_database(db_path)) as connection:
        connection.execute(
            """
            SELECT (SELECT player_id FROM player_scores LIMIT 1),
                   (SELECT request_id FROM score_requests LIMIT 1),
                   (SELECT sequence FROM outbox LIMIT 1)
            """
        ).fetchone()

from datetime import datetime, timezone

from .models import OutboxEvent


def get_send_progress(db_path: Path, peer_id: str) -> int:
    """返回已确认到对端的最大 sequence；从未发送返回 0。"""
    with closing(connect_database(db_path)) as connection:
        row = connection.execute(
            "SELECT last_sequence FROM replication_progress WHERE peer_id = ?",
            (peer_id,),
        ).fetchone()
    return row["last_sequence"] if row is not None else 0


def read_outbox_batch(
    db_path: Path, after_sequence: int, limit: int
) -> list[OutboxEvent]:
    """按 sequence 升序读一批待发事件；读完立即关闭连接，网络请求不在事务内。"""
    with closing(connect_database(db_path)) as connection:
        rows = connection.execute(
            """
            SELECT event_id, request_id, player_id, score, source_node_id
            FROM outbox
            WHERE sequence > ?
            ORDER BY sequence ASC
            LIMIT ?
            """,
            (after_sequence, limit),
        ).fetchall()
    return [OutboxEvent(**dict(row)) for row in rows]


def get_outbox_sequence(db_path: Path, event_id: str) -> int | None:
    """把 event_id 映射回源库 sequence，供发送端推进游标。"""
    with closing(connect_database(db_path)) as connection:
        row = connection.execute(
            "SELECT sequence FROM outbox WHERE event_id = ?", (event_id,)
        ).fetchone()
    return row["sequence"] if row is not None else None


def advance_send_progress(db_path: Path, peer_id: str, sequence: int) -> None:
    """仅在对端确认后调用；WHERE 保证游标单调不回退。"""
    with closing(connect_database(db_path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            """
            INSERT INTO replication_progress (peer_id, last_sequence, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT (peer_id) DO UPDATE
                SET last_sequence = excluded.last_sequence,
                    updated_at = excluded.updated_at
                WHERE excluded.last_sequence > replication_progress.last_sequence
            """,
            (peer_id, sequence, datetime.now(timezone.utc).isoformat()),
        )


def receive_events(db_path: Path, events: list[OutboxEvent]) -> int:
    """接收端整批单事务：按 event_id 去重 + 用 merge_best_score 合并。

    任一步失败整体回滚，发送端保留重试机会。
    已接收事件直接计入 accepted，保证重放幂等。
    """
    with closing(connect_database(db_path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        accepted = 0
        now = datetime.now(timezone.utc).isoformat()
        for event in events:
            already = connection.execute(
                "SELECT 1 FROM received_events WHERE event_id = ?",
                (event.event_id,),
            ).fetchone()
            if already is not None:
                accepted += 1
                continue

            connection.execute(
                """
                INSERT INTO received_events
                    (event_id, source_node_id, request_id, player_id, score, received_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    event.event_id,
                    event.source_node_id,
                    event.request_id,
                    event.player_id,
                    event.score,
                    now,
                ),
            )
            # 直接合并最高分，不经过 submit_score，避免回写本地 outbox 形成环
            merge_best_score(connection, event.player_id, event.score)
            accepted += 1
        return accepted
