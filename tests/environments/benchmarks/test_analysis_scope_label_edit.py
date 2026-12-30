import json

from harness.runtime.analysis_cells import compact_line, scope_label_edit


def test_scope_edit_requires_only_label_digits_and_one_cited_scope():
    ref = "art_" + "b" * 32
    sources = {ref: {"columns": ["period", "count"], "id": "q" + "a" * 12}}
    label = "Depot 137 capacity 10 items"

    def cited(scope=label, row=0):
        token = dict(query_ref=ref, row=row, column="count", period=scope, label="count")
        return "4<!-- da-ref: " + json.dumps(token) + " -->"

    def edit(text):
        return scope_label_edit(text, compact_line(text, sources)[1], sources)

    row = f"| {label} | {cited()} |"
    assert edit(row)
    assert not edit(row + " 8 |")
    assert not edit(row + " " + cited(row=1) + " |")
    assert not edit(f"| {label} | {cited('Depot 137')} |")
    assert not edit(f"| {label} | unknown |")
    assert not edit(f"Total 137 is {cited()}")
    assert not edit(f"| {label} | 4<!-- da-ref: {{}} --> |")
