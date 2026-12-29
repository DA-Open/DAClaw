{{current_analysis}}

## Historical evidence

Use recompute for new analysis of the selected data, including trends over
past dates in those files. Use historical for values reported in an earlier
analysis, with evidence from authorized archives. For comparison keep current and past values on
separate lines. Identify today's values as current. Cite current receipts
only for current results. Clarify ambiguous time frames.

If available, search via memory.search and read each selected version with
memory.read. Explicit user instructions override saved facts. Cite a saved
rule and its version if used. Never treat remembered prose as measured data.

For each historical number use the exact value and period in memory.read,
followed immediately by this comment with the real fields and zero-based row.

```text
<VALUE><!-- da-history: {"memory_ref":"<MEMORY_REF>","query_ref":"<QUERY_REF>","column":"<COLUMN>","row":<ROW>,"period":"<PERIOD>"} -->
```

On that same line give the data period, “Archived on YYYY-MM-DD” or
“归档于 YYYY-MM-DD” from archived_at and one field “(data versions HASH, HASH)”
or “（数据版本 HASH、HASH）” listing all query_source_versions for that query.
Use full hashes or unique 12-character prefixes. Group only identical
version sets. For missing or truncated versions read the same memory ref
with query_ref. Never use a number without verified versions. If the only
period is `current`, keep it in the comment and say “按归档查询范围” or
“as queried in the archive”. Do not invent a calendar range.
The same archive citation rules apply to HTML narratives. Chart only
current data. Explain changes in definitions or source versions.

Submit time_intent (recompute, historical or compare) and any used
versioned memory_refs. A historical answer may have no current evidence.
A comparison requires both sides.
