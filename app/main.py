import asyncio
import logging
import os
import sqlite3
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import TypeAdapter
from starlette.convertors import PathConvertor, register_url_convertor
from starlette.exceptions import HTTPException

from . import cas, database, migration, replication
from .models import (
    ErrorDetail,
    ErrorResponse,
    Health,
    Identifier,
    Leaderboard,
    LeaderboardEntry,
    PlayerScore,
    ScoreResult,
    ScoreSubmission,
    ValidationIssue,
    ReplicationAck,
    ReplicationBatch,
)

logger = logging.getLogger(__name__)


class PlayerIdConvertor(PathConvertor):
    # The default path converter excludes newlines in decoded URLs.
    regex = r"(?s:.*)"


register_url_convertor("leaderboard_player_id", PlayerIdConvertor())


def error_response(
    status_code: int, code: str, message: str, issues: list[ValidationIssue] | None = None
) -> JSONResponse:
    body = ErrorResponse(error=ErrorDetail(code=code, message=message, issues=issues))
    return JSONResponse(status_code=status_code, content=body.model_dump(exclude_none=True))


def create_app(db_path: str | Path | None = None, node_id: str | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(api: FastAPI):
        configured_path = db_path if db_path is not None else os.getenv(
            "LEADERBOARD_DB_PATH", "data/leaderboard.sqlite3"
        )
        api.state.db_path = Path(configured_path).expanduser().resolve()
        configured_node = node_id if node_id is not None else os.getenv("LEADERBOARD_NODE_ID", "node-1")
        api.state.node_id = TypeAdapter(Identifier).validate_python(configured_node)
        database.initialize_database(api.state.db_path)

        peer_id = os.getenv("LEADERBOARD_PEER_ID")
        peer_url = os.getenv("LEADERBOARD_PEER_URL")
        api.state.migration_source = os.getenv("LEADERBOARD_MIGRATION_SOURCE", "").rstrip("/")
        api.state.migration_export = os.getenv("LEADERBOARD_MIGRATION_EXPORT") == "1"
        api.state.cas_owner_id = os.getenv("LEADERBOARD_CAS_OWNER_ID")
        if not api.state.cas_owner_id and not (peer_id or peer_url or api.state.migration_source):
            api.state.cas_owner_id = api.state.node_id

        tasks = []
        try:
            if peer_id and peer_url:
                peer_identifier = TypeAdapter(Identifier).validate_python(peer_id)
                if peer_identifier == api.state.node_id:
                    logger.warning("LEADERBOARD_PEER_ID equals local node ID; replication disabled")
                else:
                    interval = float(os.getenv("LEADERBOARD_REPLICATION_INTERVAL", "1.0"))
                    if not 0 < interval < float("inf"):
                        raise ValueError("LEADERBOARD_REPLICATION_INTERVAL must be finite and positive")
                    tasks.append(asyncio.create_task(replication.replication_loop(
                        api.state.db_path, peer_identifier, peer_url, interval,
                    )))
            if api.state.migration_source:
                page_size = TypeAdapter(migration.PageSize).validate_python(
                    os.getenv("LEADERBOARD_MIGRATION_PAGE_SIZE", "100"),
                )
                interval = float(os.getenv("LEADERBOARD_MIGRATION_INTERVAL", "1.0"))
                if not 0 < interval < float("inf"):
                    raise ValueError("LEADERBOARD_MIGRATION_INTERVAL must be finite and positive")
                tasks.append(asyncio.create_task(migration.follow_source(
                    api.state.db_path, api.state.migration_source, page_size, interval,
                )))
            yield
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                with suppress(asyncio.CancelledError):
                    await task

    api = FastAPI(
        title="Game Leaderboard API",
        version="1.0.0",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
        responses={503: {"model": ErrorResponse, "description": "Database unavailable"}},
    )
    swagger_directory = Path(__file__).resolve().parent / "static" / "swagger"
    api.mount("/docs/assets", StaticFiles(directory=swagger_directory), name="swagger_assets")
    validation_error = {"model": ErrorResponse, "description": "Invalid request"}

    @api.get("/docs", include_in_schema=False)
    def docs(request: Request) -> HTMLResponse:
        root_path = request.scope.get("root_path", "").rstrip("/")
        return get_swagger_ui_html(
            openapi_url=f"{root_path}{api.openapi_url}",
            title=f"{api.title} - Swagger UI",
            swagger_js_url=f"{root_path}/docs/assets/swagger-ui-bundle.js",
            swagger_css_url=f"{root_path}/docs/assets/swagger-ui.css",
            swagger_favicon_url="data:,",
            swagger_ui_parameters={"validatorUrl": None},
        )

    @api.exception_handler(400)
    async def bad_request(_request: Request, _exc: HTTPException) -> JSONResponse:
        return error_response(400, "bad_request", "Could not parse the request body.")

    @api.exception_handler(RequestValidationError)
    async def invalid_request(_request: Request, exc: RequestValidationError) -> JSONResponse:
        issues = [
            ValidationIssue(location=list(issue["loc"]), message=issue["msg"])
            for issue in exc.errors()
        ]
        return error_response(422, "validation_error", "Invalid request.", issues)

    @api.exception_handler(sqlite3.Error)
    async def database_error(_request: Request, exc: sqlite3.Error) -> JSONResponse:
        logger.error("SQLite operation failed", exc_info=exc)
        return error_response(503, "database_unavailable", "Database unavailable.")

    @api.exception_handler(database.RequestIdConflict)
    async def request_conflict(_request: Request, _exc: database.RequestIdConflict) -> JSONResponse:
        return error_response(409, "request_id_conflict", "Request ID already used for another submission.")

    @api.post(
        "/scores",
        response_model=ScoreResult,
        responses={
            400: {"model": ErrorResponse, "description": "Unreadable request body"},
            409: {"model": ErrorResponse, "description": "Request ID conflict"},
            422: validation_error,
        },
    )
    def post_score(submission: ScoreSubmission, request: Request) -> ScoreResult:
        return database.submit_score(request.app.state.db_path, submission, request.app.state.node_id)

    @api.get("/leaderboard")
    def leaderboard(request: Request) -> Leaderboard:
        scores = database.get_leaderboard(request.app.state.db_path)
        entries = [
            LeaderboardEntry(player_id=score.player_id, best_score=score.best_score, rank=rank)
            for rank, score in enumerate(scores, start=1)
        ]
        return Leaderboard(entries=entries)

    @api.get(
        "/scores/{player_id:leaderboard_player_id}",
        response_model=PlayerScore,
        responses={404: {"model": ErrorResponse, "description": "Player not found"}, 422: validation_error},
    )
    def player_score(player_id: Identifier, request: Request) -> PlayerScore | JSONResponse:
        result = database.get_player_score(request.app.state.db_path, player_id)
        if result is None:
            return error_response(404, "player_not_found", "Player not found.")
        return result

    @api.get("/health")
    def health(request: Request) -> Health:
        database.check_database(request.app.state.db_path)
        return Health()

    @api.post(
        "/replication/events",
        response_model=ReplicationAck,
        responses={
            422: validation_error,
            503: {"model": ErrorResponse, "description": "Database unavailable"},
        },
    )
    def receive_replication(batch: ReplicationBatch, request: Request) -> ReplicationAck:
        accepted = database.receive_events(request.app.state.db_path, batch.events)
        return ReplicationAck(accepted=accepted)

    api.include_router(cas.router)
    api.include_router(migration.router)
    return api

app = create_app()
