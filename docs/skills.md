# Skills Reference

Skills are user-created Python tools that extend Odin at runtime. Trusted local creation and editing execute the Python module, then validate its runtime tool definition before publication. Edits hot-reload and successful skills are available immediately via `invoke_skill`. The separate AST validator does not execute code; URL installation additionally runs static validation and prohibited-construct checks before loading. These checks are not a sandbox and do not restrict the capabilities of the supplied context.

## Creating a Skill

```python
SKILL_DEFINITION = {
    "name": "check_ssl",           # Lowercase, underscores, max 50 chars
    "description": "Check SSL certificate expiry for a domain",
    "input_schema": {
        "type": "object",
        "properties": {
            "domain": {
                "type": "string",
                "description": "Domain to check"
            }
        },
        "required": ["domain"]
    }
}

async def execute(inp: dict, context) -> str:
    """Entry point. Must be async. Returns a string result."""
    result = await context.execute_tool(
        "http_probe",
        {"url": f"https://{inp['domain']}", "timeout": 10}
    )
    return f"SSL check for {inp['domain']}:\n{result}"
```

## Skill Lifecycle

| Tool | Description |
|------|-------------|
| `create_skill` | Create from Python code. Validates, loads, immediately available. |
| `edit_skill` | Replace code. Re-validates and hot-reloads. |
| `invoke_skill` | Execute by name in the same turn it's created. |
| `delete_skill` | Remove permanently. |
| `enable_skill` / `disable_skill` | Toggle without deleting. |
| `install_skill` | Download and load from a URL. |
| `export_skill` | Export as a Python file attachment. |
| `skill_status` | Version, author, dependencies, config, execution stats. |
| `list_skills` | List all user-created skills. |

## Context API

The `context` parameter passed to `execute()` provides:

### Command Execution
- `run_on_host(alias, cmd)` → `str` — Run shell command via SSH
- `read_file(host, path, lines=200, start_line=1, raw=False)` → `str` — Read a contiguous file range; use `raw=True` for byte-faithful UTF-8 text in a length-framed metadata envelope

### Tool Execution
- `execute_tool(name, input)` → `str` — Call an allowlisted tool (`web_search`, `fetch_url`, `browser_read_page`, etc.; the full list is under [Safe Tools](#safe-tools))

### HTTP
- `http_get(url, headers={})` → `dict | str | bytes`
- `http_post(url, json={}, headers={})` → `dict | str | bytes`

JSON comes back parsed and text as `str`. A file (image, audio, PDF, archive, Office document) comes back as `bytes`, ready for `post_file`.

### Memory & Knowledge
- `remember(key, value)` — Store persistent fact
- `recall(key)` → `str | None` — Retrieve fact
- `search_knowledge(query, limit=5)` → `list[dict]` — Search knowledge base
- `ingest_document(content, source)` → `int` — Add to knowledge base
- `search_history(query, limit=10)` → `list[dict]` — Search conversation history

### Scheduling
- `schedule_task(description, action, channel_id, **kwargs)` → `dict`
- `list_schedules()` → `list[dict]`
- `update_schedule(id, **kwargs)` / `delete_schedule(id)`

### Discord
- `post_message(text)` — Send to invoking channel
- `post_file(data, filename, caption="")` — Post file attachment

### Utility
- `get_hosts()` → `list[str]` — Available host aliases
- `get_config(key, default=None)` — Read skill config value
- `get_all_config()` → `dict` — All config for this skill
- `log(msg)` — Log to skill logger

## Limits

| Limit | Value |
|-------|-------|
| Execution timeout | 120 seconds |
| Output truncation | 50,000 characters |
| Tool calls | 50 per execution |
| HTTP requests | 20 per execution |
| Messages sent | 10 per execution |
| Files sent | 10 per execution |
| Dependencies | 10 max per skill |

## Safe Tools

`execute_tool()` accepts only these allowlisted tools:

`read_file`, `memory_manage`, `web_search`, `fetch_url`, `http_probe`, `browser_read_page`, `browser_read_table`

Any other tool name is refused with a message, before anything runs. For knowledge, history and
schedules use the context helpers instead: `await context.search_knowledge(query)`,
`await context.search_history(query)` and `context.list_schedules()` (synchronous). Other tools,
such as `search_audit`, `list_knowledge`, `list_skills`, `list_tasks`, `parse_time` and
`browser_screenshot`, are not available through `execute_tool()`.

Destructive tools (`run_command`, `apply_patch`, etc.) are blocked. Use `run_on_host()` for shell access.

## Blocked Paths

Skills cannot read these files via `read_file`:
- `.env*`, `config.yml`, `config.yaml`
- `/etc/shadow`, SSH keys, `.ssh/`
- `credentials.json`, `.kube/config`

## Dependencies

Skills can declare pip dependencies:

```python
SKILL_DEFINITION = {
    ...
    "dependencies": ["requests>=2.0", "beautifulsoup4"],
}
```

Dependencies are auto-installed via pip on skill creation (120s timeout). Max 10 per skill.

While chat is saving a skill, the WebUI refuses changes to that skill, and vice versa. The refused change has no effect. Try again after the save finishes. Changes made through the WebUI, including settings changes, wait for one another.

## Skill Config

Skills can declare a config schema for operator-tunable settings:

```python
SKILL_DEFINITION = {
    ...
    "config_schema": {
        "type": "object",
        "properties": {
            "timeout_seconds": {
                "type": "integer",
                "default": 10,
                "minimum": 1,
                "maximum": 120
            }
        }
    }
}
```

Access via `context.get_config("timeout_seconds", 10)`. Set via web UI or `skill_status` API.
