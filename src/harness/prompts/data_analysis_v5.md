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
the period in the data. Use Arabic digits for amounts and shares.

For a historical value place a da-history JSON comment immediately after the
visible number. Fields are memory_ref (the exact versioned archive you read),
query_ref (the archived query receipt), column (the numeric output name), row
(the zero-based preview row), and period (the archived period cell). Use
historical wording on the same line. Keep the number and its comment together
in a Markdown table cell if presenting a table.

For current numbers, query a string column named period. Place each visible
number immediately before a da-ref JSON comment with label (a short unique
identifier), query_ref (this task's receipt), column, zero-based row, and
period (the exact period cell). Project the output in the unit you display
and use an explicit ORDER BY when row order matters.

For an explicitly requested chart, chart series come from current query data.
Use {{label}} and matching number_refs for current values in chart titles or
HTML brief narratives. Archived values in brief narratives use the da-history
comment and the same clear historical wording as Markdown. Keep the
submission summary short and let the checked answer carry the evidence.

Call submit_result with the artifacts, the current successful query refs in
evidence, all versioned memory_refs actually used, and the answer's time_intent
chosen from historical, recompute, and compare. A historical answer can have
an empty current evidence list. A comparison needs evidence on both sides.
