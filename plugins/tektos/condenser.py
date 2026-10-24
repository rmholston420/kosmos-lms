"""Prompt condenser — donor context-management parity (ADR-149).

The donor (Tektos-Ultima, :8020) shipped a context-management stack —
``runtime/conversation_compressor.py`` (heuristic, no-LLM: keep the
recent window, summarize older content while preserving decisions /
code / errors / constraints) and ``runtime/context_monitor.py`` (token
estimation + thresholds) — but **neither was ever wired**: the donor
``ConversationCompressor`` has zero callers and the donor LLM path
never consulted the estimator, so an over-length prompt was sent to
the model as-is.

The ported runtime has the same hole, one notch wider: ADR-147
(protocol) and ADR-148 (critic refine block) *append* text to the
prompt every turn, and callers may re-inject accumulated history — so
the prompt can grow unboundedly toward the model's slot wall
(98,304 tokens at the llama.cpp slot count) with no budget guard
anywhere on the LLM path.

This module closes the hole with the donor's *intended* function,
wired live:

- ``estimate_tokens`` — donor ``context_monitor.estimate_tokens``
  verbatim (word*4 baseline, code-marker and long-text adjustments).
- ``PromptCondenser.compress(prompt)`` — when the flat prompt
  exceeds ``max_prompt_tokens`` (default 70,000: parity with the
  commit0 harness ``--condenser-max-tokens``), keep the tail
  (recent context — where the ADR-147/148 blocks live) untouched up
  to ``recent_tokens`` (donor default 30,000) and replace the older
  leading portion with the donor's summary format: a compact
  ``[older context: ...]`` header with sub-type counts, token
  estimate, and up to five preserved fragments (decisions / code /
  errors / constraints, 100 chars each — donor
  ``_create_summary_events`` behaviour). If even the recent tail
  alone exceeds the budget, the donor's emergency trim applies
  (leading lines dropped with a ``[Trimmed ...]`` marker).

Layering (governed rule, ADR-007): this is Tektos *policy* — it lives
in the plugin. The substrate (``plugins/tektos/runtime/turn_loop.py``)
accepts any object with ``compress(prompt) -> str | None`` via the
``condenser`` DI parameter and does not import this module. ``None``
return = "no compression needed / off"; the turn loop then sends the
prompt unchanged. ``TEKTOS_CONDENSER=0`` disables.

No LLM call: the summary is heuristic (keyword-extracted fragments +
count headers), exactly like the donor's. This is a token-budget
guard, not a semantic summarizer.
"""

from __future__ import annotations

import os
import re

__all__ = ["PromptCondenser", "estimate_tokens"]

#: Marker prefix for the compressed-summary header. One block is ever
#: present in a prompt; re-compression strips the stale block first so
#: markers never accumulate across turns.
_SUMMARY_MARKER = "[older context:"

#: Truncation length for a single preserved fragment (donor parity:
#: ``ConversationCompressor._create_summary_events`` used ``[:100]``).
_FRAGMENT_CHARS = 100

#: Max preserved fragments listed in the summary header (donor parity:
#: ``msg.preserved_elements[:5]``).
_MAX_FRAGMENTS = 5

#: Fenced code block (``` ... ```).
_CODE_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)

#: Single-line code span or inline assignment-ish line.
_CODE_LINE_RE = re.compile(r"^[ \t]*(def |class |import |from \w+ import |= )")

#: Error-ish content (donor ``_extract_preserved`` types: error /
#: exception, plus traceback markers).
_ERROR_RE = re.compile(
    r"\b(error|exception|traceback|failed|assertionerror)\b", re.IGNORECASE
)

#: Decision-ish content (donor types: decision / conclusion / resolution).
_DECISION_RE = re.compile(
    r"\b(decision|conclusion|resolution|decided|resolved)\b", re.IGNORECASE
)

#: Constraint / preference content (donor types: constraint / preference).
_CONSTRAINT_RE = re.compile(
    r"\b(constraint|preference|must not|do not|never |requirement)\b",
    re.IGNORECASE,
)


def estimate_tokens(text: str) -> int:
    """Estimate token count for a text string (donor parity).

    Ported verbatim from the donor ``context_monitor.estimate_tokens``:
    ~4 tokens per word baseline, 3.5 for code-heavy content (symbol
    markers > 30% of words), 0.95 for very long texts (subword
    tokens). Accurate to within ~10-15% for typical tokenizers.
    """
    if not text:
        return 0

    words = len(text.split())
    chars = len(text)

    code_markers = (
        text.count("{")
        + text.count("}")
        + text.count("(")
        + text.count(")")
    )

    tokens = words * 4

    if code_markers > words * 0.3:
        tokens = words * 3.5

    if chars > 10000:
        tokens = int(tokens * 0.95)

    return max(1, int(tokens))


def _split_stale(prompt: str) -> str | None:
    """Return the stale ``[older context: ...]`` block (and any
    trailing blank-line glue) if the prompt starts with one, else None.

    Kept so repeated compressions replace — rather than stack — the
    summary header.
    """
    if not prompt.startswith(_SUMMARY_MARKER):
        return None
    close = prompt.find("]\n")
    if close == -1:
        return None
    end = close + 2
    # Absorb the blank line(s) separating the header from the body.
    while end < len(prompt) and prompt[end] == "\n":
        end += 1
    return prompt[:end]


def _extract_fragments(old_text: str) -> list[tuple[str, str]]:
    """Extract preserved (type, fragment) pairs from older text.

    Mirrors the donor's ``_extract_preserved`` semantics (decisions,
    code, errors, constraints) on flat text. Fragments are kept short
    (``_FRAGMENT_CHARS``) so the summary header itself stays a small
    fraction of the budget.
    """
    fragments: list[tuple[str, str]] = []

    for fence in _CODE_FENCE_RE.findall(old_text):
        fragments.append(("code", fence.strip()[:_FRAGMENT_CHARS]))

    for line in old_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if _ERROR_RE.search(stripped):
            fragments.append(("error", stripped[:_FRAGMENT_CHARS]))
        elif _DECISION_RE.search(stripped):
            fragments.append(("decision", stripped[:_FRAGMENT_CHARS]))
        elif _CONSTRAINT_RE.search(stripped):
            fragments.append(("constraint", stripped[:_FRAGMENT_CHARS]))
        elif _CODE_LINE_RE.match(line):
            fragments.append(("code", stripped[:_FRAGMENT_CHARS]))

    # De-dupe while preserving order (the donor listed each preserved
    # element once per group).
    seen: set[str] = set()
    unique: list[tuple[str, str]] = []
    for frag_type, text in fragments:
        if text in seen:
            continue
        seen.add(text)
        unique.append((frag_type, text))
    return unique


def _build_header(
    old_text: str,
    fragments: list[tuple[str, str]],
    *,
    include_details: bool = True,
) -> str:
    """Build the ``[older context: ...]`` summary header.

    Format follows the donor's ``_generate_summary`` +
    ``_create_summary_events``: a count header, a token estimate, and
    up to ``_MAX_FRAGMENTS`` preserved elements. ``include_details=False``
    keeps only the counts (the safety path when even the fragments
    would blow the budget).
    """
    types: dict[str, int] = {}
    for frag_type, _ in fragments:
        types[frag_type] = types.get(frag_type, 0) + 1

    parts = [
        _SUMMARY_MARKER,
        f" {len(old_text.split())} words compressed",
        f" | ~{estimate_tokens(old_text)} tokens",
    ]
    if types:
        parts.append(
            " | preserved: " + ", ".join(f"{k}={v}" for k, v in types.items())
        )
    parts.append("]")

    header = "".join(parts)
    if include_details and fragments:
        detail_lines = [
            f"- [{frag_type}] {text}"
            for frag_type, text in fragments[:_MAX_FRAGMENTS]
        ]
        header += "\nPreserved:\n" + "\n".join(detail_lines)
    return header


class PromptCondenser:
    """Token-budget guard on the Tektos LLM path (ADR-149).

    Construction:
        >>> condenser = PromptCondenser()
        >>> maybe = condenser.compress(long_prompt)
        >>> prompt = maybe if maybe is not None else long_prompt

    ``compress`` returns ``None`` when no compression is needed
    (prompt within budget, condenser disabled, or nothing to
    compress) — the turn loop then sends the prompt unchanged.
    """

    def __init__(
        self,
        *,
        max_prompt_tokens: int = 70_000,
        recent_tokens: int = 30_000,
    ) -> None:
        if max_prompt_tokens <= 0:
            raise ValueError("max_prompt_tokens must be > 0")
        if recent_tokens <= 0:
            raise ValueError("recent_tokens must be > 0")
        if recent_tokens >= max_prompt_tokens:
            raise ValueError(
                "recent_tokens must be < max_prompt_tokens "
                f"(got {recent_tokens} >= {max_prompt_tokens})"
            )
        self.max_prompt_tokens = max_prompt_tokens
        self.recent_tokens = recent_tokens

    # ── Public API ─────────────────────────────────────────────────────────

    def compress(self, prompt: str) -> str | None:
        """Compress ``prompt`` if it exceeds the token budget.

        Returns the compressed prompt, or ``None`` when the prompt is
        already within budget (or compression is disabled / a no-op).
        """
        if not prompt or not self._enabled():
            return None

        total = estimate_tokens(prompt)
        if total <= self.max_prompt_tokens:
            return None

        # Replace any stale summary header so markers never stack.
        stale = _split_stale(prompt)
        body = prompt[len(stale):] if stale else prompt

        old_text, recent = self._split_recent(body)

        if not old_text:
            # The recent tail alone exceeds the window → donor
            # emergency trim: drop leading lines with a marker.
            return self._trim(prompt, stale)

        fragments = _extract_fragments(old_text)
        header = _build_header(old_text, fragments)
        compressed = f"{header}\n\n{recent}"

        # Safety: if the header + recent still exceeds the budget
        # (pathological small budgets), keep the counts but drop the
        # preserved fragment detail; if even the bare header is over
        # budget, fall back to the emergency trim of the recent tail.
        if estimate_tokens(compressed) > self.max_prompt_tokens:
            bare = _build_header(old_text, fragments, include_details=False)
            bare_compressed = f"{bare}\n\n{recent}"
            if estimate_tokens(bare_compressed) <= self.max_prompt_tokens:
                return bare_compressed
            return self._trim(recent, None)
        return compressed

    # ── Internal ───────────────────────────────────────────────────────────

    @staticmethod
    def _enabled() -> bool:
        env = os.environ.get("TEKTOS_CONDENSER")
        return env != "0"

    def _split_recent(
        self, body: str
    ) -> tuple[str, str]:
        """Split ``body`` into (older, recent).

        Lines are the compression unit (flat prompt analogue of the
        donor's per-event granularity). Working from the *tail*, lines
        accumulate into ``recent`` (the new content — where the
        ADR-147/148 blocks and the task's latest state live) until
        ``recent_tokens`` is reached; everything before is ``older``
        (the part that gets summarized).
        """
        lines = body.split("\n")
        recent: list[str] = []
        acc = 0
        cut = 0
        for i in range(len(lines) - 1, -1, -1):
            line_tokens = estimate_tokens(lines[i])
            if acc + line_tokens > self.recent_tokens and recent:
                cut = i + 1
                break
            acc += line_tokens
            recent.append(lines[i])
            cut = i
        recent.reverse()
        old_text = "\n".join(lines[:cut])
        recent_text = "\n".join(lines[cut:])
        return old_text, recent_text

    def _trim(self, prompt: str, stale: str | None) -> str | None:
        """Donor emergency trim (``_trim_events`` parity).

        The *recent tail* is what the task needs (latest state, the
        user's ask, the ADR-147/148 blocks) — so trimming keeps the
        longest tail that fits the budget and marks the dropped prefix
        with a ``[Trimmed N earlier lines]`` marker. Returns ``None``
        only when nothing can be kept.
        """
        body = prompt[len(stale):] if stale else prompt
        lines = body.split("\n")
        # Reserve the marker's own token cost inside the budget so the
        # marker + kept tail never overshoots.
        marker = "[Trimmed 0 earlier lines to fit context window]\n\n"
        usable = max(1, self.max_prompt_tokens - estimate_tokens(marker))
        suffix: list[str] = []
        acc = 0
        for line in reversed(lines):
            line_tokens = estimate_tokens(line)
            if acc + line_tokens > usable and suffix:
                continue
            acc += line_tokens
            suffix.append(line)
        if not suffix:
            return None
        suffix.reverse()
        kept_text = "\n".join(suffix)
        total_dropped = len(lines) - len(suffix)
        if total_dropped <= 0:
            return kept_text if kept_text != prompt else None
        marker = (
            f"[Trimmed {total_dropped} earlier lines to fit context "
            f"window]\n\n"
        )
        return marker + kept_text
