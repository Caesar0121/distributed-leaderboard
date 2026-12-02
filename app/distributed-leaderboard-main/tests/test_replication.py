import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from app import database, replication
from app.main import create_app
from app.models import OutboxEvent, ReplicationBatch, ReplicationAck, ScoreSubmission

@pytest.fixture()
def node_a(tmp_path: Path) -> Path:
    db = tmp_path / "a.sqlite3"
    database.initialize_database(db)
    return db


@pytest.fixture()
def node_b(tmp_path: Path) -> Path:
    db = tmp_path / "b.sqlite3"
    database.initialize_database(db)
    return db


def _submit(db: Path, request_id: str, player_id: str, score: int, node: str = "node-a") -> None:
    database.submit_score(
        db, ScoreSubmission(request_id=request_id, player_id=player_id, score=score), node
    )


def _batch(db: Path, limit: int = 100) -> list[OutboxEvent]:
    return database.read_outbox_batch(db, 0, limit)


def test_receive_is_idempotent(node_a: Path, node_b: Path) -> None:
    _submit(node_a, "r1", "p1", 100)
    batch = _batch(node_a)

    assert database.receive_events(node_b, batch) == 1
    assert database.receive_events(node_b, batch) == 1  # 重放：仍算 accepted，但不重复合并

    with closing(database.connect_database(node_b)) as conn:
        rows = conn.execute("SELECT COUNT(*) FROM received_events").fetchone()[0]
        best = conn.execute(
            "SELECT best_score FROM player_scores WHERE player_id = 'p1'"
        ).fetchone()[0]
    assert rows == 1
    assert best == 100


def test_receive_high_then_low_then_high_keeps_best(node_a: Path, node_b: Path) -> None:
    _submit(node_a, "hi", "p1", 500)
    _submit(node_a, "lo", "p1", 300)
    high, low = _batch(node_a)
    assert high.score == 500 and low.score == 300

    database.receive_events(node_b, [high])
    database.receive_events(node_b, [low])
    database.receive_events(node_b, [high])  # 重放高分

    assert database.get_player_score(node_b, "p1").best_score == 500


def test_low_then_high_keeps_best(node_a: Path, node_b: Path) -> None:
    _submit(node_a, "lo", "p1", 100)
    _submit(node_a, "hi", "p1", 900)
    low, high = _batch(node_a)

    database.receive_events(node_b, [low, high])
    assert database.get_player_score(node_b, "p1").best_score == 900


def test_send_progress_never_regresses(node_a: Path) -> None:
    _submit(node_a, "r1", "p1", 10)
    _submit(node_a, "r2", "p1", 20)
    assert database.get_send_progress(node_a, "node-b") == 0

    database.advance_send_progress(node_a, "node-b", 2)
    database.advance_send_progress(node_a, "node-b", 1)  # 试图回退
    assert database.get_send_progress(node_a, "node-b") == 2


def test_push_failure_keeps_events_and_retries(node_a: Path, monkeypatch) -> None:
    _submit(node_a, "r1", "p1", 42)

    calls = {"n": 0}

    def failing_send(peer_url, batch):
        calls["n"] += 1
        raise httpx.ConnectError("offline")

    import httpx
    monkeypatch.setattr(replication, "_send_batch", failing_send)

    result = replication.push_once(node_a, "node-b", "http://unreachable")
    assert result.committed is False
    assert database.get_send_progress(node_a, "node-b") == 0
    assert len(_batch(node_a)) == 1  # 失败事件保留


def test_end_to_end_two_nodes(tmp_path: Path, monkeypatch) -> None:
    import httpx
    from fastapi.testclient import TestClient

    db_a = tmp_path / "a.sqlite3"
    db_b = tmp_path / "b.sqlite3"
    app_a = create_app(db_path=db_a, node_id="node-a")
    app_b = create_app(db_path=db_b, node_id="node-b")

    with TestClient(app_a) as ca, TestClient(app_b) as cb:
        # 把发送端网络请求直接打到 B 的 TestClient 上
        def fake_send(peer_url, batch):
            resp = cb.post(
                "/replication/events",
                json=ReplicationBatch(events=batch).model_dump(),
            )
            resp.raise_for_status()
            return ReplicationAck.model_validate(resp.json())

        monkeypatch.setattr(replication, "_send_batch", fake_send)

        ca.post("/scores", json={"request_id": "r1", "player_id": "p1", "score": 800})
        sent = replication.drain_outbox(db_a, "node-b", "http://ignored")
        assert sent == 1

        assert cb.get("/scores/p1").json()["best_score"] == 800
        assert cb.get("/leaderboard").json()["entries"][0]["player_id"] == "p1"

        # 本地继续提交更高分，B 端复制后拿到新高分
        ca.post("/scores", json={"request_id": "r2", "player_id": "p1", "score": 950})
        replication.drain_outbox(db_a, "node-b", "http://ignored")
        assert cb.get("/scores/p1").json()["best_score"] == 950

        # 重复推送同一批（断网恢复后重放）不改变 B 端状态
        replication.drain_outbox(db_a, "node-b", "http://ignored")
        with closing(database.connect_database(db_b)) as conn:
            assert conn.execute("SELECT COUNT(*) FROM received_events").fetchone()[0] == 2