"""Table units must agree with the cited cell, without inferring an unknown conversion."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from harness.contracts import canonical_hash
from harness.results.checkers.analysis_artifacts import bind_markdown, markdown_answer
from harness.results.checkers.analysis_evidence import AnalysisEvidenceError, NumberReference, QueryTable
from harness.results.checkers.analysis_numbers import verify_numbers
from harness.results.checkers.analysis_time import HistoricalNumbers


def evidence(columns, rows, numeric=("mass",)):
    table = QueryTable("q", SimpleNamespace(columns=columns, series_numeric_columns=numeric), rows)
    return SimpleNamespace(table=AsyncMock(return_value=table), valid_query_tables=AsyncMock(return_value=[table]),
                           task=SimpleNamespace(goal="Report monthly totals."), use_columns=Mock())


def grid(header, *rows):
    return "\n".join(f"| {line} |" for line in (header, "|".join(["---"] * (header.count("|") + 1)), *rows))


async def check(reader, template, refs, error=None):
    text = f"## Answer\n{template}\n## Evidence\nQuery"
    annotated = template
    for ref in refs:
        value = (await reader.table(ref.query_ref)).number(ref)
        annotated = annotated.replace("{{" + ref.label + "}}", f"{value}<!-- da-ref: {ref.model_dump_json()} -->")
    history = HistoricalNumbers(None, reader, frozenset())

    async def replay():
        _, used = await history.check(annotated, allow_history=False, history_only=False)
        return used

    if error:
        with pytest.raises(AnalysisEvidenceError, match=error):
            await bind_markdown(reader, text, refs)
        with pytest.raises(AnalysisEvidenceError, match=error):
            await replay()
    else:
        assert markdown_answer(await bind_markdown(reader, text, refs)).strip() == annotated
        assert await replay() == ["q"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("style", "source", "display"), [
    (style, source, "kg") for style in ("inline", "header", "companion") for source in ("kg", "g", "mixed")
] + [("companion", "mixed", "source"), ("companion", "mixed", "alias")])
async def test_units_follow_each_period_and_ingredient(style, source, display):
    rows, lines, refs = [], [], []
    header = {"inline": "period | ingredient | mass", "header": "period | ingredient | mass (kg)",
              "companion": "period | ingredient | mass | mass_unit"}[style]
    totals = [("2026-07", "oats", 1750), ("2026-07", "salt", 25), ("2026-08", "oats", 3000)]
    for i, (period, item, grams) in enumerate(totals):
        unit = ("g" if i == 1 else "kg") if source == "mixed" else source
        rows.append([period, item, str(grams / 1000 if unit == "kg" else grams), unit])
        label = f"n{i}"
        refs.append(NumberReference(label=label, query_ref="q", row=i, column="mass", period=period))
        stated = {"source": unit, "alias": {"kg": "千克", "g": "克"}[unit], "kg": "kg"}[display]
        suffix = {"inline": " " + stated, "header": "", "companion": " | " + stated}[style]
        lines.append(f"{period} | {item} | " + "{{" + label + "}}" + suffix)
    reader = evidence(["period", "ingredient", "mass", "mass_unit"], rows)
    error = "unit_mismatch" if source != "kg" and display == "kg" else None
    await check(reader, grid(header, *lines), refs, error)


@pytest.mark.asyncio
@pytest.mark.parametrize(("header", "row", "valid"), [
    ("mass（公斤）", "{{n}}", True),
    ("mass（克）", "{{n}}", False),
    ("mass [g]", "**{{n}}** kg", False),
    ("mass [g]", "*{{n}} kg*", False),
    ("mass [g]", "*Limit: {{n}}*", True),
    ("mass (kg) | mass_unit", "{{n}} kg | g", False),
    ("mass (g) | mass_unit", "{{n}} kg | kg", False),
    ("mass (kg) | mass_unit", "{{n}} g | kg", False),
    ("mass (kg) | unit", "{{n}} | 克", False),
    ("mass | unit | mass_unit", "{{n}} | g | kg", False),
    ("mass | unit | mass_unit", "{{n}} | kg | 克", False),
    ("mass | mass_unit | unit", "{{n}} | 千克 | kg", True),
    ("mass (crate) | unit", "{{n}} | crate", True),
    ("mass | unit", "{{n}} | ", True),
    ("mass", "{{n}}", True),
    ("reading (g) | unit", "{{n}} | g", True),
    ("mass (g)", "Limit: {{n}}", True),
])
async def test_explicit_units_and_uncertain_contexts(header, row, valid):
    reader = evidence(["period", "unit", "mass"], [["now", "kg", "2"]])
    refs = [NumberReference(label="n", query_ref="q", row=0, column="mass", period="now")]
    await check(reader, grid(header, row), refs, None if valid else "unit_mismatch")


@pytest.mark.asyncio
@pytest.mark.parametrize(("header", "row", "error"), [
    ("mass | unit | change | change_unit", "{{m}} | kg | {{d}} | pp", None),
    ("mass | unit | change | change_unit", "{{m}} | g | {{d}} | pp", "unit_mismatch"),
    ("mass | unit | change | change_unit", "{{m}} | kg | {{d}} | %", "unit_mismatch"),
    ("mass | unit | change (pp)", "{{m}} | kg | {{d}}", None),
    ("mass | change (％)", "{{m}} | {{d}}", "unit_mismatch"),
    ("mass | change (百分点)", "{{m}} | {{d}}", None),
    ("mass | change", "{{d}} | {{m}}", "column_mismatch"),
    ("mass (kg) | change (pp)", "{{d}} | {{m}}", "column_mismatch"),
])
async def test_mixed_metrics_do_not_share_a_local_unit(header, row, error):
    reader = evidence(["period", "mass", "unit", "change", "change_unit"],
                      [["now", "14", "kg", "3", "pp"]], ("mass", "change"))
    refs = [NumberReference(label=k, query_ref="q", row=0, column=col, period="now")
            for k, col in [("m", "mass"), ("d", "change")]]
    await check(reader, grid(header, row), refs, error)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["", "not declared", None])
async def test_unknown_source_does_not_infer_a_unit(source):
    extra = [] if source is None else ["mass_unit"]
    reader = evidence(["period", "mass", *extra], [["now", "3", *([source] if extra else [])]])
    ref = NumberReference(label="m", row=0, column="mass", query_ref="q", period="now")
    await check(reader, grid("mass (kg) | unit", "{{m}} | g"), [ref])


@pytest.mark.asyncio
async def test_unique_bare_number_keeps_its_unit_and_scope():
    reader = evidence(["period", "unit", "mass"], [["now", "kg", "2"]])
    await check(reader, grid("mass (kg)", "2"), [])
    await check(reader, grid("mass (g)", "2"), [], "unit_mismatch")
    await check(reader, grid("mass | unit", "2 | g"), [], "unit_mismatch")
    assert await verify_numbers(reader, "Limit (g). Other value: 2 kg") == ["q"]



@pytest.mark.asyncio
@pytest.mark.parametrize("local", ["", "unknown", "kg"])
async def test_shared_unit_still_applies_to_mass_when_its_local_unit_is_redundant(local):
    reader = evidence(["period", "mass", "unit", "change", "change_unit", "mass_unit"],
                      [["now", "14", "kg", "3", "pp", local]], ("mass", "change"))
    refs = [NumberReference(label=k, query_ref="q", row=0, column=col, period="now")
            for k, col in [("m", "mass"), ("d", "change")]]
    header = "mass | unit | change | change_unit"
    await check(reader, grid(header, "{{m}} | kg | {{d}} | pp"), refs)
    await check(reader, grid(header, "{{m}} | g | {{d}} | pp"), refs, "unit_mismatch")


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["code", "region"])
@pytest.mark.parametrize("label", ["Dale", "East Dale", "São José (Loja A)"])
async def test_prediction_identity_follows_the_verified_key_or_its_alias(key, label):
    reader = evidence([key, "period", "estimate"], [["Hill", "2026-08", "11"], [label, "2026-08", "9"]],
                      ("estimate",))
    table = await reader.table("q")
    table.record.science = {
        "spec": dict(method="linear_regression", target="y", key="code", keep=[key, "period"], output="estimate"),
        "scored_key_hash": canonical_hash(["Hill", label]),
    }
    report = grid(f"{key} | period | estimate", label + " | 2026-08 | {{n}}")
    ref = NumberReference(label="n", row=0, column="estimate", query_ref="q", period="2026-08")
    await check(reader, report, [ref], "identifier_mismatch")
    await check(reader, report, [ref.model_copy(update={"row": 1})])


@pytest.mark.asyncio
@pytest.mark.parametrize("cell", ["{{n}}", "*{{n}}*", "**{{n}}** kg", "***{{n}} kg***"])
async def test_hidden_measure_cannot_replace_the_visible_column(cell):
    reader = evidence(["period", "gross", "net", "unit"], [["2026-08", "800", "650", "kg"]], ("gross", "net"))
    ref = NumberReference(label="n", row=0, column="gross", query_ref="q", period="2026-08")
    report = grid("period | net", "2026-08 | " + cell)
    await check(reader, report, [ref], "column_mismatch")
    await check(reader, report, [ref.model_copy(update={"column": "net"})])
    await check(reader, grid("period | custom", "2026-08 | " + cell), [ref])


@pytest.mark.asyncio
async def test_decorated_heading_does_not_mask_an_existing_column_swap():
    reader = evidence(["period", "unit", "mass", "net"], [["now", "kg", "8", "7"]], ("mass", "net"))
    ref = NumberReference(label="m", row=0, column="mass", query_ref="q", period="now")
    await check(reader, grid("mass | net | net (kg)", "pending | {{m}} | pending"), [ref], "column_mismatch")


@pytest.mark.asyncio
async def test_ambiguous_layout_and_literal_column_names():
    reader = evidence(["period", "unit", "mass", "mass (g)"], [["now", "kg", "8", "memo"]])
    ref = NumberReference(label="m", row=0, column="mass", query_ref="q", period="now")
    await check(reader, grid("mass (g)", "{{m}}"), [ref])
    await check(reader, "mass (g) | unit\n{{m}} | g", [ref])
    await check(reader, "~~~\n" + grid("mass (g) | unit", "{{m}} | g") + "\n~~~", [ref])


@pytest.mark.asyncio
@pytest.mark.parametrize(("heading", "suffix", "wrong"), [
    ("质量（公斤）", "kg", False), ("质量（千克）", "克", True), ("质量（克）", "kg", True),
])
async def test_localized_header_and_unit_inside_manual_citation(heading, suffix, wrong):
    reader = evidence(["period", "质量", "质量_unit"], [["now", "4", "kg"]], ("质量",))
    ref = NumberReference(label="n", row=0, column="质量", query_ref="q", period="now")
    cell = f"4 {suffix}<!-- da-ref: {ref.model_dump_json()} -->"
    await check(reader, grid(heading, cell), [], "unit_mismatch" if wrong else None)


@pytest.mark.asyncio
@pytest.mark.parametrize(("source", "stated", "wrong"), [("m", "km", True), ("m", "m", False), ("unknown", "km", False)])
@pytest.mark.parametrize(("header", "row"), [
    ("distance | distance_unit", "{{d}} | **UNIT**"),
    ("distance | distance_unit", "{{d}} | `UNIT`"),
    ("**distance (UNIT)**", "{{d}}"),
    ("__distance__ | *unit*", "{{d}} | _UNIT_"),
    ("`distance` | **distance_unit**", "{{d}} | `UNIT`"),
    ("*distance（UNIT）*", "{{d}}"),
    ("distance (**UNIT**)", "{{d}}"),
    ("`distance` [UNIT]", "{{d}}"),
])
async def test_styled_table_units(header, row, source, stated, wrong):
    reader = evidence(["period", "distance", "distance_unit"], [["now", "2360", source]], ("distance",))
    ref = NumberReference(label="d", row=0, column="distance", query_ref="q", period="now")
    text = grid(header, row).replace("UNIT", stated)
    await check(reader, text, [ref], "unit_mismatch" if wrong else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("literal", ["**mass (g)**", "mass (g)", "_unit_", "`mass_unit`"])
async def test_literal_query_header_beats_markdown(literal):
    reader = evidence(["period", "mass", "unit", literal], [["now", "5", "kg", "g"]])
    ref = NumberReference(label="m", row=0, column="mass", query_ref="q", period="now")
    text = (grid("**mass (g)**", "{{m}}") if "mass (g)" in literal
            else grid(f"mass | {literal}", "{{m}} | g"))
    await check(reader, text, [ref])
    if literal == "mass (g)":
        await check(reader, grid("mass (**g**)", "{{m}}"), [ref])


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["**g/h**", "kg*m", "g**", "*g**", "** g **", "`**g**`", "g / kg", "~~g~~"])
async def test_no_partial_style_or_composite_unit_inference(label):
    reader = evidence(["period", "mass", "unit"], [["now", "5", "kg"]])
    ref = NumberReference(label="m", row=0, column="mass", query_ref="q", period="now")
    await check(reader, grid("mass | unit", "{{m}} | " + label), [ref])
    await check(reader, grid(f"mass ({label})", "{{m}}"), [ref])


@pytest.mark.asyncio
async def test_styled_mixed_measures_keep_unit_symbols_and_precedence():
    reader = evidence(["period", "mass", "unit", "share", "share_unit"], [["now", "2.36", "kg", "4", "%"]],
                      ("mass", "share"))
    refs = [NumberReference(label=k, row=0, column=k, query_ref="q", period="now") for k in ("mass", "share")]
    header = "**mass (公斤)** | `unit` | _share_ | **share_unit**"
    row = "{{mass}} kg | *千克* | {{share}} | **％**"
    await check(reader, grid("`mass (**g**)`", "{{mass}}"), refs[:1])
    await check(reader, grid(header, row), refs)
    await check(reader, grid(header, row.replace("％", "pp")), refs, "unit_mismatch")
    await check(reader, grid(header, row.replace("千克", "克")), refs, "unit_mismatch")
    await check(reader, grid(header.replace("公斤", "克"), row), refs, "unit_mismatch")


@pytest.mark.asyncio
@pytest.mark.parametrize(("header", "row"), [
    ("mass | unit | **unit**", "{{m}} | g | kg"),
    ("mass | **mass** | unit", "{{m}} | note | g"),
])
async def test_styled_neighbor_does_not_hide_a_literal_unit_conflict(header, row):
    reader = evidence(["period", "mass", "unit"], [["now", "2", "kg"]])
    ref = NumberReference(label="m", row=0, column="mass", query_ref="q", period="now")
    await check(reader, grid(header, row), [ref], "unit_mismatch")
