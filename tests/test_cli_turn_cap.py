"""Task 29 — a CLI runner that stops at its native turn cap (`grok
--max-turns`, stderr `Error: max turns reached`, exit 1) yields an incomplete
review, never a crashed run; other non-zero exits without a findings file
still raise. `Budget.tier_turns` is the row's turns before any `max-turns`
ceiling — the native cap of a CLI."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

_ROOT: Path = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location("reviewer", _ROOT / "scripts" / "reviewer.py")
assert _SPEC is not None and _SPEC.loader is not None
reviewer = importlib.util.module_from_spec(_SPEC)
sys.modules["reviewer"] = reviewer
_SPEC.loader.exec_module(reviewer)

GROK_STDOUT: str = json.dumps({"usage": {"input_tokens": 1000, "output_tokens": 50, "cache_read_input_tokens": 200}, "num_turns": 12, "total_cost_usd": 0.5})


def _invoke_with(returncode: int, stderr: str) -> Any:
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, returncode, stdout=GROK_STDOUT, stderr=stderr)

    orig = reviewer._run_cli_process
    reviewer._run_cli_process = fake_run  # type: ignore[assignment]
    try:
        with tempfile.TemporaryDirectory() as tmp:
            return reviewer._invoke_cli_agent(argv=["grok", "--max-turns", "12"], workspace=Path(tmp), findings_path=Path(tmp) / ".aiprr" / "findings.json",
                                              env={}, cli_name="xAI Grok", usage_parser=reviewer.parse_grok_usage)
    finally:
        reviewer._run_cli_process = orig  # type: ignore[assignment]


class NativeTurnCapExhaustion(unittest.TestCase):
    def test_cap_hit_without_findings_is_an_incomplete_review(self) -> None:
        result = _invoke_with(1, "Error: max turns reached\n")
        self.assertEqual(result.status, reviewer.REVIEW_STATUS_INCOMPLETE); self.assertTrue(result.incomplete)
        self.assertEqual(result.findings, []); self.assertIn("turn cap", result.status_note)
        self.assertIsNotNone(result.usage); self.assertEqual(result.usage.turns, 12)

    def test_other_nonzero_exit_without_findings_still_raises(self) -> None:
        with self.assertRaises(RuntimeError):
            _invoke_with(2, "boom: unrelated vendor error\n")

    def test_marker_is_a_constant(self) -> None:
        self.assertIn("max turns reached", reviewer.CLI_TURN_CAP_STDERR_MARKERS)


class TierTurnsForTheNativeCap(unittest.TestCase):
    def test_tier_turns_ignores_the_max_turns_ceiling(self) -> None:
        b = reviewer.resolve_budget("critical", max_turns_input=12, has_deep=True)
        self.assertEqual((b.turns, b.tier_turns, b.turns_capped_by_input), (12, 40, True))
        self.assertEqual(reviewer.resolve_budget("low").tier_turns, 8)
        self.assertEqual(reviewer.resolve_budget("standard", profile="fixed").tier_turns, reviewer.DEFAULT_MAX_TURNS)


class CapHitRetry(unittest.TestCase):
    """v3.4.0: a tier-derived cap that proves too small is raised once."""

    def _run(self, outcomes: list[tuple[int, str, bool]], *, retry: bool = True, first_seconds: float = 0.0) -> tuple[Any, list[list[str]]]:
        calls: list[list[str]] = []
        with tempfile.TemporaryDirectory() as tmp:
            findings = Path(tmp) / ".aiprr" / "findings.json"
            findings.parent.mkdir(parents=True)

            def fake_run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
                code, stderr, writes = outcomes[len(calls)]
                calls.append(argv)
                if writes:
                    findings.write_text(json.dumps({"summary": "retried review", "findings": []}), encoding="utf-8")
                return subprocess.CompletedProcess(argv, code, stdout=GROK_STDOUT, stderr=stderr)

            clock = iter([0.0, first_seconds, first_seconds, first_seconds * 4]) if first_seconds else None
            orig_run, orig_log, orig_mono = reviewer._run_cli_process, reviewer.log, reviewer.time.monotonic
            reviewer._run_cli_process = fake_run  # type: ignore[assignment]
            reviewer.log = lambda *_a, **_k: None  # type: ignore[assignment]
            if clock is not None:
                reviewer.time.monotonic = lambda: next(clock)  # type: ignore[assignment]
            try:
                result = reviewer._invoke_cli_agent(
                    argv=["grok", "--max-turns", "8"], workspace=Path(tmp), findings_path=findings, env={},
                    cli_name="xAI Grok", usage_parser=reviewer.parse_grok_usage,
                    cap_retry_argv=["grok", "--max-turns", "16"] if retry else None, cap_retry_turns=16 if retry else 0,
                    native_cap_turns=8,
                )
            finally:
                reviewer._run_cli_process, reviewer.log, reviewer.time.monotonic = orig_run, orig_log, orig_mono  # type: ignore[assignment]
        return result, calls

    def test_cap_hit_then_success_posts_the_retry_and_bills_both(self) -> None:
        result, calls = self._run([(1, "Error: max turns reached\n", False), (0, "", True)])
        self.assertEqual([c[-1] for c in calls], ["8", "16"])
        self.assertFalse(result.incomplete)
        self.assertIn("retried review", result.summary)
        self.assertIn("turn cap raised to 16", result.summary)
        self.assertEqual(result.usage.turns, 24)

    def test_cap_hit_twice_is_incomplete_with_both_attempts_billed(self) -> None:
        result, calls = self._run([(1, "Error: max turns reached\n", False), (1, "Error: max turns reached\n", False)])
        self.assertEqual(len(calls), 2)
        self.assertEqual(result.status, reviewer.REVIEW_STATUS_INCOMPLETE)
        self.assertIn("agent-max-turns: '45'", result.summary)
        self.assertIn("stopped at 16 turns", result.summary)
        self.assertNotIn("split the PR", result.summary)
        self.assertIn("turn cap raised to 16", result.summary)
        self.assertEqual(result.usage.turns, 24)

    def test_no_retry_argv_keeps_the_single_attempt(self) -> None:
        result, calls = self._run([(1, "Error: max turns reached\n", False)], retry=False)
        self.assertEqual(len(calls), 1)
        self.assertTrue(result.incomplete)

    def test_no_retry_when_a_doubled_attempt_would_not_fit_the_timeout(self) -> None:
        # 350 s for 8 turns projects 700 s for 16: 1050 s > 900 s → no retry.
        result, calls = self._run([(1, "Error: max turns reached\n", False)], first_seconds=350.0)
        self.assertEqual(len(calls), 1)
        self.assertTrue(result.incomplete)
        self.assertIn("stopped at 8 turns", result.summary)

    def test_retry_when_a_doubled_attempt_fits_the_timeout(self) -> None:
        # 250 s for 8 turns projects 500 s for 16: 750 s ≤ 900 s → retry.
        _, calls = self._run([(1, "Error: max turns reached\n", False), (0, "", True)], first_seconds=250.0)
        self.assertEqual(len(calls), 2)

    def test_exit_zero_retry_then_cap_stop_reports_the_unraised_cap(self) -> None:
        # The single retry went to the exit-0 path, so the cap was never raised.
        result, calls = self._run([(0, "", False), (1, "Error: max turns reached\n", False)])
        self.assertEqual([c[-1] for c in calls], ["8", "8"])
        self.assertIn("stopped at 8 turns", result.summary)
        self.assertNotIn("stopped at 16", result.summary)

    def test_retry_gets_only_the_remaining_timeout_and_soft_fails_on_it(self) -> None:
        timeouts: list[int] = []

        def fake_run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            timeouts.append(kw["timeout"])
            if len(timeouts) == 1:
                return subprocess.CompletedProcess(argv, 1, stdout=GROK_STDOUT, stderr="Error: max turns reached\n")
            raise subprocess.TimeoutExpired(argv, kw["timeout"])

        clock = iter([0.0, 250.0])
        orig_run, orig_log, orig_mono = reviewer._run_cli_process, reviewer.log, reviewer.time.monotonic
        reviewer._run_cli_process = fake_run  # type: ignore[assignment]
        reviewer.log = lambda *_a, **_k: None  # type: ignore[assignment]
        reviewer.time.monotonic = lambda: next(clock, 250.0)  # type: ignore[assignment]
        try:
            with tempfile.TemporaryDirectory() as tmp:
                result = reviewer._invoke_cli_agent(
                    argv=["grok", "--max-turns", "8"], workspace=Path(tmp), findings_path=Path(tmp) / ".aiprr" / "findings.json",
                    env={}, cli_name="xAI Grok", usage_parser=reviewer.parse_grok_usage,
                    cap_retry_argv=["grok", "--max-turns", "16"], cap_retry_turns=16, native_cap_turns=8,
                )
        finally:
            reviewer._run_cli_process, reviewer.log, reviewer.time.monotonic = orig_run, orig_log, orig_mono  # type: ignore[assignment]
        self.assertEqual(timeouts, [reviewer.CLI_INVOCATION_TIMEOUT, reviewer.CLI_INVOCATION_TIMEOUT - 250])
        self.assertTrue(result.incomplete)
        self.assertIn("More turns would not have helped", result.summary)
        self.assertEqual(result.usage.turns, 12)

    def test_retry_timeout_with_findings_bills_both_and_names_the_real_budget(self) -> None:
        calls: list[int] = []

        with tempfile.TemporaryDirectory() as tmp:
            findings = Path(tmp) / ".aiprr" / "findings.json"
            findings.parent.mkdir(parents=True)

            def fake_run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
                calls.append(kw["timeout"])
                if len(calls) == 1:
                    return subprocess.CompletedProcess(argv, 1, stdout=GROK_STDOUT, stderr="Error: max turns reached\n")
                findings.write_text(json.dumps({"summary": "early write", "findings": []}), encoding="utf-8")
                raise subprocess.TimeoutExpired(argv, kw["timeout"])

            clock = iter([0.0, 100.0])
            orig_run, orig_log, orig_mono = reviewer._run_cli_process, reviewer.log, reviewer.time.monotonic
            reviewer._run_cli_process = fake_run  # type: ignore[assignment]
            reviewer.log = lambda *_a, **_k: None  # type: ignore[assignment]
            reviewer.time.monotonic = lambda: next(clock, 100.0)  # type: ignore[assignment]
            try:
                result = reviewer._invoke_cli_agent(
                    argv=["grok", "--max-turns", "8"], workspace=Path(tmp), findings_path=findings, env={},
                    cli_name="xAI Grok", usage_parser=reviewer.parse_grok_usage,
                    cap_retry_argv=["grok", "--max-turns", "16"], cap_retry_turns=16, native_cap_turns=8,
                )
            finally:
                reviewer._run_cli_process, reviewer.log, reviewer.time.monotonic = orig_run, orig_log, orig_mono  # type: ignore[assignment]
        self.assertEqual(result.status, reviewer.REVIEW_STATUS_TIMEOUT)
        self.assertIn("800s timeout", result.status_note)
        self.assertIn("turn cap raised to 16", result.summary)
        self.assertEqual(result.usage.turns, 12)

    def test_cap_stop_advice_never_points_below_the_cap_hit(self) -> None:
        self.assertIn("agent-max-turns: '45'", reviewer.cap_stop_advice(0))
        self.assertIn("agent-max-turns: '45'", reviewer.cap_stop_advice(20))
        self.assertIn("agent-max-turns: '80'", reviewer.cap_stop_advice(60))
        self.assertIn("agent-max-turns: '100'", reviewer.cap_stop_advice(80))
        self.assertIn("agent-max-turns: '65'", reviewer.cap_stop_advice(45))

    def test_other_nonzero_exit_is_not_retried(self) -> None:
        with self.assertRaises(RuntimeError):
            self._run([(2, "boom\n", False)])

    def test_retry_turns_are_doubled_and_bounded(self) -> None:
        self.assertEqual([reviewer.cap_retry_turns_for(n) for n in (0, 8, 20, 40, 45, 90)], [0, 16, 40, 80, 80, 90])


class GrokCapRetryWiring(unittest.TestCase):
    def _kwargs(self, provider: Any) -> dict[str, Any]:
        captured: dict[str, Any] = {}

        def fake_invoke(**kw: Any) -> Any:
            captured.update(kw)
            return reviewer.ReviewResult(summary="ok", findings=[])

        orig = reviewer._invoke_cli_agent
        reviewer._invoke_cli_agent = fake_invoke  # type: ignore[assignment]
        try:
            with tempfile.TemporaryDirectory() as td:
                ctx = reviewer.PRContext(title="t", author="a", head_ref="h", base_ref="main", state="open", additions=1, deletions=0, commits=1, body="b")
                provider.run_review(pr_context=ctx, review_instructions="RUBRIC", workspace=Path(td), output_dir=Path(td))
        finally:
            reviewer._invoke_cli_agent = orig  # type: ignore[assignment]
        return captured

    def test_tier_cap_gets_a_raised_retry_with_a_matching_directive(self) -> None:
        provider = reviewer.GrokProvider(api_key="k", model="")
        self.assertTrue(reviewer.apply_native_turn_cap(provider, provider_id="grok", budget_profile=reviewer.BUDGET_PROFILE_AUTO, turns=8))
        self.assertTrue(provider.native_cap_from_tier)
        kw = self._kwargs(provider)
        retry = kw["cap_retry_argv"]
        self.assertEqual(retry[retry.index("--max-turns") + 1], "16")
        self.assertIn("**Turn budget: 16 turns.**", retry[retry.index("--rules") + 1])
        self.assertEqual(kw["cap_retry_turns"], 16)
        self.assertEqual(kw["native_cap_turns"], 8)

    def test_explicit_agent_max_turns_is_never_raised(self) -> None:
        provider = reviewer.GrokProvider(api_key="k", model="", max_turns=8)
        self.assertFalse(reviewer.apply_native_turn_cap(provider, provider_id="grok", budget_profile=reviewer.BUDGET_PROFILE_AUTO, turns=20))
        kw = self._kwargs(provider)
        self.assertIsNone(kw["cap_retry_argv"])
        self.assertEqual(kw["cap_retry_turns"], 0)


if __name__ == "__main__":
    unittest.main()
