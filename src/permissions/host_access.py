from __future__ import annotations

import asyncio
import contextvars
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..json_store import StoreCorruptError, load_json_store, load_json_store_safe
from ..odin_log import get_logger
from .persistence import write_private_atomic

log = get_logger("host_access")


def needs_default_host(tool_name: str, payload: dict) -> bool:
    if tool_name == "validate_action":
        return not str(payload.get("default_host") or "").strip() and any(
            isinstance(check, dict) and not str(check.get("host") or "").strip()
            for check in payload.get("checks") or []
        )
    return tool_name in {"run_command", "run_script"} and not payload.get("host")


def scheduled_default_host(tool_name: str, default: str, allowed: list[str]) -> str:
    """Match chat validation's localhost fallback only when no host was pinned."""
    if default:
        if default not in allowed:
            raise ValueError("The scheduled default host is no longer allowed.")
        return default
    if tool_name != "validate_action":
        raise ValueError("This schedule has no default host. Specify a host explicitly.")
    if "localhost" not in allowed:
        raise ValueError("Unknown or disallowed host: localhost")
    return "localhost"


@dataclass(frozen=True)
class ScheduledHostScope:
    """A live ceiling inherited by every step and child of a web schedule."""

    allowed: Callable[[], list[str]]
    default: str

    @staticmethod
    def current() -> ScheduledHostScope | None:
        scope = _request_host_scope.get()
        return scope if isinstance(scope, ScheduledHostScope) else None


_request_host_scope: contextvars.ContextVar[list[str] | ScheduledHostScope | None] = (
    contextvars.ContextVar("_request_host_scope", default=None)
)
_request_default_host: contextvars.ContextVar[str] = contextvars.ContextVar(
    "_request_default_host",
    default="",
)


def resolve_default_host(access, user_id: str, configured: str) -> str:
    """Prefer request/user policy; never substitute another host for a pinned one."""
    default = access.get_default_host(user_id)
    if default or ScheduledHostScope.current() is not None:
        return default
    return configured if configured and access.is_host_allowed(user_id, configured) else ""


def _validate_host_access(data: dict) -> None:
    default_policy = data.get("default_policy", {})
    users = data.get("users", {})
    if not isinstance(default_policy, dict) or not isinstance(users, dict):
        raise StoreCorruptError(
            "host_access.json default_policy and users must be objects"
        )
    for label, entry in [("default_policy", default_policy), *users.items()]:
        if not isinstance(label, str) or not isinstance(entry, dict):
            raise StoreCorruptError("host_access.json entries must be objects")
        allowed = entry.get("allowed_hosts")
        if allowed is not None and (
            not isinstance(allowed, list)
            or not all(isinstance(host, str) for host in allowed)
        ):
            raise StoreCorruptError(
                f"host_access.json {label!r} allowed_hosts must be null or a string list"
            )
        if not isinstance(entry.get("default_host", ""), str):
            raise StoreCorruptError(
                f"host_access.json {label!r} default_host must be a string"
            )


class HostAccessEntry:
    __slots__ = ("allowed_hosts", "default_host")

    def __init__(self, allowed_hosts: list[str] | None = None, default_host: str = "") -> None:
        # None = unset (inherit all), [] = explicit deny-all, [...] = whitelist
        self.allowed_hosts: list[str] | None = allowed_hosts
        self.default_host: str = default_host

    def to_dict(self) -> dict:
        return {"allowed_hosts": self.allowed_hosts, "default_host": self.default_host}

    @classmethod
    def from_dict(cls, data: dict) -> HostAccessEntry:
        raw = data.get("allowed_hosts")
        # Distinguish missing/null (None = allow all) from empty list ([] = deny all)
        allowed = raw if isinstance(raw, list) else None
        return cls(
            allowed_hosts=allowed,
            default_host=data.get("default_host", ""),
        )


class HostAccessManager:
    """Per-user host access control with defaults and persistence."""

    def __init__(
        self,
        path: str = "./data/host_access.json",
        available_hosts: list[str] | None = None,
        available_hosts_provider: Callable[[], list[str] | tuple[str, ...]] | None = None,
    ) -> None:
        self._path = Path(path)
        self._lock = asyncio.Lock()
        self._users: dict[str, HostAccessEntry] = {}
        self._default_policy = HostAccessEntry()
        self._store_corrupt = False
        self._available_hosts: list[str] = available_hosts or []
        self._available_hosts_provider = available_hosts_provider
        self._load()

    def _load(self) -> None:
        data, ok = load_json_store_safe(
            self._path,
            validate=_validate_host_access,
            what="host access policy",
        )
        if not ok:
            self._users = {}
            self._default_policy = HostAccessEntry([], "")
            self._store_corrupt = True
            return
        self._users, self._default_policy = self._decode(data)
        self._store_corrupt = False

    @staticmethod
    def _decode(data: dict) -> tuple[dict[str, HostAccessEntry], HostAccessEntry]:
        default = HostAccessEntry.from_dict(data.get("default_policy", {}))
        users = {
            uid: HostAccessEntry.from_dict(entry)
            for uid, entry in data.get("users", {}).items()
        }
        return users, default

    def _load_for_write(self) -> tuple[dict[str, HostAccessEntry], HostAccessEntry]:
        data = load_json_store(self._path, validate=_validate_host_access)
        return self._decode(data)

    def _save(
        self,
        users: dict[str, HostAccessEntry] | None = None,
        default_policy: HostAccessEntry | None = None,
    ) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "default_policy": (
                self._default_policy if default_policy is None else default_policy
            ).to_dict(),
            "users": {
                uid: entry.to_dict()
                for uid, entry in (self._users if users is None else users).items()
            },
        }
        self.durability_degraded = not write_private_atomic(self._path, json.dumps(data, indent=2))

    @property
    def available_hosts(self) -> list[str]:
        if self._available_hosts_provider is not None:
            return list(self._available_hosts_provider())
        return list(self._available_hosts)

    def set_available_hosts(self, hosts: list[str]) -> None:
        self._available_hosts = list(hosts)

    def _available(self) -> list[str]:
        """One runtime inventory read for an authorization decision."""
        return self.available_hosts

    @property
    def default_policy(self) -> HostAccessEntry:
        return self._default_policy

    def get_entry(self, user_id: str) -> HostAccessEntry:
        return self._users.get(user_id, self._default_policy)

    @staticmethod
    def set_request_host_scope(allowed_hosts: list[str] | ScheduledHostScope) -> contextvars.Token:
        """Set a request-scoped host scope (concurrency-safe via contextvars)."""
        return _request_host_scope.set(allowed_hosts)

    @staticmethod
    def reset_request_host_scope(token: contextvars.Token) -> None:
        """Reset the request-scoped host scope."""
        _request_host_scope.reset(token)

    @staticmethod
    def set_request_default_host(default_host: str) -> contextvars.Token:
        return _request_default_host.set(default_host or "")

    @staticmethod
    def reset_request_default_host(token: contextvars.Token) -> None:
        _request_default_host.reset(token)

    def get_allowed_hosts(self, user_id: str) -> list[str]:
        if self._store_corrupt:
            return []
        available = self._available()
        scope = _request_host_scope.get()
        if isinstance(scope, ScheduledHostScope):
            scope = scope.allowed()
        has_own_entry = user_id in self._users
        if scope is not None and not has_own_entry:
            return [h for h in scope if h in available]
        entry = self.get_entry(user_id)
        if entry.allowed_hosts is None:
            base = list(available)
        else:
            base = [h for h in entry.allowed_hosts if h in available]
        if scope is not None:
            base = [h for h in base if h in scope]
        return base

    def get_default_host(self, user_id: str) -> str:
        if self._store_corrupt:
            return ""
        available = self._available()
        scope = _request_host_scope.get()
        if isinstance(scope, ScheduledHostScope):
            return scope.default if scope.default in self.get_allowed_hosts(user_id) else ""
        request_default = _request_default_host.get()
        if request_default and request_default in available:
            effective = self.get_allowed_hosts(user_id)
            if request_default in effective:
                return request_default
        has_own_entry = user_id in self._users
        if scope is not None and not has_own_entry:
            valid = [h for h in scope if h in available]
            return request_default if request_default in valid else ""
        entry = self.get_entry(user_id)
        if entry.default_host and entry.default_host in available:
            if scope is None or entry.default_host in scope:
                return entry.default_host
        return ""

    def is_host_allowed(self, user_id: str, host: str) -> bool:
        """Use the exact effective-list authority consumed by prompt rendering."""
        return host in self.get_allowed_hosts(user_id)

    def has_user_entry(self, user_id: str) -> bool:
        return user_id in self._users

    def list_users(self) -> dict[str, dict]:
        result = {}
        for uid, entry in self._users.items():
            result[uid] = entry.to_dict()
        return result

    async def set_user(
        self,
        user_id: str,
        allowed_hosts: list[str] | None,
        default_host: str,
    ) -> None:
        async with self._lock:
            current_users, current_default = self._load_for_write()
            available = self._available()
            if allowed_hosts is None:
                valid_hosts = None
            else:
                valid_hosts = [h for h in allowed_hosts if h in available]
            if default_host and (valid_hosts is None or default_host not in valid_hosts):
                if valid_hosts is None:
                    pass  # allow-all, any default is fine if it's a real host
                elif valid_hosts:
                    default_host = valid_hosts[0]
                else:
                    default_host = ""
            if default_host and default_host not in available:
                default_host = ""
            candidate = dict(current_users)
            candidate[user_id] = HostAccessEntry(
                allowed_hosts=valid_hosts,
                default_host=default_host,
            )
            self._save(users=candidate, default_policy=current_default)
            self._users = candidate
            self._default_policy = current_default
            self._store_corrupt = False
            log.info(
                "Host access updated for user %s: hosts=%s, default=%s",
                user_id,
                valid_hosts,
                default_host,
            )

    async def delete_user(self, user_id: str) -> bool:
        return await self.delete_user_entry(user_id) is not None

    async def delete_user_entry(self, user_id: str) -> HostAccessEntry | None:
        """Remove an override and return its committed previous value for audit.

        Capture under the write lock, from the persisted store, rather than a
        potentially stale pre-delete snapshot in an API handler.
        """
        async with self._lock:
            current_users, current_default = self._load_for_write()
            if user_id in current_users:
                candidate = dict(current_users)
                previous = candidate.pop(user_id)
                self._save(users=candidate, default_policy=current_default)
                self._users = candidate
                self._default_policy = current_default
                self._store_corrupt = False
                log.info("Host access override removed for user %s", user_id)
                return previous
            self._users = current_users
            self._default_policy = current_default
            self._store_corrupt = False
        return None

    async def set_default_policy(self, allowed_hosts: list[str] | None, default_host: str) -> None:
        async with self._lock:
            current_users, _current_default = self._load_for_write()
            available = self._available()
            if allowed_hosts is None:
                valid_hosts = None
            else:
                valid_hosts = [h for h in allowed_hosts if h in available]
            if default_host and default_host not in available:
                default_host = ""
            if default_host and valid_hosts is not None and default_host not in valid_hosts:
                default_host = valid_hosts[0] if valid_hosts else ""
            candidate = HostAccessEntry(
                allowed_hosts=valid_hosts,
                default_host=default_host,
            )
            self._save(users=current_users, default_policy=candidate)
            self._users = current_users
            self._default_policy = candidate
            self._store_corrupt = False
            log.info(
                "Default host access policy updated: hosts=%s, default=%s",
                valid_hosts,
                default_host,
            )
