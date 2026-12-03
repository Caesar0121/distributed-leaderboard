from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Barrier
from time import monotonic, sleep
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest


def eventually(evidence, step, expected, read, timeout=10):
    deadline = monotonic() + timeout
    actual = read()
    while actual != expected and monotonic() < deadline:
        sleep(0.05)
        actual = read()
    evidence.check(step, expected, actual)


def progress(node, peer):
    return node.query(
        "SELECT last_sequence, updated_at FROM replication_progress WHERE peer_id = ?", (peer,),
    )


def sequence(node, peer):
    rows = progress(node, peer)
    return rows[0]["last_sequence"] if rows else 0


@pytest.fixture
def pair(start_node, fault_proxy):
    def start(clock_marker=None):
        to_b = fault_proxy("a-to-b")
        to_a = fault_proxy("b-to-a")
        a = start_node(
            "node-a", clock_marker=clock_marker, LEADERBOARD_PEER_ID="node-b",
            LEADERBOARD_PEER_URL=to_b.address, LEADERBOARD_REPLICATION_INTERVAL="0.12",
        )
        b = start_node(
            "node-b", LEADERBOARD_PEER_ID="node-a",
            LEADERBOARD_PEER_URL=to_a.address, LEADERBOARD_REPLICATION_INTERVAL="0.12",
        )
        to_b.target, to_a.target = b.address, a.address
        return a, b, to_b, to_a

    return start


def test_replica_crash_while_peer_keeps_writing(pair, evidence):
    a, b, to_b, _ = pair()
    evidence.check("initial write acknowledged", 200, a.submit("before-crash", "p1", 80)[0])
    eventually(evidence, "B acknowledged first event", 1, lambda: sequence(a, "node-b"))
    evidence.check("B initial view", {"p1": 80}, b.scores())

    b.stop()
    with pytest.raises(httpx2.TransportError):
        b.request("GET", "/health")
    evidence.record("replica_unreachable", node="node-b")
    evidence.check("A accepts write with B down", 200, a.submit("during-crash", "p1", 95)[0])
    pending_id = a.outbox(after=1)[0]["event_id"]
    eventually(evidence, "sender attempted pending event while B is down", True, lambda: any(
        pending_id in request["event_ids"] for request in to_b.received
    ))
    evidence.check("cursor while B is down", 1, sequence(a, "node-b"))

    b.start()
    to_b.target = b.address
    eventually(evidence, "cursor advances after automatic recovery", 2, lambda: sequence(a, "node-b"))
    evidence.check("B catches up after restarting", {"p1": 95}, b.scores())


def test_bilateral_partition_with_three_deliveries(pair, evidence):
    a, b, to_b, to_a = pair()
    evidence.check("baseline write", 200, a.submit("baseline", "shared", 10)[0])
    eventually(evidence, "baseline replicated", 1, lambda: sequence(a, "node-b"))

    to_b.block = to_a.block = lambda _path, _body: True
    evidence.record("bidirectional_partition_enabled", links=["a-to-b", "b-to-a"])
    evidence.check("A writes during partition", 200, a.submit("a-partition", "shared", 70)[0])
    evidence.check("B writes during partition", 200, b.submit("b-partition", "shared", 90)[0])
    (event_a,) = a.outbox(after=1)
    (event_b,) = b.outbox()
    for relay, event in [(to_b, event_a), (to_a, event_b)]:
        eventually(evidence, f"{relay.label} attempted event while blocked", True, lambda: any(
            event["event_id"] in request["event_ids"] for request in relay.received
        ))
    evidence.check("A local view during partition", {"shared": 70}, a.scores())
    evidence.check("B local view during partition", {"shared": 90}, b.scores())
    evidence.check("both send cursors while partitioned", [1, 0], [sequence(a, "node-b"), sequence(b, "node-a")])

    to_b.repetitions = to_a.repetitions = 3
    to_b.block = to_a.block = lambda _path, _body: False
    evidence.record("bidirectional_partition_released")
    eventually(evidence, "both send cursors after recovery", [2, 1], lambda: [
        sequence(a, "node-b"), sequence(b, "node-a"),
    ])
    for relay, event, receiver in [(to_b, event_a, b), (to_a, event_b, a)]:
        deliveries = [
            frame["status"] for frame in relay.forwarded if event["event_id"] in frame["event_ids"]
        ]
        evidence.check(f"{relay.label} repeated delivery status", [200, 200, 200], deliveries)
        evidence.check(f"{receiver.name} stored event ID once", [{"count": 1}], receiver.query(
            "SELECT COUNT(*) AS count FROM received_events WHERE event_id = ?", (event["event_id"],),
        ))
    evidence.check("both sides converge to the high score", [{"shared": 90}] * 2, [a.scores(), b.scores()])


def test_message_arrives_out_of_order_after_ten_seconds(start_node, fault_proxy, evidence):
    a, b = start_node("node-a"), start_node("node-b")
    relay = fault_proxy("delay-old-event")
    relay.target = b.address
    for request_id, score in [("older", 30), ("newer", 85)]:
        evidence.check(f"source writes {request_id}", 200, a.submit(request_id, "p1", score)[0])
    older, newer = a.outbox()
    relay.delay = lambda _path, payload: 10 if payload["events"][0]["event_id"] == older["event_id"] else 0

    def send(event):
        payload = {key: value for key, value in event.items() if key != "sequence"}
        with httpx2.Client(timeout=17, trust_env=False) as client:
            reply = client.post(relay.address + "/replication/events", json={"events": [payload]})
        reply.raise_for_status()
        return reply.json()

    with ThreadPoolExecutor(max_workers=2) as pool:
        started = monotonic()
        pending = pool.submit(send, older)
        eventually(evidence, "delayed request entered relay", True, lambda: bool(relay.received))
        evidence.check("newer event acknowledged first", {"accepted": 1}, send(newer))
        evidence.check("B shows new score before older event arrives", {"p1": 85}, b.scores())
        evidence.check("older reply is still delayed", False, pending.done())
        evidence.check("older event was eventually acknowledged", {"accepted": 1}, pending.result(timeout=17))
    elapsed = monotonic() - started
    evidence.record("delayed_request_elapsed", seconds=round(elapsed, 3))
    evidence.check("elapsed at least ten seconds", True, elapsed >= 10)
    evidence.check("observed delivery order", [[newer["event_id"]], [older["event_id"]]], [
        frame["event_ids"] for frame in relay.forwarded
    ])
    evidence.check("B keeps max after out-of-order delivery", {"p1": 85}, b.scores())


def test_sender_restart_recovers_progress_and_pending_events(pair, evidence):
    a, b, to_b, to_a = pair()
    evidence.check("first committed local request", 200, a.submit("before", "p1", 40)[0])
    eventually(evidence, "first cursor persisted", 1, lambda: sequence(a, "node-b"))
    to_b.block = lambda _path, _body: True
    original = a.submit("pending", "p1", 88)
    evidence.check("local request committed while link was blocked", 200, original[0])
    before = a.outbox()
    a.stop()
    a.start()
    to_a.target = a.address

    evidence.check("replication cursor recovered from disk", 1, sequence(a, "node-b"))
    evidence.check("score recovered from disk", {"p1": 88}, a.scores())
    evidence.check("idempotent response recovered from disk", original, a.submit("pending", "p1", 88))
    evidence.check("same outgoing events after restart", before, a.outbox())
    to_b.block = lambda _path, _body: False
    eventually(evidence, "pending event sent after restart", 2, lambda: sequence(a, "node-b"))
    evidence.check("B catches up", {"p1": 88}, b.scores())


def test_new_node_resumes_after_crash_halfway_through_migration(start_node, fault_proxy, evidence):
    source = start_node("node-a", LEADERBOARD_MIGRATION_EXPORT="1")
    for index, player in enumerate(("b", "d", "f", "h"), start=1):
        evidence.check(f"seed player {player}", 200, source.submit("seed-" + player, player, index * 10)[0])
    relay = fault_proxy("migration-source")
    relay.target = source.address

    def after_player(path):
        return parse_qs(urlsplit(path).query).get("after", [""])[0]

    relay.block = lambda path, _payload: path.startswith("/migration/players?") and after_player(path) == "d"
    joined = start_node(
        "node-new", LEADERBOARD_MIGRATION_SOURCE=relay.address,
        LEADERBOARD_MIGRATION_PAGE_SIZE="2", LEADERBOARD_MIGRATION_INTERVAL="0.12",
    )
    checkpoint = {"phase": "scan", "after_player": "d", "sequence": 4}
    eventually(evidence, "new node checkpoint at halfway point", checkpoint, lambda: joined.request(
        "GET", "/migration/status",
    )[1])
    evidence.check("halfway destination contains two of four source players", {"b": 10, "d": 20}, joined.scores())
    joined.stop()
    evidence.check("source accepts new key behind scan cursor", 200, source.submit("new-a", "a", 35)[0])
    evidence.check("source accepts update to scanned key", 200, source.submit("raise-d", "d", 60)[0])

    first_after_restart = len(relay.received)
    relay.block = lambda _path, _payload: False
    joined.start()
    eventually(evidence, "destination catches up through durable change 6", {
        "phase": "tail", "after_player": "h", "sequence": 6,
    }, lambda: joined.request("GET", "/migration/status")[1])
    resumed = relay.received[first_after_restart:]
    evidence.check("resumed scan begins beyond committed player d", "d", after_player(resumed[0]["path"]))
    evidence.check("interrupted migration yields complete, current copy", source.scores(), joined.scores())
    evidence.check("destination preserved late keys and updates", {
        "a": 35, "b": 10, "d": 60, "f": 30, "h": 40,
    }, joined.scores())


def test_hot_key_half_of_requests_is_split_between_real_nodes(start_node, evidence):
    a, b = start_node("node-a"), start_node("node-b")
    gateway = start_node(
        "gateway", application="app.gateway:app",
        LEADERBOARD_SHARD_NODES=f"{a.address},{b.address}", LEADERBOARD_HOT_PLAYERS="viral",
    )
    requests = [
        (f"hot-{index}", "viral", 100 + index)
        for index in range(40)
    ] + [
        (f"cold-{index}", f"player-{index}", index)
        for index in range(40)
    ]
    with ThreadPoolExecutor(max_workers=8) as pool:
        replies = list(pool.map(lambda submission: gateway.submit(*submission), requests))
    evidence.check("all requests succeed", {200: 80}, {200: sum(status == 200 for status, _ in replies)})
    counts = [
        node.query("SELECT COUNT(*) AS count FROM score_requests WHERE player_id = 'viral'")[0]["count"]
        for node in (a, b)
    ]
    evidence.record("hot_shard_counts", total=len(requests), hot=sum(counts), shards=counts)
    evidence.check("hot player constitutes 50 percent of traffic", 40, sum(counts))
    evidence.check("both databases received hot player requests", True, min(counts) > 0)
    evidence.check("gateway aggregates shard max", [200, {"player_id": "viral", "best_score": 139}],
                   gateway.request("GET", "/scores/viral"))
    status, board = gateway.request("GET", "/leaderboard")
    evidence.check("gateway leaderboard first entry", [200, {"player_id": "viral", "best_score": 139, "rank": 1}],
                   [status, board["entries"][0]])
    evidence.check("gateway leaderboard counts each player once", 41, len(board["entries"]))
    evidence.check("retry reaches the original hot shard", replies[0], gateway.submit(*requests[0]))


def test_two_clients_race_on_the_same_cas_version(start_node, evidence):
    owner = start_node("node-a", LEADERBOARD_CAS_OWNER_ID="node-a")
    follower = start_node("node-b", LEADERBOARD_CAS_OWNER_ID="node-a")
    route = "/kv/room/cas"
    evidence.check("non-owner refuses independent CAS", 503, follower.request(
        "POST", route, json={"expected_version": 0, "value": "follower"},
    )[0])
    evidence.check("CAS initialization", [200, {"key": "room", "value": "initial", "version": 1}],
                   owner.request("POST", route, json={"expected_version": 0, "value": "initial"}))
    start = Barrier(2, timeout=5)

    def update(value):
        with httpx2.Client(timeout=8, trust_env=False) as client:
            initial = client.get(owner.address + "/kv/room").raise_for_status().json()
            start.wait()
            response = client.post(owner.address + route, json={"expected_version": initial["version"], "value": value})
        evidence.record("cas_result", client=value, expected_version=initial["version"],
                        status=response.status_code, body=response.json())
        return response.status_code, response.json()

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(update, ("client-a", "client-b")))
    evidence.check("exactly one concurrent CAS succeeds", [200, 409], sorted(status for status, _ in outcomes))
    winner = next(body for status, body in outcomes if status == 200)
    loser_view = next(body for status, body in outcomes if status == 409)
    evidence.check("winner increments the version once", 2, winner["version"])
    evidence.check("loser sees the winning value and version", winner, loser_view)
    owner.stop()
    owner.start()
    evidence.check("CAS value and version persist", [200, winner], owner.request("GET", "/kv/room"))


def test_wall_clock_moves_back_one_minute(pair, tmp_path, evidence):
    marker = tmp_path / "wall-clock-minus-60"
    a, b, _, _ = pair(clock_marker=marker)
    evidence.check("score before wall clock moves back", 200, a.submit("before", "p1", 70)[0])
    eventually(evidence, "first replication acknowledged", 1, lambda: sequence(a, "node-b"))
    before = progress(a, "node-b")[0]
    marker.touch()
    evidence.record("wall_clock_offset_injected", process="node-a", seconds=-60)
    evidence.check("score accepted with shifted wall clock", 200, a.submit("after", "p1", 92)[0])
    eventually(evidence, "replication cursor advances despite clock rollback", 2, lambda: sequence(a, "node-b"))
    after = progress(a, "node-b")[0]
    rollback = (datetime.fromisoformat(before["updated_at"]) - datetime.fromisoformat(after["updated_at"])).total_seconds()
    evidence.record("wall_clock_observed", before=before, after=after, rollback_seconds=round(rollback, 3))
    evidence.check("observed timestamps moved back around one minute", True, 55 <= rollback <= 62)
    evidence.check("remote maximum still converged", {"p1": 92}, b.scores())


def test_response_dropped_after_sqlite_commit(start_node, fault_proxy, evidence):
    node = start_node("node-a")
    relay = fault_proxy("client-to-a")
    relay.target = node.address
    relay.drop_response = True
    payload = {"player_id": "alice", "request_id": "lost-response", "score": 73}
    with httpx2.Client(timeout=5, trust_env=False) as client:
        with pytest.raises(httpx2.TransportError):
            client.post(relay.address + "/scores", json=payload)
        evidence.check("server committed and returned success before loss", [200], [
            frame["status"] for frame in relay.forwarded
        ])
        evidence.check("score already durable before client retry", [{"score": 73}], node.query(
            "SELECT score FROM score_requests WHERE request_id = 'lost-response'",
        ))
        first_events = node.outbox()
        relay.drop_response = False
        reply = client.post(relay.address + "/scores", json=payload)
    evidence.check("retry returns original result", [200, {**payload, "best_score": 73, "improved": True}],
                   [reply.status_code, reply.json()])
    evidence.check("outbox event not duplicated", first_events, node.outbox())
    evidence.check("exactly one outbox event", 1, len(first_events))
