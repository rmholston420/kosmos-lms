"""TruncationHealLLMAdapter — continuation retry on output-token-limit
truncation (ADR-150)."""

from adapters.llm.truncation_heal.adapter import TruncationHealLLMAdapter

__all__ = ["TruncationHealLLMAdapter"]
