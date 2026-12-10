"""Optional MODEL_CALL observations built from existing Runner state."""

from dataclasses import dataclass
from datetime import datetime

from ..contracts import (
    ModelBudgetMeasurement,
    ModelBudgetSource,
    ModelCallErrorClass,
    ModelCallEstimate,
    ModelCallMeasurement,
    ModelCallMeasurementGap,
    ModelLogicalMeasurement,
    ModelNativeUsage,
    ReservationStatus,
    UsageReservation,
)
from .models.base import ModelAdapter


@dataclass(frozen=True)
class ModelCallStart:
    started_at: datetime
    context_input_tokens: int
    image_input_allowance: int

    def finish(
        self, model: ModelAdapter, duration_ms: int, charge: UsageReservation, source: ModelBudgetSource,
        *, error_class: ModelCallErrorClass | None = None,
    ) -> ModelCallMeasurement | ModelCallMeasurementGap:
        try:
            protocol = getattr(model, "protocol", None)
            return ModelCallMeasurement(
                logical=ModelLogicalMeasurement(
                    started_at=self.started_at,
                    duration_ms=duration_ms,
                    outcome="succeeded" if error_class is None else "failed",
                    error_class=error_class,
                ),
                budget=ModelBudgetMeasurement(
                    status=charge.status,
                    source=source if charge.status is not ReservationStatus.RESERVED else "unknown",
                    reserved=charge.reserved,
                    settled=charge.settled,
                ),
                estimate=ModelCallEstimate(
                    context_input_tokens=self.context_input_tokens, image_input_allowance=self.image_input_allowance,
                ),
                native_usage=ModelNativeUsage.from_report(protocol if isinstance(protocol, str) else None, None),
            )
        except Exception:
            # A diagnostic failure must not replace the model result or the
            # ledger entry. Keep an explicit gap and no exception data.
            return ModelCallMeasurementGap(diagnostic_gap="measurement_unavailable")
