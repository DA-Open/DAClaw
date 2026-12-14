"""Model-call budget and budget reminders (spec 6.2, review comment 6).

The Runner owns model usage: it reserves before each call and settles after,
once per ``call_id``. Tool usage is reserved by ToolGateway together with
the action row and is not handled here.

Reminders state the remaining budget before a model call. The analysis
delivery tier also names the work needed to turn available evidence into the
required deliverables.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from ..config import BudgetReminderConfig
from ..contracts import (
    Limits,
    RemainingBudget,
    ReservationResult,
    Task,
    Usage,
    UsageKind,
    UsageReservation,
)
from ..storage.repositories import UsageRepository

REMINDER_PREFIX = "[budget]"
ANALYSIS_DELIVERY = "analysis_delivery"
ANALYSIS_DELIVERY_TEXT = (
    "When you have enough query or verified archive evidence, write the Markdown analysis. "
    "Include Question, Answer, and Evidence headings. Cite each reported amount at its "
    "exact value, row, and period. Put its da-ref or da-history comment immediately after the visible "
    "number. Batch independent artifact and chart calls. In a requested HTML brief, use query tables "
    "or chart references for measured values and use number_refs for quoted current amounts in prose. "
    "Submit as soon as the requested artifacts are ready, leaving time to correct validation errors. "
    "Use a short status and the actual artifact and evidence references. "
    "For entity totals with aliases, reconcile observed names before ranking and check for double counting."
)

ENTITY_REVIEW_TEXT = (
    "If the requested total or ranking is by entity, verify that keys and names have the right grain. "
    "Use available source identifiers and context to check plausible aliases. Compare exact-label totals with totals "
    "after defensible normalization when it can change the answer. When feasible, calculate both rankings and join "
    "audit counts in one query. Preserve non-Latin letters and numeric identifiers during cleanup. Keep ambiguous matches separate. "
    "Do not merge on empty keys. Inspect original labels and supporting keys in leading groups "
    "for collisions across different entities. Count each transaction once and disclose the merge rule or "
    "unresolved ambiguity in Evidence. Avoid repeating diagnostics once they support a conclusion."
)

# Output tokens a call needs at least to be worth making when the token
# budget is nearly used up.
MIN_OUTPUT_TOKENS = 256


@dataclass(frozen=True)
class ModelReservation:
    """A granted model-call reservation and the output cap that fits it."""

    call_id: str
    max_output_tokens: int
    reserved: Usage


class ModelBudget:
    """Reserve and settle model calls through ``UsageRepository``."""

    def __init__(self, usage: UsageRepository, limits=None) -> None:
        self._usage = usage
        self._options = {"model_limits": limits} if limits is not None else {}

    async def reserve(
        self,
        task: Task,
        attempt_id: str,
        call_id: str,
        *,
        input_tokens: int,
        max_output_tokens: int,
        now: datetime,
    ) -> ModelReservation | ReservationResult:
        """Reserve one call: estimated input plus the full output cap.

        If only the token limit is in the way, retry once with the output cap
        cut to what is left, as long as ``MIN_OUTPUT_TOKENS`` still fit.
        Returns the refused ``ReservationResult`` otherwise.
        """
        amount = Usage(model_calls=1, input_tokens=input_tokens, output_tokens=max_output_tokens)
        result = await self._usage.reserve(task.id, attempt_id, call_id, UsageKind.MODEL, amount, now, **self._options)
        if result.granted:
            return ModelReservation(call_id, max_output_tokens, amount)
        if result.exceeded != ["max_total_tokens"]:
            return result
        open_usage = sum(
            (r.reserved for r in await self._usage.open_reservations(task.id)), Usage()
        )
        left = task.limits.max_total_tokens - task.usage.total_tokens - open_usage.total_tokens - input_tokens
        if left < MIN_OUTPUT_TOKENS:
            return result
        smaller = amount.model_copy(update={"output_tokens": left})
        retry_id = f"{call_id}.fit"
        result = await self._usage.reserve(task.id, attempt_id, retry_id, UsageKind.MODEL, smaller, now, **self._options)
        if result.granted:
            return ModelReservation(retry_id, left, smaller)
        return result

    async def settle(self, call_id: str, actual: Usage, now: datetime) -> UsageReservation:
        """Charge real usage. A call always counts as one model call."""
        actual = actual.model_copy(update={"model_calls": 1, "tool_calls": 0})
        return await self._usage.settle(call_id, actual, now)

    async def release(self, call_id: str, now: datetime) -> UsageReservation:
        """Only for calls the provider surely did not run (it answered with an
        error status). Timeouts and lost connections are settled at the
        reserved amount instead (spec 6.2 step 4)."""
        return await self._usage.release(call_id, now)


# -- reminders -----------------------------------------------------------------


@dataclass(frozen=True)
class Reminder:
    tier: str
    text: str


@dataclass
class ReminderState:
    """Which tiers were already sent in this task (kept across rounds)."""

    sent: set[str] = field(default_factory=set)


class BudgetReminders:
    """Pick the reminder, if any, to add before the next model call.

    Tiers, loosest first: one per ``thresholds`` entry (``"50%"``, ``"20%"``),
    then ``"analysis_delivery"`` when a versioned analysis is close to its
    limit, then ``"last_tool_turn"`` when the next call is the last one that may use
    tools, then ``"wrap_up"`` on the call kept for the result. Each tier is
    sent once; when several are crossed at once only the tightest is sent
    and the looser ones count as sent.
    """

    def __init__(self, config: BudgetReminderConfig) -> None:
        self.config = config

    def tier_names(self) -> list[str]:
        return [f"{round(t * 100)}%" for t in self.config.thresholds] + [ANALYSIS_DELIVERY, "last_tool_turn", "wrap_up"]

    def is_wrap_up(self, remaining: RemainingBudget) -> bool:
        """True when the next call gets no tools and must return the result.

        That is when only the reserved wrap-up calls are left, or no tool
        call is left at all.
        """
        reserve = self.config.reserve_model_calls
        if reserve > 0 and remaining.model_calls <= reserve:
            return True
        return remaining.tool_calls <= 0

    def check(self, remaining: RemainingBudget, limits: Limits, state: ReminderState, *,
              analysis_delivery_due: bool = False, token_wrap_up: bool = False,
              token_last_tool_turn: bool = False) -> Reminder | None:
        """Switches: ``enabled`` turns the percentage tiers on, ``final_turn``
        the last-tool-turn notice. The wrap-up notice is sent whenever the
        runner restricts the turn to submission."""
        crossed: list[str] = []
        if self.config.enabled:
            crossed += [f"{round(t * 100)}%" for t in self.config.thresholds if remaining.fraction <= t]
            if analysis_delivery_due:
                crossed.append(ANALYSIS_DELIVERY)
        if token_wrap_up or self.is_wrap_up(remaining):
            crossed.append("wrap_up")
        elif self.config.final_turn and (self._is_last_tool_turn(remaining) or token_last_tool_turn):
            crossed.append("last_tool_turn")
        new = [t for t in crossed if t not in state.sent]
        if not new:
            return None
        order = self.tier_names()
        tightest = max(new, key=order.index)
        provisional_last_tool_turn = (tightest == "last_tool_turn" and token_last_tool_turn
                                      and not self._is_last_tool_turn(remaining))
        if provisional_last_tool_turn:
            text = (f"{REMINDER_PREFIX} {describe(remaining, limits)}. This may be the last affordable work-tool turn. "
                    "If the evidence is sufficient, write the analysis artifact now and finish requested renders. "
                    "Keep the next model call for submission. Use a single consolidated query only if an essential "
                    "check is still missing.")
        else:
            text = self.text(tightest, remaining, limits)
        if ANALYSIS_DELIVERY in new and tightest != "wrap_up":
            text += " " + ANALYSIS_DELIVERY_TEXT
        # Every tier up to the tightest counts as sent, so a looser one is
        # never sent after a tighter one.
        state.sent.update(order[: order.index(tightest) + 1])
        # If both analysis notices are first due together, record the delivery
        # reminder with its estimated cutoff. A fixed last-tool turn remains distinct.
        tier = ANALYSIS_DELIVERY if provisional_last_tool_turn and ANALYSIS_DELIVERY in new else tightest
        return Reminder(tier, text)

    def _is_last_tool_turn(self, remaining: RemainingBudget) -> bool:
        reserve = self.config.reserve_model_calls
        return reserve > 0 and remaining.model_calls == reserve + 1

    @staticmethod
    def text(tier: str, remaining: RemainingBudget, limits: Limits) -> str:
        facts = describe(remaining, limits)
        if tier == "wrap_up":
            return (
                f"{REMINDER_PREFIX} {facts}. Tools are not available for this turn. "
                "Return the result now with submit_result, naming the artifacts already written."
            )
        if tier == "last_tool_turn":
            return (
                f"{REMINDER_PREFIX} {facts}. This is the last turn with tools; "
                "the next turn has no tools and must return the result."
            )
        return f"{REMINDER_PREFIX} {facts}."


def describe(remaining: RemainingBudget, limits: Limits) -> str:
    """"Remaining: model calls 4/20, tool calls 30/50, tokens 18% ..."."""
    tokens_pct = round(100 * remaining.total_tokens / limits.max_total_tokens)
    minutes = remaining.seconds / 60
    return (
        f"Remaining: model calls {remaining.model_calls}/{limits.max_model_calls}, "
        f"tool calls {remaining.tool_calls}/{limits.max_tool_calls}, "
        f"tokens {tokens_pct}% ({remaining.total_tokens}/{limits.max_total_tokens}), "
        f"time {minutes:.0f} min"
    )
