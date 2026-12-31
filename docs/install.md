# Install

The WebUI-first bootstrap flow below applies to packages since v4.0.0.
v3.98.0 and earlier packages used the manual configuration and start procedure.

Odin ships as an amd64 Debian package and as a source checkout. The package path is for a long-running service; the source path is for development.

::: warning Bootstrap is local only
A fresh package install starts a pending bootstrap service bound effectively to loopback, even if the configured host is broader. Complete setup at `http://127.0.0.1:3000`, or through an SSH tunnel to that address. Do not expose the bootstrap UI through a reverse proxy or public listener. Entering a Discord token does not authenticate the WebUI or widen its listener.

Generate the admin token during setup, or configure a strong private `web.api_token`, before deliberately exposing Odin beyond loopback. Computer routes have separate admin checks; those checks do not secure the rest of a tokenless installation. The package also grants the `odin` account passwordless sudo. Review the [security model](/security).
:::

## Debian or Ubuntu package

```bash
curl -LO https://github.com/Calmingstorm/Odin/releases/latest/download/odin_4.46.1_amd64.deb
sudo apt install ./odin_4.46.1_amd64.deb
```

The package installs a dedicated `odin` system user, a Python virtual environment with dependencies, configuration files, and a systemd service. A fresh install starts a restricted loopback bootstrap service so setup happens in the WebUI. Upgrades preserve configuration and restart Odin only when it was already running.

| Purpose | Path |
|---|---|
| Application | `/opt/odin` |
| Configuration | `/etc/odin/config.yml` |
| Environment file | `/etc/odin/.env` |
| Persistent data | `/var/lib/odin` |
| Local command workspace | `/var/lib/odin-workspace` |
| Logs | systemd journal (`sudo journalctl -u odin`); `/var/log/odin` is created but not written |
| Systemd unit | `/usr/lib/systemd/system/odin.service` |

### Custom systemd services

The package and Incus units use `OOMPolicy=continue`. If you wrote your own unit,
check `systemctl show odin.service -p OOMPolicy`. With `stop` or `kill`, systemd
can take down all chats when Linux kills just one command for lack of memory.
Use `sudo systemctl edit odin.service` to add this override, then restart the
service when idle (substitute your unit name throughout):

```ini
[Service]
OOMPolicy=continue
```

On Linux, Odin also makes local workloads more likely OOM victims than the
engine and its command supervisors. This is a preference, not a memory limit
or protection against a whole cgroup being killed.

## First-time setup

1. Open `http://127.0.0.1:3000/ui/`. For a remote host, run `ssh -L 3000:127.0.0.1:3000 user@odin-host` on your workstation and open that local URL, rather than publishing pending setup through a proxy.
2. Select **Generate admin token**, copy the token somewhere safe such as a password manager, and save setup. You sign in with it from now on: paste it into the **API Token** field of the sign-in screen. It gives full administrator access and is stored as `web.api_token` in `/etc/odin/config.yml`, where an administrator on the host can recover it. You can type your own token instead, or finish without one, which leaves the WebUI and API open to anyone on this machine.
3. Create a Discord application and bot in the [developer portal](https://discord.com/developers/applications), enable **Message Content Intent**, and enter its token in the WebUI. The token is persisted without being displayed. A valid token attaches the gateway immediately, without a service restart.
4. Complete provider authorization in the WebUI. Codex uses the existing device flow, on the setup page before you save, or after you sign in under **System → LLM Config**.
5. Review hosts, permissions and command workspace under **System**. To permit remote WebUI access, configure strong Web authentication and sign in as administrator. In **System → Config → Web listener exposure**, review the configured host and whether it is explicitly saved or supplied by the schema default, then authorize exposure and re-enter a current admin API token. Only an authenticated administrator with usable Web credentials can record or revoke this durable decision, including on a previously restricted legacy install. Setup completion or adding a Discord token never implies exposure consent.
6. Listener consent does not rebind or restart the running service. Arrange TLS and network access controls, then restart manually (`sudo systemctl restart odin`) to apply the saved `web.host`. Startup rechecks credentials; removing the last usable credential prevents widening even if earlier consent exists. A loopback `web.host` still stays loopback after consent.

For API operators, `POST /api/setup/listener` with a current raw admin API token in the `Authorization: Bearer` header and JSON `{"expose_beyond_loopback": true}` records widening after setup is complete; send `false` to record loopback restriction for the next start. Browser session IDs and query-string credentials cannot authorize either sensitive action. In **Web listener exposure**, re-enter the admin API token before saving the choice; it is used for this one request, cleared after submission, and never saved or substituted for your browser session. The server revalidates the supplied credential under the configuration transaction lock, so credential rotation, removal or demotion while the request waits cannot grant consent through an old identity. Its `restart_required: ["web.listener"]` response describes an operator action, not a scheduled restart. On completed installations, `/api/setup/status` reports durable listener intent separately from the current process's actual sockets; `/api/status` remains blocked until setup completes.

Setup changes to timezone, hosts and browser settings report an operator restart when changed.

Bootstrap is not a permanent Discord-less mode: schedules and normal Discord-backed work remain unavailable until Odin is connected. An invalid token or unfinished provider authorization stays visible as an actionable setup state. Watch startup with `sudo journalctl -u odin -f` when diagnosing a failed attachment.

The WebUI listens on `web.port`, which defaults to `3000`. Once connected, register the hosts Odin may reach under **System → Hosts**, then ask it for something harmless in a channel it can see.

Read the [security model](/security) for the remaining deployment controls.

## From source

Python 3.11 or newer is required; CI runs on 3.12.

```bash
git clone https://github.com/Calmingstorm/Odin.git
cd Odin
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
# optional browser tools
pip install -e ".[browser]" && python -m playwright install chromium
cp .env.example .env
# set DISCORD_TOKEN in .env; set web.api_token and web.host in config.yml before starting
mkdir -p ~/.local/share/odin-workspace && chmod 0700 ~/.local/share/odin-workspace
# set tools.local_working_dir to that absolute path in config.yml
python -m src
```

Local shell tools refuse to run without a private workspace directory outside the checkout, owned by the running user and mode `0700`.

## Optional audio input

The [recording reader](chat-audio.md) needs Linux, FFmpeg/ffprobe 6.1 or
newer with the `fd:` protocol, `prlimit` (util-linux), and bubblewrap 0.8 or
newer in `/usr/bin`. These are package recommendations. For a source install
on a supported Debian or Ubuntu release, install `ffmpeg bubblewrap util-linux`.
The service user must be able to create isolated user and network namespaces.
Runtimes that block nested namespaces, including some containers, may refuse
audio even when the binaries are installed. There is no unsandboxed fallback.
Odin checks the worker locally with a built-in WAV, caches the result and
rechecks periodically. If it fails, the tool is hidden and the log reports
the missing requirement. The check sends nothing to the provider. Do not
grant a container privileged access just to enable audio.

## Upgrading

The WebUI's **System → Update** page checks GitHub for the newest release and, on package and git installs, installs it with one click. The check needs no GitHub login: Odin reads GitHub's public release information, which GitHub allows 60 times an hour per network, so answers are kept for five minutes unless you press **Check for updates**. After you start an update, the page shows each step, keeps waiting while Odin restarts, and reloads into the new version, or shows why it failed with the manual commands.

**Package (.deb) installs** hand the update to a small root job that the package installs: `odin-update.path` starts `odin-update.service`, which runs `/usr/libexec/odin-update`. It runs outside Odin's own service, so the package's restart of Odin cannot cut it short. The job:

1. takes only a release version from Odin, and only a newer one than the installed package;
2. downloads `odin_<version>_amd64.deb` from this repository's GitHub releases for both the requested and currently installed versions, and checks each against GitHub's published SHA-256 and the package's own name, version and architecture. If the rollback package cannot be downloaded and verified, nothing is installed; try again later or update by hand;
3. installs the requested version with `apt-get`, waiting up to 10 minutes if another apt run (for example, automatic updates) holds the lock;
4. confirms that Odin stays up for 30 seconds. If the install fails or the new version does not stay up, it checks the installed package and reinstalls the previous Odin package under the same dpkg frontend lock, then starts Odin again if it was running before. If it cannot acquire the lock or the package no longer matches the update, it does not attempt the rollback. Rollback reinstalls only Odin, not any dependencies that apt changed.

Configuration and data are preserved, as with any upgrade. The job's log is in `journalctl -u odin-update`. Packages older than Odin 4.40.0 do not have the job, so install that version once by hand. To turn one-click updates off, run `sudo systemctl disable --now odin-update.path`; the Update page then shows the manual commands, and later upgrades keep that choice.

To upgrade a package install by hand, download the release's package and install it with APT:

```bash
curl -LO https://github.com/Calmingstorm/Odin/releases/download/vX.Y.Z/odin_X.Y.Z_amd64.deb
sudo apt install ./odin_X.Y.Z_amd64.deb
```

**Git checkouts** update in place: the button fetches the release tag, fast-forwards `master`, reinstalls dependencies and restarts Odin. Only a release newer than the checkout's own version is installed, one update at a time. `config.yml` and `.env` are moved aside while git rewrites the templates and moved back afterwards, so they keep their contents, permissions, symlinks and skip-worktree flag; a manifest in `data/` records the move, and if Odin is stopped in the middle, the next start moves them back. A failed update returns `HEAD`, the branch you were on and `master` to where they were. The update is refused when the worktree has other local changes.

**Docker** builds its image from your checkout, so update on the host: run `git pull --ff-only`, then `docker compose up -d --build`, in the folder that holds `docker-compose.yml`. The Update page shows these commands instead of a button.

**Listener behavior changes in this branch:** an existing installation with no
usable Web/API credential is restricted to loopback, even if its saved
`web.host` is broader. Localhost-only operation without an API token remains
supported. A Discord token is not Web authentication. Existing authenticated
installations retain their configured listener when migrating their legacy
state; adding credentials to a restricted installation does not itself grant
listener-widening consent. Use the authenticated consent procedure above and
an operator-controlled restart to widen it.

Source checkouts created with umask `0002` (directories `0775`) do not need
permission changes or an administrator trust-policy file to start. Group-write
permissions produce a diagnostic, not a startup refusal. Odin's newly created
initialization directory and published setup files remain private. Existing
symlinked data directories are supported; initialization state and lock files
themselves must not be symlinks. The implicit `.env` remains the file in the
working directory captured at startup, including when the YAML configuration
is elsewhere. An explicit environment-file argument or override takes precedence.

If a verified legacy installation has no initialization record but cannot
persist its migration, HTTP and its existing authenticated API remain usable.
Only operations requiring new durable setup or listener decisions are blocked
until storage is repaired. An unreadable, corrupt, mismatched or previously
observed record that disappears is still a recovery condition, not permission
to bypass setup. Corrupt dynamic credential storage never enables anonymous
access or disables otherwise-valid static credentials.
