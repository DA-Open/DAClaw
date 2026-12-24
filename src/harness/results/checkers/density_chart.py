"""Deterministic statistical graphics over the same verified SQL projection."""
from __future__ import annotations

from base64 import b64encode
from io import BytesIO
import math
from statistics import fmean, median
from threading import Lock
from typing import Literal

from pydantic import BaseModel, Field

from .analysis_evidence import AnalysisEvidenceError

_LOCK = Lock()


class DensityStyle(BaseModel, extra="forbid"):
    gridsize: int = Field(default=30, ge=4, le=120)
    cmap: Literal["viridis", "magma", "plasma", "inferno", "Blues", "cividis"] = "viridis"
    x_transform: Literal["none", "log1p"] = "none"
    y_transform: Literal["none", "log1p"] = "none"
    x_rule: Literal["none", "mean", "median"] = "none"
    y_rule: Literal["none", "mean", "median"] = "none"
    x_color: str = Field(default="#ef4444", pattern="^#[0-9a-fA-F]{6}$")
    y_color: str = Field(default="#0284c7", pattern="^#[0-9a-fA-F]{6}$")
    x_places: int | None = Field(default=None, ge=0, le=6)
    y_places: int | None = Field(default=None, ge=0, le=6)


def coordinates(values, transform, rule):
    if not values or any(v is None or not math.isfinite(v) or abs(v) > 1e100 for v in values):
        raise AnalysisEvidenceError("Use finite complete coordinate pairs.")
    if transform == "log1p":
        if min(values) <= -1:
            raise AnalysisEvidenceError("log1p requires all inputs greater than -1.")
        values = [math.log1p(v) for v in values]
    stat = {"median": median, "mean": fmean}.get(rule)
    return values, stat(values) if stat else None


def density_png(table, style, title):
    try:
        from matplotlib.backends.backend_agg import FigureCanvasAgg
        from matplotlib.figure import Figure
        from matplotlib.ticker import FormatStrFormatter
        from matplotlib import rc_context
    except ImportError as exc:
        raise AnalysisEvidenceError("Hexbin requires the harness-science extra.") from exc
    xn, yn = table.column_names
    x, vx = coordinates(table.column_values(xn), style.x_transform, style.x_rule)
    y, hy = coordinates(table.column_values(yn), style.y_transform, style.y_rule)
    # Per-figure Agg canvas, no pyplot GUI, expression parsing or user-provided format strings.
    with _LOCK, rc_context({"text.usetex": False, "text.parse_math": False, "font.family": "DejaVu Sans"}):
        fig = Figure(figsize=(9, 6), dpi=130, layout="constrained")
        canvas = FigureCanvasAgg(fig)
        ax = fig.subplots()
        try:
            bins = ax.hexbin(x, y, gridsize=style.gridsize, cmap=style.cmap, mincnt=1)
            fig.colorbar(bins, ax=ax, label="Count")
            if vx is not None:
                ax.axvline(vx, ls="--", color=style.x_color)
            if hy is not None:
                ax.axhline(hy, ls="--", color=style.y_color)
            for axis, name, transform, places in (
                (ax.xaxis, xn, style.x_transform, style.x_places),
                (ax.yaxis, yn, style.y_transform, style.y_places),
            ):
                axis.set_label_text(name if transform == "none" else f"{transform}({name})")
                if places is not None:
                    axis.set_major_formatter(FormatStrFormatter(f"%.{places}f"))
            ax.set_title(title, wrap=True)
            out = BytesIO()
            canvas.print_png(out, metadata={"Software": "Dara"})
            return b64encode(out.getvalue()).decode("ascii")
        except (ArithmeticError, ValueError) as exc:
            raise AnalysisEvidenceError("Could not bin the coordinate ranges.") from exc
        finally:
            fig.clear()
