# ADR-147: Anti-read-loop prompt protocol (Tektos policy)

**Status:** accepted
**Date:** 2026-10-23
**Deciders:** Rob Holston (goal), Charles (implementation)

## Context

Benchmark A/B evidence (openhands-benchmarks, Qwen3.8-27B @ :8090, temp 0.0):
the act-don't-loop `UserPromptSubmit` protocol injected at t=0 lifted
commit0 cookiecutter from 50 → 135/371 passed (+85, read-loop fix) with no
regression on cachetools (215/215 held). The dense 27B model's dominant
failure mode on implementation tasks is a read-only survey loop (20+
cat/grep, zero writes, dies at the iteration cap).

Tektos's runtime had the complementary pieces but not the mitigation:
`loop_safety.py` is reactive (detects repetition after the fact, force-stop);
`hooks.py` declares a `prompt.before` event type but no code fires it, and no
anti-loop protocol text exists anywhere in `src/` or `plugins/tektos/`.

## Decision

Port the proven protocol into Tektos following the governed layering rule
(policy in the plugin, substrate takes a DI parameter, substrate never
imports policy — same shape as the ADR-142 self-repair split):

1. **Policy** — `plugins/tektos/prompt_protocol.py`:
   `PromptPolicy` carries the payload **verbatim** from
   `benchmarks/commit0/prompt_protocol.json` (the A/B evidence is for those
   exact words — do not paraphrase). Eligibility: coding-task heuristic
   (keyword scan) AND `len(prompt) >= min_prompt_len` (default 40).
   Memoization: injected exactly once per `session_id` (t=0); `None`
   session ids get one-shot semantics. Kill-switch:
   `TEKTOS_PROMPT_PROTOCOL=0` env var (default on).
2. **Substrate seam** — `plugins/tektos/runtime/turn_loop.py`:
   new optional `prompt_policy: _PromptPolicyLike | None = None` parameter
   (protocol: `context_for(session_id, prompt) -> str | None`). Called in
   `run_turn` immediately before `llm.generate`; result appended to the
   local prompt copy. `None` (default) = behaviour byte-identical to
   ADR-104. A policy exception is logged and degrades to no-injection —
   it never aborts the turn.
3. **Composition** — `kernel/app.py` `_wire_tektos_turn_loop` passes
   `prompt_policy=PromptPolicy()` (the composition root is the only place
   kernel touches plugin policy, per ADR-007).

## Consequences

- **+** Tektos sessions that look like coding tasks get the +85-tested
  protocol at t=0 with zero prompt cost after (one ~450-char injection).
- **+** Reactive `loop_safety` remains as the safety net for loops the
  protocol fails to prevent (defense in depth, not replacement).
- **+** Fully reversible: unset `prompt_policy` at the composition root or
  set `TEKTOS_PROMPT_PROTOCOL=0`.
- **−** The coding-task heuristic is conservative keywords; a coding task
  phrased without any hint word gets no injection (safe default — the
  protocol is only validated for implementation work).
- **−** One-shot t=0 injection does not re-assert the protocol if the model
  drifts mid-task; a mid-task re-injection would need loop_safety state
  (future ADR if A/B evidence shows it pays).

## Tests

`plugins/tektos/test_prompt_protocol.py` — 13 behavioural tests: policy
unit (eligibility, memo, env switch, tiny-prompt guard) and substrate
integration (protocol reaches `llm.generate` at t=0, no re-injection at
t=1, non-coding unchanged, `None` policy unchanged, policy failure
degrades without aborting). Full `plugins/tektos/` suite green.
