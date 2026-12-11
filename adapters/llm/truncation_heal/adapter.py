"""TruncationHealLLMAdapter — composite LLMPort: continuation retry on
output-token-limit truncation.

ADR-150 (2026-10-25): llama.cpp returns ``finish_reason: "length"`` when a
completion hits ``max_tokens`` mid-output. Before this adapter, the kernel
discarded that signal (``TektosTurnLoop._extract_response_text`` reads only
``choices[0].text``) and the truncated completion was treated as a complete
turn — a silently broken deliverable.

Design (generic inference-reliability mechanism, not Tektos policy — hence
kernel/adapter layer, sibling of ``failover/``):

- ``generate()`` inspects the inner result's ``choices[0].finish_reason``.
  On ``"length"``, it re-issues the SAME call with the partial text appended
  to the prompt plus a continuation instruction (llama.cpp /v1/completions
  has no chat history — re-prompting with the partial is the native
  continuation mechanism). Loops up to ``max_continuations`` times.
- Text is concatenated across continuation calls; ``usage`` fields are
  summed so token accounting stays honest; the returned ``finish_reason``
  is the final call's (``"stop"`` when the model finishes naturally).
- Kill switch: ``KOSMOS_TRUNCATION_HEAL=0`` (or ``enabled=False``) makes
  the adapter a pure pass-through — byte-identical to today's behavior.
- Non-streaming only: ``generate_stream`` delegates untouched (mid-stream
  continuation would duplicate tokens — same rejected-by-design reasoning
  as ADR-116 failover). All other port methods delegate verbatim.

Stack order in ``kernel/app.py::_build_llm_adapter``:
``TruncationHealLLMAdapter(FailoverLLMAdapter(primary, fallback))`` —
failover handles backend-down, truncation heal handles backend-up-but-cut-off;
the two are orthogonal.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from typing import Any

from ports.llm import LLMPort

# Continuation instruction appended after the partial text. Kept terse:
# the model has already produced the full prompt + partial output, so it
# only needs the instruction, not a restatement of the task.
_CONTINUATION_SUFFIX = (
    "\n\n[SYSTEM: Your response was truncated by the model's output token "
    "limit. Continue EXACTLY where it stopped — same structure, same "
    "formatting. Do NOT repeat, restate, or restart the truncated "
    "portion.]"
)

_DISABLED_VALUES = ("0", "false", "no", "off", "")


def _text_of(result: dict[str, Any]) -> str:
    try:
        return result["choices"][0]["text"] or ""
    except (KeyError, IndexError, TypeError):
        return ""


def _truncated(result: dict[str, Any]) -> bool:
    try:
        return result["choices"][0].get("finish_reason") == "length"
    except (KeyError, IndexError, TypeError):
        return False


def _merge_usage(into: dict[str, Any], other: dict[str, Any]) -> None:
    """Sum numeric ``usage`` counters across continuation calls."""
    a = into.get("usage")
    b = other.get("usage")
    if not isinstance(a, dict) or not isinstance(b, dict):
        return
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        if isinstance(a.get(key), int) and isinstance(b.get(key), int):
            a[key] += b[key]
    # Recompute the derived total so callers never see a stale sum.
    if isinstance(a.get("completion_tokens"), int) and isinstance(
        a.get("prompt_tokens"), int
    ):
        a["total_tokens"] = a["completion_tokens"] + a["prompt_tokens"]


class TruncationHealLLMAdapter:
    """Composite LLMPort: transparently continues truncated completions.

    Satisfies the LLMPort Protocol at runtime (contract test asserts
    ``isinstance(TruncationHealLLMAdapter(...), LLMPort)``). Keyword-only
    kwargs on all methods (ADR-022 rule 1 parity with sibling adapters).
    """

    def __init__(
        self,
        inner: LLMPort,
        *,
        max_continuations: int | None = None,
        enabled: bool | None = None,
    ) -> None:
        self._inner = inner
        if enabled is None:
            enabled = (
                os.environ.get("KOSMOS_TRUNCATION_HEAL", "1").lower()
                not in _DISABLED_VALUES
            )
        self._enabled = enabled
        if max_continuations is None:
            try:
                max_continuations = int(
                    os.environ.get(
                        "KOSMOS_TRUNCATION_HEAL_MAX_CONTINUATIONS", "3"
                    )
                )
            except ValueError:
                max_continuations = 3
        self._max_continuations = max(0, max_continuations)
        # Telemetry: heal_count counts continuation calls actually made.
        self.heal_count: int = 0

    @property
    def enabled(self) -> bool:
        return self._enabled

    # ── Telemetry delegation (ADR-116/132 parity) ──────────────────────────
    # The heal is the outermost composite (kernel/app.py wraps the
    # FailoverLLMAdapter), so existing ADR-116 D4 boot assertions on
    # ``active_backend`` / ``failover_count`` must keep reading the
    # failover's state. Delegate when the inner is a FailoverLLMAdapter;
    # otherwise report the heal's own no-op state.

    @property
    def active_backend(self) -> str:
        return getattr(self._inner, "active_backend", "primary")

    @property
    def failover_count(self) -> int:
        return getattr(self._inner, "failover_count", 0)

    # Lane introspection transparency: the kernel's /api/llm/status and
    # /api/llm/probe routes read registry.llm._primary / ._fallback to build
    # the lane catalog. The heal is the outermost composite, so these must
    # see through to the failover's lanes (getattr → None when the inner is
    # a bare adapter, preserving the pre-ADR-116 degradation path).
    @property
    def _primary(self):
        return getattr(self._inner, "_primary", None)

    @property
    def _fallback(self):
        return getattr(self._inner, "_fallback", None)

    # ── Inference (non-streaming) ──────────────────────────────────────────

    async def generate(
        self,
        *,
        prompt: str,
        model: str | None = None,
        system: str | None = None,
        **options: Any,
    ) -> dict[str, Any]:
        result = await self._inner.generate(
            prompt=prompt, model=model, system=system, **options
        )
        if not self._enabled or self._max_continuations == 0:
            return result
        working_prompt = prompt
        accumulated = _text_of(result)
        for _ in range(self._max_continuations):
            if not _truncated(result):
                break
            partial = accumulated
            if not partial:
                # Truncated but produced nothing — continuation cannot
                # make progress; return as-is.
                break
            working_prompt = prompt + partial + _CONTINUATION_SUFFIX
            followup = await self._inner.generate(
                prompt=working_prompt, model=model, system=system, **options
            )
            self.heal_count += 1
            # Sum the followup's token usage into the result being
            # returned so accounting stays honest across calls.
            _merge_usage(followup, result)
            accumulated = accumulated + _text_of(followup)
            result = followup
        # The returned dict is the *last* backend call, whose ``text`` is
        # only that call's new output. Restore the full accumulated text
        # (partial + every continuation's new text) in its choices slot.
        try:
            choices = result.setdefault("choices", [{}])
            choices[0]["text"] = accumulated
        except (KeyError, IndexError, TypeError):
            pass
        return result

    async def generate_text(
        self,
        *,
        prompt: str,
        model: str | None = None,
        system: str | None = None,
        **options: Any,
    ) -> str:
        result = await self.generate(
            prompt=prompt, model=model, system=system, **options
        )
        return _text_of(result)

    async def chat(
        self,
        *,
        messages: list[dict[str, str]],
        model: str | None = None,
        **options: Any,
    ) -> dict[str, Any]:
        return await self._inner.chat(messages=messages, model=model, **options)

    # ── Inference (streaming) ──────────────────────────────────────────────

    def generate_stream(
        self,
        *,
        prompt: str,
        model: str | None = None,
        system: str | None = None,
        **options: Any,
    ) -> AsyncIterator[str]:
        # No mid-stream healing (would duplicate tokens — ADR-116 parity).
        return self._inner.generate_stream(
            prompt=prompt, model=model, system=system, **options
        )

    # ── Embeddings ─────────────────────────────────────────────────────────

    async def embed(
        self,
        *,
        input: str | list[str],
        model: str | None = None,
    ) -> dict[str, Any]:
        return await self._inner.embed(input=input, model=model)

    # ── Model management ───────────────────────────────────────────────────

    async def list_models(self) -> list[dict[str, Any]]:
        return await self._inner.list_models()

    async def pull_model(self, *, name: str, insecure: bool = False) -> dict[str, Any]:
        return await self._inner.pull_model(name=name, insecure=insecure)

    async def delete_model(self, *, name: str) -> None:
        await self._inner.delete_model(name=name)

    # ── Health & lifecycle ─────────────────────────────────────────────────

    async def is_healthy(self) -> bool:
        return await self._inner.is_healthy()

    async def close(self) -> None:
        await self._inner.close()
