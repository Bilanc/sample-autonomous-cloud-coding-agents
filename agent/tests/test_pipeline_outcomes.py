"""Unit tests for pipeline task outcome resolution and error chaining."""

import pytest

from config import NEEDS_INPUT_MARKER
from hooks import _record_blocker_reason
from models import AgentResult
from pipeline import (
    _apply_delivery_gate,
    _chain_prior_agent_error,
    _resolve_overall_task_status,
    _starts_with_needs_input_marker,
    _strip_needs_input_marker,
)


class TestNeedsInputMarker:
    """Clarify-before-spend (UX #4): detect + strip the hold-and-ask marker."""

    def test_detects_marker_on_first_line(self):
        text = f"{NEEDS_INPUT_MARKER}\nWhich page feels slow — the dashboard or the list?"
        assert _starts_with_needs_input_marker(text) is True

    def test_detects_marker_after_leading_blank_lines(self):
        text = f"\n\n{NEEDS_INPUT_MARKER} What target latency are you aiming for?"
        assert _starts_with_needs_input_marker(text) is True

    def test_ignores_marker_buried_mid_message(self):
        # A stray mention deep in prose is NOT a hold signal — only the first line.
        text = f"I made the change.\nBy the way {NEEDS_INPUT_MARKER} is our sentinel."
        assert _starts_with_needs_input_marker(text) is False

    def test_none_or_empty_is_not_a_hold(self):
        assert _starts_with_needs_input_marker(None) is False
        assert _starts_with_needs_input_marker("") is False
        assert _starts_with_needs_input_marker("Just a normal answer.") is False

    def test_strip_removes_leading_marker_only(self):
        text = f"{NEEDS_INPUT_MARKER}\nWhich part is slow?"
        assert _strip_needs_input_marker(text) == "Which part is slow?"
        # Idempotent-ish: no marker → unchanged (trimmed).
        assert _strip_needs_input_marker("  plain question?  ") == "plain question?"


class TestResolveOverallTaskStatus:
    def test_success_with_lint_ok(self):
        ar = AgentResult(status="success")
        status, err = _resolve_overall_task_status(ar, lint_ok=True, pr_url="https://pr")
        assert status == "success"
        assert err is None

    def test_end_turn_with_lint_ok(self):
        ar = AgentResult(status="end_turn")
        status, err = _resolve_overall_task_status(ar, lint_ok=True, pr_url=None)
        assert status == "success"
        assert err is None

    def test_success_preserves_existing_error(self):
        """If agent reports success with a non-fatal error, it's preserved on success."""
        ar = AgentResult(status="success", error="non-fatal warning")
        status, err = _resolve_overall_task_status(ar, lint_ok=True, pr_url=None)
        assert status == "success"
        assert err == "non-fatal warning"

    def test_required_lint_failure_fails_a_successful_agent_run(self):
        # Given a successful agent run
        agent = AgentResult(status="success")

        # When required lint fails after the agent finishes
        status, error = _resolve_overall_task_status(agent, lint_ok=False, pr_url="https://pr")

        # Then the task explains which check failed
        assert status == "error"
        assert error == "Lint verification failed"

    def test_unknown_is_always_error_even_with_pr(self):
        ar = AgentResult(status="unknown", error=None)
        overall, err = _resolve_overall_task_status(
            ar,
            lint_ok=True,
            pr_url="https://github.com/o/r/pull/1",
        )
        assert overall == "error"
        assert err is not None
        assert "ResultMessage" in (err or "")
        assert "unknown" in (err or "").lower()

    @pytest.mark.parametrize("lint_ok", [True, False])
    def test_unknown_merges_existing_agent_error(self, lint_ok):
        ar = AgentResult(status="unknown", error="receive_response() failed: boom")
        overall, err = _resolve_overall_task_status(ar, lint_ok=lint_ok, pr_url=None)
        assert overall == "error"
        assert err is not None
        assert "receive_response() failed: boom" in err
        assert "ResultMessage" in err

    @pytest.mark.parametrize("lint_ok", [True, False])
    def test_error_status_without_message_gets_default(self, lint_ok):
        ar = AgentResult(status="error", error=None)
        overall, err = _resolve_overall_task_status(ar, lint_ok=lint_ok, pr_url=None)
        assert overall == "error"
        assert err is not None
        assert "agent_status='error'" in err

    def test_error_status_preserves_agent_error(self):
        ar = AgentResult(status="error", error="OOM killed")
        status, err = _resolve_overall_task_status(ar, lint_ok=False, pr_url=None)
        assert status == "error"
        assert err == "OOM killed"

    def test_error_promotes_latched_blocker_reason(self):
        # #251 carry-path: a hook-detected blocker with no SDK error message is
        # promoted into the terminal reason so the CDK classifier gives a remedy.
        _record_blocker_reason("egress_denied", "blocked host", resource="pypi.org")
        ar = AgentResult(status="error", error=None)
        overall, err = _resolve_overall_task_status(ar, lint_ok=True, pr_url=None)
        assert overall == "error"
        assert err == "BLOCKED[egress_denied]: blocked host (resource: pypi.org)"

    def test_specific_agent_error_wins_over_latched_blocker(self):
        # A concrete SDK error must NOT be overwritten by the latch.
        _record_blocker_reason("egress_denied", "blocked host", resource="pypi.org")
        ar = AgentResult(status="error", error="receive_response() failed: boom")
        overall, err = _resolve_overall_task_status(ar, lint_ok=True, pr_url=None)
        assert overall == "error"
        assert err == "receive_response() failed: boom"

    def test_unknown_status_promotes_latched_blocker(self):
        # An egress denial that kills outbound calls is a likely cause of a
        # missing ResultMessage (agent_status=unknown). The precise blocker
        # reason must win over the generic SDK-no-result message.
        _record_blocker_reason("egress_denied", "blocked host", resource="pypi.org")
        ar = AgentResult(status="unknown", error=None)
        overall, err = _resolve_overall_task_status(ar, lint_ok=False, pr_url=None)
        assert overall == "error"
        assert err == "BLOCKED[egress_denied]: blocked host (resource: pypi.org)"

    def test_unknown_status_without_blocker_uses_sdk_message(self):
        ar = AgentResult(status="unknown", error=None)
        overall, err = _resolve_overall_task_status(ar, lint_ok=False, pr_url=None)
        assert overall == "error"
        assert "ResultMessage" in (err or "")

    def test_error_status_preserves_bedrock_entitlement_message(self):
        """Runner maps ResultMessage.is_error to agent_status=error; pipeline must fail."""
        ar = AgentResult(
            status="error",
            error=(
                "The model us.anthropic.claude-sonnet-4-6 is not available "
                "on your bedrock deployment."
            ),
        )
        overall, err = _resolve_overall_task_status(ar, lint_ok=True, pr_url=None)
        assert overall == "error"
        assert err is not None
        assert "not available" in err


class TestDeliveryGate:
    """A create-strategy new-work task that reported success but shipped
    NOTHING (no PR AND no commit) must be failed loudly, not COMPLETED —
    otherwise the platform reports success for work that was lost.

    Common args factory keeps each case to just the axis under test."""

    @staticmethod
    def _gate(
        overall_status: str = "success",
        result_error: str | None = None,
        *,
        workflow_read_only: bool = False,
        artifact_workflow: bool = False,
        needs_input: bool = False,
        ensure_pr_strategy: str = "create",
        pr_url: str | None = None,
        commit_landed: bool = False,
    ) -> tuple[str, str | None]:
        # Explicit typed kwargs (not **overrides) so `ty` can check each arg
        # against _apply_delivery_gate's signature.
        return _apply_delivery_gate(
            overall_status,
            result_error,
            workflow_read_only=workflow_read_only,
            artifact_workflow=artifact_workflow,
            needs_input=needs_input,
            ensure_pr_strategy=ensure_pr_strategy,
            pr_url=pr_url,
            commit_landed=commit_landed,
        )

    def test_success_no_pr_no_commit_becomes_lost(self):
        # The lost-deliverable case: agent-success, create strategy, nothing shipped.
        overall, err = self._gate()
        assert overall == "error"
        assert err is not None
        assert "deliverable=lost" in err

    def test_success_no_pr_but_commit_landed_is_no_pr(self):
        # A commit reached the branch but the PR failed to open — recoverable,
        # and the copy must say the work is NOT gone.
        overall, err = self._gate(commit_landed=True)
        assert overall == "error"
        assert err is not None
        assert "deliverable=no_pr" in err

    def test_success_with_pr_is_untouched(self):
        overall, err = self._gate(pr_url="https://github.com/o/r/pull/1")
        assert overall == "success"
        assert err is None

    def test_read_only_success_no_pr_stays_success(self):
        # pr_review ships no PR by design — never gate it.
        overall, err = self._gate(workflow_read_only=True)
        assert overall == "success"
        assert err is None

    def test_artifact_workflow_success_no_pr_stays_success(self):
        # An artifact workflow delivers an artifact_uri, not a PR.
        overall, err = self._gate(artifact_workflow=True)
        assert overall == "success"
        assert err is None

    def test_needs_input_success_no_pr_stays_success(self):
        # Clarify-and-hold is the one sanctioned new_task no-op.
        overall, err = self._gate(needs_input=True)
        assert overall == "success"
        assert err is None

    def test_non_create_strategy_success_no_pr_stays_success(self):
        # pr_iteration (push_resolve/resolve) legitimately opens no NEW PR.
        overall, err = self._gate(ensure_pr_strategy="push_resolve")
        assert overall == "success"
        assert err is None

    def test_already_error_is_left_error(self):
        # A task that already failed for another reason keeps that reason —
        # the gate only promotes a FALSE success, never rewrites a real error.
        overall, err = self._gate(overall_status="error", result_error="build failed")
        assert overall == "error"
        assert err == "build failed"

    def test_lost_reason_matches_classifier_pattern(self):
        # Contract with the CDK error-classifier: the reason must carry the
        # ``deliverable=lost`` token the classifier keys on.
        _, err = self._gate()
        assert err is not None
        assert "agent_status=success" in err
        assert "deliverable=lost" in err

    def test_lost_reason_names_both_lost_work_and_a_run_that_changed_nothing(self):
        # The gate cannot tell the two apart (#751). Slack and the CLI print this reason as it is.
        _, err = self._gate()
        assert err is not None
        assert "the agent made no change" in err
        assert "its changes did not land" in err


class TestChainPriorAgentError:
    def test_none_agent_result_returns_exception_only(self):
        exc = RuntimeError("post-hook crash")
        assert _chain_prior_agent_error(None, exc) == "RuntimeError: post-hook crash"

    def test_agent_with_error_chains_both(self):
        ar = AgentResult(status="error", error="SDK timeout")
        exc = ValueError("PR creation failed")
        result = _chain_prior_agent_error(ar, exc)
        assert result == "SDK timeout; subsequent failure: ValueError: PR creation failed"

    def test_agent_error_status_without_error_message(self):
        ar = AgentResult(status="error")
        exc = OSError("disk full")
        result = _chain_prior_agent_error(ar, exc)
        assert result == "Agent reported status=error; subsequent failure: OSError: disk full"

    def test_agent_success_returns_exception_only(self):
        ar = AgentResult(status="success")
        exc = RuntimeError("unexpected")
        assert _chain_prior_agent_error(ar, exc) == "RuntimeError: unexpected"

    def test_agent_unknown_no_error_returns_exception_only(self):
        ar = AgentResult(status="unknown")
        exc = TypeError("bad arg")
        assert _chain_prior_agent_error(ar, exc) == "TypeError: bad arg"
