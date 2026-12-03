"""Bootstrap a new leaderboard replica with a resumable scan and a durable change feed."""

import asyncio
import logging
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Annotated, Literal

import httpx2
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field, TypeAdapter

from .database import connect_database, merge_best_score
from .models import PlayerScore

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/migration", tags=["migration"])
PageSize = Annotated[int, Field(ge=1, le=1000)]


class Change(PlayerScore):
    sequence: Annotated[int, Field(gt=0)]


class Progress(BaseModel):
    phase: Literal["scan", "tail"]
    after_player: str | None = None
    sequence: int


score_list = TypeAdapter(list[PlayerScore])
change_list = TypeAdapter(list[Change])


def export_database(request: Request) -> Path:
    if not request.app.state.migration_export:
        raise HTTPException(404, detail="Migration export is disabled")
    return request.app.state.db_path


@router.get("/head")
def change_head(request: Request) -> dict[str, int]:
    with closing(connect_database(export_database(request))) as connection:
        sequence = connection.execute(
            "SELECT COALESCE(MAX(sequence), 0) FROM leaderboard_changes"
        ).fetchone()[0]
    return {"sequence": sequence}


@router.get("/players")
def scan_players(
    request: Request,
    after: Annotated[str, Query(max_length=64)] = "",
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
) -> list[PlayerScore]:
    with closing(connect_database(export_database(request))) as connection:
        rows = connection.execute(
            """
            SELECT player_id, best_score FROM player_scores
            WHERE player_id > ?
            ORDER BY player_id LIMIT ?
            """,
            (after, limit),
        ).fetchall()
    return [PlayerScore(**row) for row in rows]


@router.get("/changes")
def read_changes(
    request: Request,
    after: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
) -> list[Change]:
    with closing(connect_database(export_database(request))) as connection:
        rows = connection.execute(
            """
            SELECT sequence, player_id, best_score FROM leaderboard_changes
            WHERE sequence > ? ORDER BY sequence LIMIT ?
            """,
            (after, limit),
        ).fetchall()
    return [Change(**row) for row in rows]


def read_progress(connection, source: str) -> Progress | None:
    row = connection.execute(
        "SELECT phase, after_player, sequence FROM migration_progress WHERE source = ?", (source,)
    ).fetchone()
    return Progress(**row) if row is not None else None


@router.get("/status")
def migration_status(request: Request) -> Progress | None:
    app = request.app.state
    with closing(connect_database(app.db_path)) as connection:
        return read_progress(connection, app.migration_source)


def save_start(db_path: Path, source: str, sequence: int) -> None:
    with closing(connect_database(db_path)) as connection, connection:
        connection.execute(
            "INSERT OR IGNORE INTO migration_progress (source, phase, sequence) VALUES (?, 'scan', ?)",
            (source, sequence),
        )


def apply_page(
    db_path: Path, source: str, previous: Progress, following: Progress, rows: list[PlayerScore],
) -> None:
    with closing(connect_database(db_path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        if read_progress(connection, source) != previous:
            return
        for row in rows:
            merge_best_score(connection, row.player_id, row.best_score)
        connection.execute(
            "UPDATE migration_progress SET phase = ?, after_player = ?, sequence = ? WHERE source = ?",
            (following.phase, following.after_player, following.sequence, source),
        )


def load_progress(db_path: Path, source: str) -> Progress | None:
    with closing(connect_database(db_path)) as connection:
        return read_progress(connection, source)


async def migrate_page(db_path: Path, source: str, page_size: int, client: httpx2.AsyncClient) -> bool:
    progress = await asyncio.to_thread(load_progress, db_path, source)
    if progress is None:
        head = await client.get(source + "/migration/head")
        sequence = head.raise_for_status().json()["sequence"]
        await asyncio.to_thread(save_start, db_path, source, sequence)
        return True

    if progress.phase == "scan":
        params = {"limit": page_size}
        if progress.after_player is not None:
            params["after"] = progress.after_player
        page = await client.get(source + "/migration/players", params=params)
        rows = score_list.validate_python(page.raise_for_status().json())
        following = progress.model_copy(update={
            "phase": "scan" if len(rows) == page_size else "tail",
            "after_player": rows[-1].player_id if rows else progress.after_player,
        })
        await asyncio.to_thread(apply_page, db_path, source, progress, following, rows)
        return True

    page = await client.get(source + "/migration/changes", params={"after": progress.sequence, "limit": page_size})
    changes = change_list.validate_python(page.raise_for_status().json())
    if changes:
        following = progress.model_copy(update={"sequence": changes[-1].sequence})
        await asyncio.to_thread(apply_page, db_path, source, progress, following, changes)
    return len(changes) == page_size


async def follow_source(db_path: Path, source: str, page_size: PageSize, interval: float) -> None:
    async with httpx2.AsyncClient(timeout=5.0, trust_env=False) as client:
        while True:
            try:
                if await migrate_page(db_path, source, page_size, client):
                    continue
            except (httpx2.HTTPError, ValueError, KeyError, sqlite3.Error) as error:
                logger.warning("Migration from %s will retry: %s", source, error)
            await asyncio.sleep(interval)
