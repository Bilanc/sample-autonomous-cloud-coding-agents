"""Track repeated tool failures for the diagnostic shown at the turn limit."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

WINDOW = 6
WINDOW_FAIL_THRESHOLD = 5

_CMD_PREVIEW_LEN = 80

# A successful Bash pipeline can hide an earlier command's failure.
_FAILURE_MARKERS = (
    "command not found",
    "no such file or directory",
    "exit code 1",
    "exit code 2",
    "exit code 127",
    "exit 134",  # SIGABRT (OOM/abort) — the ABCA-483 signal
    "exit 137",  # SIGKILL (OOM-killer)
    "fatal:",
    "javascript heap out of memory",
    "out of memory",
    "allocation failure",
    "traceback (most recent call last)",
    "error: failed to push",
)

# A reported exit code embedded in the response, e.g. "FAILED (exit 134)" or
# "Exit code 1". A non-zero match is a failure signal.
_EXIT_CODE_RE = re.compile(r"\bexit(?:\s+code)?\s+(\d+)\b", re.IGNORECASE)


def _command_preview(tool_input: object) -> str:
    """Short preview of the command for the turn-limit summary."""
    cmd = ""
    if isinstance(tool_input, dict):
        cmd = str(tool_input.get("command") or tool_input.get("file_path") or "")
    elif isinstance(tool_input, str):
        cmd = tool_input
    cmd = re.sub(r"\s+", " ", cmd).strip()
    if not cmd:
        return "the same operation"
    return cmd if len(cmd) <= _CMD_PREVIEW_LEN else cmd[: _CMD_PREVIEW_LEN - 1] + "…"


def _looks_failed(tool_response: str) -> bool:
    """Heuristic: did this tool call fail? Conservative (unknown → not failed)."""
    s = (tool_response or "").lower()
    if any(marker in s for marker in _FAILURE_MARKERS):
        return True
    m = _EXIT_CODE_RE.search(s)
    if m:
        try:
            return int(m.group(1)) != 0
        except ValueError:
            return False
    return False


def _failure_fingerprint(tool_response: str) -> str:
    """Keep digits and paths so failures of different tests stay distinct."""
    return re.sub(r"\s+", " ", (tool_response or "").strip())[:300]


@dataclass
class StuckGuard:
    """Keep the last few tool outcomes for one task."""

    # Each outcome holds the failure flag, command preview and output fingerprint.
    _window: list[tuple[bool, str, str]] = field(default_factory=list)

    def record_tool_result(
        self, tool_input: object, tool_response: str, failed: bool | None = None
    ) -> None:
        """Record a screened result, inferring failure only when the outcome is unknown."""
        if failed is None:
            failed = _looks_failed(tool_response)
        self._window.append(
            (
                failed,
                _command_preview(tool_input),
                _failure_fingerprint(tool_response) if failed else "",
            )
        )
        if len(self._window) > WINDOW:
            self._window.pop(0)

    def _dominant_window_failure(self) -> tuple[str, str] | None:
        """Return the recurring error and the most recent command that produced it."""
        if len(self._window) < WINDOW:
            return None
        counts: dict[str, tuple[int, str]] = {}
        for failed, prev, fp in self._window:
            if not failed:
                continue
            n, _ = counts.get(fp, (0, prev))
            counts[fp] = (n + 1, prev)  # keep the latest preview for this fp
        if not counts:
            return None
        top_fp, (top_n, top_prev) = max(counts.items(), key=lambda kv: kv[1][0])
        if top_n >= WINDOW_FAIL_THRESHOLD:
            return (top_fp, top_prev)
        return None

    def recent_failure_summary(self) -> str | None:
        """Describe what repeated without attributing the turn-limit error to it."""
        dominant = self._dominant_window_failure()
        if dominant is None:
            return None
        _, prev = dominant
        # Recover a short slice of the actual (un-normalized) output for the last
        # failure matching the dominant command, for the human-readable detail.
        detail = ""
        for failed, p, fp in reversed(self._window):
            if failed and p == prev:
                detail = re.sub(r"\s+", " ", fp).strip()[:120]
                break
        base = f"last tool calls repeated: `{prev}`"
        return f"{base} — {detail}" if detail else base
