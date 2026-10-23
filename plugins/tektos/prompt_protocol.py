"""Anti-read-loop prompt protocol (Tektos policy).

Ported from the openhands-benchmarks commit0 harness, where the exact
payload was A/B-validated on Qwen3.8-27B: cookiecutter went 50 → 135/371
passed (+85) on the full hook stack, with no regression on cachetools
(215/215 held). The payload is a ``UserPromptSubmit``-style injection:
appended to the task prompt at t=0 (first turn of a session), never
re-injected.

Why it works: dense 27B-class models enter a read-only survey loop
(cat/grep the codebase 20+ times, write nothing, die at the iteration
cap). The protocol front-loads a *bounded* survey, caps total files read
before the first write, and forces an edit-then-test cadence.

Layering (governed rule): this is Tektos *policy* — it lives in the
plugin. The substrate (``plugins/tektos/runtime/turn_loop.py``) accepts
any object with ``context_for(session_id, prompt) -> str | None`` via
the ``prompt_policy`` DI parameter and does not import this module.
Default is ``None`` = off, so the turn loop is unchanged when no policy
is injected.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

#: The proven payload, verbatim from benchmarks/commit0/prompt_protocol.json.
#: Do not paraphrase — the A/B evidence is for these exact words.
DEFAULT_PROTOCOL = (
    "<implementation_protocol>\n"
    "Before writing ANY code, do a bounded survey: list the stubs (grep for "
    "'def ' followed by 'pass' / NotImplementedError), then read at most one "
    "file per stub it depends on. Then commit: write the FIRST implementation "
    "before reading more than 10 files total. Rules for the rest of this "
    "task: (1) never re-read a file you already read; (2) batch multiple "
    "files per command; (3) after every implementation edit, run the relevant "
    "test file and fix failures immediately - do not batch test runs at the "
    "end; (4) if a test fails twice in a row, stop re-reading the tests and "
    "re-read the implementation you wrote instead; (5) track remaining stubs "
    "with TaskTracker. The survey phase must end within your first 10 tool "
    "calls - implementation is the goal, not exploration.\n"
    "</implementation_protocol>"
)

#: Conservative coding-task heuristics. The protocol is only useful (and
#: only validated) for implementation work; injecting it into a
#: conversation or research prompt would be noise.
_CODING_HINTS = (
    "implement",
    "implementation",
    "fix the",
    "fix a",
    "bug",
    "stubs",
    "refactor",
    "write a",
    "write an",
    "code",
    "script",
    "function",
    "class",
    "module",
    "test suite",
    "tests",
    "feature",
    "endpoint",
    "build the",
    "add a",
    "add an",
)

#: Upper bound on memoized session ids (memory hygiene; sessions are
#: long-lived and the memo is per-process).
_MAX_MEMO = 4096


@dataclass
class PromptPolicy:
    """Injects the anti-read-loop protocol at t=0 of coding sessions.

    ``enabled`` is OR'd with the ``TEKTOS_PROMPT_PROTOCOL=0/1`` env var
    (default on). ``min_prompt_len`` guards against tiny prompts where
    the ~450-char protocol would dwarf the task.
    """

    enabled: bool = True
    payload: str = DEFAULT_PROTOCOL
    min_prompt_len: int = 40
    _memo: set[str] = field(default_factory=set, repr=False)

    def __post_init__(self) -> None:
        env = os.environ.get("TEKTOS_PROMPT_PROTOCOL")
        if env is not None:
            self.enabled = env not in ("0", "false", "off")

    def is_coding_task(self, prompt: str) -> bool:
        if not prompt:
            return False
        low = prompt.lower()
        return any(hint in low for hint in _CODING_HINTS)

    def context_for(self, session_id: str | None, prompt: str) -> str | None:
        """Return the protocol text exactly once per session (t=0)."""
        if not self.enabled:
            return None
        if len(prompt) < self.min_prompt_len:
            return None
        if not self.is_coding_task(prompt):
            return None
        if session_id is None:
            # No session identity: allow one-shot injection (fresh call).
            return self.payload
        if session_id in self._memo:
            return None
        if len(self._memo) >= _MAX_MEMO:
            self._memo.clear()  # bounded: drop all rather than grow
        self._memo.add(session_id)
        return self.payload
