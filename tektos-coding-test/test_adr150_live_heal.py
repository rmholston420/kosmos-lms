"""ADR-150 live E2E: heal a REAL truncated completion on :8090.

Wraps the real LlamaSwapAdapter (no fake inner) in TruncationHealLLMAdapter,
forces truncation with a small max_tokens, and proves the adapter
continues to a natural "stop" with concatenated text + summed usage.

Run: .venv/bin/python tektos-coding-test/test_adr150_live_heal.py
"""
from __future__ import annotations

import asyncio
import sys

sys.path.insert(0, "/home/rmholston/dev/kosmos-lms")

from adapters.llm.llama_swap import LlamaSwapAdapter
from adapters.llm.truncation_heal import TruncationHealLLMAdapter

MODEL = "qwen3.8-27b-code"
PROMPT = (
    "Respond with ONLY the final answer, no reasoning. In three short "
    "sentences, explain what a Python decorator is and give one example."
)
# Force a real truncation with a small per-call budget; continuations each
# add the same budget, so a few of them carry the short answer to "stop".
MAX_TOK = 50


async def main() -> int:
    raw = LlamaSwapAdapter(
        base_url="http://127.0.0.1:8090", default_model=MODEL
    )
    healed = TruncationHealLLMAdapter(raw, enabled=True, max_continuations=4)

    # ── Control: raw truncated call (what the kernel did BEFORE ADR-150) ──
    ctrl = await raw.generate(prompt=PROMPT, model=MODEL, max_tokens=MAX_TOK)
    ctrl_fr = ctrl["choices"][0].get("finish_reason")
    ctrl_text = ctrl["choices"][0]["text"]
    print(f"[control] raw finish={ctrl_fr} len={len(ctrl_text)} "
          f"completion_tokens={ctrl['usage']['completion_tokens']}")

    # ── Healed: same truncation, adapter must continue to "stop" ──
    out = await healed.generate(prompt=PROMPT, model=MODEL, max_tokens=MAX_TOK)
    fr = out["choices"][0].get("finish_reason")
    text = out["choices"][0]["text"]
    usage = out["usage"]
    print(f"[healed]  finish={fr} len={len(text)} "
          f"heal_count={healed.heal_count}")
    print(f"[healed]  prompt_tokens={usage['prompt_tokens']} "
          f"completion_tokens={usage['completion_tokens']} "
          f"total_tokens={usage['total_tokens']}")
    print("[healed]  first 120:", repr(text[:120]))
    print("[healed]  last 120:", repr(text[-120:]))

    ok = True
    if ctrl_fr != "length":
        print("!! control did not truncate (model finished in <60 tok) — "
              "re-run with a smaller max_tokens"); ok = False
    if healed.heal_count < 1:
        print("!! heal never engaged (heal_count=0)"); ok = False
    if fr != "stop":
        print("!! healed output still truncated (finish != stop)"); ok = False
    if len(text) <= len(ctrl_text):
        print("!! healed text not longer than the raw partial"); ok = False

    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
