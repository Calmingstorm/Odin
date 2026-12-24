"""#903: private names are not reservations, or even observable by other users."""

import asyncio
import json

import pytest

from src.tools.execution_outcome import ToolFailure
from src.tools.executor import ToolExecutor
from tests.test_handlers_state_lists import _make


def request(action, owner=None, item="item", name=" Todo "):
    args = {"action": action, "list_name": name, "items": [item]}
    if owner is not None:
        args["owner"] = owner
    return args


async def test_two_owners_and_shared_through_executor(tmp_path):
    ex = ToolExecutor(memory_path=str(tmp_path / "memory.json"))

    async def call(user, *args):
        result = await ex.execute("manage_list", request(*args), user_id=user)
        assert result.ok, result.output
        return result.output

    await call("alice", "add", "personal", "call mum")
    await call("bob", "add", "personal", "buy milk")
    assert "[shared]" in await call("bob", "add", "shared_only", "post rota")
    for user, own, other in [("alice", "call mum", "buy milk"), ("bob", "buy milk", "call mum")]:
        assert await call(user, "list_all") == (
            "**Your Lists**\n\n- **todo** (1 items) [personal]\n- **todo** (1 items) [shared]"
        )
        result = await call(user, "show")
        assert "[personal]" in result and own in result and other not in result
        assert "post rota" not in result
    assert "[personal]" in await call("alice", "add", "shared", "secret")
    for user in ("carol", None):
        assert "post rota" in await call(user, "show")
        assert "secret" not in await call(user, "show")
        assert "[personal]" not in await call(user, "list_all")


@pytest.mark.parametrize("owner", [None, "personal", "shared", "shared_only"])
async def test_all_actions_select_the_same_scope_and_say_which(tmp_path, owner):
    st, _ = _make(tmp_path)
    call = st._handle_manage_list
    await call(request("add", "shared", "public"), user_id="me")
    result = await call(request("add", "personal", "private"), user_id="me")
    assert "[personal]" in result and "public" not in result
    shared = owner == "shared_only"
    other = "personal" if shared else "shared_only"
    untouched = await call(request("show", other), user_id="me")
    for action, fragment in [
        ("show", "public" if shared else "private"), ("add", "Added"),
        ("mark_done", "Marked done"), ("mark_undone", "Marked undone"),
        ("remove", "Removed"), ("clear", "Cleared 1"), ("clear", "already empty"),
        ("show", "is empty"), ("delete", "Deleted"),
    ]:
        result = await call(request(action, owner), user_id="me")
        assert fragment in result and not isinstance(result, ToolFailure)
        assert ("[shared]" if shared else "[personal]") in result
        if action != "delete":
            assert await call(request("show", other), user_id="me") == untouched
    remaining = await call(request("show"), user_id="me")
    assert ("private" if shared else "public") in remaining


@pytest.mark.parametrize("owner", [None, "personal", "shared", "shared_only"])
async def test_hidden_and_absent_indistinguishable_even_after_writes(tmp_path, owner):
    async def observe(path, hidden):
        st, _ = _make(path)
        if hidden:
            await st._handle_manage_list(request("add", "personal", "secret"), user_id="alice")
        results = []
        for action in ("list_all", "show", "remove", "clear", "mark_done", "mark_undone",
                       "delete", "unknown", "add", "list_all", "show", "delete", "list_all"):
            result = await st._handle_manage_list(request(action, owner), user_id="bob")
            results.append((type(result), str(result)))
        if hidden:
            assert "secret" in await st._handle_manage_list(request("show"), user_id="alice")
        return results

    assert await observe(tmp_path / "hidden", True) == await observe(tmp_path / "empty", False)


@pytest.mark.parametrize("user", [None, "", "shared"])
async def test_personal_never_publishes_without_an_identity(tmp_path, user):
    st, _ = _make(tmp_path)
    call = st._handle_manage_list
    for existing in (False, True):
        if existing:
            await call(request("add", item="public"))
        before = st._load_lists()
        result = await call(request("add", "personal", "secret"), user_id=user)
        assert isinstance(result, ToolFailure) and "user" in result
        for action in ("show", "remove", "clear", "mark_done", "mark_undone", "delete"):
            assert "public" not in await call(request(action, "personal", "public"), user_id=user)
        assert st._load_lists() == before


async def test_legacy_store_and_aliases_are_ordinary_lists_on_rollback(tmp_path):
    path = tmp_path / "lists.json"
    original = {
        "todo": {"owner": "alice", "items": [{"name": "original", "done": True}]},
        "todo (2)": {"owner": "shared", "items": [{"name": "keep"}]},
        "old": {"items": [{"name": "legacy"}]},
    }
    path.write_text(json.dumps(original))
    st, _ = _make(tmp_path)
    assert "original" in await st._handle_manage_list(request("show"), user_id="alice")
    assert "legacy" in await st._handle_manage_list(request("show", name="old"), user_id="bob")
    assert path.read_text() == json.dumps(original)
    await st._handle_manage_list(request("add", "personal", "mine"), user_id="bob")
    await st._handle_manage_list(request("add", "shared_only", "ours"), user_id="bob")
    flat = json.loads(path.read_text())
    assert len(flat) == len(original) + 2
    assert all(flat[key] == value for key, value in original.items())
    alias = next(key for key, entry in flat.items() if entry.get("owner") == "bob")
    assert alias == alias.strip().lower() and "bob" not in alias
    # A 4.42 edit by the owner keeps extra fields; the old spelling is not a lookup bypass.
    flat[alias]["items"].append({"name": "rollback edit"})
    path.write_text(json.dumps(flat))
    call = _make(tmp_path)[0]._handle_manage_list
    assert "rollback edit" in await call(request("show"), user_id="bob")
    assert "mine" not in await call(request("show", name=alias), user_id="bob")
    await call(request("add", name=alias, item="real name"), user_id="eve")
    assert "real name" in await call(request("show", name=alias), user_id="eve")
    assert "mine" in await call(request("show"), user_id="bob")
    assert "ours" in await call(request("show"), user_id="eve")


async def test_colliding_adds_are_serialized(tmp_path):
    st, _ = _make(tmp_path)
    await asyncio.gather(*(
        st._handle_manage_list(request("add", "personal", f"task-{i}"), user_id=f"u{i % 3}")
        for i in range(30)
    ))
    for i in range(3):
        output = await st._handle_manage_list(request("show"), user_id=f"u{i}")
        assert output.count("task-") == 10
        assert f"task-{i} " in output


async def test_name_recreated_during_downgrade_does_not_hide_an_edit(tmp_path):
    st, _ = _make(tmp_path)
    call = st._handle_manage_list
    await call(request("add", "personal", "private"), user_id="alice")
    await call(request("add", "shared_only", "household"), user_id="alice")
    await call(request("delete"), user_id="alice")
    # 4.42 knows the shared list by its alias. Add another 'todo' under the now-free key.
    flat = st._load_lists()
    flat["todo"] = {"owner": "shared", "items": [{"name": "second"}]}
    st._save_lists(flat)
    assert "household" in await call(request("show"))
    assert "second" in await call(request("show", name="todo (2)"))
    assert "Deleted" in await call(request("delete", name="todo (2)"))
    assert "household" in await call(request("show"))
