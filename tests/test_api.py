import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier
from urllib.parse import quote
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from app.database import connect_database, merge_best_score
from app.main import create_app


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "leaderboard.sqlite3"


@pytest.fixture
def client(db_path):
    with TestClient(create_app(db_path)) as test_client:
        yield test_client


def submit(client, request_id, score, player_id="alice"):
    return client.post(
        "/scores", json={"request_id": request_id, "player_id": player_id, "score": score}
    )


def test_first_score_creates_player(client):
    assert client.get("/leaderboard").json() == {"entries": []}
    response = submit(client, "first", 0)

    assert response.status_code == 200
    assert response.json() == {
        "request_id": "first", "player_id": "alice", "score": 0, "best_score": 0, "improved": True
    }
    assert client.get("/scores/alice").json() == {"player_id": "alice", "best_score": 0}


@pytest.mark.parametrize(("score", "best_score", "improved"), [
    (1_000_000_000, 1_000_000_000, True), (20, 50, False), (50, 50, False),
])
def test_later_score_keeps_maximum(client, score, best_score, improved):
    assert submit(client, "first", 50).status_code == 200

    response = submit(client, "second", score)

    assert response.status_code == 200
    assert response.json() == {
        "request_id": "second", "player_id": "alice", "score": score,
        "best_score": best_score, "improved": improved,
    }
    assert client.get("/scores/alice").json()["best_score"] == best_score


def test_retry_returns_original_result_after_later_improvement(client):
    original = submit(client, "same-id", 10)
    assert original.status_code == 200
    assert submit(client, "different-id", 50).status_code == 200

    replay = submit(client, "same-id", 10)

    assert replay.status_code == 200
    assert replay.json() == original.json()
    assert client.get("/scores/alice").json()["best_score"] == 50


@pytest.mark.parametrize(("player_id", "score"), [("alice", 99), ("bob", 50)])
def test_request_id_conflict_keeps_state(client, player_id, score):
    assert submit(client, "same-id", 50).status_code == 200

    response = submit(client, "same-id", score, player_id)

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "request_id_conflict"
    assert client.get("/leaderboard").json() == {
        "entries": [{"player_id": "alice", "best_score": 50, "rank": 1}]
    }


def test_concurrent_submissions_keep_higher_score(client):
    start = Barrier(2, timeout=5)

    def submit_concurrently(score):
        start.wait()
        return submit(client, f"request-{score}", score)

    with ThreadPoolExecutor(max_workers=2) as executor:
        lower, higher = list(executor.map(submit_concurrently, (12, 80)))

    assert lower.status_code == higher.status_code == 200
    assert higher.json()["improved"] is True
    assert client.get("/scores/alice").json()["best_score"] == 80


def test_leaderboard_assigns_consecutive_ranks_sorted_by_score_then_player_id(client):
    for player, score in [("zeta", 20), ("bob", 80), ("alice", 80), ("zulu", 100)]:
        assert submit(client, f"req-{player}", score, player).status_code == 200

    response = client.get("/leaderboard")

    assert response.status_code == 200
    assert response.json()["entries"] == [
        {"player_id": "zulu", "best_score": 100, "rank": 1},
        {"player_id": "alice", "best_score": 80, "rank": 2},
        {"player_id": "bob", "best_score": 80, "rank": 3},
        {"player_id": "zeta", "best_score": 20, "rank": 4},
    ]


def test_leaderboard_recalculates_ranks_after_score_improves(client):
    assert submit(client, "req-alice", 100, "alice").status_code == 200
    assert submit(client, "req-bob", 80, "bob").status_code == 200
    assert client.get("/leaderboard").json()["entries"] == [
        {"player_id": "alice", "best_score": 100, "rank": 1},
        {"player_id": "bob", "best_score": 80, "rank": 2},
    ]

    assert submit(client, "req-bob-higher", 110, "bob").status_code == 200

    assert client.get("/leaderboard").json()["entries"] == [
        {"player_id": "bob", "best_score": 110, "rank": 1},
        {"player_id": "alice", "best_score": 100, "rank": 2},
    ]


@pytest.mark.parametrize(("field", "value"), [
    ("score", -1), ("score", 1_000_000_001), ("score", True), ("score", False),
    ("score", "10"), ("score", 10.0), ("score", None),
    ("player_id", ""), ("player_id", "a" * 65), ("player_id", 12),
    ("request_id", ""), ("request_id", "r" * 65), ("request_id", 12),
    ("extra", "unexpected"),
])
def test_invalid_submission_is_rejected(client, field, value):
    payload = {"request_id": "invalid", "player_id": "alice", "score": 10}
    payload[field] = value

    response = client.post("/scores", json=payload)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert response.json()["error"]["issues"][0]["location"] == ["body", field]
    assert client.get("/leaderboard").json() == {"entries": []}


def test_missing_score_and_malformed_json(client):
    missing = client.post("/scores", json={"request_id": "test", "player_id": "alice"})
    malformed = client.post("/scores", content="{", headers={"Content-Type": "application/json"})

    assert missing.status_code == malformed.status_code == 422
    assert missing.json()["error"]["issues"][0]["location"] == ["body", "score"]
    assert malformed.json()["error"]["code"] == "validation_error"


def test_invalid_json_encoding_has_standard_error_response(client):
    response = client.post("/scores", content=b"\xff", headers={"Content-Type": "application/json"})

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "bad_request"


def test_player_lookup_handles_url_encoding_and_id_limits(client):
    player_id = "玩家/\n" + "a" * 60
    assert submit(client, "r" * 64, 15, player_id).status_code == 200

    response = client.get(f"/scores/{quote(player_id, safe='')}")
    missing = client.get("/scores/unknown")

    assert response.status_code == 200
    assert response.json() == {"player_id": player_id, "best_score": 15}
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "player_not_found"
    for invalid_id in ("", "a" * 65):
        invalid = client.get(f"/scores/{invalid_id}")
        assert invalid.status_code == 422
        assert invalid.json()["error"]["issues"][0]["location"] == ["path", "player_id"]


def test_scores_and_request_ids_survive_application_restart(db_path, monkeypatch):
    monkeypatch.setenv("LEADERBOARD_DB_PATH", str(db_path))
    with TestClient(create_app()) as first_app:
        original = submit(first_app, "persistent", 42)
        assert original.status_code == 200

    assert db_path.is_file()
    with TestClient(create_app()) as restarted_app:
        assert restarted_app.get("/scores/alice").json() == {"player_id": "alice", "best_score": 42}
        replay = submit(restarted_app, "persistent", 42)
        assert replay.status_code == 200
        assert replay.json() == original.json()
        assert submit(restarted_app, "persistent", 43).status_code == 409


def test_health_checks_database(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_swagger_docs_serve_assets_locally(client):
    docs = client.get("/docs")
    assert docs.status_code == 200
    assert "url: '/openapi.json'" in docs.text
    schema = client.get("/openapi.json")
    assert schema.status_code == 200
    assert {
        "/scores", "/leaderboard", "/scores/{player_id}", "/health", "/replication/events",
        "/kv/{key}", "/kv/{key}/cas", "/migration/head", "/migration/players",
        "/migration/changes", "/migration/status",
    } == set(schema.json()["paths"])
    for filename in ("swagger-ui-bundle.js", "swagger-ui.css"):
        path = f"/docs/assets/{filename}"
        assert f'"{path}"' in docs.text
        assert client.get(path).status_code == 200


def test_health_returns_503_when_required_table_is_unavailable(client, db_path):
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("DROP TABLE outbox")

    response = client.get("/health")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "database_unavailable"


def test_outbox_records_only_new_best_scores_and_survives_restart(db_path, monkeypatch):
    monkeypatch.setenv("LEADERBOARD_NODE_ID", "test-node")
    with TestClient(create_app(db_path)) as client:
        for request_id, score in [("first", 10), ("lower", 8), ("equal", 10), ("higher", 50)]:
            assert submit(client, request_id, score).status_code == 200

    with TestClient(create_app(db_path)) as restarted_app:
        for request_id, score in [("first", 10), ("lower", 8), ("higher", 50)]:
            assert submit(restarted_app, request_id, score).status_code == 200
        assert submit(restarted_app, "first", 99).status_code == 409

    with closing(sqlite3.connect(db_path)) as conn:
        events = conn.execute(
            "SELECT event_id, request_id, player_id, score, source_node_id FROM outbox ORDER BY sequence"
        ).fetchall()
    assert [event[1:] for event in events] == [
        ("first", "alice", 10, "test-node"), ("higher", "alice", 50, "test-node")
    ]
    assert len({UUID(event[0]) for event in events}) == 2


def test_concurrent_retries_create_one_request_and_event(client, db_path):
    start = Barrier(2, timeout=5)

    def submit_concurrently():
        start.wait()
        return submit(client, "same-id", 80)

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(submit_concurrently)
        second = executor.submit(submit_concurrently)
        first_response, second_response = first.result(timeout=15), second.result(timeout=15)

    assert first_response.status_code == second_response.status_code == 200
    assert first_response.json() == second_response.json()
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM score_requests").fetchone() == (1,)
        assert conn.execute("SELECT COUNT(*) FROM outbox").fetchone() == (1,)


@pytest.mark.parametrize("existing_player", [False, True])
def test_outbox_failure_rolls_back_score_and_request(client, db_path, existing_player):
    if existing_player:
        assert submit(client, "previous", 10).status_code == 200

    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("""
            CREATE TRIGGER fail_outbox_insert BEFORE INSERT ON outbox
            BEGIN
                SELECT RAISE(ABORT, 'simulated outbox failure');
            END
        """)

    rejected = submit(client, "will-retry", 80)

    assert rejected.status_code == 503
    assert rejected.json()["error"]["code"] == "database_unavailable"
    with closing(sqlite3.connect(db_path)) as conn:
        expected_scores = [(10,)] if existing_player else []
        expected_requests = [("previous",)] if existing_player else []
        assert conn.execute("SELECT best_score FROM player_scores").fetchall() == expected_scores
        assert conn.execute("SELECT request_id FROM score_requests").fetchall() == expected_requests
        assert conn.execute("SELECT request_id FROM outbox").fetchall() == expected_requests
        conn.execute("DROP TRIGGER fail_outbox_insert")

    retried = submit(client, "will-retry", 80)
    assert retried.status_code == 200
    assert retried.json()["improved"] is True
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT score FROM outbox WHERE request_id = 'will-retry'").fetchall() == [(80,)]


def test_reusable_merge_is_order_independent_and_does_not_emit_local_events(client, db_path):
    with closing(connect_database(db_path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        assert merge_best_score(conn, "remote-player", 70) == (70, True)
        assert merge_best_score(conn, "remote-player", 50) == (70, False)
        assert merge_best_score(conn, "remote-player", 70) == (70, False)
        assert merge_best_score(conn, "remote-player", 100) == (100, True)

    assert client.get("/scores/remote-player").json() == {"player_id": "remote-player", "best_score": 100}
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM score_requests").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM outbox").fetchone() == (0,)
