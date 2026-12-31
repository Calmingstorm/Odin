"""Short background jobs budget visible text, not hidden reasoning."""

from .context_budget import DEFAULT_DENSITY_MILLI
from .context_compressor import estimate_message_chars

# Smaller reserves still cut off reasoning on long chat summaries.
_REASONING_ALLOWANCE = 24_576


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
        # Only the extra allowance is optional. A conservative prompt estimate
        # must never take away the text budget these jobs already requested.
        return max(int(self), limit)
