"""Behavioural tests for the prompt condenser (ADR-149).

Two layers under test, mirroring ``test_prompt_protocol.py`` (ADR-147)
and ``test_test_critic.py`` (ADR-148):

* ``plugins/tektos.condenser`` — pure policy: token estimation
  (donor ``context_monitor`` parity), under-budget pass-through,
  over-budget compression (recent tail kept, older head summarized
  with preserved decisions/code/errors/constraints), re-compression
  without marker stacking, emergency trim, env kill-switch.
* ``plugins/tektos.runtime.turn_loop.TektosTurnLoop`` — substrate
  integration: an over-budget prompt is compressed before the LLM
  sees it (after the ADR-147/148 appends), a ``prompt_compressed``
  event fires, under-budget prompts pass through unchanged, and a
  condenser failure degrades to the uncompressed prompt (never
  aborts the turn).
"""

from __future__ import annotations

import pytest

from adapters.immune.tektos.adapter import (
    TektosImmuneAdapter,
    build_seed_detectors,
)
from adapters.loop_safety.tektos.adapter import TektosLoopSafetyAdapter
from adapters.thermal.tektos.adapter import TektosThermalAdapter
from adapters.thermal.tektos.vendor.thermal_donor import (
    CPUTelemetry,
    GPUTelemetry,
    ThermalSnapshot,
)
from plugins.tektos.condenser import PromptCondenser, estimate_tokens
from plugins.tektos.runtime.turn_loop import TektosTurnLoop
from ports.event_envelope import EventEnvelope
from ports.loop_safety import LoopCaps

_SMALL = PromptCondenser(max_prompt_tokens=200, recent_tokens=80)
_LARGE = PromptCondenser(max_prompt_tokens=10_000, recent_tokens=3_000)


def _big_prompt(*, old_lines: int = 400, recent_lines: int = 60) -> str:
    """A prompt whose older head is big and recent tail is small."""
    old = "\n".join(
        f"line {i}: investigated module {i % 7}, "
        f"```python\ndef f{i}(x):\n    return x * {i}\n``` "
        f"(decision: keep approach {i % 3})"
        for i in range(old_lines)
    )
    recent = "\n".join(
        f"recent line {i}: now implementing the fix, "
        "must not break existing tests (constraint)"
        for i in range(recent_lines)
    )
    return f"{old}\n\n{recent}\n\nImplement the stubbed function and fix the error."


# ---------------------------------------------------------------------------
# estimate_tokens — donor parity
# ---------------------------------------------------------------------------


class TestEstimateTokens:
    def test_empty_is_zero(self) -> None:
        assert estimate_tokens("") == 0

    def test_baseline_four_per_word(self) -> None:
        text = " ".join(["word"] * 10)  # 10 words, no symbols
        assert estimate_tokens(text) == 40

    def test_code_heavy_uses_3_5(self) -> None:
        # 4 symbol markers per word → > 30% → 3.5/word.
        text = " ".join(["a(){}"] * 10)  # 10 words, 40 markers
        assert estimate_tokens(text) == 35

    def test_single_char_min_one(self) -> None:
        assert estimate_tokens("x") == 4  # 1 word * 4

    def test_long_text_subword_discount(self) -> None:
        text = "x" * 10_001
        words = len(text.split())
        assert estimate_tokens(text) == int(words * 4 * 0.95)


# ---------------------------------------------------------------------------
# PromptCondenser — pure policy behaviour
# ---------------------------------------------------------------------------


class TestPassThrough:
    def test_under_budget_returns_none(self) -> None:
        assert _LARGE.compress("small prompt") is None

    def test_empty_prompt_returns_none(self) -> None:
        assert _LARGE.compress("") is None

    def test_exactly_at_budget_returns_none(self) -> None:
        # 50 words * 4 = exactly 200 tokens == max_prompt_tokens.
        prompt = " ".join(["w"] * 50)
        assert estimate_tokens(prompt) == 200
        assert _SMALL.compress(prompt) is None

    def test_env_kill_disabled(self, monkeypatch) -> None:
        # An over-budget prompt must pass through uncompressed when the
        # kill-switch is set (the env gate precedes the budget check).
        monkeypatch.setenv("TEKTOS_CONDENSER", "0")
        assert _LARGE.compress(_big_prompt()) is None


class TestCompression:
    def test_over_budget_compresses_and_keeps_recent_tail(self) -> None:
        prompt = _big_prompt()
        assert estimate_tokens(prompt) > _LARGE.max_prompt_tokens
        out = _LARGE.compress(prompt)
        assert out is not None
        assert out.startswith("[older context:")
        # The recent tail survives verbatim (where ADR-147/148 blocks live).
        assert "now implementing the fix" in out
        assert "Implement the stubbed function" in out
        # It actually shrank.
        assert estimate_tokens(out) < estimate_tokens(prompt)
        # Within budget after compression.
        assert estimate_tokens(out) <= _LARGE.max_prompt_tokens

    def test_preserved_fragments_listed(self) -> None:
        prompt = _big_prompt()
        out = _LARGE.compress(prompt)
        assert out is not None
        header = out.split("\n", 1)[0]
        # Older head contains code fences, decision and constraint markers.
        assert "code=" in header
        assert "decision=" in header
        assert "Preserved:" in out

    def test_recompression_replaces_header_not_stacked(self) -> None:
        prompt = _big_prompt()
        once = _LARGE.compress(prompt)
        assert once is not None
        # Feed the compressed prompt back (still over budget): the
        # stale header must be replaced, never duplicated.
        twice = _LARGE.compress(once)
        if twice is not None:
            assert twice.count("[older context:") == 1

    def test_safety_fallback_drops_preserved_details(self) -> None:
        # Budget where header+recent overshoots but the bare header
        # (counts only, no preserved fragments) still fits: the
        # condenser drops the fragment detail, never the recent tail.
        cond = PromptCondenser(max_prompt_tokens=180, recent_tokens=100)
        old = "\n".join(
            f"error in module {i}: AssertionError at line {i} "
            "(decision: keep approach)"
            for i in range(30)
        )
        recent = " ".join(["now"] * 25)  # 100 tokens of recent tail
        prompt = f"{old}\n\n{recent}"
        out = cond.compress(prompt)
        assert out is not None
        assert out.startswith("[older context:")
        assert "Preserved:" not in out  # fragment detail dropped to fit
        assert "preserved:" in out  # counts kept
        assert recent in out  # recent tail intact
        assert estimate_tokens(out) <= 180

    def test_trim_keeps_longest_fitting_tail(self) -> None:
        # _trim is defense-in-depth (the recent tail is structurally
        # bounded below the budget, so it normally never fires): verify
        # directly that it keeps the most recent lines that fit.
        cond = PromptCondenser(max_prompt_tokens=100, recent_tokens=90)
        body = "\n".join(f"word {i} word {i}" for i in range(50))  # 40 tok/line
        out = cond._trim(body, None)
        assert out is not None
        assert out.startswith("[Trimmed")
        assert estimate_tokens(out) <= 100
        # The tail (most recent lines) survives, the head is dropped.
        assert "word 49 word 49" in out
        assert "word 0 word 0" not in out

    def test_none_result_means_unchanged_prompt(self) -> None:
        prompt = "implement the fix"
        assert _LARGE.compress(prompt) is None


class TestEnvKillSwitch:
    def test_env_kill_zero_disables(self, monkeypatch) -> None:
        monkeypatch.setenv("TEKTOS_CONDENSER", "0")
        prompt = _big_prompt()
        assert _LARGE.compress(prompt) is None

    def test_unset_or_one_is_enabled(self, monkeypatch) -> None:
        monkeypatch.delenv("TEKTOS_CONDENSER", raising=False)
        prompt = _big_prompt()
        assert _LARGE.compress(prompt) is not None

    def test_construction_validation(self) -> None:
        with pytest.raises(ValueError):
            PromptCondenser(max_prompt_tokens=0)
        with pytest.raises(ValueError):
            PromptCondenser(recent_tokens=0)
        with pytest.raises(ValueError):
            PromptCondenser(max_prompt_tokens=100, recent_tokens=100)


# ---------------------------------------------------------------------------
# TektosTurnLoop — substrate integration
# ---------------------------------------------------------------------------


class _RecordingBus:
    def __init__(self) -> None:
        self.published: list[EventEnvelope] = []

    async def publish(self, envelope: EventEnvelope) -> str:
        self.published.append(envelope)
        return envelope.event_id


class _FakeCollector:
    def __init__(self, temp_c: float) -> None:
        self.temp_c = temp_c

    def collect(self) -> ThermalSnapshot:
        return ThermalSnapshot(
            gpu=GPUTelemetry(temperature_gpu=self.temp_c, power_draw=200.0),
            cpu=CPUTelemetry(),
        )


class _FakeLLM:
    """Captures the exact prompt/system passed to generate()."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def generate(self, *, prompt: str, system: str | None = None, **kw):
        self.calls.append({"prompt": prompt, "system": system})
        return {"content": "ok", "model": "fake"}


class _BrokenCondenser:
    """compress() raises — the turn must degrade, never abort."""

    def compress(self, prompt: str) -> str | None:
        raise RuntimeError("condenser exploded")


class _CountingCondenser:
    """Returns a marker-laden compressed prompt; counts invocations."""

    def __init__(self) -> None:
        self.calls = 0

    def compress(self, prompt: str) -> str | None:
        self.calls += 1
        if len(prompt) < 1000:
            return None
        return f"[compressed]\n\n{prompt[-500:]}"


async def _make_loop(llm: _FakeLLM, condenser=None, bus=None) -> TektosTurnLoop:
    bus = bus or _RecordingBus()
    immune = TektosImmuneAdapter(
        initial_detectors=build_seed_detectors(),
        event_bus=bus,
    )
    loop_safety = TektosLoopSafetyAdapter(
        default_caps=LoopCaps(read_only_budget=3),
        event_bus=bus,
    )
    thermal = TektosThermalAdapter(
        event_bus=bus,
        collector=_FakeCollector(25.0),
    )
    await thermal.sample()  # prime pressure() so pre-flight passes
    return TektosTurnLoop(
        immune=immune,
        loop_safety=loop_safety,
        thermal=thermal,
        event_bus=bus,
        llm=llm,
        condenser=condenser,
    )


class TestTurnLoopCondenser:
    @pytest.mark.asyncio
    async def test_over_budget_prompt_compressed_before_llm(self) -> None:
        llm = _FakeLLM()
        cond = _CountingCondenser()
        loop = await _make_loop(llm, condenser=cond)
        prompt = "implement the stub " + "x " * 600  # > 1000 chars
        await loop.run_turn(agent_id="t", prompt=prompt, session_id="s1")
        assert cond.calls == 1
        assert llm.calls[0]["prompt"].startswith("[compressed]")
        assert llm.calls[0]["prompt"] != prompt

    @pytest.mark.asyncio
    async def test_under_budget_prompt_unchanged(self) -> None:
        llm = _FakeLLM()
        cond = _CountingCondenser()
        loop = await _make_loop(llm, condenser=cond)
        await loop.run_turn(agent_id="t", prompt="short", session_id="s1")
        assert cond.calls == 1
        assert llm.calls[0]["prompt"] == "short"

    @pytest.mark.asyncio
    async def test_compressed_event_published(self) -> None:
        llm = _FakeLLM()
        cond = _CountingCondenser()
        bus = _RecordingBus()
        loop = await _make_loop(llm, condenser=cond, bus=bus)
        prompt = "implement the stub " + "x " * 600
        before = len(prompt)
        await loop.run_turn(agent_id="t", prompt=prompt, session_id="s1")
        events = [
            e
            for e in bus.published
            if e.event_type == "tektos.agent.turn.prompt_compressed"
        ]
        assert len(events) == 1
        assert events[0].payload["before_chars"] == before
        assert events[0].payload["after_chars"] < before

    @pytest.mark.asyncio
    async def test_condenser_failure_degrades_not_abort(self) -> None:
        llm = _FakeLLM()
        loop = await _make_loop(llm, condenser=_BrokenCondenser())
        outcome = await loop.run_turn(
            agent_id="t", prompt="implement the fix", session_id="s1"
        )
        assert outcome.stop_reason == "completed"
        assert llm.calls[0]["prompt"] == "implement the fix"

    @pytest.mark.asyncio
    async def test_no_condenser_unchanged(self) -> None:
        llm = _FakeLLM()
        loop = await _make_loop(llm, condenser=None)
        prompt = "implement the stub " + "x " * 600
        await loop.run_turn(agent_id="t", prompt=prompt, session_id="s1")
        assert llm.calls[0]["prompt"] == prompt

    @pytest.mark.asyncio
    async def test_real_condenser_in_turn_loop(self) -> None:
        llm = _FakeLLM()
        cond = _SMALL
        loop = await _make_loop(llm, condenser=cond)
        # Build a prompt that genuinely exceeds the 200-token budget.
        prompt = "\n".join(f"old line {i} decision: keep it" for i in range(80))
        assert estimate_tokens(prompt) > 200
        await loop.run_turn(agent_id="t", prompt=prompt, session_id="s1")
        sent = llm.calls[0]["prompt"]
        assert sent.startswith("[older context:")
        assert estimate_tokens(sent) <= 200
