# Parallel Batch Report Processing Design

## Summary

Update the existing batch-report automation so requested tickers are processed in parallel by default instead of sequentially.

The updated behavior must:

- start all requested tickers concurrently by default
- retry rate-limited tickers with exponential backoff and jitter
- reduce global concurrency when rate limiting is detected
- ramp concurrency back up automatically after recovery
- keep the existing one-markdown-file-per-ticker contract
- preserve current CLI and script entrypoints

This design builds on the existing batch-report implementation in `tradingagents/batch_reports.py` rather than introducing a second execution system.

## Context

The repo now has an implemented batch-report flow with these characteristics:

- shared batch logic lives in `tradingagents/batch_reports.py`
- entrypoints are:
  - `tradingagents batch-report`
  - `python scripts/generate_reports.py`
- output remains `reports/<YYYYMMDD_HHMMSS>/<TICKER>.md`
- settings normalization, markdown rendering, and summary reporting already exist
- the current execution core loops through tickers sequentially inside `run_batch_reports()`

The current implementation is a good base for parallelization because:

- ticker analyses are naturally independent units of work
- the graph API is synchronous today
- the output contract is already per-ticker
- failure handling is already isolated at the ticker level

What is missing is an internal scheduler that can run multiple ticker jobs in parallel, classify rate-limit failures, retry intelligently, and adapt concurrency without changing the external interface.

## Goals

- Process requested tickers in parallel by default.
- Preserve the current output contract and entrypoints.
- Retry rate-limited tickers automatically using exponential backoff with jitter.
- Reduce concurrency under rate-limit pressure and ramp it back up after recovery.
- Keep final result reporting stable and understandable.
- Preserve continue-on-failure behavior for terminal non-rate-limit errors.

## Non-Goals

- Adding a user-facing concurrency flag in this change.
- Rewriting the graph API to async.
- Introducing processes, queues, or external workers.
- Changing report content semantics.
- Changing provider/model selection behavior beyond rate-limit handling.

## Approaches Considered

### 1. Adaptive in-process worker pool inside the existing batch module

Replace the sequential ticker loop with an internal scheduler that runs ticker jobs concurrently, reschedules rate-limited jobs, and adjusts a global concurrency cap dynamically.

Pros:

- preserves the current architecture
- keeps entrypoints thin
- isolates the new complexity to one module
- matches the requested behavior directly

Cons:

- requires careful scheduler state management
- adds more timing-sensitive test cases

### 2. Fixed-concurrency parallel execution with per-ticker retries

Run tickers in parallel, but keep the concurrency cap static for the full batch while individual tickers back off independently.

Pros:

- simpler than adaptive scheduling

Cons:

- does not satisfy the requirement to reduce concurrency under rate limiting
- can keep hammering the provider even after throttling starts

### 3. Separate process per ticker

Spawn each ticker as its own process and coordinate retries externally.

Pros:

- stronger isolation

Cons:

- unnecessary complexity for the current repo
- creates a second orchestration model
- does not fit the current in-process batch module design

## Decision

Use approach 1.

Add an adaptive in-process scheduler to `tradingagents/batch_reports.py` and keep the current CLI/script surfaces unchanged.

## Architecture

Retain the existing shared batch module as the single orchestration seam, but refactor its execution core around ticker jobs instead of a simple sequential loop.

Expected responsibilities after the change:

- `build_batch_report_settings()`
  - unchanged responsibility for normalizing user settings
- markdown rendering helpers
  - unchanged responsibility for success/failure artifact generation
- new per-ticker execution helper
  - one attempt for one ticker
- new rate-limit classifier
  - decides whether a failure is transient throttling or terminal
- new adaptive scheduler
  - manages runnable jobs, delayed retries, active concurrency, and final ordering

Entry points remain:

- `tradingagents batch-report` in `cli/main.py`
- `scripts/generate_reports.py`

Execution model:

- initial concurrency cap equals the number of requested tickers
- ticker jobs begin concurrently up to that cap
- rate-limited jobs are rescheduled instead of marked failed
- terminal non-rate-limit failures still produce failure markdown and complete that ticker
- successful completions and terminal failures both count toward batch progress
- summary ordering remains stable in requested ticker order, regardless of completion order

## Scheduler And Retry Behavior

Each ticker should be represented internally as a resumable job with:

- ticker symbol
- current attempt count
- next eligible run time
- last error summary
- terminal status or pending status

### Parallel start

- Start all requested tickers immediately by default, limited only by the current concurrency cap.
- For a five-ticker batch, the scheduler starts with a concurrency cap of `5`.

### Rate-limit handling

If a ticker attempt fails with a rate-limit error:

- do not mark the ticker terminally failed
- do not write failure markdown yet
- compute an exponential backoff delay with jitter
- set a new next eligible run time for that ticker
- reduce the global concurrency cap

### Concurrency reduction

On each rate-limit event:

- decrement the concurrency cap by one
- never reduce below `1`

This gives a simple, stable slowdown path without introducing complex heuristics in v1.

### Concurrency ramp-up

When the provider appears to recover:

- increase the concurrency cap by one step at a time
- never exceed the original starting cap
- ramp up only after successful ticker completions rather than immediately after a timer

This keeps recovery conservative and avoids oscillating back into rate limits too aggressively.

### Retry policy

For rate-limit failures:

- use exponential backoff with jitter
- keep retrying until success or until a non-rate-limit error occurs
- do not impose a fixed retry count

For non-rate-limit failures:

- write failure markdown immediately
- mark the ticker terminally failed
- continue the batch

For write failures:

- treat as terminal for that ticker
- surface distinctly in the batch summary

## Rate-Limit Classification

Add a dedicated classifier helper inside the shared batch module.

Initial behavior should be provider-agnostic and based on exception text and obvious status signals such as:

- `429`
- `rate limit`
- `too many requests`
- `quota`
- `throttle`
- common provider-specific throttle wording

The classifier must be isolated behind a single helper so it can be improved later without rewriting scheduler logic.

## Implementation Boundaries

- Keep `cli/main.py` thin.
- Keep `scripts/generate_reports.py` thin.
- Keep markdown rendering and settings normalization in `tradingagents/batch_reports.py`.
- Refactor only the execution core to add:
  - a per-ticker attempt helper
  - adaptive concurrency state
  - delayed retry scheduling
  - stable result aggregation

Use in-process concurrency, most likely threads, because:

- the current graph path is synchronous
- ticker runs are dominated by network-bound provider/tool work
- this avoids forcing an async rewrite across the CLI and graph stack

## Output Contract

The output contract remains unchanged:

- one timestamped run directory
- one markdown file per requested ticker
- success markdown only after terminal success
- failure markdown only after a terminal non-rate-limit failure or a terminal write failure

Rate-limited tickers must not emit premature failure markdown while they are still retryable.

## Error Handling

There are now three relevant ticker outcomes:

### 1. Success

- write success markdown
- mark ticker complete

### 2. Terminal analysis failure

Non-rate-limit execution failure.

- write failure markdown
- mark ticker terminally failed

### 3. Terminal write failure

Local artifact persistence failure.

- mark ticker terminally failed
- include the write failure distinctly in the batch summary
- if possible, write a failure artifact describing the write failure; if not, still surface the error in the summary

Batch exit behavior:

- exit zero if all tickers eventually succeed
- exit non-zero if any ticker ends terminally failed

This means a batch can encounter temporary rate limits and still succeed cleanly if all tickers eventually complete.

## Testing Strategy

Extend the current `unittest`-based batch test suite in `tests/test_batch_reports.py`.

Add targeted tests for:

- parallel start of multiple ticker jobs
- rate-limit retry without immediate terminal failure
- concurrency reduction after rate-limit events
- gradual ramp-up after successful recovery
- stable final result ordering independent of completion order
- mixed outcomes where one ticker retries and succeeds while another terminally fails
- rate-limited tickers not writing failure markdown prematurely
- concurrency floor at `1`
- recovery upward after prior throttling

Testing method:

- mock clock/time progression
- mock backoff/jitter values
- stub graph outcomes deterministically
- keep tests free of real LLM/provider calls

## Risks And Tradeoffs

- Adaptive scheduling is more complex than sequential execution, so test coverage needs to be stronger around timing and retry state.
- Without a fixed retry cap, sustained throttling can extend total batch runtime significantly. This is intentional and aligns with the requested behavior.
- Overly aggressive ramp-up could cause oscillation between throttle and recovery. Ramping one step at a time after successful completions keeps recovery conservative.
- Thread-based concurrency is the pragmatic choice for the current stack, but it requires care around shared mutable scheduler state.

## Acceptance Criteria

- Requested tickers begin in parallel by default.
- Rate-limited tickers retry automatically with exponential backoff and jitter.
- The scheduler reduces concurrency under rate-limit pressure.
- The scheduler ramps concurrency back up after recovery.
- Rate-limited tickers do not emit failure markdown while still retryable.
- Final summaries remain stable in requested ticker order.
- Existing CLI/script entrypoints and output layout remain intact.
- Terminal non-rate-limit failures still generate failure markdown and keep the batch moving.
