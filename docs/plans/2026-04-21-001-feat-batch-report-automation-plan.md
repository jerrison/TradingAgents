---
title: feat: Add batch report automation
type: feat
status: active
date: 2026-04-21
origin: docs/superpowers/specs/2026-04-21-batch-report-automation-design.md
deepened: 2026-04-21
---

# feat: Add batch report automation

## Overview

Add a non-interactive batch reporting workflow that runs TradingAgents sequentially across multiple tickers and writes one standalone markdown report per ticker into `reports/<YYYYMMDD_HHMMSS>/`. The implementation will introduce one shared batch runner in `tradingagents`, then expose it through both `tradingagents batch-report` and `python scripts/generate_reports.py` without changing the existing interactive `tradingagents analyze` flow.

## Problem Frame

TradingAgents currently supports an interactive single-ticker workflow in `cli/main.py`, plus a folder-oriented `save_report_to_disk()` helper for saving a completed interactive run. That does not satisfy the approved requirements for reusable automation: explicit flags, multiple tickers, one markdown file per ticker, timestamped batch directories, and continue-on-failure behavior. The repo already has the reusable core execution seam in `TradingAgentsGraph.propagate()`, so the missing piece is a thin orchestration and rendering layer that sits above the graph and below the CLI/script entrypoints. This plan implements that layer while preserving existing graph behavior and report content semantics. See origin: `docs/superpowers/specs/2026-04-21-batch-report-automation-design.md`.

## Requirements Trace

- R1. Generate one full markdown report per requested ticker in a single timestamped batch directory.
- R2. Default to `GOOGL META AMZN AAPL NFLX`, local-today analysis date, `English`, all analysts, `deep`, `openai`, `gpt-5.4` quick/deep, and `high` reasoning effort.
- R3. Expose overrides for tickers, date, provider, models, reasoning effort, analysts, depth, language, and output directory.
- R4. Continue processing remaining tickers after a per-ticker failure, while still writing a failure markdown artifact for that ticker.
- R5. Preserve the existing interactive `tradingagents analyze` path.
- R6. Use one shared implementation behind both the CLI subcommand and the script wrapper.

## Scope Boundaries

- No changes to analyst, trader, risk, or portfolio-manager prompts.
- No changes to the Rich live terminal UI used by `analyze()`.
- No parallel batch execution in v1.
- No restructuring of the graph’s existing JSON logging behavior beyond documenting how it coexists with markdown output.
- No attempt to reuse the current folder-oriented `save_report_to_disk()` output shape.

## Context & Research

### Relevant Code and Patterns

- `cli/main.py`
  - Owns the Typer app and current `analyze()` command.
  - `run_analysis()` shows the existing pattern for building a config from user selections.
  - `save_report_to_disk()` provides the current report section ordering and naming conventions.
- `cli/utils.py`
  - Defines interactive ticker normalization, analyst choices, research depth semantics, and provider-specific reasoning options.
  - This file is prompt-oriented and `questionary`-coupled, so new reusable batch logic should not depend on it directly from the `tradingagents` package layer.
- `cli/models.py`
  - Defines the canonical analyst keys via `AnalystType`.
- `tradingagents/default_config.py`
  - Defines the baseline provider/model/language/debate settings and is the correct starting point for batch config assembly.
- `tradingagents/graph/trading_graph.py`
  - Exposes `TradingAgentsGraph(...).propagate(ticker, trade_date)`.
  - Always writes final-state JSON logs to `config["results_dir"]/<ticker>/TradingAgentsStrategy_logs/`.
- `tradingagents/llm_clients/model_catalog.py` and `tradingagents/llm_clients/validators.py`
  - Provide the current “known model” catalog and permissive validation semantics.
  - Unknown models for strict providers warn and continue rather than hard-failing.
- `tradingagents/llm_clients/factory.py`
  - Is the authoritative source for which provider names are actually supported at runtime.
  - Unsupported providers already fail with `ValueError`, so batch argument validation should align with this surface instead of duplicating an unrelated provider list.
- `tests/test_ticker_symbol_handling.py` and `tests/test_model_validation.py`
  - Establish the repo’s current `unittest` style and current validation expectations.

### Institutional Learnings

- No relevant `docs/solutions/` or similar institutional-learning artifacts were present in this repo snapshot.

### External References

- None. The codebase already has strong local patterns for CLI wiring, model validation, and graph invocation, so external research would add little value here.

## Key Technical Decisions

- **Create `tradingagents/batch_reports.py` as the shared seam.**
  - Rationale: keeps non-interactive orchestration out of `cli/main.py` and lets both entrypoints share one implementation.
- **Render markdown from `final_state` with a dedicated formatter instead of adapting `save_report_to_disk()`.**
  - Rationale: the existing helper is optimized for interactive folder output, not one standalone file per ticker.
- **Instantiate the graph in non-debug mode for batch runs.**
  - Rationale: batch mode does not need streaming chunks or live UI updates, and `debug=False` keeps the path simpler.
- **Leave `config["results_dir"]` behavior unchanged.**
  - Rationale: `TradingAgentsGraph` already logs JSON state there. Batch markdown artifacts should live under the explicit `--output-dir` root without changing internal graph logging behavior.
- **Treat invalid argument combinations as hard errors, but preserve permissive unknown-model handling.**
  - Hard errors: invalid date, invalid analyst key, invalid research depth, invalid provider name, and `reasoning-effort` supplied for a non-OpenAI provider.
  - Warnings: unknown model strings for strict providers, matching the existing `validate_model()` / `warn_if_unknown_model()` behavior.
- **Derive supported-provider validation from the same runtime source that graph creation uses.**
  - Rationale: the plan already treats invalid provider names as hard errors, so the implementation should validate against the provider set accepted by `create_llm_client()` rather than maintaining a second, potentially drifting whitelist in the CLI or script layer.
- **Resolve "today" and the batch timestamp from one shared clock seam inside the batch module.**
  - Rationale: the feature has two user-visible time-derived behaviors -- default analysis date and output directory naming. A single shared clock source keeps CLI and script behavior aligned and makes tests deterministic without relying on wall-clock timing.
- **Return a non-zero process status when any ticker fails, even though the batch continues.**
  - Rationale: preserves automation friendliness while still generating all requested artifacts.
- **Keep the script wrapper near-zero logic.**
  - Rationale: the script should delegate into a testable helper rather than creating a second parser or execution path.
- **Handle empty section content separately from true execution failure.**
  - Rationale: `final_state` may legally contain empty strings for some sections. The renderer should omit blank sections rather than treating missing content as a ticker failure.
- **Treat filesystem write failures as their own failure path in the batch summary.**
  - Rationale: graph execution can succeed while artifact persistence fails. The summary and exit status must distinguish these from upstream analysis failures so operators can tell whether the problem was model/tool execution or local I/O.

## Open Questions

### Resolved During Planning

- **Should batch mode reuse the graph’s existing logging path?**
  - Yes. Keep JSON logs in `config["results_dir"]` and treat `reports/<timestamp>/` as the user-facing markdown output root.
- **Should unknown strict-provider model names hard-fail?**
  - No. Keep current warning-and-continue semantics for unknown models; only incompatible argument combinations should fail fast.
- **Should partial batch failures still return success to the shell?**
  - No. Continue through the full ticker list, write all artifacts, then exit non-zero if any ticker failed.
- **What is the authoritative source for supported provider names?**
  - Use the provider surface accepted by `tradingagents.llm_clients.factory.create_llm_client()` so batch validation matches runtime behavior.
- **How should empty report sections be handled?**
  - Omit empty sections from the rendered markdown instead of writing blank headings or misclassifying the ticker as failed.

### Deferred to Implementation

- **Exact Typer declaration for multi-value ticker and analyst options**
  - The implementation should preserve the approved behavior and defaults, but the final option declaration can follow the most ergonomic Typer-compatible shape once the command is wired. This is a parser-detail decision, not a product-scope decision.
- **Console summary formatting**
  - The batch command should print a concise human-readable summary, but the exact line formatting can be decided during implementation.

## High-Level Technical Design

> *This illustrates the intended approach and is directional guidance for review, not implementation specification. The implementing agent should treat it as context, not code to reproduce.*

```mermaid
sequenceDiagram
    actor User
    participant Entry as CLI / Script Entry
    participant Batch as tradingagents.batch_reports
    participant Graph as TradingAgentsGraph
    participant FS as Filesystem

    User->>Entry: invoke batch run with defaults or overrides
    Entry->>Batch: normalized batch settings
    Batch->>FS: create reports/<timestamp>/

    loop each ticker in requested order
        Batch->>Graph: build config + propagate(ticker, analysis_date)
        alt success
            Graph-->>Batch: final_state
            Batch->>FS: write <TICKER>.md
        else failure
            Graph--xBatch: raise exception
            Batch->>FS: write failure <TICKER>.md
        end
    end

    Batch-->>Entry: summary (paths, counts, failures)
    Entry-->>User: concise summary + process exit status
```

## Implementation Units

- [ ] **Unit 1: Add shared batch settings and markdown rendering**

**Goal:** Establish a reusable, non-interactive batch module that owns defaults, settings normalization, config mapping, and the one-file-per-ticker markdown contract.

**Requirements:** R1, R2, R3, R6

**Dependencies:** None

**Files:**
- Create: `tradingagents/batch_reports.py`
- Test: `tests/test_batch_reports.py`

**Approach:**
- Define a small internal settings model for:
  - tickers
  - analysis date
  - output language
  - analysts
  - research depth
  - provider
  - quick/deep model ids
  - reasoning effort
  - output root
- Add one shared clock seam used for both default analysis-date resolution and batch directory timestamp generation.
- Encode the approved defaults inside the shared module so both entrypoints inherit the same preset.
- Build config dictionaries by copying `DEFAULT_CONFIG` and mapping user-facing depth/provider/reasoning fields onto current internal config keys.
- Validate provider names against the runtime-supported provider set rather than a duplicated command-layer list.
- Keep the batch module independent from `questionary` and other interactive-only helpers in `cli/utils.py`.
- Add dedicated markdown renderers for:
  - successful per-ticker reports
  - failure reports with attempted settings and exception summary
- Reuse section names and ordering from `save_report_to_disk()` where that helps preserve report familiarity, but omit headings whose corresponding content is empty.

**Patterns to follow:**
- `tradingagents/default_config.py` for config shape and defaults
- `cli/main.py` `run_analysis()` for current config assembly
- `cli/main.py` `save_report_to_disk()` for report section grouping
- `tradingagents/llm_clients/factory.py` for supported-provider truth
- `tests/test_model_validation.py` for test style

**Test scenarios:**
- Default settings resolve to the approved preset, including `2026-04-21` when the clock is fixed to local today.
- Research depth maps to the existing numeric debate settings (`1`, `3`, `5`).
- Output markdown includes metadata plus ordered analyst/research/trading/risk/portfolio sections.
- Output markdown omits blank sections when `final_state` contains empty strings or absent optional fields.
- Failure markdown includes ticker, attempted settings, failure timestamp, error summary, and `failed` final status.
- Invalid argument combinations are rejected before any graph execution is attempted.
- Supported-provider validation stays aligned with the runtime factory surface.

**Verification:**
- A caller can construct normalized batch settings and receive a config object plus deterministic markdown text without touching the interactive CLI flow.

- [ ] **Unit 2: Implement sequential batch execution and artifact writing**

**Goal:** Run the graph once per ticker, persist one markdown artifact per ticker, continue through failures, and return a machine-usable batch summary.

**Requirements:** R1, R3, R4, R6

**Dependencies:** Unit 1

**Files:**
- Modify: `tradingagents/batch_reports.py`
- Test: `tests/test_batch_reports.py`

**Approach:**
- Create a batch runner that:
  - computes one batch timestamp at startup
  - creates `reports/<timestamp>/`
  - preserves caller-specified ticker order
  - runs each ticker sequentially in `debug=False`
  - writes `<TICKER>.md` on both success and failure
  - collects per-ticker status, path, and any exception summary in a return structure
- Keep graph-side JSON logging untouched so `TradingAgentsGraph` continues writing to its configured `results_dir`.
- Preflight the output root and batch directory before starting ticker execution so obvious local I/O failures happen once, early, and clearly.
- Ensure the runner isolates per-ticker failures:
  - catch exceptions around one ticker’s graph invocation and markdown persistence
  - write a failure artifact for that ticker
  - move on to the next ticker
- Track graph execution failures and markdown persistence failures distinctly inside the batch summary, even though both count as ticker failures for exit-status purposes.
- Expose a final summary object the CLI/script can use to print results and determine exit status.

**Patterns to follow:**
- `tradingagents/graph/trading_graph.py` for graph initialization and propagation shape
- `cli/main.py` post-analysis persistence flow for path creation conventions

**Test scenarios:**
- A mixed batch with one stubbed failing ticker still writes markdown files for all requested tickers.
- The batch runner uses a single timestamped directory for the whole run.
- Successful reports and failure reports coexist correctly in the same batch directory.
- The returned summary distinguishes total, succeeded, failed, and output paths.
- The returned summary distinguishes graph execution failures from local file-write failures.
- File names use normalized uppercase ticker symbols.

**Verification:**
- A stubbed batch run over multiple tickers produces one markdown file per ticker and a summary that accurately reflects partial failure.

- [ ] **Unit 3: Wire the CLI subcommand and script wrapper**

**Goal:** Expose the shared batch runner through both supported entrypoints while keeping `analyze()` unchanged and making automation outcomes visible to humans and shell callers.

**Requirements:** R2, R3, R5, R6

**Dependencies:** Unit 2

**Files:**
- Modify: `cli/main.py`
- Create: `scripts/generate_reports.py`
- Modify: `README.md`
- Test: `tests/test_batch_report_cli.py`

**Approach:**
- Add a new Typer subcommand in `cli/main.py` that:
  - parses non-interactive batch options
  - delegates directly into `tradingagents.batch_reports`
  - prints a concise summary including the output directory and per-ticker status
  - exits zero only when every ticker succeeds
- Keep `analyze()` and the interactive prompt flow untouched.
- Implement the script wrapper as a thin adapter around the same shared batch entry helper so it does not create a second execution path or a second exit-status policy.
- Update `README.md` to document:
  - the new batch command
  - default behavior
  - one-markdown-per-ticker output layout
  - continue-on-failure semantics
  - non-zero exit behavior when any ticker fails

**Patterns to follow:**
- Existing Typer command registration in `cli/main.py`
- `pyproject.toml` console-script setup, which already routes `tradingagents` to the Typer app

**Test scenarios:**
- The new subcommand passes parsed options through to the shared runner with the expected defaults.
- The subcommand preserves the existing interactive command registration.
- Partial-failure summaries surface the failed ticker set and return a non-zero status.
- Both entrypoints derive default analysis date and timestamped output behavior from the same shared batch helper.
- The script wrapper delegates into the same shared helper rather than duplicating batch logic.

**Verification:**
- A user can invoke either entrypoint non-interactively, get the same behavior, and detect partial failure from the process result.

- [ ] **Unit 4: Add regression coverage for validation edges and output contract**

**Goal:** Lock down the fragile edges that are most likely to regress: argument validation, model warning behavior, and artifact naming/formatting.

**Requirements:** R1, R2, R3, R4, R5

**Dependencies:** Unit 3

**Files:**
- Modify: `tests/test_batch_reports.py`
- Modify: `tests/test_batch_report_cli.py`

**Approach:**
- Add targeted unit coverage for:
  - invalid future dates
  - invalid analyst names
  - invalid `reasoning-effort` usage with non-OpenAI providers
  - unknown strict-provider models warning without hard failure
  - deterministic output directory naming with a mocked clock
  - coexistence of success/failure markdown artifacts in the same batch
- Keep tests isolated from live provider calls by stubbing graph execution and timestamps.
- Stay within the repo’s current `unittest` style for consistency with existing tests.

**Patterns to follow:**
- `tests/test_ticker_symbol_handling.py`
- `tests/test_model_validation.py`

**Test scenarios:**
- Unknown OpenAI model ids emit a warning path but still allow batch settings to proceed.
- Invalid OpenAI-specific reasoning options on non-OpenAI providers stop before any ticker execution.
- The generated directory matches `reports/<YYYYMMDD_HHMMSS>/` for a fixed clock.
- Success and failure markdown outputs preserve the invariant of one file per requested ticker.
- Empty report sections do not render blank headers in successful ticker outputs.
- File-write failures are surfaced distinctly in the batch summary and drive a non-zero process result.

**Verification:**
- The automated test suite covers both the happy path and the main operational failure modes without relying on networked LLM calls.

## System-Wide Impact

- **Interaction graph:** Adds two new entrypoints that both converge on one shared batch module; no graph topology or agent sequencing changes.
- **Error propagation:** Fatal argument/setup errors stop the run before any ticker work. Per-ticker execution errors are captured, written to markdown, and reported in the final summary.
- **Error propagation:** Fatal argument/setup errors stop the run before any ticker work. Per-ticker execution and per-ticker file-write errors are both reported in the final summary, but only the former should generate analysis-failure content.
- **State lifecycle risks:** Batch output directories may contain a mix of successful and failed reports by design. The runner must avoid deleting successful artifacts when later tickers fail.
- **API surface parity:** CLI subcommand and script wrapper must continue to accept the same defaults and override set because they are two faces of one feature.
- **API surface parity:** Provider validation, date defaulting, and exit-status rules must live in the shared batch helper so CLI and script do not drift.
- **Integration coverage:** Unit tests must prove mixed-success batches, deterministic output naming, and the coexistence of graph JSON logs with the new markdown output path.

## Risks & Dependencies

- **Long-running sequential runs:** Five deep OpenAI analyses can take significant time. This is acceptable for v1 but should be called out in docs.
- **Model catalog drift:** Strict hard-fail validation on model names would make the feature brittle as model catalogs evolve. Preserving warning semantics avoids blocking newer-but-valid model ids.
- **Provider-surface drift:** If the plan validates provider names from a duplicated list instead of the runtime factory surface, the CLI could reject combinations the runtime would actually support. Mitigation: derive provider validation from `tradingagents/llm_clients/factory.py` or a shared constant extracted from it.
- **Typer multi-value ergonomics:** The command-layer parser may need a pragmatic option shape for list inputs. This is contained to the entrypoint layer and does not affect the shared batch core.
- **Graph-side logs remain elsewhere:** Users may see markdown reports in `reports/...` and JSON logs in the configured `results_dir`. Documentation should make that split explicit.
- **Filesystem write failures:** Local permission or disk issues can prevent artifact creation after a successful analysis. Mitigation: preflight the output root, surface write failures separately in the summary, and treat them as non-zero-exit conditions.

## Documentation / Operational Notes

- Document the new batch command in `README.md` after the interactive CLI section.
- Note that the batch command continues after per-ticker failures but returns a non-zero process status if any ticker fails.
- Note that internal graph JSON logs continue to write to the configured `results_dir` independently of markdown report output.
- No rollout flag is needed; this is a new additive interface surface.

## Sources & References

- **Origin document:** [docs/superpowers/specs/2026-04-21-batch-report-automation-design.md](/Users/jerrison/00-projects/05-investing/00-TradingAgents/docs/superpowers/specs/2026-04-21-batch-report-automation-design.md)
- Related code: [cli/main.py](/Users/jerrison/00-projects/05-investing/00-TradingAgents/cli/main.py)
- Related code: [cli/utils.py](/Users/jerrison/00-projects/05-investing/00-TradingAgents/cli/utils.py)
- Related code: [cli/models.py](/Users/jerrison/00-projects/05-investing/00-TradingAgents/cli/models.py)
- Related code: [tradingagents/default_config.py](/Users/jerrison/00-projects/05-investing/00-TradingAgents/tradingagents/default_config.py)
- Related code: [tradingagents/graph/trading_graph.py](/Users/jerrison/00-projects/05-investing/00-TradingAgents/tradingagents/graph/trading_graph.py)
- Related code: [tradingagents/llm_clients/model_catalog.py](/Users/jerrison/00-projects/05-investing/00-TradingAgents/tradingagents/llm_clients/model_catalog.py)
- Related code: [tradingagents/llm_clients/validators.py](/Users/jerrison/00-projects/05-investing/00-TradingAgents/tradingagents/llm_clients/validators.py)
- Related tests: [tests/test_ticker_symbol_handling.py](/Users/jerrison/00-projects/05-investing/00-TradingAgents/tests/test_ticker_symbol_handling.py)
- Related tests: [tests/test_model_validation.py](/Users/jerrison/00-projects/05-investing/00-TradingAgents/tests/test_model_validation.py)
