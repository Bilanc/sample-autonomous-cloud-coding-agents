"""Route AgentCore invocations to the workflow thread that owns the live SDK client."""

from __future__ import annotations

import asyncio
import threading
import time
from collections import deque
from concurrent.futures import Future
from typing import TYPE_CHECKING

import task_state
from hooks import CLEANUP_MARGIN_120S, _remaining_maxlifetime_s, _screened

if TYPE_CHECKING:
    from models import AgentResult
    from progress_writer import _ProgressWriter

_lock = threading.Lock()
_sessions: dict[str, LiveSession] = {}


def get_live_session(task_id: str) -> LiveSession | None:
    with _lock:
        return _sessions.get(task_id)


class LiveSession:
    """Hold one task's user messages in memory inside the AgentCore sandbox.

    The HTTP thread queues messages. The runner reads them on the pipeline
    thread between turns in the same Claude conversation.
    """

    def __init__(self, task_id: str, session_id: str) -> None:
        self.task_id = task_id
        self.session_id = session_id
        self._seen: set[str] = set()
        self._pending: deque[tuple[str, str, str]] = deque()
        self._ready: Future[None] = Future()
        # Reserve the last two minutes of the sandbox's lifetime for cleanup,
        # just as we do when waiting for human tool approval.
        lifetime = _remaining_maxlifetime_s()
        self._deadline = (
            time.monotonic() + lifetime - CLEANUP_MARGIN_120S if lifetime is not None else None
        )

    def register(self) -> bool:
        with _lock:
            return _sessions.setdefault(self.task_id, self) is self

    def deliver(self, session_id: str, message_id: str, user_id: str, message: str) -> bool:
        with _lock:
            # The runner may have closed this session since the server looked it up.
            if session_id != self.session_id or _sessions.get(self.task_id) is not self:
                return False
            if self._deadline is not None and time.monotonic() >= self._deadline:
                return False
            # If the sandbox receives the same message ID twice, the server confirms
            # receipt to the Task API both times but queues the user message only once.
            if message_id not in self._seen:
                self._seen.add(message_id)
                self._pending.append((message_id, user_id, message))
                if not self._ready.done():
                    self._ready.set_result(None)
            return True

    async def wait_for_next_user_message(
        self, result: AgentResult, *, progress_logger: _ProgressWriter | None
    ) -> str | None:
        # If a user message arrived while Claude was answering, skip the wait.
        with _lock:
            ready = self._ready
        if not ready.done():
            task_state.write_waiting_for_reply(self.task_id, True)
            try:
                if progress_logger:
                    progress_logger.write_agent_milestone(
                        "waiting_for_reply", f"turn={result.turns}"
                    )
                timeout = (
                    None if self._deadline is None else max(0, self._deadline - time.monotonic())
                )
                done, _ = await asyncio.wait([asyncio.wrap_future(ready)], timeout=timeout)
                if not done:
                    self.close()
                    return None
            finally:
                task_state.write_waiting_for_reply(self.task_id, False)

        with _lock:
            if not self._pending or _sessions.get(self.task_id) is not self:
                return None
            message_id, user_id, message = self._pending.popleft()
            # Leave the signal set while more user messages are queued.
            if not self._pending:
                self._ready = Future()
        if progress_logger:
            progress_logger.write_agent_milestone(
                "nudge_acknowledged",
                f"Reply (id={message_id}, user={user_id}): {_screened(message)}",
            )
        return message

    def close(self) -> None:
        with _lock:
            if _sessions.get(self.task_id) is self:
                # Wake a waiting runner so it can exit without another user message.
                del _sessions[self.task_id]
                if not self._ready.done():
                    self._ready.set_result(None)
