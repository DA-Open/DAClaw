from codecs import BOM_UTF8

import pytest

from harness.device_revision import RevisionConflict, apply_revision


def patch(*hunks, target="selection"):
    body = ["*** Begin Patch", f"*** Update File: {target}"]
    for hunk in hunks:
        body.extend(["@@", *hunk])
    return "\n".join(body + ["*** End Patch"])


@pytest.mark.parametrize(("bom", "line_end", "end"), [
    (b"", "\n", ""),
    (BOM_UTF8, "\r\n", "\r\n"),
])
def test_exact_revision_keeps_utf8_bom_and_line_boundaries(bom, line_end, end):
    original = bom + (line_end.join(["备注", "交接 9 箱", "请复核"]) + end).encode()
    proposal = patch([" 备注", "-交接 9 箱", "+交接 12 箱"])
    data, diff = apply_revision(original, proposal)
    assert data == bom + (line_end.join(["备注", "交接 12 箱", "请复核"]) + end).encode()
    assert "-交接 9 箱\n+交接 12 箱" in diff


def test_marker_on_a_source_line_is_treated_as_text():
    original = b"old\n*** End Patch\nunchanged"
    proposal = patch(["-old", "+new", " *** End Patch", "-unchanged", "+changed"])
    assert apply_revision(original, proposal)[0] == b"new\n*** End Patch\nchanged"


@pytest.mark.parametrize(("original", "proposal"), [
    (b"old old\n", patch(["-old", "+new"])),
    (b"old\nold\n", patch(["-old", "+new"])),
    (b"old \n", patch(["-old", "+new"])),
    (b"old\n", patch(["-old", "+new"], target="../outside.txt")),
    (b"old\n", patch(["+new"])),
    (b"a\nb\nc", patch([" a", "-b", "+B"], [" b", "-c", "+C"])),
    (b"old\r\nnew\n", patch(["-old", "+next"])),
    (b"old\n", patch(["-old", "+new"]) + "\n*** Delete File: victim.txt"),
    (b"old\n", patch(["-old", "+new"]).replace("*** End Patch", "*** Add File: victim.txt\n+x\n*** End Patch")),
])
def test_ambiguous_unsafe_or_normalized_patch_has_no_result(original, proposal):
    with pytest.raises(RevisionConflict):
        apply_revision(original, proposal)
