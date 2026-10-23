# ADR-148: Keep-best test-target critic (Tektos policy)

**Status:** accepted
**Date:** 2026-10-23
**Deciders:** Rob Holston (goal), Charles (implementation)

## Context

Benchmark evidence (openhands-benchmarks, Qwen3.8-27B @ :8090, temp 0.0):
the commit0 harness's keep-best test-target critic is the single largest
patch-quality lever found so far. Parsel went **0/0 → 39/207 (18.8%)**
purely from (a) judging patches from the *actual recorded pytest results*
instead of the agent's finish claim, (b) a test-targeted refine block
injected on the next attempt listing the exact failing nodeids, and
(c) keep-best aggregation (the best pass ratio across attempts wins, not
the newest patch). The weak5 A/B confirmed the same mechanism: capped
runs fall straight to scoring and break imports, and the critic's
one-shot repair pass is what rescues partials.

Tektos's runtime had no equivalent: `turn_loop.run_turn` is a single
attempt with no test judgment, and the executor engine's phase tests
(ADR-104) produced reports that nothing fed back into the next attempt.

## Decision

Port the harness mechanics as Tektos *policy*, mirroring the ADR-147
shape (policy in the plugin, substrate takes a DI parameter via
Protocol, composition root wires it — ADR-007):

1. **Policy** — `plugins/tektos/test_critic.py`: `KeepBestCritic`.
   - **Judgment:** `parse_pytest_result(spec, result)` extracts
     `{num_passed, num_failed, num_tests, collection_error,
     failing_tests}` from a sandbox (spec, result) pair. Success
     ⇔ `passed/num_tests >= FULL_PASS_RATIO` (0.999 — tolerates
     xfailed bookkeeping drift). Non-pytest runs and "no tests ran"
     (exit 5) carry no signal. Exit 4 (collection error) is detected
     explicitly — the summary line varies by pytest version.
   - **Refine loop:** a session whose last pytest run left tests
     failing gets a `<refinement>` block listing the failing nodeids
     ("Do NOT re-survey. Fix exactly these tests first, then re-run the
     full suite"), capped at `MAX_LISTED_FAILURES` (60). A collection
     error gets the `<collection-repair>` block instead (importable
     first, tests passing second). Each distinct failure state fires
     its block exactly once per session (memoized); a transition to a
     new failure state refires.
   - **Keep-best:** `rank(session)` = 2.0 (full pass), 1.0+ratio
     (partial — 70% beats 60%), 0.0 (no signal — caller falls back to
     legacy behavior). The best pass ratio is monotonic per session; a
     worse later attempt never displaces the best.
   - **Kill-switch:** `TEKTOS_TEST_CRITIC=0` env var (default on);
     `enabled=False` constructor flag for tests.
2. **Substrate seam** — `plugins/tektos/runtime/turn_loop.py`:
   new `_TestCriticLike` Protocol (`context_for`, `record_results`)
   and optional `test_critic` DI parameter. `context_for` is called in
   `run_turn` after the ADR-147 protocol injection (both stack as plain
   text appends); `record_results` receives this turn's sandbox
   `(spec, result)` pairs after tool execution. `None` (default) =
   byte-identical behavior. Policy exceptions are logged and degrade to
   no-injection / no-recording — they never abort the turn.
3. **Composition** — `kernel/app.py` `_wire_tektos_turn_loop` passes
   `test_critic=KeepBestCritic()` alongside `prompt_policy=PromptPolicy()`.

## Consequences

- **+** Tektos coding sessions get result-judged refinement: the next
  attempt is pointed at the exact failing tests instead of re-surveying,
  and collection breakage gets a dedicated import-first instruction —
  the two harness failure modes with A/B-proven ROI.
- **+** `rank()` exposes keep-best to callers (executor engine, eval
  lane) for later multi-attempt orchestration; today the turn loop uses
  it only indirectly (the refine block is the keep-best *driver*).
- **+** Fully reversible: unset the DI param or `TEKTOS_TEST_CRITIC=0`.
- **+** Defense-in-depth with ADR-147: the protocol prevents the
  read-loop at t=0; the critic repairs partials on subsequent turns.
- **−** Judgment requires the session's pytest runs to flow through the
  sandbox port (`spec.sandbox_request` set). Non-sandbox tool calls are
  invisible to the critic — same class of limitation as the harness.
- **−** State is in-memory per process; a crash loses keep-best history.
  The harness's disk fallback is a benchmark concern, not a runtime one.

## Tests

`plugins/tektos/test_test_critic.py` — 24 behavioural tests: policy
unit (parsing, judgment, keep-best monotonicity, refine/repair block
memoization and refire-on-transition, env kill-switch) and substrate
integration (sandbox pytest result lands in the critic, the refine
block reaches `llm.generate` on the next turn, full pass suppresses it,
no-critic unchanged, non-pytest ignored, policy failure degrades without
aborting).
