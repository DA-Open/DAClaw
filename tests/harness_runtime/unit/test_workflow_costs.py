from harness.contracts import (
    ModelBudgetMeasurement, ModelCallEstimate, ModelCallMeasurement, ModelLogicalMeasurement, ModelNativeUsage,
    ModelTransportMeasurement, ReservationStatus, Usage,
)
from harness.workflow_costs import _group

from ..fakes import T0


def test_workflow_group_distinguishes_reported_zero_absent_invalid_and_unknown():
    budget = ModelBudgetMeasurement(status=ReservationStatus.SETTLED, source="adapter_usage",
                                    reserved=Usage(input_tokens=122), settled=Usage(input_tokens=120))
    estimate = ModelCallEstimate(context_input_tokens=120, image_input_allowance=0)
    logical = ModelLogicalMeasurement(started_at=T0, duration_ms=1, outcome="succeeded")
    transport = ModelTransportMeasurement(status="observed", kind="sdk", dispatch_count_lower_bound=2,
                                          attempts=[], auth_owner="a" * 32)
    observations = [
        ModelCallMeasurement(logical=logical, budget=budget, estimate=estimate, transport=transport,
                             native_usage=ModelNativeUsage.from_report("openai_responses", usage))
        for usage in (
            {"input_tokens_details": {"cached_tokens": 0}},
            {"input_tokens_details": {"cached_tokens": False}},
            {},
            None,
        )
    ]
    result = _group([*observations, None])
    cache = result["native_fields"]["input_tokens_details.cached_tokens"]
    assert cache == {"reported": 1, "eligible": 5, "sum_reported": 0, "absent": 1, "invalid": 1, "unknown": 2}
    assert result["http_dispatch_lower_bound"] == {"reported": 4, "eligible": 5, "sum_reported": 8}
