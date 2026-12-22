"""Only a required lint check can gate the coding workflow after the agent runs."""

import pytest

from pipeline import _lint_gate_passes
from workflow import Step, load_workflow


@pytest.mark.parametrize(
    ("gate", "on_failure", "read_only", "passed", "before", "expected"),
    [
        ("strict", "fail", False, True, True, True),
        ("strict", "fail", False, False, False, False),
        ("strict", "fail", True, False, True, True),
        ("strict", "continue", False, False, True, True),
        ("strict", "skip_remaining", False, False, True, True),
        ("informational", "fail", False, False, True, True),
        ("regression_only", "fail", False, False, True, False),
        ("regression_only", "fail", False, False, False, True),
    ],
)
def test_declared_lint_gate(gate, on_failure, read_only, passed, before, expected):
    # Given a workflow with an explicit lint step
    workflow = load_workflow("coding/new-task-v1").model_copy(
        update={"steps": [Step(kind="verify_lint", gate=gate, on_failure=on_failure)]}
    )

    # When the pipeline evaluates the lint outcome
    allowed = _lint_gate_passes(
        workflow, read_only=read_only, lint_passed=passed, lint_before=before
    )

    # Then the workflow's lint policy determines whether the task can succeed
    assert allowed is expected


@pytest.mark.parametrize("workflow", [None, load_workflow("coding/new-task-v1")])
def test_undeclared_lint_never_gates(workflow):
    # Given no explicit lint step
    # When a previously passing lint check fails
    allowed = _lint_gate_passes(workflow, read_only=False, lint_passed=False, lint_before=True)

    # Then the failure is informational
    assert allowed
