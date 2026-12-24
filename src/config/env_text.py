"""Locate text bindings without first injecting their contents into YAML."""

from __future__ import annotations

import re
from types import UnionType
from typing import Annotated, Any, Literal, get_args, get_origin

import yaml
from yaml.nodes import MappingNode, ScalarNode, SequenceNode


def bare_text(value: str) -> str:
    """Keep the env-file workaround: the binding itself may be YAML quoted."""
    value = value.strip(" \t")
    if len(value) >= 2 and value[0] in "'\"" and value[0] == value[-1]:
        try:
            quoted = yaml.compose(value, Loader=yaml.SafeLoader)
        except yaml.YAMLError:
            return value
        if isinstance(quoted, ScalarNode) and quoted.end_mark.index == len(value):
            return quoted.value
    return value


def _field(model: Any, key: str) -> Any:
    if get_origin(model) is dict:
        return get_args(model)[1]
    for name, field in getattr(model, "model_fields", {}).items():
        alias = field.validation_alias
        if name == key or key in getattr(alias, "choices", (alias,)):
            return field.annotation
    return None


def _flow_text(value: str) -> str | None:
    """Return a single item, or leave a zero/multi-item splice to YAML."""
    if not value.strip():
        return None
    if "," in value:
        try:
            items = yaml.compose(f"[{value}]", Loader=yaml.SafeLoader)
        except yaml.YAMLError:
            return value
        if isinstance(items, SequenceNode):
            if len(items.value) > 1:
                return None
            # Drop only a YAML separator, not a comma inside quoted text.
            # The surrounding list may already supply the next separator.
            if items.value and isinstance(items.value[0], ScalarNode):
                return value.rstrip(" \t\r\n").removesuffix(",")
    return value


def quote_text(text: str, model: Any, bindings: dict[str, str]) -> str:
    """Replace marked text scalars in source order. Leave all other bindings
    for the legacy YAML expansion (numbers, switches, keys, whole maps, etc.).
    Compose rather than construct: aliases share nodes and tags are not decoded.
    """
    try:
        root = yaml.compose(text, Loader=yaml.SafeLoader)
    except yaml.YAMLError:
        # Some files need a structural expansion to become YAML at all.
        return re.sub("|".join(bindings), lambda m: bindings[m[0]], text)
    pattern = re.compile("|".join(bindings))

    def expand(s: str) -> str:
        return pattern.sub(lambda match: bindings[match[0]], s)

    seen: set[tuple[Any, Any]] = set()
    replacements: dict[int, str] = {}

    def visit(node: Any, kind: Any, flow_item: bool = False) -> None:
        if (node, kind) in seen:
            return
        seen.add((node, kind))
        origin = get_origin(kind)
        if origin is UnionType:
            if (isinstance(node, ScalarNode) and not node.style and node.value in bindings
                    and type(None) in get_args(kind)
                    and bindings[node.value].strip() in {"", "~", "null", "Null", "NULL"}):
                return
            if (isinstance(node, ScalarNode) and not node.style and node.value in bindings
                    and str in get_args(kind) and bindings[node.value].lstrip().startswith("{")):
                # Agent allowlists accept both a model string and a whole row.
                return
            for option in get_args(kind):
                visit(node, option, flow_item)
        elif origin is Annotated:
            visit(node, get_args(kind)[0], flow_item)
        elif isinstance(node, MappingNode):
            for key, child in node.value:
                if key.tag == "tag:yaml.org,2002:merge":
                    for source in child.value if isinstance(child, SequenceNode) else [child]:
                        visit(source, kind)
                elif isinstance(key, ScalarNode):
                    field = _field(kind, expand(key.value))
                    if field is not None:
                        visit(child, field)
        elif isinstance(node, SequenceNode) and origin is list:
            for item in node.value:
                visit(item, get_args(kind)[0], node.flow_style)
        elif (isinstance(node, ScalarNode) and (kind is str or origin is Literal)
              and node.tag == "tag:yaml.org,2002:str" and pattern.search(node.value)):
            value = pattern.sub(lambda m: bindings[m[0]].rstrip("\r\n"), node.value)
            if not node.style and node.value in bindings:
                item = _flow_text(value) if flow_item else value
                if item is None:
                    return
                value = bare_text(item)
            elif not node.style:
                value = value.strip(" \t")
            replacements[node.end_mark.index] = yaml.safe_dump(
                value, default_style='"', width=float("inf")
            ).rstrip("\n")

    visit(root, model)
    if replacements:
        # A node starts before its anchor/tag, a scalar token starts after it.
        tokens = yaml.scan(text, Loader=yaml.SafeLoader)
        edits = [(t.start_mark.index, t.end_mark.index) for t in tokens
                 if isinstance(t, yaml.ScalarToken) and t.end_mark.index in replacements]
        for start, end in reversed(edits):
            newline = "\n" if text[end - 1] in "\r\n\x85\u2028\u2029" else ""
            text = text[:start] + replacements[end] + newline + text[end:]
    # A binding in a comment must not introduce live lines into the file.
    if "#" in text:
        from .schema import _live_span

        spans = [_live_span(t, text) for t in yaml.scan(text, Loader=yaml.SafeLoader)]
        return pattern.sub(lambda m: bindings[m[0]] if any(a <= m.start() < b for a, b in spans)
                           else "", text)
    return expand(text)
