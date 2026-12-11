"""Workflow chaining helpers for cron job execution."""
from __future__ import annotations

_MAX_PREVIOUS_OUTPUT_CHARS = 4000


def build_chained_prompt(previous_output: str, next_message: str, *, input_from_previous: bool) -> str:
    """Build the prompt for a chained job, optionally including previous output."""
    if not input_from_previous:
        return next_message

    truncated = previous_output[:_MAX_PREVIOUS_OUTPUT_CHARS]
    if len(previous_output) > _MAX_PREVIOUS_OUTPUT_CHARS:
        truncated += "\n...[truncated]"
    return f"[Previous step output]\n{truncated}\n\n[Your task]\n{next_message}"


def is_chain_failure(response: str | None) -> bool:
    """Check if a process_direct() response indicates a failure."""
    if response is None:
        return True
    return response.startswith("Error calling LLM:")
