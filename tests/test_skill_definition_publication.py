"""Malformed runtime definitions cannot enter the production skill catalog."""

import pickle
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.tools.skill_manager import SkillManager


def source(name="example", **changes):
    definition = {
        "name": name,
        "description": "A healthy tool",
        "input_schema": {"type": "object", "properties": {}},
    }
    definition.update(changes)
    return f"SKILL_DEFINITION = {definition!r}\nasync def execute(inp, context): return 'ok'\n"


@pytest.mark.parametrize("changes", [
    {"name": []}, {"description": 5}, {"input_schema": 5},
    {"input_schema": {"type": "object", "properties": {"x": {"type": "bogus"}}}},
    {"input_schema": {"type": "object", "properties": {}, "required": ["missing"]}},
])
def test_bad_startup_definition_isolated(tmp_path, changes):
    (tmp_path / "good.py").write_text(source("good"))
    (tmp_path / "bad.py").write_text(source(**changes))
    manager = SkillManager(str(tmp_path), MagicMock())
    assert [d["name"] for d in manager.get_tool_definitions()] == ["good"]
    assert "bad.py" in manager.definition_errors


def test_rejected_create_and_edit_preserve_working_object(tmp_path):
    manager = SkillManager(str(tmp_path), MagicMock())
    assert "failed to load" in manager.create_skill("bad", source("bad", description=1))
    assert not manager.has_skill("bad")
    original = source()
    manager.create_skill("example", original)
    working = manager._skills["example"]
    assert "Reverted" in manager.edit_skill("example", source(description=1))
    assert manager._skills["example"] is working
    assert (tmp_path / "example.py").read_text() == original


def test_dynamic_trusted_definition_still_loads(tmp_path):
    manager = SkillManager(str(tmp_path), MagicMock())
    code = source() + "SKILL_DEFINITION['description'] = str(123)\n"
    assert "successfully" in manager.create_skill("example", code)
    assert manager.get_tool_definitions()[0]["description"] == "123"


@pytest.mark.parametrize("mode", ["create", "edit", "repair"])
def test_failed_publication_preserves_file_module_and_diagnostics(tmp_path, monkeypatch, mode):
    path = tmp_path / "publish.py"
    if mode != "create":
        path.write_text(source("publish") if mode == "edit" else "bad syntax")
    manager = SkillManager(str(tmp_path), MagicMock())
    before = {p: p.read_bytes() for p in tmp_path.glob("*.py")}
    errors = manager.definition_errors.copy()
    old = manager._skills.get("publish")
    module = sys.modules.get("odin_skill_publish")
    files = set(tmp_path.iterdir())
    candidate = source("publish", description="new")

    def denied(temp, destination):
        assert Path(temp).parent == tmp_path and destination == path
        assert Path(temp).read_text() == candidate
        assert {p: p.read_bytes() for p in tmp_path.glob("*.py")} == before
        assert sys.modules.get("odin_skill_publish") is module
        raise PermissionError("not writable")

    monkeypatch.setattr("src.tools.skill_manager.os.replace", denied)
    save = manager.edit_skill if old else manager.create_skill
    assert "Failed to write skill file: not writable" in save("publish", candidate)
    assert set(tmp_path.iterdir()) == files
    assert {p: p.read_bytes() for p in tmp_path.glob("*.py")} == before
    assert manager._skills.get("publish") is old
    assert manager.definition_errors == errors
    assert sys.modules.get("odin_skill_publish") is module


async def test_candidate_runs_with_its_final_path_and_module_name(tmp_path):
    manager = SkillManager(str(tmp_path), MagicMock())
    assert "created" in manager.create_skill("paths", source("paths") + "version = 'old'")
    original = sys.modules["odin_skill_paths"]
    assert original.__name__ == "odin_skill_paths"
    path = tmp_path / "paths.py"
    candidate = source("paths") + f"""
import sys
from dataclasses import dataclass
assert __file__ == {str(path)!r}
assert __name__ == __spec__.name == 'odin_skill_paths'
version = 'new'
assert sys.modules[__name__].version == version
@dataclass
class Row:
    value: str
async def execute(inp, context):
    return Row(version).value
"""
    assert "Reverted" in manager.edit_skill("paths", candidate + "raise RuntimeError()")
    assert sys.modules["odin_skill_paths"] is original
    assert "updated" in manager.edit_skill("paths", candidate)
    assert sys.modules["odin_skill_paths"].version == "new"
    assert path.read_text() == candidate
    assert await manager.execute("paths", {}) == "new"
    manager.delete_skill("paths")
    assert "odin_skill_paths" not in sys.modules


def test_class_pickled_after_edit_loads_after_restart_by_file_stem(tmp_path):
    (tmp_path / "custom.py").write_text(source("records"))
    manager = SkillManager(str(tmp_path), MagicMock())
    assert "updated" in manager.edit_skill("records", source("records") + "class Row: pass")
    data = pickle.dumps(sys.modules["odin_skill_custom"].Row())
    manager._unload_skill("records")

    restarted = SkillManager(str(tmp_path), MagicMock())
    assert isinstance(pickle.loads(data), sys.modules["odin_skill_custom"].Row)
    restarted.delete_skill("records")


async def test_url_install_uses_runtime_publication_boundary(tmp_path, monkeypatch):
    manager = SkillManager(str(tmp_path), MagicMock())
    body = source("downloaded", description=5).encode()
    monkeypatch.setattr("src.tools.safe_fetch.safe_fetch", AsyncMock(
        return_value=MagicMock(status=200, body=body),
    ))
    result = await manager.install_from_url("https://example.com/downloaded.py")
    assert "failed to load" in result
    assert manager.get_tool_definitions() == []
    assert not (tmp_path / "downloaded.py").exists()


async def test_mismatched_create_cannot_unload_another_working_skill(tmp_path):
    manager = SkillManager(str(tmp_path), MagicMock())
    manager.create_skill("example", source())
    working = manager._skills["example"]
    module = sys.modules[working.module_name]
    result = manager.create_skill("other", source())
    assert "failed to load" in result or "doesn't match" in result
    assert manager._skills["example"] is working
    assert sys.modules[working.module_name] is module
    assert "odin_skill_other" not in sys.modules
    assert await working.execute_fn({}, None) == "ok"


async def test_same_size_same_timestamp_edit_validates_current_source(tmp_path):
    import os

    manager = SkillManager(str(tmp_path), MagicMock())
    original = source()
    manager.create_skill("example", original)
    working = manager._skills["example"]
    module = sys.modules[working.module_name]
    path = tmp_path / "example.py"
    stamp = path.stat().st_mtime
    # Importlib's timestamp cache uses whole seconds and source byte length.
    # Keep both stable so this tests the actual edit publication, not cache luck.
    invalid = original.replace("'A healthy tool'", "1234567890123456")
    assert len(invalid) == len(original)
    from unittest.mock import patch
    real_write = type(path).write_text

    def stable_write(file, content, *args, **kwargs):
        result = real_write(file, content, *args, **kwargs)
        os.utime(file, (stamp, stamp))
        return result

    with patch.object(type(path), "write_text", stable_write):
        assert "Reverted" in manager.edit_skill("example", invalid)
    assert manager._skills["example"] is working
    assert sys.modules[working.module_name] is module
    assert path.read_text() == original
    assert await working.execute_fn({}, None) == "ok"
