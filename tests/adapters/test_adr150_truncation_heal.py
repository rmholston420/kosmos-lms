"""ADR-150 · TruncationHealLLMAdapter — unit tests.

Drives the composite with a scripted fake inner port (no live servers,
no GPU). Covers:

- pass-through on ``finish_reason: "stop"`` (no extra call),
- one continuation on ``"length"`` (partial + continuation text, usage
  summed, final ``finish_reason: "stop"``),
- the continuation cap (max_continuations=2 → exactly 3 backend calls),
- truncated-empty (finish "length", zero text → no continuation),
- kill switch (KOSMOS_TRUNCATION_HEAL=0 → pure pass-through),
- ``generate_text`` returns the healed concatenated text,
- ``generate_stream`` delegates untouched (no mid-stream healing),
- non-generate port methods (embed / is_healthy / list_models) delegate,
- LLMPort Protocol conformance at runtime,
- backend exceptions propagate (heal never swallows errors).
"""

from __future__ import annotations

import pytest

from adapters.llm.truncation_heal import TruncationHealLLMAdapter
from ports.llm import LLMPort


class FakeInner:
    """Scripted fake inner LLMPort.

    ``responses`` is consumed in order; if the call index exceeds the list,
    the last response is repeated (a backend that keeps truncating).
    """

    def __init__(self, responses: list[dict]) -> None:
        self.responses = responses
        self.calls: list[dict] = []

    async def generate(
        self,
        *,
        prompt: str,
        model: str | None = None,
        system: str | None = None,
        **options,
    ) -> dict:
        entry = {
            "prompt": prompt,
            "model": model,
            "system": system,
            "options": dict(options),
        }
        self.calls.append(entry)
        idx = min(len(self.calls) - 1, len(self.responses) - 1)
        import copy

        return copy.deepcopy(self.responses[idx])

    # Delegation targets (only the ones exercised by the tests below).
    async def generate_text(self, **kw) -> str:  # pragma: no cover
        raise NotImplementedError

    async def chat(self, **kw) -> dict:  # pragma: no cover
        raise NotImplementedError

    def generate_stream(self, **kw):  # pragma: no cover
        raise NotImplementedError

    async def embed(self, **kw) -> dict:
        return {"embedded": True, "kw": kw}

    async def list_models(self) -> list[dict]:
        return [{"id": "fake-1"}]

    async def pull_model(self, **kw) -> dict:  # pragma: no cover
        raise NotImplementedError

    async def delete_model(self, **kw) -> None:  # pragma: no cover
        raise NotImplementedError

    async def is_healthy(self) -> bool:
        return True

    async def close(self) -> None:  # pragma: no cover
        pass


def _resp(text: str, finish: str, prompt_tokens: int, completion_tokens: int) -> dict:
    return {
        "model": "fake",
        "choices": [{"text": text, "finish_reason": finish}],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }


def _heal(inner: FakeInner, **kw) -> TruncationHealLLMAdapter:
    # Pin the kill switch ON explicitly (independent of ambient env).
    return TruncationHealLLMAdapter(inner, enabled=True, **kw)


# ---------------------------------------------------------------------------
# 1. No truncation → pass-through, exactly one backend call
# ---------------------------------------------------------------------------


async def test_no_truncation_is_passthrough() -> None:
    inner = FakeInner([_resp("hello world", "stop", 10, 3)])
    out = await _heal(inner).generate(prompt="say hi")
    assert len(inner.calls) == 1
    assert inner.calls[0]["prompt"] == "say hi"
    assert out["choices"][0]["text"] == "hello world"
    assert out["choices"][0]["finish_reason"] == "stop"


# ---------------------------------------------------------------------------
# 2. Truncation → one continuation, text concatenated, usage summed
# ---------------------------------------------------------------------------


async def test_truncation_triggers_one_continuation() -> None:
    inner = FakeInner(
        [
            _resp("Hello, I will now explain", "length", 10, 6),
            _resp(" the full plan.", "stop", 25, 5),
        ]
    )
    out = await _heal(inner).generate(prompt="explain")

    assert len(inner.calls) == 2
    # The continuation prompt carries the partial text verbatim.
    assert "Hello, I will now explain" in inner.calls[1]["prompt"]
    assert "explain" in inner.calls[1]["prompt"]  # original task preserved
    # Same model + options on every call.
    assert inner.calls[1]["model"] == inner.calls[0]["model"]
    # Final text is partial + continuation.
    assert out["choices"][0]["text"] == "Hello, I will now explain the full plan."
    # Final finish_reason reflects the last (natural) completion.
    assert out["choices"][0]["finish_reason"] == "stop"
    # Usage summed across calls.
    assert out["usage"]["prompt_tokens"] == 35
    assert out["usage"]["completion_tokens"] == 11
    assert out["usage"]["total_tokens"] == 46


# ---------------------------------------------------------------------------
# 3. Continuation cap: max_continuations=2 → at most 3 backend calls
# ---------------------------------------------------------------------------


async def test_continuation_cap() -> None:
    # A backend that truncates forever (last response repeats).
    inner = FakeInner(
        [_resp("part-1", "length", 10, 4), _resp("part-2", "length", 10, 4)]
    )
    out = await _heal(inner, max_continuations=2).generate(prompt="go")
    assert len(inner.calls) == 3  # initial + 2 continuations, then give up
    # Still truncated at the cap → caller sees the honest "length".
    assert out["choices"][0]["finish_reason"] == "length"
    # All parts are preserved in order.
    assert out["choices"][0]["text"] == "part-1part-2part-2"


# ---------------------------------------------------------------------------
# 4. Truncated but produced nothing → no continuation (cannot progress)
# ---------------------------------------------------------------------------


async def test_truncated_empty_does_not_continue() -> None:
    inner = FakeInner([_resp("", "length", 10, 0)])
    out = await _heal(inner).generate(prompt="go")
    assert len(inner.calls) == 1
    assert out["choices"][0]["text"] == ""
    assert out["choices"][0]["finish_reason"] == "length"


# ---------------------------------------------------------------------------
# 5. Kill switch → pure pass-through even on truncation
# ---------------------------------------------------------------------------


async def test_kill_switch_disables_heal() -> None:
    inner = FakeInner([_resp("partial", "length", 10, 3)])
    out = await TruncationHealLLMAdapter(inner, enabled=False).generate(
        prompt="go"
    )
    assert len(inner.calls) == 1
    assert out["choices"][0]["finish_reason"] == "length"
    assert out["choices"][0]["text"] == "partial"


def test_kill_switch_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KOSMOS_TRUNCATION_HEAL", "0")
    adapter = TruncationHealLLMAdapter(FakeInner([]))
    assert adapter.enabled is False


def test_env_default_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KOSMOS_TRUNCATION_HEAL", raising=False)
    adapter = TruncationHealLLMAdapter(FakeInner([]))
    assert adapter.enabled is True


# ---------------------------------------------------------------------------
# 6. generate_text returns the healed concatenated text
# ---------------------------------------------------------------------------


async def test_generate_text_returns_healed_text() -> None:
    inner = FakeInner(
        [
            _resp("first half", "length", 10, 3),
            _resp("second half", "stop", 20, 3),
        ]
    )
    text = await _heal(inner).generate_text(prompt="go")
    assert text == "first halfsecond half"


# ---------------------------------------------------------------------------
# 7. generate_stream delegates untouched (no mid-stream healing)
# ---------------------------------------------------------------------------


async def test_generate_stream_delegates() -> None:
    class StreamInner(FakeInner):
        async def generate_stream(self, **kw):
            self.calls.append({"prompt": kw["prompt"], "stream": True})
            for chunk in ("a", "b"):
                yield chunk

    inner = StreamInner([])
    it = _heal(inner).generate_stream(prompt="go")
    chunks = [chunk async for chunk in it]
    assert chunks == ["a", "b"]
    assert inner.calls[0]["stream"] is True
    assert len(inner.calls) == 1


# ---------------------------------------------------------------------------
# 8. Non-generate methods delegate verbatim
# ---------------------------------------------------------------------------


async def test_non_generate_methods_delegate() -> None:
    inner = FakeInner([])
    adapter = _heal(inner)
    assert await adapter.embed(input="x") == {
        "embedded": True,
        "kw": {"input": "x", "model": None},
    }
    assert await adapter.list_models() == [{"id": "fake-1"}]
    assert await adapter.is_healthy() is True


# ---------------------------------------------------------------------------
# 9. LLMPort Protocol conformance at runtime (ADR-022 parity)
# ---------------------------------------------------------------------------


def test_satisfies_llmport() -> None:
    adapter = _heal(FakeInner([]))
    assert isinstance(adapter, LLMPort)


# ---------------------------------------------------------------------------
# 10. Backend exceptions propagate (heal never swallows errors)
# ---------------------------------------------------------------------------


async def test_inner_exception_propagates() -> None:
    class BoomInner(FakeInner):
        async def generate(self, **kw) -> dict:
            raise OSError("backend down")

    adapter = _heal(BoomInner([]))
    with pytest.raises(OSError, match="backend down"):
        await adapter.generate(prompt="go")


# ---------------------------------------------------------------------------
# 11. Missing finish_reason (non-llama.cpp backends) → no heal, pass-through
# ---------------------------------------------------------------------------


async def test_missing_finish_reason_is_passthrough() -> None:
    inner = FakeInner([{"choices": [{"text": "no fr"}]}])
    out = await _heal(inner).generate(prompt="go")
    assert len(inner.calls) == 1
    assert out["choices"][0]["text"] == "no fr"


# ---------------------------------------------------------------------------
# 12. Lane-introspection transparency (kernel /api/llm/status + /probe)
# ---------------------------------------------------------------------------


def test_lane_attributes_delegate_to_failover() -> None:
    """The heal is the outermost composite; /api/llm/status and
    /api/llm/probe read ``_primary`` / ``_fallback`` / ``active_backend``
    off ``registry.llm`` and must see through to the failover's lanes."""
    sentinel = object()

    class FakeFailover(FakeInner):
        _primary = sentinel
        _fallback = object()
        active_backend = "fallback"
        failover_count = 2

    inner = FakeFailover([])
    adapter = _heal(inner)
    assert adapter._primary is sentinel
    assert adapter._fallback is inner._fallback
    assert adapter.active_backend == "fallback"
    assert adapter.failover_count == 2


def test_lane_attributes_absent_on_bare_adapter() -> None:
    """When the inner is a bare adapter (no failover), lane attributes
    degrade to None / defaults — the pre-ADR-116 path stays intact."""
    adapter = _heal(FakeInner([]))
    assert adapter._primary is None
    assert adapter._fallback is None
    assert adapter.active_backend == "primary"
    assert adapter.failover_count == 0
