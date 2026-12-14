"""R1 entry points for the pinned personal interaction benchmarks."""
from pathlib import Path

from .personal_m2_mempa import run_mempa
from .personal_m2_persona import run_persona


async def run(dataset: str, data: Path, out: Path, *, action: str, limit: int) -> dict:
    if type(limit) is not int or limit < 1:
        raise ValueError("limit must be positive")
    if dataset == "mempabench":
        return await run_mempa(data, out, action, limit)
    if dataset == "personamem-v3":
        return await run_persona(data, out, action, limit)
    raise ValueError(f"unknown M2 personal benchmark: {dataset}")
