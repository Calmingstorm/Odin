"""Web chat schedules must keep their destination and their authority across restarts."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from src.config.schema import ApiTokenIdentity, WebConfig
from src.discord.native_tools.scheduling import SchedulingTools
from src.discord.scheduled_events import ScheduledEventHandlers, ScheduledEventsDeps
from src.permissions import HostAccessManager, PermissionManager
from src.permissions.token_manager import ApiTokenManager
from src.scheduler.scheduler import (
    ConnectionAvailability,
    ConnectionReason,
    ScheduleConnectionUnavailableError,
    Scheduler,
)
from src.sessions.manager import SessionManager
from src.tools import ToolResult
from src.tools.output_authorization import (
    request_host_authorizer,
    request_scope_id,
    tool_scope_allows,
    web_output_scope,
    websocket_output_scope,
)
from src.web.api.schedules_api import register_schedules
from src.web.chat import WebMessage

NS = SimpleNamespace
CRON = {"cron": "0 9 * * *"}
TEA = dict(description="kettle", action="reminder", message="Tea @Sam", **CRON)
CHECK = dict(description="disk", action="check", command="true", **CRON)
PAST = "2001-01-01T00:00:00+00:00"


@pytest.fixture
def bot(tmp_path):
    owner = ApiTokenIdentity(user_id="123", token="owner-test", allowed_hosts=["a"],
                             default_host="a", allowed_tools=["schedule_task", "run_command"])
    other = ApiTokenIdentity(user_id="other", token="second-test")
    config = NS(web=WebConfig(api_tokens=[owner, other]), tools=NS(hosts={"a": {}, "b": {}}))
    return NS(config=config,
              sessions=SessionManager(max_history=50, max_age_hours=24, persist_dir=str(tmp_path)),
              permissions=PermissionManager({}, overrides_path=str(tmp_path / "permissions.json")),
              host_access_manager=HostAccessManager(str(tmp_path / "hosts.json"), ["a", "b"]),
              api_token_manager=ApiTokenManager(str(tmp_path / "tokens.json")),
              scheduler=Scheduler(str(tmp_path / "schedules.json")),
              health_server=NS(publish_chat_post=Mock()), discord=Mock(), dispatch=AsyncMock())


def request(identity, source="static"):
    return NS(headers={"Authorization": "Bearer " + identity.token}, path="/api/chat",
              _api_identity=identity, _auth_source=source)


def message(owner="123", channel=None, **kwargs):
    return WebMessage(channel_id=channel or owner, user_id=owner, username="Ann", **kwargs)


def wire(bot):
    from src.web.schedule_delivery import WebScheduleDelivery

    delivery = WebScheduleDelivery(bot)
    delivery.bind_legacy(bot.scheduler)
    events = ScheduledEventHandlers(ScheduledEventsDeps(
        get_config=lambda: bot.config, get_channel=bot.discord,
        get_guilds=Mock(side_effect=AssertionError),
        tool_executor=NS(check_permission=lambda *_: None), audit=AsyncMock(),
        llm_gateway=NS(active_client=None), agent_task_tools=Mock(), host_registry=None,
        tool_loop=NS(dispatch_loop_tool_inner=bot.dispatch), web_chat=delivery,
    ))
    bot.scheduler.set_connection_state_provider(
        lambda: ConnectionAvailability(False, ConnectionReason.DISCONNECTED, 9))
    bot.scheduler._callback = events._on_scheduled_task
    bot.scheduler._failure_callback = events._on_schedule_failure
    return events


async def create(bot, spec, channel=None, index=0):
    who = bot.config.web.api_tokens[index]
    with web_output_scope(bot, request(who)):
        answer = await SchedulingTools(scheduler=bot.scheduler)._handle_schedule_task(
            message(who.user_id, channel), dict(spec))
    assert answer.startswith("Scheduled"), answer
    return bot.scheduler.list_all()[-1]["id"]


def posts(bot, channel="123"):
    return [p.content for p in bot.sessions.get(channel).posts]


def page(bot):
    routes = web.RouteTableDef()
    register_schedules(routes, bot)

    @web.middleware
    async def identity(request, handler):
        who = bot.config.web.resolve_api_identity(request.headers["Authorization"][7:])
        request._api_identity, request._auth_source = who, "static"
        return await handler(request)

    app = web.Application(middlewares=[identity])
    app.add_routes(routes)
    return TestClient(TestServer(app))


async def test_offline_from_web_not_execute_or_discord(bot):
    sch = bot.scheduler
    sch.set_connection_state_provider(
        lambda: ConnectionAvailability(False, ConnectionReason.DISCONNECTED, 9))
    tools = SchedulingTools(scheduler=sch)
    result = await tools._handle_schedule_task(message(ephemeral=True), TEA)
    assert "/api/execute" in result and not sch.list_all()
    assert "disconnected" in await tools._handle_schedule_task(
        NS(author=NS(id=123), channel=NS(id=45)), TEA)
    sid = await create(bot, TEA)
    assert sch.list_all()[0]["web_chat"] is True
    with pytest.raises(ValueError, match="callback"):
        await sch.run_now(sid)
    with web_output_scope(bot, request(bot.config.web.api_tokens[0])):
        assert "Discord" in await tools._handle_schedule_task(
            message(), dict(CHECK, report_format="paginated_embed_v1"))
        foreign = message(channel="web:other:session:x")
        assert "chat" in await tools._handle_schedule_task(foreign, TEA)
        assert "Discord" in await tools._handle_update_schedule(
            dict(schedule_id=sid, report_format="paginated_embed_v1"))
        for target in ("other", "web:123:session:invalid/id", []):
            assert "chat" in await tools._handle_update_schedule(
                dict(schedule_id=sid, channel_id=target))
    assert "chat" in await tools._handle_schedule_task(message(), TEA)
    assert len(sch.list_all()) == 1


async def test_owner_after_restart_offline_tick_trigger_manual_and_alert(bot):
    wire(bot)
    sid = await create(bot, TEA)
    cid = "web:123:session:coffee"
    await create(bot, dict(action="reminder", message="ping", trigger={"source": "github"}), cid)
    check = await create(bot, CHECK)
    assert "owner-test" not in bot.scheduler.data_path.read_text()
    bot.scheduler = Scheduler(str(bot.scheduler.data_path))
    wire(bot)
    bot.scheduler._schedules[0]["next_run"] = PAST
    await bot.scheduler._tick()
    assert posts(bot) == ["**Scheduled reminder:** Tea @Sam"]
    assert await bot.scheduler.fire_triggers("github", {}) == 1
    assert posts(bot, cid) == ["**Scheduled reminder:** ping"]
    assert (await bot.scheduler.run_now(sid))["status"] == "success"
    bot.dispatch.return_value = ToolResult(output="disk failed", ok=False, tool_name="run_command")
    for _ in range(3):
        assert (await bot.scheduler.run_now(check))["status"] == "failure"
    assert "3 consecutive failures" in posts(bot)[-1]
    assert all(c.args[0] == "123" for c in bot.health_server.publish_chat_post.call_args_list)
    bot.discord.assert_not_called()


@pytest.mark.parametrize("spec", [
    CHECK,
    dict(action="workflow", steps=[dict(tool_name="run_command", tool_input={"command": "true"})],
         **CRON),
], ids=["check", "workflow"])
async def test_revoked_default_blocks_runs_but_not_the_failure_alert(bot, spec):
    wire(bot)
    cid = "web:123:session:disk"
    sid = await create(bot, spec, cid)
    bot.config.web.api_tokens[0].allowed_hosts = []
    error = "The scheduled default host is no longer allowed."
    for _ in range(3):
        run = await bot.scheduler.run_now(sid)
        assert run["status"] == "failure" and run["error"] == error
    bot.dispatch.assert_not_awaited()
    bot.health_server.publish_chat_post.assert_called_once()
    [alert] = posts(bot, cid)
    assert "3 consecutive failures" in alert and error in alert


async def test_lost_scheduling_permission_also_blocks_failure_alert(bot):
    wire(bot)
    sid = await create(bot, CHECK)
    bot.config.web.api_tokens[0].allowed_tools = ["run_command"]
    for _ in range(3):
        assert (await bot.scheduler.run_now(sid))["status"] == "failure"
    bot.dispatch.assert_not_awaited()
    bot.health_server.publish_chat_post.assert_not_called()
    assert bot.sessions.get("123") is None


async def test_no_retarget_or_foreign_edit_from_tools_or_rest(bot):
    sid = await create(bot, TEA)
    with pytest.raises(ValueError, match="not by entering its ID"):
        await bot.scheduler.add("ping", "reminder", "web:123:session:mine",
                                requester_id="123", trigger={"source": "github"})
    discord = await bot.scheduler.add("d", "reminder", "789", requester_id="other", **CRON)
    tools = SchedulingTools(scheduler=bot.scheduler)
    assert "chat" in await tools._handle_update_schedule(dict(schedule_id=sid, message="foreign"))
    assert "chat" in await tools._handle_update_schedule(
        dict(schedule_id=discord["id"], channel_id="web:123:session:mine"))
    wire(bot)
    async with page(bot) as client:
        url = f"/api/schedules/{sid}"
        for idx, who in enumerate(bot.config.web.api_tokens):
            headers = request(who).headers
            assert (await client.post("/api/schedules", headers=headers, json=dict(
                TEA, channel_id="web:123:session:other", requester_id="123"))).status == 400
            retarget = await client.put(url, json={"channel_id": "other"}, headers=headers)
            assert retarget.status == 400
            edited = await client.put(url, json={"paused": True}, headers=headers)
            assert edited.status == 200
            assert (await client.put(url, json={"paused": False}, headers=headers)).status == 200
            if idx:
                change = await client.put(url, json={"message": "surprise"}, headers=headers)
                assert change.status == 400 and "123" in (await change.json())["error"]
            run = await client.post(url + "/run", headers=headers)
            assert run.status == 200
            assert (await client.post(url + "/reset-failures", headers=headers)).status == 200
            data = await (await client.get("/api/schedules", headers=headers)).json()
            assert "_web_grant" not in json.dumps(data)
    assert posts(bot) == ["**Scheduled reminder:** Tea @Sam"] * 2


async def test_legacy_owned_only_and_stale_one_shot(bot):
    path = bot.scheduler.data_path
    old = dict(TEA, channel_id="123", requester_id="123", next_run="2099-01-01T10:00:00Z")
    path.write_text(json.dumps([
        dict(old, id="old"), dict(old, id="orphan", requester_id=""),
        dict(old, id="stale", cron=None, one_time=True, run_at=PAST, next_run=PAST),
        dict(old, id="missing", requester_id="deleted", channel_id="deleted"),
        dict(old, id="other", channel_id="web:other:session:tea"),
        dict(old, id="digest", channel_id="web:123:session:x", action="digest"),
    ]))
    bot.scheduler = Scheduler(str(path))
    wire(bot)
    old, orphan, stale, missing, other, digest = bot.scheduler.list_all()
    assert old["web_chat"] and digest["web_chat"]
    assert not orphan.get("web_chat") and not other.get("web_chat")
    assert stale["paused"] and stale["inert_reason"]
    assert missing["paused"] and missing["inert_reason"]
    await bot.scheduler._tick()
    assert (await bot.scheduler.run_now("old"))["status"] == "success"
    assert posts(bot) == ["**Scheduled reminder:** Tea @Sam"]
    bot.dispatch.return_value = ToolResult(output="ok", ok=True, tool_name="run_command")
    assert (await bot.scheduler.run_now("digest"))["status"] == "success"
    assert "Daily Infrastructure Digest" in posts(bot, "web:123:session:x")[0]
    assert [c.args[1]["host"] for c in bot.dispatch.await_args_list] == ["a", "a"]


async def test_websocket_dynamic_scope_narrow_delete_and_replace(bot):
    wire(bot)
    tm = bot.api_token_manager
    token = await tm.create_token("dyn", allowed_hosts=["a"], default_host="a",
                                  allowed_tools=["schedule_task", "run_command"])
    issued = tm.resolve(token.token)
    ws = NS(_odin_identity=issued.model_copy(), _odin_credential_policy=NS(
        source="dynamic", issued_identity=issued, bearer=""))
    mgr = NS(_bot=bot, _policy_authorized=lambda _: True)
    with websocket_output_scope(mgr, ws):
        out = await SchedulingTools(scheduler=bot.scheduler)._handle_schedule_task(
            message("dyn"), dict(CHECK))
    assert out.startswith("Scheduled"), out
    sid = bot.scheduler.list_all()[0]["id"]
    assert token.token not in bot.scheduler.data_path.read_text()
    bot.scheduler = Scheduler(str(bot.scheduler.data_path))
    wire(bot)

    async def dispatch(name, inp, msg, owner):
        assert owner == msg.channel.owner_id == "dyn"
        assert bot.permissions.get_tier(owner) == "admin"
        assert bot.host_access_manager.get_default_host(owner) == "a"
        assert bot.host_access_manager.get_allowed_hosts(owner) == ["a"]
        assert request_host_authorizer.get()("a") and not request_host_authorizer.get()("b")
        assert tool_scope_allows(name) and not tool_scope_allows("run_script")
        assert request_scope_id.get()
        return ToolResult(output="ok", ok=True, tool_name=name)

    bot.dispatch.side_effect = dispatch
    await tm.regenerate_token("dyn")
    await tm.update_token("dyn", allowed_hosts=None, allowed_tools=[])
    assert (await bot.scheduler.run_now(sid))["status"] == "success"
    assert not request_scope_id.get() and bot.permissions.get_tier("dyn") == "user"
    assert bot.host_access_manager.get_allowed_hosts("dyn") == ["a", "b"]
    await tm.update_token("dyn", allowed_tools=["schedule_task"])
    assert (await bot.scheduler.run_now(sid))["status"] == "failure"
    await tm.update_token("dyn", allowed_tools=[], tier="user")
    assert (await bot.scheduler.run_now(sid))["status"] == "failure"
    await tm.delete_token("dyn")
    assert (await bot.scheduler.run_now(sid))["status"] == "failure"
    await tm.create_token("dyn")
    assert (await bot.scheduler.run_now(sid))["status"] == "failure"
    assert bot.dispatch.await_count == 1


async def test_workflow_rechecks_static_origin_and_legacy_bearer(bot):
    from src.config.schema import ToolHost, ToolsConfig
    from src.tools.executor import ToolExecutor

    wire(bot)
    step = dict(tool_name="run_command", tool_input={"command": "true"})
    workflow = dict(description="daily", action="workflow", steps=[step, step], **CRON)
    sid = await create(bot, workflow)

    executor = ToolExecutor(ToolsConfig(hosts={"a": ToolHost(address="127.0.0.1")}),
                            host_access_manager=bot.host_access_manager)

    async def first(*args, **kwargs):
        bot.config.web.api_tokens[0].allowed_hosts = []
        return 0, "ok"

    async def dispatch(name, inp, msg, owner):
        return await executor.execute(name, inp, user_id=owner)

    executor._exec_command = AsyncMock(side_effect=first)
    bot.dispatch.side_effect = dispatch
    assert (await bot.scheduler.run_now(sid))["status"] == "failure"
    executor._exec_command.assert_awaited_once()
    assert "scheduled default host" in posts(bot)[-1]
    bot.config.web.api_token = "legacy-test"
    admin = bot.config.web.resolve_api_identity(bot.config.web.api_token)
    with web_output_scope(bot, request(admin, "legacy")):
        result = await SchedulingTools(scheduler=bot.scheduler)._handle_schedule_task(
            message("api-admin"), dict(TEA, cron=None, run_at=PAST))
    assert result.startswith("Scheduled"), result
    await bot.scheduler._tick()
    assert posts(bot, "api-admin") == ["**Scheduled reminder:** Tea @Sam"]


async def test_bearer_provenance_and_invalid_destination(bot):
    from src.web.schedule_delivery import credential_grant, current_grant

    events = wire(bot)
    tm = bot.api_token_manager
    token = await tm.create_token("123", allowed_tools=["schedule_task"])
    issued = tm.resolve(token.token)
    assert credential_grant(bot, "unknown", issued) is None
    assert credential_grant(bot, "dynamic", issued.model_copy()) is None
    ws = NS(_odin_identity=issued.model_copy(), _odin_credential_policy=NS(
        source="dynamic", bearer=token.token, issued_identity=None))
    with websocket_output_scope(NS(_bot=bot, _policy_authorized=lambda _: True), ws):
        assert current_grant.get()["owner"] == "123"
        await SchedulingTools(scheduler=bot.scheduler)._handle_schedule_task(message(), TEA)
    row = bot.scheduler._schedules[0]
    with web_output_scope(bot, request(bot.config.web.api_tokens[0])):
        await bot.scheduler.update(row["id"], message="same user, different token")
    with pytest.raises(ValueError, match="destination"):
        await events._on_scheduled_task(dict(row, channel_id="other"))
    events._web_chat = None
    with pytest.raises(RuntimeError, match="unavailable"):
        await events._on_scheduled_task(row)
    bot.discord.assert_not_called()


async def test_discord_update_never_becomes_web_on_reload(bot):
    sch = bot.scheduler
    created = await sch.add("d", "reminder", "123", requester_id="123", **CRON)
    other = await sch.add("d", "reminder", "567", requester_id="123", **CRON)
    await sch.update(other["id"], channel_id="123")
    bot.scheduler = Scheduler(str(sch.data_path))
    wire(bot)
    assert all(not s["web_chat"] for s in bot.scheduler.list_all())
    with pytest.raises(ScheduleConnectionUnavailableError, match="disconnected"):
        await bot.scheduler.run_now(created["id"])


async def test_skill_owner_and_retry_across_restart(bot):
    from src.tools.skill_context import SkillContext

    wire(bot)
    ctx = SkillContext(Mock(), "fixture", scheduler=bot.scheduler, requester_id="123")
    req = request(bot.config.web.api_tokens[0])
    with web_output_scope(bot, req):
        row = await ctx.schedule_task("health", "check", "123", tool_name="run_command",
                                      tool_input={"command": "true"}, max_retries=1, **CRON)
    assert row["web_chat"] and "_web_grant" not in row
    req.path = "/api/execute"
    with web_output_scope(bot, req), pytest.raises(ValueError, match="cannot schedule"):
        await ctx.schedule_task("health", "reminder", "123", **CRON)
    bot.dispatch.return_value = ToolResult(output="busy", ok=False, tool_name="run_command")
    bot.scheduler._schedules[0]["next_run"] = PAST
    await bot.scheduler._tick()
    assert bot.scheduler.list_all()[0]["retry_at"]
    bot.scheduler = Scheduler(str(bot.scheduler.data_path))
    wire(bot)
    bot.scheduler._schedules[0]["retry_at"] = PAST
    bot.dispatch.return_value = ToolResult(output="ready", ok=True, tool_name="run_command")
    await bot.scheduler._tick()
    assert "busy" in posts(bot)[0] and "ready" in posts(bot)[1]
    bot.config.web.api_tokens[0].default_host = ""
    seen = []

    async def after_change(*args):
        seen.append(bot.host_access_manager.get_default_host("123"))
        return ToolResult(output="ok", ok=True, tool_name="run_command")

    bot.dispatch.side_effect = after_change
    assert (await bot.scheduler.run_now(row["id"]))["status"] == "success"
    assert seen == ["a"]


async def test_anonymous_dev_http_and_socket_stop_when_auth_is_enabled(bot):
    wire(bot)
    bot.config.web.api_tokens.clear()
    bot.permissions = PermissionManager({}, default_tier="admin")
    anon = NS(headers={}, path="/api/chat", _auth_required=False)
    ws = NS(_odin_identity=None, _odin_credential_policy=NS(source="development"))
    for scope in [web_output_scope(bot, anon), websocket_output_scope(NS(_bot=bot), ws)]:
        with scope:
            out = await SchedulingTools(scheduler=bot.scheduler)._handle_schedule_task(
                message("web-user", "web:web-user:session:tea"), TEA)
        assert out.startswith("Scheduled"), out
    sid = bot.scheduler.list_all()[0]["id"]
    assert (await bot.scheduler.run_now(sid))["status"] == "success"
    assert posts(bot, "web:web-user:session:tea") == ["**Scheduled reminder:** Tea @Sam"]
    bot.config.web.api_token = "configured"
    assert (await bot.scheduler.run_now(sid))["status"] == "failure"


async def test_move_to_discord_keeps_grants_and_obeys_connection(bot):
    wire(bot)
    sid = await create(bot, CHECK)
    who = bot.config.web.api_tokens[0]
    who.token = "rotated"
    with web_output_scope(bot, request(who)):
        moved = await bot.scheduler.update(sid, channel_id="987")
        assert not moved["web_chat"]
    with pytest.raises(ScheduleConnectionUnavailableError):
        await bot.scheduler.run_now(sid)
    bot.scheduler.set_connection_state_provider(
        lambda: ConnectionAvailability(True, ConnectionReason.AVAILABLE, 10))
    bot.discord.return_value = NS(id=987, send=AsyncMock())

    async def moved_run(name, inp, msg, owner):
        assert msg.channel.id == 987 and owner == "123"
        assert not tool_scope_allows("generate_file")
        assert bot.host_access_manager.get_default_host(owner) == "a"
        return ToolResult(output="ok", ok=True, tool_name=name)

    bot.dispatch.side_effect = moved_run
    assert (await bot.scheduler.run_now(sid))["status"] == "success"
    bot.discord.return_value.send.assert_awaited_once()
    with web_output_scope(bot, request(who)):
        assert (await bot.scheduler.update(sid, channel_id="web:123:session:x"))["web_chat"]


async def test_shared_static_id_never_combines_grants_and_default_must_remain_allowed(bot):
    wire(bot)
    sid = await create(bot, CHECK)
    other = ApiTokenIdentity(user_id="123", token="different", allowed_hosts=["b"])
    bot.config.web.api_tokens.append(other)
    result = await bot.scheduler.run_now(sid)
    assert result["status"] == "failure" and "default host" in result["error"]
    other.allowed_hosts = ["a"]
    other.allowed_tools = ["schedule_task"]
    assert (await bot.scheduler.run_now(sid))["status"] == "failure"
    bot.dispatch.assert_not_awaited()


async def test_real_dispatch_limited_token_and_scheduled_file(tmp_path, monkeypatch):
    from tests.fakes import make_bot

    monkeypatch.chdir(tmp_path)
    who = ApiTokenIdentity(user_id="web-user", token="fixture",
                           allowed_tools=["schedule_task", "run_command", "generate_file"],
                           allowed_hosts=["allowed"], default_host="allowed")
    bot = make_bot(config_overrides={
        "web": {"api_tokens": [who]},
        "tools": {"hosts": {name: {"address": "127.0.0.1"} for name in ["allowed", "other"]}},
        "permissions": {"default_tier": "guest"},
    })
    bot.scheduler._callback = bot.scheduled_events._on_scheduled_task
    steps = [{"tool_name": "generate_file", "tool_input": {"filename": "ok.txt", "content": "ok"}}]
    sid = await create(bot, dict(description="file", action="workflow", steps=steps, **CRON))
    assert (await bot.scheduler.run_now(sid))["status"] == "success"
    files = bot.sessions.reply_files.descriptors("web-user", "web-user")
    assert next(iter(files.values()))[0]["filename"] == "ok.txt"
    check = await create(bot, dict(CHECK, host="other"))
    assert (await bot.scheduler.run_now(check))["status"] == "failure"
    assert "disallowed host" in posts(bot, "web-user")[-1]
    bot.config.web.api_tokens[0].allowed_hosts = []
    check = await create(bot, dict(CHECK, host="allowed"))
    assert (await bot.scheduler.run_now(check))["status"] == "failure"
    assert "disallowed host" in posts(bot, "web-user")[-1]


async def test_legacy_grant_at_real_startup_uses_loaded_inventory_and_policy(tmp_path, monkeypatch):
    from tests.fakes import make_bot

    monkeypatch.chdir(tmp_path)
    data = tmp_path / "data"
    data.mkdir()
    (data / "host_access.json").write_text(json.dumps({
        "default_policy": {"allowed_hosts": ["a", "gone"], "default_host": "a"},
    }))
    path = data / "schedules.json"
    path.write_text(json.dumps([dict(id="old", requester_id="123", channel_id="123", **TEA)]))
    make_bot(config_overrides={
        "web": {"api_tokens": [ApiTokenIdentity(user_id="123", token="fixture")]},
        "tools": {"hosts": {name: {"address": "127.0.0.1"} for name in ["a", "b"]}},
    })
    grant = json.loads(path.read_text())[0]["_web_grant"]
    assert grant["hosts"] == ["a"] and grant["default"] == "a"


@pytest.mark.parametrize("policy", ["default", "user", "inventory"])
async def test_grant_intersects_effective_hosts_and_live_policy(bot, policy):
    wire(bot)
    who = bot.config.web.api_tokens[0]
    who.allowed_hosts = None if policy == "default" else ["a", "b"]
    access = bot.host_access_manager

    async def change(hosts):
        if policy == "default":
            await access.set_default_policy(hosts, "")
        elif policy == "user":
            await access.set_user("123", hosts, "")
        else:
            access.set_available_hosts(hosts)

    await change(["a"])
    sid = await create(bot, dict(description="health", action="digest", **CRON))
    bot.dispatch.return_value = ToolResult(output="ok", ok=True, tool_name="run_command")
    await change(["a", "b"])
    assert (await bot.scheduler.run_now(sid))["status"] == "success"
    assert [c.args[1]["host"] for c in bot.dispatch.await_args_list] == ["a", "a"]
    await change(["b"])
    assert (await bot.scheduler.run_now(sid))["status"] == "failure"
    assert bot.dispatch.await_count == 2


@pytest.mark.parametrize("via_page", [False, True])
async def test_owner_edits_refresh_authority_but_pause_does_not(bot, via_page):
    wire(bot)
    who = bot.config.web.api_tokens[0]
    sid = await create(bot, dict(CHECK, host="a"))
    who.allowed_hosts = ["a", "b"]
    who.default_host = "b"
    with web_output_scope(bot, request(who)):
        await bot.scheduler.update(sid, paused=True)
        await bot.scheduler.update(sid, paused=False)
    assert bot.scheduler._schedules[0]["_web_grant"]["hosts"] == ["a"]
    edit = {"tool_input": {"command": "true", "host": "b"}}
    if via_page:
        async with page(bot) as client:
            response = await client.put(f"/api/schedules/{sid}", headers=request(who).headers,
                                        json=edit)
            assert response.status == 200
    else:
        with web_output_scope(bot, request(who)):
            result = await SchedulingTools(scheduler=bot.scheduler)._handle_update_schedule(
                dict(schedule_id=sid, **edit))
            assert result.startswith("Updated")
    grant = json.loads(bot.scheduler.data_path.read_text())[0]["_web_grant"]
    assert grant["hosts"] == ["a", "b"] and grant["default"] == "b"
    bot.scheduler = Scheduler(str(bot.scheduler.data_path))
    wire(bot)

    async def dispatch(name, inp, msg, owner):
        assert inp["host"] == "b" and request_host_authorizer.get()("b")
        return ToolResult(output="ok", ok=True, tool_name=name)

    bot.dispatch.side_effect = dispatch
    assert (await bot.scheduler.run_now(sid))["status"] == "success"


@pytest.mark.parametrize("initial,later", [(["a"], ["a", "b"]), (["a", "b"], ["a"])])
async def test_workflow_rechecks_the_requested_alias_not_the_whole_list(bot, initial, later):
    wire(bot)
    who = bot.config.web.api_tokens[0]
    who.allowed_hosts = initial
    step = dict(tool_name="run_command", tool_input={"host": "a", "command": "true"})
    sid = await create(bot, dict(action="workflow", steps=[step, step], **CRON))

    async def dispatch(name, inp, msg, owner):
        who.allowed_hosts = later
        assert request_host_authorizer.get()("a") and not request_host_authorizer.get()("b")
        assert bot.host_access_manager.get_allowed_hosts(owner) == ["a"]
        return ToolResult(output="ok", ok=True, tool_name=name)

    bot.dispatch.side_effect = dispatch
    assert (await bot.scheduler.run_now(sid))["status"] == "success"
    assert bot.dispatch.await_count == 2


@pytest.mark.parametrize("default_source", ["default", "user", "installation", "none"])
async def test_omitted_host_never_follows_a_later_default(bot, default_source):
    wire(bot)
    who = bot.config.web.api_tokens[0]
    who.allowed_hosts = None
    who.default_host = ""
    access = bot.host_access_manager
    bot.host_registry = NS(default_host="a" if default_source == "installation" else "")
    if default_source == "default":
        await access.set_default_policy(None, "a")
    if default_source == "user":
        await access.set_user("123", None, "a")
    sid = await create(bot, CHECK)
    await access.set_user("123", None, "b")
    bot.host_registry.default_host = "b"
    seen = []

    async def dispatch(name, inp, msg, owner):
        seen.append(access.get_default_host(owner))
        return ToolResult(output="ok", ok=True, tool_name=name)

    bot.dispatch.side_effect = dispatch
    run = await bot.scheduler.run_now(sid)
    if default_source != "none":
        assert run["status"] == "success" and seen == ["a"]
        await access.set_user("123", ["b"], "b")
        run = await bot.scheduler.run_now(sid)
    reason = "no default host" if default_source == "none" else "scheduled default host"
    assert run["status"] == "failure" and reason in run["error"]
    assert "b" not in seen


@pytest.fixture
def no_default_bot(tmp_path, monkeypatch):
    from tests.fakes import make_bot

    monkeypatch.chdir(tmp_path)
    bot = make_bot(config_overrides={
        "web": {"api_tokens": [ApiTokenIdentity(user_id="123", token="fixture")]},
        "tools": {"hosts": {h: {"address": "127.0.0.1"} for h in ("a", "localhost")}},
    })
    bot.scheduler._callback = bot.scheduled_events._on_scheduled_task
    bot.tool_executor._exec_command = AsyncMock(return_value=(0, "ok"))
    return bot


@pytest.mark.parametrize("saved,live,denial", [
    ("", None, None),
    ("", ["a"], "disallowed host: localhost"),
    ("a", ["localhost"], "scheduled default host is no longer allowed"),
])
async def test_scheduled_validation_without_host(no_default_bot, saved, live, denial):
    bot = no_default_bot
    who = bot.config.web.api_tokens[0]
    who.default_host = saved
    probe = {"checks": [{"type": "port", "target": "80"}]}
    step = dict(tool_name="validate_action", tool_input=probe)
    sid = await create(bot, dict(action="workflow", steps=[step], **CRON))
    who.allowed_hosts = live
    run = await bot.scheduler.run_now(sid)
    execute = bot.tool_executor._exec_command
    if denial:
        assert run["status"] == "failure" and denial in run["error"]
        execute.assert_not_awaited()
    else:
        assert run["status"] == "success", run
        execute.assert_awaited_once()
        assert execute.await_args.kwargs["target"].alias == "localhost"


@pytest.mark.parametrize("name,payload", [
    ("run_command", {"command": "true"}), ("run_script", {"script": "true"}),
])
async def test_missing_scheduled_default_is_not_a_revocation(no_default_bot, name, payload):
    bot = no_default_bot
    step = dict(tool_name=name, tool_input=payload)
    sid = await create(bot, dict(action="workflow", steps=[step], **CRON))
    run = await bot.scheduler.run_now(sid)
    assert run["status"] == "failure" and "no default host" in run["error"]
    # A child dispatched after the workflow preflight must give the same reason.
    await create(bot, TEA)
    with bot.scheduled_events._destination(bot.scheduler._schedules[-1]):
        result = await bot.tool_executor.execute(name, payload, user_id="123")
        assert not result.ok and "no default host" in result.output
    bot.tool_executor._exec_command.assert_not_awaited()


@pytest.mark.parametrize("limits", [{"tier": "user"}, {"allowed_tools": ["run_command"]}, {}])
async def test_shared_static_user_only_counts_keys_that_can_schedule(bot, limits):
    wire(bot)
    keys = bot.config.web.api_tokens
    keys.append(ApiTokenIdentity(user_id="123", token="also-123", **limits))
    sid = await create(bot, TEA)
    assert (await bot.scheduler.run_now(sid))["status"] == "success"
    keys.pop(0)
    assert (await bot.scheduler.run_now(sid))["status"] == ("failure" if limits else "success")
    keys.pop()
    assert (await bot.scheduler.run_now(sid))["status"] == "failure"


async def test_legacy_binding_ignores_a_shared_read_only_key(bot):
    bot.config.web.api_tokens.append(ApiTokenIdentity(user_id="123", token="read", tier="user"))
    bot.scheduler._schedules = [dict(TEA, id="old", channel_id="123", requester_id="123")]
    wire(bot)
    assert (await bot.scheduler.run_now("old"))["status"] == "success"


async def test_revoked_default_cannot_fall_back_during_child_dispatch(tmp_path, monkeypatch):
    from tests.fakes import make_bot

    monkeypatch.chdir(tmp_path)
    who = ApiTokenIdentity(user_id="123", token="test", default_host="a")
    bot = make_bot(config_overrides={
        "web": {"api_tokens": [who]},
        "tools": {"hosts": {h: {"address": "127.0.0.1"} for h in ("a", "localhost")},
                  "default_host": "localhost"},
    })
    executor = bot.tool_executor
    executor._exec_command = AsyncMock(return_value=(0, "ok"))
    await create(bot, TEA)
    with bot.scheduled_events._destination(bot.scheduler._schedules[0]):
        assert executor._resolve_default_host("123") == "a"
        probe = {"checks": [{"type": "port", "target": "80"}]}
        await executor.execute("validate_action", probe, user_id="123")
        assert executor._exec_command.await_args.kwargs["target"].alias == "a"
        executor._exec_command.reset_mock()
        await bot.host_access_manager.set_default_policy(["localhost"], "localhost")
        assert executor._resolve_default_host("123") == ""
        for name, payload in [("run_command", {"command": "true", "host": "a"}),
                              ("run_script", {"script": "true"}),
                              ("validate_action", probe)]:
            result = await executor.execute(name, payload, user_id="123")
            assert not result.ok
        executor._exec_command.assert_not_awaited()
        assert (await executor.execute("run_command", {"host": "localhost", "command": "true"},
                                       user_id="123")).ok
        executor._exec_command.assert_awaited_once()
    assert executor._resolve_default_host("123") == "localhost"


async def test_legacy_manual_failure_consumed_a_future_slot(bot):
    old = bot.scheduler
    old._callback = AsyncMock(side_effect=RuntimeError("channel unavailable"))
    row = await old.add("one", "reminder", "456", requester_id="123",
                        run_at="2099-01-01T00:00:00Z")
    await old.run_now(row["id"])
    old._schedules[0]["channel_id"] = "123"
    assert "next_run" not in old._schedules[0]
    wire(bot)
    assert old.list_all()[0]["paused"] and "attempts" in old.list_all()[0]["inert_reason"]


@pytest.mark.parametrize("failures", [0, 1, 2])
async def test_v442_connected_schedule_lifecycle_and_page_rearm(bot, monkeypatch, failures):
    """Reproduce 853e059e's persisted rows using the same add/tick/failure paths."""
    import src.scheduler.scheduler as scheduling
    import src.web.schedule_delivery as delivery

    class Clock(datetime):
        current = datetime(2026, 12, 24, 8, 59, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)

    monkeypatch.setattr(scheduling, "datetime", Clock)
    monkeypatch.setattr(delivery, "datetime", Clock)
    old = bot.scheduler
    old.set_connection_state_provider(
        lambda: ConnectionAvailability(True, ConnectionReason.AVAILABLE, 1))

    async def discord_only(row):
        int(row["channel_id"])  # 4.42.0 could not look up a chat as a Discord channel

    old._callback = discord_only
    step = dict(tool_name="run_command", tool_input={"command": "true"})
    for action, payload in [("reminder", {"message": "tea"}), ("check", step),
                            ("workflow", {"steps": [step]}), ("digest", {})]:
        for timing in [{"run_at": "2026-12-24T09:00:00Z"}, CRON]:
            # Only 4.43 knows about destinations. Add as a Discord job, then
            # restore the old channel and absence of a destination marker.
            await old.add(action, action, "456", requester_id="123", max_retries=1,
                          **payload, **timing)
    for row in old._schedules:
        row["channel_id"] = "web:123:session:old"
    old._save()
    for _ in range(failures):
        Clock.current += timedelta(minutes=1)
        for _ in range(6):  # one work item per tick, reminders have a separate lane
            await old._tick()
    before = old.list_all()
    assert len(before) == 8 and all(r["consecutive_failures"] == failures for r in before)
    Clock.current += timedelta(seconds=15)
    bot.scheduler = Scheduler(str(old.data_path))
    wire(bot)
    bot.scheduler = Scheduler(str(old.data_path))
    wire(bot)
    headers = request(bot.config.web.api_tokens[0]).headers
    async with page(bot) as client:
        rows = await (await client.get("/api/schedules", headers=headers)).json()
        for prior, row in zip(before, rows, strict=True):
            assert row["web_chat"] and row["id"] == prior["id"]
            if prior["one_time"] and failures == 2:
                assert "next_run" not in prior and "retry_at" not in prior and prior["run_at"]
                assert row.get("paused") and row["inert_reason"] and row["last_error"]
                new_time = "2026-12-25T09:00:00+00:00"
                res = await client.put(f"/api/schedules/{row['id']}", headers=headers,
                                       json={"run_at": new_time})
                assert res.status == 200
                row = await res.json()
                assert row["next_run"] == row["run_at"] == new_time
            else:
                assert row["next_run"] == prior["next_run"]
                assert row.get("retry_at") == prior.get("retry_at")
            assert not row.get("paused") and not row.get("inert_reason")
    bot.dispatch.return_value = ToolResult(output="ok", ok=True, tool_name="run_command")
    Clock.current = datetime(2026, 12, 25 if failures == 2 else 24, 9, 1, tzinfo=UTC)
    for _ in range(6):
        await bot.scheduler._tick()
    assert len(posts(bot, "web:123:session:old")) == 8
    assert len(bot.scheduler.list_all()) == 4
