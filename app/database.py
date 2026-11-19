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
