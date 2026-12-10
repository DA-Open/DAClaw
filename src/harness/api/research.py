"""Authenticated research exports. Each request uses only its submitted rows or synthetic inputs."""
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import Response

from ..research_export import export_bytes

Format = Literal["jsonl", "csv", "xlsx", "parquet"]


class EvalInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    count: int = Field(20, ge=1, le=100)
    difficulty: Literal["easy", "medium", "hard"] = "medium"


class ExportInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rows: list[dict] = Field(min_length=1, max_length=100)
    format: Format


router = APIRouter(prefix="/research")


@router.get("/leaderboard")
def leaderboard():
    from agent.data_agent import leaderboard as lb

    raw = lb.load_leaderboard(seed_if_missing=False)
    return {"raw": raw, "overview": {"matrix": lb.harness_by_benchmark_matrix(data=raw),
            "best_combos": lb.best_combos(data=raw), "model_ranking": lb.model_ranking(data=raw)}}


@router.post("/sql-examples")
def sql_examples(payload: EvalInput):
    from agent.data_agent.synth import synth_s3eval

    return {"rows": synth_s3eval(count=payload.count, difficulty=payload.difficulty)}


@router.post("/export")
def export(payload: ExportInput):
    return export_response(export_bytes(payload.rows, payload.format), payload.format)


def export_response(content, format, *, digest=None):
    headers = {"Cache-Control": "private, no-store", "Content-Disposition": f'attachment; filename="research.{format}"'}
    if digest is not None:
        headers["X-Content-Hash"] = "sha256:" + digest
    return Response(content, media_type="application/octet-stream", headers=headers)
