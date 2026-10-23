"""Behavioural tests for the anti-read-loop prompt protocol (ADR-147).

Two layers under test:

* ``plugins/tektos/prompt_protocol.PromptPolicy`` — pure policy:
  coding-task gating, t=0 memoization, env kill-switch.
* ``plugins/tektos/runtime/turn_loop.TektosTurnLoop`` — substrate
  integration: the policy's text lands in the prompt actually sent to
  the LLM, exactly once per session, and a policy failure degrades to
  no-injection (never aborts the turn).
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
from plugins.tektos.prompt_protocol import DEFAULT_PROTOCOL, PromptPolicy
from plugins.tektos.runtime.turn_loop import TektosTurnLoop
from ports.event_envelope import EventEnvelope
from ports.loop_safety import LoopCaps

# ---------------------------------------------------------------------------
# PromptPolicy — pure policy unit behaviour
# ---------------------------------------------------------------------------


class TestPromptPolicyUnit:
    def test_coding_task_injects_on_first_turn(self) -> None:
        p = PromptPolicy()
        out = p.context_for("s1", "Implement the stubbed functions in src/x.py and make the tests pass.")
        assert out == DEFAULT_PROTOCOL

    def test_second_turn_same_session_is_none(self) -> None:
        p = PromptPolicy()
        prompt = "Implement the stubbed functions in src/x.py and make the tests pass."
        assert p.context_for("s1", prompt) == DEFAULT_PROTOCOL
        assert p.context_for("s1", prompt) is None

    def test_different_sessions_each_inject_once(self) -> None:
        p = PromptPolicy()
        prompt = "Fix the failing bug in the parser module."
        assert p.context_for("a", prompt) == DEFAULT_PROTOCOL
        assert p.context_for("b", prompt) == DEFAULT_PROTOCOL
        assert p.context_for("a", prompt) is None
        assert p.context_for("b", prompt) is None

    def test_non_coding_prompt_never_injects(self) -> None:
        p = PromptPolicy()
        assert p.context_for("s1", "What is the capital of France?") is None
        # second call still None (no memo side-effect either)
        assert p.context_for("s1", "What is the capital of France?") is None

    def test_tiny_prompt_below_min_len_never_injects(self) -> None:
        p = PromptPolicy(min_prompt_len=40)
        assert p.context_for("s1", "implement code") is None

    def test_disabled_flag_never_injects(self) -> None:
        p = PromptPolicy(enabled=False)
        assert (
            p.context_for("s1", "Implement the stubbed functions in src/x.py.")
            is None
        )

    def test_env_kill_switch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TEKTOS_PROMPT_PROTOCOL", "0")
        p = PromptPolicy()
        assert (
            p.context_for("s1", "Implement the stubbed functions in src/x.py.")
            is None
        )
        monkeypatch.setenv("TEKTOS_PROMPT_PROTOCOL", "1")
        p2 = PromptPolicy()
        assert (
            p2.context_for("s1", "Implement the stubbed functions in src/x.py.")
            == DEFAULT_PROTOCOL
        )

    def test_none_session_id_injects_each_call(self) -> None:
        # No session identity → one-shot semantics (no memo key).
        p = PromptPolicy()
        prompt = "Implement the stubbed functions in src/x.py."
        assert p.context_for(None, prompt) == DEFAULT_PROTOCOL
        assert p.context_for(None, prompt) == DEFAULT_PROTOCOL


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


async def _make_loop(
    llm: _FakeLLM, policy: PromptPolicy | None
) -> TektosTurnLoop:
    # Real adapters, same wiring as runtime/test_turn_loop.py (ADR-092
    # fixture) — the policy is injected exactly as the composition root
    # does it (kernel/app.py).
    bus = _RecordingBus()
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
        prompt_policy=policy,
    )


class TestTurnLoopInjection:
    @pytest.mark.asyncio
    async def test_protocol_reaches_llm_at_t0(self) -> None:
        llm = _FakeLLM()
        loop = await _make_loop(llm, PromptPolicy())
        await loop.run_turn(
            agent_id="t",
            prompt="Implement the stubbed functions in src/x.py and make the tests pass.",
            session_id="s1",
        )
        assert len(llm.calls) == 1
        assert llm.calls[0]["prompt"].endswith(DEFAULT_PROTOCOL)

    @pytest.mark.asyncio
    async def test_not_reinjected_on_second_turn(self) -> None:
        llm = _FakeLLM()
        loop = await _make_loop(llm, PromptPolicy())
        prompt = "Implement the stubbed functions in src/x.py and make the tests pass."
        await loop.run_turn(agent_id="t", prompt=prompt, session_id="s1")
        await loop.run_turn(agent_id="t", prompt=prompt, session_id="s1")
        assert len(llm.calls) == 2
        assert llm.calls[0]["prompt"].endswith(DEFAULT_PROTOCOL)
        assert llm.calls[1]["prompt"] == prompt  # unchanged on t=1

    @pytest.mark.asyncio
    async def test_non_coding_turn_unchanged(self) -> None:
        llm = _FakeLLM()
        loop = await _make_loop(llm, PromptPolicy())
        prompt = "What is the capital of France? " * 3
        await loop.run_turn(agent_id="t", prompt=prompt, session_id="s1")
        assert llm.calls[0]["prompt"] == prompt

    @pytest.mark.asyncio
    async def test_no_policy_means_no_injection(self) -> None:
        llm = _FakeLLM()
        loop = await _make_loop(llm, None)
        prompt = "Implement the stubbed functions in src/x.py and make the tests pass."
        await loop.run_turn(agent_id="t", prompt=prompt, session_id="s1")
        assert llm.calls[0]["prompt"] == prompt

    @pytest.mark.asyncio
    async def test_policy_failure_degrades_to_no_injection(self) -> None:
        class _BoomPolicy:
            def context_for(self, session_id, prompt):
                raise RuntimeError("policy exploded")

        llm = _FakeLLM()
        loop = await _make_loop(llm, _BoomPolicy())  # type: ignore[arg-type]
        prompt = "Implement the stubbed functions in src/x.py and make the tests pass."
        outcome = await loop.run_turn(
            agent_id="t", prompt=prompt, session_id="s1"
        )
        # Turn completes normally; prompt passed through untouched.
        assert llm.calls[0]["prompt"] == prompt
        assert outcome.stop_reason == "completed"
