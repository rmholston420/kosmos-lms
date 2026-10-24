# ADR-149: Prompt condenser (donor context-management parity)

**Status:** accepted
**Date:** 2026-10-23
**Deciders:** Rob Holston (goal), Charles (implementation)

## Context

The donor (Tektos-Ultima, :8020) shipped a context-management stack:
`runtime/conversation_compressor.py` (heuristic, no-LLM: keeps the recent
~30k-token window, summarizes older event groups while preserving
decisions / code blocks / errors / constraints) and
`runtime/context_monitor.py` (token estimation + thresholds, compress at
85% of the context budget). Two audit findings drive this ADR:

1. **Donor side: dead code.** `ConversationCompressor` had *zero callers*
   in Tektos-Ultima — the compressor was never wired into the LLM path,
   and `sdk.py` never consulted `context_monitor` (it only hardcodes the
   response-side `max_tokens: 4096`). The donor's *effective* function
   was therefore the token-budget awareness, not the compression itself.
2. **Ported side: no guard at all.** `run_turn`
   (`plugins/tektos/runtime/turn_loop.py`) is single-shot:
   one `llm.generate(prompt: str, system: str)` per turn, flat prompt.
   ADR-147 (protocol injection) and ADR-148 (critic refine/collection
   blocks) both *append* text to the prompt, and the ADR-132 slice-F
   replay path re-injects accumulated session context per turn — so the
   prompt can grow unboundedly toward the 98,304-token slot wall
   (196,608 ctx ÷ 2 slots) and is sent to the LLM as-is. An
   over-length prompt is exactly the failure class the donor built the
   compressor to prevent.

Governing constraint: Tektos must not lose donor functionality. The
donor's one effective context-management function — a token-budget
guard on the LLM path — must therefore have a *live, wired* referent in
the kernel runtime, and the donor's compressor algorithm is preserved
as its condenser (rather than dropping dead code as dead code).

## Decision

Port the donor's context-management stack as Tektos *policy*, mirroring
the ADR-147/148 shape (policy in the plugin, substrate takes a DI
parameter via Protocol, composition root wires it — ADR-007):

1. **Policy** — `plugins/tektos/condenser.py`: `PromptCondenser`.
   - Token estimation ported from the donor's `context_monitor`
     (`estimate_tokens`: 4-chars ≈ 1 token, code-aware).
   - Compression ported from the donor's `ConversationCompressor`,
     adapted from its event-list model to the flat `prompt: str`:
     lines are the compression unit. Keeps the recent
     `recent_tokens` window verbatim (tail-first, newest last),
     summarizes the older leading portion with the donor's
     preserve-first extraction (decisions, code blocks, errors,
     constraints) into a `[older context: …]` header. No LLM call —
     the donor's compressor was heuristic, and staying heuristic
     keeps the guard deterministic and free.
   - **Guarantee:** `estimate_tokens(result) <= max_prompt_tokens` —
     two-stage safety fallback (drop preserved fragment detail → bare
     counts header) plus a marker-reserving emergency trim. The
     output always fits the budget; the input may not.
   - Defaults: `max_prompt_tokens=70_000` (mirrors the harness's
     `--condenser-max-tokens 70000` and leaves ~28k margin under the
     98,304-token slot wall), `recent_tokens=30_000` (donor default).
   - Env kill-switch `TEKTOS_CONDENSER=0`.

2. **Substrate** — `_CondenserLike` Protocol + optional `condenser`
   DI param on `TektosTurnLoop`. `compress(prompt)` is called **after
   the ADR-147 protocol and ADR-148 critic appends, immediately before
   `llm.generate`** — so the guard covers the *actual* prompt that
   leaves the process, not the raw input. The substrate never imports
   the policy (ADR-007). A successful compression publishes one
   `tektos.context.compressed` SSE event (before/after chars). Policy
   failures degrade to no-compression with an exception log — never
   abort the turn (same degrade pattern as 147/148).

3. **Composition** — `kernel/app.py` `_wire_tektos_turn_loop` passes
   `condenser=PromptCondenser()` alongside `prompt_policy` and
   `test_critic`.

## Consequences

- **Parity resolved:** the donor's token-budget guard on the LLM path
  now has a live referent (the exit-gate functionality-preservation
  audit can mark `conversation_compressor` / `context_monitor` as
  *wired-equivalent*, not *removed*); the donor's algorithm is
  preserved, not reinvented.
- **Defense in depth:** with 147 + 148 appends and slice-F replay, the
  prompt can no longer silently exceed the slot wall. The guard is the
  last thing standing between accumulated context and
  `llm.generate`.
- `None` DI param = byte-identical legacy behavior (no compression, no
  event); existing 147/148 tests unaffected.
- The guard is token-budget-based, not event-based: it is a
  conservative *ceiling*, so it may compress a prompt the model could
  still have handled — acceptable, since compression is lossy-by-design
  (summary header) and the recent window + preserved fragments keep the
  operationally critical material verbatim.
- Known limitation: the donor's event-list grouping (per-group
  summaries with entity tracking) is simplified to a single
  whole-older-portion summary for the flat prompt; per-line
  preserved-fragment extraction retains the donor's
  decisions/code/errors/constraints fidelity.

## Verification

24 behavioural tests (`plugins/tektos/test_condenser.py`):
- **Estimator:** empty/small/code-aware counts, monotonically
  increasing, 4-chars-per-token sanity.
- **Pass-through:** small prompt unchanged (identity, not a copy),
  at-budget prompt unchanged, env kill-switch returns None,
  `None` condenser = no-op.
- **Compression:** over-budget prompt strictly shrinks, recent tail
  preserved verbatim, older portion summarized into a header that
  preserves decision/error/constraint/code fragments, result fits the
  budget, deterministic (no LLM, no randomness), repeated identical
  prompts produce identical output.
- **Safety fallback:** header+recent overshoot → preserved detail
  dropped (counts kept); emergency trim reserves the marker's own
  token cost and always meets the budget.
- **Substrate integration:** over-budget prompt reaches
  `llm.generate` compressed (fake LLM records the prompt),
  under-budget prompt reaches it unchanged, condenser failure degrades
  to the original prompt (turn still completes), compressed event
  published exactly once with before/after chars.

Full `plugins/tektos/` suite green (exit 0, known opt-in skips only).
Ruff clean.
