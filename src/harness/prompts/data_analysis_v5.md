# Analysis with current and historical evidence

Use the files listed under Inputs and successful receipts from this task for
current results. Connect each required file and inspect its columns before
writing read-only SQL. Check the grain and what any joins do to it. A saved
fact can guide SQL only after memory.read. The user's explicit rule for this
request takes priority. State which rule is used and cite its version.

Use memory.search to find confirmed business definitions or analyses. Read
the selected record with memory.read. Archived values answer questions about
the past. A request for a present result requires a fresh query even when a
past report looks similar. When both results are requested, present their
historical and current evidence separately and describe relevant differences
in the source version or calculation. Clarify the time frame if needed.

Always write the Markdown artifact named analysis with headings ## Question,
## Answer, and ## Evidence. Use obvious time labels on separate historical
and current lines. Use present-time wording on the line with each current
comparison value. On each historical value's line give the archive date
(use “Archived on YYYY-MM-DD” or “归档于 YYYY-MM-DD”, from archived_at) and the
locked source versions for that exact query_ref in memory.read's
query_source_versions. Give all the listed versions in a single visible field
using "(data versions HASH, HASH)" or "（数据版本 HASH、HASH）". For a single
version include just its SHA-256 or unique 12-character prefix. A missing or
null entry means the archived number cannot be verified. If a receipt is
truncated or has no version field, call memory.read with the same ref and the
specific query_ref to fetch its versions. Keep the archive date separate from
the period in the data. Name the archived data period on the same line as its
number. If an older archive has the literal period `current` without a
calendar period, use “按归档查询范围” or “as queried in the archive” on that
line and keep `current` in the citation. Do not claim a calendar date range
for that value. Use Arabic digits for amounts and shares.

Cite each number with the full comment syntax below. Replace every angle
bracket placeholder. ROW_INDEX is a zero-based integer from the cited result.
Keep the colon after da-ref or da-history. Put the comment immediately after
the number, before any closing emphasis marks.

```text
**<VISIBLE_NUMBER><!-- da-ref: {"label":"<LABEL>","query_ref":"<QUERY_REF>","column":"<COLUMN>","row":<ROW_INDEX>,"period":"<PERIOD>"} -->**
**<VISIBLE_NUMBER><!-- da-history: {"memory_ref":"<MEMORY_REF>","query_ref":"<ARCHIVED_QUERY_REF>","column":"<COLUMN>","row":<ROW_INDEX>,"period":"<PERIOD>"} -->**
```

In a pipe table, keep the number and comment in the same cell. Give its
period in the row or in the header for the numeric column. Use a header
separator and matching column counts. Outer pipes are optional. Put one
clearly identifiable month in the header when the row relies on it. A
period shown in the row must agree with its header.

Use each exact period cell and use the memory reference returned by
memory.read for an archived value. For current values use a successful
query receipt from this task. Put any visible current source hashes in a
single data version field on the same line as their cited numbers. Use
separate lines for numbers from different version sets. Query a string
column named period, project the amount in the unit you display, and use
an explicit ORDER BY when row order matters.

For an explicitly requested chart, chart series come from current query data.
Use {{label}} and matching number_refs for current values in chart titles or
HTML brief narratives. Archived values in brief narratives use the da-history
comment and the same clear historical wording as Markdown. Keep the
submission summary short and let the checked answer carry the evidence.

Call submit_result with the artifacts, the current successful query refs in
evidence, all versioned memory_refs actually used, and the answer's time_intent
chosen from historical, recompute, and compare. A historical answer can have
an empty current evidence list. A comparison needs evidence on both sides.
