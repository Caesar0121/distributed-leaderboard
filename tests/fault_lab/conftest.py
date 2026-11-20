import json
import os
import re
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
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

        def start(name):
            node = Node(name, tmp_path / f"{name}.sqlite3", evidence, http)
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

    def record(self, step, **details):
        entry = {"utc": datetime.now(timezone.utc).isoformat(), "step": step, **details}
        with (self.directory / "events.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def check(self, step, expected, actual):
        passed = expected == actual
        self.record(step, expected=expected, actual=actual, result="PASS" if passed else "FAIL")
        assert passed, f"{step}: expected {expected!r}, got {actual!r}"


class Node:
    def __init__(self, name, db_path, evidence, http):
        self.name = name
        self.db_path = db_path
        self.evidence = evidence
        self.http = http
        self.process = None
        self.address = None
        self.starts = 0

    def start(self):
        self.starts += 1
        log_path = self.evidence.directory / f"{self.name}-{self.starts}.log"
        env = {
            **os.environ,
            "LEADERBOARD_DB_PATH": str(self.db_path),
            "LEADERBOARD_NODE_ID": self.name,
        }
        with log_path.open("wb") as log:
            self.process = subprocess.Popen(
                [
                    sys.executable, "-m", "uvicorn", "app.main:app",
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

    def replay(self, event):
        with closing(connect_database(self.db_path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            score, improved = merge_best_score(connection, event["player_id"], event["score"])
        self.evidence.record(
            "manual_sqlite_replay", node=self.name, event=event, best_score=score, improved=improved,
        )
        return [score, improved]
