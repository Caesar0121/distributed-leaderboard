from contextlib import closing

import httpx2
import pytest

from app.database import connect_database


def test_client_retry_and_conflict(start_node, evidence):
    node = start_node("node-a")
    original = node.submit("first", "alice", 40)
    evidence.check(
        "initial request",
        [200, {"request_id": "first", "player_id": "alice", "score": 40, "best_score": 40, "improved": True}],
        original,
    )
    evidence.check("later improvement accepted", 200, node.submit("higher", "alice", 80)[0])
    evidence.check("retry returns first response", original, node.submit("first", "alice", 40))

    status, body = node.submit("first", "alice", 99)
    evidence.check(
        "reused ID with different score", [409, "request_id_conflict"], [status, body["error"]["code"]],
    )
    evidence.check("best score after retry and conflict", {"alice": 80}, node.scores())
    evidence.check(
        "outbox after retry and conflict", ["first", "higher"],
        [event["request_id"] for event in node.outbox()],
    )


def test_process_kill_and_restart(start_node, evidence):
    node = start_node("node-a")
    original = node.submit("persistent", "alice", 72)
    evidence.check("write acknowledged before process kill", 200, original[0])
    events_before = node.outbox()
    evidence.check("one outgoing event before process kill", 1, len(events_before))

    node.stop()
    with pytest.raises(httpx2.TransportError) as error:
        node.request("GET", "/health")
    evidence.record("http_unavailable_after_process_kill", node=node.name, error=type(error.value).__name__)
    node.start()

    evidence.check("scores after process restart", {"alice": 72}, node.scores())
    evidence.check("request replay after process restart", original, node.submit("persistent", "alice", 72))
    evidence.check("same outbox events after restart and retry", events_before, node.outbox())


def test_outbox_write_failure_and_retry(start_node, evidence):
    node = start_node("node-a")
    evidence.check("baseline write accepted", 200, node.submit("baseline", "alice", 30)[0])
    events_before = node.outbox()

    with closing(connect_database(node.db_path)) as connection:
        connection.execute("""
            CREATE TRIGGER fault_lab_fail_outbox BEFORE INSERT ON outbox
            WHEN NEW.request_id = 'will-retry'
            BEGIN
                SELECT RAISE(ABORT, 'fault lab: injected outbox insert failure');
            END
        """)
        evidence.record("sqlite_trigger_enabled", table="outbox", request_id="will-retry")
        try:
            status, body = node.submit("will-retry", "alice", 88)
            evidence.check(
                "injected write fails", [503, "database_unavailable"], [status, body["error"]["code"]],
            )
            evidence.check("best score rolled back", {"alice": 30}, node.scores())
            request_rows = connection.execute(
                "SELECT request_id FROM score_requests WHERE request_id = 'will-retry'"
            ).fetchall()
            evidence.check("request record rolled back", 0, len(request_rows))
            evidence.check("no new outbox event after rollback", events_before, node.outbox())
        finally:
            connection.execute("DROP TRIGGER fault_lab_fail_outbox")
            evidence.record("sqlite_trigger_removed", table="outbox")

    evidence.check("retry succeeds with the same ID", 200, node.submit("will-retry", "alice", 88)[0])
    evidence.check("best score after successful retry", {"alice": 88}, node.scores())
    evidence.check(
        "exactly one event for the retried request", ["baseline", "will-retry"],
        [event["request_id"] for event in node.outbox()],
    )


def test_paused_replay_and_conflict_merge(start_node, evidence):
    node_a = start_node("node-a")
    node_b = start_node("node-b")
    evidence.check("baseline write accepted", 200, node_a.submit("baseline", "seed", 10)[0])
    [seed] = node_a.outbox()
    node_b.replay(seed)
    baseline = {"seed": 10}
    evidence.check("A before pause", baseline, node_a.scores())
    evidence.check("B before pause", baseline, node_b.scores())

    evidence.record("manual_replay_paused", directions=["A -> B", "B -> A"])
    for node, entries in [
        (node_a, [("alice", 55), ("shared", 70)]),
        (node_b, [("bob", 65), ("shared", 90)]),
    ]:
        for player_id, score in entries:
            request_id = f"{node.name}-{player_id}"
            evidence.check(
                f"local write during pause: {request_id}", 200, node.submit(request_id, player_id, score)[0],
            )
    evidence.check("A while replay is paused", {"seed": 10, "alice": 55, "shared": 70}, node_a.scores())
    evidence.check("B while replay is paused", {"seed": 10, "bob": 65, "shared": 90}, node_b.scores())

    events_a = node_a.outbox(after=seed["sequence"])
    events_b = node_b.outbox()
    evidence.record("manual_replay_resumed", directions=["A -> B", "B -> A"])
    for target, events in [(node_b, events_a), (node_a, events_b)]:
        for event in events:
            target.replay(event)

    expected = {"seed": 10, "alice": 55, "bob": 65, "shared": 90}
    evidence.check("A after replay and conflict merge", expected, node_a.scores())
    evidence.check("B after replay and conflict merge", expected, node_b.scores())
    evidence.check("replay does not create more A outbox events", events_a, node_a.outbox(after=seed["sequence"]))
    evidence.check("replay does not create more B outbox events", events_b, node_b.outbox())


def test_duplicate_and_out_of_order_replay(start_node, evidence):
    node_a = start_node("node-a")
    node_b = start_node("node-b")
    evidence.check("first event accepted", 200, node_a.submit("first", "alice", 30)[0])
    evidence.check("second event accepted", 200, node_a.submit("second", "alice", 85)[0])
    [older, newer] = node_a.outbox()
    evidence.check("source event order", ["first", "second"], [older["request_id"], newer["request_id"]])
    evidence.check("B before replay", {}, node_b.scores())

    for label, event, improved in [
        ("newer", newer, True), ("older", older, False), ("repeated newer", newer, False),
    ]:
        evidence.check(f"merge result for {label} event", [85, improved], node_b.replay(event))
        evidence.check(f"B after {label} event", {"alice": 85}, node_b.scores())
    evidence.check("received events do not enter B outbox", [], node_b.outbox())
