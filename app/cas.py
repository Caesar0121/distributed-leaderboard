from contextlib import closing
from typing import Annotated

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from .database import connect_database
from .models import Identifier

router = APIRouter(prefix="/kv", tags=["cas"])


class CompareAndSet(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: Annotated[int, Field(strict=True, ge=0, le=2**63 - 2)]
    value: Annotated[str, StringConstraints(strict=True, max_length=4096)]


class VersionedValue(BaseModel):
    key: Identifier
    value: str | None
    version: int


def state(connection, key: str) -> VersionedValue:
    row = connection.execute("SELECT value, version FROM cas_values WHERE key = ?", (key,)).fetchone()
    if row is None:
        return VersionedValue(key=key, value=None, version=0)
    return VersionedValue(key=key, value=row["value"], version=row["version"])


def owner_database(request: Request):
    app = request.app.state
    if app.cas_owner_id != app.node_id:
        raise HTTPException(503, detail={"code": "cas_owner_required", "owner": app.cas_owner_id})
    return app.db_path


@router.get("/{key}", response_model=VersionedValue)
def read_key(key: Identifier, request: Request) -> VersionedValue:
    with closing(connect_database(owner_database(request))) as connection:
        return state(connection, key)


@router.post("/{key}/cas", response_model=VersionedValue, responses={409: {"model": VersionedValue}})
def compare_and_set(key: Identifier, body: CompareAndSet, request: Request):
    with closing(connect_database(owner_database(request))) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        current = state(connection, key)
        if current.version != body.expected_version:
            return JSONResponse(status_code=409, content=current.model_dump())
        result = VersionedValue(key=key, value=body.value, version=current.version + 1)
        connection.execute(
            """
            INSERT INTO cas_values (key, value, version) VALUES (?, ?, ?)
            ON CONFLICT (key) DO UPDATE SET value = excluded.value, version = excluded.version
            """,
            (result.key, result.value, result.version),
        )
        return result
