"""Behavioural tests for the keep-best test-target critic (ADR-148).

Two layers under test, mirroring ``test_prompt_protocol.py`` (ADR-147):

* ``plugins/tektos.test_critic.KeepBestCritic`` — pure policy:
  pytest-result parsing, judgment from actual results (not claims),
  refine/collection-repair block memoization, keep-best ranking,
  env kill-switch.
* ``plugins/tektos.runtime.turn_loop.TektosTurnLoop`` — substrate
  integration: a turn's sandbox pytest result lands in the critic, the
  next turn's prompt carries the refine block, and a policy failure
  degrades to no-injection (never aborts the turn).
"""

from __future__ import annotations

from types import SimpleNamespace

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
from plugins.tektos.runtime.turn_loop import (
    TektosTurnLoop,
    ToolCallSpec,
)
from plugins.tektos.test_critic import (
    FULL_PASS_RATIO,
    KeepBestCritic,
)
from ports.event_envelope import EventEnvelope
from ports.loop_safety import LoopCaps
from ports.sandbox import (
    SandboxLimits,
    SandboxRequest,
    SandboxResult,
)

_CODING_PROMPT = (
    "Implement the stubbed functions in src/x.py and make the tests pass."
)

_PARTIAL_STDOUT = """
tests/test_x.py::test_a PASSED
tests/test_x.py::test_b FAILED
tests/test_x.py::test_c FAILED
=========================== short test summary info ============================
FAILED tests/test_x.py::test_b - AssertionError
FAILED tests/test_x.py::test_c - ImportError: cannot import name 'foo'
========================= 2 failed, 1 passed in 1.23s =========================
"""

_PASS_STDOUT = "======================== 5 passed in 0.42s =========================\n"

_COLLECT_STDOUT = (
    "=========================== short test summary info ============================\n"
    "ERROR tests/test_x.py\n"
    "=========================== 1 error in 0.05s =============================\n"
    "no tests ran"
)


def _pytest_result(
    *,
    exit_code: int = 1,
    stdout: str = "",
) -> SandboxResult:
    """A real SandboxResult for a pytest run (as the sandbox port returns)."""
    return SandboxResult(
        run_id="r1",
        exit_code=exit_code,
        stdout=stdout,
        stderr="",
        wall_seconds=0.1,
        peak_memory_mb=10,
    )


def _spec_ns(
    *,
    command: str = "pytest",
    argv: tuple = ("pytest", "-q"),
    name: str = "terminal",
) -> SimpleNamespace:
    """A minimal request-side spec carrying command identity."""
    return SimpleNamespace(command=command, argv=argv, name=name)


def _echo_spec_ns() -> SimpleNamespace:
    return _spec_ns(command="echo", argv=("echo", "hi"))


# ---------------------------------------------------------------------------
# KeepBestCritic — pure policy unit behaviour
# ---------------------------------------------------------------------------


class TestParsePytestResult:
    def test_partial_run_parses_counts_and_nodeids(self) -> None:
        sig = KeepBestCritic.parse_pytest_result(
            _spec_ns(),
            _pytest_result(exit_code=1, stdout=_PARTIAL_STDOUT),
        )
        assert sig is not None
        assert sig["num_passed"] == 1
        assert sig["num_failed"] == 2
        assert sig["num_tests"] == 3
        assert sig["failing_tests"] == [
            "tests/test_x.py::test_b",
            "tests/test_x.py::test_c",
        ]
        assert sig["collection_error"] is False

    def test_full_pass_parses(self) -> None:
        sig = KeepBestCritic.parse_pytest_result(
            _spec_ns(),
            _pytest_result(exit_code=0, stdout=_PASS_STDOUT),
        )
        assert sig is not None
        assert sig["num_passed"] == 5
        assert sig["num_failed"] == 0
        assert sig["num_tests"] == 5

    def test_collection_error_flags_exit_4(self) -> None:
        sig = KeepBestCritic.parse_pytest_result(
            _spec_ns(),
            _pytest_result(exit_code=4, stdout=_COLLECT_STDOUT),
        )
        assert sig is not None
        assert sig["collection_error"] is True
        assert sig["num_tests"] == 0

    def test_non_pytest_run_returns_none(self) -> None:
        sig = KeepBestCritic.parse_pytest_result(
            _echo_spec_ns(),
            SandboxResult(
                run_id="r1",
                exit_code=0,
                stdout="hello world",
                stderr="",
                wall_seconds=0.0,
                peak_memory_mb=1,
            ),
        )
        assert sig is None

    def test_pytest_without_summary_returns_none(self) -> None:
        sig = KeepBestCritic.parse_pytest_result(
            _spec_ns(),
            _pytest_result(exit_code=0, stdout="some pytest chatter, no summary"),
        )
        assert sig is None


class TestJudgmentAndRank:
    def test_full_pass_records_no_failures_rank_2(self) -> None:
        p = KeepBestCritic()
        p.record_results(
            "s1",
            [(_spec_ns(), _pytest_result(exit_code=0, stdout=_PASS_STDOUT))],
        )
        assert p.context_for("s1", "fix the tests") is None
        assert p.rank("s1") == 2.0

    def test_partial_records_failures_rank_fractional(self) -> None:
        p = KeepBestCritic()
        p.record_results(
            "s1",
            [(_spec_ns(), _pytest_result(exit_code=1, stdout=_PARTIAL_STDOUT))],
        )
        # 1/3 passing → 1 + 1/3
        assert p.rank("s1") == pytest.approx(1.0 + 1 / 3)

    def test_keep_best_holds_higher_ratio(self) -> None:
        p = KeepBestCritic()
        p.record_results(
            "s1",
            [(_spec_ns(), _pytest_result(exit_code=1, stdout=_PARTIAL_STDOUT))],
        )  # 1/3
        # A later, WORSE attempt (1/4) must not displace the best.
        worse = (
            "tests/a.py::t1 PASSED\ntests/a.py::t2 FAILED\ntests/a.py::t3 "
            "FAILED\ntests/a.py::t4 FAILED\n"
            "===== 3 failed, 1 passed in 1.0s =====\n"
        )
        p.record_results(
            "s1",
            [(_spec_ns(), _pytest_result(exit_code=1, stdout=worse))],
        )
        assert p.rank("s1") == pytest.approx(1.0 + 1 / 3)

    def test_no_test_signal_gives_rank_0(self) -> None:
        p = KeepBestCritic()
        p.record_results(
            "s1",
            [
                (
                    _echo_spec_ns(),
                    SandboxResult(
                        run_id="r1",
                        exit_code=0,
                        stdout="no pytest here",
                        stderr="",
                        wall_seconds=0.0,
                        peak_memory_mb=1,
                    ),
                )
            ],
        )
        assert p.rank("s1") == 0.0

    def test_collection_error_clears_prior_failures(self) -> None:
        p = KeepBestCritic()
        p.record_results(
            "s1",
            [(_spec_ns(), _pytest_result(exit_code=1, stdout=_PARTIAL_STDOUT))],
        )
        p.record_results(
            "s1",
            [(_spec_ns(), _pytest_result(exit_code=4, stdout=_COLLECT_STDOUT))],
        )
        assert p.rank("s1") == 0.0  # no test signal after the exit-4

    def test_none_session_is_inert(self) -> None:
        p = KeepBestCritic()
        p.record_results(
            None,
            [(_spec_ns(), _pytest_result(exit_code=1, stdout=_PARTIAL_STDOUT))],
        )
        assert p.rank(None) == 0.0
        assert p.context_for(None, "implement code") is None

    def test_disabled_flag_is_inert(self) -> None:
        p = KeepBestCritic(enabled=False)
        p.record_results(
            "s1",
            [(_spec_ns(), _pytest_result(exit_code=1, stdout=_PARTIAL_STDOUT))],
        )
        assert p.context_for("s1", "fix the tests") is None
        assert p.rank("s1") == 0.0

    def test_env_kill_switch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TEKTOS_TEST_CRITIC", "0")
        p = KeepBestCritic()
        p.record_results(
            "s1",
            [(_spec_ns(), _pytest_result(exit_code=1, stdout=_PARTIAL_STDOUT))],
        )
        assert p.context_for("s1", "fix the tests") is None
        assert p.rank("s1") == 0.0

    def test_full_pass_threshold_uses_ratio(self) -> None:
        assert FULL_PASS_RATIO == 0.999


class TestRefineBlock:
    def test_refine_block_fires_once_per_failure_state(self) -> None:
        p = KeepBestCritic()
        p.record_results(
            "s1",
            [(_spec_ns(), _pytest_result(exit_code=1, stdout=_PARTIAL_STDOUT))],
        )
        first = p.context_for("s1", "keep going")
        assert first is not None
        assert "<refinement" in first
        assert "tests/test_x.py::test_b" in first
        assert "tests/test_x.py::test_c" in first
        assert "Do NOT re-survey" in first
        # Second call, same failure state → memoized, no re-injection.
        assert p.context_for("s1", "keep going") is None

    def test_new_failure_state_refires(self) -> None:
        p = KeepBestCritic()
        p.record_results(
            "s1",
            [(_spec_ns(), _pytest_result(exit_code=1, stdout=_PARTIAL_STDOUT))],
        )
        assert p.context_for("s1", "go") is not None
        # New failure state (a different failing set) → refires once.
        new_fail = (
            "tests/a.py::t9 FAILED\n"
            "=========== short test summary info ============\n"
            "FAILED tests/a.py::t9 - AssertionError\n"
            "===== 1 failed, 0 passed in 0.5s =====\n"
        )
        p.record_results(
            "s1",
            [(_spec_ns(), _pytest_result(exit_code=1, stdout=new_fail))],
        )
        second = p.context_for("s1", "go")
        assert second is not None
        assert "tests/a.py::t9" in second

    def test_collection_error_gets_repair_block(self) -> None:
        p = KeepBestCritic()
        p.record_results(
            "s1",
            [(_spec_ns(), _pytest_result(exit_code=4, stdout=_COLLECT_STDOUT))],
        )
        block = p.context_for("s1", "go")
        assert block is not None
        assert "<collection-repair" in block
        assert "importable" in block
        assert p.context_for("s1", "go") is None  # memoized

    def test_no_state_means_no_block(self) -> None:
        p = KeepBestCritic()
        assert p.context_for("fresh", "go") is None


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


class _FakeSandbox:
    """Returns queued SandboxResults, one per run() call."""

    def __init__(self, results: list[SandboxResult]) -> None:
        self._results = list(results)
        self.ran: list[SandboxRequest] = []

    async def run(self, request: SandboxRequest) -> SandboxResult:
        self.ran.append(request)
        if self._results:
            return self._results.pop(0)
        return SandboxResult(
            run_id="r-default",
            exit_code=0,
            stdout="",
            stderr="",
            wall_seconds=0.0,
            peak_memory_mb=1,
        )


def _pytest_spec() -> ToolCallSpec:
    return ToolCallSpec(
        name="terminal",
        read_only=False,
        action_hash="sha256:pytest",
        args={"cmd": "pytest -q"},
        sandbox_request=SandboxRequest(
            command="pytest",
            argv=("pytest", "-q"),
            cwd="/ws",
            env={},
            limits=SandboxLimits(
                max_wall_seconds=60, max_memory_mb=512, max_cpu_percent=100
            ),
        ),
    )


async def _make_loop(
    llm: _FakeLLM,
    critic: KeepBestCritic | None,
    sandbox: _FakeSandbox | None = None,
) -> TektosTurnLoop:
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
        sandbox=sandbox,
        test_critic=critic,
    )


class TestTurnLoopCritic:
    @pytest.mark.asyncio
    async def test_pytest_result_is_recorded_for_next_turn(self) -> None:
        llm = _FakeLLM()
        sandbox = _FakeSandbox(
            [_pytest_result(exit_code=1, stdout=_PARTIAL_STDOUT)]
        )
        critic = KeepBestCritic()
        loop = await _make_loop(llm, critic, sandbox)
        await loop.run_turn(
            agent_id="t",
            prompt=_CODING_PROMPT,
            session_id="s1",
            tool_calls=[_pytest_spec()],
        )
        # Turn 1's prompt is untouched (no prior state); the result is in.
        assert llm.calls[0]["prompt"] == _CODING_PROMPT
        assert critic.rank("s1") == pytest.approx(1.0 + 1 / 3)

        # Turn 2: no sandbox result queued → the refine block must land in
        # the prompt the LLM actually receives.
        await loop.run_turn(
            agent_id="t", prompt=_CODING_PROMPT, session_id="s1"
        )
        assert "<refinement" in llm.calls[1]["prompt"]
        assert "tests/test_x.py::test_b" in llm.calls[1]["prompt"]
        assert "Do NOT re-survey" in llm.calls[1]["prompt"]

    @pytest.mark.asyncio
    async def test_full_pass_means_no_refine_block(self) -> None:
        llm = _FakeLLM()
        sandbox = _FakeSandbox([_pytest_result(exit_code=0, stdout=_PASS_STDOUT)])
        critic = KeepBestCritic()
        loop = await _make_loop(llm, critic, sandbox)
        await loop.run_turn(
            agent_id="t",
            prompt=_CODING_PROMPT,
            session_id="s1",
            tool_calls=[_pytest_spec()],
        )
        assert critic.rank("s1") == 2.0
        await loop.run_turn(agent_id="t", prompt=_CODING_PROMPT, session_id="s1")
        assert llm.calls[1]["prompt"] == _CODING_PROMPT

    @pytest.mark.asyncio
    async def test_refine_block_fires_once_per_state_across_turns(self) -> None:
        llm = _FakeLLM()
        sandbox = _FakeSandbox(
            [_pytest_result(exit_code=1, stdout=_PARTIAL_STDOUT)]
        )
        critic = KeepBestCritic()
        loop = await _make_loop(llm, critic, sandbox)
        await loop.run_turn(
            agent_id="t",
            prompt=_CODING_PROMPT,
            session_id="s1",
            tool_calls=[_pytest_spec()],
        )
        await loop.run_turn(agent_id="t", prompt=_CODING_PROMPT, session_id="s1")
        assert "<refinement" in llm.calls[1]["prompt"]
        # Third turn, same failure state → memoized, prompt untouched.
        await loop.run_turn(agent_id="t", prompt=_CODING_PROMPT, session_id="s1")
        assert llm.calls[2]["prompt"] == _CODING_PROMPT

    @pytest.mark.asyncio
    async def test_no_critic_means_no_injection(self) -> None:
        llm = _FakeLLM()
        sandbox = _FakeSandbox(
            [_pytest_result(exit_code=1, stdout=_PARTIAL_STDOUT)]
        )
        loop = await _make_loop(llm, None, sandbox)
        await loop.run_turn(
            agent_id="t",
            prompt=_CODING_PROMPT,
            session_id="s1",
            tool_calls=[_pytest_spec()],
        )
        await loop.run_turn(agent_id="t", prompt=_CODING_PROMPT, session_id="s1")
        assert llm.calls[1]["prompt"] == _CODING_PROMPT

    @pytest.mark.asyncio
    async def test_critic_failure_degrades_to_no_injection(self) -> None:
        class _BoomCritic:
            def context_for(self, session_id, prompt):
                raise RuntimeError("critic exploded")

            def record_results(self, session_id, results):
                raise RuntimeError("critic exploded (record)")

        llm = _FakeLLM()
        sandbox = _FakeSandbox(
            [_pytest_result(exit_code=1, stdout=_PARTIAL_STDOUT)]
        )
        loop = await _make_loop(llm, _BoomCritic(), sandbox)  # type: ignore[arg-type]
        await loop.run_turn(
            agent_id="t",
            prompt=_CODING_PROMPT,
            session_id="s1",
            tool_calls=[_pytest_spec()],
        )
        # Turn completes normally; prompt untouched.
        assert llm.calls[0]["prompt"] == _CODING_PROMPT

    @pytest.mark.asyncio
    async def test_non_pytest_sandbox_result_is_ignored(self) -> None:
        llm = _FakeLLM()
        sandbox = _FakeSandbox(
            [
                SandboxResult(
                    run_id="r-echo",
                    exit_code=0,
                    stdout="hello",
                    stderr="",
                    wall_seconds=0.0,
                    peak_memory_mb=1,
                )
            ]
        )
        critic = KeepBestCritic()
        loop = await _make_loop(llm, critic, sandbox)
        await loop.run_turn(
            agent_id="t",
            prompt=_CODING_PROMPT,
            session_id="s1",
            tool_calls=[
                ToolCallSpec(
                    name="terminal",
                    read_only=False,
                    action_hash="sha256:echo",
                    args={"cmd": "echo hi"},
                    sandbox_request=SandboxRequest(
                        command="echo",
                        argv=("echo", "hi"),
                        cwd="/ws",
                        env={},
                        limits=SandboxLimits(
                            max_wall_seconds=60,
                            max_memory_mb=512,
                            max_cpu_percent=100,
                        ),
                    ),
                )
            ],
        )
        assert critic.rank("s1") == 0.0
        await loop.run_turn(agent_id="t", prompt=_CODING_PROMPT, session_id="s1")
        assert llm.calls[1]["prompt"] == _CODING_PROMPT
