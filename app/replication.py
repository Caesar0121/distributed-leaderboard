import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path

import httpx2 as httpx

from . import database
from .models import OutboxEvent, ReplicationAck, ReplicationBatch

logger = logging.getLogger(__name__)

BATCH_SIZE = 100
REQUEST_TIMEOUT = 5.0


@dataclass(frozen=True)
class PushResult:
    attempted: int
    accepted: int
    committed: bool


def _send_batch(peer_url: str, batch: list[OutboxEvent]) -> ReplicationAck:
    payload = ReplicationBatch(events=batch)
    with httpx.Client(timeout=REQUEST_TIMEOUT, trust_env=False) as client:
        response = client.post(f"{peer_url.rstrip('/')}/replication/events", json=payload.model_dump())
    response.raise_for_status()
    return ReplicationAck.model_validate(response.json())


def push_once(
    db_path: Path, peer_id: str, peer_url: str, batch_size: int = BATCH_SIZE
) -> PushResult:
    """读一批 → 发网络 → 确认后推进游标。失败不推进，失败事件保留。"""
    after = database.get_send_progress(db_path, peer_id)
    # 先关连接（read_outbox_batch 内部关闭），再发网络
    batch = database.read_outbox_batch(db_path, after, batch_size)
    if not batch:
        return PushResult(attempted=0, accepted=0, committed=True)

    try:
        ack = _send_batch(peer_url, batch)
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Push to %s failed (%d events held): %s", peer_id, len(batch), exc)
        return PushResult(attempted=len(batch), accepted=0, committed=False)

    if ack.accepted != len(batch):
        logger.warning(
            "Peer %s acknowledged %d/%d; cursor not advanced",
            peer_id, ack.accepted, len(batch),
        )
        return PushResult(attempted=len(batch), accepted=ack.accepted, committed=False)

    last_sequence = database.get_outbox_sequence(db_path, batch[-1].event_id)
    if last_sequence is None:  # outbox 被外部删除，防御性跳过
        logger.error("Outbox event vanished mid-push: %s", batch[-1].event_id)
        return PushResult(attempted=len(batch), accepted=len(batch), committed=False)

    database.advance_send_progress(db_path, peer_id, last_sequence)
    return PushResult(attempted=len(batch), accepted=len(batch), committed=True)


def drain_outbox(
    db_path: Path, peer_id: str, peer_url: str, batch_size: int = BATCH_SIZE
) -> int:
    """反复 push_once 直到无可发事件或失败；返回本次确认的事件总数。"""
    total = 0
    while True:
        result = push_once(db_path, peer_id, peer_url, batch_size)
        total += result.accepted
        if not result.committed or result.attempted < batch_size:
            return total


async def replication_loop(
    db_path: Path, peer_id: str, peer_url: str, interval: float = 1.0
) -> None:
    """后台轮询：断网期间每轮失败但不推进游标，恢复后自动重放。"""
    logger.info("Replication loop started: local=%s peer=%s url=%s", db_path, peer_id, peer_url)
    while True:
        try:
            sent = await asyncio.to_thread(drain_outbox, db_path, peer_id, peer_url)
            if sent:
                logger.info("Replicated %d events to %s", sent, peer_id)
        except asyncio.CancelledError:
            logger.info("Replication loop cancelled")
            raise
        except Exception:
            logger.exception("Replication loop error for %s", peer_id)
        await asyncio.sleep(interval)
