---
title: feat: Parallelize batch report processing
type: feat
status: active
date: 2026-04-22
origin: docs/superpowers/specs/2026-04-22-parallel-batch-report-design.md
deepened: 2026-04-22
---

# feat: Parallelize batch report processing

## Overview

Refactor the current batch-report execution core so requested tickers are processed in parallel by default, with adaptive concurrency control under provider rate limiting. The existing entrypoints, settings normalization, and one-markdown-file-per-ticker output contract remain intact; the substantive change is inside `tradingagents/batch_reports.py`, where the sequential ticker loop becomes a centrally managed adaptive scheduler.

## Problem Frame

The current batch-report feature is already implemented and user-facing, but it executes tickers sequentially inside `run_batch_reports()`. That leaves batch runtime unnecessarily high for multi-ticker jobs and does not match the approved follow-up behavior: start all requested tickers concurrently, retry rate-limited tickers with exponential backoff and jitter, reduce concurrency under throttling, and ramp it back up after recovery. The plan therefore needs to preserve the current public surface while replacing the internal orchestration model with a scheduler that is deterministic enough to test and robust enough to handle mixed success, transient throttling, and terminal failures. See origin: `docs/superpowers/specs/2026-04-22-parallel-batch-report-design.md`.

## Requirements Trace

- R1. Requested tickers begin in parallel by default.
- R2. Rate-limited ticker attempts retry automatically with exponential backoff and jitter.
- R3. Global concurrency is reduced when rate limiting is detected.
- R4. Global concurrency ramps back up after recovery.
- R5. Existing entrypoints and output layout remain intact.
- R6. Rate-limited tickers do not emit failure markdown while still retryable.
- R7. Terminal non-rate-limit failures still produce failure markdown and do not stop the rest of the batch.
- R8. Final summaries remain stable in requested ticker order.

## Scope Boundaries

- No new user-facing concurrency flags in this change.
- No async rewrite of the graph stack.
- No process-per-ticker or external queue design.
- No change to markdown report structure beyond timing of when success/failure artifacts are written.
- No change to CLI/script argument names or defaults.

## Context & Research

### Relevant Code and Patterns

- `tradingagents/batch_reports.py`
  - Already owns settings normalization, config assembly, markdown rendering, output-directory creation, and terminal result summaries.
  - `run_batch_reports()` is currently the exact seam to replace; everything above it can stay thin.
- `tradingagents/graph/trading_graph.py`
  - `TradingAgentsGraph.__init__()` calls `set_config(self.config)` before graph execution and log setup.
  - This means the batch scheduler must treat graph config as a batch-scoped shared input, not a per-ticker mutable input.
- `tradingagents/dataflows/config.py`
  - Stores config in module-global `_config`, and downstream helpers read it via `get_config()`.
  - Parallel ticker attempts are therefore only safe when every worker sees the same batch-level config values.
- `tradingagents/agents/utils/agent_utils.py`
  - User-facing language selection already reads from `get_config()`, confirming that worker behavior depends on the shared config seam.
- `tests/test_batch_reports.py`
  - Already stubs graph execution and filesystem writes, making it the right place to add scheduler-level coverage without real provider calls.
- `tests/test_batch_report_cli.py`
  - Verifies the CLI and script wrapper stay thin and keep delegating into the shared batch module.
- `cli/main.py`
  - Exposes the `batch-report` command but does not need to absorb scheduler complexity.
- `scripts/generate_reports.py`
  - Delegates directly to the shared batch module and should stay near-zero logic.
- `tradingagents/dataflows/stockstats_utils.py`
  - Contains `yf_retry()`, a small local precedent for exponential backoff on rate limits.
  - The batch scheduler should mirror that intent at a higher orchestration layer, but without inheriting its fixed retry-count policy.

### Institutional Learnings

- No `docs/solutions/` or similar institutional-learning artifacts were present in this repo snapshot.

### External References

- None. The repo already provides the relevant local seams: synchronous graph execution, retry precedent, and current batch-module boundaries.

## Key Technical Decisions

- **Use a central scheduler loop in the parent thread rather than self-rescheduling worker threads.**
  - Rationale: concurrency caps, retry timing, and final ordering become much easier to reason about and test when one controller owns dispatch and rescheduling.
- **Use in-process threads for one-attempt work units.**
  - Rationale: graph execution is synchronous and network-bound today, so threads provide practical concurrency without forcing an async rewrite, provided every attempt shares the same batch-scoped config values.
- **Compute one immutable graph config per batch run and share it across all ticker attempts.**
  - Rationale: the graph stack mirrors config through `tradingagents.dataflows.config`, so thread-based parallelism is only safe here because the batch feature already uses one provider/model/language/depth configuration for all requested tickers in a run.
- **Represent work as “attempt jobs,” not “ticker threads.”**
  - Rationale: rate-limited tickers need to be rescheduled with new eligibility times, so one ticker may produce several attempts before terminal completion.
- **Keep result aggregation and markdown persistence in the scheduler thread.**
  - Rationale: worker attempts should return typed results, while the controller owns file writes and summary state. This avoids write contention and keeps terminal state transitions deterministic.
- **Maintain stable final ordering by ticker request order, not completion order.**
  - Rationale: parallel completion order will vary, but the summary and result tuple should stay predictable for users and tests.
- **Reduce concurrency on each rate-limit event down to a floor of `1`, and increase it by one step after successful recovery.**
  - Rationale: this is the requested behavior and is simple enough to implement without unstable heuristics.
- **Treat rate-limit classification as a dedicated helper.**
  - Rationale: provider-specific wording will evolve, so the scheduler should depend on one classifier seam rather than scattering string matching across attempt handling.
- **Classify rate limits using structured exception signals first and normalized message text second.**
  - Rationale: this repo mixes OpenAI-compatible, Anthropic, Google, and data-vendor code paths without a single normalized exception wrapper, so the helper should prefer explicit status/code indicators when present and only fall back to text markers like `429` or `rate limit`.

## Open Questions

### Resolved During Planning

- **Where should adaptive concurrency live?**
  - Inside `tradingagents/batch_reports.py`, not in the CLI or script wrapper.
- **Should workers write markdown directly?**
  - No. Workers should return typed attempt outcomes; the scheduler should own output files and terminal result aggregation.
- **How is thread-based parallelism bounded safely with the current config seam?**
  - By computing one batch-wide graph config once and sharing that same config across all worker attempts. This plan does not support per-ticker config variation inside one batch run.
- **How should the scheduler restore concurrency?**
  - One step at a time after successful completions, never above the original starting cap.
- **What should happen when a ticker is rate-limited repeatedly?**
  - It remains retryable indefinitely, with exponential backoff and jitter, until a non-rate-limit error or a successful completion.
- **How should the rate-limit classifier avoid false positives across providers?**
  - The helper should first inspect structured signals such as known rate-limit exception types or attached HTTP status/code values, then fall back to normalized message matching when the upstream exception surface is opaque.

### Deferred to Implementation

- **Exact backoff constants**
  - The implementation should choose concrete base delay, jitter range, and optional max-delay constants while preserving the approved retry shape. These are tuning details, not product-scope decisions.
- **Exact internal helper names**
  - Helper/function names can be decided during refactor as long as the controller/worker boundary and behavior stay aligned with this plan.

## High-Level Technical Design

> *This illustrates the intended approach and is directional guidance for review, not implementation specification. The implementing agent should treat it as context, not code to reproduce.*

```mermaid
flowchart TD
    A[Batch settings] --> B[Create output dir and scheduler state]
    B --> C[Eligible job queue ordered by next run time]
    C --> D{Active attempts below current cap?}
    D -->|yes| E[Dispatch attempt to thread pool]
    D -->|no| F[Wait for next completion or next eligible retry time]
    E --> G[Attempt result returns to controller]
    G --> H{Result type}
    H -->|success| I[Write success markdown and mark ticker complete]
    H -->|rate limited| J[Reduce cap, compute backoff+jitter, requeue ticker]
    H -->|terminal analysis failure| K[Write failure markdown and mark terminal failure]
    H -->|write failure| L[Mark terminal write failure and surface in summary]
    I --> M[Optionally ramp cap up by one]
    J --> C
    K --> C
    L --> C
    M --> C
```

## Implementation Units

- [x] **Unit 1: Refactor batch execution into scheduler-friendly attempt primitives**

**Goal:** Replace the current monolithic sequential loop with a structure that separates one ticker attempt from the orchestration logic needed for retries and adaptive concurrency.

**Requirements:** R1, R2, R3, R4, R6, R7, R8

**Dependencies:** None

**Files:**
- Modify: `tradingagents/batch_reports.py`
- Test: `tests/test_batch_reports.py`

**Approach:**
- Extract a per-attempt helper that:
  - builds the graph
  - executes one ticker attempt
  - returns a typed outcome rather than mutating global batch state
- Compute the graph config once per batch run and pass that same immutable config object, or an equivalent immutable copy, into every ticker attempt.
- Add scheduler-owned state structures for:
  - requested ticker order
  - current concurrency cap
  - original starting cap
  - pending retry eligibility times
  - terminal per-ticker results
- Introduce a dedicated rate-limit classifier helper and a backoff-delay helper.
- Audit current `get_config()` consumers touched by graph execution and make the batch-scoped config assumption explicit in code comments or helper boundaries where needed.
- Keep markdown rendering helpers unchanged where possible; only the timing of invocation should move to the controller path.

**Patterns to follow:**
- `tradingagents/batch_reports.py` current separation between settings, rendering, and summary formatting
- `tradingagents/dataflows/stockstats_utils.py` `yf_retry()` as the local exponential-backoff precedent
- `tests/test_batch_reports.py` current graph-stubbing pattern

**Test scenarios:**
- One attempt helper can return success, terminal analysis failure, and rate-limited outcomes without writing files directly.
- Rate-limit classification is isolated enough to unit-test with structured status/code signals plus representative exception messages.
- Unknown or empty exceptions with no rate-limit signal are treated as terminal analysis failures.
- Stable ticker ordering is preserved in the internal result model regardless of eventual completion order.
- All worker attempts in one batch receive the same graph-config values.

**Verification:**
- `tradingagents/batch_reports.py` has a clear worker/controller boundary, with the controller owning terminal result aggregation and artifact writes.

- [x] **Unit 2: Implement adaptive parallel scheduler with retry rescheduling**

**Goal:** Add the central scheduler that dispatches attempts concurrently, backs off rate-limited tickers, lowers concurrency under pressure, and ramps it back up after recovery.

**Requirements:** R1, R2, R3, R4, R6, R7, R8

**Dependencies:** Unit 1

**Files:**
- Modify: `tradingagents/batch_reports.py`
- Test: `tests/test_batch_reports.py`

**Approach:**
- Use a bounded in-process thread pool for one-attempt work items, with worker inputs limited to batch-scoped config plus ticker-specific attempt metadata.
- Keep a controller loop in the parent thread that:
  - dispatches eligible attempts up to the current concurrency cap
  - waits for completions or retry eligibility
  - reschedules rate-limited tickers instead of failing them
  - lowers the concurrency cap on rate-limit events
  - increases the cap one step at a time after successful completions
- Keep output writing in the controller path so success/failure markdown is only written when the ticker reaches a terminal state.
- Ensure the scheduler can continue making progress even when one ticker remains heavily rate-limited by allowing the rest of the batch to finish independently.

**Patterns to follow:**
- Existing `BatchRunResult` / `TickerRunResult` structures in `tradingagents/batch_reports.py`
- Current output-directory and report-path handling in `run_batch_reports()`

**Test scenarios:**
- Multiple tickers dispatch immediately when the initial cap equals the requested ticker count.
- A rate-limited ticker is requeued with backoff and does not emit failure markdown prematurely.
- Concurrency falls from the initial cap toward `1` under repeated rate-limit events.
- Concurrency ramps back up by one step after successful recoveries.
- The scheduler emits at most one terminal markdown artifact per ticker even when retries precede completion.
- Structured rate-limit exceptions are retried, while unrelated exceptions fail terminally on first completion.
- A batch with one eventually successful rate-limited ticker and one terminally failed ticker still completes with stable final ordering.
- Write failures are still terminal and remain distinct from analysis failures in the final summary.

**Verification:**
- `run_batch_reports()` behaves as an adaptive scheduler rather than a sequential loop, while preserving the same external output contract.

- [x] **Unit 3: Preserve interface stability and update behavior-facing docs/tests**

**Goal:** Keep the public surfaces unchanged while documenting and locking in the new default-parallel behavior.

**Requirements:** R1, R4, R5, R8

**Dependencies:** Unit 2

**Files:**
- Modify: `tests/test_batch_reports.py`
- Modify: `tests/test_batch_report_cli.py`
- Modify: `README.md`

**Approach:**
- Extend the batch test suite with scheduler-focused deterministic coverage rather than introducing a new testing style.
- Leave CLI and script argument surfaces unchanged, but add/adjust tests to confirm they still delegate into the shared batch helper without new interface drift.
- Update the README batch-report section to state that ticker processing is parallel by default and that rate-limit handling now backs off, reduces concurrency, and ramps up again automatically.

**Patterns to follow:**
- Existing CLI delegation tests in `tests/test_batch_report_cli.py`
- Existing batch-report documentation section in `README.md`

**Test scenarios:**
- CLI and script wrapper tests still pass without new required flags or changed option names.
- README examples remain aligned with the unchanged command surface.
- Summary ordering remains stable even though execution is parallel underneath.

**Verification:**
- Public entrypoints remain stable, and the new behavior is documented accurately enough that a user understands parallel-by-default execution and adaptive retry behavior.

## System-Wide Impact

- **Interaction graph:** No graph topology changes. Each ticker still uses the same `TradingAgentsGraph` execution path; only scheduling across tickers changes.
- **Shared configuration seam:** `TradingAgentsGraph` currently pushes config into `tradingagents.dataflows.config`, and downstream helpers read it via `get_config()`. This plan assumes one batch-wide immutable config shared across all ticker attempts.
- **Error propagation:** Rate-limit failures become transient scheduler events instead of immediate terminal ticker failures. Non-rate-limit and write failures remain terminal.
- **State lifecycle risks:** Shared scheduler state becomes the main correctness risk. Mutable state such as active attempts, retry eligibility, concurrency cap, and terminal artifact creation must remain controller-owned or otherwise synchronized.
- **API surface parity:** CLI and script entrypoints should remain untouched behaviorally except for the internal execution becoming parallel by default.
- **Integration coverage:** Unit tests need to validate concurrency adaptation, retry timing behavior, stable final ordering, and non-premature failure artifact creation.

## Risks & Dependencies

- **Scheduler complexity:** This is a bigger internal change than the original sequential runner. Mitigation: keep one controller, one worker-attempt abstraction, and deterministic tests.
- **Timing-sensitive tests:** Parallel behavior can be flaky if tests rely on real sleeps or wall-clock timing. Mitigation: inject clock/backoff seams and keep tests fully stubbed.
- **Thread-safety mistakes:** Shared mutable state can drift if workers mutate batch state directly. Mitigation: keep controller-owned state and treat workers as pure attempt executors returning typed results.
- **Global config coupling:** `TradingAgentsGraph` and helper utilities rely on module-global config reads. Mitigation: compute one batch-wide config once, keep worker-visible config identical across attempts, and treat per-ticker config divergence as out of scope for this change.
- **Sustained throttling:** No fixed retry cap means long-running batches under constant provider throttling. Mitigation: adaptive concurrency downshift, eventual floor at `1`, and clear documentation that the batch may run longer rather than failing early.
- **Classifier drift across providers:** This repo uses mixed LLM and data-vendor stacks without a unified exception type. Mitigation: prefer structured status/code signals when available, fall back to normalized message matching, and add helper-level tests for false positives and false negatives.
- **Doc drift from current interface:** The README and prior spec used more generic flag shapes in places. Mitigation: base documentation updates on the actual implemented CLI (`--ticker`, `--analyst`) rather than idealized command forms.

## Documentation / Operational Notes

- Update the current README batch-report section instead of creating a new doc surface.
- Explain that the batch now processes tickers in parallel by default.
- Explain that rate limits trigger retries plus adaptive concurrency reduction and gradual ramp-up.
- Keep docs aligned with the actual CLI surface (`--ticker`, `--analyst`) while describing the new scheduler behavior.
- No additional production/runtime monitoring is required because this is a local CLI/reporting workflow, not a deployed service path.

## Sources & References

- **Origin document:** [docs/superpowers/specs/2026-04-22-parallel-batch-report-design.md](/Users/jerrison/00-projects/05-investing/00-TradingAgents/docs/superpowers/specs/2026-04-22-parallel-batch-report-design.md)
- Related code: [tradingagents/batch_reports.py](/Users/jerrison/00-projects/05-investing/00-TradingAgents/tradingagents/batch_reports.py)
- Related code: [tradingagents/graph/trading_graph.py](/Users/jerrison/00-projects/05-investing/00-TradingAgents/tradingagents/graph/trading_graph.py)
- Related code: [tradingagents/dataflows/config.py](/Users/jerrison/00-projects/05-investing/00-TradingAgents/tradingagents/dataflows/config.py)
- Related code: [tradingagents/agents/utils/agent_utils.py](/Users/jerrison/00-projects/05-investing/00-TradingAgents/tradingagents/agents/utils/agent_utils.py)
- Related code: [cli/main.py](/Users/jerrison/00-projects/05-investing/00-TradingAgents/cli/main.py)
- Related code: [scripts/generate_reports.py](/Users/jerrison/00-projects/05-investing/00-TradingAgents/scripts/generate_reports.py)
- Related code: [tradingagents/dataflows/stockstats_utils.py](/Users/jerrison/00-projects/05-investing/00-TradingAgents/tradingagents/dataflows/stockstats_utils.py)
- Related tests: [tests/test_batch_reports.py](/Users/jerrison/00-projects/05-investing/00-TradingAgents/tests/test_batch_reports.py)
- Related tests: [tests/test_batch_report_cli.py](/Users/jerrison/00-projects/05-investing/00-TradingAgents/tests/test_batch_report_cli.py)
- Prior plan for baseline feature: [docs/plans/2026-04-21-001-feat-batch-report-automation-plan.md](/Users/jerrison/00-projects/05-investing/00-TradingAgents/docs/plans/2026-04-21-001-feat-batch-report-automation-plan.md)
