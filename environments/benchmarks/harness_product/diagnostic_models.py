"""Model identifiers for the local diagnostic judge and simulated user."""

import re


# Require a versioned response for these relay aliases. They identify separate
# deployments. No equivalence between the two reported builds is assumed.
_PINNED = {
    "deepseek-v4.1-flash": "deepseek-v4-1-flash-261214",
    "deepseek-flash": "deepseek-4.1-flash-1214",
}


def _identifier(value):
    if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_./-]{1,200}", value):
        return value
    return None


def direct_role():
    """Opt-in to the same account as the solver, only on the pinned direct route."""
    import os
    from . import paper_deepseek as ds
    if os.environ.get("DARA_EVAL_FORMAL_KEY_ENV") == ds.KEY:
        from .product import FORMAL_MODEL, formal_config
        cfg = formal_config()
        if cfg.base_url != ds.BASE or cfg.model != ds.MODEL or FORMAL_MODEL != ds.MODEL:
            raise ValueError("unverified role route")
        return ds.BASE
    return None


def model_receipt(requested, response, *, direct=False):
    """Match the declared model exactly, or require its registered build."""
    expected = _PINNED.get(requested, requested)
    data = response if isinstance(response, dict) else {}
    reported = _identifier(data.get("model"))
    receipt = {"requested": requested, "expected": expected, "reported": reported,
               "matched": reported is not None and reported == expected}
    if "resolved_model" in data:
        resolved = _identifier(data["resolved_model"])
        receipt.update(resolved=resolved, matched=reported in (requested, expected) and resolved == expected)
    if direct and requested == "deepseek-flash":
        if "resolved_model" not in data and reported == requested:
            receipt["matched"] = True
        receipt["version_verified"] = receipt["matched"] and expected in (reported, receipt.get("resolved"))
    return receipt


def judge_model_receipt(requested, response):
    """The independent judge requests provider/model. Relays may return a bare resolved build."""
    provider, name = requested.split("/")
    expected = _PINNED.get(name, name)
    data = response if isinstance(response, dict) else {}
    reported = _identifier(data.get("model"))
    qualified = f"{provider}/{expected}"
    matched = reported == qualified
    receipt = {"requested": requested, "expected": expected, "reported": reported}
    if "resolved_model" in data:
        resolved = _identifier(data["resolved_model"])
        receipt["resolved"] = resolved
        matched = reported in (requested, qualified) and resolved in (expected, qualified)
    receipt["matched"] = matched
    return receipt
