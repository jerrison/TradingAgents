import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from typer.testing import CliRunner

from cli.main import app
from scripts import generate_reports
from tradingagents.batch_reports import (
    DEFAULT_DEEP_THINK_LLM,
    DEFAULT_LLM_PROVIDER,
    DEFAULT_OUTPUT_LANGUAGE,
    DEFAULT_OUTPUT_ROOT,
    DEFAULT_QUICK_THINK_LLM,
    DEFAULT_RESEARCH_DEPTH,
)


class BatchReportCliTests(unittest.TestCase):
    def setUp(self):
        self.runner = CliRunner()

    @patch("cli.main.execute_batch_report_job")
    def test_batch_report_command_passes_defaults_to_shared_runner(self, mock_execute):
        mock_execute.return_value = SimpleNamespace(has_failures=False)

        result = self.runner.invoke(app, ["batch-report"])

        self.assertEqual(result.exit_code, 0)
        kwargs = mock_execute.call_args.kwargs
        self.assertIsNone(kwargs["tickers"])
        self.assertIsNone(kwargs["analysis_date"])
        self.assertEqual(kwargs["output_language"], DEFAULT_OUTPUT_LANGUAGE)
        self.assertIsNone(kwargs["analysts"])
        self.assertEqual(kwargs["research_depth"], DEFAULT_RESEARCH_DEPTH)
        self.assertEqual(kwargs["llm_provider"], DEFAULT_LLM_PROVIDER)
        self.assertEqual(kwargs["quick_think_llm"], DEFAULT_QUICK_THINK_LLM)
        self.assertEqual(kwargs["deep_think_llm"], DEFAULT_DEEP_THINK_LLM)
        self.assertIsNone(kwargs["reasoning_effort"])
        self.assertEqual(kwargs["output_dir"], DEFAULT_OUTPUT_ROOT)

    @patch("cli.main.execute_batch_report_job")
    def test_batch_report_command_supports_repeated_options(self, mock_execute):
        mock_execute.return_value = SimpleNamespace(has_failures=False)

        result = self.runner.invoke(
            app,
            [
                "batch-report",
                "--ticker",
                "NVDA",
                "--ticker",
                "MSFT",
                "--analyst",
                "market",
                "--analyst",
                "news",
                "--output-dir",
                "custom-reports",
            ],
        )

        self.assertEqual(result.exit_code, 0)
        kwargs = mock_execute.call_args.kwargs
        self.assertEqual(kwargs["tickers"], ["NVDA", "MSFT"])
        self.assertEqual(kwargs["analysts"], ["market", "news"])
        self.assertEqual(kwargs["output_dir"], Path("custom-reports"))

    @patch("cli.main.execute_batch_report_job")
    def test_batch_report_command_returns_non_zero_for_partial_failures(self, mock_execute):
        mock_execute.return_value = SimpleNamespace(has_failures=True)

        result = self.runner.invoke(app, ["batch-report"])

        self.assertEqual(result.exit_code, 1)

    @patch("cli.main.execute_batch_report_job")
    def test_batch_report_command_prints_value_errors(self, mock_execute):
        mock_execute.side_effect = ValueError("bad input")

        result = self.runner.invoke(app, ["batch-report"])

        self.assertEqual(result.exit_code, 1)
        self.assertIn("bad input", result.stdout)


class BatchReportScriptWrapperTests(unittest.TestCase):
    @patch("scripts.generate_reports.batch_reports_main", return_value=0)
    def test_generate_reports_script_delegates_to_batch_main(self, mock_main):
        exit_code = generate_reports.main(["--ticker", "NVDA"])

        self.assertEqual(exit_code, 0)
        mock_main.assert_called_once_with(["--ticker", "NVDA"])


if __name__ == "__main__":
    unittest.main()
