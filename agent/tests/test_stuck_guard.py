"""Tests for the repeated failures reported at the turn limit."""

from __future__ import annotations

from stuck_guard import WINDOW, WINDOW_FAIL_THRESHOLD, StuckGuard, _looks_failed

OOM = "[//cdk:test] FAILED (exit 134)\n<--- Last few GCs --->\nJavaScript heap out of memory"
OK = "Tests passed. 2813 passed."
CMD = {"command": "MISE_EXPERIMENTAL=1 mise //cdk:test"}


class TestFailureDetection:
    def test_oom_exit_134_is_failure(self):
        assert _looks_failed(OOM) is True

    def test_command_not_found_is_failure(self):
        assert _looks_failed("bash: line 1: yarn: command not found") is True

    def test_clean_output_is_not_failure(self):
        assert _looks_failed(OK) is False

    def test_exit_zero_is_not_failure(self):
        assert _looks_failed("done (exit 0)") is False

    def test_unrecognized_output_is_not_failure(self):
        # Conservative: unknown response must not be punished as a failure.
        assert _looks_failed("here is the file content you asked for") is False

    def test_empty_is_not_failure(self):
        assert _looks_failed("") is False


class TestRecentFailureSummary:
    def test_a_completed_call_is_no_failure_whatever_its_output_says(self):
        # Given a script that contains a nonzero exit code
        guard = StuckGuard()
        script = "#!/bin/bash\nif ! command -v yarn; then\n  exit 1\nfi\n"

        # When the caller reports that the read succeeded
        for _ in range(WINDOW):
            guard.record_tool_result({"file_path": "scripts/build.sh"}, script, failed=False)

        # Then no failure is reported
        assert guard.recent_failure_summary() is None

    def test_a_reported_failure_counts_without_a_marker_in_its_text(self):
        # Given a tool error without a known failure marker
        guard = StuckGuard()

        # When the caller reports the failed reads
        for _ in range(WINDOW):
            guard.record_tool_result({"file_path": "a.txt"}, "File does not exist.", failed=True)

        # Then the summary includes the file and error
        assert (
            guard.recent_failure_summary()
            == "last tool calls repeated: `a.txt` — File does not exist."
        )

    def test_different_test_failures_are_not_summarised_as_one(self):
        # Given repeated runs of the same test suite
        guard = StuckGuard()

        # When each run fails on a different test
        for i in range(WINDOW):
            guard.record_tool_result(CMD, f"FAIL test/file_{i}.test.ts\nexit code 1")

        # Then no single error dominates the results
        assert guard.recent_failure_summary() is None

    def test_summary_names_the_last_command_with_the_repeated_error(self):
        # Given one successful command and five variants that fail the same way
        guard = StuckGuard()
        guard.record_tool_result({"command": "git status"}, OK)

        # When the failures fill the rest of the window
        for i in range(WINDOW_FAIL_THRESHOLD):
            guard.record_tool_result(
                {"command": f"git push origin branch-{i}"}, "fatal: invalid credentials"
            )

        # Then the turn-limit diagnostic names the most recent command and the error
        assert guard.recent_failure_summary() == (
            "last tool calls repeated: `git push origin branch-4` — fatal: invalid credentials"
        )

    def test_no_summary_when_the_window_is_mostly_successful(self):
        # Given a new task
        guard = StuckGuard()

        # When every command succeeds
        for _ in range(WINDOW):
            guard.record_tool_result(CMD, OK)

        # Then no failure is reported
        assert guard.recent_failure_summary() is None

    def test_no_summary_below_the_failure_threshold(self):
        # Given four failures and two successful calls
        guard = StuckGuard()

        # When the six calls fill the window
        for output in [OOM, OK, OOM, OK, OOM, OOM]:
            guard.record_tool_result(CMD, output)

        # Then four failures are too few to report
        assert guard.recent_failure_summary() is None

    def test_no_summary_before_the_window_is_full(self):
        # Given a new task
        guard = StuckGuard()

        # When the same error reaches the threshold before the sixth call
        for _ in range(WINDOW_FAIL_THRESHOLD):
            guard.record_tool_result(CMD, OOM)

        # Then the diagnostic waits for a full window
        assert guard.recent_failure_summary() is None
