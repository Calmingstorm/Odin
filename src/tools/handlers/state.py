"""State handler domain — memory_manage, manage_list (RFC-004 P6, wave 3).

The LOCK-HEAVY domain, extracted last and alone for isolated review
(plan advisory #2). Locks and the memory path live ON THE EXECUTOR and
are reached by identity through deps — memory PERSISTENCE primitives
(_load_all_memory/_save_all_memory) STAY CORE because prompts.py and the
web API call them on the executor directly; this domain uses them via
passthroughs. MEMORY_MAX_KEYS_PER_SECTION moves here with its only
consumer (its two monkeypatch test sites are re-pointed, declared).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

from ...async_utils import to_thread_settled
from ..execution_outcome import ToolFailure
from .deps import HandlerBase, HandlerDeps

# Max working-memory notes retained per section (global / per-user). The full
# merged map is injected into every system prompt, so this bounds prompt bloat;
# oldest-by-write notes are evicted past the cap.
MEMORY_MAX_KEYS_PER_SECTION = 200


def _visible_lists(lists: dict, user_id: str | None) -> dict[tuple[str, str], str]:
    """Index logical (name, scope) by visibility, never by guessing a storage key."""
    visible: dict[tuple[str, str], str] = {}
    for key, entry in lists.items():
        owner = entry.get("owner")
        if owner in (None, "shared"):
            scope = "shared"
        elif user_id and owner == user_id:
            scope = "personal"
        else:
            continue
        name = entry.get("list_name", key)
        # A downgrade can recreate a vacated name alongside its alias. Keep
        # both reachable on re-upgrade, in their original insertion order.
        suffix = 1
        candidate = name
        while (candidate, scope) in visible:
            suffix += 1
            candidate = f"{name} ({suffix})"
        visible[candidate, scope] = key
    return visible


def _create_list(lists: dict, name: str, owner: str) -> dict:
    """Keep the flat 4.42 format. A collision is a real, editable list even there."""
    entry: dict = {"owner": owner, "items": []}
    key = name
    suffix = 1
    while key in lists:
        suffix += 1
        key = f"{name} ({suffix})"
        entry["list_name"] = name
    lists[key] = entry
    return entry


def _list_key(name: str) -> str:
    """How list item names compare: trimmed and case-folded."""
    return name.strip().casefold()


def _resolve_list_items(
    items: list[dict], names: list[str], eligible: Callable[[dict], bool] | None = None
) -> list[tuple[str, str, list[int]]]:
    """Resolve every requested name against the list as it stands before the change.

    Returns one ``(name, kind, indices)`` per requested name, in request order, where
    kind is ``found``, ``missing`` or ``ambiguous``. An exact (case-insensitive) name
    wins, and items sharing that exact name count as one. Otherwise a partial name
    must identify one item; with ``eligible``, one item the action can change.
    """
    keys = [_list_key(item["name"]) for item in items]
    outcomes: list[tuple[str, str, list[int]]] = []
    for raw in names:
        name = raw.strip()
        if not name:
            continue
        query = _list_key(name)
        matches = [i for i, key in enumerate(keys) if key == query]
        if not matches:
            matches = [i for i, key in enumerate(keys) if query in key]
            # Candidates are distinct names: items sharing a name are one item.
            candidates = {keys[i] for i in matches}
            if len(candidates) > 1 and eligible is not None:
                usable = {keys[i] for i in matches if eligible(items[i])}
                if len(usable) == 1:
                    chosen = usable.pop()
                    matches = [i for i in matches if keys[i] == chosen]
                    candidates = {chosen}
                elif not usable:
                    # Nothing to change: reported as already in that state.
                    candidates = {query}
            if len(candidates) > 1:
                outcomes.append((name, "ambiguous", matches))
                continue
        outcomes.append((name, "found" if matches else "missing", matches))
    return outcomes


class StateTools(HandlerBase):
    def __init__(self, deps: HandlerDeps) -> None:
        super().__init__(deps)
        self._load_all_memory = deps.load_all_memory
        self._save_all_memory = deps.save_all_memory

    @property
    def _memory_path(self) -> Path | None:
        return self._deps.memory_path()

    @property
    def _memory_lock(self):
        return self._deps.memory_lock()

    @property
    def _lists_lock(self):
        return self._deps.lists_lock()

    async def _handle_memory_manage(self, inp: dict, *, user_id: str | None = None) -> str:
        action = inp.get("action")
        if not action:
            return ToolFailure(
                "memory_manage requires an 'action' field. "
                "Valid actions: list, save, get, delete. "
                "Example: {'action': 'get', 'key': 'foo'}."
            )
        scope = inp.get("scope", "personal")
        explicit_scope = inp.get("scope")
        from ...json_store import StoreCorruptError

        async with self._memory_lock:
            if action in ("get", "recall", "read"):
                key = inp.get("key")
                if not key:
                    return ToolFailure("'key' is required for get.")
                try:
                    all_mem = await to_thread_settled(self._load_all_memory)
                except StoreCorruptError as exc:
                    return ToolFailure(
                        "Memory store is currently unreadable or corrupt (a backup copy was "
                        f"preserved). Cannot complete '{action}' to avoid data loss. Details: {exc}"
                    )
                user_key = f"user_{user_id}" if user_id else None
                if explicit_scope != "global" and user_key and key in all_mem.get(user_key, {}):
                    return f"**{key}** (personal): {all_mem[user_key][key]}"
                if explicit_scope != "personal" and key in all_mem.get("global", {}):
                    return f"**{key}** (global): {all_mem['global'][key]}"
                return f"No note found with key '{key}'."

            if action == "list":
                try:
                    all_mem = await to_thread_settled(self._load_all_memory)
                except StoreCorruptError as exc:
                    return ToolFailure(
                        "Memory store is currently unreadable or corrupt (a backup copy was "
                        f"preserved). Cannot complete '{action}' to avoid data loss. Details: {exc}"
                    )
                global_mem = all_mem.get("global", {})
                user_mem = all_mem.get(f"user_{user_id}", {}) if user_id else {}
                lines = []
                if global_mem:
                    lines.append("**Global notes:**")
                    lines.extend(f"- **{k}**: {v}" for k, v in global_mem.items())
                if user_mem:
                    lines.append("**Your personal notes:**")
                    lines.extend(f"- **{k}**: {v}" for k, v in user_mem.items())
                return "\n".join(lines) if lines else "No notes saved yet."

            elif action == "save":
                key = inp.get("key")
                value = inp.get("value")
                if not key or not value:
                    return ToolFailure("Both 'key' and 'value' are required for save.")
                try:
                    all_mem = await to_thread_settled(self._load_all_memory)
                except StoreCorruptError as exc:
                    return ToolFailure(
                        "Memory store is currently unreadable or corrupt (a backup copy was "
                        f"preserved). Cannot complete '{action}' to avoid data loss. Details: {exc}"
                    )
                if scope == "global":
                    section = "global"
                elif user_id:
                    section = f"user_{user_id}"
                else:
                    section = "global"
                section_map = all_mem.setdefault(section, {})
                # Move-to-end + cap: working memory is injected into every
                # system prompt, so it must not grow without bound. Re-inserting
                # gives LRU-by-write order; evict the oldest keys beyond the cap
                # (never the one just written).
                section_map.pop(key, None)
                section_map[key] = value
                evicted = 0
                while len(section_map) > MEMORY_MAX_KEYS_PER_SECTION:
                    oldest = next(iter(section_map))
                    if oldest == key:
                        break
                    del section_map[oldest]
                    evicted += 1
                await to_thread_settled(self._save_all_memory, all_mem)
                scope_label = "global" if section == "global" else "personal"
                suffix = (
                    f" (evicted {evicted} oldest note(s) at cap {MEMORY_MAX_KEYS_PER_SECTION})"
                    if evicted
                    else ""
                )
                return f"Saved {scope_label} note '{key}'.{suffix}"

            elif action == "delete":
                key = inp.get("key")
                if not key:
                    return ToolFailure("'key' is required for delete.")
                try:
                    all_mem = await to_thread_settled(self._load_all_memory)
                except StoreCorruptError as exc:
                    return ToolFailure(
                        "Memory store is currently unreadable or corrupt (a backup copy was "
                        f"preserved). Cannot complete '{action}' to avoid data loss. Details: {exc}"
                    )
                user_key = f"user_{user_id}" if user_id else None
                if explicit_scope != "global" and user_key and key in all_mem.get(user_key, {}):
                    del all_mem[user_key][key]
                    await to_thread_settled(self._save_all_memory, all_mem)
                    return f"Deleted personal note '{key}'."
                elif explicit_scope != "personal" and key in all_mem.get("global", {}):
                    del all_mem["global"][key]
                    await to_thread_settled(self._save_all_memory, all_mem)
                    return f"Deleted global note '{key}'."
                return f"No note found with key '{key}'."

        return ToolFailure(f"Unknown memory action: {action}")

    def _lists_path(self) -> Path | None:
        """Return path to data/lists.json (sibling of memory.json)."""
        if not self._memory_path:
            return None
        return self._memory_path.parent / "lists.json"

    def _load_lists(self) -> dict:
        """Load all lists. Migrates old grocery_list.json on first access.

        Structure: {
            "grocery": {
                "owner": "shared",
                "items": [{"name": "...", "added_by": "...", "added_at": "...", "done": false}, ...]
            },
            ...
        }
        """
        path = self._lists_path()
        if not path:
            return {}
        from ...json_store import load_json_store_safe

        # READ path: corruption degrades (and a corrupt copy is preserved) so a
        # damaged file can't crash; mutations use _load_lists_for_write.
        data, ok = load_json_store_safe(path, container=dict, what="lists.json")
        # An existing empty store is authoritative, including after deleting
        # the final list. Do not resurrect an old grocery migration source.
        if ok and path.exists():
            return data
        # Auto-migrate old grocery_list.json if it exists
        old_grocery = path.parent / "grocery_list.json"
        if old_grocery.exists():
            try:
                old_data = json.loads(old_grocery.read_text())
                old_items = old_data.get("items", [])
                migrated_items = []
                for item in old_items:
                    migrated_items.append(
                        {
                            "name": item.get("name", ""),
                            "added_by": item.get("added_by", ""),
                            "added_at": item.get("added_at", ""),
                            "done": False,
                        }
                    )
                lists = {"grocery": {"owner": "shared", "items": migrated_items}}
                self._save_lists(lists)
                return lists
            except Exception:
                pass
        return {}

    def _load_lists_for_write(self) -> dict:
        """MUTATION path — raises StoreCorruptError on a corrupt lists.json so
        the caller refuses rather than overwriting (which would wipe the
        lists). Missing/empty falls back to the read path (grocery migration)."""
        from ...json_store import load_json_store

        path = self._lists_path()
        if not path:
            return {}
        data = load_json_store(path, container=dict)
        if path.exists():
            return data
        return self._load_lists()

    def _save_lists(self, data: dict) -> None:
        path = self._lists_path()
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2))
            tmp.replace(path)

    async def _handle_manage_list(self, inp: dict, *, user_id: str | None = None) -> str:
        action = inp["action"]
        list_name = inp.get("list_name", "").strip().lower()
        raw_items = inp.get("items", [])
        owner_pref = inp.get("owner")

        return await self._manage_list_locked(action, list_name, raw_items, owner_pref, user_id)

    async def _manage_list_locked(self, action, list_name, raw_items, owner_pref, user_id):
        from datetime import datetime

        async with self._lists_lock:
            from ...json_store import StoreCorruptError

            try:
                lists = await to_thread_settled(self._load_lists_for_write)
            except StoreCorruptError as exc:
                # Reads degrade to an empty view; mutations refuse — never
                # overwrite a corrupt file, which would wipe the lists.
                if action not in ("list_all", "show"):
                    return ToolFailure(
                        "Lists store is unreadable or corrupt (a backup copy was preserved). "
                        f"Refusing to modify it to avoid data loss. Details: {exc}"
                    )
                lists = {}

            visible = _visible_lists(lists, user_id)
            if action == "list_all":
                if not visible:
                    return "No lists exist yet. Add items to create one."
                lines = ["**Your Lists**\n"]
                for (name, owner_label), storage_key in sorted(visible.items()):
                    lst = lists[storage_key]
                    count = len(lst.get("items", []))
                    done = sum(1 for i in lst.get("items", []) if i.get("done"))
                    if done:
                        lines.append(f"- **{name}** ({count} items, {done} done) [{owner_label}]")
                    else:
                        lines.append(f"- **{name}** ({count} items) [{owner_label}]")
                return "\n".join(lines)

            if not list_name:
                return ToolFailure("list_name is required for this action.")

            # `shared` was the default on *every* action in 4.42. Never take
            # that legacy argument as permission to bypass a personal list.
            mine = visible.get((list_name, "personal"))
            shared = visible.get((list_name, "shared"))
            personal = owner_pref == "personal" or (
                mine is not None and owner_pref != "shared_only"
            )
            key = mine if personal else shared
            lst = lists.get(key)
            label = ""
            if personal and (shared is not None or owner_pref == "shared"):
                label = "[personal] "
            elif owner_pref == "shared_only":
                label = "[shared] "

            if action == "show":
                if not lst or not lst.get("items"):
                    return f"{label}The '{list_name}' list is empty."
                return label + self._format_list(list_name, lst)

            if action == "clear":
                if not lst or not lst.get("items"):
                    return f"{label}The '{list_name}' list is already empty."
                count = len(lst["items"])
                lst["items"] = []
                await to_thread_settled(self._save_lists, lists)
                return f"{label}Cleared {count} item(s) from the '{list_name}' list."

            if action == "delete":
                if key is None:
                    return ToolFailure(f"{label}The '{list_name}' list doesn't exist.")
                del lists[key]
                await to_thread_settled(self._save_lists, lists)
                return f"{label}Deleted the '{list_name}' list."

            if action == "add":
                if not raw_items:
                    return ToolFailure("No items specified to add.")
                # Create list on the fly if it doesn't exist
                if not lst:
                    if personal and (not user_id or user_id == "shared"):
                        return ToolFailure("A personal list requires a user ID.")
                    lst = _create_list(lists, list_name, user_id if personal else "shared")
                added, already = [], []
                for name in raw_items:
                    name = name.strip()
                    if not name:
                        continue
                    if any(_list_key(i["name"]) == _list_key(name) for i in lst["items"]):
                        already.append(name)
                        continue
                    lst["items"].append(
                        {
                            "name": name,
                            "added_by": user_id or "",
                            "added_at": datetime.now().isoformat(),
                            "done": False,
                        }
                    )
                    added.append(name)
                await to_thread_settled(self._save_lists, lists)
                parts = []
                if added:
                    parts.append(f"Added to '{list_name}': {', '.join(added)}")
                if already:
                    parts.append(f"Already on the list: {', '.join(already)}")
                parts.append(f"\n{self._format_list(list_name, lst)}")
                return label + "\n".join(parts)

            if action in ("remove", "mark_done", "mark_undone"):
                if not lst:
                    return ToolFailure(f"{label}The '{list_name}' list doesn't exist.")
                if not raw_items:
                    if action == "remove":
                        return ToolFailure("No items specified to remove.")
                    state = "done" if action == "mark_done" else "undone"
                    return ToolFailure(f"No items specified to mark as {state}.")

                items = lst["items"]
                parts = []
                notes: list[str] = []
                if action == "remove":
                    outcomes = _resolve_list_items(items, raw_items)
                    taken: list[int] = []
                    for _name, kind, indices in outcomes:
                        if kind == "found":
                            taken.extend(i for i in indices if i not in taken)
                    not_found = [name for name, kind, _ in outcomes if kind == "missing"]
                    for name, kind, indices in outcomes:
                        if kind != "ambiguous":
                            continue
                        left = list(dict.fromkeys(
                            items[i]["name"] for i in indices if i not in taken))
                        if not left:
                            continue  # every candidate is already removed by this request
                        note = f"Ambiguous item '{name}' matches {', '.join(left)}"
                        gone = list(dict.fromkeys(
                            items[i]["name"] for i in indices if i in taken))
                        if gone:
                            note += f" ({', '.join(gone)} already removed by this request)"
                        notes.append(note + ". Use the exact name.")
                    changed = [items[i]["name"] for i in taken]
                    for i in sorted(taken, reverse=True):
                        items.pop(i)
                    if changed:
                        parts.append(f"Removed from '{list_name}': {', '.join(changed)}")
                    if not_found:
                        parts.append(f"Not found: {', '.join(not_found)}")
                else:
                    done = action == "mark_done"
                    outcomes = _resolve_list_items(
                        items, raw_items, eligible=lambda item: bool(item.get("done")) != done
                    )
                    changed, skipped = [], []
                    settled: dict[int, bool] = {}  # index -> changed by this request
                    for name, kind, indices in outcomes:
                        if kind == "missing":
                            skipped.append(name)
                            continue
                        if kind == "ambiguous":
                            choices = ", ".join(dict.fromkeys(items[i]["name"] for i in indices))
                            notes.append(
                                f"Ambiguous item '{name}' matches {choices}. Use the exact name."
                            )
                            continue
                        fresh = [i for i in indices if i not in settled]
                        if not fresh:
                            # The same item again: report it like its first mention.
                            if not any(settled[i] for i in indices):
                                skipped.append(name)
                            continue
                        flips = [i for i in fresh if bool(items[i].get("done")) != done]
                        for i in fresh:
                            settled[i] = i in flips
                        if not flips:
                            skipped.append(name)
                        for i in flips:
                            items[i]["done"] = done
                            changed.append(items[i]["name"])
                    if changed:
                        state = "done" if done else "undone"
                        parts.append(f"Marked {state}: {', '.join(changed)}")
                    if skipped:
                        reason = "already done" if done else "not done"
                        parts.append(f"Not found or {reason}: {', '.join(skipped)}")
                if changed:
                    await to_thread_settled(self._save_lists, lists)
                parts.extend(notes)
                if action == "remove" and not items:
                    parts.append(f"\nThe '{list_name}' list is now empty.")
                else:
                    parts.append(f"\n{self._format_list(list_name, lst)}")
                result = label + "\n".join(parts)
                return ToolFailure(result) if notes and not changed else result

            return ToolFailure(f"Unknown action: {action}")

    @staticmethod
    def _format_list(list_name: str, lst: dict) -> str:
        items = lst.get("items", [])
        if not items:
            return f"The '{list_name}' list is empty."
        lines = [f"**{list_name.title()} List** ({len(items)} items)\n"]
        for i, item in enumerate(items, 1):
            done_mark = "\u2705 " if item.get("done") else ""
            strike = f"~~{item['name']}~~" if item.get("done") else item["name"]
            added = item.get("added_by", "")
            ts = item.get("added_at", "")
            suffix = ""
            if added or ts:
                parts = []
                if added:
                    parts.append(added)
                if ts:
                    try:
                        from datetime import datetime

                        dt = datetime.fromisoformat(ts)
                        parts.append(dt.strftime("%b %d"))
                    except ValueError:
                        pass
                suffix = f"  _({', '.join(parts)})_"
            lines.append(f"{i}. {done_mark}{strike}{suffix}")
        return "\n".join(lines)
