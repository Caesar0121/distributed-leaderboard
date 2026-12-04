"""Route a hot player's submissions across independent leaderboard nodes."""

import asyncio
import os
from contextlib import asynccontextmanager
from hashlib import blake2b
from urllib.parse import quote, urlsplit

import httpx2
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response

from .models import Identifier, Leaderboard, LeaderboardEntry, PlayerScore, ScoreSubmission


def shard_index(key: str, count: int) -> int:
    digest = blake2b(key.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "big") % count


@asynccontextmanager
async def lifespan(api: FastAPI):
    nodes = tuple(
        node.strip().rstrip("/")
        for node in os.getenv("LEADERBOARD_SHARD_NODES", "").split(",")
        if node.strip()
    )
    if len(nodes) < 2 or len(nodes) != len(set(nodes)):
        raise ValueError("LEADERBOARD_SHARD_NODES requires at least two distinct base URLs")
    if any(urlsplit(node).scheme not in {"http", "https"} or not urlsplit(node).hostname for node in nodes):
        raise ValueError("Each shard must have an HTTP or HTTPS base URL")
    api.state.nodes = nodes
    api.state.hot_players = frozenset(filter(None, os.getenv("LEADERBOARD_HOT_PLAYERS", "").split(",")))
    async with httpx2.AsyncClient(timeout=10.0, trust_env=False) as client:
        api.state.http = client
        yield


app = FastAPI(title="Leaderboard Shard Gateway", lifespan=lifespan)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/scores")
async def submit_score(score: ScoreSubmission, request: Request) -> Response:
    gateway = request.app.state
    key = score.request_id if score.player_id in gateway.hot_players else score.player_id
    index = shard_index(key, len(gateway.nodes))
    try:
        response = await gateway.http.post(gateway.nodes[index] + "/scores", json=score.model_dump())
    except httpx2.RequestError as error:
        raise HTTPException(503, detail="The write shard is unavailable") from error
    return Response(
        status_code=response.status_code,
        content=response.content,
        media_type=response.headers.get("content-type"),
        headers={"X-Leaderboard-Shard": str(index)},
    )


async def read_shards(request: Request, route: str):
    gateway = request.app.state
    return await asyncio.gather(
        *(gateway.http.get(node + route) for node in gateway.nodes), return_exceptions=True,
    )


@app.get("/scores/{player_id:path}", response_model=PlayerScore)
async def player_score(player_id: Identifier, request: Request) -> PlayerScore:
    route = "/scores/" + quote(player_id, safe="")
    if player_id in {".", ".."}:
        route = route.replace(".", "%2E")
    replies = await read_shards(request, route)
    successful = [
        PlayerScore.model_validate(reply.json())
        for reply in replies
        if isinstance(reply, httpx2.Response) and reply.status_code == 200
    ]
    if successful:
        return max(successful, key=lambda score: score.best_score)
    if all(isinstance(reply, httpx2.Response) and reply.status_code == 404 for reply in replies):
        raise HTTPException(404, detail="Player not found")
    raise HTTPException(503, detail="The player score could not be checked on all shards")


@app.get("/leaderboard", response_model=Leaderboard)
async def leaderboard(request: Request) -> Leaderboard:
    best_scores = {}
    for reply in await read_shards(request, "/leaderboard"):
        if not isinstance(reply, httpx2.Response) or reply.status_code != 200:
            raise HTTPException(503, detail="The complete leaderboard requires all shards")
        for entry in Leaderboard.model_validate(reply.json()).entries:
            best_scores[entry.player_id] = max(entry.best_score, best_scores.get(entry.player_id, 0))
    ordered = sorted(best_scores.items(), key=lambda item: (-item[1], item[0]))
    return Leaderboard(entries=[
        LeaderboardEntry(player_id=player, best_score=score, rank=rank)
        for rank, (player, score) in enumerate(ordered, start=1)
    ])
