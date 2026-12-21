"""Coverage for src/tools/handlers/state.py list + memory ops (RFC-006 P21, safe).

StateTools instantiated via HandlerBase.__new__ with only the touched deps
(memory_path / memory_lock / lists_lock accessors + load/save memory callables).
manage_list runs against a REAL tmp lists.json; memory_manage runs against an
in-memory dict. Covers every list action, the grocery migration, and the
memory save/get/list/delete/eviction paths. SAFE: dict logic + tmp-file I/O only.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.tools.execution_outcome import ToolFailure
from src.tools.handlers.state import StateTools


def _make(tmp_path, memory=None):
    memory = memory if memory is not None else {}
    mlock, llock = asyncio.Lock(), asyncio.Lock()
    deps = SimpleNamespace(
        memory_path=lambda: tmp_path / "memory.json",
        memory_lock=lambda: mlock,
        lists_lock=lambda: llock,
    )
    st = StateTools.__new__(StateTools)
    st._deps = deps  # type: ignore[assignment]  # SimpleNamespace fake of HandlerDeps
    st._load_all_memory = lambda: json.loads(json.dumps(memory))  # type: ignore[attr-defined]

    def _save(m):
        memory.clear()
        memory.update(m)

    st._save_all_memory = _save  # type: ignore[attr-defined]
    return st, memory


class TestMemoryManage:
    async def test_requires_action(self, tmp_path):
        st, _ = _make(tmp_path)
        assert "requires an 'action'" in await st._handle_memory_manage({})

    async def test_save_get_list_delete(self, tmp_path):
        st, mem = _make(tmp_path)
        assert "Saved global note 'k'" in await st._handle_memory_manage(
            {"action": "save", "key": "k", "value": "v", "scope": "global"})
        assert "**k** (global): v" in await st._handle_memory_manage(
            {"action": "get", "key": "k"})
        assert "Global notes" in await st._handle_memory_manage({"action": "list"})
        assert "Deleted global note 'k'" in await st._handle_memory_manage(
            {"action": "delete", "key": "k"})
        assert "No note found" in await st._handle_memory_manage({"action": "get", "key": "k"})

    async def test_personal_scope_and_missing_key(self, tmp_path):
        st, _ = _make(tmp_path)
        await st._handle_memory_manage(
            {"action": "save", "key": "p", "value": "pv"}, user_id="u1")   # personal
        assert "(personal): pv" in await st._handle_memory_manage(
            {"action": "get", "key": "p"}, user_id="u1")
        assert "'key' is required" in await st._handle_memory_manage({"action": "get"})
        assert "required for save" in await st._handle_memory_manage({"action": "save", "key": "x"})
        assert "Unknown memory action" in await st._handle_memory_manage({"action": "bogus"})


class TestManageList:
    async def test_add_show_and_list_all(self, tmp_path):
        st, _ = _make(tmp_path)
        out = await st._handle_manage_list(
            {"action": "add", "list_name": "Groceries", "items": ["Milk", "Eggs", "milk"]},
            user_id="u1")
        assert "Added to 'groceries': Milk, Eggs" in out and "Already on the list: milk" in out
        assert "Milk" in await st._handle_manage_list(
            {"action": "show", "list_name": "groceries"}, user_id="u1")
        assert "groceries" in await st._handle_manage_list({"action": "list_all"}, user_id="u1")

    async def test_remove_mark_done_undone_clear(self, tmp_path):
        st, _ = _make(tmp_path)
        await st._handle_manage_list(
            {"action": "add", "list_name": "todo", "items": ["Task A", "Task B"]}, user_id="u1")
        assert "Marked done: Task A" in await st._handle_manage_list(
            {"action": "mark_done", "list_name": "todo", "items": ["task a"]}, user_id="u1")
        assert "Marked undone: Task A" in await st._handle_manage_list(
            {"action": "mark_undone", "list_name": "todo", "items": ["task a"]}, user_id="u1")
        assert "Removed from 'todo': Task B" in await st._handle_manage_list(
            {"action": "remove", "list_name": "todo", "items": ["task b"]}, user_id="u1")
        assert "Cleared 1 item" in await st._handle_manage_list(
            {"action": "clear", "list_name": "todo"}, user_id="u1")

    async def test_guards_and_access(self, tmp_path):
        st, _ = _make(tmp_path)
        assert "list_name is required" in await st._handle_manage_list(
            {"action": "show", "list_name": ""}, user_id="u1")
        assert "Unknown action" in await st._handle_manage_list(
            {"action": "frobnicate", "list_name": "x"}, user_id="u1")
        assert "No lists exist yet" in await st._handle_manage_list(
            {"action": "list_all"}, user_id="u1")
        # a personal list owned by someone else is invisible to another user
        await st._handle_manage_list(
            {"action": "add", "list_name": "secret", "items": ["x"], "owner": "personal"},
            user_id="owner")
        assert "don't have access" in await st._handle_manage_list(
            {"action": "show", "list_name": "secret"}, user_id="intruder")

    async def test_grocery_migration(self, tmp_path):
        st, _ = _make(tmp_path)
        # legacy grocery_list.json next to memory.json is migrated on first load
        old = tmp_path / "grocery_list.json"
        old.write_text(json.dumps({"items": [{"name": "Bread", "added_by": "u1"}]}))
        out = await st._handle_manage_list({"action": "show", "list_name": "grocery"}, user_id="u1")
        assert "Bread" in out
        assert (tmp_path / "lists.json").exists()   # migration persisted


@pytest.mark.parametrize("action", ["remove", "mark_done", "mark_undone"])
class TestListItemMatching:
    def _seed(self, tmp_path, action, names):
        st, _ = _make(tmp_path)
        items = [{"name": name, "done": action == "mark_undone"} for name in names]
        st._save_lists({"l": {"owner": "shared", "items": items}})
        return st, items

    @pytest.mark.parametrize("query, index", [(" mILk ", 1), ("Choc", 2)])
    async def test_exact_name_or_unique_substring(self, tmp_path, action, query, index):
        st, expected = self._seed(tmp_path, action, ["Oat milk", "Milk", "Milk chocolate"])
        request = {"action": action, "list_name": "l", "items": [query]}
        await st._handle_manage_list(request, user_id="u1")
        if action == "remove":
            expected.pop(index)
        else:
            expected[index]["done"] = action == "mark_done"
        assert st._load_lists()["l"]["items"] == expected

        if action != "remove":
            # Repeating a mark must not fall through to a different item.
            await st._handle_manage_list(request, user_id="u1")
            assert st._load_lists()["l"]["items"] == expected

    async def test_ambiguous_substring_lists_candidates_without_changes(self, tmp_path, action):
        st, items = self._seed(tmp_path, action, ["Oat milk", "Milk chocolate"])
        out = await st._handle_manage_list(
            {"action": action, "list_name": "l", "items": ["milk"]}, user_id="u1")
        assert st._load_lists()["l"]["items"] == items
        summary = out.partition("**L List**")[0]
        assert isinstance(out, ToolFailure)
        assert "Ambiguous" in summary and "Oat milk" in summary and "Milk chocolate" in summary


class TestListBatchResolution:
    """Follow-ups to PR #827 from the Odin and Claude reviews."""

    def _seed(self, tmp_path, items):
        st, _ = _make(tmp_path)
        st._save_lists({"l": {"owner": "shared", "items": [
            {"name": name, "done": done} for name, done in items]}})
        return st

    async def _run(self, st, action, names):
        return await st._handle_manage_list(
            {"action": action, "list_name": "l", "items": names}, user_id="u1")

    def _left(self, st):
        return [(i["name"], i["done"]) for i in st._load_lists()["l"]["items"]]

    async def test_ambiguity_note_marks_candidates_removed_by_the_same_request(self, tmp_path):
        st = self._seed(tmp_path, [("Milk", False), ("Milk chocolate", False)])
        out = await self._run(st, "remove", ["Milk", "mi"])
        assert "Removed from 'l': Milk" in out
        assert "'mi' matches Milk chocolate (Milk already removed by this request)" in out
        assert self._left(st) == [("Milk chocolate", False)]

    async def test_partial_name_whose_candidates_were_all_removed_is_not_ambiguous(self, tmp_path):
        st = self._seed(tmp_path, [("Oat milk", False), ("Milk chocolate", False)])
        out = await self._run(st, "remove", ["Oat milk", "Milk chocolate", "milk"])
        assert not isinstance(out, ToolFailure) and "Ambiguous" not in out
        assert self._left(st) == []

    @pytest.mark.parametrize("action, items, expected", [
        ("mark_done", [("Oat milk", True), ("Milk chocolate", False)],
         [("Oat milk", True), ("Milk chocolate", True)]),
        ("mark_undone", [("Oat milk", True), ("Milk chocolate", False)],
         [("Oat milk", False), ("Milk chocolate", False)]),
    ])
    async def test_partial_name_with_one_item_left_to_change_changes_it(
            self, tmp_path, action, items, expected):
        st = self._seed(tmp_path, items)
        out = await self._run(st, action, ["milk"])
        assert not isinstance(out, ToolFailure)
        assert self._left(st) == expected

    async def test_unchanged_names_are_reported_in_request_order(self, tmp_path):
        st = self._seed(tmp_path, [("Milk", True)])
        out = await self._run(st, "mark_done", ["Milk", "Ghost", "ilk"])
        assert "Not found or already done: Milk, Ghost, ilk" in out

    async def test_names_compare_case_folded(self, tmp_path):
        st = self._seed(tmp_path, [("Straße", False), ("Hauptstrasse", False)])
        await self._run(st, "remove", ["STRASSE"])
        assert self._left(st) == [("Hauptstrasse", False)]

    async def test_partial_name_matching_one_repeated_name_acts_on_all_copies(self, tmp_path):
        st = self._seed(tmp_path, [("Oat milk", False), ("Oat milk", False), ("Bread", False)])
        out = await self._run(st, "remove", ["oat"])
        assert not isinstance(out, ToolFailure)
        assert self._left(st) == [("Bread", False)]

    @pytest.mark.parametrize("action, done", [("mark_done", True), ("mark_undone", False)])
    async def test_partial_name_with_nothing_left_to_change_is_a_no_op(
            self, tmp_path, action, done):
        st = self._seed(tmp_path, [("Oat milk", done), ("Milk chocolate", done)])
        out = await self._run(st, action, ["milk"])
        assert not isinstance(out, ToolFailure) and "Ambiguous" not in out
        assert "Not found or" in out and "milk" in out
        assert self._left(st) == [("Oat milk", done), ("Milk chocolate", done)]

    async def test_items_sharing_an_exact_name_act_as_one(self, tmp_path):
        # Duplicates can come from the old grocery-list migration.
        st = self._seed(tmp_path, [("Milk", False), ("Milk", False), ("Bread", False)])
        await self._run(st, "mark_done", ["milk"])
        assert self._left(st) == [("Milk", True), ("Milk", True), ("Bread", False)]
        await self._run(st, "remove", ["Milk"])
        assert self._left(st) == [("Bread", False)]


class TestManageListEdges:
    async def _add(self, st, name="l", items=("real",), user="u1"):
        return await st._handle_manage_list(
            {"action": "add", "list_name": name, "items": list(items)}, user_id=user)

    async def test_repeat_removal_matches_against_the_original_list(self, tmp_path):
        st, _ = _make(tmp_path)
        await self._add(st, items=("Oat milk", "Milk"))
        await st._handle_manage_list(
            {"action": "remove", "list_name": "l", "items": ["Milk", "milk"]}, user_id="u1")
        assert [item["name"] for item in st._load_lists()["l"]["items"]] == ["Oat milk"]

    async def test_ambiguous_mark_with_an_already_done_item_does_not_save(self, tmp_path):
        st, _ = _make(tmp_path)
        await self._add(st, items=("Oat milk", "Milk chocolate", "Bread"))
        request = {"action": "mark_done", "list_name": "l", "items": ["Bread", "milk"]}
        assert "Marked done: Bread" in await st._handle_manage_list(request, user_id="u1")
        with patch.object(st, "_save_lists") as save:
            result = await st._handle_manage_list(request, user_id="u1")
        assert isinstance(result, ToolFailure) and "Ambiguous" in result
        save.assert_not_called()

    async def test_no_items_guards(self, tmp_path):
        st, _ = _make(tmp_path)
        await self._add(st)
        for action, phrase in [("add", "to add"), ("remove", "to remove"),
                               ("mark_done", "as done"), ("mark_undone", "as undone")]:
            out = await st._handle_manage_list(
                {"action": action, "list_name": "l", "items": []}, user_id="u1")
            assert phrase in out

    async def test_blank_name_items_skipped(self, tmp_path):
        st, _ = _make(tmp_path)
        await self._add(st)
        for action in ("add", "remove", "mark_done", "mark_undone"):
            await st._handle_manage_list(
                {"action": action, "list_name": "l", "items": ["   "]}, user_id="u1")  # skipped

    async def test_not_found_and_missing_list(self, tmp_path):
        st, _ = _make(tmp_path)
        await self._add(st)
        assert "Not found" in await st._handle_manage_list(
            {"action": "mark_done", "list_name": "l", "items": ["zzz"]}, user_id="u1")
        assert "Not found" in await st._handle_manage_list(
            {"action": "mark_undone", "list_name": "l", "items": ["zzz"]}, user_id="u1")
        assert "doesn't exist" in await st._handle_manage_list(
            {"action": "mark_undone", "list_name": "nope", "items": ["x"]}, user_id="u1")

    async def test_remove_empties_and_listall_shows_done(self, tmp_path):
        st, _ = _make(tmp_path)
        await self._add(st, name="l", items=("only",))
        assert "now empty" in await st._handle_manage_list(
            {"action": "remove", "list_name": "l", "items": ["only"]}, user_id="u1")
        await self._add(st, name="m", items=("x",))
        await st._handle_manage_list(
            {"action": "mark_done", "list_name": "m", "items": ["x"]}, user_id="u1")
        assert "done)" in await st._handle_manage_list({"action": "list_all"}, user_id="u1")

    async def test_corrupt_lists_and_grocery_tolerated(self, tmp_path):
        st, _ = _make(tmp_path)
        (tmp_path / "lists.json").write_text("{ broken json")           # corrupt lists.json
        assert "No lists exist" in await st._handle_manage_list(
            {"action": "list_all"}, user_id="u1")
        (tmp_path / "lists.json").unlink()
        (tmp_path / "grocery_list.json").write_text("{ broken grocery")  # corrupt migration source
        assert "No lists exist" in await st._handle_manage_list(
            {"action": "list_all"}, user_id="u1")

    async def test_memory_eviction_break_on_self(self, tmp_path):
        st, _ = _make(tmp_path)
        # cap 0 → the just-written key is the oldest, so the eviction loop breaks on it
        with patch("src.tools.handlers.state.MEMORY_MAX_KEYS_PER_SECTION", 0):
            out = await st._handle_memory_manage(
                {"action": "save", "key": "k", "value": "v", "scope": "global"})
        assert "Saved global note 'k'" in out


class TestManageListRefusalsAreFailures:
    """#874: every refusal settles as a failure, as delete and ambiguity already did."""

    async def test_each_refusal_path_returns_a_tool_failure(self, tmp_path):
        st, _ = _make(tmp_path)
        call = st._handle_manage_list
        await call({"action": "add", "list_name": "mine", "items": ["x"], "owner": "personal"},
                   user_id="owner")
        await call({"action": "add", "list_name": "todo", "items": ["a"]}, user_id="u1")
        refusals = [
            ({"action": "show", "list_name": ""}, "list_name is required"),
            ({"action": "show", "list_name": "mine"}, "don't have access"),
            ({"action": "add", "list_name": "todo", "items": []}, "No items specified to add"),
            ({"action": "remove", "list_name": "nope", "items": ["x"]}, "doesn't exist"),
            ({"action": "mark_done", "list_name": "nope", "items": ["x"]}, "doesn't exist"),
            ({"action": "remove", "list_name": "todo", "items": []}, "to remove"),
            ({"action": "mark_undone", "list_name": "todo", "items": []}, "as undone"),
            ({"action": "bogus", "list_name": "todo"}, "Unknown action: bogus"),
        ]
        for request, phrase in refusals:
            result = await call(request, user_id="u1")
            assert isinstance(result, ToolFailure), request
            assert phrase in result

    async def test_corrupt_store_refusal_is_a_failure_and_reads_still_succeed(self, tmp_path):
        st, _ = _make(tmp_path)
        (tmp_path / "lists.json").write_text("{ broken json")
        refused = await st._handle_manage_list(
            {"action": "add", "list_name": "l", "items": ["x"]}, user_id="u1")
        assert isinstance(refused, ToolFailure) and "unreadable or corrupt" in refused
        shown = await st._handle_manage_list({"action": "list_all"}, user_id="u1")
        assert not isinstance(shown, ToolFailure)

    async def test_executor_settles_the_refusals_as_not_ok(self, tmp_path):
        from src.tools.executor import ToolExecutor

        ex = ToolExecutor(memory_path=str(tmp_path / "memory.json"))
        for request in ({"action": "remove", "list_name": "nope", "items": ["x"]},
                        {"action": "add", "list_name": "groceries"},
                        {"action": "bogus", "list_name": "x"}):
            result = await ex.execute("manage_list", request, user_id="u1")
            assert result.ok is False, request
        added = await ex.execute(
            "manage_list", {"action": "add", "list_name": "groceries", "items": ["milk"]},
            user_id="u1")
        assert added.ok is True
