import datetime as dt
import tempfile
import threading
import time
import unittest
from pathlib import Path

from tradingagents.batch_reports import (
    _is_rate_limit_error,
    build_batch_report_settings,
    build_graph_config,
    render_success_report,
    run_batch_reports,
)


FIXED_NOW = dt.datetime(2026, 4, 21, 7, 15, 30, tzinfo=dt.timezone.utc)


def sample_final_state():
    return {
        "market_report": "Market signal summary",
        "sentiment_report": "Social sentiment summary",
        "news_report": "News summary",
        "fundamentals_report": "Fundamentals summary",
        "investment_plan": "Research manager decision",
        "investment_debate_state": {
            "bull_history": "Bull case",
            "bear_history": "Bear case",
            "judge_decision": "Research manager decision",
        },
        "trader_investment_plan": "Trader execution plan",
        "risk_debate_state": {
            "aggressive_history": "Aggressive risk case",
            "conservative_history": "Conservative risk case",
            "neutral_history": "Neutral risk case",
            "judge_decision": "Portfolio manager decision",
        },
        "final_trade_decision": "Portfolio manager decision",
    }


class StructuredRateLimitError(Exception):
    def __init__(
        self,
        message: str = "provider throttled",
        *,
        status_code: int = 429,
        code: str = "rate_limit_exceeded",
    ):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


class FakeClock:
    def __init__(self):
        self.current = 0.0
        self.sleep_calls: list[float] = []

    def monotonic(self) -> float:
        return self.current

    def sleep(self, seconds: float) -> None:
        bounded_seconds = max(0.0, seconds)
        self.sleep_calls.append(bounded_seconds)
        self.current += bounded_seconds


class BehaviorStore:
    def __init__(self, behaviors):
        self.behaviors = {
            ticker: list(values) if isinstance(values, list) else [values]
            for ticker, values in behaviors.items()
        }
        self.lock = threading.Lock()

    def next_behavior(self, ticker):
        with self.lock:
            queue = self.behaviors[ticker]
            if not queue:
                raise AssertionError(f"No behavior remaining for {ticker}")
            return queue.pop(0)


class FakeGraph:
    def __init__(self, behavior_store, selected_analysts, config, debug=False):
        self.behavior_store = behavior_store
        self.selected_analysts = selected_analysts
        self.config = config
        self.debug = debug

    def propagate(self, ticker, trade_date):
        behavior = self.behavior_store.next_behavior(ticker)
        if callable(behavior):
            outcome = behavior(self, ticker, trade_date)
        else:
            outcome = behavior
        if isinstance(outcome, Exception):
            raise outcome
        return outcome, "BUY"


def make_graph_factory(behaviors, created):
    behavior_store = BehaviorStore(behaviors)

    def factory(selected_analysts, config, debug=False):
        created.append(
            {
                "selected_analysts": list(selected_analysts),
                "config": dict(config),
                "debug": debug,
            }
        )
        return FakeGraph(behavior_store, selected_analysts, config, debug=debug)

    return factory


class BatchReportSettingsTests(unittest.TestCase):
    def test_build_batch_report_settings_uses_defaults_and_shared_clock(self):
        settings = build_batch_report_settings(now_provider=lambda: FIXED_NOW)

        self.assertEqual(settings.tickers, ("GOOGL", "META", "AMZN", "AAPL", "NFLX"))
        self.assertEqual(settings.analysis_date, "2026-04-21")
        self.assertEqual(settings.analysts, ("market", "social", "news", "fundamentals"))
        self.assertEqual(settings.llm_provider, "openai")
        self.assertEqual(settings.quick_think_llm, "gpt-5.4")
        self.assertEqual(settings.deep_think_llm, "gpt-5.4")
        self.assertEqual(settings.reasoning_effort, "high")
        self.assertEqual(settings.run_started_at, FIXED_NOW)

        graph_config = build_graph_config(settings)
        self.assertEqual(graph_config["max_debate_rounds"], 5)
        self.assertEqual(graph_config["max_risk_discuss_rounds"], 5)
        self.assertEqual(graph_config["backend_url"], "https://api.openai.com/v1")
        self.assertEqual(graph_config["openai_reasoning_effort"], "high")

    def test_build_batch_report_settings_rejects_reasoning_effort_for_non_openai(self):
        with self.assertRaises(ValueError):
            build_batch_report_settings(
                llm_provider="google",
                reasoning_effort="high",
                now_provider=lambda: FIXED_NOW,
            )

    def test_build_batch_report_settings_allows_unknown_model_ids(self):
        settings = build_batch_report_settings(
            quick_think_llm="future-model",
            deep_think_llm="future-model",
            now_provider=lambda: FIXED_NOW,
        )

        self.assertEqual(settings.quick_think_llm, "future-model")
        self.assertEqual(settings.deep_think_llm, "future-model")


class BatchReportRenderingTests(unittest.TestCase):
    def test_render_success_report_omits_blank_sections(self):
        settings = build_batch_report_settings(
            tickers=["NVDA"],
            now_provider=lambda: FIXED_NOW,
        )
        final_state = sample_final_state()
        final_state["sentiment_report"] = ""
        final_state["risk_debate_state"] = {}
        final_state["final_trade_decision"] = ""

        report = render_success_report(settings, "NVDA", final_state)

        self.assertIn("## I. Analyst Team Reports", report)
        self.assertNotIn("### Social Analyst", report)
        self.assertNotIn("## IV. Risk Management Team Decision", report)
        self.assertNotIn("## V. Portfolio Manager Decision", report)
        self.assertIn("## Final Status", report)


class RateLimitClassifierTests(unittest.TestCase):
    def test_is_rate_limit_error_uses_structured_and_text_signals(self):
        self.assertTrue(
            _is_rate_limit_error(
                StructuredRateLimitError("provider throttled", status_code=429)
            )
        )
        self.assertTrue(_is_rate_limit_error(RuntimeError("Too many requests")))
        self.assertFalse(_is_rate_limit_error(RuntimeError("")))

        try:
            try:
                raise StructuredRateLimitError("wrapped throttle")
            except StructuredRateLimitError as exc:
                raise RuntimeError("outer error") from exc
        except RuntimeError as exc:
            self.assertTrue(_is_rate_limit_error(exc))


class BatchReportExecutionTests(unittest.TestCase):
    def test_run_batch_reports_writes_success_and_failure_reports(self):
        created = []
        with tempfile.TemporaryDirectory() as tmpdir:
            settings = build_batch_report_settings(
                tickers=["googl", "meta"],
                output_dir=tmpdir,
                now_provider=lambda: FIXED_NOW,
            )
            behaviors = {
                "GOOGL": sample_final_state(),
                "META": RuntimeError("upstream provider error"),
            }

            result = run_batch_reports(
                settings,
                graph_factory=make_graph_factory(behaviors, created),
            )

            self.assertEqual(result.successful_count, 1)
            self.assertEqual(result.failed_count, 1)
            self.assertTrue(
                all(
                    entry["selected_analysts"]
                    == ["market", "social", "news", "fundamentals"]
                    for entry in created
                )
            )
            self.assertTrue(all(not entry["debug"] for entry in created))
            self.assertTrue(
                all(
                    entry["config"]["openai_reasoning_effort"] == "high"
                    for entry in created
                )
            )

            success_path = result.output_dir / "GOOGL.md"
            failure_path = result.output_dir / "META.md"
            self.assertTrue(success_path.exists())
            self.assertTrue(failure_path.exists())
            self.assertIn("success", success_path.read_text(encoding="utf-8"))
            failure_body = failure_path.read_text(encoding="utf-8")
            self.assertIn("failed", failure_body)
            self.assertIn("upstream provider error", failure_body)
            self.assertEqual(
                [item.ticker for item in result.ticker_results],
                ["GOOGL", "META"],
            )
            self.assertEqual(result.ticker_results[1].status, "analysis_failed")

    def test_run_batch_reports_starts_requested_tickers_in_parallel(self):
        created = []
        started = {"count": 0}
        start_lock = threading.Lock()
        all_started = threading.Event()
        release = threading.Event()

        def blocking_success(_graph, _ticker, _trade_date):
            with start_lock:
                started["count"] += 1
                if started["count"] == 3:
                    all_started.set()
            if not release.wait(timeout=1):
                raise AssertionError("Timed out waiting to release blocked graph calls")
            return sample_final_state()

        with tempfile.TemporaryDirectory() as tmpdir:
            settings = build_batch_report_settings(
                tickers=["GOOGL", "META", "AMZN"],
                output_dir=tmpdir,
                now_provider=lambda: FIXED_NOW,
            )
            behaviors = {
                "GOOGL": [blocking_success],
                "META": [blocking_success],
                "AMZN": [blocking_success],
            }
            outcome = {}

            def run_batch():
                try:
                    outcome["result"] = run_batch_reports(
                        settings,
                        graph_factory=make_graph_factory(behaviors, created),
                    )
                except Exception as exc:  # pragma: no cover - test failure path
                    outcome["error"] = exc

            worker = threading.Thread(target=run_batch)
            worker.start()
            try:
                self.assertTrue(
                    all_started.wait(timeout=1),
                    "expected all ticker analyses to start before release",
                )
            finally:
                release.set()
                worker.join(timeout=1)

            self.assertFalse(worker.is_alive())
            self.assertNotIn("error", outcome)
            self.assertEqual(outcome["result"].successful_count, 3)

    def test_run_batch_reports_retries_rate_limited_ticker_without_failure_markdown(self):
        created = []
        writes: list[tuple[str, str]] = []
        events: list[tuple[str, dict]] = []
        clock = FakeClock()

        def recording_writer(path: Path, text: str) -> None:
            writes.append((path.name, text))
            path.write_text(text, encoding="utf-8")

        def record_event(name: str, payload: dict) -> None:
            events.append((name, payload))

        with tempfile.TemporaryDirectory() as tmpdir:
            settings = build_batch_report_settings(
                tickers=["AAPL", "MSFT"],
                output_dir=tmpdir,
                now_provider=lambda: FIXED_NOW,
            )
            behaviors = {
                "AAPL": [
                    StructuredRateLimitError("AAPL quota exceeded"),
                    sample_final_state(),
                ],
                "MSFT": [sample_final_state()],
            }

            result = run_batch_reports(
                settings,
                graph_factory=make_graph_factory(behaviors, created),
                write_text=recording_writer,
                monotonic=clock.monotonic,
                sleep=clock.sleep,
                backoff_delay_provider=lambda _attempt: 5.0,
                scheduler_event_listener=record_event,
            )

            self.assertEqual(result.successful_count, 2)
            self.assertEqual(clock.sleep_calls, [5.0])
            self.assertEqual(
                [payload["delay_seconds"] for name, payload in events if name == "rate_limited"],
                [5.0],
            )
            aapl_writes = [body for name, body in writes if name == "AAPL.md"]
            self.assertEqual(len(aapl_writes), 1)
            self.assertIn("success", aapl_writes[0])
            self.assertNotIn("failed", aapl_writes[0])
            config_summaries = {
                (
                    entry["config"]["llm_provider"],
                    entry["config"]["quick_think_llm"],
                    entry["config"]["deep_think_llm"],
                    entry["config"]["output_language"],
                )
                for entry in created
            }
            self.assertEqual(len(config_summaries), 1)

    def test_run_batch_reports_reduces_concurrency_and_ramps_back_up(self):
        created = []
        events: list[tuple[str, dict]] = []
        clock = FakeClock()
        rate_limit_count = {"value": 0}
        rate_limit_lock = threading.Lock()
        both_rate_limited = threading.Event()

        def rate_limit_then_signal(label: str):
            def behavior(_graph, _ticker, _trade_date):
                with rate_limit_lock:
                    rate_limit_count["value"] += 1
                    if rate_limit_count["value"] == 2:
                        both_rate_limited.set()
                raise StructuredRateLimitError(f"{label} throttled")

            return behavior

        def delayed_success(_graph, _ticker, _trade_date):
            if not both_rate_limited.wait(timeout=1):
                raise AssertionError("Expected both rate-limit events before success")
            return sample_final_state()

        def record_event(name: str, payload: dict) -> None:
            events.append((name, payload))

        with tempfile.TemporaryDirectory() as tmpdir:
            settings = build_batch_report_settings(
                tickers=["AAPL", "MSFT", "NFLX"],
                output_dir=tmpdir,
                now_provider=lambda: FIXED_NOW,
            )
            behaviors = {
                "AAPL": [rate_limit_then_signal("AAPL"), sample_final_state()],
                "MSFT": [rate_limit_then_signal("MSFT"), sample_final_state()],
                "NFLX": [delayed_success],
            }

            result = run_batch_reports(
                settings,
                graph_factory=make_graph_factory(behaviors, created),
                monotonic=clock.monotonic,
                sleep=clock.sleep,
                backoff_delay_provider=lambda _attempt: 1.0,
                scheduler_event_listener=record_event,
            )

            self.assertEqual(result.successful_count, 3)
            self.assertEqual(clock.sleep_calls, [1.0])
            self.assertEqual(
                [payload["new_limit"] for name, payload in events if name == "concurrency_changed"],
                [2, 1, 2, 3],
            )

    def test_run_batch_reports_preserves_ticker_order_when_completion_order_differs(self):
        created = []

        def slow_success(_graph, _ticker, _trade_date):
            time.sleep(0.05)
            return sample_final_state()

        with tempfile.TemporaryDirectory() as tmpdir:
            settings = build_batch_report_settings(
                tickers=["GOOGL", "META"],
                output_dir=tmpdir,
                now_provider=lambda: FIXED_NOW,
            )
            behaviors = {
                "GOOGL": [slow_success],
                "META": [sample_final_state()],
            }

            result = run_batch_reports(
                settings,
                graph_factory=make_graph_factory(behaviors, created),
            )

            self.assertEqual(
                [item.ticker for item in result.ticker_results],
                ["GOOGL", "META"],
            )
            self.assertEqual(
                [item.status for item in result.ticker_results],
                ["success", "success"],
            )

    def test_run_batch_reports_distinguishes_write_failures(self):
        call_count = {"value": 0}

        def flaky_writer(path: Path, text: str) -> None:
            call_count["value"] += 1
            if call_count["value"] == 1:
                raise OSError("disk full")
            path.write_text(text, encoding="utf-8")

        with tempfile.TemporaryDirectory() as tmpdir:
            settings = build_batch_report_settings(
                tickers=["AAPL"],
                output_dir=tmpdir,
                now_provider=lambda: FIXED_NOW,
            )
            result = run_batch_reports(
                settings,
                graph_factory=make_graph_factory({"AAPL": sample_final_state()}, []),
                write_text=flaky_writer,
            )

            self.assertTrue(result.has_failures)
            self.assertEqual(result.ticker_results[0].status, "write_failed")
            self.assertIsNone(result.ticker_results[0].analysis_error)
            self.assertEqual(result.ticker_results[0].write_error, "disk full")
            failure_report = (result.output_dir / "AAPL.md").read_text(encoding="utf-8")
            self.assertIn("Report write failed after successful analysis", failure_report)
            self.assertIn("failed", failure_report)


if __name__ == "__main__":
    unittest.main()
