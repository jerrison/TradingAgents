from __future__ import annotations

import argparse
import copy
import datetime as dt
import heapq
import random
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import Any, Callable, Sequence

from cli.models import AnalystType
from tradingagents.dataflows.config import set_config
from tradingagents.default_config import DEFAULT_CONFIG
from tradingagents.graph.trading_graph import TradingAgentsGraph
from tradingagents.llm_clients.factory import get_supported_providers

DEFAULT_TICKERS = ("GOOGL", "META", "AMZN", "AAPL", "NFLX")
DEFAULT_ANALYSTS = tuple(analyst.value for analyst in AnalystType)
DEFAULT_OUTPUT_LANGUAGE = "English"
DEFAULT_RESEARCH_DEPTH = "deep"
DEFAULT_LLM_PROVIDER = "openai"
DEFAULT_QUICK_THINK_LLM = "gpt-5.5"
DEFAULT_DEEP_THINK_LLM = "gpt-5.5"
DEFAULT_REASONING_EFFORT = "high"
DEFAULT_OUTPUT_ROOT = Path("reports")

RESEARCH_DEPTH_ROUNDS = {
    "shallow": 1,
    "medium": 3,
    "deep": 5,
}
OPENAI_REASONING_EFFORTS = {"low", "medium", "high"}
SUPPORTED_ANALYSTS = DEFAULT_ANALYSTS

_DEFAULT_BACKEND_URLS = {
    "openai": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com/",
}


def _now_provider() -> dt.datetime:
    return dt.datetime.now().astimezone()
_BACKOFF_BASE_SECONDS = 1.0
_MAX_BACKOFF_SECONDS = 60.0
_BACKOFF_JITTER_RATIO = 0.25
_SCHEDULER_POLL_INTERVAL_SECONDS = 0.05
_RATE_LIMIT_CLASS_MARKERS = ("ratelimit", "too_many_requests")
_RATE_LIMIT_CODE_MARKERS = {
    "429",
    "rate_limit",
    "rate_limit_exceeded",
    "too_many_requests",
    "throttle",
    "throttled",
    "throttling",
    "resource_exhausted",
    "quota",
    "quota_exceeded",
}
_RATE_LIMIT_TEXT_MARKERS = (
    "429",
    "rate limit",
    "too many requests",
    "quota exceeded",
    "resource exhausted",
    "retry after",
    "throttle",
)


@dataclass(frozen=True)
class BatchReportSettings:
    tickers: tuple[str, ...]
    analysis_date: str
    output_language: str
    analysts: tuple[str, ...]
    research_depth: str
    llm_provider: str
    quick_think_llm: str
    deep_think_llm: str
    reasoning_effort: str | None
    output_root: Path
    run_started_at: dt.datetime

    @property
    def backend_url(self) -> str | None:
        return _DEFAULT_BACKEND_URLS.get(self.llm_provider)


@dataclass(frozen=True)
class TickerRunResult:
    ticker: str
    status: str
    report_path: Path | None
    analysis_error: str | None = None
    write_error: str | None = None


@dataclass(frozen=True)
class BatchRunResult:
    settings: BatchReportSettings
    output_dir: Path
    ticker_results: tuple[TickerRunResult, ...]

    @property
    def successful_count(self) -> int:
        return sum(result.status == "success" for result in self.ticker_results)

    @property
    def failed_count(self) -> int:
        return len(self.ticker_results) - self.successful_count

    @property
    def has_failures(self) -> bool:
        return self.failed_count > 0


@dataclass(frozen=True)
class TickerAttemptResult:
    ticker: str
    attempt_number: int
    status: str
    final_state: dict[str, Any] | None = None
    error_message: str | None = None


@dataclass(order=True)
class PendingTickerAttempt:
    ready_at: float
    order: int
    ticker: str = field(compare=False)
    attempt_number: int = field(compare=False)


def build_batch_report_settings(
    *,
    tickers: Sequence[str] | None = None,
    analysis_date: str | None = None,
    output_language: str = DEFAULT_OUTPUT_LANGUAGE,
    analysts: Sequence[str] | None = None,
    research_depth: str = DEFAULT_RESEARCH_DEPTH,
    llm_provider: str = DEFAULT_LLM_PROVIDER,
    quick_think_llm: str = DEFAULT_QUICK_THINK_LLM,
    deep_think_llm: str = DEFAULT_DEEP_THINK_LLM,
    reasoning_effort: str | None = None,
    output_dir: str | Path = DEFAULT_OUTPUT_ROOT,
    now_provider: Callable[[], dt.datetime] | None = None,
) -> BatchReportSettings:
    current_time = (now_provider or _now_provider)()
    provider = _normalize_provider(llm_provider)
    resolved_analysis_date = _resolve_analysis_date(analysis_date, current_time)
    normalized_tickers = _normalize_tickers(tickers or DEFAULT_TICKERS)
    normalized_analysts = _normalize_analysts(analysts or DEFAULT_ANALYSTS)
    normalized_depth = _normalize_research_depth(research_depth)
    normalized_language = _require_text(output_language, "output language")
    quick_model = _require_text(quick_think_llm, "quick thinking model")
    deep_model = _require_text(deep_think_llm, "deep thinking model")
    normalized_reasoning = _normalize_reasoning_effort(provider, reasoning_effort)

    return BatchReportSettings(
        tickers=normalized_tickers,
        analysis_date=resolved_analysis_date,
        output_language=normalized_language,
        analysts=normalized_analysts,
        research_depth=normalized_depth,
        llm_provider=provider,
        quick_think_llm=quick_model,
        deep_think_llm=deep_model,
        reasoning_effort=normalized_reasoning,
        output_root=Path(output_dir).expanduser(),
        run_started_at=current_time,
    )


def build_graph_config(settings: BatchReportSettings) -> dict[str, Any]:
    config = copy.deepcopy(DEFAULT_CONFIG)
    rounds = RESEARCH_DEPTH_ROUNDS[settings.research_depth]
    config["max_debate_rounds"] = rounds
    config["max_risk_discuss_rounds"] = rounds
    config["quick_think_llm"] = settings.quick_think_llm
    config["deep_think_llm"] = settings.deep_think_llm
    config["llm_provider"] = settings.llm_provider
    config["backend_url"] = settings.backend_url
    config["google_thinking_level"] = None
    config["anthropic_effort"] = None
    config["openai_reasoning_effort"] = (
        settings.reasoning_effort if settings.llm_provider == "openai" else None
    )
    config["output_language"] = settings.output_language
    return config


def render_success_report(
    settings: BatchReportSettings, ticker: str, final_state: dict[str, Any]
) -> str:
    sections: list[str] = [
        f"# Trading Analysis Report: {ticker}",
        "",
        "## Run Metadata",
        "",
        _render_metadata(settings, ticker),
    ]

    analyst_entries = _collect_entries(
        [
            ("Market Analyst", final_state.get("market_report")),
            ("Social Analyst", final_state.get("sentiment_report")),
            ("News Analyst", final_state.get("news_report")),
            ("Fundamentals Analyst", final_state.get("fundamentals_report")),
        ]
    )
    _append_named_section(sections, "## I. Analyst Team Reports", analyst_entries)

    investment_debate_state = _safe_mapping(final_state.get("investment_debate_state"))
    research_entries = _collect_entries(
        [
            ("Bull Researcher", investment_debate_state.get("bull_history")),
            ("Bear Researcher", investment_debate_state.get("bear_history")),
            (
                "Research Manager",
                investment_debate_state.get("judge_decision")
                or final_state.get("investment_plan"),
            ),
        ]
    )
    _append_named_section(sections, "## II. Research Team Decision", research_entries)

    trader_plan = _clean_text(final_state.get("trader_investment_plan"))
    if trader_plan:
        sections.extend(
            [
                "",
                "## III. Trading Team Plan",
                "",
                f"### Trader\n{trader_plan}",
            ]
        )

    risk_debate_state = _safe_mapping(final_state.get("risk_debate_state"))
    risk_entries = _collect_entries(
        [
            ("Aggressive Analyst", risk_debate_state.get("aggressive_history")),
            ("Conservative Analyst", risk_debate_state.get("conservative_history")),
            ("Neutral Analyst", risk_debate_state.get("neutral_history")),
        ]
    )
    _append_named_section(
        sections, "## IV. Risk Management Team Decision", risk_entries
    )

    portfolio_decision = _clean_text(
        risk_debate_state.get("judge_decision") or final_state.get("final_trade_decision")
    )
    if portfolio_decision:
        sections.extend(
            [
                "",
                "## V. Portfolio Manager Decision",
                "",
                f"### Portfolio Manager\n{portfolio_decision}",
            ]
        )

    sections.extend(["", "## Final Status", "", "success"])
    return "\n".join(sections).strip() + "\n"


def render_failure_report(
    settings: BatchReportSettings,
    ticker: str,
    error_summary: str,
    *,
    failure_time: dt.datetime | None = None,
) -> str:
    timestamp = _format_timestamp(failure_time or settings.run_started_at)
    lines = [
        f"# Trading Analysis Report: {ticker}",
        "",
        "## Run Metadata",
        "",
        _render_metadata(settings, ticker),
        "",
        "## Failure",
        "",
        f"- Timestamp: `{timestamp}`",
        f"- Error: {error_summary}",
        "",
        "## Final Status",
        "",
        "failed",
    ]
    return "\n".join(lines).strip() + "\n"


def run_batch_reports(
    settings: BatchReportSettings,
    *,
    graph_factory: Callable[..., Any] = TradingAgentsGraph,
    write_text: Callable[[Path, str], None] | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    random_func: Callable[[], float] = random.random,
    rate_limit_detector: Callable[[BaseException], bool] | None = None,
    backoff_delay_provider: Callable[[int], float] | None = None,
    scheduler_event_listener: Callable[[str, dict[str, Any]], None] | None = None,
    poll_interval_seconds: float = _SCHEDULER_POLL_INTERVAL_SECONDS,
) -> BatchRunResult:
    writer = write_text or _write_text
    output_dir = settings.output_root / settings.run_started_at.strftime("%Y%m%d_%H%M%S")
    _prepare_output_directory(settings.output_root, output_dir)
    detect_rate_limit = rate_limit_detector or _is_rate_limit_error
    backoff_provider = backoff_delay_provider or (
        lambda attempt_number: _compute_retry_delay(
            attempt_number,
            random_func=random_func,
        )
    )
    batch_graph_config = build_graph_config(settings)
    # The graph stack mirrors config through a module-global helper, so every
    # worker in the batch must see the same config values.
    set_config(batch_graph_config)
    graph_init_lock = Lock()
    initial_concurrency = len(settings.tickers)
    current_concurrency = initial_concurrency
    next_queue_order = 0
    terminal_results: dict[str, TickerRunResult] = {}
    active_futures: dict[Future, PendingTickerAttempt] = {}
    pending_attempts: list[PendingTickerAttempt] = []
    poll_interval_seconds = max(0.0, poll_interval_seconds)

    now = monotonic()
    for ticker in settings.tickers:
        heapq.heappush(
            pending_attempts,
            PendingTickerAttempt(
                ready_at=now,
                order=next_queue_order,
                ticker=ticker,
                attempt_number=1,
            ),
        )
        next_queue_order += 1

    with ThreadPoolExecutor(max_workers=initial_concurrency) as executor:
        while len(terminal_results) < len(settings.tickers):
            now = monotonic()
            while (
                pending_attempts
                and pending_attempts[0].ready_at <= now
                and len(active_futures) < current_concurrency
            ):
                pending_attempt = heapq.heappop(pending_attempts)
                future = executor.submit(
                    _run_ticker_attempt,
                    pending_attempt=pending_attempt,
                    settings=settings,
                    graph_factory=graph_factory,
                    graph_config=batch_graph_config,
                    graph_init_lock=graph_init_lock,
                    rate_limit_detector=detect_rate_limit,
                )
                active_futures[future] = pending_attempt
                _emit_scheduler_event(
                    scheduler_event_listener,
                    "dispatch",
                    ticker=pending_attempt.ticker,
                    attempt_number=pending_attempt.attempt_number,
                    concurrency_limit=current_concurrency,
                    active_attempts=len(active_futures),
                )
                now = monotonic()

            if len(terminal_results) == len(settings.tickers):
                break

            if not active_futures:
                if not pending_attempts:
                    break
                next_ready_in = max(0.0, pending_attempts[0].ready_at - monotonic())
                if next_ready_in > 0:
                    sleep(next_ready_in)
                continue

            wait_timeout = _compute_wait_timeout(
                pending_attempts=pending_attempts,
                monotonic=monotonic,
                poll_interval_seconds=poll_interval_seconds,
            )
            done, _ = wait(
                tuple(active_futures.keys()),
                timeout=wait_timeout,
                return_when=FIRST_COMPLETED,
            )
            if not done:
                continue

            for future in done:
                pending_attempt = active_futures.pop(future)
                attempt_result = _resolve_attempt_result(
                    future=future,
                    pending_attempt=pending_attempt,
                    rate_limit_detector=detect_rate_limit,
                )
                if attempt_result.status == "success":
                    terminal_results[attempt_result.ticker] = _persist_success_result(
                        settings=settings,
                        output_dir=output_dir,
                        writer=writer,
                        ticker=attempt_result.ticker,
                        final_state=attempt_result.final_state or {},
                    )
                    _emit_scheduler_event(
                        scheduler_event_listener,
                        "success",
                        ticker=attempt_result.ticker,
                        attempt_number=attempt_result.attempt_number,
                    )
                    new_concurrency = min(initial_concurrency, current_concurrency + 1)
                    if new_concurrency != current_concurrency:
                        previous_concurrency = current_concurrency
                        current_concurrency = new_concurrency
                        _emit_scheduler_event(
                            scheduler_event_listener,
                            "concurrency_changed",
                            ticker=attempt_result.ticker,
                            attempt_number=attempt_result.attempt_number,
                            reason="success",
                            previous_limit=previous_concurrency,
                            new_limit=current_concurrency,
                        )
                    continue

                if attempt_result.status == "rate_limited":
                    previous_concurrency = current_concurrency
                    current_concurrency = max(1, current_concurrency - 1)
                    if current_concurrency != previous_concurrency:
                        _emit_scheduler_event(
                            scheduler_event_listener,
                            "concurrency_changed",
                            ticker=attempt_result.ticker,
                            attempt_number=attempt_result.attempt_number,
                            reason="rate_limit",
                            previous_limit=previous_concurrency,
                            new_limit=current_concurrency,
                        )

                    delay_seconds = max(
                        0.0, backoff_provider(attempt_result.attempt_number)
                    )
                    next_ready_at = monotonic() + delay_seconds
                    heapq.heappush(
                        pending_attempts,
                        PendingTickerAttempt(
                            ready_at=next_ready_at,
                            order=next_queue_order,
                            ticker=attempt_result.ticker,
                            attempt_number=attempt_result.attempt_number + 1,
                        ),
                    )
                    next_queue_order += 1
                    _emit_scheduler_event(
                        scheduler_event_listener,
                        "rate_limited",
                        ticker=attempt_result.ticker,
                        attempt_number=attempt_result.attempt_number,
                        delay_seconds=delay_seconds,
                        next_attempt_number=attempt_result.attempt_number + 1,
                    )
                    continue

                terminal_results[attempt_result.ticker] = _persist_analysis_failure_result(
                    settings=settings,
                    output_dir=output_dir,
                    writer=writer,
                    ticker=attempt_result.ticker,
                    analysis_error=attempt_result.error_message
                    or "Unknown analysis error",
                )
                _emit_scheduler_event(
                    scheduler_event_listener,
                    "analysis_failed",
                    ticker=attempt_result.ticker,
                    attempt_number=attempt_result.attempt_number,
                    error=attempt_result.error_message,
                )

    ordered_results = tuple(terminal_results[ticker] for ticker in settings.tickers)
    return BatchRunResult(
        settings=settings,
        output_dir=output_dir,
        ticker_results=ordered_results,
    )


def _run_ticker_attempt(
    *,
    pending_attempt: PendingTickerAttempt,
    settings: BatchReportSettings,
    graph_factory: Callable[..., Any],
    graph_config: dict[str, Any],
    graph_init_lock: Lock,
    rate_limit_detector: Callable[[BaseException], bool],
) -> TickerAttemptResult:
    try:
        with graph_init_lock:
            graph = graph_factory(
                list(settings.analysts),
                config=copy.deepcopy(graph_config),
                debug=False,
            )
        final_state, _ = graph.propagate(pending_attempt.ticker, settings.analysis_date)
        return TickerAttemptResult(
            ticker=pending_attempt.ticker,
            attempt_number=pending_attempt.attempt_number,
            status="success",
            final_state=final_state,
        )
    except Exception as exc:
        error_message = _format_exception_summary(exc)
        return TickerAttemptResult(
            ticker=pending_attempt.ticker,
            attempt_number=pending_attempt.attempt_number,
            status="rate_limited" if rate_limit_detector(exc) else "analysis_failed",
            error_message=error_message,
        )


def _resolve_attempt_result(
    *,
    future: Future,
    pending_attempt: PendingTickerAttempt,
    rate_limit_detector: Callable[[BaseException], bool],
) -> TickerAttemptResult:
    try:
        return future.result()
    except Exception as exc:
        return TickerAttemptResult(
            ticker=pending_attempt.ticker,
            attempt_number=pending_attempt.attempt_number,
            status="rate_limited" if rate_limit_detector(exc) else "analysis_failed",
            error_message=_format_exception_summary(exc),
        )


def _persist_success_result(
    *,
    settings: BatchReportSettings,
    output_dir: Path,
    writer: Callable[[Path, str], None],
    ticker: str,
    final_state: dict[str, Any],
) -> TickerRunResult:
    report_path = output_dir / f"{ticker}.md"
    report_body = render_success_report(settings, ticker, final_state)
    try:
        writer(report_path, report_body)
        return TickerRunResult(
            ticker=ticker,
            status="success",
            report_path=report_path,
        )
    except Exception as exc:
        write_error = _format_exception_summary(exc)
        try:
            writer(
                report_path,
                render_failure_report(
                    settings,
                    ticker,
                    f"Report write failed after successful analysis: {write_error}",
                    failure_time=settings.run_started_at,
                ),
            )
            return TickerRunResult(
                ticker=ticker,
                status="write_failed",
                report_path=report_path,
                write_error=write_error,
            )
        except Exception as fallback_exc:
            return TickerRunResult(
                ticker=ticker,
                status="write_failed",
                report_path=None,
                write_error=(
                    f"{write_error}; fallback write failed: "
                    f"{_format_exception_summary(fallback_exc)}"
                ),
            )


def _persist_analysis_failure_result(
    *,
    settings: BatchReportSettings,
    output_dir: Path,
    writer: Callable[[Path, str], None],
    ticker: str,
    analysis_error: str,
) -> TickerRunResult:
    report_path = output_dir / f"{ticker}.md"
    try:
        writer(
            report_path,
            render_failure_report(
                settings,
                ticker,
                analysis_error,
                failure_time=settings.run_started_at,
            ),
        )
        return TickerRunResult(
            ticker=ticker,
            status="analysis_failed",
            report_path=report_path,
            analysis_error=analysis_error,
        )
    except Exception as write_exc:
        return TickerRunResult(
            ticker=ticker,
            status="write_failed",
            report_path=None,
            analysis_error=analysis_error,
            write_error=_format_exception_summary(write_exc),
        )


def _compute_wait_timeout(
    *,
    pending_attempts: Sequence[PendingTickerAttempt],
    monotonic: Callable[[], float],
    poll_interval_seconds: float,
) -> float | None:
    if not pending_attempts:
        return None

    next_ready_in = max(0.0, pending_attempts[0].ready_at - monotonic())
    if poll_interval_seconds == 0:
        return next_ready_in
    return min(next_ready_in, poll_interval_seconds)


def _compute_retry_delay(
    attempt_number: int,
    *,
    random_func: Callable[[], float],
    base_seconds: float = _BACKOFF_BASE_SECONDS,
    max_seconds: float = _MAX_BACKOFF_SECONDS,
    jitter_ratio: float = _BACKOFF_JITTER_RATIO,
) -> float:
    bounded_attempt = max(1, attempt_number)
    base_delay = min(max_seconds, base_seconds * (2 ** (bounded_attempt - 1)))
    jitter = base_delay * jitter_ratio * max(0.0, min(1.0, random_func()))
    return min(max_seconds, base_delay + jitter)


def _is_rate_limit_error(exc: BaseException) -> bool:
    for error in _iter_exception_chain(exc):
        class_name = error.__class__.__name__.lower()
        if any(marker in class_name for marker in _RATE_LIMIT_CLASS_MARKERS):
            return True

        status_codes = (
            _extract_status_code(error),
            _extract_status_code(getattr(error, "response", None)),
        )
        if any(code == 429 for code in status_codes):
            return True

        code_candidates = [
            getattr(error, "code", None),
            getattr(error, "status", None),
            getattr(error, "type", None),
        ]
        body = getattr(error, "body", None)
        if isinstance(body, dict):
            code_candidates.extend(
                [
                    body.get("code"),
                    body.get("status"),
                    body.get("type"),
                ]
            )
            nested_error = body.get("error")
            if isinstance(nested_error, dict):
                code_candidates.extend(
                    [
                        nested_error.get("code"),
                        nested_error.get("status"),
                        nested_error.get("type"),
                    ]
                )
                message = nested_error.get("message")
                if message and _matches_rate_limit_text(message):
                    return True

        if any(_matches_rate_limit_code(candidate) for candidate in code_candidates):
            return True

        if _matches_rate_limit_text(_format_exception_summary(error)):
            return True

    return False


def _iter_exception_chain(exc: BaseException):
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _extract_status_code(value: Any) -> int | None:
    if value is None:
        return None

    for attr in ("status_code", "status", "http_status"):
        candidate = getattr(value, attr, None)
        if isinstance(candidate, int):
            return candidate
        if isinstance(candidate, str) and candidate.isdigit():
            return int(candidate)

    if isinstance(value, dict):
        for key in ("status_code", "status", "http_status"):
            candidate = value.get(key)
            if isinstance(candidate, int):
                return candidate
            if isinstance(candidate, str) and candidate.isdigit():
                return int(candidate)

    return None


def _matches_rate_limit_code(value: Any) -> bool:
    if value is None:
        return False
    normalized = str(value).strip().lower().replace("-", "_").replace(" ", "_")
    return normalized in _RATE_LIMIT_CODE_MARKERS


def _matches_rate_limit_text(value: str) -> bool:
    normalized = value.strip().lower()
    if not normalized:
        return False
    return any(marker in normalized for marker in _RATE_LIMIT_TEXT_MARKERS)


def _format_exception_summary(exc: BaseException) -> str:
    message = str(exc).strip()
    return message or exc.__class__.__name__


def _emit_scheduler_event(
    listener: Callable[[str, dict[str, Any]], None] | None,
    event_name: str,
    **payload: Any,
) -> None:
    if listener is not None:
        listener(event_name, payload)


def execute_batch_report_job(
    *,
    tickers: Sequence[str] | None = None,
    analysis_date: str | None = None,
    output_language: str = DEFAULT_OUTPUT_LANGUAGE,
    analysts: Sequence[str] | None = None,
    research_depth: str = DEFAULT_RESEARCH_DEPTH,
    llm_provider: str = DEFAULT_LLM_PROVIDER,
    quick_think_llm: str = DEFAULT_QUICK_THINK_LLM,
    deep_think_llm: str = DEFAULT_DEEP_THINK_LLM,
    reasoning_effort: str | None = None,
    output_dir: str | Path = DEFAULT_OUTPUT_ROOT,
    now_provider: Callable[[], dt.datetime] | None = None,
    graph_factory: Callable[..., Any] = TradingAgentsGraph,
    write_text: Callable[[Path, str], None] | None = None,
    printer: Callable[[str], None] = print,
) -> BatchRunResult:
    settings = build_batch_report_settings(
        tickers=tickers,
        analysis_date=analysis_date,
        output_language=output_language,
        analysts=analysts,
        research_depth=research_depth,
        llm_provider=llm_provider,
        quick_think_llm=quick_think_llm,
        deep_think_llm=deep_think_llm,
        reasoning_effort=reasoning_effort,
        output_dir=output_dir,
        now_provider=now_provider,
    )
    result = run_batch_reports(
        settings,
        graph_factory=graph_factory,
        write_text=write_text,
    )
    printer(format_batch_summary(result))
    return result


def format_batch_summary(result: BatchRunResult) -> str:
    lines = [
        f"Batch reports written to: {result.output_dir.resolve()}",
        f"Analysis date: {result.settings.analysis_date}",
        (
            f"Summary: {result.successful_count} succeeded, "
            f"{result.failed_count} failed"
        ),
    ]

    for item in result.ticker_results:
        details: list[str] = []
        if item.report_path is not None:
            details.append(str(item.report_path.resolve()))
        if item.analysis_error:
            details.append(f"analysis_error={item.analysis_error}")
        if item.write_error:
            details.append(f"write_error={item.write_error}")
        suffix = f" ({'; '.join(details)})" if details else ""
        lines.append(f"- {item.ticker}: {item.status}{suffix}")

    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    try:
        result = execute_batch_report_job(
            tickers=args.ticker,
            analysis_date=args.analysis_date,
            output_language=args.output_language,
            analysts=args.analyst,
            research_depth=args.research_depth,
            llm_provider=args.llm_provider,
            quick_think_llm=args.quick_think_llm,
            deep_think_llm=args.deep_think_llm,
            reasoning_effort=args.reasoning_effort,
            output_dir=args.output_dir,
        )
    except ValueError as exc:
        parser.exit(1, f"Error: {exc}\n")

    return 1 if result.has_failures else 0


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="generate_reports.py",
        description="Generate TradingAgents batch reports as standalone markdown files.",
    )
    parser.add_argument(
        "--ticker",
        action="append",
        help="Repeat to specify multiple tickers. Comma-separated values are also supported.",
    )
    parser.add_argument("--analysis-date", help="Analysis date in YYYY-MM-DD format.")
    parser.add_argument(
        "--output-language",
        default=DEFAULT_OUTPUT_LANGUAGE,
        help="Output language for reports.",
    )
    parser.add_argument(
        "--analyst",
        action="append",
        help="Repeat to specify analysts. Comma-separated values are also supported.",
    )
    parser.add_argument(
        "--research-depth",
        default=DEFAULT_RESEARCH_DEPTH,
        help="Research depth: shallow, medium, or deep.",
    )
    parser.add_argument(
        "--llm-provider",
        default=DEFAULT_LLM_PROVIDER,
        help="LLM provider to use for the batch run.",
    )
    parser.add_argument(
        "--quick-think-llm",
        default=DEFAULT_QUICK_THINK_LLM,
        help="Model for quick-thinking tasks.",
    )
    parser.add_argument(
        "--deep-think-llm",
        default=DEFAULT_DEEP_THINK_LLM,
        help="Model for deep-thinking tasks.",
    )
    parser.add_argument(
        "--reasoning-effort",
        help="OpenAI reasoning effort: low, medium, or high.",
    )
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT_ROOT),
        help="Directory where batch report folders should be created.",
    )
    return parser


def _append_named_section(
    sections: list[str],
    heading: str,
    entries: list[tuple[str, str]],
) -> None:
    if not entries:
        return
    body = "\n\n".join(f"### {name}\n{text}" for name, text in entries)
    sections.extend(["", heading, "", body])


def _collect_entries(entries: Sequence[tuple[str, Any]]) -> list[tuple[str, str]]:
    collected: list[tuple[str, str]] = []
    for name, value in entries:
        text = _clean_text(value)
        if text:
            collected.append((name, text))
    return collected


def _prepare_output_directory(output_root: Path, output_dir: Path) -> None:
    try:
        output_root.mkdir(parents=True, exist_ok=True)
        output_dir.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        raise ValueError(f"Unable to prepare output directory '{output_dir}': {exc}") from exc


def _render_metadata(settings: BatchReportSettings, ticker: str) -> str:
    lines = [
        f"- Ticker: `{ticker}`",
        f"- Analysis date: `{settings.analysis_date}`",
        f"- Generated at: `{_format_timestamp(settings.run_started_at)}`",
        f"- Provider: `{settings.llm_provider}`",
        f"- Quick-thinking model: `{settings.quick_think_llm}`",
        f"- Deep-thinking model: `{settings.deep_think_llm}`",
        f"- Research depth: `{settings.research_depth}`",
        f"- Analysts: `{', '.join(settings.analysts)}`",
        f"- Output language: `{settings.output_language}`",
    ]
    if settings.reasoning_effort:
        lines.append(f"- Reasoning effort: `{settings.reasoning_effort}`")
    return "\n".join(lines)


def _format_timestamp(value: dt.datetime) -> str:
    tz_name = value.strftime("%Z")
    base = value.strftime("%Y-%m-%d %H:%M:%S")
    return f"{base} {tz_name}".strip()


def _normalize_tickers(values: Sequence[str]) -> tuple[str, ...]:
    tickers = [
        _normalize_ticker_symbol(value)
        for value in _expand_multi_values(values)
    ]
    tickers = [ticker for ticker in tickers if ticker]
    if not tickers:
        raise ValueError("At least one ticker is required.")
    return tuple(_dedupe_preserving_order(tickers))


def _normalize_analysts(values: Sequence[str]) -> tuple[str, ...]:
    analysts = [_normalize_analyst(value) for value in _expand_multi_values(values)]
    analysts = [analyst for analyst in analysts if analyst]
    if not analysts:
        raise ValueError("At least one analyst is required.")

    invalid = [analyst for analyst in analysts if analyst not in SUPPORTED_ANALYSTS]
    if invalid:
        raise ValueError(
            "Unsupported analyst selection: "
            + ", ".join(sorted(set(invalid)))
        )
    return tuple(_dedupe_preserving_order(analysts))


def _normalize_provider(provider: str) -> str:
    normalized = _require_text(provider, "LLM provider").lower()
    if normalized not in get_supported_providers():
        raise ValueError(
            "Unsupported LLM provider: "
            f"{normalized}. Supported providers: {', '.join(get_supported_providers())}"
        )
    return normalized


def _normalize_research_depth(research_depth: str) -> str:
    normalized = _require_text(research_depth, "research depth").lower()
    if normalized not in RESEARCH_DEPTH_ROUNDS:
        raise ValueError("Research depth must be one of: shallow, medium, deep.")
    return normalized


def _normalize_reasoning_effort(
    provider: str, reasoning_effort: str | None
) -> str | None:
    if provider != "openai":
        if reasoning_effort is not None:
            raise ValueError("Reasoning effort is only supported when llm_provider is openai.")
        return None

    normalized = (reasoning_effort or DEFAULT_REASONING_EFFORT).strip().lower()
    if normalized not in OPENAI_REASONING_EFFORTS:
        raise ValueError("Reasoning effort must be one of: low, medium, high.")
    return normalized


def _resolve_analysis_date(
    analysis_date: str | None, current_time: dt.datetime
) -> str:
    if analysis_date is None:
        return current_time.date().isoformat()

    normalized = analysis_date.strip()
    try:
        parsed = dt.datetime.strptime(normalized, "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError("Analysis date must use YYYY-MM-DD format.") from exc

    if parsed > current_time.date():
        raise ValueError("Analysis date cannot be in the future.")
    return normalized


def _expand_multi_values(values: Sequence[str]) -> list[str]:
    expanded: list[str] = []
    for value in values:
        for item in str(value).split(","):
            candidate = item.strip()
            if candidate:
                expanded.append(candidate)
    return expanded


def _normalize_ticker_symbol(value: str) -> str:
    return value.strip().upper()


def _normalize_analyst(value: str) -> str:
    return value.strip().lower()


def _require_text(value: str, label: str) -> str:
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{label.capitalize()} cannot be empty.")
    return normalized


def _dedupe_preserving_order(values: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            ordered.append(value)
    return ordered


def _safe_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    return {}


def _clean_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _write_text(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
