"""Short background jobs budget visible text, not hidden reasoning."""

from .context_budget import DEFAULT_DENSITY_MILLI
from .context_compressor import estimate_message_chars
from .cost_tracker import CHARS_PER_TOKEN

_REASONING_ALLOWANCE = 8192


class VisibleTokens(int):
    """Distinguish a job's text target from a hard max_tokens (including probes).

    Carry the target unchanged through routing and fallback. Only transports
    charging reasoning against output expand it, using the model actually sent.
    """

    def request_limit(self, messages: list[dict], output: int, window: int | None) -> int:
        limit = min(self + _REASONING_ALLOWANCE, output)
        if window:
            # Converted text-only messages already include the system prompt.
            # No tools or large fixed tool-loop envelope on this route.
            chars = estimate_message_chars(messages)
            prompt = -(-chars * 1000 // DEFAULT_DENSITY_MILLI) + 8 * (len(messages) + 1)
            limit = min(limit, window - prompt)
        return max(1, limit)

    def bound_prose(self, text: str) -> str:
        """Bound a scrubbed post, never a JSON document or accounting data."""
        size = self * CHARS_PER_TOKEN
        return text if len(text) <= size else text[:size - 1].rstrip() + "…"
