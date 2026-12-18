# Measuring token usage

Orchestration costs more than a single agent, and how much more depends on the repository, the task, and
how many subagents actually spawn. Measure your own runs rather than trusting anyone's single number.

## Where the data comes from

Codex writes one JSONL rollout per thread to `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`, or to
`$CODEX_HOME/sessions` if that is set. The script uses:

| Record | Fields used |
|---|---|
| `session_meta` (first line) | `id`, `session_id` (shared by the root and all its subagents), `source.subagent.thread_spawn.agent_role`, `cwd`, `cli_version` |
| `turn_context` | `model`, `effort`. The last one wins, since subagents start with the parent's settings. |
| `token_usage_record` | per-response `input_tokens`, `cached_input_tokens`, `output_tokens`, `reasoning_output_tokens` |
| `event_msg` / `token_count` | `rate_limits.primary` (5-hour) and `secondary` (7-day) `used_percent`, `plan_type` |

Grouping rollouts by `session_id` gives the full cost of one task with no extra instrumentation.

## Commands

```bash
scripts/token_usage.py sessions                     # orchestrated sessions, newest first
scripts/token_usage.py sessions --all --date 2026-09-12
scripts/token_usage.py report                       # newest session that spawned subagents
scripts/token_usage.py report 01a0954b              # any unique id prefix
scripts/token_usage.py report 01a0954b --format json
scripts/token_usage.py report 01a0954b --format csv >> runs.csv
scripts/token_usage.py compare 01a0954b 7c3e2f10      # A vs B: e.g. the same prompt on plus and lite
```

`--date` limits the scan to one day's folder and is much faster on large histories. Codex's own auto-review
(guardian) threads are shown in the thread count but excluded from totals unless you pass
`--include-auto-review`.

## Estimated cost

Costs appear only if you give the script a price file. No prices are built in, because they change and
differ by account. The script looks for, in order:

1. `--prices FILE` (before the subcommand: `token_usage.py --prices p.json report`)
2. `$CODESAGE_PRICES`
3. `$CODEX_HOME/codesage-prices.json` (default `~/.codex/codesage-prices.json`)

```json
{
  "currency": "USD",
  "per": 1000000,
  "models": {
    "gpt-6-astra":  { "input": 0.0, "cached_input": 0.0, "output": 0.0 },
    "gpt-5.6-luna": { "input": 0.0, "cached_input": 0.0, "output": 0.0 }
  }
}
```

Replace the zeros with the current API rates from your provider's pricing page. `per` is the number of
tokens the rates refer to (1,000,000 for "per 1M tokens"). `cached_input` defaults to `input` if left out.
A key also covers dated variants (`gpt-6-astra` prices `gpt-6-astra-2026-10-01`), and a `"*"` entry
covers any model not listed.

Cost = uncached input × `input` + cached input × `cached_input` + output × `output`. Reasoning tokens are
already part of `output_tokens`, so they are not counted twice. A model with no price shows `?`, and the
total is marked `≥` instead of silently counting it as zero. The CSV gets an `est_cost` column, and the
JSON gets an `est_cost` object per thread.

On ChatGPT Plus and Pro plans this is an API-equivalent estimate. What you actually spend is
rate-limit window, so read it next to the 5h delta.

## Comparing two runs

`compare A B` puts two sessions side by side: subagent count, responses, uncached and cached input,
output, reasoning, wall time, the 5-hour window delta, and estimated cost when prices are available.
The last column shows B relative to A. A per-role table below it shows where the difference comes
from, for example a root on Astra or extra scouts. Both arguments accept any unique id prefix, and
`--date` speeds up the scan when both sessions are on the same day.

## Reading the numbers

- **Look at uncached input and output, not total tokens.** Cache hits are usually more than 90% of input, so totals
  overstate the real work by an order of magnitude.
- **The rate-limit delta is what Plus and Pro users pay with.** Plans are metered on 5-hour and 7-day windows,
  and the token-to-percent mapping is not published. The window is account-wide, so other sessions running
  at the same time inflate it.
- **The root is usually the largest line item.** It stays alive for the whole task and re-reads its context
  on every response. This is why the `plus` and `lite` plans move it to Luna.

## A fair comparison

1. Pick 3–4 representative tasks in one repository, for example a one-file fix, a multi-file feature, a
   cross-component bug, and a change that needs external research. Save the prompts and reuse them verbatim.
2. Run each task with:
   - a baseline root-only run (`[agents] enabled = false`, no skill)
   - each plan you are considering
3. Repeat each combination 2–3 times. Run-to-run variance is large.
4. Use `compare` for a quick A/B of two runs, and append `--format csv` output to one file to compare
   uncached input, output, subagent count, wall time, rate-limit delta, and `est_cost` across many runs. Note the Codex version, because caching behavior changes between releases.

## Reducing usage

In rough order of impact:

1. Use `plus` or `lite` to take the root off Astra.
2. Don't orchestrate small tasks. The skill's triage step should already keep one-file edits solo.
3. Lower `max_concurrent_threads_per_session`.
4. Keep subagent reports short. The role prompts cap their formats, so don't ask for full files or logs.
5. Skip `critic` for low-risk changes that already have good test coverage.
