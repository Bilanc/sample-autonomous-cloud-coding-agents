"""Tests for lint verification and command parsing."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

import post_hooks
from post_hooks import (
    DEFAULT_LINT_COMMAND,
    VerifyOutcome,
    is_verify_command_inert,
    resolve_verify_argv,
    verify_lint,
)


class TestResolveVerifyArgv:
    @pytest.mark.parametrize("command", ["", "   ", None])
    def test_missing_command_falls_back_to_default(self, command):
        # Given a repository without a lint command
        # When the command is resolved
        argv = resolve_verify_argv(command, DEFAULT_LINT_COMMAND)

        # Then lint uses the default mise task
        assert argv == ["mise", "run", "lint"]

    def test_configured_command_splits_to_argv(self):
        assert resolve_verify_argv("npm run build", "") == ["npm", "run", "build"]
        assert resolve_verify_argv("gradle build", "") == ["gradle", "build"]

    def test_quoted_args_preserved(self):
        # Given a command containing a quoted argument
        command = 'make "target with spaces"'

        # When the command is resolved
        argv = resolve_verify_argv(command, DEFAULT_LINT_COMMAND)

        # Then the argument stays together
        assert argv == ["make", "target with spaces"]

    def test_chained_command_runs_through_a_shell(self):
        # #72: a && / | / ; chain must run via `bash -lc` so the WHOLE chain
        # executes. Previously shlex-split into one `npm` call with `&&`/`npm`/…
        # as bogus args — `npm ci` ran, ignored the rest, exited 0, and a broken
        # lint/test in the chain NEVER ran (false "build OK").
        assert resolve_verify_argv("npm ci && npm run lint && npm test", "") == [
            "bash",
            "-lc",
            "npm ci && npm run lint && npm test",
        ]

    def test_other_shell_operators_also_wrap(self):
        for cmd in ("eslint . | tee out.txt", "make build; make test", "tsc > /dev/null"):
            argv = resolve_verify_argv(cmd, "")
            assert argv[:2] == ["bash", "-lc"], cmd
            assert argv[2] == cmd

    def test_plain_command_still_direct_argv(self):
        # No operators → still a direct exec (no shell wrapper).
        assert resolve_verify_argv("npm run build", "") == ["npm", "run", "build"]

    def test_env_assignment_prefix_wraps_in_shell(self):
        # A leading VAR=value env-prefix is shell syntax. Exec'd
        # directly, shlex-split makes the FIRST token the "program" (VAR=value) →
        # FileNotFoundError, crashing the task before the build runs. Must route
        # through bash -lc so the assignment takes effect. (Observed in practice: a
        # lint_command of `MISE_EXPERIMENTAL=1 mise //cdk:eslint` crashed at exit 1.)
        assert resolve_verify_argv("MISE_EXPERIMENTAL=1 mise //cdk:eslint", "") == [
            "bash",
            "-lc",
            "MISE_EXPERIMENTAL=1 mise //cdk:eslint",
        ]

    def test_multiple_env_assignments_wrap(self):
        cmd = "FOO=1 BAR=2 make build"
        assert resolve_verify_argv(cmd, "") == ["bash", "-lc", cmd]

    def test_equals_not_at_start_is_not_an_env_prefix(self):
        # An `=` inside a later arg (not a leading VAR= token) is NOT an env prefix
        # — a plain command with such an arg still execs directly.
        assert resolve_verify_argv("npm run build --define=X=1", "") == [
            "npm",
            "run",
            "build",
            "--define=X=1",
        ]

    def test_command_that_cannot_be_split_runs_through_a_shell(self):
        for cmd in ("npm run 'build", "npm run build \\"):
            assert resolve_verify_argv(cmd, "") == ["bash", "-lc", cmd], cmd


class TestVerifyLint:
    def _capture_argv(self, monkeypatch):
        seen = {}

        def fake_run_cmd(argv, **kw):
            seen["argv"] = argv
            seen["kw"] = kw
            return SimpleNamespace(returncode=0)

        monkeypatch.setattr(post_hooks, "run_cmd", fake_run_cmd)
        return seen

    def test_lint_defaults_to_mise_with_configured_timeout(self, monkeypatch):
        # Given no configured lint command
        seen = self._capture_argv(monkeypatch)

        # When post-agent lint runs
        outcome = verify_lint("/repo")

        # Then it runs the default command with the lint timeout
        assert outcome.passed is True
        assert outcome.timed_out is False
        assert seen["argv"] == ["mise", "run", "lint"]
        assert seen["kw"]["timeout"] == post_hooks.LINT_VERIFY_TIMEOUT_S

    def test_lint_uses_configured_command(self, monkeypatch):
        seen = self._capture_argv(monkeypatch)
        assert verify_lint("/repo", "ruff check .").passed is True
        assert seen["argv"] == ["ruff", "check", "."]

    def test_timeout_is_reported_separately(self, monkeypatch):
        # Given a lint command that exceeds the time limit
        def boom(argv, **kw):
            raise subprocess.TimeoutExpired(cmd=argv, timeout=1)

        monkeypatch.setattr(post_hooks, "run_cmd", boom)

        # When post-agent lint runs
        outcome = verify_lint("/repo", "npm run lint")

        # Then the result identifies a timeout
        assert outcome == VerifyOutcome(passed=False, timed_out=True)

    @pytest.mark.parametrize(
        ("exit_code", "stderr", "expected"),
        [
            (1, "", VerifyOutcome(passed=False)),
            (2, "eslint: 3 errors", VerifyOutcome(passed=False)),
            (127, "yarn: command not found", VerifyOutcome(passed=False, inert=True)),
            (1, "mise ERROR no task named 'lint'", VerifyOutcome(passed=False, inert=True)),
            (
                1,
                "yarn error ENOSPC: no space left on device, write",
                VerifyOutcome(passed=False, infra_failed=True),
            ),
            (137, "Killed", VerifyOutcome(passed=False, infra_failed=True)),
            # OOM kills can leave just ordinary output or an unrelated "not found" in stderr.
            (137, "checking...\naborting", VerifyOutcome(passed=False, infra_failed=True)),
            (
                137,
                "[//cdk:test] Linear project is not found — skipping\nERROR task failed",
                VerifyOutcome(passed=False, infra_failed=True),
            ),
        ],
    )
    def test_classify_unsuccessful_lint(self, monkeypatch, exit_code, stderr, expected):
        # Given a lint process that exits unsuccessfully
        monkeypatch.setattr(
            post_hooks,
            "run_cmd",
            lambda argv, **kw: SimpleNamespace(returncode=exit_code, stderr=stderr),
        )

        # When post-agent lint runs
        outcome = verify_lint("/repo")

        # Then missing commands and infrastructure faults are distinct from lint failures
        assert outcome == expected


class TestIsVerifyCommandInert:
    def test_mise_no_tasks_defined_is_inert(self):
        assert is_verify_command_inert(1, "mise ERROR no tasks defined in /repo") is True

    def test_command_not_found_exit_127_is_inert(self):
        assert is_verify_command_inert(127, "gradle: command not found") is True

    def test_no_task_named_is_inert(self):
        assert is_verify_command_inert(1, "mise ERROR: no task named 'build'") is True

    def test_genuine_build_failure_is_NOT_inert(self):
        # Real compiler/test output, exited non-zero → meaningful gating signal.
        real_failure = "TypeError: cannot read property 'x'\n1 test failed"
        assert is_verify_command_inert(2, real_failure) is False

    def test_clean_exit_is_not_inert(self):
        assert is_verify_command_inert(0, "") is False
