from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import secrets
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import TypeAlias
from weakref import ref

from ..config.persistence import config_transaction
from ..config.schema import ApiTokenIdentity
from ..odin_log import get_logger
from ..web.bootstrap_policy import CredentialInventory
from .persistence import write_private_atomic

log = get_logger("token_manager")


class TokenHostConflictError(ValueError):
    """An update would leave a token's default host outside its allowed hosts."""


_StoreSignature: TypeAlias = tuple[int, ...] | None
_VALID_TIERS = frozenset(("admin", "user", "guest"))
_VALID_STATUSES = frozenset(("missing", "valid", "malformed", "unreadable"))


def _hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


class _StoredToken:
    __slots__ = ("token_hash", "token_prefix", "identity", "generation")

    def __init__(self, token_hash: str, token_prefix: str, identity: ApiTokenIdentity,
                 generation: str = "") -> None:
        self.token_hash = token_hash
        self.token_prefix = token_prefix
        self.identity = identity
        self.generation = generation


class _IdentityIssuer:
    """Track exact detached identities without trusting caller-supplied fields.

    Weak references keep this bounded by live identities (normally sessions),
    not by the number of auth checks. Copies never inherit issuance authority.
    """

    def __init__(self) -> None:
        self._issued: dict[int, tuple[ref, _StoredToken]] = {}

    def issue(self, entry: _StoredToken) -> ApiTokenIdentity:
        identity = entry.identity.model_copy(deep=True)
        key = id(identity)
        self._issued[key] = (ref(identity, lambda _: self._issued.pop(key, None)), entry)
        return identity

    def matches(self, identity: ApiTokenIdentity, entry: _StoredToken | None) -> bool:
        issued = self._issued.get(id(identity))
        return bool(
            issued is not None
            and issued[0]() is identity
            and issued[1] is entry
            and identity == entry.identity
        )


@dataclass(frozen=True)
class TokenAuthSnapshot:
    """One coherent auth decision; methods never refresh the backing file.

    Returned identities are detached so a session cannot mutate later auth.
    """

    credential_store_status: str
    credential_store_auth_required: bool
    _entries: tuple[_StoredToken, ...]
    _issuer: _IdentityIssuer

    @property
    def credential_inventory(self) -> CredentialInventory:
        return CredentialInventory(dynamic_usable=len(self._entries))

    @property
    def dynamic_auth_required(self) -> bool:
        return bool(self._entries)

    def resolve(self, raw_token: str) -> ApiTokenIdentity | None:
        if not raw_token:
            return None
        incoming_hash = _hash_token(raw_token)
        for entry in self._entries:
            try:
                matches = hmac.compare_digest(entry.token_hash, incoming_hash)
            except TypeError:
                # Legacy readers retained arbitrary truthy hash values. Keep
                # compatible entries without letting one unusable hash prevent
                # later valid credentials from authenticating.
                continue
            if matches:
                return self._issuer.issue(entry)
        return None

    def get(self, user_id: str) -> ApiTokenIdentity | None:
        for entry in self._entries:
            if entry.identity.user_id == user_id:
                return self._issuer.issue(entry)
        return None

    def identity_is_current(self, identity: ApiTokenIdentity) -> bool:
        if self.credential_store_auth_required or identity is None:
            return False
        entry = next((entry for entry in self._entries
                      if entry.identity.user_id == identity.user_id), None)
        return self._issuer.matches(identity, entry)

    @staticmethod
    def _fingerprint(entry: _StoredToken) -> str:
        """Bind restoration to both the credential and exact issuing policy."""
        payload = json.dumps(
            [entry.token_hash, entry.identity.model_dump(mode="json")],
            sort_keys=True, separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode()).hexdigest()

    def issuer_fingerprint(self, identity: ApiTokenIdentity) -> str | None:
        if not self.identity_is_current(identity):
            return None
        entry = next(e for e in self._entries if e.identity.user_id == identity.user_id)
        return self._fingerprint(entry)

    def schedule_generation(self, identity: ApiTokenIdentity) -> str | None:
        """A new account gets a new generation. Regenerating its key does not."""
        if not self.identity_is_current(identity):
            return None
        entry = next(e for e in self._entries if e.identity.user_id == identity.user_id)
        return entry.generation

    def restore_identity(self, user_id: str, fingerprint: str) -> ApiTokenIdentity | None:
        if self.credential_store_auth_required:
            return None
        for entry in self._entries:
            if entry.identity.user_id == user_id and hmac.compare_digest(
                self._fingerprint(entry), fingerprint,
            ):
                return self._issuer.issue(entry)
        return None


class ApiTokenManager:
    """Dynamic API token management with hashed storage and HMAC-safe lookup."""

    def __init__(self, path: str = "./data/api_tokens.json") -> None:
        self._path = Path(path)
        self._lock = asyncio.Lock()
        self._tokens: dict[str, _StoredToken] = {}
        self._raw_entries: list[object] = []
        self._valid_positions: dict[str, list[int]] = {}
        self._invalid_entries: list[dict[str, object]] = []
        self._identity_issuer = _IdentityIssuer()
        self._store_status = "missing"
        self._store_signature: _StoreSignature = None
        self._last_credential_guard = None
        # External edits may revoke credentials, but may never opt a live
        # listener back into anonymous development mode.
        self._protection_required = False
        self._refresh_store(force=True)

    @staticmethod
    def _signature(info: os.stat_result) -> _StoreSignature:
        return (
            info.st_dev,
            info.st_ino,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
            info.st_uid,
            info.st_gid,
            info.st_mode,
        )

    def _stat_signature(self) -> _StoreSignature:
        """Return a cheap change signature without reading token contents."""
        try:
            info = self._path.stat()
        except FileNotFoundError:
            return None
        return self._signature(info)

    def _read_store(self, signature: _StoreSignature) -> str:
        """Read a stable regular file through legacy-compatible paths/modes.

        O_NONBLOCK prevents FIFO/device substitution from hanging auth. Hash
        stores historically may be symlinks or 0644; reader hardening must not
        make credentials that v3.98.0 loaded disappear during an upgrade.
        """
        fd = os.open(self._path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or self._signature(info) != signature:
                raise OSError("unsafe API token store")
            with os.fdopen(fd, "r", encoding="utf-8") as stream:
                fd = -1
                contents = stream.read()
                if self._signature(os.fstat(stream.fileno())) != signature:
                    raise OSError("token store changed during read")
            if self._stat_signature() != signature:
                raise OSError("token store replaced during read")
            return contents
        finally:
            if fd >= 0:
                os.close(fd)

    def _invalidate_store(self, status: str, signature: _StoreSignature = None) -> None:
        """Atomically make a bad external store unusable to all callers."""
        if status not in _VALID_STATUSES:
            raise ValueError("invalid token store status")
        self._tokens = {}
        self._raw_entries = []
        self._valid_positions = {}
        self._invalid_entries = []
        self._store_status = status
        self._store_signature = signature
        self._protection_required = True

    @staticmethod
    def _parse_store(
        data: object,
    ) -> tuple[dict[str, _StoredToken], dict[str, list[int]], list[dict[str, object]]]:
        """Load every entry accepted by v3.98.0 and isolate invalid entries."""
        if not isinstance(data, list):
            raise ValueError("token store root must be a list")

        parsed: dict[str, _StoredToken] = {}
        positions: dict[str, list[int]] = {}
        invalid: list[dict[str, object]] = []
        for index, entry in enumerate(data):
            reason = "invalid token entry"
            try:
                if not isinstance(entry, dict):
                    reason = "entry is not an object"
                    continue
                user_id = entry.get("user_id", "")
                token_hash = entry.get("token_hash", "")
                token_prefix = entry.get("token_prefix", "")
                if not user_id or not token_hash:
                    reason = "missing user_id or token_hash"
                    continue
                tier = entry.get("tier", "admin")
                if tier not in _VALID_TIERS:
                    reason = "invalid tier"
                    continue
                allowed_tools = entry.get("allowed_tools", [])
                if not isinstance(allowed_tools, list) or not all(
                    isinstance(tool, str) for tool in allowed_tools
                ):
                    reason = "allowed_tools must be a list of strings"
                    continue
                raw_hosts = entry.get("allowed_hosts")
                if raw_hosts is None:
                    allowed_hosts = None
                elif isinstance(raw_hosts, list) and all(
                    isinstance(host, str) for host in raw_hosts
                ):
                    allowed_hosts = raw_hosts
                else:
                    reason = "allowed_hosts must be a list of strings or null"
                    continue
                identity = ApiTokenIdentity(
                    token="",
                    user_id=user_id,
                    username=str(entry.get("username", "API")),
                    tier=tier,
                    label=str(entry.get("label", "")),
                    allowed_tools=allowed_tools,
                    allowed_hosts=allowed_hosts,
                    default_host=str(entry.get("default_host", "")),
                )
                if user_id in positions:
                    invalid.append(
                        {
                            "index": positions[user_id][-1],
                            "reason": "duplicate user_id (shadowed)",
                            "user_id": user_id,
                        }
                    )
                parsed[user_id] = _StoredToken(token_hash, token_prefix, identity,
                                               entry.get("account_generation", ""))
                positions.setdefault(user_id, []).append(index)
                reason = ""
            except Exception:
                reason = "invalid token identity fields"
            finally:
                if reason:
                    # Expose only string user IDs, never hashes, prefixes or arbitrary row contents.
                    safe_item = {"index": index, "reason": reason}
                    if isinstance(entry, dict) and isinstance(entry.get("user_id"), str):
                        safe_item["user_id"] = entry["user_id"]
                    invalid.append(safe_item)
        if data and not parsed:
            raise ValueError("token store has no valid entries")
        return parsed, positions, invalid

    def _refresh_store(self, *, force: bool = False) -> None:
        """Reload only after an external store change and fail closed on error."""
        try:
            signature = self._stat_signature()
        except OSError:
            self._invalidate_store("unreadable")
            log.warning("API token store is unavailable")
            return
        if not force and signature == self._store_signature:
            return
        if signature is None:
            if self._store_status != "missing":
                self._invalidate_store("unreadable")
                log.warning("Previously observed API token store is missing")
                return
            self._tokens = {}
            self._raw_entries = []
            self._valid_positions = {}
            self._invalid_entries = []
            self._store_status = "missing"
            self._store_signature = None
            return
        try:
            raw_entries = json.loads(self._read_store(signature))
            parsed, positions, invalid = self._parse_store(raw_entries)
            # A non-atomic external writer may have changed the file while it
            # was read. Do not authenticate against an uncertain snapshot.
            if self._stat_signature() != signature:
                raise OSError("token store changed during read")
        except json.JSONDecodeError:
            self._invalidate_store("malformed", signature)
            log.warning("API token store is malformed")
            return
        except OSError:
            self._invalidate_store("unreadable", signature)
            log.warning("API token store is unavailable")
            return
        except (TypeError, ValueError):
            self._invalidate_store("malformed", signature)
            log.warning("API token store is malformed")
            return
        # Issuance is bound to exact entry objects. Keep that authority only for
        # entries unchanged by this verified refresh, rather than revoking every
        # session whenever an unrelated token is saved or externally edited.
        # Changed/deleted entries are never reused, even if a later refresh
        # restores their old content; old identities remain irreversibly fenced.
        for user_id, entry in parsed.items():
            previous = self._tokens.get(user_id)
            if (
                previous is not None
                and previous.token_hash == entry.token_hash
                and previous.token_prefix == entry.token_prefix
                and previous.generation == entry.generation
                and previous.identity == entry.identity
            ):
                parsed[user_id] = previous
        self._tokens = parsed
        self._raw_entries = raw_entries
        self._valid_positions = positions
        self._invalid_entries = invalid
        self._store_status = "valid"
        self._store_signature = signature
        if invalid:
            log.warning(
                "API token store contains %d unusable entry/entries; "
                "retained on writes (see Tokens page)",
                len(invalid),
            )
        if parsed:
            self._protection_required = True

    def _require_writable_store(self) -> None:
        self._refresh_store()
        if self._store_status in {"malformed", "unreadable"}:
            raise RuntimeError("API token store must be repaired before credentials can change")

    def _save(
        self,
        candidate: dict[str, _StoredToken] | None = None,
        *,
        allow_empty: bool = False,
        expected_signature: _StoreSignature = None,
    ) -> bool:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        data = list(self._raw_entries)
        desired = self._tokens if candidate is None else candidate
        removed = {
            index
            for user_id, indices in self._valid_positions.items()
            for index in indices
            if user_id not in desired
        }
        data = [row for index, row in enumerate(data) if index not in removed]
        for user_id, st in desired.items():
            if st.identity.tier not in ("admin", "user", "guest"):
                raise ValueError("Invalid token tier")
            d = st.identity.model_dump()
            del d["token"]
            d["token_hash"] = st.token_hash
            d["token_prefix"] = st.token_prefix
            if st.generation:
                d["account_generation"] = st.generation
            if (
                user_id in self._valid_positions
                and self._valid_positions[user_id][-1] not in removed
            ):
                index = self._valid_positions[user_id][-1]
                data[index - sum(i < index for i in removed)] = d
            else:
                data.append(d)
        # A last-credential guard may await. Do not resurrect credentials
        # revoked by an external writer while that guard ran.
        expected = self._store_signature if expected_signature is None else expected_signature
        if self._stat_signature() != expected:
            self._refresh_store(force=True)
            raise RuntimeError("API token store changed before credential publication")
        self.durability_degraded = not write_private_atomic(self._path, json.dumps(data, indent=2))
        if data:
            self._protection_required = True
        # Never pair our candidate with a separately observed writer's inode.
        # Publish ONLY a complete safe read, not the stale local candidate.
        self._refresh_store(force=True)
        if self._store_status != "valid" or self._raw_entries != data:
            raise RuntimeError("API token store changed during credential publication")
        if not self._tokens and allow_empty:
            self._protection_required = False
        if self.durability_degraded:
            log.error("API token store durability is degraded after publishing credentials")
        # False means replacement committed but its directory fsync failed.
        # This is degraded durability, not a rollback.
        return not self.durability_degraded

    @property
    def credential_inventory(self) -> CredentialInventory:
        """Validated non-secret dynamic count. Bad stores count as zero."""
        return self.auth_snapshot().credential_inventory

    @property
    def credential_store_status(self) -> str:
        """Current non-secret store state for authentication policy."""
        return self.auth_snapshot().credential_store_status

    @property
    def credential_store_auth_required(self) -> bool:
        """Whether corrupt or externally emptied state requires recovery."""
        return self.auth_snapshot().credential_store_auth_required

    @property
    def dynamic_auth_required(self) -> bool:
        """Whether this validated dynamic store has usable credentials."""
        return self.auth_snapshot().dynamic_auth_required

    def auth_snapshot(self) -> TokenAuthSnapshot:
        self._refresh_store()
        entries = tuple(self._tokens.values()) if self._store_status == "valid" else ()
        return TokenAuthSnapshot(
            self._store_status,
            self._store_status in {"malformed", "unreadable"}
            or (self._protection_required and not entries),
            entries,
            self._identity_issuer,
        )

    def identity_is_current(self, identity: ApiTokenIdentity) -> bool:
        """Revalidate exact issued identity and its unchanged credential entry.

        A field-equal forgery, another manager's identity, or an identity issued
        for a changed/deleted entry cannot bind a browser to the current credential.
        """
        self._refresh_store()
        return self._identity_issuer.matches(identity, self._tokens.get(identity.user_id))

    def set_last_credential_guard(self, guard) -> None:
        self._last_credential_guard = guard

    async def _may_publish_candidate(self, candidate: dict[str, _StoredToken]) -> bool:
        if self._last_credential_guard is None:
            return True
        result = self._last_credential_guard(CredentialInventory(dynamic_usable=len(candidate)))
        if hasattr(result, "__await__"):
            result = await result
        if type(result) is not bool:
            raise TypeError("last credential guard must return bool")
        return result

    def resolve(self, raw_token: str) -> ApiTokenIdentity | None:
        """HMAC-safe lookup by hashing the incoming token and comparing."""
        return self.auth_snapshot().resolve(raw_token)

    def list_tokens(self) -> list[dict]:
        """Return all tokens with masked prefix for display."""
        self._refresh_store()
        if self._store_status != "valid":
            return []
        result = []
        for st in self._tokens.values():
            d = st.identity.model_dump()
            d["token"] = st.token_prefix + "..."
            d["source"] = "dynamic"
            result.append(d)
        return result

    def invalid_entries(self) -> list[dict[str, object]]:
        """Non-secret location/reason for entries excluded from authentication."""
        self._refresh_store()
        return [dict(item) for item in self._invalid_entries]

    async def remove_unusable_entry(
        self, index: int, expected_reason: str, expected_user_id: str | None = None
    ) -> bool:
        """Explicitly remove one diagnosed raw row without changing other rows."""
        async with config_transaction(), self._lock:
            self._require_writable_store()
            if not isinstance(index, int) or index < 0:
                return False
            if index >= len(self._raw_entries):
                raise ValueError("unusable token entry changed; refresh and try again")
            diagnosis = next(
                (item for item in self._invalid_entries if item["index"] == index), None
            )
            if diagnosis is None:
                raise ValueError("unusable token entry changed; refresh and try again")
            if (
                diagnosis["reason"] != expected_reason
                or diagnosis.get("user_id") != expected_user_id
            ):
                raise ValueError("unusable token entry changed; refresh and try again")
            rows = [row for i, row in enumerate(self._raw_entries) if i != index]
            candidate, _, _ = self._parse_store(rows)
            if not await self._may_publish_candidate(candidate):
                raise PermissionError(
                    "cannot remove the last usable credential from a non-loopback listener"
                )
            expected = self._store_signature
            if self._stat_signature() != expected:
                self._refresh_store(force=True)
                raise RuntimeError("API token store changed before credential publication")
            self.durability_degraded = not write_private_atomic(
                self._path, json.dumps(rows, indent=2)
            )
            self._refresh_store(force=True)
            if self._store_status != "valid" or self._raw_entries != rows:
                raise RuntimeError("API token store changed during credential publication")
            return True

    def unusable_entry_count(self) -> int:
        """Number of malformed entries and shadowed duplicate identities."""
        self._refresh_store()
        return len(self._invalid_entries)

    def get(self, user_id: str) -> ApiTokenIdentity | None:
        return self.auth_snapshot().get(user_id)

    async def create_token(
        self,
        user_id: str,
        username: str = "API",
        tier: str = "admin",
        label: str = "",
        allowed_tools: list[str] | None = None,
        allowed_hosts: list[str] | None = None,
        default_host: str = "",
    ) -> ApiTokenIdentity:
        """Generate a new token. Returns identity with raw token (shown once)."""
        async with config_transaction(), self._lock:
            self._require_writable_store()
            if user_id in self._tokens:
                raise ValueError(f"Token with user_id '{user_id}' already exists")
            raw_token = secrets.token_urlsafe(48)
            identity = ApiTokenIdentity(
                token=raw_token,
                user_id=user_id,
                username=username,
                tier=tier,
                label=label,
                allowed_tools=allowed_tools or [],
                allowed_hosts=allowed_hosts,
                default_host=default_host,
            )
            candidate = dict(self._tokens)
            candidate[user_id] = _StoredToken(
                token_hash=_hash_token(raw_token),
                token_prefix=raw_token[:8],
                identity=ApiTokenIdentity(**{**identity.model_dump(), "token": ""}),
                generation=secrets.token_hex(16),
            )
            self._save(candidate)
            log.info("Created API token for user_id=%s label=%s tier=%s", user_id, label, tier)
            return identity

    async def update_token(self, user_id: str, **kwargs) -> ApiTokenIdentity | None:
        """Update fields on an existing token (not the token value itself)."""
        async with config_transaction(), self._lock:
            self._require_writable_store()
            st = self._tokens.get(user_id)
            if st is None:
                return None
            fields = st.identity.model_dump()
            for field in (
                "username",
                "tier",
                "label",
                "allowed_tools",
                "allowed_hosts",
                "default_host",
            ):
                if field in kwargs:
                    fields[field] = kwargs[field]
            if "allowed_hosts" in kwargs or "default_host" in kwargs:
                # Checked on the merged record under the store lock: a queued update
                # must not combine with an earlier one into a pair neither request
                # was allowed to set. Unrelated edits leave older records alone.
                default, allowed = fields.get("default_host") or "", fields.get("allowed_hosts")
                if default and isinstance(allowed, list) and default not in allowed:
                    raise TokenHostConflictError(
                        "default_host must be in allowed_hosts" if "default_host" in kwargs
                        else f"default_host '{default}' is not in the new allowed_hosts; "
                             "send default_host too (empty clears it)")
            identity = ApiTokenIdentity.model_validate(fields)
            candidate = dict(self._tokens)
            candidate[user_id] = _StoredToken(
                st.token_hash, st.token_prefix, identity, st.generation)
            self._save(candidate)
            log.info("Updated API token for user_id=%s fields=%s", user_id, list(kwargs.keys()))
            return identity

    async def regenerate_token(self, user_id: str) -> str | None:
        """Generate a new token value. Returns raw token (shown once)."""
        async with config_transaction(), self._lock:
            self._require_writable_store()
            st = self._tokens.get(user_id)
            if st is None:
                return None
            raw_token = secrets.token_urlsafe(48)
            candidate = dict(self._tokens)
            candidate[user_id] = _StoredToken(
                _hash_token(raw_token),
                raw_token[:8],
                st.identity.model_copy(deep=True),
                st.generation,
            )
            self._save(candidate)
            log.info("Regenerated API token for user_id=%s", user_id)
            return raw_token

    async def delete_token(self, user_id: str) -> bool:
        """Delete a token by user_id."""
        async with config_transaction(), self._lock:
            self._require_writable_store()
            if user_id in self._tokens:
                candidate = dict(self._tokens)
                expected_signature = self._store_signature
                del candidate[user_id]
                if not candidate and self._invalid_entries:
                    removed_positions = set(self._valid_positions[user_id])
                    remaining = [
                        row for i, row in enumerate(self._raw_entries) if i not in removed_positions
                    ]
                    try:
                        remaining_usable, _, remaining_invalid = self._parse_store(remaining)
                    except ValueError:
                        remaining_usable = {}
                        remaining_invalid = [
                            item for item in self._invalid_entries
                            if item["index"] not in removed_positions
                        ]
                    if remaining_invalid and not remaining_usable:
                        count = len(remaining_invalid)
                        noun = "entry" if count == 1 else "entries"
                        raise ValueError(f"remove or repair the {count} unusable {noun} first")
                if not await self._may_publish_candidate(candidate):
                    raise PermissionError(
                        "cannot remove the last usable credential from a non-loopback listener"
                    )
                self._save(
                    candidate,
                    allow_empty=self._last_credential_guard is not None,
                    expected_signature=expected_signature,
                )
                log.info("Deleted API token for user_id=%s", user_id)
                return True
        return False
