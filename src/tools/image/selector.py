"""Native image generation + the structural availability check used for visibility.

Availability is STRUCTURAL (config + Codex authentication) so the tool definition does
not appear/disappear on transient health (a cooling-down account or open
breaker). A login can change without a config save or registry rebuild.
"""

from __future__ import annotations

from collections.abc import Callable

from .base import ImageBackendUnavailableError, ImageResult


def image_tool_available(config, *, logged_in: bool = False) -> bool:
    """Native image generation rides Codex auth, not the chat provider."""
    oc = getattr(config, "openai_codex", None)
    return bool(
        oc
        and getattr(oc, "enabled", False)
        and logged_in
        and config.image.openai.enabled
    )


class ImageBackendSelector:
    def __init__(self, *, get_config: Callable, openai_backend) -> None:
        self.get_config = get_config
        self.openai = openai_backend  # OpenAIImageBackend | None

    def tool_available(self, config=None) -> bool:
        return image_tool_available(
            config or self.get_config(),
            logged_in=self.openai is not None and self.openai.is_configured(),
        )

    async def generate(self, *, prompt: str) -> ImageResult:
        if not self.tool_available():
            raise ImageBackendUnavailableError(
                "Native OpenAI image generation requires enabled, authenticated Codex "
                "image configuration"
            )
        res = await self.openai.generate(prompt=prompt)
        res.route = "auto_native"
        return res
