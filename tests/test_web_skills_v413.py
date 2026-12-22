"""Skills campaign: real modules, persisted flags, routes and native dispatch."""
import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from src.config.schema import Config
from src.discord.native_tools.skills_tools import SkillTools
from src.discord.prompts import PromptBuilder
from src.discord.tool_catalog import ToolCatalog
from src.tools.execution_outcome import ToolFailure, is_tool_failure
from src.tools.skill_manager import SkillManager
from src.web.api.skills_api import register_skills


def code(name="demo", result="ok"):
    return (f'SKILL_DEFINITION = {{"name": "{name}", "description": "demo", '
            '"input_schema": {"type": "object", "properties": {}}}\n'
            f'async def execute(inp, context):\n    return {result!r}\n')


def bot_for(tmp_path):
    manager = SkillManager(str(tmp_path / "skills"), MagicMock())
    config = Config(discord={"token": "fixture-only"})
    prompt = PromptBuilder(get_config=lambda: config, context_loader=None,
                           reflector=None, skill_manager=manager, tool_executor=None,
                           channel_state=None, get_codex_client=lambda: None)
    return SimpleNamespace(skill_manager=manager, prompt_builder=prompt,
                           tool_catalog=ToolCatalog(get_config=lambda: config,
                                                    skill_manager=manager),
                           audit=SimpleNamespace(count_by_tool=AsyncMock(return_value={})))


def app_for(bot):
    routes = web.RouteTableDef()
    register_skills(routes, bot)
    app = web.Application()
    app.add_routes(routes)
    return app


@pytest.mark.parametrize("tool", [
    "create_skill", "edit_skill", "delete_skill", "enable_skill", "disable_skill",
    "export_skill", "skill_status",
])
async def test_native_skill_refusals_keep_text_and_fail(tmp_path, tool):
    bot = bot_for(tmp_path)
    manager = bot.skill_manager
    if tool == "create_skill":
        assert not is_tool_failure(manager.create_skill("demo", code()))
        expected = "Skill 'demo' already exists. Use edit_skill to modify it."
    else:
        expected = "Skill 'demo' not found."
    handler = SkillTools(skill_manager=manager, tool_catalog=bot.tool_catalog,
                         prompt_builder=bot.prompt_builder, channel_state=None)
    result, _ = await handler.dispatch(
        tool, {"name": "demo", "code": code()}, message=SimpleNamespace(), user_id="fixture",
        skill_file_delivery="send", effects=SimpleNamespace(rebuild_system_prompt=False))
    assert result == expected
    assert isinstance(result, ToolFailure) and is_tool_failure(result)


def test_missing_failed_module_and_idempotent_toggles(tmp_path):
    manager = bot_for(tmp_path).skill_manager
    assert isinstance(manager.delete_failed_skill("missing"), ToolFailure)
    manager.create_skill("demo", code())
    assert not is_tool_failure(manager.enable_skill("demo"))
    manager.disable_skill("demo")
    assert not is_tool_failure(manager.disable_skill("demo"))


@pytest.mark.parametrize("name", ["error_report", "failed_jobs"])
async def test_save_success_is_not_decided_by_skill_name(tmp_path, name):
    bot = bot_for(tmp_path)
    async with TestClient(TestServer(app_for(bot))) as client:
        created = await client.post("/api/skills", json={"name": name, "code": code(name)})
        assert created.status == 201
        edited = await client.put(f"/api/skills/{name}", json={"code": code(name, "updated")})
        assert edited.status == 200
        path = bot.skill_manager._skills[name].file_path
        assert path.read_text() == code(name, "updated").strip()


@pytest.mark.parametrize("method, name, source, reason", [
    ("POST", "demo", code(), "already exists"),
    ("PUT", "missing", code(), "not found"),
    ("POST", "run_command", code(), "conflicts"),
    ("POST", "new", code("other"), "doesn't match"),
    ("PUT", "demo", code("other"), "doesn't match"),
    ("POST", "new", "bad syntax", "failed to load"),
    ("PUT", "demo", "bad syntax", "failed to load"),
    ("POST", "new", code("new") + "# \ud83d", "failed to load"),
    ("PUT", "demo", code() + "# \ud83d", "failed to load"),
])
async def test_refused_skill_save_keeps_reason_and_existing_source(
    tmp_path, method, name, source, reason,
):
    bot = bot_for(tmp_path)
    manager = bot.skill_manager
    manager.create_skill("demo", code())
    async with TestClient(TestServer(app_for(bot))) as client:
        path = "/api/skills" if method == "POST" else f"/api/skills/{name}"
        response = await client.request(method, path, json={"name": name, "code": source})
        assert response.status == 400
        assert reason in (await response.json())["result"]
        assert set(manager._skills) == {"demo"}
        assert manager._skills["demo"].file_path.read_text() == code()


async def test_disabled_edit_test_and_reload_keep_prompt_catalog_exclusion(tmp_path):
    bot = bot_for(tmp_path)
    manager = bot.skill_manager
    manager.create_skill("demo", code())
    manager.create_skill("active", code("active"))
    (manager.skills_dir / "broken.py").write_text("invalid Python syntax here")
    # Reload the real persisted module format, including failed entries.
    manager._load_all()
    async with TestClient(TestServer(app_for(bot))) as client:
        assert "demo" in bot.prompt_builder.cached_skills_list_text()
        assert "demo" in {d["name"] for d in bot.tool_catalog.merged_definitions()}
        assert (await client.post("/api/skills/demo/disable")).status == 200
        saved = await client.put("/api/skills/demo", json={"code": code(result="updated")})
        assert saved.status == 200
        body = await (await client.get("/api/skills")).json()
        assert {s["name"]: s["status"] for s in body} == {
            "active": "loaded", "demo": "disabled", "broken": "error"}
        source = next(s for s in body if s["name"] == "demo")["code"]
        assert source == code(result="updated").strip()
        execute = AsyncMock(return_value="must not run")
        manager._skills["demo"].execute_fn = execute
        tested = await (await client.post("/api/skills/demo/test")).json()
        assert tested["is_error"] and "disabled" in tested["result"]
        execute.assert_not_awaited()
        assert bot.prompt_builder.cached_skills_list_text() == "- `active`: demo"
        names = {d["name"] for d in bot.tool_catalog.merged_definitions()}
        assert "demo" not in names and "broken" not in names
        reloaded = SkillManager(str(manager.skills_dir), MagicMock())
        assert not reloaded.is_enabled("demo")
        assert reloaded.get_tool_definitions() == manager.get_tool_definitions()
        assert (await client.post("/api/skills/demo/enable")).status == 200
        assert "demo" in bot.prompt_builder.cached_skills_list_text()
        assert "demo" in {d["name"] for d in bot.tool_catalog.merged_definitions()}


@pytest.mark.parametrize("loaded", [True, False])
async def test_delete_error_report_returns_success(tmp_path, loaded):
    bot = bot_for(tmp_path)
    manager = bot.skill_manager
    path = manager.skills_dir / "error_report.py"
    path.write_text(code("error_report") if loaded else "invalid Python syntax here")
    manager._load_all()
    assert manager.has_skill("error_report") is loaded
    async with TestClient(TestServer(app_for(bot))) as client:
        response = await client.delete("/api/skills/error_report")
        assert not path.exists() and manager.list_skills() == []
        assert response.status == 200
        assert await response.json() == {"result": "Skill 'error_report' deleted."}
        assert (await client.delete("/api/skills/error_report")).status == 404


@pytest.mark.parametrize("method, suffix, handler", [
    ("DELETE", "", "delete_skill"),
    ("POST", "/enable", "enable_skill"),
    ("POST", "/disable", "disable_skill"),
])
@pytest.mark.parametrize("result, status", [
    (ToolFailure("Skill unavailable."), 404),
    ("Success. Optional settings not found.", 200),
])
async def test_skill_mutation_status_uses_marker_not_words(
    tmp_path, monkeypatch, method, suffix, handler, result, status,
):
    bot = bot_for(tmp_path)
    bot.skill_manager.create_skill("demo", code())
    monkeypatch.setattr(bot.skill_manager, handler, MagicMock(return_value=result))
    async with TestClient(TestServer(app_for(bot))) as client:
        response = await client.request(method, f"/api/skills/demo{suffix}")
        assert response.status == status
        assert await response.json() == {"result": result}


async def test_failed_delete_is_web_only_and_clears_disk_error_restart(tmp_path):
    bot = bot_for(tmp_path)
    manager = bot.skill_manager
    path = manager.skills_dir / "broken.py"
    path.write_text("invalid Python syntax here")
    manager._load_all()
    handler = SkillTools(skill_manager=manager, tool_catalog=bot.tool_catalog,
                         prompt_builder=bot.prompt_builder, channel_state=None)
    result, _ = await handler.dispatch(
        "delete_skill", {"name": "broken"}, message=SimpleNamespace(), user_id="fixture",
        skill_file_delivery="send", effects=SimpleNamespace(rebuild_system_prompt=False))
    assert "not found" in result and path.exists()
    assert "broken.py" in manager.definition_errors
    async with TestClient(TestServer(app_for(bot))) as client:
        assert (await client.delete("/api/skills/broken")).status == 200
        assert not path.exists() and "broken.py" not in manager.definition_errors
        assert await (await client.get("/api/skills")).json() == []
        assert (await client.delete("/api/skills/broken")).status == 404
    assert SkillManager(str(manager.skills_dir), MagicMock()).list_skills() == []


async def test_failed_delete_unlink_failure_preserves_card(tmp_path, monkeypatch):
    bot = bot_for(tmp_path)
    path = bot.skill_manager.skills_dir / "broken.py"
    path.write_text("invalid Python syntax here")
    bot.skill_manager._load_all()
    original = Path.unlink

    def denied(candidate, *args, **kwargs):
        if candidate == path:
            raise PermissionError("fixture refuses deletion")
        return original(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", denied)
    async with TestClient(TestServer(app_for(bot))) as client:
        assert (await client.delete("/api/skills/broken")).status == 500
        assert path.exists() and "broken.py" in bot.skill_manager.definition_errors
        assert (await (await client.get("/api/skills")).json())[0]["status"] == "error"


@pytest.mark.parametrize("enabled", [True, False])
async def test_api_activation_storage_failure_has_no_published_change(
    tmp_path, monkeypatch, enabled
):
    bot = bot_for(tmp_path)
    manager = bot.skill_manager
    manager.create_skill("demo", code())
    if not enabled:
        manager.disable_skill("demo")
    prompt_before = bot.prompt_builder.cached_skills_list_text()
    catalog_before = bot.tool_catalog.merged_definitions()

    def denied(*args):
        raise PermissionError("fixture refuses ledger write")

    monkeypatch.setattr("src.tools.skill_manager.os.replace", denied)
    route = "disable" if enabled else "enable"
    async with TestClient(TestServer(app_for(bot))) as client:
        assert (await client.post(f"/api/skills/demo/{route}")).status == 500
    assert manager.is_enabled("demo") == enabled
    assert SkillManager(str(manager.skills_dir), MagicMock()).is_enabled("demo") == enabled
    assert bot.prompt_builder.cached_skills_list_text() == prompt_before
    assert bot.tool_catalog.merged_definitions() == catalog_before


def test_failed_delete_never_removes_loaded_alias_or_user_path(tmp_path):
    manager = bot_for(tmp_path).skill_manager
    artifact = manager.skills_dir / "custom_filename.py"
    artifact.write_text(code())
    manager._load_all()
    # A failed edit may leave a diagnostic on the filename of a loaded module.
    manager.definition_errors[artifact.name] = "rejected edit"
    assert "not found" in manager.delete_failed_skill("custom_filename")
    assert artifact.exists() and manager.has_skill("demo")
    assert "not found" in manager.delete_failed_skill("../custom_filename")
    assert "not found" in manager.delete_failed_skill("demo")


def test_failed_delete_clears_stale_record_when_file_already_removed(tmp_path):
    manager = bot_for(tmp_path).skill_manager
    path = manager.skills_dir / "broken.py"
    path.write_text("invalid Python syntax here")
    manager._load_all()
    path.unlink()
    assert "deleted" in manager.delete_failed_skill("broken")
    assert "broken.py" not in manager.definition_errors


@pytest.mark.parametrize("result, failed", [
    ("Skill 'backup' completed", False),   # a healthy skill's own words
    ("Error: disk full", True),            # settles as a failure in a real call too
])
async def test_skill_test_route_uses_the_real_failure_settlement(tmp_path, result, failed):
    bot = bot_for(tmp_path)
    bot.skill_manager.create_skill("demo", code(result=result))
    async with TestClient(TestServer(app_for(bot))) as client:
        tested = await (await client.post("/api/skills/demo/test")).json()
    assert tested == {"result": result, "is_error": failed}


async def test_skill_test_route_reports_a_permission_denial_as_an_error(tmp_path, monkeypatch):
    bot = bot_for(tmp_path)
    bot.skill_manager.create_skill("demo", code())
    monkeypatch.setattr("src.tools.output_authorization.tool_scope_allows", lambda name: False)
    async with TestClient(TestServer(app_for(bot))) as client:
        tested = await (await client.post("/api/skills/demo/test")).json()
    assert tested["is_error"] is True and tested["result"].startswith("Permission denied")


@pytest.mark.parametrize("method", ["POST", "PUT"])
async def test_web_skill_initializes_thread_bound_objects_where_it_runs(tmp_path, method):
    bot = bot_for(tmp_path)
    if method == "PUT":
        bot.skill_manager.create_skill("demo", code())
    source = code().replace("return 'ok'", "return str(db.execute('SELECT 1').fetchone()[0])")
    source += "import sqlite3\ndb = sqlite3.connect(':memory:')"
    path = "/api/skills" if method == "POST" else "/api/skills/demo"
    async with TestClient(TestServer(app_for(bot))) as client:
        response = await client.request(method, path, json={"name": "demo", "code": source})
        assert response.status in (200, 201)
        result = await (await client.post("/api/skills/demo/test")).json()
        assert result == {"result": "1", "is_error": False}


@pytest.mark.parametrize("method", ["POST", "PUT"])
async def test_a_slow_skill_save_does_not_stop_everything_else(tmp_path, monkeypatch, method):
    """#863: saving a skill can run pip install, which held up the whole process."""
    bot = bot_for(tmp_path)
    manager = bot.skill_manager
    manager.create_skill("demo", code())
    installing, installed = threading.Event(), threading.Event()
    finished_in_time = []
    prepare = manager._prepare_dependencies

    def slow_install(path, source):
        installing.set()
        finished_in_time.append(installed.wait(5))
        return prepare(path, source)

    monkeypatch.setattr(manager, "_prepare_dependencies", slow_install)
    name, path = ("new", "/api/skills") if method == "POST" else ("demo", "/api/skills/demo")
    async with TestClient(TestServer(app_for(bot))) as client:
        saving = asyncio.create_task(client.request(
            method, path, json={"name": name, "code": code(name, "saved")}))
        assert await asyncio.to_thread(installing.wait, 5)
        assert (await client.get("/api/skills")).status == 200  # answered meanwhile
        # A second change waits for the first, so neither can undo the other.
        deleting = asyncio.create_task(client.delete(f"/api/skills/{name}"))
        await asyncio.sleep(0.05)
        assert not deleting.done()
        installed.set()
        assert (await saving).status in (200, 201)
        assert (await deleting).status == 200
    assert finished_in_time == [True]
    assert name not in manager._skills


async def test_a_change_never_crosses_one_that_is_still_loading(tmp_path, monkeypatch):
    """Chat deleted a skill while the WebUI was saving it: the file was gone, but the
    skill was back when its packages had been installed."""
    bot = bot_for(tmp_path)
    manager = bot.skill_manager
    manager.create_skill("demo", code())
    manager.create_skill("other", code("other"))
    chat = SkillTools(skill_manager=manager, tool_catalog=bot.tool_catalog,
                      prompt_builder=bot.prompt_builder, channel_state=None)
    installing, installed = threading.Event(), threading.Event()

    def slow_install(_packages):
        installing.set()
        assert installed.wait(5)
        return [], [], []

    async def in_chat(tool, **args):
        result, _ = await chat.dispatch(tool, args, message=None, user_id="u",
                                        skill_file_delivery="send", effects=SimpleNamespace())
        return result

    monkeypatch.setattr("src.tools.skill_manager.resolve_dependencies", slow_install)
    needs_package = code(result="new").replace('"demo", "desc', '"demo", "dependencies": '
                                               '["anything"], "desc')
    async with TestClient(TestServer(app_for(bot))) as client:
        # Saved in the WebUI, changed in chat.
        saving = asyncio.create_task(client.put("/api/skills/demo", json={"code": needs_package}))
        assert await asyncio.to_thread(installing.wait, 5)
        for tool, args in (("delete_skill", {}), ("disable_skill", {}),
                           ("edit_skill", {"code": code(result="chat")})):
            refused = await in_chat(tool, name="demo", **args)
            assert is_tool_failure(refused) and "still being saved" in refused
        assert await in_chat("delete_skill", name="other") == "Skill 'other' deleted."
        installed.set()
        assert (await saving).status == 200
        assert (manager.skills_dir / "demo.py").read_text() == needs_package.strip()
        assert manager.is_enabled("demo")

        # Saved in chat, changed in the WebUI.
        installing.clear()
        installed.clear()
        saving = asyncio.create_task(in_chat("edit_skill", name="demo", code=needs_package))
        assert await asyncio.to_thread(installing.wait, 5)
        for method, path, body in (("DELETE", "", None), ("POST", "/disable", None),
                                   ("PUT", "", {"code": code()})):
            response = await client.request(method, f"/api/skills/demo{path}", json=body)
            assert response.status == 409
            assert "still being saved" in (await response.json())["result"]
        installed.set()
        assert "updated" in await saving

        assert await in_chat("delete_skill", name="demo") == "Skill 'demo' deleted."
    assert not (manager.skills_dir / "demo.py").exists() and not manager.has_skill("demo")


@pytest.mark.parametrize("save", ["web", "chat", "chat-create"])
async def test_config_write_uses_the_published_schema(tmp_path, monkeypatch, save):
    bot = bot_for(tmp_path)
    manager = bot.skill_manager
    definition = {
        "name": "demo", "description": "demo", "input_schema": {"type": "object"},
        "config_schema": {"properties": {"limit": {"type": "string"}}},
    }
    if save != "chat-create":
        manager.create_skill("demo", f"SKILL_DEFINITION = {definition!r}\n"
                             "async def execute(inp, context): return 'old'")
    definition["config_schema"]["properties"]["limit"]["type"] = "integer"
    definition["dependencies"] = ["anything"]
    candidate = (f"SKILL_DEFINITION = {definition!r}\n"
                 "async def execute(inp, context): return str(1 + context.get_config('limit', 0))")
    started, release = threading.Event(), threading.Event()

    def install(_packages):
        started.set()
        assert release.wait(5)
        return [], [], []

    monkeypatch.setattr("src.tools.skill_manager.resolve_dependencies", install)
    async with TestClient(TestServer(app_for(bot))) as client:
        if save == "web":
            saving = asyncio.create_task(client.put("/api/skills/demo", json={"code": candidate}))
        else:
            chat = SkillTools(skill_manager=manager, tool_catalog=bot.tool_catalog,
                              prompt_builder=bot.prompt_builder, channel_state=None)
            saving = asyncio.create_task(chat.dispatch(
                "edit_skill" if save == "chat" else "create_skill",
                {"name": "demo", "code": candidate}, message=None, user_id="u",
                skill_file_delivery="send", effects=SimpleNamespace()))
        try:
            assert await asyncio.to_thread(started.wait, 5)
            url = "/api/skills/demo/config"
            changing = asyncio.create_task(client.put(url, json={"config": {"limit": "ten"}}))
            if save == "web":
                await asyncio.wait({changing}, timeout=0.05)
                assert not changing.done()
            else:
                response = await asyncio.wait_for(changing, 2)
                assert response.status == 409
                assert "still being saved" in (await response.json())["errors"][0]
        finally:
            release.set()
            await saving
        if save == "web":
            response = await changing
            assert response.status == 400
            assert "expected integer" in (await response.json())["errors"][0]
        assert not manager._config_path("demo").exists()
        assert await manager.execute("demo", {}) == "1"
        assert (await client.put(url, json={"config": {"limit": 5}})).status == 200
        assert await manager.execute("demo", {}) == "6"
        assert (await client.put("/api/skills/missing/config", json={})).status == 404


async def test_export_and_web_readers_never_see_a_rejected_save(tmp_path, monkeypatch):
    bot = bot_for(tmp_path)
    manager = bot.skill_manager
    manager.create_skill("demo", code())
    state = SimpleNamespace(pending_files={})
    chat = SkillTools(skill_manager=manager, tool_catalog=bot.tool_catalog,
                      prompt_builder=bot.prompt_builder, channel_state=state)
    started, release = threading.Event(), threading.Event()

    def install(_packages):
        started.set()
        assert release.wait(5)
        return [], [], []

    monkeypatch.setattr("src.tools.skill_manager.resolve_dependencies", install)
    candidate = code(result="bad").replace('"description":', '"dependencies":["x"], "description":')
    candidate += "raise ImportError('not installed')"
    async with TestClient(TestServer(app_for(bot))) as client:
        async def read_all():
            await chat.dispatch("export_skill", {"name": "demo"}, user_id="u",
                                message=SimpleNamespace(channel=SimpleNamespace(id=42)),
                                skill_file_delivery="stage", effects=SimpleNamespace())
            assert state.pending_files["42"].pop() == (code().encode(), "demo.py")
            assert (await (await client.get("/api/skills")).json())[0]["code"] == code()
            assert (await (await client.get("/api/skills/demo")).json())["code"] == code()
            assert await manager.execute("demo", {}) == "ok"

        saving = asyncio.create_task(client.put("/api/skills/demo", json={"code": candidate}))
        try:
            assert await asyncio.to_thread(started.wait, 5)
            await read_all()
            restarted = SkillManager(str(manager.skills_dir), MagicMock())
            assert await restarted.execute("demo", {}) == "ok"
        finally:
            release.set()
            response = await saving
        assert response.status == 400
        await read_all()
