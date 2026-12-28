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
TOKEN_CUTOFF = "token_last_tool_turn"
ANALYSIS_DELIVERY_TEXT = (
    "Markdown: Question, Answer, Evidence (query or verified archive). "
    "Answer/HTML amounts: {{label}} + number_refs. Manual? "
    "Put its da-ref or da-history comment right after it. Batch independent outputs. "
    "Submit status, artifacts and all their query refs."
)

# Output tokens a call needs at least to be worth making when the token
# budget is nearly used up.
MIN_OUTPUT_TOKENS = 256

# A submission can include several opaque artifact IDs plus a short status.
# A 256-token minimum was often consumed by reasoning before the JSON closed.
ANALYSIS_SUBMIT_TOKENS = 1024


def _mean_round_seconds(remaining: RemainingBudget, limits: Limits) -> float:
    used = limits.max_model_calls - remaining.model_calls
    return (limits.timeout_sec - remaining.seconds) / used if used else 0


def analysis_revision_tokens(draft_output: int, compact_submit: int) -> int:
    """Beyond the two work inputs: draft, its replay, feedback, rewrite and final submission."""
    return 3 * draft_output + 512 + compact_submit + ANALYSIS_SUBMIT_TOKENS


def analysis_query_capacity(remaining: RemainingBudget, limits: Limits, *, work_input: int,
                            submit_input: int, draft_output: int, receipt_tokens: int,
                            dispatched: bool = False, compact_submit: bool = False,
                            revision_submit: int | None = None) -> int:
    """Output room for one more query, keeping a full draft and standalone submission.

    At dispatch the assistant turn is already charged and in both inputs. Only
    the next tool receipt is outstanding. A negative result means stop querying.
    """
    revision = int(revision_submit is not None)
    calls = (2 if dispatched else 3) + revision
    # One slow connection is poor evidence of sustained model latency.
    elapsed_rounds = limits.max_model_calls - remaining.model_calls
    if (remaining.model_calls < calls or remaining.tool_calls < 2 + revision or remaining.seconds <= 0
            or (elapsed_rounds >= 3 and remaining.seconds < calls * _mean_round_seconds(remaining, limits))):
        return -1
    # A required final CSV query may use a compact receipt-only submission.
    # Exploration must still leave room to replay the entire conversation.
    delivery = work_input + submit_input + receipt_tokens + draft_output + ANALYSIS_SUBMIT_TOKENS
    if not compact_submit:
        delivery += receipt_tokens + draft_output + MIN_OUTPUT_TOKENS
    if revision_submit is not None:
        # Both writing turns replay the next query's full result. Only the
        # final submission may be reduced to instructions and receipt IDs.
        delivery = max(delivery, 2 * (work_input + receipt_tokens)
                       + analysis_revision_tokens(draft_output, revision_submit))
    spare = remaining.total_tokens - delivery
    if dispatched:
        return spare
    return (spare - work_input) // (2 if compact_submit else 3)


def analysis_delivery_stage(remaining: RemainingBudget, limits: Limits, *, work_cost: int,
                            submit_cost: int, required_tools: int, reserve_revision: bool = False) -> str | None:
    """Forecast complete work rounds, including replay, before a separate submit_result."""
    mean_seconds = _mean_round_seconds(remaining, limits)
    # Allow for generation, its replay and a bounded tool receipt. This is a
    # scheduling estimate only. The repository still enforces every real limit.
    growth = 1536
    rounds = max(0, remaining.total_tokens - submit_cost - growth) // (work_cost + growth)
    # A draft can require one more tool round before the standalone submission.
    # This advances the advisory only. It does not refuse a legitimate query.
    revision = int(reserve_revision)
    if (remaining.model_calls <= 2 + revision or remaining.tool_calls <= required_tools + revision
            or rounds <= 1 + revision or remaining.seconds <= (2 + revision) * mean_seconds):
        return "write"
    if (remaining.model_calls <= 3 + revision or remaining.tool_calls <= required_tools + 2 + revision
            or rounds <= 2 + revision or remaining.seconds <= (3 + revision) * mean_seconds):
        return "finish_checks"
    return None


def analysis_work_cap(slack: int) -> int:
    """Size a work turn after both inputs and a minimum submission are set aside."""
    # Pay for the response and its replay first. Split any surplus among
    # generation, replay and a tool receipt, up to the usual receipt allowance.
    # Even below the minimum, never fall back to an uncapped work call.
    extra = max(0, slack - 2 * MIN_OUTPUT_TOKENS)
    receipt = min(1536, extra // 3)
    return MIN_OUTPUT_TOKENS + (extra - receipt) // 2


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
        return [f"{round(t * 100)}%" for t in self.config.thresholds] + [
            ANALYSIS_DELIVERY, TOKEN_CUTOFF, "last_tool_turn", "wrap_up",
        ]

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
              token_last_tool_turn: bool = False, dialogue_reply: bool = False) -> Reminder | None:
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
        elif self.config.final_turn and self._is_last_tool_turn(remaining):
            crossed.append("last_tool_turn")
        elif self.config.final_turn and token_last_tool_turn:
            crossed.append(TOKEN_CUTOFF)
        new = [t for t in crossed if t not in state.sent]
        if not new:
            return None
        order = self.tier_names()
        tightest = max(new, key=order.index)
        if tightest == "wrap_up" and dialogue_reply:
            text = (f"{REMINDER_PREFIX} {describe(remaining, limits)}. "
                    "Send the complete reply now in submit_result.summary.")
        elif tightest == TOKEN_CUTOFF:
            text = (f"{REMINDER_PREFIX} {describe(remaining, limits)}. Likely last affordable work-tool turn. "
                    "Write/render now. State gaps. Essential queries only. Submit next.")
        elif tightest == "last_tool_turn" and analysis_delivery_due:
            # The optional plan can be omitted for token space.
            text = (f"{REMINDER_PREFIX} {describe(remaining, limits)}. Last turn with tools. "
                    "Write supported results and state gaps now. Next turn submits only.")
        else:
            text = self.text(tightest, remaining, limits)
        if ANALYSIS_DELIVERY in new and tightest != "wrap_up":
            text += " " + ANALYSIS_DELIVERY_TEXT
        # Every tier up to the tightest counts as sent, so a looser one is
        # never sent after a tighter one.
        state.sent.update(order[: order.index(tightest) + 1])
        # If both analysis notices are first due together, record the delivery
        # reminder with its estimated cutoff. A fixed last-tool turn remains distinct.
        tier = ANALYSIS_DELIVERY if tightest == TOKEN_CUTOFF and ANALYSIS_DELIVERY in new else tightest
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
