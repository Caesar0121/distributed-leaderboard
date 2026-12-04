#!/usr/bin/env python3
"""本地一键起完整系统（没有 Docker 时用）：

    python scripts/dev_local.py

它做三件事：
  1. 起节点 A（127.0.0.1:8001，data/local/a.sqlite3）
  2. 起节点 B（127.0.0.1:8002，data/local/b.sqlite3）
  3. 起 8080 端口的前端与同源反代，规则与 web/nginx.conf 完全一致

生产部署仍以 docker compose 为准，这个脚本只是让联调不必等 Docker。
"""
import atexit
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB_DIR = os.path.join(ROOT, "web")
NODE_A, NODE_B = 8001, 8002
WEB_PORT = int(os.getenv("WEB_PORT", "8080"))
UPSTREAM = {
    "/api/a/": "http://127.0.0.1:%d/" % NODE_A,
    "/api/b/": "http://127.0.0.1:%d/" % NODE_B,
}

children = []


def spawn_node(label, port, node_id, peer_id, peer_port):
    env = os.environ.copy()
    env.update({
        "LEADERBOARD_DB_PATH": os.path.join(ROOT, "data", "local", "%s.sqlite3" % label),
        "LEADERBOARD_NODE_ID": node_id,
        "LEADERBOARD_PEER_ID": peer_id,
        "LEADERBOARD_PEER_URL": "http://127.0.0.1:%d" % peer_port,
        "LEADERBOARD_REPLICATION_INTERVAL": "1.0",
        "PYTHONUNBUFFERED": "1",
    })
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=ROOT, env=env,
    )
    children.append(proc)
    return proc


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=WEB_DIR, **kwargs)

    def log_message(self, fmt, *args):
        pass

    def _upstream(self):
        for prefix, base in UPSTREAM.items():
            if self.path.startswith(prefix):
                return base + self.path[len(prefix):]
        return None

    def _proxy(self, method):
        url = self._upstream()
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        req = urllib.request.Request(url, data=body, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                payload, code, ctype = resp.read(), resp.status, resp.headers.get("Content-Type", "application/json")
        except urllib.error.HTTPError as exc:
            payload, code, ctype = exc.read(), exc.code, "application/json"
        except Exception as exc:
            payload = ('{"error":{"code":"upstream_unavailable","message":"%s"}}' % exc).encode()
            code, ctype = 502, "application/json"
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self._upstream():
            return self._proxy("GET")
        return super().do_GET()

    def do_POST(self):
        return self._proxy("POST")


def wait_health(port, timeout=60):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/health" % port, timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.5)
    return False


def stop():
    for proc in children:
        if proc.poll() is None:
            proc.terminate()
    time.sleep(0.6)
    for proc in children:
        if proc.poll() is None:
            proc.kill()


def main():
    atexit.register(stop)
    signal.signal(signal.SIGINT, lambda *_: sys.exit(0))

    print("启动节点 A (:%d) ..." % NODE_A, flush=True)
    spawn_node("a", NODE_A, "node-a", "node-b", NODE_B)
    print("启动节点 B (:%d) ..." % NODE_B, flush=True)
    spawn_node("b", NODE_B, "node-b", "node-a", NODE_A)

    if not (wait_health(NODE_A) and wait_health(NODE_B)):
        print("节点未在 60 秒内就绪，请检查上面的日志。", file=sys.stderr)
        return 1

    server = ThreadingHTTPServer(("127.0.0.1", WEB_PORT), Handler)
    server.daemon_threads = True
    print("=" * 58)
    print(" 前端   http://127.0.0.1:%d" % WEB_PORT)
    print(" 节点 A http://127.0.0.1:%d/docs" % NODE_A)
    print(" 节点 B http://127.0.0.1:%d/docs" % NODE_B)
    print(" Ctrl+C 退出")
    print("=" * 58, flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
