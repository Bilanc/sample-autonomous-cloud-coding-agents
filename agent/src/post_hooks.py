"""Post-agent hooks: commit, push, PR creation."""

from __future__ import annotations

import re
import subprocess
from typing import TYPE_CHECKING

from shell import log, run_cmd

if TYPE_CHECKING:
    from models import AgentResult, RepoSetup, TaskConfig


def ensure_committed(repo_dir: str) -> bool:
    """Safety net: commit any uncommitted tracked changes before finalization.

    This catches work the agent wrote but forgot to commit (e.g. due to turn
    limit or timeout). Only stages tracked-but-modified files (git add -u) to
    avoid accidentally committing temp files or build artifacts.

    Returns True if a safety-net commit was created, False if nothing to commit
    or if git operations fail.
    """
    try:
        result = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode != 0:
            stderr = result.stderr.strip()[:200] if result.stderr else ""
            log("WARN", f"git status failed (exit {result.returncode}): {stderr}")
            return False
        if not result.stdout.strip():
            return False

        log("POST", "Uncommitted changes detected — creating safety-net commit")
        # Stage tracked-but-modified files only (not untracked files)
        add_result = subprocess.run(
            ["git", "add", "-u"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if add_result.returncode != 0:
            stderr = add_result.stderr.strip()[:200] if add_result.stderr else ""
            log("WARN", f"git add -u failed (exit {add_result.returncode}): {stderr}")
            return False

        # Check if there's anything staged after add -u
        staged = subprocess.run(
            ["git", "diff", "--cached", "--quiet"],
            cwd=repo_dir,
            capture_output=True,
            timeout=30,
        )
        if staged.returncode == 0:
            # Nothing staged (changes were only untracked files) — skip
            log("POST", "No tracked file changes to commit")
            return False

        commit_result = subprocess.run(
            ["git", "commit", "-m", "chore(agent): save uncommitted work from session end"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        # `git commit` runs the repository's commit hooks (lint, tests), which
        # can outlast its timeout. The pipeline goes on with the commits that
        # exist: what is not committed here is not in the pull request.
        log("WARN", f"Safety-net commit not made ({type(exc).__name__}: {exc})")
        return False
    if commit_result.returncode == 0:
        log("POST", "Safety-net commit created")
        return True
    log("POST", f"Safety-net commit failed: {commit_result.stderr.strip()[:200]}")
    return False


def _current_branch(repo_dir: str) -> str | None:
    """Return the checked-out branch name, or None if detached / git fails."""
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=repo_dir,
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        # nosemgrep: py-silent-success-masking -- git failed: reconcile_agent_branch moves nothing
        return None
    if res.returncode != 0:
        return None
    name = res.stdout.strip()
    # "HEAD" is git's sentinel for a detached HEAD — not a branch name.
    return name or None if name != "HEAD" else None


def _lists_a_commit(repo_dir: str, *revisions: str) -> bool:
    """True when ``git rev-list <revisions>`` lists a commit, or cannot say.

    ``--ignore-missing`` leaves a revision that does not exist (``origin/HEAD``
    in a repository that was not cloned) out of the question. The closing
    ``--`` is for a branch named like a file of the work tree (``docs``), which
    git otherwise refuses as ambiguous."""
    listed = subprocess.run(
        ["git", "rev-list", "--ignore-missing", "-1", *revisions, "--"],
        cwd=repo_dir,
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return listed.returncode != 0 or bool(listed.stdout.strip())


def reconcile_agent_branch(repo_dir: str, branch: str) -> bool:
    """Make delivery tolerant of the agent switching off the platform-provided
    branch.

    The platform checks out ``branch`` (``config.branch_name``, e.g.
    ``bgagent/<task_id>/<slug>``) BEFORE the agent runs, and every delivery git op
    (ensure_committed / ensure_pr's commit-diff / ensure_pushed) is keyed to it.
    But the agent doesn't always stay there: it sometimes ran
    ``git checkout -b <its-own-short-branch>``, committed + opened its own PR
    there, and left the platform branch empty. ensure_pr then saw no commits on
    ``branch`` → skipped → the task looked delivered-nothing, and for a stacked
    child the successor had no branch to stack on. It is NON-deterministic (the
    same task succeeds on a retry when the agent happens to stay put), so a
    prompt tweak alone can't be relied on.

    This reconciles deterministically: if HEAD is on a DIFFERENT branch than the
    platform ``branch`` and that HEAD carries commits, fast-forward the platform
    branch to the agent's HEAD (``git branch -f`` + checkout) so all downstream
    delivery runs against the branch the platform tracks. The agent's commits are
    preserved verbatim — we only re-point the platform branch label at them.

    The label stays where it is when moving it would drop commits for nothing:
    the platform branch has commits that HEAD lacks, and HEAD has no commit of
    its own (one that is neither on the platform branch nor on origin's default
    branch). That is an agent which committed on the platform branch and then
    switched away (``git checkout main``): the platform branch is checked out
    again, with its commits. When git refuses that checkout (uncommitted edits
    it would overwrite), HEAD is adopted after all, as for any other HEAD.

    Returns True if it moved the platform branch, False otherwise (already on it,
    detached HEAD with no branch to adopt, a move that would only drop commits,
    or a git failure — all handled by the existing ensure_committed/ensure_pr/
    delivery-gate chain). Best-effort: never raises, so a reconcile failure
    degrades to the pre-existing behavior."""
    head_branch = _current_branch(repo_dir)
    if head_branch is None or head_branch == branch:
        # On the platform branch already (the common, healthy case) or detached
        # with nothing to adopt — nothing to reconcile.
        return False
    try:
        # Re-pointing the platform branch drops the commits on it that HEAD does
        # not contain. HEAD is adopted all the same when it has a commit of its
        # own, one that is neither on the platform branch nor on origin's default
        # branch: an agent that rewrites its commits on its own branch (amend,
        # rebase) leaves the two diverged, and HEAD is its latest state. A HEAD
        # without one is not adopted: the agent committed on the platform branch
        # and then switched away, say to the default branch to compare, and the
        # move would drop its commits and gain nothing.
        drops_commits = _lists_a_commit(repo_dir, branch, "--not", "HEAD")
        own_commit = _lists_a_commit(repo_dir, "HEAD", "--not", branch, "origin/HEAD")
        if drops_commits and not own_commit:
            log(
                "POST",
                f"Agent left the platform branch: HEAD is on '{head_branch}', which has "
                f"no commit of its own. Going back to '{branch}' as it is.",
            )
            back = run_cmd(
                ["git", "checkout", branch],
                label="reconcile-branch-checkout",
                cwd=repo_dir,
                check=False,
            )
            if back.returncode == 0:
                return False
            # git does not go back over uncommitted edits that the switch would
            # overwrite. HEAD is adopted then, as before: left on the other
            # branch, its edits would be committed and built there, and this
            # branch pushed and described under their name.
            log("WARN", f"reconcile: cannot go back to '{branch}' — adopting HEAD instead")
        log(
            "POST",
            f"Agent left the platform branch: HEAD is on '{head_branch}', expected "
            f"'{branch}'. Reconciling the platform branch to the agent's commits so "
            "the work is delivered on the tracked branch.",
        )
        # Re-point the platform branch at the agent's HEAD (forced: see above),
        # then check it out so ensure_committed / ensure_pr / ensure_pushed all
        # operate on the tracked branch.
        force_res = run_cmd(
            ["git", "branch", "-f", branch, "HEAD"],
            label="reconcile-branch-force",
            cwd=repo_dir,
            check=False,
        )
        if force_res.returncode != 0:
            stderr = (force_res.stderr or "").strip()[:200]
            log("WARN", f"reconcile: git branch -f failed (exit {force_res.returncode}): {stderr}")
            return False
        checkout_res = run_cmd(
            ["git", "checkout", branch],
            label="reconcile-branch-checkout",
            cwd=repo_dir,
            check=False,
        )
        if checkout_res.returncode != 0:
            stderr = (checkout_res.stderr or "").strip()[:200]
            log(
                "WARN",
                f"reconcile: checkout '{branch}' failed (exit {checkout_res.returncode}): {stderr}",
            )
            return False
    except (OSError, subprocess.SubprocessError) as e:
        log("WARN", f"reconcile: git op raised {type(e).__name__}: {e}")
        return False
    log("POST", f"Reconciled: platform branch '{branch}' now points at the agent's work")
    return True


def ensure_pushed(repo_dir: str, branch: str) -> bool:
    """Push the branch if there are unpushed commits."""
    result = subprocess.run(
        ["git", "log", f"origin/{branch}..HEAD", "--oneline"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        timeout=60,
    )
    # If the remote branch doesn't exist or there are unpushed commits
    if result.returncode != 0 or result.stdout.strip():
        log("POST", "Pushing unpushed commits...")
        try:
            push_result = run_cmd(
                ["git", "push", "-u", "origin", branch],
                label="push",
                cwd=repo_dir,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            # `git push` runs the repository's pre-push hooks (its test suites),
            # which can outlast the timeout, and run_cmd raises on a timeout
            # whatever ``check`` says. Not pushed, like a push that was refused.
            log("WARN", f"Push not completed ({exc})")
            return False
        return push_result.returncode == 0
    return True


_UNPUSHED_COMMITS_NOTE = (
    "⚠️ **bgagent could not push its follow-up commits to this branch.** "
    "The `git push` after the agent's run failed, so the latest "
    "agent changes are committed locally but are NOT reflected in this PR. "
    "A maintainer may need to re-run the task or push manually."
)


def _note_unpushed_commits(repo_dir: str, branch: str, config: TaskConfig) -> None:
    """Post a PR comment warning that follow-up commits failed to push.

    Best-effort surface for a failed push to a PR that already exists (the
    ``push_resolve`` strategy, or a PR the agent opened itself): the PR URL
    is still returned (the PR exists) but it no longer reflects the agent's
    latest work, so the reviewer must be told. Failure to post the comment is
    logged but not fatal — the WARN log line emitted by the caller is the
    fallback signal.

    ``check=False`` means ``run_cmd`` does NOT raise on a non-zero ``gh``
    exit, so the returncode is inspected explicitly — otherwise a failed
    ``gh pr comment`` (missing scope, rate limit, not-a-PR) is a silent
    no-op and the reviewer never learns the PR is stale. The ``except``
    below only covers OS-level failures (gh missing, timeout).
    """
    try:
        result = run_cmd(
            [
                "gh",
                "pr",
                "comment",
                branch,
                "--repo",
                config.repo_url,
                "--body",
                _UNPUSHED_COMMITS_NOTE,
            ],
            label="note-unpushed-commits",
            cwd=repo_dir,
            check=False,
        )
        if result.returncode != 0:
            stderr_msg = result.stderr.strip()[:200] if result.stderr else "(no stderr)"
            log(
                "WARN",
                "Failed to post un-pushed-commits note "
                f"(gh exit {result.returncode}): {stderr_msg} — the PR does not "
                "reflect the agent's latest commits and the reviewer has NOT "
                "been notified.",
            )
    except Exception as e:
        log("WARN", f"Failed to post un-pushed-commits note: {type(e).__name__}: {e}")


def _gh_pr_field(repo_dir: str, branch: str, repo_url: str, field: str) -> str | None:
    """Read one field of the pull request of ``branch`` with ``gh pr view``.

    None when the branch has no pull request, the field is empty, or gh exits
    non-zero, times out or cannot be started. No caller can do more with a pull
    request it cannot read than with one that is not there, so a slow GitHub
    does not fail a task whose work is already delivered.
    """
    value = None
    try:
        result = subprocess.run(
            ["gh", "pr", "view", branch, "--repo", repo_url, "--json", field, "-q", f".{field}"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode == 0:
            value = result.stdout.strip() or None
        else:
            # Most often "no pull requests found"; whether that is a problem is
            # for the caller to say.
            stderr_msg = result.stderr.strip()[:200] if result.stderr else "(no stderr)"
            log("POST", f"gh pr view '{branch}' (rc={result.returncode}): {stderr_msg}")
    except (OSError, subprocess.SubprocessError) as exc:
        log("WARN", f"gh pr view '{branch}' did not complete ({type(exc).__name__}: {exc})")
    return value


def _reconcile_pr_base(repo_dir: str, branch: str, config: TaskConfig, expected_base: str) -> None:
    """Deterministically retarget an existing PR onto ``expected_base``.

    The PR is created by the AGENT so the base it chooses is a model judgment call, not the
    orchestrator's. Observed on a stacked-chain stress test: a stacked child
    that branched off its predecessor's branch STILL opened its PR against
    ``main`` — the agent reasoned "this was based off the predecessor branch,
    let me open the PR against main" — and even a root whose
    ``detect_default_branch`` correctly returned a non-``main`` default was
    pointed at ``main``. Wrong base ⇒ the PR shows the whole default-branch
    divergence (100s of files) instead of the child's real delta, and a stacked
    child's PR merges onto the wrong branch.

    ``expected_base`` is ``setup.default_branch`` — which is the orchestrator's
    ``base_branch`` for a stacked child (the predecessor's branch, or ``main``
    for a diamond) and ``detect_default_branch`` for a root. This post-hook
    reads the PR's current base and, if it disagrees, retargets it via
    ``gh pr edit --base`` — removing the agent's discretion without forbidding
    it from opening the PR (which keeps the agent-authored title/body).

    Best-effort: any failure is logged, never fatal — a mis-based PR is a
    presentation/merge-target defect, not a reason to fail the whole task.
    """
    current_base = _gh_pr_field(repo_dir, branch, config.repo_url, "baseRefName")
    if current_base is None or current_base == expected_base:
        # No PR / unreadable base (creation path handles the no-PR case; a
        # transient read error just leaves the base as-is), or nothing to change.
        return
    log(
        "POST",
        f"Retargeting PR base '{current_base}' → '{expected_base}' "
        f"(deterministic; agent chose the wrong base)",
    )
    result = run_cmd(
        ["gh", "pr", "edit", branch, "--repo", config.repo_url, "--base", expected_base],
        label="reconcile-pr-base",
        cwd=repo_dir,
        check=False,
    )
    if result.returncode != 0:
        stderr_msg = result.stderr.strip()[:200] if result.stderr else "(no stderr)"
        log(
            "WARN",
            f"Failed to retarget PR base to '{expected_base}' (gh exit {result.returncode}): "
            f"{stderr_msg} — PR remains based on '{current_base}'",
        )


def ensure_pr(
    config: TaskConfig,
    setup: RepoSetup,
    *,
    agent_result: AgentResult | None = None,
    strategy: str = "create",
) -> str | None:
    """Realize the PR per the workflow's ``ensure_pr`` strategy.

    Strategy (provider-neutral, from the workflow step — replaces the former
    ``task_type`` self-inspection):

    - ``create``: create a new PR if one doesn't exist; if the agent has opened
      it already, push the commits made since (the new_task path).
    - ``push_resolve``: push follow-up commits, then resolve the existing PR URL
      (the pr_iteration path).
    - ``resolve``: resolve the existing PR URL without pushing (read-only;
      the pr_review path).

    Returns the PR URL, or None if there are no commits beyond the default
    branch or PR creation failed.
    """
    repo_dir = setup.repo_dir
    branch = setup.branch
    default_branch = setup.default_branch

    # push_resolve / resolve: skip PR creation — just resolve the existing URL.
    if strategy in ("push_resolve", "resolve"):
        push_failed = False
        if strategy == "push_resolve":
            if not ensure_pushed(repo_dir, branch):
                # Surface the failure rather than silently returning the stale
                # PR URL as success: the local follow-up commits never reached
                # the remote, so the PR the caller resolves below does NOT
                # reflect the agent's latest work. We note this on the PR
                # itself (below) so the reviewer is not misled.
                push_failed = True
                log("WARN", "Failed to push commits before resolving PR URL")
        else:
            log("POST", "resolve strategy — skipping push (read-only)")
        log("POST", f"ensure_pr strategy={strategy} — returning existing PR URL")
        pr_url = _gh_pr_field(repo_dir, branch, config.repo_url, "url")
        if pr_url:
            log("POST", f"Existing PR: {pr_url}")
            if push_failed:
                _note_unpushed_commits(repo_dir, branch, config)
            return pr_url
        log("WARN", "Could not resolve existing PR URL")
        return None

    # Check if the agent already created a PR for this branch
    log("POST", "Checking for existing PR...")
    pr_url = _gh_pr_field(repo_dir, branch, config.repo_url, "url")
    if pr_url:
        log("POST", f"PR already exists: {pr_url}")
        # The agent may have gone on working after it opened this PR: the commits
        # it made after its last push, and the safety-net commit, are local only.
        if not ensure_pushed(repo_dir, branch):
            log("WARN", "Failed to push the commits made after the PR was opened")
            # The reviewer is told only when a commit is missing: a branch that
            # holds nothing origin lacks (the session ended on another branch of
            # origin, and the branch was re-pointed at it) is refused as well.
            if _lists_a_commit(repo_dir, branch, "--not", "--remotes=origin"):
                _note_unpushed_commits(repo_dir, branch, config)
        # The agent opened this PR and picked its own --base; correct it to the
        # orchestrator-supplied / detected base if it disagrees (stacked-child
        # + root wrong-base fix).
        _reconcile_pr_base(repo_dir, branch, config, default_branch)
        return pr_url

    # Check if there are any commits on this branch beyond the default branch
    diff_result = subprocess.run(
        ["git", "log", f"origin/{default_branch}..HEAD", "--oneline"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if diff_result.returncode != 0 or not diff_result.stdout.strip():
        log("POST", "No commits to create PR from — skipping PR creation")
        return None

    # Ensure all commits are pushed
    ensure_pushed(repo_dir, branch)

    # Collect commit messages for the PR body
    log_result = subprocess.run(
        ["git", "log", f"origin/{default_branch}..HEAD", "--pretty=format:%s%n%b---"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        timeout=60,
    )
    commits = log_result.stdout.strip() if log_result.returncode == 0 else ""

    # Derive PR title from first commit message
    first_commit = subprocess.run(
        ["git", "log", f"origin/{default_branch}..HEAD", "--pretty=format:%s", "--reverse"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        timeout=60,
    )
    pr_title = (
        first_commit.stdout.strip().split("\n")[0]
        if first_commit.stdout.strip()
        else f"chore: bgagent/{config.task_id}"
    )

    # Build PR body
    task_source = ""
    if config.issue_number:
        task_source = f"Resolves #{config.issue_number}\n\n"
    elif config.task_description:
        task_source = f"**Task:** {config.task_description}\n\n"

    cost_line = ""
    if agent_result and agent_result.cost_usd is not None:
        cost_line = f"\n- Agent cost: **${agent_result.cost_usd:.4f}**\n"

    pr_body = f"## Summary\n\n{task_source}### Commits\n\n```\n{commits}\n```\n{cost_line}"

    log("POST", f"Creating PR: {pr_title}")
    pr_result = run_cmd(
        [
            "gh",
            "pr",
            "create",
            "--repo",
            config.repo_url,
            "--head",
            branch,
            "--base",
            default_branch,
            "--title",
            pr_title,
            "--body",
            pr_body,
        ],
        label="create-pr",
        cwd=repo_dir,
        check=False,
    )
    if pr_result.returncode == 0:
        pr_url = pr_result.stdout.strip()
        log("POST", f"PR created: {pr_url}")
        return pr_url
    log("POST", "Failed to create PR")
    return None


def _extract_agent_notes(repo_dir: str, branch: str, config: TaskConfig) -> str | None:
    """Extract the "## Agent notes" section from the PR body.

    Checks the existing PR body via `gh pr view`. Returns the text content
    of the "## Agent notes" section, or None if not found.
    """
    body = _gh_pr_field(repo_dir, branch, config.repo_url, "body")
    if not body:
        return None
    # Find "## Agent notes" section
    match = re.search(
        r"##\s*Agent\s*notes\s*\n(.*?)(?=\n##\s|\Z)",
        body,
        re.DOTALL | re.IGNORECASE,
    )
    if match:
        notes = match.group(1).strip()
        return notes or None
    return None
