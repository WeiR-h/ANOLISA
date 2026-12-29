# ClawEval Runner Configuration Notes

## Task helper output

`scripts/prompt_task.py` and `scripts/run_task_compare.py` keep the output
stream's encoding and replace characters it cannot represent. If the
comparison summary cannot print both status symbols, it uses `OK` and
`FAIL`. Use `PYTHONIOENCODING=utf-8` to capture a reply without losing
characters when redirecting output to a file.

## OpenClaw config updates

`scripts/configure_openclaw.py` rewrites `openclaw.json` atomically after
validating JSON numbers and repeated keys. Malformed JSON and unreadable paths
already exited with a clean error; configurations nested too deeply to decode
or serialize now do the same instead of printing a `RecursionError` traceback,
leaving the existing file and its permissions untouched with no temporary file.

The same rule applies to `--config`, `OPENCLAW_CONFIG`, the default path, and a
monkeypatched `OPENCLAW_CONFIG` global. Other tools that read or rewrite
`openclaw.json` (`check_openclaw_env.py`, the runner, `setup_env.py`, and
`prompt_task.py`) are out of scope for this change and tracked as a follow-up.

On CPython 3.12+ the C JSON scanner limit depends on C-stack headroom, so
moderately deep JSON (for example depth 2100) may parse and then fail during
serialization; Python 3.14 may parse deeply nested balanced JSON instead of
raising `RecursionError`. Either way the script exits cleanly, with a clean
error (non-object or failed write) or with a clean rewrite.

```bash
cd benchmark/claweval-runner
uv run pytest --noconftest -q \
  tests/test_openclaw_deep_json.py \
  tests/test_configure_openclaw_numbers.py \
  tests/test_configure_scripts_failures.py
```
