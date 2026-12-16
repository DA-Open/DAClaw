"""Portable behavior at execution time. No authority, device paths, accounts or credentials."""
from dataclasses import asdict
import os
import re

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from .config import BudgetReminderConfig
from .contracts import FeatureFlags

FORMAL_MODEL = "gpt-6.2-sol"
FORMAL_EFFORT = "low"


def validate_solver(model, effort):
    if (not isinstance(model, str) or len(model) > 200
            or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)*", model)
            or effort not in ("low", "medium", "high")):
        raise ValueError("unsupported evaluation model or effort")
    return model, effort


def solver_settings():
    """Only explicitly selected desktop subprocesses receive these two public fields."""
    return validate_solver(os.getenv("DARA_EVAL_DESKTOP_MODEL", FORMAL_MODEL),
                           os.getenv("DARA_EVAL_DESKTOP_EFFORT", FORMAL_EFFORT))


def solver_relay():
    url = os.environ.get("DARA_EVAL_DESKTOP_RELAY")
    if url is not None and not re.fullmatch(r"http://127[.]0[.]0[.]1:[1-9][0-9]{0,4}/v1", url):
        raise ValueError("invalid local solver transport")
    return url


PROFILE_ENV = "DARA_EVAL_PRODUCT_FEATURES"
PORTABLE = frozenset({
    "guided_actions", "silent_digest", "pattern_in_observation",
    "main_preferences_in_context", "main_memory_lookup", "dialogue_recovery",
})
OPTIONS = ("dialogue_history_prefetch", "habit_suggestions", "project_methods", "project_report_updates")


class _Behavior(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dialogue_history_prefetch: StrictBool = True
    habit_suggestions: StrictBool = True
    project_methods: StrictBool = False
    project_report_updates: StrictBool = False
    enabled: StrictBool = True
    thresholds: tuple[float, ...] = (0.5, 0.2)
    final_turn: StrictBool = True
    reserve_model_calls: StrictInt = Field(default=1, ge=0)


class ProductProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    flags: dict[str, StrictBool] = Field(default_factory=dict)
    behavior: _Behavior = Field(default_factory=_Behavior)

    def config_options(self):
        fields = self.behavior.model_dump()
        options = {name: fields.pop(name) for name in OPTIONS}
        return dict(**options, budget_reminder=BudgetReminderConfig(**fields))


def product_profile(config, features):
    flags = features or FeatureFlags()
    options = {} if config is None else dict(
        **{name: getattr(config, name) for name in OPTIONS}, **asdict(config.budget_reminder))
    return ProductProfile(flags={name: getattr(flags, name) for name in sorted(PORTABLE)}, behavior=_Behavior(**options))


def product_environment(features=None):
    profile = features if isinstance(features, ProductProfile) else product_profile(None, features)
    return {PROFILE_ENV: profile.model_dump_json()}


def isolated_profile():
    profile = ProductProfile.model_validate_json(os.environ.get(PROFILE_ENV, "{}"))
    if not profile.flags.keys() <= PORTABLE:
        raise ValueError("invalid isolated product profile")
    return profile
