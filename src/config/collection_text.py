"""Render changed config collections without reassigning YAML comment tokens.

Standalone lines belong to gaps, inline comments to their entries. The last
entry's line, not the YAML collection end mark, ends a block replacement.
"""

from __future__ import annotations

from bisect import bisect_left
from typing import Any

from ruamel.yaml.nodes import MappingNode, SequenceNode
from ruamel.yaml.scalarstring import DoubleQuotedScalarString
from ruamel.yaml.tokens import AliasToken, AnchorToken, BlockEntryToken, FlowEntryToken

from .schema import _ENV_PLACEHOLDER
from .webhook_text import _content_end, _entry, _implicit_null, _render, _source_nodes, _yaml


class CollectionText:
    def __init__(self, text: str):
        self.text = text
        masked = _ENV_PLACEHOLDER.sub(lambda m: "x" * len(m[0]), text)
        tokens = list(_yaml().scan(masked))
        self.root = _source_nodes(masked, tokens)
        self.anchors = [
            t.start_mark.index for t in tokens if isinstance(t, (AnchorToken, AliasToken))
        ]
        self.dashes = [t.start_mark for t in tokens if isinstance(t, BlockEntryToken)]
        self.commas = [t.start_mark.index for t in tokens if isinstance(t, FlowEntryToken)]
        self.edits: list[tuple[int, int, str]] = []
        self.additions: dict[Any, dict] = {}
        self.removals: dict[Any, set] = {}

    def _check_span(self, node: Any) -> None:
        # Aliases share the defining node's marks. Let the round-trip writer
        # handle the edit rather than splice at another entry's position.
        if node.anchor or any(
            node.start_mark.index <= at < node.end_mark.index for at in self.anchors
        ):
            raise ValueError("anchored YAML requires round-trip editing")

    def _end(self, node: Any) -> int:
        end = _content_end(node)
        if self.text[end - 1:end] == "\n":
            return end - 1
        newline = self.text.find("\n", end)
        return len(self.text) if newline < 0 else newline

    def _block(self, node: Any, old: Any, new: Any, first: int) -> str:
        from .persistence import _same_literal

        col = node.start_mark.column
        indent = " " * col
        mapping = isinstance(node, MappingNode)
        if mapping:
            rows = [(k.start_mark.index, v) for k, v in node.value]
            keys = list(old)
        else:
            starts = [m.index for m in self.dashes if m.column == col
                      and node.start_mark.index <= m.index < node.end_mark.index]
            rows = list(zip(starts, node.value, strict=True))
            keys = list(range(len(old)))

        # Each standalone comment belongs to the entry below it. Keep the
        # notes of a removed entry with the next surviving original entry.
        cursor = first
        gaps = []
        for start, child in rows:
            gaps.append(self.text[cursor:start - col] if start > cursor else "")
            cursor = self._end(child) + 1
        pieces: list[str] = []
        remaining = list(enumerate(keys))
        matches = []
        for key in new if mapping else range(len(new)):
            value = new[key]
            match = next(((i, k) for i, k in remaining if (
                k == key if mapping else _same_literal(old[k], value)
            )), None)
            if match is not None:
                remaining.remove(match)
            matches.append((key, match))
        gaps.append("")
        for i, _ in remaining:
            gaps[i + 1] = gaps[i] + gaps[i + 1]
        for key, match in matches:
            value = new[key]
            if match is None:
                rendered = _render({key: value} if mapping else [value])
                offset = 0 if mapping else 2  # _render's root sequence indent
                line = "\n".join(indent + s[offset:] for s in rendered.split("\n"))
            else:
                index, old_key = match
                pieces.append(gaps[index])
                start, child = rows[index]
                end = self._end(child)
                line = indent + self.text[start:end]
                if not _same_literal(old[old_key], value):
                    begin = self._start(child)
                    prefix = self.text[start:begin]
                    line = indent + prefix + self._value(child, old[old_key], value, col)
            pieces.append(line + "\n")
        if not new:
            pieces.append(indent + ("{}" if mapping else "[]") + "\n")
        pieces.append(gaps[-1])
        return "".join(pieces)[:-1]

    def _start(self, node: Any) -> int:
        start = node.start_mark.index
        if isinstance(node, (MappingNode, SequenceNode)) and not node.flow_style:
            start -= node.start_mark.column
            while start:
                previous = self.text.rfind("\n", 0, start - 1) + 1
                line = self.text[previous:start].strip()
                if line and not line.startswith("#"):
                    break
                start = previous
        return start

    def _value(self, node: Any, old: Any, new: Any, key_column: int) -> str:
        if ((isinstance(node, MappingNode) and isinstance(new, dict))
                or (isinstance(node, SequenceNode) and isinstance(new, list))):
            if not node.flow_style:
                value = self._block(node, old, new, self._start(node))
                if not new and node.start_mark.column == key_column:
                    value = "  " + value
                return value
        end = _content_end(node)
        suffix = self.text[end:self._end(node)]
        style = getattr(node, "style", None)
        if style in ("|", ">"):
            header = self.text[node.start_mark.index:end].split("\n", 1)[0]
            suffix = " #" + header.split("#", 1)[1] if "#" in header else ""
            if isinstance(new, str) and not isinstance(new, DoubleQuotedScalarString):
                new = str(new)
        if getattr(node, "flow_style", False) and node.start_mark.line != node.end_mark.line:
            return self._flow(node, old, new) + suffix
        prefix = " " if _implicit_null(node) else ""
        return prefix + _render(new, flow=True, style=self._style(node, new)) + suffix

    @staticmethod
    def _style(node: Any, new: Any) -> str | None:
        return '"' if isinstance(new, DoubleQuotedScalarString) else getattr(node, "style", None)

    def _flow(self, node: Any, old: Any, new: Any) -> str:
        from .persistence import _same_literal

        mapping = isinstance(node, MappingNode)
        rows = node.value if mapping else [(item, item) for item in node.value]
        keys = list(old) if mapping else list(range(len(old)))
        gaps = []
        for i, (_, value) in enumerate(rows):
            end = value.end_mark.index
            stop = rows[i + 1][0].start_mark.index if i + 1 < len(rows) else node.end_mark.index - 1
            if not _implicit_null(value):
                gaps.append(self.text[end:stop].lstrip(","))
                continue
            # An empty value ends at the colon. Its comma can follow spaces
            # or a comment containing commas, so remove only the separator.
            pos = bisect_left(self.commas, end)
            if pos < len(self.commas) and self.commas[pos] < stop:
                comma = self.commas[pos]
                gaps.append(self.text[end:comma] + self.text[comma + 1 : stop])
            else:
                gaps.append(self.text[end:stop])
        start = node.start_mark.index
        result = self.text[start:rows[0][0].start_mark.index if rows else node.end_mark.index - 1]
        remaining = list(enumerate(keys))
        for pos, key in enumerate(new if mapping else range(len(new))):
            match = next(((i, k) for i, k in remaining if (
                k == key if mapping else _same_literal(old[k], new[key])
            )), None)
            fragment = _render({key: new[key]} if mapping else [new[key]], flow=True)[1:-1]
            gap = ""
            if match is not None:
                remaining.remove(match)
                i, k = match
                if _same_literal(old[k], new[key]):
                    fragment = self.text[rows[i][0].start_mark.index:rows[i][1].end_mark.index]
                    # Without separation ruamel reads `key:,` as the key `key:`.
                    if mapping and _implicit_null(rows[i][1]) and fragment.endswith(":"):
                        fragment += " "
                gap = gaps[i]
            result += fragment + ("," if pos + 1 < len(new) else "")
            result += gap if "#" in gap else (" " if pos + 1 < len(new) else "")
        result += "".join(gaps[i] for i, _ in remaining if "#" in gaps[i])
        return result + ("}" if mapping else "]")

    def replace(self, path: tuple, old: Any, new: Any) -> None:
        parent = self.root
        for index, segment in enumerate(path):
            key, node = _entry(parent, segment)
            if node is None:
                values = self.additions.setdefault(parent, {})
                for part in path[index:-1]:
                    values = values.setdefault(part, {})
                values[path[-1]] = new
                return
            if index < len(path) - 1 and not isinstance(node, MappingNode):
                for part in reversed(path[index + 1:]):
                    new = {part: new}
                break
            if index < len(path) - 1:
                parent = node
        self._check_span(node)
        if _implicit_null(node):
            at = node.end_mark.index
            prefix = ": " if at == key.end_mark.index else " "
            self.edits.append((at, at, prefix + _render(new, flow=True)))
        elif parent.flow_style:
            value = (self._flow(node, old, new) if getattr(node, "flow_style", False)
                     and node.start_mark.line != node.end_mark.line
                     else _render(new, flow=True, style=self._style(node, new)))
            self.edits.append((node.start_mark.index, _content_end(node), value))
        else:
            start = self._start(node)
            replacement = self._value(node, old, new, key.start_mark.column)
            self.edits.append((start, self._end(node), replacement))

    def delete(self, path: tuple) -> None:
        parent = self.root
        for segment in path[:-1]:
            _, parent = _entry(parent, segment)
        self.removals.setdefault(parent, set()).add(path[-1])

    def _remove_entries(self, parent: Any, keys: set) -> None:
        empty = len(keys) == len(parent.value) and parent not in self.additions
        for index, (key, node) in enumerate(parent.value):
            if key.value not in keys:
                continue
            self._check_span(node)
            if parent.flow_style:
                start, end = key.start_mark.index, node.end_mark.index
                self.edits.append((start, end, ""))
                # Only remove the separator token, not comments between it
                # and the value (which may themselves contain commas).
                stop = (parent.value[index + 1][0].start_mark.index
                        if index + 1 < len(parent.value) else parent.end_mark.index)
                for at in self.commas:
                    if end <= at < stop:
                        self.edits.append((at, at + 1, ""))
            else:
                start = key.start_mark.index - key.start_mark.column
                end = self._end(node) + 1
                replacement = " " * key.start_mark.column + "{}\n" if empty and not index else ""
                self.edits.append((start, end, replacement))

    def result(self) -> str:
        text = self.text
        for parent, keys in self.removals.items():
            self._remove_entries(parent, keys)
        for parent, values in self.additions.items():
            if parent.flow_style:
                at = parent.end_mark.index - 1
                entry = _render(values, flow=True)[1:-1]
                removed = self.removals.get(parent, set())
                comma = (parent.value and parent.value[-1][0].value not in removed
                         and not any(parent.value[-1][1].end_mark.index <= p < at
                                     for p in self.commas))
                self.edits.append((at, at, (", " if comma else "") + entry))
            else:
                at = parent.end_mark.index
                # Insert after the mapping's own trailer, not between the
                # old collection and its comments. Stay before the next key.
                at -= parent.end_mark.column
                lines = _render(values).split("\n")
                prefix = "" if not at or text[at - 1] == "\n" else "\n"
                self.edits.append((at, at, prefix + "".join(" " * parent.start_mark.column + s
                                                           + "\n" for s in lines)))
        for start, end, replacement in sorted(self.edits, reverse=True):
            text = text[:start] + replacement + text[end:]
        return text
