#!/usr/bin/env python3
"""验收脚本：直接用 HTTP 打前端同源代理（默认 http://127.0.0.1:8080），
并对照两个节点各自的 SQLite 文件，确认页面看到的就是数据库里的。

    python scripts/verify_acceptance.py            # 功能与复制检查
    python scripts/verify_acceptance.py --persist  # 重启后再跑，检查持久化

只用标准库，不引入任何测试依赖。
"""
import argparse
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = {
    "a": os.path.join(ROOT, "data", "local", "a.sqlite3"),
    "b": os.path.join(ROOT, "data", "local", "b.sqlite3"),
}

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(("  PASS  " if ok else "  FAIL  ") + name + ("  | " + detail if detail else ""), flush=True)
    return ok


def req(base, path, payload=None, timeout=10):
    data = json.dumps(payload).encode() if payload is not None else None
    r = urllib.request.Request(base + path, data=data, method="POST" if data else "GET",
                               headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def db_rows(path):
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT player_id, best_score FROM player_scores").fetchall()
    finally:
        conn.close()


def db_board(path):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(
            "SELECT player_id, best_score FROM player_scores ORDER BY best_score DESC, player_id ASC"
        ).fetchall()
    finally:
        conn.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8080")
    ap.add_argument("--persist", action="store_true")
    args = ap.parse_args()
    base = args.base.rstrip("/")

    if args.persist:
        print("== 重启后的持久化检查 ==")
        for key in ("a", "b"):
            status, board = req(base, "/api/%s/leaderboard" % key)
            ok = status == 200
            check("%s 节点重启后可访问" % key.upper(), ok, "HTTP %s" % status)
            if ok:
                entries = [(e["player_id"], e["best_score"]) for e in board["entries"]]
                rows = db_board(DB[key])
                check("%s 接口与数据库一致" % key.upper(), entries == rows,
                      "接口 %d 条 / 数据库 %d 条" % (len(entries), len(rows)))
                check("%s 仍有成绩数据" % key.upper(), len(entries) > 0, "%d 条" % len(entries))
        return summarize()

    print("== 1. 页面与静态资源 ==")
    try:
        with urllib.request.urlopen(base + "/", timeout=10) as resp:
            html = resp.read().decode("utf-8", "replace")
        check("首页可访问", resp.status == 200 and "提交成绩" in html, "HTTP %s" % resp.status)
        for asset in ("/app.js", "/style.css"):
            with urllib.request.urlopen(base + asset, timeout=10) as r2:
                check("静态资源 %s" % asset, r2.status == 200 and len(r2.read()) > 0)
    except Exception as exc:
        check("首页可访问", False, repr(exc))
        return summarize()

    print("== 2. 通过前端代理提交成绩（真实写库） ==")
    pid = "verify-%d" % int(time.time())
    rid = "accept-%d-1" % int(time.time())
    score = 880
    st, body = req(base, "/api/a/scores", {"request_id": rid, "player_id": pid, "score": score})
    check("POST /api/a/scores 返回 200", st == 200, "HTTP %s %s" % (st, body.get("error", {}).get("code", "")))
    check("响应含 best_score / improved",
          body.get("best_score") == score and body.get("improved") is True,
          "best_score=%s improved=%s" % (body.get("best_score"), body.get("improved")))

    print("== 3. 刷新排行榜（读到刚写的数据） ==")
    st, board = req(base, "/api/a/leaderboard")
    entry = next((e for e in board.get("entries", []) if e["player_id"] == pid), None)
    check("A 榜出现该玩家", entry is not None, "rank=%s" % (entry or {}).get("rank"))
    check("A 榜字段完整（rank/player_id/best_score）",
          bool(entry) and {"rank", "player_id", "best_score"} <= set(entry),
          json.dumps(entry, ensure_ascii=False) if entry else "")

    print("== 4. 接口与节点数据库对照 ==")
    for key in ("a", "b"):
        st, board = req(base, "/api/%s/leaderboard" % key)
        api_rows = [(e["player_id"], e["best_score"]) for e in board["entries"]]
        rows = db_board(DB[key])
        check("%s 接口 = 数据库" % key.upper(), api_rows == rows,
              "接口 %d 条 / 数据库 %d 条" % (len(api_rows), len(rows)))

    print("== 5. 观察 2 号复制模块把事件推到 B ==")
    deadline, elapsed, synced = time.time() + 15, None, False
    while time.time() < deadline:
        st, item = req(base, "/api/b/scores/" + pid)
        if st == 200 and item.get("best_score", -1) >= score:
            synced, elapsed = True, round(time.time() - (deadline - 15), 1)
            break
        time.sleep(0.4)
    check("B 端收到复制的成绩", synced, "耗时 %ss" % elapsed if synced else "15s 内未同步")

    print("== 6. 请求幂等与冲突 ==")
    st, replay = req(base, "/api/a/scores", {"request_id": rid, "player_id": pid, "score": score})
    check("相同 request_id 重放首次响应",
          st == 200 and replay.get("best_score") == body.get("best_score"), "HTTP %s" % st)
    st, conflict = req(base, "/api/a/scores", {"request_id": rid, "player_id": pid, "score": score + 1})
    check("相同 ID 改内容返回 409", st == 409 and conflict.get("error", {}).get("code") == "request_id_conflict",
          "HTTP %s" % st)

    print("== 7. 排名规则 ==")
    tag = int(time.time())
    players = [("rank-低-%d" % tag, 100), ("rank-高-%d" % tag, 900), ("rank-中-%d" % tag, 500)]
    for i, (p, s) in enumerate(players):
        req(base, "/api/a/scores", {"request_id": "accept-%d-r%d" % (tag, i), "player_id": p, "score": s})
    time.sleep(0.3)
    st, board = req(base, "/api/a/leaderboard")
    entries = board["entries"]
    ordered = all(entries[i]["best_score"] >= entries[i + 1]["best_score"] for i in range(len(entries) - 1))
    ranked = all(e["rank"] == i + 1 for i, e in enumerate(entries))
    check("榜单按 best_score 降序", ordered)
    check("rank 连续且从 1 开始", ranked, "共 %d 行" % len(entries))
    got = {e["player_id"]: e["rank"] for e in entries}
    check("低分玩家排在后面", got.get(players[0][0], 0) > got.get(players[1][0], 0),
          "低分 rank=%s / 高分 rank=%s" % (got.get(players[0][0]), got.get(players[1][0])))

    return summarize()


def summarize():
    passed = sum(1 for _, ok, _ in results if ok)
    print("\n合计：%d/%d 通过" % (passed, len(results)))
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
