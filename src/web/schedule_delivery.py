"""Durable web schedule destinations and the issuing credential's authority."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from contextvars import Context, ContextVar
from datetime import UTC, datetime

from ..config.schema import ApiTokenIdentity
from ..permissions import HostAccessManager, PermissionManager
from ..permissions.host_access import (
    ScheduledHostScope,
    needs_default_host,
    resolve_default_host,
    scheduled_default_host,
)
from ..sessions.reply_files import owns_reply_channel
from .api_common import _SESSION_ID_RE
from .authentication import resolve_credential

# Shared by the chat turn, its children and the management routes. A session
# cookie is deliberately not a schedule credential. Never serialize a bearer.
current_grant: ContextVar[dict | None] = ContextVar("web_schedule_grant", default=None)


def _credential_grant(bot, source, identity, bearer) -> dict | None:
    if source == "development" and identity is None and hasattr(bot, "permissions"):
        identity = ApiTokenIdentity(user_id="web-user", tier=bot.permissions.get_tier("web-user"))
    elif not isinstance(identity, ApiTokenIdentity) or source not in (
        "static", "legacy", "dynamic"
    ):
        return None
    generation: str | None = ""
    if source == "dynamic":
        snapshot = bot.api_token_manager.auth_snapshot()
        issued = snapshot.resolve(bearer) if bearer else identity
        generation = snapshot.schedule_generation(issued) if issued == identity else None
        if generation is None:
            return None
    hosts: list[str] = []
    default = ""
    access = getattr(bot, "host_access_manager", None)
    if access is not None and callable(getattr(access, "get_allowed_hosts", None)):
        if identity.allowed_hosts is not None:
            HostAccessManager.set_request_host_scope(identity.allowed_hosts)
        HostAccessManager.set_request_default_host(identity.default_host)
        hosts = access.get_allowed_hosts(identity.user_id)
        configured = getattr(getattr(bot, "host_registry", None), "default_host", "")
        default = resolve_default_host(access, identity.user_id, configured)
    return dict(owner=identity.user_id, source=source, generation=generation, tier=identity.tier,
                tools=list(identity.allowed_tools) or None, hosts=hosts, default=default)


def credential_grant(bot, source, identity, bearer="") -> dict | None:
    # A live recheck may run inside an earlier grant or another admin's request.
    # In particular, a null host list must inherit policy, not the outer scope.
    return Context().run(_credential_grant, bot, source, identity, bearer)


def _may_schedule(grant):
    return grant and grant["tier"] == "admin" and (
        grant["tools"] is None or "schedule_task" in grant["tools"])


def public_schedule(schedule: dict) -> dict:
    return {k: v for k, v in schedule.items() if k != "_web_grant"}


def _owned(owner, channel):
    # Unlike /api/chat, update_schedule takes the whole storage key, not a
    # validated session_id. Accept exactly the same names on both paths.
    return (isinstance(owner, str) and isinstance(channel, str)
            and owns_reply_channel(owner, channel)
            and (channel == owner or _SESSION_ID_RE.fullmatch(
                channel.removeprefix(f"web:{owner}:session:")) is not None))


def validate_destination(schedule: dict, channel, report_format, *, creating=False) -> None:
    if "_web_grant" in schedule or schedule.get("web_chat"):
        owner = schedule["requester_id"]
        grant = current_grant.get()
        if not grant or grant["owner"] != owner:
            raise ValueError(
                f"Only chat owner {owner} can change what this schedule does or where it posts.")
        web = _owned(owner, channel)
        if not web and (creating or not isinstance(channel, str) or not channel.isdecimal()):
            raise ValueError("Use your own chat or a Discord channel ID.")
        schedule["web_chat"] = web
        if web and report_format:
            raise ValueError("report_format requires Discord reactions; omit it in a web chat.")
    elif isinstance(channel, str) and channel.startswith("web:"):
        raise ValueError("Create a web chat schedule in that chat, not by entering its ID.")


def _intersection(original, current):
    if original is None:
        return current
    return original if current is None else [item for item in original if item in current]


class WebScheduleDelivery:
    def __init__(self, bot):
        self.bot = bot

    def _grants(self, owner):
        return filter(_may_schedule, self._credentials(owner))

    def _credentials(self, owner):
        web = self.bot.config.web
        manager = self.bot.api_token_manager
        snapshot = manager.auth_snapshot() if manager else None
        if (owner == "web-user" and not web.api_token and not any(t.token for t in web.api_tokens)
                and not (snapshot and (snapshot.dynamic_auth_required
                                       or snapshot.credential_store_auth_required))):
            yield credential_grant(self.bot, "development", None)
        dynamic = snapshot.get(owner) if snapshot else None
        if dynamic:
            yield credential_grant(self.bot, "dynamic", dynamic)
        for token in {web.api_token, *(entry.token for entry in web.api_tokens)} - {""}:
            identity, source = resolve_credential(web, snapshot, token)
            if identity and identity.user_id == owner and source != "dynamic":
                yield credential_grant(self.bot, source, identity)

    def bind_legacy(self, scheduler) -> None:
        """Only pre-destination rows need inference. Pin once, before any run."""
        changed = False
        for row in scheduler._schedules:
            owner, channel = row.get("requester_id"), row.get("channel_id")
            if "web_chat" in row or row.get("action") == "webhook" or not _owned(owner, channel):
                continue
            changed = row["web_chat"] = True
            grants = list(self._grants(owner))
            if len(grants) != 1:
                scheduler._quarantine_schedule(
                    row, "No unique web credential; recreate this schedule in chat.")
                continue
            row["_web_grant"] = grants[0]
            # A legacy embed never worked in a chat. Deliver ordinary check text.
            row.pop("report_format", None)
            # 4.42 removes next_run on terminal failure but keeps run_at. A
            # pending retry, on the other hand, supersedes the original slot.
            if not row.get("one_time") or row.get("inert_reason"):
                continue
            slot = row.get("retry_at") or row.get("next_run")
            due = scheduler._parse_persisted_time(slot or row.get("run_at"))
            if due and due < datetime.now(UTC).replace(tzinfo=None):
                scheduler._quarantine_schedule(
                    row, "Web chat run time has passed; supply new timing.")
            elif not slot:
                scheduler._quarantine_schedule(
                    row, "One-time web chat run has no attempts left; supply new timing.")
        if changed:
            scheduler._save()

    def _current(self, saved):
        # A config can contain several keys for the same user. Without a key
        # fingerprint we cannot tell which one was replaced. Never take their union.
        matches = [g for g in self._grants(saved["owner"])
                   if g["source"] == saved["source"] and g["generation"] == saved["generation"]]
        if not matches:
            return None
        live = matches[0]
        for other in matches[1:]:
            for key in ("tools", "hosts"):
                live[key] = _intersection(live[key], other[key])
        return live

    @contextmanager
    def open(self, schedule, get_channel, *, failure_alert: bool = False):
        from ..tools.output_authorization import (
            request_host_authorizer,
            request_scope_authorizer,
            request_scope_id,
            request_tool_scope,
        )
        from .chat import detached_web_channel

        owner, channel = schedule["requester_id"], schedule["channel_id"]
        saved = schedule.get("_web_grant")
        if (not saved or saved["owner"] != owner
                or (schedule["web_chat"] and not _owned(owner, channel))):
            raise ValueError("Invalid web schedule destination")
        live = self._current(saved)
        # schedule_task itself is admin-only. Loss of that grant also stops
        # reminders; a missing credential never falls back to Discord RBAC.
        if not live or not _may_schedule(saved):
            raise ValueError("Web scheduling credential removed or no longer authorized")
        hosts = _intersection(saved["hosts"], live["hosts"])
        tools = _intersection(saved["tools"], live["tools"])
        # An omitted host must never silently redirect a command to some
        # other machine (including the installation default) after an edit.
        default = saved["default"]
        # Reporting a refused run doesn't execute its commands.
        if not failure_alert and (not default or default not in hosts):
            for step in schedule.get("steps") or [schedule]:
                name = step.get("tool_name", "")
                if needs_default_host(name, step.get("tool_input") or {}):
                    scheduled_default_host(name, default, hosts)
        effective = dict(saved, tools=tools, hosts=hosts, default=default)

        # In-flight workflows and the children they spawn cannot carry stale
        # authority onward after policy changes. A later run intersects afresh.
        def allowed_tools():
            current = self._current(saved)
            return current["tools"] if current else False

        def allowed_hosts():
            current = self._current(saved)
            return _intersection(hosts, current["hosts"]) if current else []

        def allowed_host(alias):
            return alias in allowed_hosts()

        with ExitStack() as stack:
            stack.callback(current_grant.reset, current_grant.set(effective))
            stack.callback(request_tool_scope.reset, request_tool_scope.set(tools))
            stack.callback(request_scope_authorizer.reset,
                           request_scope_authorizer.set(allowed_tools))
            stack.callback(request_host_authorizer.reset, request_host_authorizer.set(allowed_host))
            stack.callback(request_scope_id.reset,
                           request_scope_id.set("schedule:" + schedule["id"]))
            stack.callback(PermissionManager.reset_request_tier,
                           PermissionManager.set_request_tier(effective["tier"]))
            scope = ScheduledHostScope(allowed_hosts, default)
            stack.callback(HostAccessManager.reset_request_host_scope,
                           HostAccessManager.set_request_host_scope(scope))
            if schedule["web_chat"]:
                yield detached_web_channel(self.bot, channel, owner,
                                           authenticated=saved["source"] != "development")
            else:
                yield get_channel(int(channel))
