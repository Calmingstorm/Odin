"""Discovery bounds: one complete tools/list per server, refused as a whole past its bounds.

These run the real discovery loop on a real connection object. Only the JSON-RPC
request is replaced, so pagination, counting and schema accounting are the
production code. A refused listing publishes nothing: the manager never sees a
partial snapshot, and no allowlist applies before discovery succeeds.
"""

from __future__ import annotations

import json

import pytest

from src.config.schema import MCPConfig
from src.tools.mcp import protocol as proto
from src.tools.mcp.client import MCPServerConnection
from src.tools.mcp.errors import MCPProtocolError


def _ceiling(field: str) -> int:
    meta = MCPConfig.model_fields[field].metadata
    return next(item.le for item in meta if getattr(item, "le", None) is not None)


PER_SERVER_CEILING = _ceiling("max_published_tools_per_server")


def _connection(pages: list[list[dict]]):
    """A connected stdio connection whose tools/list serves *pages* in order."""
    conn = MCPServerConnection("big", "stdio")
    conn.connected = True
    conn.era = proto.ERA_LEGACY
    conn.negotiated_version = "2025-06-18"
    requests: list[dict] = []

    async def request(method, params, **kwargs):
        assert method == "tools/list"
        requests.append(dict(params))
        index = int(params.get("cursor", "0"))
        result = {"tools": pages[index]}
        if index + 1 < len(pages):
            result["nextCursor"] = str(index + 1)
        return result

    conn._request = request
    return conn, requests


def _tool(i: int, schema: dict | None = None) -> dict:
    return {"name": f"t{i}", "description": "test", "inputSchema": schema or {"type": "object"}}


def _schema_of_size(nbytes: int) -> dict:
    """A valid object schema whose JSON, as discovery measures it, is exactly *nbytes*."""
    schema = {"type": "object", "properties": {"p": {"type": "string", "description": ""}}}
    schema["properties"]["p"]["description"] = "x" * (nbytes - len(json.dumps(schema).encode()))
    assert len(json.dumps(schema).encode()) == nbytes
    return schema


def _pages(tools: list[dict], per_page: int) -> list[list[dict]]:
    return [tools[i:i + per_page] for i in range(0, len(tools), per_page)]


async def test_a_server_can_list_as_many_tools_as_it_may_publish():
    """The discovery bound follows the per-server publication ceiling (256)."""
    assert PER_SERVER_CEILING == 256
    conn, _ = _connection([[_tool(i) for i in range(PER_SERVER_CEILING)]])
    result = await conn.discover_tools()
    assert len(result.tools) == PER_SERVER_CEILING
    assert not any(record.excluded for record in result.tools)


async def test_one_tool_past_the_bound_refuses_the_whole_listing():
    conn, _ = _connection([[_tool(i) for i in range(PER_SERVER_CEILING + 1)]])
    with pytest.raises(MCPProtocolError, match="more than 256 tools discovered"):
        await conn.discover_tools()


async def test_excluded_tools_count_toward_the_tool_bound_but_not_the_schema_total():
    invalid = {"type": "string"}  # not object input: excluded, kept for diagnostics
    oversized = {"type": "object", "description": "x" * 200_000}  # past the per-tool bound
    tools = [_tool(i, _schema_of_size(2000)) for i in range(250)]
    tools += [_tool(250 + i, invalid) for i in range(3)]
    tools += [_tool(253 + i, oversized) for i in range(3)]
    # Counted, the excluded schemas would take the total past 512 KiB.
    excluded_bytes = 3 * len(json.dumps(oversized).encode())
    assert 250 * 2000 + excluded_bytes > proto.MAX_SCHEMA_BYTES_PER_SERVER
    conn, _ = _connection([tools])
    result = await conn.discover_tools()
    assert len(result.tools) == 256
    assert sum(record.excluded for record in result.tools) == 6
    conn, _ = _connection([tools + [_tool(999, invalid)]])
    with pytest.raises(MCPProtocolError, match="more than 256 tools discovered"):
        await conn.discover_tools()


async def test_exactly_512_kib_of_valid_schemas_is_accepted():
    assert proto.MAX_SCHEMA_BYTES_PER_SERVER == 512 * 1024
    tools = [_tool(i, _schema_of_size(2048)) for i in range(256)]
    conn, _ = _connection([tools])
    result = await conn.discover_tools()
    assert len(result.tools) == 256 and not any(r.excluded for r in result.tools)


async def test_one_byte_past_512_kib_refuses_the_listing():
    tools = [_tool(i, _schema_of_size(2048)) for i in range(255)]
    tools.append(_tool(255, _schema_of_size(2049)))
    conn, _ = _connection([tools])
    with pytest.raises(MCPProtocolError, match="combined tool schemas exceed 524288 bytes"):
        await conn.discover_tools()


async def test_exactly_64_pages_are_read():
    assert proto.MAX_LIST_PAGES == 64
    conn, requests = _connection(_pages([_tool(i) for i in range(256)], 4))
    result = await conn.discover_tools()
    assert len(requests) == 64
    assert [record.name for record in result.tools] == [f"t{i}" for i in range(256)]


async def test_a_continuation_after_page_64_refuses_the_listing():
    conn, requests = _connection(_pages([_tool(i) for i in range(65)], 1))
    with pytest.raises(MCPProtocolError, match="tools/list exceeded 64 pages"):
        await conn.discover_tools()
    assert len(requests) == 64, "the 65th page is never requested"


@pytest.mark.parametrize("schema_bytes", [1024, 3072])
@pytest.mark.parametrize("per_page", [138, 50])
async def test_a_138_tool_server_with_generous_schemas_is_discovered(schema_bytes, per_page):
    """The next YAMC release: 138 tools. At 3 KiB each its schemas (414 KiB)
    were past the old 256 KiB total; they now fit in one listing."""
    tools = [_tool(i, _schema_of_size(schema_bytes)) for i in range(138)]
    conn, requests = _connection(_pages(tools, per_page))
    result = await conn.discover_tools()
    assert len(result.tools) == 138
    assert not any(record.excluded for record in result.tools)
    assert len(requests) == -(-138 // per_page)
