<h1 align="center">Odin</h1>

<p align="center">
  <a href="https://github.com/Calmingstorm/Odin/actions/workflows/test.yml"><img src="https://github.com/Calmingstorm/Odin/actions/workflows/test.yml/badge.svg" alt="Tests"></a>
  <a href="https://github.com/Calmingstorm/Odin/actions/workflows/ui.yml"><img src="https://github.com/Calmingstorm/Odin/actions/workflows/ui.yml/badge.svg" alt="WebUI"></a>
  <a href="https://github.com/Calmingstorm/Odin/releases/latest"><img src="https://img.shields.io/github/v/release/Calmingstorm/Odin?label=release&color=c39448" alt="Latest release"></a>
  <a href="https://github.com/Calmingstorm/Odin/releases/latest"><img src="https://img.shields.io/badge/install-.deb-c39448" alt="Debian package"></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python 3.11+">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-blue.svg" alt="License: MIT"></a>
</p>

<p align="center">
  <a href="https://odin-bot.net">Website</a> ·
  <a href="https://odin-bot.net/install">Install guide</a> ·
  <a href="https://odin-bot.net/docs">Operating reference</a> ·
  <a href="https://calmingstorm.github.io/Odin/">Developer hub</a> ·
  <a href="https://github.com/Calmingstorm/Odin-Desktop">Odin Desktop</a> ·
  <a href="https://github.com/Calmingstorm/Odin/releases">Releases</a> ·
  <a href="https://github.com/Calmingstorm/Odin/discussions">Discussions</a>
</p>

Odin is a self-hosted execution agent for Discord. Ask it to do something in a channel and it does the work: shell commands on the hosts you registered, repository changes, service operations, browser sessions, scheduled jobs, or a fan-out of sub-agents — then reports what actually happened, with an audit record of every tool call it made.

It is built for people who run real infrastructure and want an agent that **executes rather than describes**, inside limits they set: per-user host access, permission tiers, a command governor, secret redaction, and an audit log with optional HMAC tamper evidence.

| | |
|---|---|
| **Built-in tools** | shell and SSH, files and patches, background processes, browser automation, web, scheduling, sub-agents, knowledge base, and memory |
| **Model providers** | OpenAI Codex over a ChatGPT subscription, OpenAI-compatible endpoints (including Kimi and compatible hosted or self-hosted services), or Ollama — switch at runtime |
| **Management WebUI** | live execution viewer, agents, loops, processes, schedules, audit, sessions, usage, tools, skills, knowledge, hosts, config, and turn state; routes and tools are defined by the shipped registries |
| **Bounded autonomy** | iteration, lifetime, and nesting limits; durable turn state that survives model-capacity outages without replaying side effects |
| **Tested** | Regression tests exercise the shipped tool catalog, API routes, and tool loop |

## Odin Desktop

Prefer an app to a Discord bot? **[Odin Desktop](https://github.com/Calmingstorm/Odin-Desktop)** is Odin as a desktop app for Linux, Windows 11 and macOS (Apple silicon): the same engine and tools, running on your own computer, with no server or Discord account. It can import your memory, skills, MCP servers and hosts from an existing Odin. [Download Odin Desktop](https://github.com/Calmingstorm/Odin-Desktop/releases/latest).

## What it looks like

*An illustrative exchange — the hostnames are invented, the behaviour is what Odin does.*

> **operator:** the staging API is returning 502s since the deploy — find out why and fix it if it's safe
>
> **Odin:** Probed `https://staging.example.internal/health` → 502 in 40 ms, upstream refused. `systemctl status api-staging` shows the unit flapping since 14:02; the journal ends in `address already in use :8080` — the previous worker was never reaped. Killed the orphan (PID 41822), restarted the unit, health is 200 in 12 ms across five probes. Validation bundle passed 4/4 (service active, port open, HTTP 200, no new errors in 60 s). Audit record `#8813`.

The WebUI shows every tool Odin can reach, how often each has run, and lets you switch any built-in tool off for the model:

<p align="center">
  <img src="docs/images/webui-tools.png" alt="Odin WebUI — Capabilities → Tools" width="900">
</p>

## Quick start

> **Security warning: configure API authentication before starting or exposing Odin.**
> With no API token configured (empty `web.api_token`, no `web.api_tokens`
> entries, and no managed tokens), the general API authentication gate is
> disabled: API routes relying on that gate are unauthenticated. Set a strong,
> private `web.api_token` to secure the installation, and restrict `web.host`
> to loopback unless deliberately exposing it behind TLS and access controls.
> This matters especially when enabling desktop observation and stored evidence.
> Computer routes additionally require an authenticated admin identity; their
> separate checks do not secure the rest of a tokenless installation.

Debian or Ubuntu. APT resolves dependencies and the package installs Python extras
during setup, which can take a few minutes. Optional computer-use support has
distribution-specific requirements; see [the packaging handoff](docs/computer-use/PACKAGING.md).

```bash
curl -LO https://github.com/Calmingstorm/Odin/releases/latest/download/odin_4.46.3_amd64.deb
sudo apt install ./odin_4.46.3_amd64.deb
# then open http://127.0.0.1:3000/ui/ and follow the guided setup
```

A fresh install enables and starts a restricted loopback bootstrap service, and the guided setup creates your admin token and takes the Discord token and the provider device authorization. Open `http://127.0.0.1:3000/ui/` locally. For a remote install, run `ssh -L 3000:127.0.0.1:3000 user@odin-host` on your workstation, then open that same local URL. Do not publish pending setup through a reverse proxy.

On the setup page, select **Generate admin token**, copy the token somewhere safe and save setup, then sign in with it as administrator. You sign in with that token from now on. **System → Config → Web listener exposure** shows the configured host, whether it came from an explicit `web.host` key or the schema default, and the addresses the current process actually owns. Authorize beyond-loopback access there and re-enter a current admin API token. This records permission for the next start, not a live rebind. After arranging TLS and network access controls, restart manually with `sudo systemctl restart odin`. The same card can revoke authorization and narrow the next start to loopback. A Discord token alone never authenticates or widens the Web listener.

Prefer the shell to the guided setup? The same steps by hand:

```bash
sudoedit /etc/odin/.env          # DISCORD_TOKEN=...
sudo -u odin /opt/odin/.venv/bin/python /opt/odin/scripts/codex_login.py \
  --credentials-path /var/lib/odin/codex_auth.json --device
sudoedit /etc/odin/config.yml    # set web.api_token; bind web.host to 127.0.0.1 unless it sits behind TLS;
                                 # review permissions.default_tier (template: admin) and tools.hosts
sudo systemctl restart odin      # WebUI on the configured web.port (default 3000)
```

The package also grants the `odin` service account passwordless sudo; restrict `/etc/sudoers.d/99-odin-passwordless` before the service is reachable from anywhere you do not control. Then invite the bot, register the hosts it may reach in **System → Hosts**, and ask it for something harmless first. The full walkthrough, including a source checkout for development, is under [Installation](#installation).

## Capabilities

### Systems and software operations

- Run commands and scripts on local or remote managed hosts over SSH.
- Read and write files, manage long-running processes, and transfer generated artifacts.
- Work with Git repositories, Docker, Kubernetes, and Terraform.
- Probe HTTP endpoints and run post-change checks against services, ports, processes, logs, commands, and URLs.
- Use Playwright for rendered page inspection, screenshots, table extraction, form entry, clicks, and JavaScript evaluation.

### Automation

- Run recurring cron schedules, one-time jobs, and webhook-triggered workflows.
- Delegate sequential background workflows with conditional steps.
- Run autonomous monitoring loops with explicit iteration and stop limits.
- Spawn isolated sub-agents for parallel or nested work and collect their results into the parent task.
- Preserve turn state across model-capacity interruptions without automatically repeating interrupted side effects.

### State and retrieval

- Persist channel sessions and compact long conversations against configurable context budgets.
- Store operator-approved personal or global memory notes.
- Search conversation history and the tool audit log.
- Ingest and search a knowledge base using full-text and vector retrieval.
- Record per-turn trajectories, tool use, timing, and model usage.

### Extensibility

- Create, edit, enable, disable, import, export, and invoke Python skills at runtime.
- Configure skills with JSON schemas, dependencies, and operator-managed settings.
- Integrate external systems through webhooks, email, MCP servers, and custom skill code.

### Management interface

The web interface provides grouped views for:

- chat and current system posture;
- active execution, agents, loops, processes, and schedules;
- audit records, sessions, traces, and model usage;
- tools, skills, knowledge, memory, and learned context (automatic learning is
  opt-in; administrators can switch it live under Capabilities → Learned without
  affecting deliberate memory);
- health, resources, logs, configuration, permissions, host access, and updates.

The API exposes REST routes plus health, webhook, WebSocket, and static-interface routes. The authoritative route characterization test and generated API reference track the shipped inventory. The static built-in tool catalog is distinct from dynamically configured tools, including computer-use tools. Packaged computer-use operator handoffs are listed in `packaging/nfpm.yml`.

## Execution model

```mermaid
flowchart TD
    A["Discord · Web API · CLI"] --> B["Request admission & identity<br/>channel / user / mention / bot / permission policy"]
    B --> C["Context assembly<br/>session history · context files · memory · tools for this requester"]
    C --> D["LLM provider<br/>Codex · OpenAI-compatible endpoints · Ollama"]
    D --> E{"Tool loop"}
    E -->|built-in tools| F["Managed hosts & services<br/>shell · SSH · files · processes · browser · web"]
    E -->|native handlers| G["Discord, agents, schedules, loops"]
    E -->|skills & MCP| H["Runtime skills · configured MCP servers"]
    F --> E
    G --> E
    H --> E
    E --> I["Validation · audit · trajectory · result delivery"]
```

For a normal Discord request:

1. The intake pipeline applies channel, user, mention, bot, and permission policy.
2. Odin assembles session history, configured context, and the tools available to that requester.
3. The active provider returns text, tool calls, or both.
4. The tool loop validates and dispatches calls until the request completes or an iteration, time, or cancellation limit is reached.
5. Tool results are recorded and returned to the model for the next step.
6. After a recognized mutation, the tool loop asks the model to run `validate_action` before the final response, retrying the request a bounded number of times; it does not hold finalization indefinitely.
7. The final response and turn trajectory are persisted and delivered to Discord or the API caller.

Odin supports Codex, OpenAI-compatible providers, and Ollama:

| Provider | Authentication | Notes |
|---|---|---|
| OpenAI Codex | OAuth device or browser flow | Primary provider path; supports account rotation and separate spawned-agent model settings |
| OpenAI-compatible endpoints | Provider-specific credentials | Presets include hosted providers such as DeepSeek and OpenRouter; compatible local endpoints include vLLM, llama.cpp, and LM Studio. See [compatible-provider configuration](docs/configuration.md#agents). Kimi is also available through this compatible lane. |
| Ollama | Local or remote endpoint; optional bearer token | Self-hosted provider path |

The provider can be changed through configuration or the web interface. The Codex Advanced panel uses an explicit save action. Codex connection-pool and context-compression changes are saved immediately but require an Odin restart. Provider support does not imply that every model has equivalent tool-calling behavior or context limits.

## Built-in tools

The current release's static built-in tool registry is assembled from ordered definition modules under `src/tools/defs/`; characterization tests pin the catalog order and prevent duplicate names. Runtime visibility can additionally include configured dynamic tools.

| Area | Tools |
|---|---|
| Shell and files | `run_command`, `run_script`, `run_command_multi`, `read_file`, `apply_patch`, `generate_file`, `post_file`, `manage_process` |
| Infrastructure | `http_probe`, `validate_action` |
| Scheduling and workflows | `schedule_task`, schedule management, delegated tasks, autonomous loops |
| Agents | spawn, message, inspect, wait for, collect, and terminate agents |
| Browser and web | web search and fetch, screenshots, rendered page and table reads, clicks, form entry, JavaScript evaluation |
| Knowledge and state | history and audit search, knowledge ingestion and retrieval, memory, lists |
| Skills | create, edit, invoke, import, export, inspect, enable, disable, and delete skills |
| Communication and media | Discord operations, email, PDF and image analysis, image generation, [music, sound effects and speech](docs/configuration.md#sound), [voice notes and audio analysis](docs/chat-audio.md) |

The complete catalog is defined in [`src/tools/registry.py`](src/tools/registry.py) and [`src/tools/defs/`](src/tools/defs/), and rendered with every parameter in the [tool reference](https://calmingstorm.github.io/Odin/reference/tools) on the developer hub, alongside the [REST API reference](https://calmingstorm.github.io/Odin/reference/api) and an [architecture guide](https://calmingstorm.github.io/Odin/architecture).

## Safety and access control

Odin can change real systems. It should be deployed as an administrative service and configured accordingly.

The implementation includes the following controls:

- **Permission tiers:** `admin`, `user`, and `guest`. The `user` tier excludes arbitrary shell execution and administrative tools, but its allowlist includes limited stateful operations such as list management. The tracked deployment template sets the effective default tier to `admin`; operators should change it if that is not appropriate for their server.
- **Host access policy:** per-user host allowlists and default-host selection, with request-scoped restrictions for API callers.
- **CommandGovernor:** classifies shell commands before execution. Depending on configuration and caller tier, it can reject critical or exfiltration patterns, annotate high-risk commands, or allow an administrator override. The tracked template enables administrator override.
- **Workspace isolation:** local commands run from a dedicated private workspace outside the application and data directories. Local command execution fails closed if that workspace is missing, incorrectly owned, or not mode `0700`.
- **Secret handling:** model input, tool output, attachments, and stored records pass through secret-detection and redaction paths.
- **Network request guards:** browser automation and general web-fetch paths validate destinations and redirect hops to reduce SSRF and DNS-rebinding risk. Individual integration tools may apply narrower policies appropriate to their purpose.
- **Audit logging:** tool calls are written to append-only JSONL records. Optional HMAC chaining provides tamper evidence, and rotation limits unbounded growth.
- **Post-change validation:** recognized mutations are flagged for follow-up validation; the tool loop requests it with bounded retries before finalizing.
- **Web authentication:** bearer-token and session authentication are available for the management API and interface.

These are application controls, not a security boundary equivalent to a virtual machine. Skills execute in the Odin process as trusted plugins. The Debian installer also grants the `odin` service account passwordless sudo by default because host administration is a primary use case; production operators should restrict `/etc/sudoers.d/99-odin-passwordless` to the commands their deployment needs.

The tracked configuration binds the web server to `0.0.0.0` and leaves API authentication disabled when no API token is configured. Before exposing it beyond a controlled network, configure an API token or token identity, transport security, and appropriate network controls.

See [`docs/security.md`](docs/security.md) for the detailed security model.

## Selected operational record

The following examples are drawn from completed operator sessions and repository records. They describe work performed through Odin rather than synthetic capability claims.

- **Repository integration and concurrency safety:** [Calmingstorm/wanderer#2](https://github.com/Calmingstorm/wanderer/pull/2), merged on 2026-08-01, rebased a maintained fork onto upstream and added guarded signature imports, reconciliation previews, transactional updates, and serialization around concurrent graph mutations.
- **Security review and remediation:** during review of a payout-transfer change, Odin identified an unauthenticated execution route, moved execution behind the administrative API and authenticated actor context, updated the API smoke test, reran the project checks, and merged the corrected change.
- **Minecraft release operations:** Odin has prepared and published versioned modpack artifacts, updated AMP-managed servers while preserving worlds and local files, and validated application state, listening ports, mod loading, KubeJS checks, and server tick rate after restart.
- **Infrastructure recovery:** Odin traced loss of apparent audit history to rotation and restart behavior, hardened a backup guard to treat active and rotated audit segments as one store, added JSON and high-water validation, and completed a subsequent Restic backup with the protected data included.
- **Runtime extension:** deployment-specific skills extend Odin for the services an operator actually runs — game-server panels, DNS and cloud providers, release publishing, hardware status — and enforce their own confirmation and validation requirements on top of the built-in tool controls.

Operational results depend on credentials, host access, third-party availability, project state, and the quality of the selected model. Odin records tool outcomes so an operator can distinguish completed work from attempted or interrupted work.

## Installation

### Debian or Ubuntu package

Releases include an amd64 `.deb` package. Download the current package from the [releases page](https://github.com/Calmingstorm/Odin/releases), then install it with APT:

```bash
sudo apt install ./odin_*_amd64.deb
```

The package installs:

| Purpose | Path |
|---|---|
| Application | `/opt/odin` |
| Configuration | `/etc/odin/config.yml` |
| Environment file | `/etc/odin/.env` |
| Persistent data | `/var/lib/odin` |
| Local command workspace | `/var/lib/odin-workspace` |
| Logs | systemd journal (`sudo journalctl -u odin`); `/var/log/odin` is created but not written |
| Systemd unit | `/usr/lib/systemd/system/odin.service` |
| Private computer evidence (service-owned, 0700) | `/var/lib/odin/computer` |
| Precompiled root-owned Wayland guardian | `/usr/libexec/odin-computer-wayland-input` |
| One-click update job (root; see [Upgrading](docs/install.md#upgrading)) | `/usr/libexec/odin-update`, `odin-update.path`, `odin-update.service` |
| Inert GNOME scope extension (not enabled) | `/usr/share/gnome-shell/extensions/odin-scope@calmingstorm.net/` |
| Computer-use installation handoff | `/usr/share/doc/odin/computer-use/PACKAGING.md` |
| Computer-use setup and recovery | `/usr/share/doc/odin/computer-use/OPERATOR.md`, `RECOVERY.md` |

The package installs the application files and systemd unit. Its post-install script creates the `odin` service account, virtual environment, SSH key, data directories, configuration links, and local command workspace. Since v4.0.0, a fresh installation is enabled and started in loopback-only bootstrap mode; v3.98.0 and earlier packages were enabled but required manual configuration and start. See the [Quick start](#quick-start) for local access and SSH forwarding. Upgrades preserve configuration and data and restart the service only if it was already running. Update from the WebUI's **System → Update** page, or install the next release's package with APT ([Upgrading](docs/install.md#upgrading)).

Fresh installs and upgrades install the `pdf` and `computer` Python extras and
provision private computer state with symlink rejection. Computer enablement is
preserved on upgrade; installing the package does not authorize a computer task.
Base dependencies are Python/venv, SSH, systemd and sudo. Computer OS tools,
libraries and applications are APT **Recommends**; headless operators can install
with `sudo apt install --no-install-recommends ./odin_VERSION_amd64.deb`.
Direct `dpkg -i` does not resolve dependencies, so APT is recommended.
Compositor/portal packages are **Suggests**, never an implicit new desktop.

Desktop target configuration, grants, Wayland UID/session bus, GNOME extension
activation and portal consent remain explicit operator choices. Historical Wayland
qualification used specific Debian 13 GNOME fixtures, not every desktop or app.
Stock Ubuntu 24.04's older libei does not meet the
guardian's `libei >= 1.3.901` requirement; this is a dependency limitation, not a
compositor diagnosis. Missing Xed on a distribution does not block isolated
Drawing: common dependencies are checked at Enable, the selected app at start.
See [PACKAGING.md](docs/computer-use/PACKAGING.md) for source versus package setup
and exact evidence limits. R9 exercised local package install/upgrade in disposable
containers, not a release pipeline or zero-click desktop setup.

For supervised use on your own screen, start with the
[operator guide](docs/computer-use/OPERATOR.md) and
[recovery guide](docs/computer-use/RECOVERY.md). The R11 general attached-app/action
and compositor expansion is an implementation contract pending its own validation,
not a new qualification claim. The operator handoffs listed in `packaging/nfpm.yml` ship in the package;
engineering history stays in the repository. Remote worker transport is assessment
only and is not implemented.

### First-time setup

**Before starting the service:** follow the [Quick start security warning](#quick-start).
Set `web.api_token` and review the listening address before exposing the WebUI/API,
including installations intended for desktop observation and evidence access.

1. Create a Discord application and bot in the [Discord developer portal](https://discord.com/developers/applications). Enable **Message Content Intent**.
2. Set the Discord token:

```bash
sudoedit /etc/odin/.env
# DISCORD_TOKEN=...
```

3. Authenticate Codex, or configure Kimi or Ollama later through the web interface:

```bash
sudo -u odin /opt/odin/.venv/bin/python \
  /opt/odin/scripts/codex_login.py \
  --credentials-path /var/lib/odin/codex_auth.json \
  --device
```

4. Review hosts, permissions, the command workspace, and the web API token:

```bash
sudoedit /etc/odin/config.yml
```

5. Start the service and inspect startup:

```bash
sudo systemctl restart odin
sudo systemctl status odin
sudo journalctl -u odin -f
```

The web interface listens on the configured `web.port`, which defaults to `3000`.

### From source

Python 3.11 or newer is required. CI currently runs on Python 3.12.

```bash
git clone https://github.com/Calmingstorm/Odin.git
cd Odin

python3 -m venv .venv
. .venv/bin/activate
pip install -e ".[dev]"

# Optional browser support
pip install -e ".[browser]"
python -m playwright install chromium

cp .env.example .env
# Set DISCORD_TOKEN in .env and review config.yml.

# Local shell tools require a private workspace outside the checkout.
mkdir -p ~/.local/share/odin-workspace
chmod 0700 ~/.local/share/odin-workspace
# Set tools.local_working_dir to this absolute path in config.yml.

python -m src
```

For a source installation using Codex, run `python scripts/codex_login.py --device` to create `data/codex_auth.json`.

## Configuration

Odin loads `config.yml` at startup and supports `${VAR}` and `${VAR:-default}` environment substitution.

Managed execution hosts remain durable under `tools.hosts` in `config.yml`, but
administrators can add, enroll, test, edit, disable, drain, and remove them live
from **System → Hosts**. New SSH targets use pinned public host-key material and
must pass a non-interactive connection test before activation. Existing
`address`/`ssh_user`/`os` entries keep legacy `known_hosts` trust without a boot
migration or config rewrite. Host Access remains a separate authorization
policy, and `tools.default_host` is the explicit fallback for omitted-host
system work; mapping order is never treated as policy.

Targets can be Linux, macOS or Windows. Linux and macOS use platform-specific validation
probes, and a Windows PC runs commands in PowerShell. See
[managed-host compatibility](docs/managed-host-platforms.md) for what a Windows PC needs,
patch-runner requirements, launchd targets, log evidence, and SSH trust filenames.

The Codex model selectors include `gpt-6.3-astra`, `gpt-6.2-astra`, `gpt-6.2-sol`, `gpt-6-astra`,
`gpt-6.1-sol`, `gpt-6.1-terra`, `gpt-6-sol`, and `gpt-6-luna`
for entitled accounts, followed by the 5.6 family. GPT-6.3 Astra accepts `low` through `max`,
rejects `none`, and has a measured floor of 921,197 tokens. GPT-6.2 Astra and GPT-6.2 Sol
accept `low` through `max`, reject `none`, and each has a measured floor of
921,597 tokens. GPT-6 Sol and Luna accept
all six reasoning efforts (`none` through `max`) and have measured input-budget
floors of 921,799 tokens. GPT-6.1 Sol accepts `low` through `max`, rejects
`none`, and has a measured floor of 921,849 tokens; GPT-6 Astra also rejects `none`.
GPT-6.1 Terra is slightly less capable than GPT-6.1 Sol and cheaper; it accepts
all six efforts and has a measured floor of 921,847 tokens.
Odin validates incompatible model/effort pairs where model settings enter the
system.

Remote `manage_process` jobs are supervised on the target with a one-hour
deadline. Odin shutdown/restart attempts to terminate every tracked remote job;
jobs are not re-adopted after restart, and transport loss is reported as an
unknown outcome rather than a claimed stop.

Important sections include:

| Section | Purpose |
|---|---|
| `discord` | token source, user and channel admission, mention and bot policy |
| `openai_codex`, `openai_compatible`, `ollama`, `llm_provider` | provider credentials, model selection, retry and context settings |
| `tools` | managed hosts, SSH paths, command timeouts, workspace, tool limits |
| `permissions` | default tier and per-user overrides |
| `agents` | nesting, concurrency, iteration, and lifetime limits |
| `sessions`, `context`, `turn_state` | conversation persistence, compaction, context files, suspended-turn recovery |
| `browser`, `image` | browser automation and native image generation |
| `web`, `webhook` | management API, interface, and inbound events |
| `audit`, `observability`, `usage`, `logging` | audit integrity, health, metrics, usage, and logs |

Markdown files placed under the configured context directory (by default `data/context/`) are included as infrastructure context. Runtime permission overrides and other state are stored under `data/`.

See [`docs/configuration.md`](docs/configuration.md) for the configuration reference.

## Skills

A skill is a Python module that exports a `SKILL_DEFINITION` dictionary and an asynchronous `execute` function. Definitions include a JSON input schema and can optionally declare dependencies and a configuration schema.

Skills can be hot-reloaded and receive a bounded context API for host execution, selected tool calls, HTTP, memory, knowledge, scheduling, and Discord delivery. Default execution limits cover runtime, output size, tool calls, HTTP requests, messages, files, and dependency count.

Skills are trusted code. Local create/edit executes the module before validating its runtime definition for catalog publication. Separate AST validation does not execute code; URL installation additionally applies static validation and prohibited-construct checks before loading. These checks do not provide process isolation or restrict the supplied context's capabilities.

See [`docs/skills.md`](docs/skills.md) for the skill contract and context API.

## Development and testing

Python checks (see [Development verification](docs/testing.md) for worker limits,
resource isolation, and the local/CI testing policy):

```bash
pip install -e ".[dev]"
make test
make test-cov
ruff check src tests
```

Web interface checks:

```bash
npm ci
npm run check
```

`npm run check` validates templates and bindings, runs targeted interface invariants, and builds the Vite output. The generated `ui/dist/` tree is committed; CI fails if it differs from source.

The GitHub Actions test workflow runs:

- the Python suite;
- real Chromium request-guard tests;
- no-new-finding lint and type gates;
- configuration-application classification checks;
- a per-file no-regression coverage gate.

The interface workflow runs the complete JavaScript check and build pipeline. Characterization tests pin behavior at decomposition boundaries such as the tool catalog, API routes, chat tool loop, and autonomous loop.

## Repository structure

```text
src/
  __main__.py             process startup and shutdown
  config/                 schema, loading, and live-apply metadata
  discord/                Discord intake, tool loop, delivery, and session wiring
  tools/                  registry, execution, handlers, safeguards, and skills
  llm/                    Codex, Kimi, Ollama, routing, recovery, and redaction
  agents/                 spawned-agent lifecycle
  scheduler/              cron, one-time, webhook, and workflow scheduling
  sessions/               channel history, persistence, and compaction
  knowledge/              full-text and vector knowledge store
  permissions/            permission tiers and host access
  audit/                   append-only and optionally HMAC-chained audit records
  trajectories/           per-turn execution records
  web/                     management API, chat API, and WebSocket support
  health/                  health, readiness, metrics, web server, and static UI
ui/
  js/pages/               Vue page modules
  js/                     API client and shared interface behavior
  css/                    interface styles
  dist/                   committed production build
packaging/                Debian package metadata and systemd scripts
tests/                    unit, integration, security, and characterization tests
docs/                     configuration, security, skills, and engineering plans
```

## License

For terminal automation, `odin` is the API client on every installation;
`odin-client` is an explicit alias. Use `odin-server` to start the service.
Old server-style client invocations are refused without sending a prompt.
See [CLI commands and migration](docs/cli.md).

[MIT](LICENSE)
