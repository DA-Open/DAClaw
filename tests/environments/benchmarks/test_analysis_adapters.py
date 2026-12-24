"""Exercise the submission boundary without changing upstream comparison rules."""
import pytest

from environments.benchmarks.harness_product.native_data import _choice_submission
from environments.benchmarks.harness_product.native_data_components import _restricted_func


def test_single_choice_excludes_only_a_terminal_receipt():
    assert _choice_submission("b [query_ref: 【已隐藏】]") == "b"
    assert _choice_submission("B.\n[query_ref: art_" + "1" * 32 + "]") == "B"
    for raw in ("C [query_ref: other]", "A or B [query_ref: 【已隐藏】]", "D [query_ref: 【已隐藏】] maybe"):
        assert _choice_submission(raw) == raw


def test_restricted_dictionary_projection_checks_nested_expressions():
    prefix = "def task_func(items):\n    return {x: "
    suffix = " for x in items}"
    assert _restricted_func(prefix + "x + 1" + suffix)([2, 4]) == {2: 3, 4: 5}
    for expression in ("x.real", "unknown(x)", "x.__class__"):
        with pytest.raises(ValueError):
            _restricted_func(prefix + expression + suffix)
