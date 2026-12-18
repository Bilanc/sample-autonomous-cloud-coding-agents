"""Exercise the installed task attribution hook in a real Git repository."""

import os
import subprocess

import pytest

from repo import _install_commit_hook

_CO_AUTHOR = "Co-Authored-By: Claude Sonnet 4.6 <noreply@anthropic.com>"
_TASK_ID = "Task-Id: 01KRPZ3PF8ZBRZ2600GRJS2VF7"


def _git(repo, *args, **env) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        env={**os.environ, **env},
        check=True,
        capture_output=True,
        text=True,
    ).stdout


@pytest.fixture
def repo(tmp_path):
    """An empty repository with the hook installed the way the agent installs it."""
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "--local", "user.email", "abca-test@example.invalid")
    _git(tmp_path, "config", "--local", "user.name", "ABCA Test")
    _install_commit_hook(str(tmp_path))
    return tmp_path


def _commit(repo, *args, task_id="01KRPZ3PF8ZBRZ2600GRJS2VF7") -> None:
    """Run Git with the prompt and workflow details available to the agent."""
    _git(
        repo,
        "commit",
        "-q",
        "--allow-empty",
        *args,
        TASK_ID=task_id,
        PROMPT_VERSION="1c9c10e027a2",
        WORKFLOW_ID="coding/new-task-v1",
        WORKFLOW_STEP="implement",
    )


def _message(repo) -> str:
    return _git(repo, "log", "-1", "--format=%B").strip()


def _trailers(repo) -> list[str]:
    """The trailers git itself finds on the last commit."""
    return _git(repo, "log", "-1", "--format=%(trailers)").strip().splitlines()


def test_trailers_the_message_ends_with_stay_trailers(repo):
    # Given a commit message that already credits a co-author
    message = f"fix: handle empty input\n\nReject it early.\n\n{_CO_AUTHOR}"

    # When Git runs the attribution hook
    _commit(repo, "-m", message)

    # Then Git recognises both the co-author and the task ID as trailers
    assert _trailers(repo) == [_CO_AUTHOR, _TASK_ID]


def test_workflow_commit_adds_only_the_task_id(repo):
    # Given a conventional commit subject that resembles a trailer
    subject = "fix: handle empty input"

    # When the agent commits during a workflow step
    _commit(repo, "-m", subject)

    # Then only the task ID is appended below the subject
    assert _message(repo) == f"{subject}\n\n{_TASK_ID}"


def test_amending_a_commit_adds_no_trailer_twice(repo):
    # Given a commit from an earlier task with a workflow trailer
    _commit(repo, "-m", "fix: handle empty input\n\nWorkflow-Step: review")

    # When a different task amends the commit
    _commit(repo, "--amend", "--no-edit", task_id="another-task")

    # Then Git preserves the original trailers without adding another task ID
    assert _trailers(repo) == ["Workflow-Step: review", _TASK_ID]


def test_rule_in_the_body_is_not_taken_for_the_end_of_the_message(repo):
    # Given a horizontal rule in the middle of a commit message
    message = "docs: describe the flow\n\nBefore the rule.\n\n---\n\nAfter the rule."

    # When the agent commits the message
    _commit(repo, "-m", message)

    # Then the task ID follows the entire body
    assert _message(repo) == f"{message}\n\n{_TASK_ID}"


def test_missing_task_id_leaves_the_message_unchanged(repo):
    # Given a commit without a task ID
    subject = "Update the README"

    # When the hook runs with only prompt and workflow details available
    _commit(repo, "-m", subject, task_id="")

    # Then the hook adds no trailers
    assert _message(repo) == subject
