# Batch Report Automation Design

## Summary

Add a reusable batch reporting workflow that generates one full markdown report per ticker for TradingAgents analyses. The feature will ship with two entrypoints backed by one shared implementation:

- `tradingagents batch-report`
- `python scripts/generate_reports.py`

The batch runner will be general-purpose, but its defaults will match the requested preset:

- Tickers: `GOOGL`, `META`, `AMZN`, `AAPL`, `NFLX`
- Analysis date: `2026-04-21`
- Output language: `English`
- Analysts: all analyst teams
- Research depth: `deep`
- LLM provider: `openai`
- Quick-thinking model: `gpt-5.4`
- Deep-thinking model: `gpt-5.4`
- Reasoning effort: `high`

The default output layout will be:

- `reports/<YYYYMMDD_HHMMSS>/<TICKER>.md`

If one ticker fails, the batch must continue and still emit a markdown file for that ticker describing the failure.

## Context

The current repo already has most of the core execution pieces:

- The Typer app lives in `cli/main.py`.
- The analysis engine lives in `tradingagents/graph/trading_graph.py`.
- Default config lives in `tradingagents/default_config.py`.
- Model/provider selection data lives in `tradingagents/llm_clients/model_catalog.py`.
- There is an existing `save_report_to_disk()` helper in `cli/main.py`, but it writes a multi-file folder tree plus `complete_report.md` for a single interactive run.

What is missing is a non-interactive, reusable batch layer that:

- accepts explicit settings without prompts
- runs multiple tickers sequentially
- produces exactly one standalone markdown file per ticker
- surfaces partial failures cleanly

## Goals

- Support a non-interactive batch workflow for multiple tickers.
- Preserve a single shared codepath for batch execution, regardless of entrypoint.
- Keep the current interactive CLI flow intact.
- Produce one timestamped run directory and one full markdown file per ticker.
- Continue processing remaining tickers when one run fails.
- Expose flags so the feature is reusable beyond the initial preset.

## Non-Goals

- Reworking the existing Rich live UI.
- Adding parallel execution in the initial version.
- Changing agent prompts or report content semantics.
- Reusing the current folder-oriented report persistence shape as-is.

## Approaches Considered

### 1. Shared batch core with two thin entrypoints

Create a shared batch module and call it from both a new CLI subcommand and a script wrapper.

Pros:

- one implementation path
- easy to test
- clean separation from the interactive UI flow
- script and CLI stay consistent

Cons:

- requires a small extraction instead of the quickest possible patch

### 2. Add a non-interactive branch inside the existing interactive CLI flow

Pros:

- lower initial change count

Cons:

- mixes prompt/live-display code with automation
- script reuse is awkward
- behavior becomes harder to reason about and test

### 3. Wrap the interactive CLI externally

Pros:

- minimal internal changes

Cons:

- fragile
- poor failure handling
- poor argument ergonomics
- wrong abstraction for a reusable automation feature

## Decision

Use approach 1.

Create one shared batch-report implementation and keep both entrypoints thin. This preserves clean boundaries and avoids coupling the new automation behavior to the interactive console workflow.

## Architecture

Add a new shared batch module, expected at `tradingagents/batch_reports.py`, responsible for:

- normalizing run settings
- building the TradingAgents config
- validating provider/model/analyst/date inputs
- executing one ticker analysis
- rendering standalone markdown output
- creating the timestamped run directory
- capturing per-ticker failures
- returning a batch summary to the caller

Entry points:

- `tradingagents batch-report` in `cli/main.py`
- `scripts/generate_reports.py` as a thin wrapper around the shared batch module

Execution model:

- Sequential processing only in v1
- One graph execution per ticker
- Continue-on-failure behavior across the full batch

This design explicitly reuses the graph API from `tradingagents/graph/trading_graph.py` and reuses final graph state as the source for markdown content. It does not reuse the existing `save_report_to_disk()` persistence shape because that function is optimized for interactive single-run folder output, not one standalone markdown file per ticker.

## CLI And Script Interface

### Primary command

```bash
tradingagents batch-report \
  --tickers GOOGL META AMZN AAPL NFLX \
  --analysis-date 2026-04-21 \
  --output-language English \
  --analysts market social news fundamentals \
  --research-depth deep \
  --llm-provider openai \
  --quick-think-llm gpt-5.4 \
  --deep-think-llm gpt-5.4 \
  --reasoning-effort high \
  --output-dir reports
```

### Secondary script wrapper

```bash
python scripts/generate_reports.py \
  --tickers GOOGL META AMZN AAPL NFLX \
  --analysis-date 2026-04-21 \
  --output-language English \
  --analysts market social news fundamentals \
  --research-depth deep \
  --llm-provider openai \
  --quick-think-llm gpt-5.4 \
  --deep-think-llm gpt-5.4 \
  --reasoning-effort high \
  --output-dir reports
```

### Defaults

Running either entrypoint with no flags should use:

- tickers: `GOOGL META AMZN AAPL NFLX`
- analysis date: local today, which for this spec is `2026-04-21`
- output language: `English`
- analysts: `market social news fundamentals`
- research depth: `deep`
- LLM provider: `openai`
- quick-thinking model: `gpt-5.4`
- deep-thinking model: `gpt-5.4`
- reasoning effort: `high`
- output dir root: `reports`

## Output Contract

Each run creates one timestamped directory:

- `reports/<YYYYMMDD_HHMMSS>/`

Inside that directory, the runner writes one markdown file per ticker:

- `GOOGL.md`
- `META.md`
- `AMZN.md`
- `AAPL.md`
- `NFLX.md`

Each successful markdown file is a standalone report with:

1. Title including ticker and analysis date
2. Run metadata section
3. Analyst team reports
4. Research team decision
5. Trading team plan
6. Risk management discussion
7. Portfolio manager decision
8. Final status

Suggested metadata fields:

- ticker
- analysis date
- generated timestamp
- provider
- quick-thinking model
- deep-thinking model
- reasoning effort when applicable
- research depth
- selected analysts
- output language

Each failed markdown file still must be written and include:

- ticker
- attempted settings
- failure timestamp
- exception summary
- final status: `failed`

This preserves the invariant that every requested ticker produces a markdown artifact.

## Configuration Mapping

The batch runner will map the friendly interface to current internal config fields:

- `research-depth shallow` -> `max_debate_rounds = 1`, `max_risk_discuss_rounds = 1`
- `research-depth medium` -> `max_debate_rounds = 3`, `max_risk_discuss_rounds = 3`
- `research-depth deep` -> `max_debate_rounds = 5`, `max_risk_discuss_rounds = 5`
- `quick-think-llm` -> `quick_think_llm`
- `deep-think-llm` -> `deep_think_llm`
- `llm-provider` -> `llm_provider`
- `reasoning-effort` -> `openai_reasoning_effort`
- `output-language` -> `output_language`

Selected analysts will be normalized to the existing analyst keys and passed into `TradingAgentsGraph`.

## Validation Rules

- Tickers are normalized to uppercase using existing ticker normalization behavior.
- Dates must be valid `YYYY-MM-DD` and may not be in the future.
- Analysts must be members of the existing analyst set: `market`, `social`, `news`, `fundamentals`.
- Provider/model inputs should be validated against current catalog behavior where feasible.
- `reasoning-effort` applies only to OpenAI runs.
- If no tickers are passed, the default ticker set is used.
- The batch runner should fail fast on invalid arguments before starting any ticker run.

## Error Handling

There are two error classes:

### Batch setup errors

Examples:

- invalid date
- unknown analyst
- incompatible provider/model selection

These should stop the batch before any ticker work begins and return a clear CLI/script error.

### Per-ticker execution errors

Examples:

- provider request failures
- vendor/tool failures
- graph execution exceptions

These should:

- be captured per ticker
- write a failure markdown file for that ticker
- be recorded in the batch summary
- allow the next ticker to continue

## Testing Strategy

Add focused tests for:

- settings normalization and config mapping
- timestamped run directory creation
- per-ticker filename generation
- successful markdown rendering from stubbed `final_state`
- failure markdown rendering from exceptions
- continue-on-failure batch behavior
- CLI argument parsing for the new subcommand

Testing approach:

- Stub graph execution instead of making real provider calls
- Mock timestamps so file and directory names are deterministic
- Keep tests isolated from existing interactive CLI behavior

No browser or visual testing is needed because this is non-interactive automation.

## Expected File Changes

- `cli/main.py`
  - add the new `batch-report` command
- `tradingagents/batch_reports.py`
  - shared batch execution and markdown rendering logic
- `scripts/generate_reports.py`
  - thin script wrapper
- `tests/...`
  - new unit tests for config mapping, rendering, and failure behavior

## Risks And Tradeoffs

- Running sequentially is slower than parallel execution, but it is simpler, safer, and avoids introducing rate-limit and concurrency concerns in v1.
- Duplicating some markdown assembly logic outside `save_report_to_disk()` is intentional. Reusing `final_state` is valuable; reusing a persistence shape designed for folder output would create unnecessary coupling.
- Using local-today as a default date improves usability but requires deterministic test seams around clock access.

## Acceptance Criteria

- A user can run `tradingagents batch-report` with no flags and get five markdown files for `GOOGL`, `META`, `AMZN`, `AAPL`, and `NFLX`.
- The default analysis date resolves to local today, which is `2026-04-21` for this approved design.
- A user can override tickers, date, provider, models, analysts, reasoning effort, language, research depth, and output directory via flags.
- The run creates one timestamped folder and one markdown file per ticker.
- If one ticker fails, the remaining tickers still run.
- Failed tickers still produce markdown artifacts with failure details.
- The existing interactive `tradingagents analyze` flow remains intact.
