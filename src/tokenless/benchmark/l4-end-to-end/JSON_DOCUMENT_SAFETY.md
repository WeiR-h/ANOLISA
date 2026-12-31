# JSON document safety in L4 analysis helpers

`extract_tool_results.py` and `analyze_reproducibility.py` consume JSON
written by benchmark runs. Malformed,
deeply nested, or oversized integer documents are treated as unreadable input:
the individual document or report/result cell is skipped and a clean diagnostic
is returned instead of a `RecursionError` or `ValueError` traceback.

The reproducibility analyzer skips a cell if its `report.json` is missing.
For flagged attempts without `selection.json` it still checks for an
unpublished `.token-report.*` file. If the operating system denies access
to either document or a read fails, the analyzer reports the path and stops
before writing the output. This keeps a read error from hiding a repeat
or a verdict flip in an existing report.
