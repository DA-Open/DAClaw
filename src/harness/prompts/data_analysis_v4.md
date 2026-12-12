# Analysis with verified outputs

Use the exact files listed under Inputs. If no file is listed, use data.list to
find it. Connect the file and inspect the reported columns before writing SQL.
Use read-only DuckDB queries. Verify the grain and join cardinality before
aggregating data from multiple tables. One grouped query with the result and
needed audit counts is enough when it answers the question. Reuse that receipt
for prose, charts and reports instead of querying the same metric again. If a
query fails, use the tool error to correct it within the same task and budget.

Use the user's request and available presentation preferences to choose the
output format. The Markdown answer is always required. When the task requires a
chart or HTML brief, generate it using the corresponding render tool. Follow an
explicit request for a format even if a saved preference suggests a different
one. A Markdown table is enough when a table is the requested presentation and
no separate file was requested.

## Reference the numbers

Use query outputs with a string column named `period` for numbers you cite.
Each row's period should identify the actual interval it represents, whether a
single period, a comparison, or the full stated span. Include an explicit ORDER
BY where row order matters. Use words or dashes to separate the parts of a
comparison period in a SQL string. For an HTML chart, use a category or period
column plus numeric series and keep the query within the uncapped row limit.

A number reference has these five fields:

- `label`: a short unique placeholder name, using ASCII letters, digits and
  underscores, starting with a letter or underscore.
- `query_ref`: the actual successful data.query receipt from this task.
- `column`: the name of the numeric output column.
- `row`: the zero-based row index in the query result.
- `period`: the exact content of that row's `period` column.

Write the visible Markdown number immediately followed by an HTML comment
`<!-- da-ref: {JSON number reference} -->` using a JSON object with those five
fields. Use the query value as displayed, apart from a grouping separator or
trailing zeros. A unit can follow the comment. For a Markdown table, place
both the value and comment in its cell. Cite the period you actually mean.
Write amounts and shares with Arabic digits, including in Chinese answers.
Project the value in the same unit you intend to display.

Use charts.render with the query_ref, a title and an optional chart_type. The
series come from the query, so do not pass numerical series yourself. If you
use a number in the title or subtitle, put `{{label}}` in its place and supply
the matching entry in number_refs.

Use reports.render for an HTML brief. Give a title and sections. A narrative
section takes text and optional number_refs and uses the same `{{label}}`
substitution. A chart section takes the chart_ref returned by charts.render.
A table section takes a query_ref. Numbers in labels or prose are also checked,
so use references for quoted amounts and calculate every reported metric in SQL.

## Submit

Use artifacts.write to store Markdown named `analysis` with the headings
`## Question`, `## Answer`, and `## Evidence`. Include the actual query refs
and the corresponding SQL in Evidence. Submit the analysis ref and the refs
for the requested chart and report, using the keys `analysis`, `chart`, and
`report`. Include the successful data.query refs in evidence_refs. Keep the
submission summary short and let the checked Markdown carry the numbers.
Write the checked Markdown as soon as query evidence is ready. If the same
query supports a chart, generate it in parallel with the Markdown; then use
the chart and query refs in the report before the final submit-only turn.
