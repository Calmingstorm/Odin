"""Shared configuration persistence — the one writer every config surface uses.

Three independent writers used to exist: the generic ``PUT /api/config`` path
(plain ``yaml.dump`` of the whole resolved model), the personality endpoints
(same dumper, against a CWD-relative path), and ``llm_admin``'s round-trip
section writer. Only the third was correct. The other two destroyed comments and
key ordering, materialized resolved ``${VAR}`` placeholders into plaintext on
disk, wrote non-atomically, and — because ``bot.config`` was already mutated —
reported success even when the write failed or the file did not exist.

This module generalizes the correct one:

* the target is always the file the live config was LOADED from
  (``active_config_path()``), never a CWD-relative guess;
* the document is edited in place with ruamel round-trip, so comments, ordering,
  quoting, anchors, and untouched ``${VAR}`` placeholders survive; webhook CRUD
  instead splices source spans and validates the result without re-emitting
  unrelated rows or allowing shared anchors;
* only the leaves a caller actually changed are patched — an untouched
  placeholder is never rewritten, because it is never visited;
* the commit is atomic: stage on the same filesystem, preserve mode (tighten
  public files on mail password writes), fsync, ``os.replace``, then a
  best-effort directory fsync;
* failure raises ``ConfigPersistError`` so a mutation endpoint fails loudly
  rather than claiming a phantom save.

``config_transaction()`` serializes every writer. Without one shared lock, a
generic save and an LLM save can interleave between load and write and silently
drop each other's changes.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
import stat
import tempfile
import threading
import uuid
import weakref
from collections.abc import Callable, Iterable, Mapping, MutableMapping, Sequence
from pathlib import Path
from typing import Any, cast

from ..odin_log import get_logger
from .model_retirement import startup_model_selections
from .schema import (
    _ENV_PLACEHOLDER,
    Config,
    _substitute_config_env_vars,
    _substitute_env_vars,
    active_config_path,
)

log = get_logger("config.persistence")

# ONE lock for every config writer (generic, LLM, personality, feature panels):
# load-modify-write against a shared file is only safe when all writers queue
# behind the same lock.
#
# Created PER EVENT LOOP rather than at import. An asyncio.Lock binds to the
# loop that first awaits it, so a module-level singleton reaching a second loop
# raises "is bound to a different event loop" — and if the first loop died
# holding it, it arrives permanently locked. Keyed weakly so a finished loop's
# lock is collected with it.
_loop_locks: MutableMapping[Any, asyncio.Lock] = weakref.WeakKeyDictionary()


class ConfigPersistError(RuntimeError):
    """The config file could not be resolved, read, parsed, or written.

    Raised rather than logged-and-swallowed: a mutation endpoint that cannot
    persist must fail visibly, so the caller can roll back or report honestly
    instead of returning success for a change that dies at the next restart.
    """


ConfigPath = Sequence[str]
# A leaf change: (path, value) or (path, value, other_accepted_spellings). The
# third element carries a field's legacy aliases so the writer can update the
# key the file already uses instead of adding a canonical sibling that pydantic
# would then ignore.
ConfigChange = tuple[tuple[str, ...], Any] | tuple[tuple[str, ...], Any, tuple[str, ...]]
PersistOutcome = tuple[BaseException | None, bool]


class _DeleteConfigPath:
    """Sentinel for deleting one explicitly named config path.

    The persistence contract is leaf-scoped: callers must name every value
    they intend to change, including removals.  A sentinel avoids overloading
    ``None`` (which is a valid YAML scalar) and lets the round-trip writer
    preserve every untouched sibling and ``${ENV}`` placeholder.
    """


DELETE_CONFIG_PATH = _DeleteConfigPath()


class LiteralPassword(str):
    """A write-only password, never a submitted environment template."""


def _field_lookup(model_cls: Any) -> dict[str, tuple[str, Any, tuple[str, ...]]]:
    """``{accepted_key: (canonical_name, nested_model_or_None, other_spellings)}``.

    Pydantic accepts legacy spellings through ``validation_alias``
    (``search.chromadb_path`` → ``search_db_path``). A submitted alias must
    resolve to its canonical field, or the value is silently dropped: it is
    absent from the validated dump, so nothing persists it.
    """
    from pydantic import BaseModel

    fields = getattr(model_cls, "model_fields", None)
    if not fields:
        return {}
    out: dict[str, tuple[str, Any, tuple[str, ...]]] = {}
    for name, field in fields.items():
        annotation = field.annotation
        nested = (
            annotation
            if isinstance(annotation, type) and issubclass(annotation, BaseModel)
            else None
        )
        spellings = [name]
        for candidate in (field.validation_alias, field.alias):
            choices = getattr(candidate, "choices", (candidate,))
            for spelling in choices:
                if isinstance(spelling, str) and spelling not in spellings:
                    spellings.append(spelling)
        others = tuple(s for s in spellings if s != name)
        for spelling in spellings:
            out[spelling] = (name, nested, others)
    return out


def submitted_leaves(
    updates: Mapping[str, Any], validated: Mapping[str, Any], model_cls: Any = None
) -> list[ConfigChange]:
    """The leaves a caller submitted, carrying their VALIDATED values.

    Two properties matter, and they pull in opposite directions:

    * Only submitted paths are visited, so a field nobody touched is never
      rewritten — which is what keeps an unresolved ``${DISCORD_TOKEN}`` in the
      file instead of materializing the resolved secret (the writer adds a
      second guard for the round-trip case).
    * Values come from the validated model, never the raw request, so a
      submitted key the schema drops (a legacy ``model_routing`` block) is not
      persisted, and normalization the schema applies (blank workspace path →
      default) reaches disk exactly as it reached runtime.

    Lists are leaves: a submitted list replaces the stored one wholesale rather
    than being merged element-wise.

    When *model_cls* is given, submitted keys are resolved through the schema so
    legacy aliases land on their canonical field, and each emitted change also
    carries that field's other accepted spellings so the writer can update the
    key the file already uses.
    """
    out: list[ConfigChange] = []

    def walk(new: Mapping[str, Any], known: Any, model: Any, prefix: tuple[str, ...]) -> None:
        lookup = _field_lookup(model) if model is not None else {}
        for key, value in new.items():
            field = lookup.get(str(key))
            canonical, nested, aliases = field or (str(key), None, ())
            path = (*prefix, canonical)
            if value == {"$delete": True} and model is None:
                out.append((path, DELETE_CONFIG_PATH))
                continue
            if not isinstance(known, Mapping) or canonical not in known:
                # Validation dropped this path (unknown/removed field) — the
                # runtime ignores it, so disk must not carry it either.
                continue
            known_value = known[canonical]
            if (
                isinstance(value, Mapping)
                and isinstance(known_value, Mapping)
                and nested is not None
            ):
                # A nested BaseModel has schema-owned child fields, so preserve
                # the ordinary leaf-only walk through those children.
                walk(value, known_value, nested, path)
            elif isinstance(value, Mapping) and isinstance(known_value, Mapping):
                # Dynamic mappings are partial patches too. Normalize submitted
                # keys using the field validator, never copy resolved siblings.
                canonical_value = dict(value)
                if field is not None:
                    deletions = {
                        key: item for key, item in value.items() if item == {"$delete": True}
                    }
                    entries = {key: item for key, item in value.items() if key not in deletions}
                    # Partial structured entries (model profiles, presets) have
                    # required siblings. Validate their submitted KEY against
                    # the already validated merged entry, not an incomplete row.
                    normalized_entries = {
                        key: known_value.get(key, item) for key, item in entries.items()
                    }
                    canonical_value = model.model_validate(
                        {canonical: normalized_entries}
                    ).model_dump()[canonical]
                    # Mapping values can themselves be schema-owned models.
                    # Walk their submitted aliases through that schema, not a
                    # raw shape filter which drops normalized required fields.
                    from typing import get_args

                    from pydantic import BaseModel

                    args = get_args(model.model_fields[canonical].annotation)
                    entry_model = args[-1] if args else None
                    if isinstance(entry_model, type) and issubclass(entry_model, BaseModel):
                        for key, item in entries.items():
                            if key in canonical_value and isinstance(item, Mapping):
                                walk(item, canonical_value[key], entry_model, (*path, key))
                            elif key in canonical_value:
                                out.append(((*path, key), canonical_value[key]))
                        for key in deletions:
                            out.append(((*path, key), DELETE_CONFIG_PATH))
                        continue
                    for key, item in entries.items():
                        if isinstance(item, Mapping) and key in canonical_value:
                            def submitted_shape(shape, normalized):
                                if not isinstance(shape, Mapping):
                                    return normalized
                                return {
                                    name: submitted_shape(child, normalized[name])
                                    for name, child in shape.items() if name in normalized
                                }
                            canonical_value[key] = submitted_shape(item, canonical_value[key])
                    canonical_value.update(deletions)
                walk(canonical_value, known_value, None, path)
            elif aliases:
                out.append((path, known_value, aliases))
            else:
                out.append((path, known_value))

    walk(updates, validated, model_cls, ())
    return out


def remove_submitted_mapping_entries(
    current: dict, updates: Mapping[str, Any], model_cls: Any
) -> None:
    """Apply explicit dynamic-entry tombstones before ordinary deep merge.

    `{key: {"$delete": true}}` deletes a mapping entry, never a schema field
    or an ordinary JSON null. The submitted document remains available to the
    leaf writer; validation never sees control objects.
    """
    lookup = _field_lookup(model_cls)
    for key, value in updates.items():
        if not isinstance(value, Mapping) or key not in lookup:
            continue
        canonical, nested, _aliases = lookup[key]
        existing = current.get(canonical)
        if not isinstance(existing, dict):
            continue
        if nested is not None:
            remove_submitted_mapping_entries(existing, value, nested)
        else:
            for entry, item in value.items():
                if item == {"$delete": True}:
                    existing.pop(entry, None)


def _placeholder_still_accurate(existing: Any, new_value: Any) -> bool:
    """True when *existing* is a ``${VAR}`` scalar that already resolves to
    *new_value* — i.e. writing the literal would leak a resolved secret while
    changing nothing.

    An unresolvable placeholder returns False: startup substitutes the whole
    file, so a missing variable would have failed the load, and guessing here
    would silently ignore a real edit.
    """
    if not isinstance(existing, str) or "${" not in existing:
        return False
    try:
        resolved = _substitute_env_vars(existing)
    except ValueError:
        return False
    if isinstance(new_value, str) and not getattr(existing, "style", None):
        from .env_text import bare_text

        if _ENV_PLACEHOLDER.fullmatch(existing):
            return bare_text(resolved) == new_value
        return resolved.strip(" \t") == new_value
    # YAML scalars arrive as strings; the validated model has already coerced
    # them (port "3002" → 3002, enabled "true" → True). Compare the way YAML
    # itself would, so a typed placeholder is not flattened to a literal: a
    # plain str() comparison turns "true" vs True into a spurious difference.
    if resolved == new_value or resolved == str(new_value):
        return True
    if isinstance(new_value, bool):
        return resolved.strip().lower() in (
            ("true", "yes", "on") if new_value else ("false", "no", "off")
        )
    if isinstance(new_value, (int, float)):
        try:
            return type(new_value)(resolved.strip()) == new_value
        except (TypeError, ValueError):
            return False
    return False


def _assert_not_shared(node: Any, path: tuple[str, ...]) -> None:
    """Refuse to write through a YAML anchor/merge-shared mapping.

    ruamel round-trip keeps ONE object behind an anchor and every alias of it,
    so setting a key on ``<<: *defaults`` (or on an anchored section) silently
    rewrites every other section sharing it. That breaks the leaf-only contract
    in the least visible way possible, so this fails loudly instead and leaves
    the operator's file untouched.
    """
    anchor = getattr(node, "anchor", None)
    if anchor is not None and getattr(anchor, "value", None):
        raise ConfigPersistError(
            f"cannot safely edit '{'.'.join(path) or 'root'}': it is a YAML anchor "
            "shared with other sections — edit the config file directly"
        )
    if hasattr(node, "merge") and getattr(node, "merge", None):
        raise ConfigPersistError(
            f"cannot safely edit '{'.'.join(path) or 'root'}': it inherits from a "
            "YAML merge key shared with other sections — edit the config file directly"
        )


def _load_document(config_path: Path, *, for_dump: bool = False) -> tuple[Any, int]:
    """Round-trip load the config file. Returns (document, original mode)."""
    try:
        text = config_path.read_text()
    except (OSError, UnicodeError) as exc:
        log.warning("config file read failed: %s", type(exc).__name__)
        raise ConfigPersistError("config file unreadable or malformed") from None
    return _parse_document(text, for_dump=for_dump), os.stat(config_path).st_mode & 0o777


def _parse_document(text: str, *, for_dump: bool = False) -> Any:
    """Use the same strict, binding-aware reader for input and finished output."""
    from ruamel.yaml import YAML

    ry = YAML()
    ry.preserve_quotes = True
    try:
        # Preserve YAML-escaped dollars through later round-trip dumps. A
        # literal password must never turn into a live environment binding.
        dollar = f"odin-dollar-{uuid.uuid4().hex}"
        if for_dump:
            text = re.sub(r"(?<!\\)((?:\\\\)*)\\x24(?=\{)", lambda m: m[1] + dollar, text)
        restore = {dollar: r"\x24"} if dollar in text else {}
        try:
            existing = ry.load(text)
        except Exception:
            # Bare placeholders in flow collections are only YAML after
            # expansion. Keep their exact spelling, including bare list splices.
            import yaml

            masked = _ENV_PLACEHOLDER.sub(lambda m: "x" * len(m[0]), text)
            depth = 0
            edits = []
            for token in yaml.scan(masked, Loader=yaml.SafeLoader):
                if token.id in ("[", "{"):
                    depth += 1
                elif token.id in ("]", "}"):
                    depth -= 1
                elif depth and isinstance(token, yaml.ScalarToken) and not token.style:
                    start, end = token.start_mark.index, token.end_mark.index
                    if text[start:end] != masked[start:end]:
                        marker = f"odin-env-{uuid.uuid4().hex}"
                        restore[marker] = text[start:end]
                        edits.append((start, end, marker))
            for start, end, marker in reversed(edits):
                text = text[:start] + marker + text[end:]
            ry = YAML()
            ry.preserve_quotes = True
            existing = ry.load(text)
        if restore:
            existing._odin_bindings = restore
    except Exception as exc:
        # Generic client-facing message: ruamel parse errors (duplicate-key in
        # particular) echo the conflicting VALUES, which in this file are
        # secrets. Detail goes to the log only.
        log.warning("config file parse failed: %s", type(exc).__name__)
        raise ConfigPersistError("config file unreadable or malformed") from None
    if existing is None:
        raise ConfigPersistError("config file is empty")
    return existing


def _dump_atomic(
    document: Any,
    config_path: Path,
    orig_mode: int,
    *,
    private: bool = False,
    raw_text: str | None = None,
    sequence_indent: int | None = None,
    guard: tuple[str, list[tuple], list[tuple[tuple, Any]]] | None = None,
    staged_env: Mapping[str, str] | None = None,
    offline: bool = False,
) -> None:
    """Serialize *document* over *config_path* atomically, preserving mode unless private.

    *guard* is ``(old_text, edited_paths, expected)`` for ``_assert_lossless``:
    the write is refused unless the file loads at startup as the save
    intends."""
    import io

    from ruamel.yaml import YAML

    ry = YAML()
    ry.preserve_quotes = True
    ry.width = 1000000  # never fold a long scalar (folding can change it)
    if sequence_indent is not None:
        ry.indent(mapping=2, sequence=sequence_indent, offset=2)
    buf = io.StringIO()
    if raw_text is None:
        ry.dump(document, buf)
        for marker, spelling in getattr(document, "_odin_bindings", {}).items():
            buf = io.StringIO(buf.getvalue().replace(marker, spelling))
    else:
        buf.write(raw_text)
    if guard is not None:
        _assert_lossless(guard[0], buf.getvalue(), guard[1], guard[2],
                         staged_env=staged_env, offline=offline)
    else:
        _assert_startup_reader_loads(buf.getvalue())
    _publish_config(config_path, buf.getvalue(), orig_mode, private)


def _publish_config(config_path: Path, text: str, orig_mode: int, private: bool) -> None:
    # PyYAML silently takes the last duplicate. Both source edits and dumps
    # must also be readable by the next save, before any publication I/O.
    try:
        _parse_document(text)
    except ConfigPersistError:
        raise ConfigPersistError(
            "refusing to save: the new config file would not load back"
        ) from None
    # copystat briefly restores the old public permissions, including ACLs.
    # Keep the new password inaccessible until chmod and the atomic rename.
    if private:
        with tempfile.TemporaryDirectory(dir=config_path.parent, ignore_cleanup_errors=True) as tmp:
            _replace_config(config_path, text, 0o600, tmp)
    else:
        _replace_config(config_path, text, orig_mode, str(config_path.parent))


def _replace_config(config_path: Path, text: str, mode: int, staging: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=staging, suffix=".yml.tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        # Atomic replacement creates a new inode. Preserve security-relevant
        # metadata rather than silently changing owner/group or dropping ACLs
        # and extended attributes. chown precedes copystat because chown can
        # clear set-id bits; copystat restores mode and supported xattrs.
        source_stat = os.stat(config_path, follow_symlinks=False)
        temp_stat = os.stat(tmp, follow_symlinks=False)
        if (temp_stat.st_uid, temp_stat.st_gid) != (
            source_stat.st_uid,
            source_stat.st_gid,
        ):
            try:
                os.chown(tmp, source_stat.st_uid, source_stat.st_gid)
            except PermissionError:
                raise ConfigPersistError(
                    "cannot preserve config file ownership during atomic write"
                ) from None
        shutil.copystat(config_path, tmp, follow_symlinks=False)
        os.chmod(tmp, mode)
        # This is a new config revision; watchers must see a fresh mtime.
        os.utime(tmp, None, follow_symlinks=False)
        os.replace(tmp, config_path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    # os.replace IS the commit point — the new config is on disk from here.
    # The directory fsync is a durability nicety only; letting its failure raise
    # would make callers roll back runtime state that disk already reflects.
    with contextlib.suppress(OSError):
        dir_fd = os.open(config_path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


def _yaml11_misreads(text: str) -> bool:
    """True when the startup reader would not load *text* back as this string.

    The writer is ruamel (YAML 1.2), which leaves ``off``, ``no``, ``on``,
    ``yes`` and ``1:30`` unquoted because YAML 1.2 reads them as strings. The
    startup reader is PyYAML (YAML 1.1), which reads them as booleans or a
    number, so a string field saved that way fails validation on the next
    start.
    """
    import yaml

    tag = yaml.resolver.Resolver().resolve(yaml.nodes.ScalarNode, text, (True, False))
    return tag != "tag:yaml.org,2002:str"


# Characters that can make a plain scalar unreadable to PyYAML inside a flow
# collection (``{...}``/``[...]``) or change how it splits there.
_FLOW_SENSITIVE = frozenset(":?,[]{}#&*!|>'\"%@`")
# Characters YAML treats as line breaks inside a scalar: a value holding one is
# written escaped in double quotes so it loads back exactly.
_LINE_BREAKS = ("\n", "\r", "\x85", "\u2028", "\u2029")


def _needs_quotes(text: str) -> bool:
    """True when a new string must be written quoted for the startup reader."""
    return (
        _yaml11_misreads(text)
        or any(ch in _FLOW_SENSITIVE for ch in text)
        or text != text.strip()
    )


_NEUTRAL = "odin-placeholder-0b8f"


def _has_placeholder(text: str) -> bool:
    """True when startup would substitute part of *text* (its own grammar)."""
    return not isinstance(text, LiteralPassword) and _ENV_PLACEHOLDER.search(text) is not None


def resolve_submitted(value: Any) -> Any:
    """Expand only newly submitted strings, never a resolved live snapshot."""
    if isinstance(value, str):
        return _substitute_env_vars(value)
    if isinstance(value, dict):
        if any(isinstance(k, str) and _has_placeholder(k) for k in value):
            raise ValueError("environment placeholders cannot rename mapping keys")
        return {key: resolve_submitted(item) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve_submitted(item) for item in value]
    return value


def keep_placeholders(source: Any, validated: Any) -> Any:
    """Restore only placeholder spellings, not other unvalidated input."""
    if isinstance(source, str) and _has_placeholder(source):
        return source
    if isinstance(source, dict) and isinstance(validated, dict):
        return {k: keep_placeholders(source.get(k), v) for k, v in validated.items()}
    if isinstance(source, list) and isinstance(validated, list):
        if len(source) != len(validated):
            if any(isinstance(v, str) and _has_placeholder(v) for _, v in _flatten(source)):
                raise ValueError("cannot safely preserve placeholders in a normalized list")
            return validated
        return [keep_placeholders(s, v) for s, v in zip(source, validated)]
    return validated


def _canonical_template_source(source: Mapping) -> dict:
    """Align raw templates with the keys used by the validated string maps.

    Generic saves emit individual canonical paths; dedicated routes emit the
    whole map or its parent. Align the request before either lookup, without
    guessing by resolved value or changing the request itself.
    """
    def hint_key(key: str) -> str | None:
        from ..llm.model_ref import parse_model_ref

        return parse_model_ref(key, allow_auto=False).render()

    aligned = dict(source)
    for path, normalize in (
        (("agents", "model_selection_hints"), hint_key),
        (("openai_compatible", "openrouter", "model_pins"), str.strip),
    ):
        entries = _lookup(source, path)
        if not isinstance(entries, dict) or not any(
            isinstance(v, str) and _has_placeholder(v) for v in entries.values()
        ):
            continue
        node = aligned
        for segment in path[:-1]:
            node[segment] = dict(node[segment])
            node = node[segment]
        # Only values can supply a template. Tombstones are not model names
        # to validate and must not shadow a replacement under another spelling.
        node[path[-1]] = {normalize(k): v for k, v in entries.items() if isinstance(v, str)}
    return aligned


def preserve_submitted(changes: list, source: Mapping) -> list:
    """Pair validated leaves with the corresponding unexpanded request values."""
    source = _canonical_template_source(source)
    result = []
    for change in changes:
        path, value = change[:2]
        raw = _lookup(source, path)
        if raw is _MISSING and len(change) > 2:
            for alias in change[2]:
                raw = _lookup(source, (*path[:-1], alias))
                if raw is not _MISSING:
                    break
        result.append((path, keep_placeholders(raw, value), *change[2:]))
    return result


def _offline_bindings(text: str) -> dict[str, str]:
    """Existing unset references only, for maintenance of offline documents."""
    return {
        m.group(1): _NEUTRAL for m in _ENV_PLACEHOLDER.finditer(text)
        if m.group(2) is None and m.group(1) not in os.environ
    }


def _startup_view(text: str, staged_env: Mapping[str, str] | None = None) -> Any:
    """What the startup reader (PyYAML) makes of *text* after substitution."""
    import yaml

    return yaml.safe_load(_substitute_config_env_vars(text, staged_env=staged_env))


def _assert_startup_reader_loads(text: str) -> None:
    """Refuse to write a config the startup reader (PyYAML) cannot parse.

    The writer (ruamel) accepts some plain scalars in flow collections that
    PyYAML rejects, and structural placeholders expand before parsing;
    writing such a file would stop Odin at the next start. The save fails
    instead, and the file on disk is left as it was."""
    import yaml

    # Raw migration rewrites have no submitted leaves. As before, compare
    # offline files without requiring unrelated environment bindings.
    try:
        _startup_view(text, _offline_bindings(text))
    except (ValueError, yaml.YAMLError) as exc:
        raise ConfigPersistError(
            "refusing to save: the result would not load at the next start "
            f"({type(exc).__name__})"
        ) from None


def _flatten(data: Any, prefix: tuple = ()) -> Any:
    if isinstance(data, dict):
        for key, value in data.items():
            yield from _flatten(value, (*prefix, key))
    elif isinstance(data, list):
        for index, value in enumerate(data):
            yield from _flatten(value, (*prefix, index))
    else:
        yield prefix, data


_MISSING = object()


def _lookup(view: Any, path: tuple) -> Any:
    for segment in path:
        if isinstance(view, dict) and segment in view:
            view = view[segment]
        elif isinstance(view, list) and isinstance(segment, int) and 0 <= segment < len(view):
            view = view[segment]
        else:
            return _MISSING
    return view


def _first_change_outside(old: Any, new: Any, edited: list[tuple], path: tuple = ()) -> Any:
    """The first path outside *edited* where *new* loads differently from *old*:
    a value or its type, a key (added, removed or retyped), a container's kind
    or length, or an empty entry. None when there is none."""
    if any(path[: len(e)] == e for e in edited):
        return None  # inside an edit
    above_edit = any(e[: len(path)] == path for e in edited)
    if above_edit and isinstance(new, dict) and (old is None or old == ""):
        old = {}  # the edit turned an empty value into the section it writes
    if isinstance(old, dict) and isinstance(new, dict):
        for key in [*old, *(k for k in new if k not in old)]:
            sub = (*path, key)
            if key in old and key in new:
                found = _first_change_outside(old[key], new[key], edited, sub)
                if found is not None:
                    return found
                continue
            inside = any(sub[: len(e)] == e for e in edited)
            created = key in new and any(e[: len(sub)] == sub for e in edited)
            if not (inside or created):
                return sub
        return None
    if isinstance(old, list) and isinstance(new, list) and len(old) == len(new):
        for index, (a, b) in enumerate(zip(old, new)):
            found = _first_change_outside(a, b, edited, (*path, index))
            if found is not None:
                return found
        return None
    return None if type(old) is type(new) and old == new else path


def _bound_list(path: tuple, old: Any, new: Any, bindings: dict) -> bool:
    return (
        (path in (("tools", "disabled_tools"), ("email", "allowed_attachment_dirs"))
         or (len(path) == 4 and path[:2] == ("mcp", "servers") and path[-1] == "args"))
        and isinstance(old, list) and isinstance(new, list)
        and any(isinstance(v, str) and _has_placeholder(bindings.get(v, v)) for v in old)
    )


def _retain_list_items(old, new, bindings, staged_env, *, tools):
    """Keep the source scalar for rendering, its startup value for the guard.

    Pages can return either the spelling or the effective text. A bare flow
    marker can stand for several consecutive entries, unlike a quoted scalar.
    Match each occurrence once, even if entries have moved.
    """
    from ruamel.yaml.comments import CommentedSeq

    from .env_text import bare_text
    from .schema import ToolsConfig

    # (source scalar, expected startup entries, original row if retained)
    rows: list[tuple[Any, list, int | None]] = [(v, [v], None) for v in _yaml11_safe(new)]
    pending = []
    for index, item in enumerate(old):
        spelling = bindings.get(item, item) if isinstance(item, str) else None
        if not spelling or not _has_placeholder(spelling):
            continue
        try:
            if item in bindings:
                # Use the startup text-list reader, including splice separators.
                values = _startup_view("tools: {disabled_tools: [" + spelling + "]}",
                                       staged_env)["tools"]["disabled_tools"]
            else:
                text = _substitute_env_vars(spelling, staged_env=staged_env)
                if not getattr(item, "style", None):
                    text = (bare_text(text) if _ENV_PLACEHOLDER.fullmatch(item)
                            else text.strip(" \t"))
                values = [text]
        except ValueError:
            continue  # an offline edit may remove an unset reference
        if tools and all(isinstance(v, str) for v in values):
            values = ToolsConfig._normalize_disabled_tools(values)
        pending.append((index, item, spelling, values))

    # An argument can equal another flag's value. Reserve unchanged positions
    # before matching moves, or e.g. --from here --to ${DEST} can silently
    # become --from ${DEST} --to here. Splices need the range matcher below.
    if not tools and all(len(values) == 1 for _, _, _, values in pending):
        for index, item, spelling, values in pending:
            if index < len(new) and (new[index] == spelling or (
                new[index] == values[0] and spelling not in new
            )):
                rows[index] = (item, values, index)
        pending = [p for p in pending if p[0] >= len(rows) or rows[p[0]][2] is None]
    for index, item, spelling, values in pending:
        available = [v if origin is None else _MISSING for v, _, origin in rows]
        if item in bindings and not values:
            # An empty bare splice must expand to a trailing comma, never
            # a leading or doubled one. Only one can occupy that position.
            if spelling in available:
                rows.pop(available.index(spelling))
            if not rows or rows[-1][1]:
                rows.append((item, values, index))
            continue
        if spelling in available:
            pos, width = available.index(spelling), 1
        elif not values:
            pos, width = min(index, len(rows)), 0
        else:
            width = len(values)
            pos = next((i for i in range(len(rows)) if available[i:i + width] == values), -1)
            if pos < 0:
                continue
        rows[pos:pos + width] = [(item, values, index)]
    # Retain literal neighbours too (in particular their quotes and notes
    # when the round-trip fallback has to re-emit the entire sequence).
    remaining = [i for i, item in enumerate(old)
                 if isinstance(item, str) and not _has_placeholder(bindings.get(item, item))]
    for pos, (v, values, origin) in enumerate(rows):
        if origin is None:
            match = next((i for i in remaining if old[i] == v), None)
            if match is not None:
                remaining.remove(match)
                rows[pos] = (old[match], values, match)
    rendered = CommentedSeq(v for v, _, _ in rows)
    for pos, (_, _, origin) in enumerate(rows):
        if origin in old.ca.items:
            rendered.ca.items[pos] = old.ca.items[origin]
    if old.fa.flow_style():
        rendered.fa.set_flow_style()
    return rendered, [v for _, values, _ in rows for v in values]


def _loads_as(now: Any, value: Any) -> bool:
    """True when the startup reader's *now* is the saved *value*.

    Compared for the types whose YAML reading is the setting itself: a string
    without a placeholder, an integer, a float (by number), a boolean and
    null. A value holding a placeholder gets its meaning from the setting's
    type at startup, so it is not compared here."""
    if isinstance(value, str):
        if _has_placeholder(value):
            return True
        return isinstance(now, str) and str(now) == str(value)
    if isinstance(value, bool):
        return isinstance(now, bool) and now == value
    if isinstance(value, int):
        return isinstance(now, int) and not isinstance(now, bool) and now == value
    if isinstance(value, float):
        # The number must match; a numeric string (``1e-07``) is read as one.
        if isinstance(now, bool) or now is None:
            return False
        try:
            return float(now) == value
        except (TypeError, ValueError):
            return False
    if value is None:
        return now is None
    return True


def _same_literal(old: Any, new: Any) -> bool:
    """Equal and of the same kind, so leaving *old* in place writes *new*.

    Python calls ``0 == False`` and ``3000.0 == 3000`` equal; the startup
    reader does not, so a different kind is written rather than skipped."""
    if isinstance(old, dict) and isinstance(new, dict):
        return old.keys() == new.keys() and all(_same_literal(old[k], new[k]) for k in old)
    if isinstance(old, list) and isinstance(new, list):
        return len(old) == len(new) and all(map(_same_literal, old, new))
    if isinstance(old, bool) or isinstance(new, bool):
        return isinstance(old, bool) and isinstance(new, bool) and old == new
    if isinstance(old, (int, float)) and isinstance(new, (int, float)):
        return isinstance(old, float) == isinstance(new, float) and old == new
    if old != new:
        return False
    return type(old) is type(new) or (isinstance(old, str) and isinstance(new, str))


def _int_as_float(old: Any, new: Any) -> bool:
    """An integer that a float setting restates as the same number."""
    return (
        isinstance(old, int) and not isinstance(old, bool)
        and isinstance(new, float) and float(old) == new
    )


def _holds_nothing(value: Any) -> bool:
    """True for a missing or empty value a new section may replace."""
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, list):
        return not value
    return False


def _dotted(path: tuple) -> str:
    return ".".join(str(p) for p in path)


def _assert_lossless(old_text: str, new_text: str, edited: list[tuple],
                     expected: list[tuple[tuple, Any]], *,
                     staged_env: Mapping[str, str] | None = None, offline: bool = False) -> None:
    """Refuse a write that does not load at startup as the save intends.

    Outside the edited paths (every spelling), the new file must load exactly
    like the old one: values and types, keys, container kinds and empty
    entries (a re-emitted ``-08`` must not become the number -8). Each
    *expected* ``(spellings, value)`` must hold: a written value loads back as
    saved (a placeholder as startup substitutes it) under each spelling the
    file carries, and a removed one is gone under all of them."""
    import yaml

    # Offline files can have existing unresolved references. Keep the old
    # comparison behavior for those alone; each submitted placeholder must
    # still resolve for real below. Comments follow the loader's scanner.
    env = dict(staged_env or {})
    try:
        old = _startup_view(old_text, env)
    except (ValueError, yaml.YAMLError):
        old = _MISSING
        if offline:
            env = {**_offline_bindings(old_text), **env}
            with contextlib.suppress(ValueError, yaml.YAMLError):
                old = _startup_view(old_text, env)
    try:
        new = _startup_view(new_text, env)
    except (ValueError, yaml.YAMLError) as exc:
        raise ConfigPersistError(
            f"refusing to save: the result would not load at the next start ({type(exc).__name__})"
        ) from None
    if old is not _MISSING:
        changed = _first_change_outside(old, new, edited)
        if changed is not None:
            raise ConfigPersistError(
                "refusing to save: a setting the save did not change would load "
                f"differently at the next start ({_dotted(changed)})"
            )
    removed = []
    for spellings, value in expected:
        found = [(path, _lookup(new, path)) for path in spellings]
        if (len(spellings) == 1 and spellings[0][:2] == ("tools", "disabled_tools")
                and _has_placeholder(old_text) and not _loads_as(found[0][1], value)):
            path = spellings[0]
            names = _lookup(new, path[:2])
            if (len(path) == 3 and isinstance(names, list)
                    and all(isinstance(n, str) for n in names)):
                from .schema import ToolsConfig

                found = [(path, _lookup(ToolsConfig._normalize_disabled_tools(names), path[2:]))]
        if value is DELETE_CONFIG_PATH:
            kept = [path for path, now in found if now is not _MISSING]
            # An image follow may legitimately restore a field's default.
            # A dynamic mapping tombstone must actually remove its entry.
            path = spellings[0]
            if _is_mapping_entry(path):
                removed.append(path)
            if kept:
                raise ConfigPersistError(
                    f"refusing to save: {_dotted(kept[0])} could not be removed as written"
                )
            continue
        present = [(path, now) for path, now in found if now is not _MISSING]
        if isinstance(value, str) and _has_placeholder(value):
            try:
                resolved = _substitute_env_vars(value, staged_env=staged_env)
            except ValueError:
                raise ConfigPersistError("refusing to save: unset environment variable") from None
            # A typed timeout migration deliberately carries its old YAML
            # number through verbatim. Strings must never be folded/unescaped.
            if any(
                now != resolved and not (
                    path == ("openai_compatible", "stream_stall_timeout_seconds")
                    and type(now) is int
                )
                for path, now in present
            ):
                raise ConfigPersistError("refusing to save: lossy placeholder substitution")
        wrong = [path for path, now in present if not _loads_as(now, value)]
        if not present or wrong:
            raise ConfigPersistError(
                "refusing to save: a new value would not load back as saved "
                f"({_dotted((wrong or list(spellings))[0])})"
            )

    # Maintenance tools also patch fragments without the required discord
    # token. Never turn a complete configuration into one of those fragments.
    token = ("discord", "token")
    if _lookup(new, token) is not _MISSING or _lookup(old, token) is not _MISSING:
        try:
            effective = Config.model_validate(
                startup_model_selections(new), context={"startup": True}
            ).model_dump()
        except Exception as exc:
            raise ConfigPersistError(
                f"refusing to save: startup configuration validation failed ({type(exc).__name__})"
            ) from None
        for path in removed:
            if _lookup(effective, path) is not _MISSING:
                raise ConfigPersistError(
                    f"refusing to save: {_dotted(path)} would return at the next start"
                )


def _is_mapping_entry(path: tuple) -> bool:
    from typing import get_origin

    model: Any = Config
    for segment in path[:-1]:
        field = model.model_fields.get(segment)
        if field is None:
            return False
        model = field.annotation
        if not hasattr(model, "model_fields"):
            return get_origin(model) is dict
    return False


def _yaml11_safe(value: Any) -> Any:
    """Copy of a value being saved, with startup-misread strings quoted.

    Applied only to values a save writes. Scalars already in the file are
    never touched, so an operator's hand-written ``enabled: off`` keeps its
    YAML 1.1 meaning.
    """
    from ruamel.yaml.scalarstring import (
        DoubleQuotedScalarString,
        ScalarString,
        SingleQuotedScalarString,
    )

    if isinstance(value, ScalarString):
        return value
    if isinstance(value, str):
        if _has_placeholder(value):
            # Keep the spelling but quote an expansion that would be read as
            # a YAML number, null or boolean instead of the submitted string.
            try:
                expanded = _substitute_env_vars(value)
            except ValueError:
                return value  # staged setup is checked against its pending env
            if (
                not expanded or expanded != expanded.strip(" \t") or _yaml11_misreads(expanded)
                or ("'" not in expanded and _needs_quotes(expanded))
            ):
                return SingleQuotedScalarString(value)
            return value
        if not value:
            return value
        if any(ch in value for ch in _LINE_BREAKS):
            return DoubleQuotedScalarString(value)  # escaped, never normalized
        return SingleQuotedScalarString(value) if _needs_quotes(value) else value
    if isinstance(value, Mapping):
        return {_yaml11_safe(k): _yaml11_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_yaml11_safe(v) for v in value]
    return value


def _resolve_path(path: Path | str | None) -> Path:
    if path is not None:
        return Path(path)
    resolved = active_config_path()
    if resolved is None:
        # A fabricated Config (a test double or one-off script that never called
        # load_config) has no active path. Refusing beats clobbering whatever
        # config.yml happens to sit in the current working directory.
        raise ConfigPersistError("refusing to persist a config not loaded from disk")
    return resolved


@contextlib.contextmanager
def _config_file_lock(target: Path):
    """Same-user rendezvous without following attacker-created lock paths."""
    import fcntl

    from .migrations import _config_identity

    directory = Path(tempfile.gettempdir()) / f"odin-config-locks-{os.geteuid()}"
    directory.mkdir(mode=0o700, exist_ok=True)
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory_fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ConfigPersistError("unsafe config lock directory ownership or permissions")
        fd = os.open(
            _config_identity(target),
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
            dir_fd=directory_fd,
        )
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_nlink != 1
            ):
                raise ConfigPersistError("unsafe config lock file ownership or permissions")
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)
    finally:
        os.close(directory_fd)


def patch_config_paths(
    changes: Iterable[ConfigChange],
    *,
    path: Path | str | None = None,
    image_model_intent: Mapping[str, str] | None = None,
    staged_env: Mapping[str, str] | None = None,
) -> None:
    """Serialize the file revision with startup migration and other processes."""
    changes = list(changes)
    if not changes and not image_model_intent:
        return
    target = _resolve_path(path).resolve()
    with _config_file_lock(target):
        _patch_config_paths(changes, path=target, image_model_intent=image_model_intent,
                            staged_env=staged_env, offline=path is not None and staged_env is None)


def _webhook_identity(item: Any, index: int) -> str | None:
    """Return the identity assigned by startup to one raw webhook mapping."""
    if not isinstance(item, Mapping):
        return None
    explicit = item.get("id")
    if explicit:
        return str(explicit)
    url = item.get("url")
    if not isinstance(url, str) or not url:
        return None
    # Wiring derives legacy IDs from the env-substituted URL, while this reader
    # sees the round-trip YAML node. Resolve only for identity; never write the
    # resolved value back to the document.
    try:
        from .env_text import bare_text

        resolved = _substitute_env_vars(url)
        if not getattr(url, "style", None) and _has_placeholder(url):
            resolved = (bare_text(resolved) if _ENV_PLACEHOLDER.fullmatch(url)
                        else resolved.strip(" \t"))
        url = resolved
    except ValueError:
        pass
    return uuid.uuid5(uuid.NAMESPACE_URL, f"outbound-webhook:{index}:{url}").hex[:12]


def patch_webhook_targets(
    targets: Iterable[Mapping[str, Any]],
    *,
    changed_fields: Mapping[str, Iterable[str] | tuple[set[str], set[str]]],
    delete_ids: Iterable[str] = (),
    create_ids: Iterable[str] = (),
    path: Path | str | None = None,
) -> None:
    """Patch only explicitly created, updated or deleted webhook rows.

    ``targets`` contains only rows named by ``changed_fields``; the runtime
    dispatcher is not a snapshot of operator edits made to config since boot.
    """
    from .webhook_text import WebhookTextPatch

    config_path = _resolve_path(path).resolve()
    if not config_path.exists():
        raise ConfigPersistError("config file does not exist")
    with _config_file_lock(config_path):
        document, orig_mode = _load_document(config_path)
        with config_path.open(newline="") as stream:
            original_text = stream.read()
            source = WebhookTextPatch(original_text)
        # Validate source spans before any mutation, and reject shared YAML
        # anchors rather than editing another row through its alias.
        source._nodes()
        section = document.get("outbound_webhooks") if isinstance(document, Mapping) else None
        if section is None:
            from ruamel.yaml.comments import CommentedMap

            section = CommentedMap()
            document["outbound_webhooks"] = section
        if not isinstance(section, MutableMapping):
            raise ConfigPersistError("outbound_webhooks must be a mapping")
        sequence = section.get("targets")
        if sequence is None:
            from ruamel.yaml.comments import CommentedSeq

            sequence = CommentedSeq()
            section["targets"] = sequence
        if not isinstance(sequence, list):
            raise ConfigPersistError("outbound_webhooks.targets must be a list")
        rows = [
            row.model_dump() if hasattr(row, "model_dump") else dict(row)
            for row in targets
        ]
        wanted = {str(row.get("id")): row for row in rows if row.get("id")}
        changes: dict[str, set[str]] = {}
        force_fields = {}
        for key, field_spec in changed_fields.items():
            if (
                isinstance(field_spec, tuple)
                and len(field_spec) == 2
                and all(isinstance(fields, (set, frozenset)) for fields in field_spec)
            ):
                changes[str(key)] = set(field_spec[0])
                force_fields[str(key)] = set(field_spec[1])
            else:
                changes[str(key)] = set(cast(Iterable[str], field_spec))
                force_fields[str(key)] = set()
        deleted = set(map(str, delete_ids))
        creates = set(map(str, create_ids))
        existing_ids = [_webhook_identity(row, index) for index, row in enumerate(sequence)]
        changed = False
        expected = []

        # Keep on-disk rows untouched except the requested row. Deleting an
        # earlier legacy row changes the later row's derived ID at next boot;
        # it does not authorize writing an ID into that unrelated row.
        for ident in deleted:
            if ident not in existing_ids:
                raise ConfigPersistError("webhook target changed on disk")
        for ident in changes:
            if ident not in wanted:
                raise ConfigPersistError("webhook update lacks target")

        for ident in sorted(deleted, key=lambda key: existing_ids.index(key), reverse=True):
            index = next((i for i, value in enumerate(existing_ids) if value == ident), None)
            if index is not None:
                source.delete(index)
                del sequence[index]
                del existing_ids[index]
                changed = True

        consumed: set[int] = set()
        for ident, row in wanted.items():
            index = next(
                (i for i, value in enumerate(existing_ids) if value == ident and i not in consumed),
                None,
            )
            if index is not None and ident in creates:
                # Creates must never overwrite an operator-created row with the
                # same identity since the runtime snapshot was taken.
                raise ConfigPersistError("webhook target changed on disk")
            if index is None:
                if ident not in changes:
                    raise ConfigPersistError("webhook target changed on disk")
                if force_fields.get(ident):
                    raise ConfigPersistError("webhook target changed on disk")
                # Do not duplicate an on-disk entry whose identity is already
                # owned by another (unregistered) configured mapping.
                if ident in existing_ids:
                    raise ConfigPersistError("webhook target identity conflicts with config")
                from ruamel.yaml.comments import CommentedMap

                source.append(_yaml11_safe(row))
                for sub, value in _flatten(row):
                    path_key = ("outbound_webhooks", "targets", len(sequence), *sub)
                    expected.append(((path_key,), value))
                new_row = CommentedMap(_yaml11_safe(row))
                sequence.append(new_row)
                existing_ids.append(ident)
                consumed.add(len(sequence) - 1)
                changed = True
                continue

            current = sequence[index]
            if not isinstance(current, MutableMapping):
                raise ConfigPersistError("webhook target entry must be a mapping")
            consumed.add(index)
            edits = {}
            for field in sorted(changes.get(ident, ())):
                if field not in row:
                    continue
                new_value = row[field]
                old_value = current.get(field)
                for sub, value in _flatten(new_value):
                    path_key = ("outbound_webhooks", "targets", index, field, *sub)
                    expected.append(((path_key,), value))
                if field not in force_fields.get(ident, ()) and _placeholder_still_accurate(
                    old_value, new_value
                ):
                    continue
                if old_value != new_value:
                    current[field] = _yaml11_safe(new_value)
                    edits[field] = _yaml11_safe(new_value)
                    changed = True
            # A legacy target's URL-derived ID would otherwise change after a
            # rename. Persist its runtime ID only when the URL actually changes.
            if "url" in changes.get(ident, ()) and not current.get("id"):
                current["id"] = ident
                edits["id"] = ident
                changed = True
            source.update(index, edits)

        if changed:
            source.validate(document)
            _dump_atomic(
                document, config_path, orig_mode, raw_text=source.text,
                guard=(original_text, [("outbound_webhooks", "targets")], expected),
                offline=path is not None,
            )
        elif expected:
            _assert_lossless(original_text, original_text, [], expected, offline=path is not None)


async def persist_webhook_targets_locked(
    targets: Iterable[Mapping[str, Any]],
    *,
    changed_fields: Mapping[str, Iterable[str] | tuple[set[str], set[str]]],
    delete_ids: Iterable[str] = (),
    create_ids: Iterable[str] = (),
    path: Path | str | None = None,
) -> PersistOutcome:
    """Thread-settled webhook patch for callers holding config_transaction()."""
    rows = [
        row.model_dump() if hasattr(row, "model_dump") else dict(row)
        for row in targets
    ]
    changes: dict[str, Iterable[str] | tuple[set[str], set[str]]] = {}
    for key, field_spec in changed_fields.items():
        if isinstance(field_spec, tuple) and len(field_spec) == 2 and all(
            isinstance(part, (set, frozenset)) for part in field_spec
        ):
            changes[str(key)] = (set(field_spec[0]), set(field_spec[1]))
        else:
            changes[str(key)] = set(cast(Iterable[str], field_spec))
    deleted = tuple(delete_ids)
    created = tuple(create_ids)
    return await _run_settled(
        lambda: patch_webhook_targets(
            rows, changed_fields=changes, delete_ids=deleted, create_ids=created, path=path
        )
    )


def _patch_config_paths(
    changes: Iterable[ConfigChange],
    *,
    path: Path | str | None = None,
    image_model_intent: Mapping[str, str] | None = None,
    staged_env: Mapping[str, str] | None = None,
    offline: bool = True,
) -> None:
    """Apply leaf *changes* to the active config file, touching nothing else.

    Each change is a ``(path_segments, value)`` pair. Missing intermediate
    mappings are created. Everything the caller did not name — comments,
    ordering, sibling keys, unresolved ``${VAR}`` placeholders — is preserved
    exactly as written.
    """
    changes = list(changes)
    from .image_defaults import IMAGE_MODEL_DEFAULTS, IMAGE_MODEL_PREFIX

    intents = dict(image_model_intent or {})
    if any(k not in IMAGE_MODEL_DEFAULTS or v not in {"follow", "pin"} for k, v in intents.items()):
        raise ConfigPersistError("invalid image model intent")
    for leaf, intent in intents.items():
        target_path = (*IMAGE_MODEL_PREFIX, leaf)
        if intent == "follow":
            changes = [c for c in changes if tuple(c[0]) != target_path]
            changes.append((target_path, DELETE_CONFIG_PATH))
        elif not any(
            tuple(c[0]) == target_path and isinstance(c[1], str) and c[1] for c in changes
        ):
            raise ConfigPersistError("pin requires an explicit effective image model value")
    if not changes:
        return
    config_path = _resolve_path(path).resolve()
    if not config_path.exists():
        raise ConfigPersistError("config file does not exist")
    document, orig_mode = _load_document(config_path, for_dump=True)
    bindings = getattr(document, "_odin_bindings", {})
    old_text = config_path.read_text()
    old_view: list = []

    # Budget keys are canonical in the model, but older files can still use
    # aliases. Patch the existing spelling rather than adding a duplicate or
    # claiming a deletion that left the alias in force.
    budgets = ("openai_codex", "context_budget_overrides")
    overrides = _lookup(document, budgets)
    if isinstance(overrides, dict):
        from .schema import RETIRED_MODELS, canonical_codex_model

        for index, change in enumerate(changes):
            if change[0][:-1] == budgets:
                key = change[0][-1]
                for spelling in overrides:
                    if not isinstance(spelling, str) or spelling.strip() in RETIRED_MODELS:
                        continue
                    if canonical_codex_model(spelling) == key:
                        changes[index] = ((*budgets, spelling), change[1])
                        break

    def startup_reads(path: tuple, value: Any) -> bool:
        """Whether the startup reader already reads *value* at *path*."""
        import yaml

        if not old_view:
            try:
                old_view.append(_startup_view(old_text, staged_env))
            except (ValueError, yaml.YAMLError):
                old_view.append(_MISSING)
        return old_view[0] is not _MISSING and _loads_as(_lookup(old_view[0], path), value)

    edited: list[tuple] = []
    for change in changes:
        if change[0]:
            seg = tuple(change[0])
            edited.extend([seg, *((*seg[:-1], a) for a in (change[2] if len(change) > 2 else ()))])
    # What the startup reader must see afterwards: every requested removal, and
    # each value this save actually writes (an unchanged value, or an image
    # model that only restates its default, is deliberately left as it is).
    expected: list[tuple[tuple, Any]] = []
    changed = False
    replacements: dict[tuple, Any] = {}
    deletions = []
    collection_edit = False
    private = False

    # An explicit map replaces the entire schema default on load. Seed only
    # an absent map on its first partial edit, never a live/resolved sibling.
    profiles = ("openai_compatible", "model_profiles")
    seeded_profiles = False
    if any(path[:2] == profiles and len(path) > 2 for path in edited):
        section = document.get("openai_compatible")
        if section is None or (isinstance(section, dict) and "model_profiles" not in section):
            from .schema import OpenAICompatibleConfig

            _assert_not_shared(document, ())
            if section is None:
                section = document["openai_compatible"] = {}
            _assert_not_shared(section, ("openai_compatible",))
            section["model_profiles"] = OpenAICompatibleConfig().model_dump()["model_profiles"]
            seeded_profiles = True
            edited.append(profiles)
            changed = True

    for change in changes:
        segments, value = change[0], change[1]
        aliases: tuple[str, ...] = change[2] if len(change) > 2 else ()
        if not segments:
            continue
        existing_node = document
        for segment in segments[:-1]:
            existing_node = (
                existing_node.get(segment, {}) if isinstance(existing_node, dict) else {}
            )
        present_leaf = isinstance(existing_node, dict) and segments[-1] in existing_node
        previous = existing_node.get(segments[-1]) if present_leaf else None
        if isinstance(previous, str):
            previous = bindings.get(previous, previous)
        is_image_model = (
            tuple(segments[:-1]) == IMAGE_MODEL_PREFIX and segments[-1] in IMAGE_MODEL_DEFAULTS
        )
        explicit_pin = is_image_model and intents.get(segments[-1]) == "pin"
        spellings = tuple((*segments[:-1], name) for name in (segments[-1], *aliases))
        if value is DELETE_CONFIG_PATH:
            expected.append((spellings, DELETE_CONFIG_PATH))
        if value is DELETE_CONFIG_PATH and not present_leaf:
            continue
        if (
            not explicit_pin
            and not aliases
            and not isinstance(value, LiteralPassword)
            and (
                (
                    present_leaf
                    and (
                        _same_literal(previous, value)
                        or _placeholder_still_accurate(previous, value)
                        or (
                            # An integer restated as the same float: nothing to
                            # write when startup already reads that number.
                            _int_as_float(previous, value)
                            and startup_reads(tuple(segments), value)
                        )
                    )
                )
                or (
                    is_image_model
                    and not present_leaf
                    and value == IMAGE_MODEL_DEFAULTS[segments[-1]]
                )
            )
        ):
            if (
                present_leaf
                and (_same_literal(previous, value) or _int_as_float(previous, value))
                and not _placeholder_still_accurate(previous, value)
            ):
                # Reported as already set: startup must read it that way too
                # (the writer's reader and the startup reader can disagree,
                # for example on 010).
                if _bound_list(tuple(segments), previous, value, bindings):
                    _, value = _retain_list_items(
                        previous, value, bindings, staged_env, tools=segments[0] == "tools"
                    )
                for sub, leaf_value in _flatten(value):
                    expected.append((tuple((*s, *sub) for s in spellings), leaf_value))
            continue
        node = document
        _assert_not_shared(node, ())
        for depth, segment in enumerate(segments[:-1]):
            child = node.get(segment) if hasattr(node, "get") else None
            if not isinstance(child, dict):
                if not _holds_nothing(child):
                    # A value (a placeholder for a whole section, a list) would
                    # be replaced and its contents lost.
                    raise ConfigPersistError(
                        "refusing to save: "
                        f"{_dotted(tuple(segments[: depth + 1]))} is not a section in the file"
                    )
                # ruamel maps are dict subclasses; a plain dict inserted here
                # round-trips fine as a new block. A new key the startup reader
                # would misread (``off``, ``on``) is quoted.
                child = {}
                node[_yaml11_safe(segment) if segment not in node else segment] = child
            node = child
            _assert_not_shared(node, tuple(segments[: depth + 1]))
        leaf = segments[-1]
        # Write EVERY spelling the file already carries. Updating only one of a
        # canonical/legacy pair leaves the other stale, and pydantic's
        # validation_alias wins on reload — so the change would silently revert.
        # When the file has none of them, create the canonical key.
        present = [k for k in (leaf, *aliases) if hasattr(node, "get") and k in node]
        if is_image_model:
            for target in present:
                _assert_not_shared(node[target], tuple(segments))
        if value is DELETE_CONFIG_PATH:
            for target in present:
                deletions.append((*segments[:-1], target))
                collection_edit = True
                del node[target]
                changed = True
            continue
        for target in present or [_yaml11_safe(leaf)]:
            if (
                not explicit_pin and not isinstance(value, LiteralPassword)
                and _placeholder_still_accurate(node.get(target), value)
            ):
                # The file holds ${VAR} and the submitted value is just what that
                # placeholder already resolves to — a client that PUT back a whole
                # fetched document, not an operator changing anything. Keep the
                # placeholder; writing the resolved value would put the secret on
                # disk in plaintext.
                continue
            if tuple(segments) == ("outbound_webhooks", "targets") and isinstance(value, list):
                # Reconcile webhook entries in place. Replacing the sequence
                # destroys ruamel comments/flow styles and can materialize
                # resolved secret placeholders.
                existing = node.get(target, [])
                if not isinstance(existing, list):
                    existing = []
                    node[target] = existing

                def identity(item, index):
                    if not isinstance(item, dict):
                        return None
                    if item.get("id"):
                        return item.get("id")
                    return uuid.uuid5(
                        uuid.NAMESPACE_URL,
                        f"outbound-webhook:{index}:{item.get('url')}",
                    ).hex[:12]

                old_by_id = {identity(item, i): item for i, item in enumerate(existing)}
                old_by_url = {
                    item.get("url"): item
                    for item in existing
                    if isinstance(item, dict) and item.get("url")
                }
                ordered = []
                for entry in value:
                    key = entry.get("id")
                    previous = old_by_id.get(key)
                    if previous is None:
                        candidate = old_by_url.get(entry.get("url"))
                        if candidate is not None and not candidate.get("id"):
                            previous = candidate
                    if previous is None:
                        previous = {}
                    for field_name, field_value in entry.items():
                        if field_name == "secret" and _placeholder_still_accurate(
                            previous.get(field_name), field_value
                        ):
                            continue
                        if previous.get(field_name) != field_value:
                            previous[field_name] = _yaml11_safe(field_value)
                    ordered.append(previous)
                existing[:] = ordered
                for sub, leaf_value in _flatten(value):
                    expected.append((((*segments, *sub),), leaf_value))
                changed = True
            else:
                # The startup timeout migration moves a typed YAML scalar,
                # not a newly submitted string (e.g. 1:30 is 90 seconds).
                migrating = (
                    segments == ("openai_compatible", "stream_stall_timeout_seconds")
                    and isinstance(value, str) and _has_placeholder(value)
                    and value == node.get("timeout")
                )
                written = (*segments[:-1], str(target))
                if written in (("email", "imap", "password"), ("email", "smtp", "password")):
                    private = bool(orig_mode & 0o007)
                old = node.get(target)
                replacements[written] = old
                collection_edit |= isinstance(old, (list, dict)) or getattr(
                    old, "style", None
                ) in ("|", ">")
                if isinstance(value, LiteralPassword):
                    from ruamel.yaml.scalarstring import DoubleQuotedScalarString

                    _assert_not_shared(old, written)
                    collection_edit = True
                    dollar = f"odin-literal-{uuid.uuid4().hex}"
                    node[target] = DoubleQuotedScalarString(value.replace("${", dollar + "{"))
                    bindings[dollar] = r"\x24"
                    document._odin_bindings = bindings  # also restore in the round-trip fallback
                elif _bound_list(written, old, value, bindings):
                    node[target], value = _retain_list_items(
                        old, value, bindings, staged_env, tools=written[0] == "tools"
                    )
                else:
                    node[target] = value if migrating else _yaml11_safe(value)
                for sub, leaf_value in _flatten(value):
                    expected.append((((*written, *sub),), leaf_value))
            changed = True

    if changed:
        if collection_edit:
            from .collection_text import CollectionText

            crlf = b"\r\n" in config_path.read_bytes()
            try:
                source = CollectionText(old_text)
                if seeded_profiles:
                    replacements[profiles] = None
                for written, old in replacements.items():
                    if not seeded_profiles or written[:2] != profiles or written == profiles:
                        source.replace(written, old, _lookup(document, written))
                for removed in deletions:
                    if not seeded_profiles or removed[:2] != profiles:
                        source.delete(removed)
                raw_text = source.result()
                if crlf:
                    raw_text = raw_text.replace("\n", "\r\n")
                for marker, spelling in bindings.items():
                    raw_text = raw_text.replace(marker, spelling)
                _assert_lossless(old_text, raw_text, edited, expected,
                                 staged_env=staged_env, offline=offline)
            except Exception:
                # Source spans can be misleading (aliases, tags). Fall back to
                # the independently checked round-trip dump, never retry I/O.
                pass
            else:
                _publish_config(config_path, raw_text, orig_mode, private)
                return
        _dump_atomic(document, config_path, orig_mode, private=private,
                     guard=(old_text, edited, expected),
                     staged_env=staged_env, offline=offline)
    elif expected or edited:
        # Nothing was written, so nothing claimed may be false: a removal the
        # writer could not find (a key the two YAML readers read differently,
        # or one behind a placeholder) or a value it called unchanged must
        # read that way at startup.
        _assert_lossless(old_text, old_text, edited, expected,
                         staged_env=staged_env, offline=offline)


async def _run_settled(write: Callable[[], None]) -> PersistOutcome:
    """Run a sync write to settlement; report result and cancellation.

    The dedicated worker thread communicates one explicit outcome through an
    asyncio Future. That keeps the real write exception available even when
    cancellation arrived first, and waiting for the thread to join keeps the
    caller inside the transaction until no write can escape it.
    """
    loop = asyncio.get_running_loop()
    outcome: asyncio.Future[BaseException | None] = loop.create_future()

    def worker() -> None:
        try:
            write()
        except BaseException as exc:
            loop.call_soon_threadsafe(outcome.set_result, exc)
        else:
            loop.call_soon_threadsafe(outcome.set_result, None)

    thread = threading.Thread(target=worker, name="odin-config-write", daemon=True)
    thread.start()
    was_cancelled = False
    while not outcome.done():
        try:
            await asyncio.shield(outcome)
        except asyncio.CancelledError:
            was_cancelled = True
    thread.join()
    return outcome.result(), was_cancelled


def config_transaction():
    """Hold the shared config lock across a WHOLE mutation.

    Locking only the write is not enough. A config update reads
    ``bot.config``, validates a merged copy, persists, and rebinds
    ``bot.config`` — four steps. Two writers interleaving between the read and
    the rebind means the second one's snapshot predates the first one's change,
    so the rebind drops it from runtime while the leaf-scoped write leaves it
    on disk: runtime and disk silently disagree.

    Every config writer — the generic endpoint, the LLM routes, personality —
    takes THIS lock, so all four steps are serialized. Lock order is
    ``config_transaction()`` OUTER, provider_lock inner; never the reverse.

    Callers inside a transaction use :func:`persist_config_paths_locked` /
    :func:`persist_config_mutation_locked`, which skip re-acquiring it.
    """
    loop = asyncio.get_running_loop()
    lock = _loop_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _loop_locks[loop] = lock
    return lock


async def persist_config_paths_locked(
    changes: Iterable[ConfigChange],
    *,
    path: Path | str | None = None,
    image_model_intent: Mapping[str, str] | None = None,
) -> PersistOutcome:
    """Patch leaves to settlement while the caller holds the transaction.

    Returns ``(write_exception, was_cancelled)``. The caller publishes or
    restores runtime from the real write result, then re-raises cancellation.
    """
    changes = list(changes)
    if not changes and not image_model_intent:
        return None, False
    if image_model_intent is None:
        return await _run_settled(lambda: patch_config_paths(changes, path=path))
    return await _run_settled(
        lambda: patch_config_paths(changes, path=path, image_model_intent=image_model_intent)
    )


async def persist_config_paths(
    changes: Iterable[ConfigChange], *, path: Path | str | None = None
) -> None:
    """Patch leaves off the event loop, under the shared lock, to settlement."""
    changes = list(changes)
    if not changes:
        return
    async with config_transaction():
        exc, was_cancelled = await _run_settled(lambda: patch_config_paths(changes, path=path))
        if was_cancelled:
            raise asyncio.CancelledError
        if exc is not None:
            raise exc
