from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

Identifier = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=64)]
Score = Annotated[int, Field(strict=True, ge=0, le=1_000_000_000)]


class ScoreSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: Identifier
    player_id: Identifier
    score: Score


class PlayerScore(BaseModel):
    player_id: Identifier
    best_score: Score


class ScoreResult(PlayerScore):
    request_id: Identifier
    score: Score
    improved: bool


class LeaderboardEntry(PlayerScore):
    rank: int = Field(ge=1)


class Leaderboard(BaseModel):
    entries: list[LeaderboardEntry]


class Health(BaseModel):
    status: Literal["ok"] = "ok"


class ValidationIssue(BaseModel):
    location: list[str | int]
    message: str


class ErrorDetail(BaseModel):
    code: str
    message: str
    issues: list[ValidationIssue] | None = None


class ErrorResponse(BaseModel):
    error: ErrorDetail
