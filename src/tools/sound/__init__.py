"""Music, ambience, effects and speech from OpenAI Sound over the Codex OAuth login.

This package orders and keeps audio and never touches Discord: the native tool
layer (``src/discord/native_tools/sound.py``) posts the files.
"""

from __future__ import annotations

from .library import KEEP_DAYS, Clip, ClipLibrary, sweep_clips
from .openai_backend import OpenAISoundBackend, SoundError
from .service import Order, SoundStudio, file_name, sound_tools_available
from .voices import Voice, find_voices

__all__ = [
    "KEEP_DAYS",
    "Clip",
    "ClipLibrary",
    "OpenAISoundBackend",
    "Order",
    "SoundError",
    "SoundStudio",
    "Voice",
    "file_name",
    "find_voices",
    "sound_tools_available",
    "sweep_clips",
]
