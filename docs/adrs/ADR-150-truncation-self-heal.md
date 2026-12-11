# ADR-150: Truncation self-heal (output-token-limit continuation)

**Status:** accepted
**Date:** 2026-10-25
**Deciders:** Rob Holston (goal), Charles (implementation)

## Context

llama.cpp returns `finish_reason: "length"` when a completion hits
`max_tokens` mid-output. Live probe on :8090 (2026-10-25) confirmed the
exact signal: `POST /v1/completions` with a small `max_tokens` returns
`choices[0].finish_reason == "length"` and a partial `text`.

Before this ADR the kernel **discarded that signal**.
`LlamaSwapAdapter.generate()` returns the raw llama.cpp JSON (the
`finish_reason` field is present in the dict), `FailoverLLMAdapter`
passes it through unchanged, and
`TektosTurnLoop._extract_response_text()` reads only
`choices[0].text` — so a truncated completion was treated as a complete
turn and `stop_reason` stayed `"completed"`. The observable failure is a
silently broken deliverable: the model was cut off by its own token
cap, and nothing in the stack knew or reacted.

The Round-4 bake-off made this concrete: every built multi-turn harness
(mini-swe ×2, OpenHands, Codex) that ran long eventually died at the
98,304-token slot wall, and Claude Code stock died at 98,449 tokens —
but the *cheap, local* truncation class (one completion hitting
`max_tokens` mid-answer) was unhandled by **all** harnesses, including
Tektos. Tektos's own single-shot baseline tasks passed at full marks
(jv 14/14, csvpipe 11/11, `finish_reason: completed`, one call each), so
this is a **defensive net for the truncation failure class, not a score
fixer** — before/after on the baseline tasks shows parity, by design.

Layering decision (governing rule: split by NATURE). Truncation
recovery is a **generic inference-reliability mechanism** — it protects
*every* `llm.generate()` caller, not just the Tektos turn loop. Hence it
belongs at the kernel/adapter layer as a composite `LLMPort`, sibling of
`adapters/llm/failover/` (the ADR-116 composite), NOT as a 4th
turn-loop policy (ADR-147/148/149 territory).

## Decision

New adapter `adapters/llm/truncation_heal/adapter.py` —
`TruncationHealLLMAdapter`, a composite `LLMPort` decorator:

- `generate()` inspects `choices[0].finish_reason` of the inner result.
  On `"length"` with non-empty text, it re-issues the call with the
  partial text appended to the prompt plus a terse continuation
  instruction (llama.cpp `/v1/completions` has no chat history —
  re-prompting with the partial is the native continuation mechanism).
  Loops up to `max_continuations` (default 3).
- Text is accumulated across calls; `usage` counters are summed so token
  accounting stays honest; the returned `finish_reason` is the final
  call's (`"stop"` when the model finishes naturally, `"length"` if the
  cap was exhausted — the honest signal is preserved, never masked).
- **Transparent to lane introspection.** The kernel's
  `/api/llm/status` and `/api/llm/probe` routes read
  `registry.llm._primary` / `._fallback` / `active_backend` /
  `failover_count` off the composite; the heal delegates all four to the
  inner failover so the lane catalog is unchanged.
- Non-streaming only. `generate_stream` delegates untouched (mid-stream
  continuation would duplicate tokens — same rejected-by-design
  reasoning as ADR-116 failover). All other port methods
  (`chat` / `embed` / `list_models` / `is_healthy` / …) delegate
  verbatim.
- **Kill switch:** `KOSMOS_TRUNCATION_HEAL=0` (or `enabled=False`) makes
  the adapter a byte-identical pass-through — today's behavior.
  Continuation budget: `KOSMOS_TRUNCATION_HEAL_MAX_CONTINUATIONS`.

Composition root (`kernel/app.py::_build_llm_adapter`): the composite
stack becomes

```
TruncationHealLLMAdapter(
    FailoverLLMAdapter(LlamaSwap primary :8090, LlamaSwap fallback :8092)
)
```

Failover handles *backend-down*; truncation heal handles
*backend-up-but-cut-off*. The two are orthogonal; the heal is the
outermost composite so it protects whichever lane is active.

## Verification

- **15 unit tests** (`tests/adapters/test_adr150_truncation_heal.py`,
  scripted fake inner port, no GPU): pass-through on `"stop"`; one
  continuation on `"length"` (concatenated text + summed usage + final
  `"stop"`); continuation cap (`max_continuations=2` → exactly 3 calls);
  truncated-empty (no progress, no continuation); kill switch (env +
  kwarg); `generate_text` returns healed text; stream delegation
  untouched; non-generate method delegation; `LLMPort` runtime
  conformance; backend-exception propagation (heal never swallows
  errors); missing `finish_reason` (non-llama.cpp backend) pass-through;
  lane-attribute delegation to a failover inner; lane attributes absent
  on a bare inner.
- **ADR-116 D4 boot test** updated: `_build_llm_adapter` now returns the
  heal as the outermost composite; the test unwraps one layer
  (`llm._inner`) to reach the failover and asserts the exact
  LlamaSwap primary/fallback lanes + env matrix. 4 tests green.
- **ADR-141 probe test** (unchanged, 3 tests) green — it drives the
  **real** `/api/llm/status` + `/api/llm/probe` routes through the new
  composite, proving lane transparency at the route level (`model` /
  `base_url` still report correctly).
- **Live E2E** (`tektos-coding-test/test_adr150_live_heal.py`, real
  :8090 model, no mocks): control raw call at `max_tokens=50` →
  `finish_reason=length`, 267 chars (the silent truncation); same call
  through the heal → `finish_reason=stop`, 448 chars, `heal_count=1`,
  usage summed (prompt 145 / completion 84 / total 229), coherent
  end-to-end text. Earlier higher-budget runs additionally demonstrated
  multi-continuation accumulation (1784 → 10466 chars across 4
  continuations) before the cap was exhausted — the accumulation path is
  live-verified, not just unit-verified.

Full relevant slice (22 tests) green. No behavior change on the
single-shot baseline tasks (both already complete with `finish_reason:
completed`, zero truncation) — parity, by design.

## Consequences

- Any `llm.generate()` caller in the kernel (turn loop, critic, condenser
  re-prompts, probe) is protected from the truncation class; a truncated
  completion is now either healed to a natural stop or returned with the
  honest `finish_reason: "length"` (never silently mislabeled).
- Cost: at most `max_continuations` extra calls, and **only** when a
  truncation actually occurs (zero overhead on the common complete
  path). Continuation calls re-send the accumulated prompt (llama.cpp
  `/v1/completions` has no KV-cache reuse across calls), so healing a
  very long truncation is token-expensive — bounded by the cap.
- `KOSMOS_TRUNCATION_HEAL=0` restores byte-identical legacy behavior.
- The streaming path is deliberately unchanged; a future streaming
  continuation would need stream-aware de-duplication and is out of
  scope here.

## Related

- ADR-116 (FailoverLLMAdapter — the composite pattern this mirrors and
  the inner it decorates)
- ADR-132 (CPU fallback lane rewire — the failover's lane matrix)
- ADR-147 / 148 / 149 (turn-loop policies: protocol, keep-best critic,
  condenser — the layering boundary this ADR sits *above*)
- ADR-141 (`/api/llm/status` + `/api/llm/probe` — the routes whose lane
  introspection the heal must stay transparent to)
