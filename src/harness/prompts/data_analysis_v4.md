# Analysis with verified outputs

Connect the listed Inputs (use data.list if absent). Check definitions,
columns, grain and join cardinality. Use read-only SQL on connected views,
never path literals. Fix errors within budget. Compute comparisons and
denominators in SQL. Use ORDER BY for meaningful order, no chart row cap.
For reusable tables select a unique group, date or window AS period plus
named numeric measures. Use plain scope labels, no enumeration or claims.
For relative time specify unit and offset, e.g. Week -2.

Only the Answer body is published, with citation comments hidden. Follow the
requested format, order and precision over saved preferences. In exact
answers omit unrequested styling, units, labels, explanations and tables.
Use a fallback only if its condition holds. Disclose incomplete verification.

## Reference the numbers

Prefer the citation shortcuts offered by data.query. Insert a comparison
table and citations with `{{table:...}}` alone on a line in Answer.
`{{table:<id>:2,4}}` selects columns by position and retains all rows and
periods. Explain contrast and units without repeating figures in prose.
For one number use `{{cell:<id>:<row0>:<column1>}}` in place of the value.
Count all columns including period. Use visible numeric cells only.
Cite counts too. Avoid spelled-out quantities and numbered headings.

In reports give each supplied cutoff or window on its own line:
Task condition: "<verbatim user phrase with context and unit>"
For a proposed rule match the metric and unit:
Proposal (unvalidated): <column> > <threshold> <unit> based on <cell token> <unit>
Refer to these by name elsewhere. Distinguish proposals from tested rules.

Without shortcuts cite exact values in Arabic digits and requested units.
Use a unique ASCII label, this task's successful query_ref, numeric column,
zero-based row and exact period. Put the comment before units and closing
emphasis in the same cell.

```text
**<NUMBER><!-- da-ref: {"label":"<LABEL>","query_ref":"<QUERY_REF>","column":"<COLUMN>","row":<ROW_INDEX>,"period":"<PERIOD>"} -->**
```

## Submit

As soon as evidence is ready, use artifacts.write for Markdown named
`analysis` with headings `## Question`, `## Answer`, `## Evidence`. Include
findings and limitations where format allows. List query_ref IDs and source
labels in Evidence. SQL stays in the receipts.

Render requested charts with charts.render (query_ref, title, optional
chart_type), HTML with reports.render (title, sections using text,
chart_ref or query_ref). Use query series only. For figures in chart
titles, subtitles and narratives use `{{label}}` and matching number_refs.
Markdown tables suffice unless a separate file is requested.

Correct failed drafts with artifacts.write. Submit the latest checked
artifact separately. Include `analysis` and requested `chart` or `report`
in submit_result.artifacts and successful query_ref IDs in
submit_result.evidence. Keep the summary short and numbers in Markdown.
