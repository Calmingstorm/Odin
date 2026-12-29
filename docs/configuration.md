# Configuration Reference

Odin reads configuration from `config.yml` at startup. Environment variable substitution is supported via `${VAR}` and `${VAR:-default}` syntax. An unset `${VAR}` stops startup with a configuration error, except inside a YAML comment, where placeholders are ignored.

In text settings, trailing line endings (LF, CR or CRLF) are removed from each variable, even inside a longer string; internal line breaks stay. `"${VAR}"` or `'${VAR}'` gives exactly the remaining text, including spaces, quotes and backslashes. An unquoted setting strips outer blanks, and a bare `${VAR}` reads a pair of quotes around the whole value as YAML quotes, for compatibility with env files. Numbers, switches, whole lists and maps still use YAML syntax, as do defaults and unquoted list expansions such as `allowed_users: [${IDS}]`.

## Discord

```yaml
discord:
  token: "${DISCORD_TOKEN:-}"   # Bot token; empty until WebUI setup saves one
  allowed_users: []              # User IDs (empty = all allowed)
  channels: []                   # Channel IDs (empty = all)
  respond_to_bots: false         # Reply to other bots
  require_mention: true          # Only respond when @mentioned
  ignore_bot_ids: []             # Bot IDs to never respond to
  reply_context: true            # A reply sees the message it replies to
  live_updates: false            # Post short progress notes while a turn works
  auto_steer: false              # A requester's follow-up joins their running turn
  auto_steer_everyone: false     # With auto_steer: other admins' text messages join too
```

With `reply_context` on (the default), a person's Discord reply to an earlier message also gives Odin that
message, quoted and labelled as history: its author, time, text and embed text, the files it carried (name, size
and link), and its still images, under the same `attachments.image_max_bytes` limit as images in the reply
itself (counted on the bytes as they arrive). Only a direct reply in the same channel is resolved; replies from
bots and webhooks and a bare `continue`/`resume` command are handled as before. Fetching the
replied-to message and its images ends within 10 seconds; anything that didn't arrive is named as not loaded.
Turn it off to handle replies like any other message.

A message a person forwards to Odin is quoted the same way, whatever `reply_context` says: a forward has no text of
its own, only what it carries. The mention rules don't change, so where `require_mention` applies a forward alone
isn't answered, even when the forwarded text mentions Odin.

The completion check judges a reply against its whole request, quoted message included. Trajectories record the
quoted history as `reply_context` (and mark the turn `reply_turn`), under the same `observability` settings as the
request text: `trajectory_user_content`, `max_user_content_chars`, and the same secret scrubbing.

### Live updates

`live_updates` is off by default, and off means Odin behaves exactly as without it. Turn it on (WebUI: Discord, Global
defaults, "Post live updates while working") to let Discord chat turns post short progress notes while they work,
the way a coding assistant narrates its steps. It works like the require-mention and bot-response defaults: each server
(its header row on the Discord page) and each channel (the channel table) can override it either way, and DMs always
use the global setting.

- A note is one line that Odin starts with `Update: `, written in the same response as his tool calls: at the start
  of each stage of the work, before a step that may take more than about 30 seconds, and for a verified finding or a
  change of plan. A task usually gets several notes, but not one per tool call. Odin is asked for notes only on
  requests that carry tools, while the setting is on; his saved prompt never changes.
- The label only marks a deliberate note, so other text beside a tool call is never posted. The channel shows the
  note without it, as a plain sentence. Odin's own replies are posted as written, including one that starts with
  `Update:`.
- A note is posted once, when the first tool of its batch actually starts, as a plain, silent channel message: no
  reply, no notification, no pings, no link previews. Notes that wait behind a slow send go out together as one
  message (the newest are kept when they don't fit), and the same secret scrubbing as final replies applies.
- A note written before your newest `/steer` is dropped if it hasn't gone out yet; `/steer` stays the way to redirect
  a running turn. A Discord reply to a note is an ordinary message and waits for the next turn.
- Notes stop when the turn ends; the final reply waits only for a note that is already sending. Unsent notes are
  dropped, never posted after the final reply.
- The setting for the turn's channel (its override, else its server's, else the global one) is read when each turn
  starts, and again when a turn resumes; turning it off there pauses notes at once.
  Turning it back on can let a turn that started with it on post a note prepared before the pause. A send already
  inside Discord's client can still arrive.
- Only Discord chat turns post notes. WebUI and API chats, loops, agents and schedules never do.
- Odin's log records content-free counts per turn: notes generated, dropped (with the reason), submitted and
  confirmed.

### Auto-steer

`auto_steer` is off by default, and off means Odin behaves exactly as without it. Turn it on (WebUI: Discord, Global
defaults, "Steer follow-ups into a running turn"; or per server and per channel, like live updates; DMs always use the
global setting) to let a person's follow-up reach their running turn instead of waiting for it to finish:

- While Odin works on your request in a channel, a message **you** send in the same channel goes into that turn at
  its next checkpoint, like `/steer`. It reaches him as a channel message that names you, not as an order: he
  answers it, uses it, or carries on. Your one reply covers both.
- Every intake rule still comes first. With "Require @mention" on, a message that doesn't mention Odin is ignored as
  always: it is neither steered in nor queued.
- By default only the person whose turn is running is steered in. Anyone else's message waits and runs as its own
  turn with their own permissions, as before (an admin can still use `/steer` on purpose). Bot and webhook messages,
  a bare `resume`/`continue` command, and anything that would push the turn past 64 follow-ups, 32,000 characters or
  8 images/clips keep today's path too, whole.
- `auto_steer_everyone` (WebUI: "…from everyone in the channel", a server's "Everyone" switch, a channel's
  "Everyone" column; it works only where auto-steer is on) widens this to other people in the channel who may
  `/steer` the task: Odin admins, including those assigned that tier by default. Their messages arrive
  marked "not the requester", text only: a message with an attachment or image, or sent while the task is on its
  last allowed step, keeps its own turn. The task still runs as the person who started it: their permissions,
  hosts and memory. Other non-admins' messages keep their own turns. DMs stay requester-only.
- A follow-up that arrives too late for the running turn (it ended, stopped or was suspended first) runs once as
  its own turn, as it would have without the setting. One the turn took in never runs a second time.
- Each follow-up the turn took in is saved to the conversation history in order, between your request and the
  reply. With turn durability on, it is also recorded under its own Discord message, in the same write as the
  checkpoint that carries it, so a redelivered copy is refused like any other already-processed message.
- The setting is read as each message arrives. Turning it off affects only messages that arrive afterwards.
- `/steer` is unchanged and remains the way to correct a turn on purpose, including someone else's (admins).

## Tools & Hosts

```yaml
tools:
  enabled: true
  ssh_key_path: /home/service-user/.ssh/id_ed25519
  ssh_known_hosts_path: /home/service-user/.ssh/known_hosts
  command_timeout_seconds: 300   # Default per-handler-attempt timeout
  tool_timeouts: {}              # Per-tool handler-attempt overrides
  hosts:
    localhost:
      address: 127.0.0.1
      ssh_user: root
      os: linux
    my-server:
      address: 203.0.113.10
      ssh_user: deploy
      os: linux
  max_tool_iterations_chat: 30   # Model/tool-batch iterations in one Discord message
  max_tool_iterations_loop: 100  # Model/tool-batch iterations per autonomous loop cycle
```

These caps count model/tool-batch iterations, not individual tool calls: one
iteration can dispatch a batch containing multiple tool calls. The loop cap is
per autonomous loop cycle, not the loop's lifetime; `start_loop.max_iterations`
is the separate total-cycle limit.

### SSH Configuration

```yaml
tools:
  ssh_retry:
    max_retries: 2
    base_delay: 0.5
    max_delay: 10.0
  ssh_pool:
    enabled: true
    control_persist: 60          # Seconds to keep connections alive
    socket_dir: /tmp/odin_ssh_sockets
  bulkhead:
    ssh_max_concurrent: 10
    subprocess_max_concurrent: 20
    browser_max_concurrent: 3
```

### Disabling Built-in Tools

```yaml
tools:
  disabled_tools: []              # Built-in tool names hidden from the model
```

Operator-disabled built-ins are removed from the model catalog on every
surface (chat, agents, loops, schedules) and rejected at dispatch with a
typed `tool_disabled` result. Manage them from the WebUI Tools page — the
switches apply live, no restart. Names are case-sensitive; unknown entries
are preserved and ignored so a list survives catalog drift. Disabled names
stay reserved: a skill or MCP tool can never shadow a disabled built-in.
This leaf is read-only on the generic config route; the Tools management
API (`GET /api/tools/builtins`, `POST /api/tools/builtins/{name}/enabled`)
owns it.

## LLM / Codex

```yaml
openai_codex:
  enabled: true
  model: gpt-5.6-sol             # ChatGPT subscription path; GPT-6 models also selectable where entitled
  reasoning_effort: xhigh        # none | low | medium | high | xhigh | max
  agent_reasoning_effort: auto   # spawned agents; "auto" = per-spawn choice, null = inherit
  credentials_path: ./data/codex_auth.json
  request_timeout_seconds: 3600  # whole-request backstop; long reasoning turns stream past 10 min
  stream_stall_timeout_seconds: 180  # fail fast when no stream bytes arrive for this long
  retry:
    max_retries: 3
    base_delay: 1.0
    max_delay: 30.0
  context_compression:
    enabled: true
    max_context_chars: null      # null = auto (model-derived ceiling); a number only lowers it
    keep_recent_iterations: 3
  # Per-model usable-input-budget overrides (tokens, 50192-2000000). Empty =
  # built-in known-safe floors. Consumed by the context-budget resolver.
  context_budget_overrides: {}
  # Working-set policy: percent of the effective budget compaction targets
  # (30-100). Never reduces budgets at or below 272K tokens.
  context_utilization: 60
  auxiliary:                     # cheaper model for background jobs
    enabled: true
    model: gpt-5.6-terra
```

Agent model selection is provider-neutral and lives under `agents`, rather
than under the Codex provider. A bare model name means Codex; use
`compat:<model>` or `ollama:<model>` to select an OpenAI-compatible endpoint
or Ollama model. `agents.model: null` inherits the chat model and `auto`
selects per spawn. `agents.auto_model_allowlist` contains concrete model
references that Auto may select. The WebUI keeps unknown entries and the
`codex-auto-review` alias visible, so a catalogue refresh cannot erase policy
that the running configuration already accepts.

```yaml
agents:
  model: auto
  # Discrete compatible-provider switch, not a Codex reasoning effort.
  thinking_mode: null  # null | adaptive | enabled | disabled
  auto_model_allowlist:
    - gpt-5.6-luna
    - compat:deepseek-v4-flash
    - ollama:qwen3:32b
```

A persisted `max_context_chars: 750000` from the pre-campaign default is
migrated to auto once (a provenance marker under `data/` records it, and one
warning names the marker); saving the compression settings afterwards makes
any explicit value — including 750000 — stick permanently.

The native Codex selectors and default agent catalogue list `gpt-6.3-astra`, `gpt-6.2-astra`,
`gpt-6.2-sol`, `gpt-6-astra`, `gpt-6.1-sol`, `gpt-6.1-terra`, `gpt-6-sol`, `gpt-6-luna`,
`gpt-5.6-sol`, `gpt-5.6-terra`, and `gpt-5.6-luna` in that order. Fresh-install main defaults
to `gpt-6.1-sol`; auxiliary and agent defaults are unchanged. Upgrade-compatibility
defaults retain existing installs' model selections.

Reasoning effort `max` is served by both families. GPT-6 Sol and Luna accept
all six efforts (`none`, `low`, `medium`, `high`, `xhigh`, `max`) and each has
a measured input-budget floor of 921,799 tokens (2026-09-22).
GPT-6 Astra rejects `none`. GPT-6.1 Sol accepts `low`, `medium`, `high`,
`xhigh`, and `max`, rejects `none`, and has a measured input-budget floor of
921,849 tokens (2026-09-29). GPT-6.1 Terra, slightly less capable than GPT-6.1
Sol and cheaper, accepts all six efforts and has a measured input-budget floor
of 921,847 tokens (2026-10-26). GPT-6.2 Astra and GPT-6.2 Sol each accept `low`,
`medium`, `high`, `xhigh`, and `max`, reject `none`, and have a measured
input-budget floor of 921,597 tokens (2026-11-17). GPT-6.3 Astra accepts `low`, `medium`,
`high`, `xhigh`, and `max`, rejects `none`, and has a measured input-budget floor of 921,197
tokens (2026-12-11).

The retired `gpt-5.5` is no longer selectable. On configuration-file load,
explicit main, fixed-agent, and auxiliary selections migrate in memory to
`gpt-6-sol`, with a warning. Existing effort selections are preserved.
Its context-budget overrides are discarded rather than transferred to a
different model; any existing Terra override remains unchanged. YAML and
environment placeholders are not rewritten. Live configuration updates and
explicit per-call requests for the retired model are rejected, not silently
rerouted. Historical usage/provenance records are unchanged. An old image
`outer_model` selection (including a pin) uses the established image successor
`gpt-6-astra` on load instead.

Model entitlement is per ChatGPT account: gpt-6-astra rolled out to Personal/Pro
accounts before Team accounts (2026-09-04); an account that does not serve a
model answers "not supported when using Codex with a ChatGPT account".
At startup, Odin loads a known-incompatible main or fixed-agent model/effort
pair with a warning. Odin rejects the pair when you save settings, override
it for an agent spawn, or try to send a request. The error names the pair and
lists the efforts the model accepts. For unknown models, the server decides
which efforts are supported.

The **auxiliary** model is an optional cheaper Codex model that runs the fixed
background jobs — compaction, reflection, consolidation, and background
follow-up — with automatic fallback to the primary model on error. It shares
the main Codex OAuth credentials; only the model differs. Set it live from
the Web UI (Auxiliary Model dropdown, "Off" to run those jobs on the primary).

Generate credentials: `python3 scripts/codex_login.py`

Codex access tokens are refreshed automatically when needed, with refresh
serialized per account and refreshed credentials persisted. Re-run the login
flow only when refresh or authorization fails and Odin reports that the account
needs reauthorization; do not schedule periodic credential replacement. No
fixed refresh-token lifetime is promised here.

## Agents

```yaml
agents:
  max_nesting_depth: 2             # Sub-agent nesting levels (root = 0)
  max_children_per_agent: 3
  max_iterations: 120              # LLM turns per interactive spawn
  scheduled_max_iterations: 180    # Scheduled workflow spawns
  hard_max_iterations: 300         # Ceiling for per-spawn overrides
  final_warning_iterations: [20, 10, 5, 1]
  iteration_timeout_seconds: 900   # Per-LLM-call backstop (60-86400)
  max_lifetime_seconds: 14400      # Hard per-agent deadline (60-86400)
```

OpenAI-compatible presets ship verified full endpoint URLs for DeepSeek, Z.ai
GLM, Moonshot, Groq, Together, Fireworks, Mistral, xAI, Cerebras, DashScope,
and OpenRouter. URLs are used verbatim: Odin never appends `/v1`. Local examples
are vLLM `http://127.0.0.1:8000/v1`, llama.cpp `:8080/v1`, and LM Studio
`:1234/v1`. Profiles declare reasoning dialect plus reasoning-content feedback;
the safe default is not to echo provider reasoning into history.
A compatible model's usable prompt budget is its total window minus the output
each request asks for (the profile's max output, capped at 32,768 tokens);
`openai_compatible.context_utilization` sets how much of that history may use.

`iteration_timeout_seconds` bounds each agent LLM call. It is a backstop
against a hung call, not a working limit — set it well above a legitimate
high-effort generation (5–10+ minutes at high reasoning effort); the
streaming transport already fails dead connections fast via
`stream_stall_timeout_seconds`.

`max_lifetime_seconds` is a hard deadline enforced during LLM and tool
waits, not just between iterations. Both values are **snapshotted at
spawn** — changing them live affects newly spawned agents only, never the
deadline of an agent already running.

## Sessions

```yaml
sessions:
  max_history: 50                # Messages per conversation
  max_age_hours: 24              # Auto-expire sessions
  persist_directory: ./data/sessions
  token_budget: 128000           # Auto-compact when exceeded
  adaptive_compaction: true
```

## Automatic learning

```yaml
learning:
  enabled: false                 # Default when omitted; opt in explicitly
```

Automatic learning is **off by default**. An existing explicit
`learning.enabled: true` stays enabled until an administrator switches it off;
upgrading does not override that choice. In the WebUI, open **Capabilities →
Learned** and use **Automatic learning**. This persisted setting applies live,
without a restart, including to already-created reflection and prompt services.

When off, Odin neither creates automatic lessons nor adds stored learned entries
to model context. Existing entries are retained. Operation, session, compaction
and loop reflection are all gated; an in-flight reflection cannot publish while
disabled. The loop-reflection setting remains a subordinate switch, not an
override of `learning.enabled`.

The Learned panel and `/api/learned` inspection, editing and deletion remain
available while learning is off. Disabling is not a deletion or migration of the
learned store. Re-enabling makes retained lessons eligible for context again.

This switch controls **only automatic reflections and learned context**.
Deliberate persistent memory (`memory_manage` and `memory.json`), its system-prompt
section, and ordinary conversation compaction are unaffected.

## Browser

```yaml
browser:
  enabled: true
  cdp_url: ""                    # Empty = native Playwright launch
  default_timeout_ms: 30000
  viewport_width: 1920
  viewport_height: 1080
```

Leave `cdp_url` empty to launch a local headless Chromium. Set to `ws://host:port?token=secret` for remote Browserless.

Each browser tool call runs in a new, empty browser context that is closed when the call ends; cookies, storage, form input and page state never carry over between calls.

Run `playwright install chromium` after installation.

## Image Generation

```yaml
image:
  openai:
    enabled: true          # kill switch for the native wire implementation
    outer_model: gpt-6-astra   # Responses model hosting the image tool (pinned)
    image_model: gpt-image-2.5-flare
```

The `generate_image` tool uses the native OpenAI `image_generation` tool on the
Codex ChatGPT OAuth backend, riding the **same account Odin uses for chat** (no
separate auth; subscription-quota-backed, so it draws on that account's usage
limit). It is offered only while `openai_codex.enabled` is on, a ChatGPT account
is logged in and native image generation is enabled; the chat model can come from
any provider. The Tools page says which of these is missing. The tool accepts only
a prompt; output dimensions and aspect ratio are selected by the provider.

`outer_model` is pinned here
rather than following your chat model, so changing the chat model (Sol/Terra/…)
never alters image generation. The native backend and route are recorded in the
audit log, queryable via `search_audit`, not shown in the tool's reply.

## Sound

`generate_audio` makes music without singing, ambience, sound effects and speech with
OpenAI Sound: up to 180 seconds a clip, and an earlier clip can be continued.
`audio_library` searches the ready-made voices, saves new ones and finds earlier clips.

There is nothing to set up. Both use the **ChatGPT login of `openai_codex`** (no separate
key; OpenAI's limits for Sound on that plan apply) and exist only while that login is
connected and `openai_codex.enabled` is on. The chat model itself can come from any
provider. Each of the two can be switched off on the Tools page, like
[every built-in tool](#disabling-built-in-tools).

- **Files:** every clip is saved as a WAV in the folder `sound` of the local workspace
  (`tools.local_working_dir`) and deleted after 30 days. Posted files stay in the chat.
  Everyone who may use the tools can list and continue the clips of this Odin.
- **Size:** a WAV over the chat's limit is posted as an MP3. Discord takes 10 MB (about
  54 seconds), more on a boosted server; a web chat takes 25 MB. The MP3 needs what
  [voice notes](chat-audio.md) need, FFmpeg 6.1 or newer and bubblewrap; without them the
  reply names the saved file.
- **No double orders:** an order OpenAI accepted is never sent again automatically. A
  scheduled run that ordered something is therefore not started again, not by its retries
  when a later step fails, nor by an edit or a restart of Odin while it runs; the schedule
  goes on at its next time. A clip that could not be fetched or posted stays in the list,
  and `audio_library` gets it again.
- **Saved voices** stay in the ChatGPT account that made them. Odin cannot delete them.
- OpenAI offers no public interface for this. Odin uses the one of ChatGPT's own Sound
  plugin, which OpenAI can change at any time.

## Web Management UI

**Set a strong, private `web.api_token` before starting or exposing the service.**
On a fresh package install, the setup page's **Generate admin token** creates one and saves it here.
If it is empty and both `web.api_tokens` and the managed-token store have no
entries, the general API authentication gate is disabled: routes relying on it
are unauthenticated. A blank legacy token alone does not disable authentication
when other token entries exist. Computer observation/evidence routes additionally
require an authenticated admin identity; those checks do not protect the rest of
a tokenless installation. Restrict `web.host` to loopback unless deliberately
exposing it behind TLS and access controls.

Give each `web.api_tokens` key its own `user_id` if you want separate chats, files and schedules.

```yaml
web:
  enabled: true
  port: 3000
  api_token: ${WEB_API_TOKEN}    # Required for production
  session_timeout_minutes: 0     # 0 = persist until logout
```

The management console groups workspace, operations, history, capabilities, and system surfaces. MCP server management lives under Capabilities; credentials remain write-only.

## Permissions

```yaml
permissions:
  default_tier: user             # admin, user, or guest
  tiers:
    "123456789012345678": admin   # Per-user overrides
```

Runtime overrides persist in `data/permissions.json` and take precedence.

| Tier | Access |
|------|--------|
| admin | All enabled built-in tools |
| user | Eleven tools: get_tool_output, search_history, search_knowledge, web_search, fetch_url, list_schedules, list_tasks, list_skills, list_knowledge, manage_list, parse_time (no shell; manage_list can change list state) |
| guest | Conversation only, no tools |

## Webhooks

For scheduled HTTP actions and inbound webhook delivery, see
[Schedules & webhooks](scheduling.md). This includes retry and partial-delivery
behaviour; outbound notifications use a separate path.

```yaml
webhook:
  enabled: false
  secret: ''                     # HMAC-SHA256 verification
  channel_id: ''                 # Default notification channel
```

## Context Files

Place `.md` files in `data/context/` — they are injected into every LLM prompt as infrastructure context.

```yaml
context:
  directory: ./data/context
```

## Logging

```yaml
logging:
  level: INFO                    # DEBUG, INFO, WARNING, ERROR
  directory: ./data/logs           # reserved path kept out of the command workspace; Odin writes no log files here
```

Odin writes application logs to standard output/error: for the service use
`journalctl -u odin -f`, for Docker use `docker logs odin-bot`, and for a source
run use its terminal. `logging.level` sets verbosity. Tool executions and events
go to the audit log (`data/audit.jsonl`), which the WebUI Audit and Logs pages read.

## File Paths (DEB install)

| Purpose | Path |
|---------|------|
| Config | `/etc/odin/config.yml` |
| Secrets | `/etc/odin/.env` |
| Data | `/var/lib/odin/` |
| Logs | systemd journal (`sudo journalctl -u odin`); `/var/log/odin` is created but not written |
| Application | `/opt/odin/` |
| Systemd | `/usr/lib/systemd/system/odin.service` |

## Restarts (self-update and setup wizard)

The WebUI update check reads GitHub's public release information directly; it
needs no GitHub CLI or login. One-click updates work on git-clone installs and on
`.deb` installs, through the root update job described in
[Upgrading](install.md#upgrading). Docker and other installs get the manual
commands instead (the apply endpoint answers 409 with them).

After a successful git-clone update, Odin restarts **in place** by re-executing
itself once graceful shutdown completes; a `.deb` update restarts the service from
the package. The first-boot setup wizard does not schedule
or perform that re-exec: it saves settings and reports when an operator restart
is required. Startup-owned settings may remain unapplied until that restart.
Update recovery therefore does not depend on the service unit's `Restart=`
policy, Docker restart policy, or any supervisor at all.
`Restart=always` (what the packaged unit ships) is still recommended so the
service also recovers from crashes and reboots.

## LLM Recovery (capacity outages)

Model-capacity errors (e.g. `server_is_overloaded`, which arrives inside an
HTTP 200 as an SSE error event) are retried with a deadline-based policy
shared by chat, agents, and autonomous loops, coordinated by a per-model
circuit breaker. A used-up Codex allowance rotates accounts as before.
Temporary throttles do not change the active account or count as outages.
Agents and autonomous loops wait for OpenAI's retry time plus jitter, then
retry the same account. If the wait won't fit, they try another ready
account just for that request. Chat and background requests try other ready
accounts first, then wait if necessary. This also applies to images. Waits
share `generation_deadline_seconds` and respect shorter caller deadlines.

```yaml
llm_recovery:
  generation_deadline_seconds: 300   # retry budget per LLM generation (waiting, not the attempt)
  backoff_cap_seconds: 45            # full-jitter backoff ceiling between attempts
  breaker_generation_threshold: 1    # failed generations before the model breaker opens
  breaker_cooldown_base_seconds: 30  # first cooldown; doubles per failed probe
  breaker_cooldown_cap_seconds: 300  # cooldown ceiling
```

All keys are optional (schema defaults shown); the section does not need to
exist in `config.yml`.

## Turn State (checkpoints and resume)

Discord chat turns are checkpointed to a durable store so a capacity outage
suspends the turn with its work preserved instead of discarding it. A
suspended turn auto-resumes when capacity returns (if nothing else has
happened in the channel), or the original requester can reply `resume`
within the resumable window. Interrupted tool executions are recorded as
outcome-unknown and are never re-run automatically.

```yaml
turn_state:
  enabled: true
  db_path: "./data/turn_state/turns.sqlite3"
  auto_resume: true
  resume_ttl_hours: 24        # resumable window from last real progress
  payload_retention_days: 7   # diagnostic payloads, then compacted to tombstones
  ledger_retention_days: 90   # side-effect ledger (outcome-unknown rows never expire)
```

All keys are optional; disabling `turn_state.enabled` restores the previous
behavior (capacity exhaustion ends the turn with an error).

## MCP Servers

MCP servers are managed from **Manage → Capabilities → MCP Servers** in the
WebUI. That page is the sole editor: Configuration Center deliberately shows
only a read-only MCP summary and links to it. Changes are persisted to
`config.yml`, applied live, and report saved configuration separately from the
current connection state. A server that cannot connect remains saved so its
sanitized error can be inspected and the connection retried.

```yaml
mcp:
  enabled: true
  servers:
    local_tools:
      enabled: true
      transport: stdio
      command: /usr/local/bin/my-mcp-server
      args: ["--flag"]
      cwd: /srv/my-mcp-server
      env:
        API_KEY: "${MCP_API_KEY}"
      tool_allowlist: []       # empty = all validated discovered tools
      timeout_seconds: 120
    remote_tools:
      enabled: true
      transport: http
      url: https://mcp.example.com/mcp
      headers:
        Authorization: "Bearer ${MCP_HTTP_TOKEN}"
      tool_allowlist: [search, lookup]
      timeout_seconds: 120
```

The global switch and each server's `enabled` switch must both be on. A tool is
published only while its current configuration generation is connected and a
complete discovery result has passed schema, provider, and limit validation.
Disabled, stale, disconnected, errored, removed, or blocked servers publish no
tools. Servers that exceed a safety limit are **blocked**, not partially
published; use `tool_allowlist` to narrow discovery when appropriate.

A stdio server gets 60 seconds to start and answer, time for one that `npx` or
`uvx` downloads first. An HTTP server gets 20 seconds to answer. A server that
takes longer is shown with an error and tried again, with growing pauses in
between.

Odin supports MCP tools over stdio and Streamable HTTP in both the deployed
sessionful 2025 generation and the stateless 2026-07-28 generation. The
supported revisions are `2024-11-05` (stdio only), `2025-03-26`, `2025-06-18`,
`2025-11-25`, and `2026-07-28`. The deprecated HTTP+SSE transport is not
supported.

Authentication is static in v1: HTTP headers and stdio environment variables.
Secret values are write-only in the API and WebUI. Reads return key names only;
rotations and removals use explicit operations so a masked or blank display
value can never overwrite a credential accidentally. Prefer `${ENV_VAR}`
placeholders in YAML. Interactive OAuth, MCP resources/prompts, sampling,
elicitation, roots, and tasks are not supported in v1.

The server panel exposes two different recovery actions:

- **Refresh tools** re-runs discovery on the existing connection.
- **Reconnect** retires and rebuilds the transport before discovery.

Server-reported instructions, errors, and stderr are untrusted diagnostic text;
the management API scrubs configured credential values and bounds all exposed
fields before the WebUI renders them.
