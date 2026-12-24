"""Private, read-only X11 application scope. No connection creation or input.

Snapshots are native-private evidence, never API/public diagnostics. Queries are
bounded revalidation, NOT an atomic focus/input security boundary. X11 clients
in one server remain mutually untrusted; this does not isolate hostile peers.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
from pathlib import Path
from typing import Any

MAX_DEPTH = 32
MAX_PROPERTY = 4096
MAX_INVENTORY_WINDOWS = 2048
INVENTORY_BATCH = 64
INVENTORY_SECONDS = 0.25
# EWMH menu window types. COMBO is a combo box's popup list (Qt's QComboBox).
MENU_KINDS = ("MENU", "DROPDOWN_MENU", "POPUP_MENU", "COMBO")
# Only these pixel-free reasons may leave the private scope adapter.
SCOPE_REASONS = frozenset(
    {
        "application_identity_unavailable",
        "application_identity_changed",
        "application_scope_unavailable",
        "application_scope_changed",
        "source_scope_unavailable",
        "application_uid_mismatch",
        "application_process_unreadable",
        "no_focused_application",
        "focused_application_outside_source",
    }
)


class ScopeFailure(RuntimeError):  # noqa: N818 - Scope adapter failure API.
    """Static failure: no titles, native IDs, process arguments or paths."""


def _xid(window):
    return int(getattr(window, "id", window))


def _inventory_batch(batch):
    """Pipeline both X requests per window, without caching any map state.

    python-xlib's ordinary Window methods wait for each reply before sending
    the next request. Queue a bounded batch first. Every reply (including a
    BadWindow) still has to succeed for this inventory to prove absence.
    """
    from Xlib.protocol import request  # type: ignore[import-untyped]
    from Xlib.xobject.drawable import Window  # type: ignore[import-untyped]

    if not isinstance(batch[0][0], Window):
        # Alternate display adapters need not expose the wire protocol.
        for window, depth in batch:
            yield window, depth, window.get_attributes(), window.query_tree().children
        return
    pending = [
        (window, depth,
         request.GetWindowAttributes(display=window.display, window=window.id, defer=True),
         request.QueryTree(display=window.display, window=window.id, defer=True))
        for window, depth in batch
    ]
    for window, depth, attributes, tree in pending:
        attributes.reply()
        tree.reply()
        yield window, depth, attributes, tree.children


def _field(value, name):
    return value[name] if isinstance(value, dict) else getattr(value, name)


def _x_client(connection, window):
    """XRes client resource base, not a PID shared by several connections."""
    from Xlib.ext import res  # type: ignore[import-untyped]

    (entry,) = connection.res_query_client_ids(
        [{"client": _xid(window), "mask": res.ClientXIDMask}]
    ).ids
    spec = _field(entry, "spec")
    client = _field(spec, "client")
    if _field(spec, "mask") != res.ClientXIDMask or not client:
        raise ScopeFailure("application_identity_unavailable")
    return client


def no_keyboard_owner(scope, root, focus):
    """Recognize X no-focus values and the WM's off-screen focus sink only."""
    if focus <= 1 or focus == _xid(root):
        return True
    try:
        window = scope._window(focus)
        if (not window.get_attributes().override_redirect
                or _xid(window.query_tree().parent) != _xid(root)):
            return False
        geo = window.get_geometry()
        right = geo.x + geo.width + 2 * geo.border_width
        bottom = geo.y + geo.height + 2 * geo.border_width
        # Use all monitors, including those outside this session's grant.
        monitors = root.xrandr_get_monitors(True).monitors
        if not monitors or any(
            max(geo.x, m.x) < min(right, m.x + m.width_in_pixels)
            and max(geo.y, m.y) < min(bottom, m.y + m.height_in_pixels)
            for m in monitors
        ):
            return False
        check = scope._values(root, "_NET_SUPPORTING_WM_CHECK")
        if len(check) != 1 or check[0] <= 1:
            return False
        wm = scope._window(check[0])
        if scope._values(wm, "_NET_SUPPORTING_WM_CHECK") != check:
            return False
        connection = scope.connection
        owner = connection.get_selection_owner(
            scope._atom(f"WM_S{connection.get_default_screen()}")
        )
        return bool(
            owner and _x_client(connection, window) == _x_client(connection, wm)
            == _x_client(connection, owner)
        )
    except Exception:
        # Missing evidence never turns an unidentified keyboard owner into nobody.
        return False


def _trusted_file(path):
    """Record root-owned, non-writable ancestry as evidence, never admission."""
    try:
        resolved = path.resolve(strict=True)
        for item in (path, *path.parents, resolved, *resolved.parents):
            info = item.stat()
            if info.st_uid != 0 or info.st_mode & 0o022:
                return False
        return stat.S_ISREG(resolved.stat().st_mode)
    except OSError:
        return False


def _process_identity(pid):
    """Authoritative XRes PID, then stable local /proc identity, not WM_PID."""
    if type(pid) is not int or pid <= 1:
        raise ScopeFailure("application_identity_unavailable")
    proc = Path("/proc") / str(pid)

    def read_identity():
        data = (proc / "stat").read_text()
        fields = data[data.rfind(")") + 2 :].split()
        if len(fields) < 20 or fields[0] in {"Z", "X", "x"}:
            raise ScopeFailure("application_identity_unavailable")
        start = int(fields[19])  # field 22; comm can contain spaces and ')'.
        status = (proc / "status").read_text()
        uid_line = next(line for line in status.splitlines() if line.startswith("Uid:"))
        uids = tuple(map(int, uid_line.split()[1:]))
        if len(uids) != 4 or len(set(uids)) != 1 or proc.stat().st_uid != uids[0]:
            raise ScopeFailure("application_identity_unavailable")
        if os.geteuid() not in {0, uids[0]}:
            raise ScopeFailure("application_uid_mismatch")
        executable = (proc / "exe").resolve(strict=True)
        info = (proc / "exe").stat()
        with (proc / "cmdline").open("rb") as stream:
            cmdline = stream.read(16385)
        if not cmdline or len(cmdline) > 16384 or not cmdline.endswith(b"\0"):
            raise ScopeFailure("application_identity_unavailable")
        return (
            start,
            uids,
            executable,
            (info.st_dev, info.st_ino),
            cmdline,
            _trusted_file(executable),
        )

    first = read_identity()
    start, uids, executable, inode, cmdline, trusted = first
    script_identity = None
    if re.match(r"^(?:python|pypy|ruby|perl|node|bash|dash|sh)[0-9.]*$", executable.name):
        # Process-reported argv is evidence, not proof of the script executed.
        script_identity = {
            "interpreter": str(executable),
            "argv_digest": hashlib.sha256(cmdline).hexdigest(),
            "verified": False,
        }
    if first != read_identity():
        raise ScopeFailure("application_identity_changed")
    return {
        "pid": pid,
        "uid": uids[0],
        "start_ticks": start,
        "exe": str(executable),
        "exe_identity": list(inode),
        "script_identity": script_identity,
        "trusted_executable": trusted,
        "cmdline_digest": hashlib.sha256(cmdline).hexdigest(),
    }


class AppScope:
    """Use an owner-provided python-xlib Display; never closes it.

    The worker must run with the application's UID or explicitly provisioned root
    inspection privileges. No privilege escalation is attempted here. Unavailable
    snapshot returns None. assert_snapshot returns fresh evidence or raises a
    static ScopeFailure. rect is root-absolute and clipped to the source monitor.
    """

    def __init__(self, connection):
        # Operator-configured explicit display only. Tests must never access :0.
        name = connection.get_display_name()
        if not isinstance(name, str) or not re.fullmatch(r":[0-9]{1,5}(?:\.[0-9]+)?", name):
            raise ScopeFailure("explicit_local_display_required")
        self.connection = connection
        self._atoms = {}

    def _atom(self, name):
        if name not in self._atoms:
            atom = self.connection.intern_atom(name, only_if_exists=True)
            # A dialog can create an atom after our first read. Never cache None.
            if atom:
                self._atoms[name] = atom
            return atom
        return self._atoms[name]

    def _property(self, window, name):
        atom = self._atom(name)
        if not atom:
            return None
        # GetProperty's length is four-byte units. Never unbounded full_property.
        prop = window.get_property(atom, 0, 0, MAX_PROPERTY // 4)
        if prop is not None and prop.bytes_after:
            raise ScopeFailure("application_scope_unavailable")
        return prop

    def _values(self, window, name):
        prop = self._property(window, name)
        if prop is None:
            return []
        if prop.format != 32:
            raise ScopeFailure("application_scope_unavailable")
        return [int(value) for value in prop.value]

    def _text(self, window, name):
        """Return optional display text and a private change detector.

        COMPOUND_TEXT is not UTF-8 or Latin-1. Don't guess at it, pass its
        escape sequences to AT-SPI, or let it veto a native application.
        Keep distinct unreadable modal titles/classes distinct in snapshots.
        Property bounds, X errors and structural _values reads remain strict.
        """
        prop = self._property(window, name)
        if prop is None:
            return "", b""
        raw = bytes(prop.value)
        encoding = None
        if prop.format == 8 and prop.property_type == self._atom("UTF8_STRING"):
            encoding = "utf-8"
        elif (prop.format == 8 and name != "_NET_WM_NAME"
              and prop.property_type == self._atom("STRING")):
            encoding = "latin-1"
        if encoding:
            try:
                text = raw.decode(encoding).replace("\x00", " ").strip()
                if name != "WM_CLASS" or not any(ord(c) < 32 for c in text):
                    return text, text.encode()
            except UnicodeDecodeError:
                pass
        return "", b"\xff" + f"{prop.format}:{prop.property_type}:".encode() + raw

    def _metadata(self, window):
        title, title_key = self._text(window, "_NET_WM_NAME")
        if not title:
            title, legacy_key = self._text(window, "WM_NAME")
            title_key = legacy_key or title_key
        wm_class, class_key = self._text(window, "WM_CLASS")
        # Titles/classes are provenance, never an application permission list.
        # Task authorization is not inferred from a name or this native binding.
        # Harmless document title changes (dirty asterisk) are not source changes.
        # Modal titles are bound separately.
        return title, wm_class, hashlib.sha256(class_key).hexdigest(), title_key

    def _window(self, value):
        return self.connection.create_resource_object("window", _xid(value))

    def _ancestors(self, window, root):
        result: list[Any] = []
        seen: set[int] = set()
        for _ in range(MAX_DEPTH):
            identity = _xid(window)
            if identity == _xid(root):
                return result
            if identity <= 1 or identity in seen:
                break
            seen.add(identity)
            result.append(window)
            window = window.query_tree().parent
        raise ScopeFailure("application_scope_unavailable")

    def _target(self, focused, root):
        ancestors = self._ancestors(focused, root)
        # Hints locate client top-level beneath possible WM reparenting frames.
        candidates = [
            w for w in ancestors if self._values(w, "WM_STATE") or self._values(w, "_NET_WM_PID")
        ]
        if not candidates:
            raise ScopeFailure("application_scope_unavailable")
        return candidates[-1], ancestors

    def _client_leader(self, window, pid):
        """The window's own hidden client leader in the same process, else None.

        Qt names this never-mapped group-leader window as the WM_TRANSIENT_FOR
        of a dialog created without a parent widget, such as Krita's PNG export
        options. Under ICCCM that dialog is transient for its application group.
        """
        from Xlib import X  # type: ignore[import-untyped]

        values = self._values(window, "WM_CLIENT_LEADER")
        if len(values) != 1 or values[0] <= 1 or values[0] == _xid(window):
            return None
        try:
            leader = self._window(values[0])
            if (leader.get_attributes().map_state == X.IsViewable
                    or self._values(leader, "WM_CLIENT_LEADER") != [values[0]]
                    or self._pid(leader) != pid):
                return None
        except Exception:  # noqa: BLE001 - a missing or foreign leader is no leader
            return None
        return values[0]

    def _pid(self, window):
        # Imports are lazy: importing this module needs no X11 dependency.
        from Xlib.ext import res  # type: ignore[import-untyped]

        reply = self.connection.res_query_client_ids(
            [{"client": _xid(window), "mask": res.LocalClientPIDMask}]
        )
        ids = reply.ids
        if len(ids) != 1:
            raise ScopeFailure("application_identity_unavailable")
        value = ids[0]
        if (
            _field(_field(value, "spec"), "mask") != res.LocalClientPIDMask
            or len(_field(value, "value")) != 1
        ):
            raise ScopeFailure("application_identity_unavailable")
        pid = int(_field(value, "value")[0])
        if pid <= 1:
            raise ScopeFailure("application_identity_unavailable")
        return pid

    def _topology(self, root, monitor):
        values = [int(_field(monitor, k)) for k in ("x", "y", "width", "height")]
        if values[2] <= 0 or values[3] <= 0:
            raise ScopeFailure("source_scope_unavailable")
        reply = root.xrandr_get_monitors(True)
        monitors = []
        if not 1 <= len(reply.monitors) <= 32:
            raise ScopeFailure("source_scope_unavailable")
        for entry in reply.monitors:
            monitors.append(
                [
                    int(_field(entry, k))
                    for k in ("name", "x", "y", "width_in_pixels", "height_in_pixels")
                ]
                + [list(map(int, _field(entry, "crtcs")))]
            )
        if not any(m[1:5] == values for m in monitors):
            raise ScopeFailure("source_scope_unavailable")
        geometry = root.get_geometry()
        return values, {
            "root": _xid(root),
            "size": [geometry.width, geometry.height],
            "monitors": sorted(monitors),
        }

    def _snapshot(self, monitor, *, candidate=None, allow_unfocused=False, for_switch=False):
        from Xlib import X  # type: ignore[import-untyped]

        version = self.connection.res_query_version(1, 2)
        if (version.server_major, version.server_minor) < (1, 2):
            raise ScopeFailure("application_identity_unavailable")
        root = self.connection.screen().root
        source, topology = self._topology(root, monitor)
        focused = self.connection.get_input_focus().focus
        if not (allow_unfocused and candidate is not None) and no_keyboard_owner(
            self, root, _xid(focused)
        ):
            raise ScopeFailure("no_focused_application")
        actual_focus = _xid(self.connection.get_input_focus().focus)
        # Private pointer-hit evidence only, never public window authority.
        if candidate is not None:
            focused = candidate
        focused = self._window(focused)
        target, ancestors = self._target(focused, root)
        pid = self._pid(target)
        process = _process_identity(pid)
        path, focus_metadata = [], []
        for window in ancestors:
            path.append(_xid(window))
            focus_metadata.append(self._metadata(window)[2])
            if self._pid(window) != pid:
                raise ScopeFailure("application_scope_unavailable")
            if _xid(window) == _xid(target):
                break
        _, wm_class, metadata_digest, title_key = self._metadata(target)
        attrs = target.get_attributes()
        if attrs.map_state != X.IsViewable:
            raise ScopeFailure("application_scope_unavailable")
        geo = target.get_geometry()
        origin = root.translate_coords(target, 0, 0)
        if not origin.same_screen:
            raise ScopeFailure("source_scope_unavailable")
        rect = [int(origin.x), int(origin.y), int(geo.width), int(geo.height)]
        left, top = max(rect[0], source[0]), max(rect[1], source[1])
        right = min(rect[0] + rect[2], source[0] + source[2])
        bottom = min(rect[1] + rect[3], source[1] + source[3])
        if right <= left or bottom <= top:
            raise ScopeFailure("focused_application_outside_source")
        states = self._values(target, "_NET_WM_STATE")
        types = self._values(target, "_NET_WM_WINDOW_TYPE")
        # Without COMBO every item in a combo box's list was refused at the press gate.
        allowed_types = {
            self._atom("_NET_WM_WINDOW_TYPE_" + kind)
            for kind in ("NORMAL", "DIALOG", *MENU_KINDS, "UTILITY")
        }
        transient = self._values(target, "WM_TRANSIENT_FOR")
        # A shell surface is prior-focus evidence for a WM transition only.
        # Never extend allowed_types: candidates, input, transient parents and
        # recovery must all continue to reject desktops and panels.
        shell = False
        if any(value not in allowed_types for value in types):
            if (
                not for_switch or candidate is not None or actual_focus != _xid(focused)
                or len(types) != 1 or not types[0]
                or types[0] not in {
                    self._atom("_NET_WM_WINDOW_TYPE_DESKTOP"),
                    self._atom("_NET_WM_WINDOW_TYPE_DOCK"),
                }
                or attrs.override_redirect or transient
                or self._atom("_NET_WM_STATE_MODAL") in states
                or self._atom("_NET_WM_STATE_HIDDEN") in states
            ):
                raise ScopeFailure("application_scope_unavailable")
            # A same-process widget may own keyboard focus. A nested client,
            # popup or prompt is not proof of an unobstructed shell surface.
            for child in ancestors[:len(path) - 1]:
                child_attrs = child.get_attributes()
                if (
                    child_attrs.map_state != X.IsViewable or child_attrs.override_redirect
                    or self._values(child, "WM_TRANSIENT_FOR")
                    or self._values(child, "_NET_WM_WINDOW_TYPE")
                    or self._values(child, "_NET_WM_STATE")
                    or self._values(child, "WM_STATE")
                ):
                    raise ScopeFailure("application_scope_unavailable")
            shell = True
        window_kind = (
            "shell"
            if shell
            else "menu"
            if any(self._atom("_NET_WM_WINDOW_TYPE_" + kind) in types for kind in MENU_KINDS)
            else "dialog"
            if self._atom("_NET_WM_WINDOW_TYPE_DIALOG") in types
            or self._atom("_NET_WM_STATE_MODAL") in states
            else "normal"
        )
        modal = bool(
            transient
            or self._atom("_NET_WM_STATE_MODAL") in states
            or self._atom("_NET_WM_WINDOW_TYPE_DIALOG") in types
        )
        chain, chain_metadata, seen = [], [], {_xid(target)}
        chain_processes = []
        cursor = target
        leader = self._client_leader(target, pid)
        for _ in range(MAX_DEPTH):
            parent_ids = self._values(cursor, "WM_TRANSIENT_FOR")
            if not parent_ids:
                break
            if len(parent_ids) != 1 or parent_ids[0] in seen or parent_ids[0] == _xid(root):
                raise ScopeFailure("application_scope_unavailable")
            seen.add(parent_ids[0])
            cursor = self._window(parent_ids[0])
            # The app's own hidden group leader ends the chain: it is never
            # mapped and carries no WM_STATE, but it is the same process.
            group_leader = parent_ids[0] == leader
            if not group_leader:
                actual, _ = self._target(cursor, root)
                if _xid(actual) != _xid(cursor):
                    raise ScopeFailure("application_scope_unavailable")
            chain_processes.append(_process_identity(self._pid(cursor)))
            _, _, parent_digest, parent_title_key = self._metadata(cursor)
            parent_types = self._values(cursor, "_NET_WM_WINDOW_TYPE")
            parent_states = self._values(cursor, "_NET_WM_STATE")
            if not group_leader and (cursor.get_attributes().map_state != X.IsViewable or any(
                value not in allowed_types for value in parent_types
            )):
                raise ScopeFailure("application_scope_unavailable")
            parent_digest = hashlib.sha256(
                json.dumps(
                    [parent_digest, parent_title_key.hex(), parent_types, parent_states],
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
            chain_metadata.append(parent_digest)
            chain.append(_xid(cursor))
            if group_leader:
                break
        else:
            raise ScopeFailure("application_scope_unavailable")
        focused_target = actual_focus in {_xid(w) for w in ancestors} or actual_focus == _xid(
            target
        )
        evidence = {
            "topology": topology,
            "source_rect": source,
            "source_origin": source[:2],
            "window": _xid(target),
            "focus_window": _xid(focused),
            "focus_path": path,
            "ancestor_path": [_xid(w) for w in ancestors],
            "focus_metadata": focus_metadata,
            "transient_metadata": chain_metadata,
            "window_rect": rect,
            "rect": [left, top, right - left, bottom - top],
            "focused": focused_target,
            # Only unfocused candidate snapshots bind the pre-click keyboard
            # focus. A change to another application invalidates acquisition.
            **({"keyboard_focus": actual_focus} if not focused_target else {}),
            "modal": modal,
            "window_kind": window_kind,
            "modal_kind": (None if not modal else "safe_application"),
            "modal_title_digest": (hashlib.sha256(title_key).hexdigest() if modal else None),
            "transient_chain": chain,
            "process": process,
            "transient_processes": chain_processes,
            # Same-process hidden group leader, or None: the application family.
            "client_leader": leader,
            "wm_class": wm_class,
            "metadata_digest": metadata_digest,
            "states": states,
            "types": types,
        }
        # Bound TOCTOU detection; there is no claim of an atomic X11 transaction.
        if (
            _xid(self.connection.get_input_focus().focus) != actual_focus
            or self._pid(target) != pid
            or _process_identity(pid) != process
            or any(
                _process_identity(self._pid(self._window(wid))) != identity
                for wid, identity in zip(chain, chain_processes, strict=True)
            )
            or self._topology(root, monitor)[1] != topology
        ):
            raise ScopeFailure("application_scope_changed")
        evidence["fingerprint"] = hashlib.sha256(
            json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return evidence

    def focus_candidates(self, monitor):
        """Read-only bounded visible top-level discovery, independent of pointer.

        Candidate snapshots are private; merely seeing a window does not confer
        authority to click it. Native hit testing at the intended anchor is a
        separate dispatch gate. An incomplete traversal is no authority at all.
        """
        from Xlib import X  # type: ignore[import-untyped]

        root = self.connection.screen().root
        self._topology(root, monitor)
        pending = [(root, 0)]
        seen: set[int] = set()
        candidates = []
        deadline = time.monotonic() + INVENTORY_SECONDS
        while pending:
            if time.monotonic() >= deadline or len(seen) >= MAX_INVENTORY_WINDOWS:
                raise ScopeFailure("application_scope_unavailable")
            window, depth = pending.pop()
            wid = _xid(window)
            if wid in seen or depth > MAX_DEPTH:
                raise ScopeFailure("application_scope_unavailable")
            seen.add(wid)
            if wid != _xid(root) and window.get_attributes().map_state == X.IsViewable:
                if self._values(window, "WM_STATE") or self._values(window, "_NET_WM_PID"):
                    try:
                        candidate = self._snapshot(monitor, candidate=window, allow_unfocused=True)
                    except (ScopeFailure, PermissionError):
                        candidate = None
                    if (
                        candidate is not None
                        and not candidate["focused"]
                        and not candidate["modal"]
                    ):
                        candidates.append(candidate)
            children = window.query_tree().children
            if len(children) + len(pending) + len(seen) > MAX_INVENTORY_WINDOWS:
                raise ScopeFailure("application_scope_unavailable")
            pending.extend((child, depth + 1) for child in children)
        # Re-evaluate each candidate after traversal. No partial snapshots.
        for candidate in candidates:
            if self._snapshot(
                monitor, candidate=self._window(candidate["focus_window"]), allow_unfocused=True
            ) != candidate:
                raise ScopeFailure("application_scope_changed")
        # QueryTree siblings are bottom-to-top; LIFO traversal visits the top
        # sibling first. XID sorting destroys that stacking evidence.
        return candidates

    def assert_focus_candidate(
        self, expected_token, monitor, point, *, pointer_query=None,
        allow_focused=False, expected_keyboard_focus=None
    ):
        """Native anchor hit and exact candidate provenance, rechecked before down."""
        from src.computer.runtime.x11_attached import X11AttachedBackend

        if type(expected_token) is not str or len(expected_token) != 64:
            raise ScopeFailure("application_scope_changed")
        x, y = point
        root = self.connection.screen().root
        left, top, width, height = self._topology(root, monitor)[0]
        if not (left <= x < left + width and top <= y < top + height):
            raise ScopeFailure("point_outside_source")
        window = root
        seen = set()
        for _ in range(MAX_DEPTH):
            identity = _xid(window)
            if identity in seen:
                raise ScopeFailure("application_scope_unavailable")
            seen.add(identity)
            query = window.query_pointer() if pointer_query is None else pointer_query(identity)
            if not query.same_screen or (query.root_x, query.root_y) != (x, y):
                raise ScopeFailure("application_scope_changed")
            child = _xid(query.child) if query.child is not None else 0
            if child <= 1:
                break
            window = self._window(child)
        else:
            raise ScopeFailure("application_scope_unavailable")
        current = self._snapshot(monitor, candidate=window, allow_unfocused=True)
        rect = current["window_rect"]
        if expected_keyboard_focus is not None and (
            type(expected_keyboard_focus) is not int
            or (not allow_focused and current["keyboard_focus"] != expected_keyboard_focus)
        ):
            raise ScopeFailure("application_scope_changed")
        if ((current["focused"] and not allow_focused) or current["modal"]
                or current["window_kind"] != "normal"
                or X11AttachedBackend._binding_token(current) != expected_token):
            raise ScopeFailure("application_scope_changed")
        if allow_focused and not current["focused"]:
            raise ScopeFailure("application_scope_changed")
        if not (rect[0] + 24 <= x < rect[0] + rect[2] - 24
                and rect[1] + 80 <= y < rect[1] + rect[3] - 24):
            # Tab/close controls often live in the top strip; exclude it along
            # with decorations. No app-specific semantic close detection exists.
            raise ScopeFailure("focus_anchor_unsafe")
        return current

    def snapshot(self, monitor):
        return self.inspect(monitor)[0]

    def switch_focus(self, monitor):
        """Private prior focus, including non-input shell surfaces, never an input binding."""
        try:
            return self._snapshot(monitor, for_switch=True)
        except Exception:
            return None

    def window_inventory(self, expected, *, crop=None):
        """Complete bounded native map-state sample, separate from input scope.

        Walk the actual tree, not _NET_CLIENT_LIST (which omits override-redirect
        menus). No truncation or skipped BadWindow is acceptable evidence of
        absence. Unrelated windows need no process admission; the sampled target
        does, using XRes plus the existing stable /proc identity guard.
        """
        from Xlib import X  # type: ignore[import-untyped]

        root = self.connection.screen().root
        if _xid(root) != expected["topology"]["root"]:
            raise ScopeFailure("source_scope_unavailable")
        target = self._window(expected["window"])
        deadline = time.monotonic() + INVENTORY_SECONDS

        def guard():
            if (
                _process_identity(self._pid(target)) != expected["process"]
                or target.get_attributes().map_state != X.IsViewable
            ):
                raise ScopeFailure("application_identity_changed")

        guard()
        pending = [(root, 0)]
        discovered = 1
        states: dict[int, int] = {}
        popups = []
        while pending:
            if time.monotonic() >= deadline:
                raise ScopeFailure("application_scope_unavailable")
            batch = [pending.pop() for _ in range(min(INVENTORY_BATCH, len(pending)))]
            for window, depth, attributes, children in _inventory_batch(batch):
                identity = _xid(window)
                state = attributes.map_state
                discovered += len(children)  # Includes outstanding requests in this batch.
                if (time.monotonic() >= deadline or identity in states
                        or state not in {X.IsUnmapped, X.IsUnviewable, X.IsViewable}
                        or discovered > MAX_INVENTORY_WINDOWS or (children and depth >= MAX_DEPTH)):
                    raise ScopeFailure("application_scope_unavailable")
                states[identity] = state
                if state == X.IsViewable and attributes.override_redirect:
                    popups.append(window)
                pending.extend((child, depth + 1) for child in children)
        # Menus that never take input focus (a Qt combo list or popup menu),
        # bound to this target: transient for the target window or its chain,
        # visible on the captured source, owned by the same process. A popup
        # this cannot read is left out: that only leaves a menu appearance
        # unproven, never claims one.
        menu_types = {self._atom("_NET_WM_WINDOW_TYPE_" + kind) for kind in MENU_KINDS}
        family = {expected["window"], *expected.get("transient_chain", ())}
        left, top, width, height = expected["source_rect"]
        # Keep the attribution chain monitor-local even when only a child
        # submenu intersects the delivered crop.
        view = (left, top, width, height)
        if crop is not None:
            view = (left + crop.x, top + crop.y, crop.width, crop.height)

        def in_view(x, y, w, h):
            vx, vy, vw, vh = view
            return x < vx + vw and vx < x + w and y < vy + vh and vy < y + h

        # A submenu may be transient for another popup, not the main
        # window. Admit it only through an unbroken chain of viewable,
        # same-process menu windows back to the captured target family.
        parents = {}
        visible = set()
        for window in popups:
            if time.monotonic() >= deadline:
                raise ScopeFailure("application_scope_unavailable")
            try:
                geometry = window.get_geometry()
                origin = root.translate_coords(window, 0, 0)
                transient = self._values(window, "WM_TRANSIENT_FOR")
                if (
                    menu_types.intersection(self._values(window, "_NET_WM_WINDOW_TYPE"))
                    and len(transient) == 1
                    and origin.same_screen
                    and origin.x < left + width and left < origin.x + geometry.width
                    and origin.y < top + height and top < origin.y + geometry.height
                    and _process_identity(self._pid(window)) == expected["process"]
                ):
                    parents[_xid(window)] = transient[0]
                    if in_view(origin.x, origin.y, geometry.width, geometry.height):
                        visible.add(_xid(window))
            except Exception:
                continue
        menus = []
        for menu, parent in parents.items():
            if menu not in visible:
                continue
            for _ in range(MAX_DEPTH):
                if parent in family:
                    menus.append(menu)
                    break
                if parent not in parents:
                    break
                parent = parents[parent]
        guard()
        if time.monotonic() >= deadline or states.get(expected["window"]) != X.IsViewable:
            raise ScopeFailure("application_scope_changed")
        return {
            "complete": True,
            "root": _xid(root),
            "process": expected["process"],
            "target": expected["window"],
            "windows": sorted(states.items()),
            "menus": sorted(menus),
            "focused_menu_in_view": (
                expected.get("window_kind") == "menu" and in_view(*expected["rect"])
            ),
        }

    def target_state(self, expected, monitor):
        """Measure the prior native target, not absence from the CURRENT focus.

        Only a real BadWindow proves destruction. Scope/PID/topology errors are
        unavailable, never evidence of a successful close. Unmapped is reported
        as disappearance, not a claim that the process exited or a file saved.
        """
        from Xlib import X, error  # type: ignore[import-untyped]

        root = self.connection.screen().root
        source, topology = self._topology(root, monitor)
        if source != expected["source_rect"] or topology != expected["topology"]:
            raise ScopeFailure("source_scope_unavailable")
        target = self._window(expected["window"])
        try:
            attributes = target.get_attributes()
            process = _process_identity(self._pid(target))
        except error.BadWindow:
            return "destroyed"
        if process != expected["process"]:
            return "replaced"
        # A mapped client is unviewable when an ancestor (e.g. its WM frame)
        # is unmapped. That does not unmap the client itself.
        return {
            X.IsViewable: "present",
            X.IsUnviewable: "unviewable",
            X.IsUnmapped: "unmapped",
        }.get(attributes.map_state, "unavailable")

    def inspect(self, monitor):
        """Return private binding and a public-safe, explicit refusal reason."""
        try:
            return self._snapshot(monitor), None
        except ScopeFailure as exc:
            reason = str(exc)
            return None, reason if reason in SCOPE_REASONS else "application_scope_unavailable"
        except PermissionError:
            return None, "application_process_unreadable"
        except Exception:
            return None, "application_scope_unavailable"

    def _own_decoration(self, current, hit, point):
        """Only WM-owned chrome on this exact reparented client, not a WM overlay."""
        root = self.connection.screen().root
        client = self._window(current["window"])
        ancestry = self._ancestors(client, root)
        if len(ancestry) < 2 or [_xid(w) for w in ancestry] != current["ancestor_path"][
            current["ancestor_path"].index(current["window"]):
        ]:
            return False
        branch = self._ancestors(hit, root)
        if not branch or _xid(branch[-1]) != _xid(ancestry[-1]):
            return False
        x, y = point
        left, top, width, height = current["window_rect"]
        if left <= x < left + width and top <= y < top + height:
            return False
        # The root and supporting window must agree, and the frame, hit path
        # and ICCCM manager selection must all belong to that WM via XRes.
        check = self._values(root, "_NET_SUPPORTING_WM_CHECK")
        if len(check) != 1 or check[0] <= 1:
            return False
        wm = self._window(check[0])
        if self._values(wm, "_NET_SUPPORTING_WM_CHECK") != check:
            return False
        owner = self.connection.get_selection_owner(
            self._atom(f"WM_S{self.connection.get_default_screen()}")
        )
        pid = self._pid(wm)
        identity = _process_identity(pid)
        if (not owner or pid == current["process"]["pid"]
                or identity["uid"] != current["process"]["uid"]
                or any(self._pid(w) != pid for w in [owner, *ancestry[1:], *branch])):
            return False
        extents = self._values(client, "_NET_FRAME_EXTENTS")
        if extents and (len(extents) != 4 or max(extents) > 512 or not (
            left - extents[0] <= x < left + width + extents[1]
            and top - extents[2] <= y < top + height + extents[3]
        )):
            return False
        return _process_identity(pid) == identity

    def _drag_hit(self, current, point):
        """Resolve the next held move BEFORE sending it, even the final drop.

        A single root-level XDND icon may obscure the real hit. Walk the stack
        down to the *first* mapped rectangle, never search for a convenient
        same-app window below an obstruction. Ambiguous shaped overlays veto.
        """
        from Xlib import X  # type: ignore[import-untyped]

        root = self.connection.screen().root
        x, y = point
        left, top, width, height = current["rect"]
        if not (left <= x < left + width and top <= y < top + height):
            raise ValueError
        expected = current["ancestor_path"][-1]
        children = root.query_tree().children
        if len(children) > MAX_INVENTORY_WINDOWS:
            raise ValueError
        icon = None
        for child in reversed(children):
            attrs = child.get_attributes()
            if attrs.map_state != X.IsViewable:
                continue
            geo = child.get_geometry()
            border = geo.border_width
            if not (geo.x <= x < geo.x + geo.width + 2 * border
                    and geo.y <= y < geo.y + geo.height + 2 * border):
                continue
            if _xid(child) == expected:
                window = child
                break
            dnd = self._atom("_NET_WM_WINDOW_TYPE_DND")
            if (icon is not None or not dnd or not attrs.override_redirect
                    or self._values(child, "_NET_WM_WINDOW_TYPE") != [dnd]
                    or self._pid(child) != current["process"]["pid"]):
                raise ValueError
            icon = _xid(child)
        else:
            raise ValueError
        # Require a real unbroken input and bounding shape down the frame
        # into the exact client. TranslateCoords alone cannot prove the point
        # wasn't in a hole in the top-level's input shape.
        from Xlib.ext import shape  # type: ignore[import-untyped]

        path = []
        for _ in range(MAX_DEPTH):
            path.append(_xid(window))
            translated = window.translate_coords(root, x, y)
            if not translated.same_screen:
                raise ValueError
            for kind in (shape.SK.Bounding, shape.SK.Input):
                pieces = window.shape_get_rectangles(kind).rectangles
                if len(pieces) > MAX_INVENTORY_WINDOWS or not any(
                    r.x <= translated.x < r.x + r.width and r.y <= translated.y < r.y + r.height
                    for r in pieces
                ):
                    raise ValueError
            if current["window"] in path and self._pid(window) != current["process"]["pid"]:
                raise ValueError
            if not translated.child:
                if current["window"] not in path:
                    raise ValueError
                return icon, path
            window = self._window(translated.child)
        raise ValueError

    def assert_drag_destination(self, expected, point):
        try:
            if self._drag_hit(expected, point) != self._drag_hit(expected, point):
                raise ValueError
        except Exception:
            raise ScopeFailure("pointer_scope_changed") from None

    def assert_snapshot(
        self, expected, monitor, point=None, *, pointer_query=None, require_focused_window=False,
        held_drag=False, allow_decoration=False,
    ):
        current = self.snapshot(monitor)
        if (
            current is None
            or current != expected
            or not current["focused"]
            or current["modal_kind"] == "unrecognized"
        ):
            raise ScopeFailure("application_scope_changed")
        if point is not None:
            try:
                x, y = point
                if type(x) is not int or type(y) is not int:
                    raise ValueError
                left, top, width, height = current["source_rect"]
                if not (left <= x < left + width and top <= y < top + height):
                    raise ValueError
                window = self.connection.screen().root
                seen = set()
                for _ in range(MAX_DEPTH):
                    identity = _xid(window)
                    if identity in seen:
                        raise ValueError
                    seen.add(identity)
                    # Native injection's client is bound to the owned master.
                    query = (
                        window.query_pointer() if pointer_query is None else pointer_query(identity)
                    )
                    if not query.same_screen or (query.root_x, query.root_y) != (x, y):
                        raise ValueError
                    if not _xid(query.child):
                        break
                    window = self._window(query.child)
                else:
                    raise ValueError
                if held_drag:
                    icon, path = self._drag_hit(current, point)
                    actual = self._ancestors(window, self.connection.screen().root)
                    if not actual or ([_xid(w) for w in reversed(actual)] != path and not (
                        icon and _xid(actual[-1]) == icon
                        and all(self._pid(w) == current["process"]["pid"] for w in actual)
                    )):
                        raise ValueError
                    if (self._drag_hit(current, point) != (icon, path)
                            or self.snapshot(monitor) != current):
                        raise ValueError
                    return current
                if (allow_decoration and not require_focused_window
                        and self._own_decoration(current, window, point)):
                    if (self.snapshot(monitor) != current
                            or not self._own_decoration(current, window, point)):
                        raise ValueError
                    return current
                target = self._snapshot(monitor, candidate=window)
                # Compound pixel field input cannot click another same-process
                # window and then send keys to the old keyboard focus.
                if require_focused_window and target["window"] != current["window"]:
                    raise ValueError
                family = {current["window"], *current["transient_chain"]}
                related = (
                    target["window"] in family
                    or bool(family.intersection(target["transient_chain"]))
                    or target["process"] == current["process"]
                )
                if not related:
                    raise ValueError
                # Bounds and provenance checks apply to the actual hit,
                # including every descendant and its transient family, not just
                # the focused top-level. Popup extent may exceed that top-level.
                left, top, width, height = target["rect"]
                if not (left <= x < left + width and top <= y < top + height):
                    raise ValueError
                if self._snapshot(monitor, candidate=window) != target:
                    raise ValueError
                if self.snapshot(monitor) != current:
                    raise ValueError
            except Exception:
                raise ScopeFailure("pointer_scope_changed") from None
        return current
