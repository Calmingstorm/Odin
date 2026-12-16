"""Per-guild and per-channel response configuration.

Persisted to data/channel_config.json, hot-reloaded on API writes.
Resolution order: channel override > guild default > global config.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..odin_log import get_logger

log = get_logger("discord.channel_config")

_DEFAULT_ENTRY = {"enabled": True, "require_mention": None}
# Settings a guild default or a channel override may set.
_OVERRIDE_KEYS = (
    "enabled", "require_mention", "respond_to_bots", "live_updates", "auto_steer",
    "auto_steer_everyone",
)
# Switches read live by running turns or arriving messages: a failed write
# must leave them exactly as they were, even inside an existing entry.
_LIVE_KEYS = ("live_updates", "auto_steer", "auto_steer_everyone")


class ChannelConfigManager:
    def __init__(self, path: str = "./data/channel_config.json") -> None:
        self._path = Path(path)
        self._guild_defaults: dict[str, dict[str, Any]] = {}
        self._channel_overrides: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            data = json.loads(self._path.read_text())
            self._guild_defaults = data.get("guild_defaults", {})
            self._channel_overrides = data.get("channel_overrides", {})
            log.info(
                "Loaded channel config: %d guild defaults, %d channel overrides",
                len(self._guild_defaults), len(self._channel_overrides),
            )
        except Exception as e:
            log.error("Failed to load channel config: %s", e)

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "guild_defaults": self._guild_defaults,
            "channel_overrides": self._channel_overrides,
        }, indent=2))
        tmp.replace(self._path)

    def should_respond_to_bots(
        self,
        guild_id: str | None,
        channel_id: str,
        global_default: bool = False,
    ) -> bool:
        ch = self._channel_overrides.get(channel_id, {})
        if ch.get("respond_to_bots") is not None:
            return ch["respond_to_bots"]
        if guild_id:
            gd = self._guild_defaults.get(guild_id, {})
            if gd.get("respond_to_bots") is not None:
                return gd["respond_to_bots"]
        return global_default

    def is_enabled(
        self,
        guild_id: str | None,
        channel_id: str,
        global_default: bool = True,
    ) -> bool:
        ch = self._channel_overrides.get(channel_id, {})
        if "enabled" in ch:
            return ch["enabled"]
        if guild_id:
            gd = self._guild_defaults.get(guild_id, {})
            if "enabled" in gd:
                return gd["enabled"]
        return global_default

    def should_require_mention(
        self,
        guild_id: str | None,
        channel_id: str,
        global_default: bool = False,
    ) -> bool:
        ch = self._channel_overrides.get(channel_id, {})
        if ch.get("require_mention") is not None:
            return ch["require_mention"]
        if guild_id:
            gd = self._guild_defaults.get(guild_id, {})
            if gd.get("require_mention") is not None:
                return gd["require_mention"]
        return global_default

    def should_post_live_updates(
        self,
        guild_id: str | None,
        channel_id: str,
        global_default: bool = False,
    ) -> bool:
        """Discord live updates for this channel: channel override > guild
        default > global (DMs have no overrides, so they follow the global)."""
        if not guild_id:
            return global_default
        ch = self._channel_overrides.get(channel_id, {})
        if ch.get("live_updates") is not None:
            return bool(ch["live_updates"])
        gd = self._guild_defaults.get(guild_id, {})
        if gd.get("live_updates") is not None:
            return bool(gd["live_updates"])
        return global_default

    def should_auto_steer(
        self,
        guild_id: str | None,
        channel_id: str,
        global_default: bool = False,
    ) -> bool:
        """Auto-steer for this channel: channel override > guild default >
        global (DMs have no overrides, so they follow the global)."""
        if not guild_id:
            return global_default
        ch = self._channel_overrides.get(channel_id, {})
        if ch.get("auto_steer") is not None:
            return bool(ch["auto_steer"])
        gd = self._guild_defaults.get(guild_id, {})
        if gd.get("auto_steer") is not None:
            return bool(gd["auto_steer"])
        return global_default

    def should_auto_steer_everyone(
        self,
        guild_id: str | None,
        channel_id: str,
        global_default: bool = False,
    ) -> bool:
        """Auto-steer's "everyone" sub-setting for this channel: channel
        override > guild default > global. It matters only where auto-steer
        itself is on (DMs have one person)."""
        if not guild_id:
            return global_default
        ch = self._channel_overrides.get(channel_id, {})
        if ch.get("auto_steer_everyone") is not None:
            return bool(ch["auto_steer_everyone"])
        gd = self._guild_defaults.get(guild_id, {})
        if gd.get("auto_steer_everyone") is not None:
            return bool(gd["auto_steer_everyone"])
        return global_default

    def _save_override(
        self, entries: dict[str, dict[str, Any]], key: str, changes: dict[str, Any], *, clear: bool
    ) -> dict[str, Any]:
        previous = entries.get(key)
        # The live switches are read directly by running turns and arriving
        # messages. A failed enable, disable or clear must not change them,
        # even on an existing entry.
        changes_live = any(changes.get(k) is not None for k in _LIVE_KEYS) or (
            clear and previous is not None and any(k in previous for k in _LIVE_KEYS)
        )
        current = previous if previous is not None else {}
        if changes_live:
            current = current.copy()
        for k in _OVERRIDE_KEYS:
            if changes.get(k) is not None:
                current[k] = changes[k]
        if clear:
            entries.pop(key, None)
        else:
            entries[key] = current
        try:
            self._save()
        except Exception:
            if changes_live:
                if previous is None:
                    entries.pop(key, None)
                else:
                    entries[key] = previous
            raise
        return {} if clear else current

    def set_guild_config(self, guild_id: str, **kwargs: Any) -> dict[str, Any]:
        return self._save_override(self._guild_defaults, guild_id, kwargs, clear=False)

    def set_channel_config(self, channel_id: str, **kwargs: Any) -> dict[str, Any]:
        return self._save_override(
            self._channel_overrides, channel_id, kwargs, clear=bool(kwargs.get("clear"))
        )

    def get_guild_config(self, guild_id: str) -> dict[str, Any]:
        return self._guild_defaults.get(guild_id, {})

    def get_channel_config(self, channel_id: str) -> dict[str, Any]:
        return self._channel_overrides.get(channel_id, {})

    def get_all(self) -> dict[str, Any]:
        return {
            "guild_defaults": dict(self._guild_defaults),
            "channel_overrides": dict(self._channel_overrides),
        }
