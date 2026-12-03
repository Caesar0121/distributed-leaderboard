import json
import os
import re
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock, Thread
from time import monotonic, sleep

import httpx2
import pytest

from app.database import connect_database, merge_best_score

ROOT = Path(__file__).resolve().parents[2]
SERVER_ADDRESS = re.compile(r"Uvicorn running on (http://127\.0\.0\.1:\d+)")


@pytest.fixture
def evidence(tmp_path, request):
    output = os.environ.get("LEADERBOARD_FAULT_EVIDENCE")
    directory = Path(output) / request.node.name if output else tmp_path / "evidence"
    directory.mkdir(parents=True)
    return Evidence(directory)


@pytest.fixture
def start_node(tmp_path, evidence):
    nodes = []
    with httpx2.Client(trust_env=False, timeout=10) as http:

        def start(name, *, application="app.main:app", clock_marker=None, **settings):
            node = Node(
                name, tmp_path / f"{name}.sqlite3", evidence, http,
                application=application, clock_marker=clock_marker, settings=settings,
            )
            nodes.append(node)
            node.start()
            return node

        try:
            yield start
        finally:
            for node in reversed(nodes):
                node.stop()


class Evidence:
    def __init__(self, directory):
        self.directory = directory
        self.lock = Lock()

    def record(self, step, **details):
        entry = {"utc": datetime.now(timezone.utc).isoformat(), "step": step, **details}
        with self.lock, (self.directory / "events.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def check(self, step, expected, actual):
        passed = expected == actual
        self.record(step, expected=expected, actual=actual, result="PASS" if passed else "FAIL")
        assert passed, f"{step}: expected {expected!r}, got {actual!r}"


class Node:
    def __init__(self, name, db_path, evidence, http, *, application, clock_marker, settings):
        self.name = name
        self.db_path = db_path
        self.evidence = evidence
        self.http = http
        self.application = application
        self.clock_marker = clock_marker
        self.settings = settings
        self.process = None
        self.address = None
        self.starts = 0

    def start(self):
        self.starts += 1
        log_path = self.evidence.directory / f"{self.name}-{self.starts}.log"
        env = {
            **{key: value for key, value in os.environ.items() if not key.startswith("LEADERBOARD_")},
            "LEADERBOARD_DB_PATH": str(self.db_path),
            "LEADERBOARD_NODE_ID": self.name,
            **self.settings,
        }
        launch = [sys.executable, "-m", "uvicorn"]
        if self.clock_marker is not None:
            launch = [
                sys.executable, "-c",
                "import runpy; runpy.run_path('tests/fault_lab/clock_node.py', run_name='__main__')",
                str(self.clock_marker),
            ]
        with log_path.open("wb") as log:
            self.process = subprocess.Popen(
                [
                    *launch, self.application,
                    "--host", "127.0.0.1", "--port", "0", "--no-use-colors",
                ],
                cwd=ROOT,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        deadline = monotonic() + 15
        while monotonic() < deadline and self.process.poll() is None:
            match = SERVER_ADDRESS.search(log_path.read_text(encoding="utf-8", errors="replace"))
            if match:
                self.address = match[1]
                self.evidence.record(
                    "process_started", node=self.name, launch=self.starts, pid=self.process.pid,
                    address=self.address, server_log=log_path.name,
                )
                response = self.request("GET", "/health")
                self.evidence.check(f"{self.name} health", [200, {"status": "ok"}], response)
                return
            sleep(0.05)
        server_log = log_path.read_text(encoding="utf-8", errors="replace")
        pytest.fail(f"{self.name} did not start. Server log:\n{server_log}")

    def stop(self):
        if self.process is not None and self.process.poll() is None:
            self.process.kill()
            exit_code = self.process.wait(timeout=10)
            self.evidence.record("process_killed", node=self.name, launch=self.starts, exit_code=exit_code)

    def request(self, method, route, **kwargs):
        response = self.http.request(method, self.address + route, **kwargs)
        try:
            body = response.json()
        except ValueError:
            body = response.text
        self.evidence.record(
            "http", node=self.name, method=method, path=route,
            payload=kwargs.get("json"), status=response.status_code, body=body,
        )
        return [response.status_code, body]

    def submit(self, request_id, player_id, score):
        return self.request(
            "POST", "/scores", json={"request_id": request_id, "player_id": player_id, "score": score},
        )

    def scores(self):
        status, body = self.request("GET", "/leaderboard")
        self.evidence.check(f"{self.name} leaderboard status", 200, status)
        return {entry["player_id"]: entry["best_score"] for entry in body["entries"]}

    def outbox(self, after=0):
        with closing(connect_database(self.db_path)) as connection:
            rows = connection.execute(
                """
                SELECT sequence, event_id, request_id, player_id, score, source_node_id
                FROM outbox WHERE sequence > ? ORDER BY sequence
                """,
                (after,),
            )
            events = [dict(row) for row in rows]
        self.evidence.record("outbox_read", node=self.name, after=after, events=events)
        return events

    def query(self, sql, parameters=()):
        with closing(connect_database(self.db_path)) as connection:
            return [dict(row) for row in connection.execute(sql, parameters)]

    def replay(self, event):
        with closing(connect_database(self.db_path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            score, improved = merge_best_score(connection, event["player_id"], event["score"])
        self.evidence.record(
            "manual_sqlite_replay", node=self.name, event=event, best_score=score, improved=improved,
        )
        return [score, improved]


class Relay:
    """Forward local HTTP traffic and inject faults on one controlled link."""

    def __init__(self, label, evidence):
        self.label = label
        self.evidence = evidence
        self.target = ""
        self.block = lambda path, payload: False
        self.delay = lambda path, payload: 0
        self.repetitions = 1
        self.drop_response = False
        self.received = []
        self.forwarded = []

        relay = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                relay.exchange(self)

            def do_POST(self):
                relay.exchange(self)

            def log_message(self, _format, *_args):
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.address = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def exchange(self, incoming):
        body = incoming.rfile.read(int(incoming.headers.get("Content-Length", "0")))
        payload = json.loads(body) if body else {}
        event_ids = [event["event_id"] for event in payload.get("events", [])]
        path = incoming.path
        entry = {"path": path, "event_ids": event_ids}
        self.received.append(entry)
        if not self.target or self.block(path, payload):
            self.evidence.record("link_blocked", link=self.label, **entry)
            return

        delay = self.delay(path, payload)
        if delay:
            started = monotonic()
            self.evidence.record("link_delay_started", link=self.label, seconds=delay, **entry)
            sleep(delay)
            self.evidence.record("link_delay_released", link=self.label, elapsed=monotonic() - started, **entry)

        headers = {"Content-Type": incoming.headers.get("Content-Type", "application/json")}
        try:
            with httpx2.Client(timeout=4, trust_env=False) as client:
                for attempt in range(1, self.repetitions + 1):
                    response = client.request(incoming.command, self.target + path, content=body, headers=headers)
                    forwarded = {**entry, "delivery": attempt, "status": response.status_code}
                    self.forwarded.append(forwarded)
                    self.evidence.record("link_forwarded", link=self.label, **forwarded)
        except httpx2.RequestError:
            self.evidence.record("link_target_unavailable", link=self.label, **entry)
            incoming.send_error(502)
            return

        if self.drop_response:
            self.evidence.record("response_dropped", link=self.label, status=response.status_code, **entry)
            return
        incoming.send_response(response.status_code)
        incoming.send_header("Content-Type", response.headers["content-type"])
        incoming.send_header("Content-Length", str(len(response.content)))
        incoming.end_headers()
        incoming.wfile.write(response.content)


@pytest.fixture
def fault_proxy(evidence):
    relays = []

    def start(label):
        relay = Relay(label, evidence)
        relays.append(relay)
        return relay

    yield start
    for relay in reversed(relays):
        relay.close()
