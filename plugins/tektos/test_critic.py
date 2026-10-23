"""Keep-best test-target critic (Tektos policy).

Ported from the openhands-benchmarks commit0 harness, where the exact
mechanics were A/B-validated on Qwen3.8-27B: parsel went 0/0 -> 39/207
(18.8%) purely from keep-best + the test-targeted refine loop.

Why the harness needed it: a 27B-class model frequently "finishes" a task
with a partial implementation and is then never retried because the
default critic judged success from what the agent *claimed* (finish +
non-empty patch) rather than from the *actual* test result. This policy
judges from the real pytest outcome recorded in the sandbox:

  success  <=>  passed / (passed + failed) >= FULL_PASS_RATIO
  no tests (uncollectable base, no pytest signal)  =>  no judgment

It also powers the refine loop: when a turn's recorded pytest result left
tests failing, the next turn of the same session gets a test-targeted
``<refinement>`` block listing exactly the failing nodeids ("do NOT
re-survey; fix these first"), or a ``<collection-repair>`` block when the
suite stopped collecting at all (pytest exit 4 — a broken import).
``rank()`` gives keep-best semantics: the best pass ratio seen for a
session is the one to keep, not the most recent attempt.

Layering (governed rule, ADR-007/ADR-147 pattern): this is Tektos
*policy* — it lives in the plugin. The substrate
(``plugins/tektos/runtime/turn_loop.py``) accepts any object matching
``context_for(session_id, prompt) -> str | None`` +
``record_results(session_id, results) -> None`` via the ``test_critic``
DI parameter and does not import this module. Default is ``None`` = off.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

#: Treat "all but floating-point dust" as a full pass (guards against
#: xfailed/xpassed bookkeeping drift).
FULL_PASS_RATIO = 0.999

#: Upper bound on failing nodeids listed in the refine block (the rest is
#: counted, not enumerated — a 60-item list would dwarf a 27B context).
MAX_LISTED_FAILURES = 60

#: Per-session state memo bound (memory hygiene; sessions are long-lived
#: and the memo is per-process).
_MAX_MEMO = 4096

# Robust summary parsing (pytest line formats vary by version):
_PASSED_RE = re.compile(r"(\d+) passed")
_FAILED_RE = re.compile(r"(\d+) failed")
_ERROR_RE = re.compile(r"(\d+) error")
_NO_TESTS_RE = re.compile(r"no tests ran|collected 0 items")
# "FAILED tests/test_x.py::test_y"
_FAILED_NODEID_RE = re.compile(r"^\s*FAILED\s+(\S+)", re.MULTILINE)


@dataclass
class KeepBestCritic:
    """Keeps the best attempt per session and drives the refine loop.

    ``enabled`` is OR'd with the ``TEKTOS_TEST_CRITIC=0/1`` env var
    (default on). State is per-session and in-memory (per-process); a
    crash loses it, which is acceptable — the harness's disk fallback is
    a benchmark-specific concern, not a runtime one.
    """

    enabled: bool = True
    max_listed_failures: int = MAX_LISTED_FAILURES
    # session_id -> (failed_nodeids, collection_error)
    _failures: dict[str, tuple[list[str], bool]] = field(
        default_factory=dict, repr=False
    )
    # session_id -> best pass ratio seen so far (keep-best).
    _best_ratio: dict[str, float] = field(default_factory=dict, repr=False)
    # (session_id, state_key) already refined this session — the refine
    # block fires once per failure state, not every turn.
    _refined: set[tuple[str, str]] = field(default_factory=set, repr=False)

    def __post_init__(self) -> None:
        env = os.environ.get("TEKTOS_TEST_CRITIC")
        if env is not None:
            self.enabled = env not in ("0", "false", "off")

    # ── judgment ────────────────────────────────────────────────────────

    @staticmethod
    def parse_pytest_result(spec: object, result: object) -> dict | None:
        """Extract a test signal from a sandbox spec + result pair.

        Returns ``{"num_passed", "num_failed", "num_tests", "collection_error",
        "failing_tests"}`` when the run was a pytest invocation with a
        summary line; ``None`` otherwise (not pytest, or no test signal —
        e.g. "no tests ran" on an uncollectable base).
        """
        exit_code = getattr(result, "exit_code", None)
        stdout = getattr(result, "stdout", "") or ""
        # Command identity lives on the *request* side of the sandbox pair:
        # a ToolCallSpec carries it under ``sandbox_request`` (argv is a
        # tuple there); a raw SandboxRequest / bare namespace carries it
        # directly. SandboxResult has no argv, so we never read it from the
        # result.
        req = getattr(spec, "sandbox_request", None) or spec
        command = getattr(req, "command", "") or ""
        argv = getattr(req, "argv", "") or ()
        if not isinstance(argv, (list, tuple)):
            argv = (argv,)
        name = getattr(spec, "name", "") or ""
        text = f"{name} {command} {' '.join(map(str, argv))} {stdout}"
        if "pytest" not in text and "py.test" not in text:
            return None
        if exit_code == 4:
            # Collection error: the suite could not even load (broken
            # import/module reference). Detect explicitly — the summary
            # line for a collection failure varies by pytest version and
            # may not say "no tests ran".
            return {
                "num_passed": 0,
                "num_failed": 0,
                "num_tests": 0,
                "collection_error": True,
                "failing_tests": [],
            }
        if _NO_TESTS_RE.search(stdout):
            # exit 4 (collection error) and exit 5 (no tests found) both
            # surface "no tests ran"; keep-best can't target nodeids from
            # either, so both degrade to the no-signal path (collection
            # error flag set only when the runner says so explicitly).
            return {
                "num_passed": 0,
                "num_failed": 0,
                "num_tests": 0,
                "collection_error": exit_code == 4,
                "failing_tests": [],
            }
        passed_m = _PASSED_RE.search(stdout)
        failed_m = _FAILED_RE.search(stdout)
        error_m = _ERROR_RE.search(stdout)
        passed = int(passed_m.group(1)) if passed_m else 0
        failed = (int(failed_m.group(1)) if failed_m else 0) + (
            int(error_m.group(1)) if error_m else 0
        )
        if passed == 0 and failed == 0:
            return None
        return {
            "num_passed": passed,
            "num_failed": failed,
            "num_tests": passed + failed,
            "collection_error": False,
            "failing_tests": _FAILED_NODEID_RE.findall(stdout)[
                :MAX_LISTED_FAILURES
            ],
        }

    # ── refine loop (called before LLM, like the prompt policy) ─────────

    def context_for(self, session_id: str | None, prompt: str) -> str | None:  # noqa: ARG002
        """Return the refine block for a session with recorded failures.

        Fires once per failure state per session (memoized); returns
        ``None`` for the first turn, sessions with no recorded failures,
        or fully-passing sessions.
        """
        if not self.enabled or session_id is None:
            return None
        state = self._failures.get(session_id)
        if state is None:
            return None
        failing, collection_error = state
        key = ("collect" if collection_error else "|".join(failing[:10]))
        mark = (session_id, key)
        if mark in self._refined:
            return None
        if len(self._refined) >= _MAX_MEMO:
            self._refined.clear()
        self._refined.add(mark)
        if collection_error:
            return self._collection_repair_block()
        if not failing:
            return None
        return self._refine_block(failing)

    def _refine_block(self, failing: list[str]) -> str:
        shown = failing[: self.max_listed_failures]
        more = len(failing) - len(shown)
        lines = [
            "<refinement (previous attempt did not finish the job)>",
            f"The previous attempt left {len(failing)} test(s) failing.",
            "Do NOT re-survey the repo. Fix exactly these tests first",
            "(run them, fix, re-run), then re-run the full suite:",
        ]
        lines.extend(f"  {t}" for t in shown)
        if more > 0:
            lines.append(f"  ... +{more} more (see the last test run output)")
        lines.append("</refinement>")
        return "\n".join(lines)

    @staticmethod
    def _collection_repair_block() -> str:
        return (
            "<collection-repair (previous attempt broke the test suite)>\n"
            "The previous attempt ended with the test suite UNCOLLECTABLE\n"
            "(pytest exit 4) — the implementation left an import or module\n"
            "reference broken, so no tests could even load. Treat this as a\n"
            "fresh attempt with one hard constraint:\n"
            "  1. Keep the package importable at ALL times. After every edit\n"
            "     batch, verify the import still resolves before moving on.\n"
            "  2. If you rename, delete, or shadow a module/symbol the tests\n"
            "     import, update every reference in the same step.\n"
            "  3. Run `pytest --collect-only -q` early and often — a\n"
            "     collection error means ZERO points even if the\n"
            "     implementation is 90% correct. A partial that COLLECTS and\n"
            "     passes some tests is always worth more than a complete one\n"
            "     that doesn't import.\n"
            "Do NOT re-survey the repo. Optimize for: collectable first,\n"
            "tests passing second.\n"
            "</collection-repair>"
        )

    # ── recording (called after the turn's tool outcomes) ────────────────

    def record_results(self, session_id: str | None, results: list) -> None:
        """Fold a turn's sandbox (spec, result) pairs into keep-best state.

        Only the *last* pytest-bearing pair in the list counts (the most
        recent suite run is the truth for the session state).
        """
        if not self.enabled or session_id is None:
            return
        signal = None
        for spec, result in reversed(results):
            signal = self.parse_pytest_result(spec, result)
            if signal is not None:
                break
        if signal is None:
            return
        passed = signal["num_passed"]
        num_tests = signal["num_tests"]
        if num_tests <= 0:
            if signal["collection_error"]:
                # Exit 4: the suite stopped collecting — a broken import.
                # Record the collection-error state so the next turn gets
                # the collection-repair block, and clear keep-best (the
                # patch can't be evaluated until it collects again).
                self._failures[session_id] = ([], True)
                self._best_ratio.pop(session_id, None)
                # A failure-state transition also clears any stale
                # refine mark for the previous partial state.
                for old_mark in [m for m in self._refined if m[0] == session_id]:
                    self._refined.discard(old_mark)
            else:
                # Exit 5 / "no tests found": no test signal at all — no
                # judgment, no refine.
                self._failures.pop(session_id, None)
                self._best_ratio.pop(session_id, None)
            return
        ratio = passed / num_tests
        best = self._best_ratio.get(session_id, 0.0)
        if ratio > best:
            self._best_ratio[session_id] = ratio
        if ratio >= FULL_PASS_RATIO:
            self._failures.pop(session_id, None)
            return
        # Partial or failing: record for the refine loop. A transition to
        # a NEW failure state clears the old state's memoized mark so the
        # refine block fires once for the new state (harness semantics:
        # each distinct failure set gets exactly one refinement).
        prev = self._failures.get(session_id)
        if prev is not None and prev != (
            list(signal["failing_tests"]),
            bool(signal["collection_error"]),
        ):
            prev_key = (
                "collect"
                if prev[1]
                else "|".join(prev[0][:10])
            )
            self._refined.discard((session_id, prev_key))
        self._failures[session_id] = (
            list(signal["failing_tests"]),
            bool(signal["collection_error"]),
        )

    # ── keep-best ────────────────────────────────────────────────────────

    def rank(self, session_id: str | None) -> float:
        """Keep-best rank for a session (harness ``output_rank``).

        2.0 = full pass; 1.x = partial (fractional part is the pass ratio,
        so 70% beats 60%); 0.0 = no recorded test signal (critic can't
        judge — the caller falls back to its legacy behavior).
        """
        if session_id is None:
            return 0.0
        ratio = self._best_ratio.get(session_id)
        if ratio is None:
            return 0.0
        if ratio >= FULL_PASS_RATIO:
            return 2.0
        return 1.0 + min(1.0, ratio)
