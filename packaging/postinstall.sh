#!/bin/bash
# Odin .deb post-installation script.
#
# Debian policy forbids interactive prompts in maintainer scripts (they run
# non-interactively under apt/dpkg, cloud-init, Ansible, CI, etc.). This
# script is therefore fully non-interactive: it provisions the service and
# prints next-steps. First-time configuration (Discord token, Codex login)
# is done by the operator afterwards — see the printed instructions and the
# README "First-time setup" section.
set -e

case "${1:-configure}" in
    configure|abort-upgrade|abort-remove|abort-deconfigure) ;;
    *) echo "Odin: no post-install action for $1."; exit 0 ;;
esac

SERVICE_USER="odin"
SERVICE_GROUP="odin"
APP_DIR="/opt/odin"
CONFIG_DIR="/etc/odin"
DATA_DIR="/var/lib/odin"
STATE_FILE="$DATA_DIR/.package-service-state"
# Working directory for local user commands (tools.local_working_dir).
# A SIBLING of DATA_DIR, never inside it: local commands run here so a bare
# relative path cannot resolve against the install or the live data.
WORKSPACE_DIR="/var/lib/odin-workspace"
LOG_DIR="/var/log/odin"
# One-click update job state (root-owned; never inside DATA_DIR).
UPDATE_STATE_DIR="/var/lib/odin-update"
UPDATE_MARKER="$UPDATE_STATE_DIR/.path-unit-enabled"
WEB_PORT="3000"  # matches config.yml default web.port

echo "Odin postinstall: setting up..."

# Create system user/group if they don't exist
if ! getent group "$SERVICE_GROUP" > /dev/null 2>&1; then
    groupadd --system "$SERVICE_GROUP"
fi
if ! id "$SERVICE_USER" > /dev/null 2>&1; then
    useradd --system --gid "$SERVICE_GROUP" \
        --home-dir "$APP_DIR" --no-create-home \
        --shell /bin/bash \
        "$SERVICE_USER"
fi

# Create FHS directories
# Computer evidence and the update request folder must never follow a symlink,
# including on upgrades. Check before mkdir/chown/chmod can touch an unexpected
# target. Existing receipts are kept.
for directory in /var /var/lib "$DATA_DIR" "$DATA_DIR/computer" "$DATA_DIR/initialization" \
        "$DATA_DIR/update"; do
    if [ -L "$directory" ] || { [ -e "$directory" ] && [ ! -d "$directory" ]; }; then
        echo "Odin: unsafe state directory: $directory" >&2
        exit 1
    fi
done
mkdir -p "$CONFIG_DIR"
mkdir -p "$DATA_DIR"/{sessions,context,skills,search,knowledge,trajectories,computer,initialization,update}
chmod 0700 "$DATA_DIR/computer" "$DATA_DIR/initialization" "$DATA_DIR/update"
mkdir -p "$LOG_DIR"
mkdir -p "$WORKSPACE_DIR"

# Enable passwordless sudo for the odin user (Odin runs privileged host
# operations; scope this down in /etc/sudoers.d/99-odin-passwordless if you
# want to restrict what it can run — see docs/security.md).
if [ ! -f /etc/sudoers.d/99-odin-passwordless ]; then
    printf '%s ALL=(ALL) NOPASSWD:ALL\n' "$SERVICE_USER" > /etc/sudoers.d/99-odin-passwordless
    chmod 0440 /etc/sudoers.d/99-odin-passwordless
    echo "  Passwordless sudo enabled for $SERVICE_USER (restrict in /etc/sudoers.d/99-odin-passwordless)"
fi

# Install config templates (preserve existing on upgrade). The package default
# is fresh-install-only; upgrades receive a versioned proposal and an explicit
# diff, never an automatic rewrite of operator configuration.
# A fresh install records itself before copying the template: if this first
# configure fails later (dependency or browser downloads), the retry is still
# the fresh install, not an upgrade of the copied template.
FRESH_INSTALL=false
FRESH_RETRY=false
FRESH_MARKER="$CONFIG_DIR/.fresh-install-pending"
if [ ! -f "$CONFIG_DIR/config.yml" ]; then
    touch "$FRESH_MARKER"
    if [ -f "$APP_DIR/config.yml.default" ]; then
        cp "$APP_DIR/config.yml.default" "$CONFIG_DIR/config.yml"
    fi
    FRESH_INSTALL=true
elif [ -f "$FRESH_MARKER" ]; then
    FRESH_INSTALL=true
    FRESH_RETRY=true
elif [ -f "$APP_DIR/config.yml.default" ]; then
    CONFIG_VERSION="$(sed -n 's/^version = "\([^"]*\)".*/\1/p' "$APP_DIR/pyproject.toml" | head -n 1)"
    if [ -z "$CONFIG_VERSION" ]; then
        echo "Odin: cannot determine package version for config update proposal." >&2
        exit 1
    fi
    CONFIG_PROPOSAL="$CONFIG_DIR/config.yml.new-$CONFIG_VERSION"
    if [ -L "$CONFIG_PROPOSAL" ]; then
        echo "Odin: refusing symlinked config proposal path: $CONFIG_PROPOSAL" >&2
        exit 1
    fi
    if ! cmp -s "$CONFIG_DIR/config.yml" "$APP_DIR/config.yml.default"; then
        if [ ! -e "$CONFIG_PROPOSAL" ]; then
            # Ownership is assigned to CONFIG_DIR as a whole below. Creating
            # this root-owned, mode-0600 first avoids briefly exposing the
            # proposal, then the common ownership/permission check verifies
            # the final state before the service is started.
            install -m 0600 "$APP_DIR/config.yml.default" "$CONFIG_PROPOSAL"
        fi
        echo "Odin: shipped config differs from the operator's configuration."
        echo "  Versioned proposal: $CONFIG_PROPOSAL"
        echo "  Compare privately with: sudo diff -u '$CONFIG_DIR/config.yml' '$CONFIG_PROPOSAL'"
        echo "  The diff is not printed here because config.yml may contain secrets."
    else
        echo "Odin: operator config matches the shipped template; no update proposal needed."
    fi
    # Retire obsolete regular proposals on every upgrade, even when the
    # operator config now matches the template. Keep the current proposal only
    # when one is actually needed. Never follow or remove administrator-made
    # symlinks or other unexpected objects.
    for old_proposal in "$CONFIG_DIR"/config.yml.new-*; do
        [ -e "$old_proposal" ] || [ -L "$old_proposal" ] || continue
        if [ "$old_proposal" = "$CONFIG_PROPOSAL" ] && \
           ! cmp -s "$CONFIG_DIR/config.yml" "$APP_DIR/config.yml.default"; then
            continue
        fi
        if [ -f "$old_proposal" ] && [ ! -L "$old_proposal" ]; then
            rm -f -- "$old_proposal"
        fi
    done
fi

if [ ! -f "$CONFIG_DIR/.env" ]; then
    if [ -f "$APP_DIR/.env.example" ]; then
        cp "$APP_DIR/.env.example" "$CONFIG_DIR/.env"
    else
        cat > "$CONFIG_DIR/.env" << 'ENVEOF'
# Odin environment — set your Discord bot token here
DISCORD_TOKEN=
ENVEOF
    fi
fi

# Create symlinks so the app sees config/data in its working directory
ln -sf "$CONFIG_DIR/config.yml" "$APP_DIR/config.yml"
ln -sf "$CONFIG_DIR/.env" "$APP_DIR/.env"
ln -sfn "$DATA_DIR" "$APP_DIR/data"
ln -sfn "$LOG_DIR" "$APP_DIR/logs"

# Set up Python virtual environment
if [ ! -d "$APP_DIR/.venv" ]; then
    echo "  Creating Python virtual environment..."
    python3 -m venv "$APP_DIR/.venv"
    "$APP_DIR/.venv/bin/pip" install --quiet --upgrade pip
fi

# Install Python dependencies from pyproject.toml
echo "  Installing Python dependencies (this can take a few minutes)..."
if [ -f "$APP_DIR/pyproject.toml" ]; then
    # Optional Python runtimes are small and safe on headless machines. Install
    # them on BOTH fresh installs and upgrades; missing extras must not silently
    # hide documented tools. OS desktop packages remain APT Recommends. Installing
    # dependencies is not an authorization grant and never enables computer use.
    "$APP_DIR/.venv/bin/pip" install --quiet "$APP_DIR[pdf,computer,browser]"
else
    echo "Odin: mandatory application metadata is missing." >&2
    exit 1
fi
# A successful dependency command alone does not prove the installed app imports.
(cd "$APP_DIR" && "$APP_DIR/.venv/bin/python" -c \
    'import src.__main__; import src.discord.client; import pymupdf; import playwright; import PIL; import Xlib; import dbus_next')

# The template enables native browsing. Qualify its executable and libraries,
# not just the Python import. Debian dependencies provide OS libraries; do not
# invoke apt recursively from a dpkg maintainer hook.
export PLAYWRIGHT_BROWSERS_PATH="$APP_DIR/.cache/ms-playwright"
sh "$APP_DIR/scripts/install-browser-runtime.sh" "$APP_DIR/.venv/bin/python"

# Generate SSH key for the odin user if none exists
if [ ! -f "$APP_DIR/.ssh/id_ed25519" ]; then
    mkdir -p "$APP_DIR/.ssh"
    ssh-keygen -t ed25519 -f "$APP_DIR/.ssh/id_ed25519" -N "" -q
    chmod 700 "$APP_DIR/.ssh"
    chmod 600 "$APP_DIR/.ssh/id_ed25519"
    echo "  SSH key generated at $APP_DIR/.ssh/id_ed25519"
fi

# Repair only the obsolete shipped key default, on fresh installs AND upgrades.
# A real legacy identity, custom key path or environment placeholder is retained.
(cd "$APP_DIR" && "$APP_DIR/.venv/bin/python" -m src.config.package_migrations \
    "$CONFIG_DIR/config.yml" "$APP_DIR/.ssh/id_ed25519")

# Set ownership and permissions
chown -R "$SERVICE_USER:$SERVICE_GROUP" "$APP_DIR" "$DATA_DIR" "$LOG_DIR"
# Odin refuses to run local commands unless this is 0700 and owned by the
# service account — validation fails closed rather than falling back to the
# install directory, which is what allowed the 2026-07-27 data wipe.
chown "$SERVICE_USER:$SERVICE_GROUP" "$WORKSPACE_DIR"
chmod 0700 "$WORKSPACE_DIR"
chown -R "$SERVICE_USER:$SERVICE_GROUP" "$CONFIG_DIR"
# The config itself may intentionally be a symlink to operator-managed storage.
# Address it directly so chown follows the link to the file; chmod also applies
# to the target. The link remains intact, and the following stat explicitly
# validates the target rather than the symlink's synthetic 0777 mode.
chown "$SERVICE_USER:$SERVICE_GROUP" "$CONFIG_DIR/config.yml"
chmod 600 "$CONFIG_DIR/.env"
chmod 600 "$CONFIG_DIR/config.yml"
if [ -n "${CONFIG_PROPOSAL:-}" ] && [ -f "$CONFIG_PROPOSAL" ]; then
    chown "$SERVICE_USER:$SERVICE_GROUP" "$CONFIG_PROPOSAL"
    chmod 600 "$CONFIG_PROPOSAL"
fi
if [ "$(stat -L -c '%a:%U:%G' "$CONFIG_DIR/config.yml")" != "600:$SERVICE_USER:$SERVICE_GROUP" ]; then
    echo "Odin: config.yml ownership or permissions are unsafe; refusing to start." >&2
    exit 1
fi
if [ -n "${CONFIG_PROPOSAL:-}" ] && [ -f "$CONFIG_PROPOSAL" ] && \
   [ "$(stat -c '%a:%U:%G' "$CONFIG_PROPOSAL")" != "600:$SERVICE_USER:$SERVICE_GROUP" ]; then
    echo "Odin: config proposal ownership or permissions are unsafe; refusing to start." >&2
    exit 1
fi
chown root:root /usr/lib/systemd/system/odin.service
# One-click updates (WebUI -> Update): the root job keeps its status outside
# DATA_DIR, which is owned by the service account.
mkdir -p "$UPDATE_STATE_DIR"
chown root:root "$UPDATE_STATE_DIR" /usr/lib/systemd/system/odin-update.service \
    /usr/lib/systemd/system/odin-update.path
chmod 0755 "$UPDATE_STATE_DIR"

# Provision pending only for a genuinely fresh installation. Upgrades do not
# invent state: a missing legacy record migrates to complete at runtime only
# after Odin has verified the live credential inventory. The store requires the
# service account to own its record, hence this runs as odin rather than root.
# A retry keeps the pending record an earlier attempt already provisioned.
if [ "$FRESH_INSTALL" = true ] && {
    [ "$FRESH_RETRY" = false ] || [ ! -f "$DATA_DIR/initialization/state.json" ];
}; then
    (cd "$APP_DIR" && runuser -u "$SERVICE_USER" -- "$APP_DIR/.venv/bin/python" -m src.config.startup_context \
        "$CONFIG_DIR/config.yml" \
        --env-file "$CONFIG_DIR/.env" \
        --initialization-state "$DATA_DIR/initialization/state.json" \
        --provision-fresh-initialization)
fi

# Fresh installs have a durable pending state before start. Runtime derives an
# effective loopback listener and exposes only bootstrap routes. Missing Discord
# credentials must not leave the WebUI stranded. Upgrade restart intent remains
# governed solely by the pre-removal state marker.
systemctl daemon-reload
# The WebUI Update button writes a request into DATA_DIR/update and
# odin-update.path starts the root job in its own unit, so the package's
# stop/restart of odin.service cannot end an install. Enable it once: on a
# fresh install, or on the first upgrade that ships it. After that an
# administrator's `systemctl disable --now odin-update.path` is kept; the
# WebUI then shows the manual upgrade commands instead.
if [ ! -e "$UPDATE_MARKER" ]; then
    if systemctl enable --now odin-update.path >/dev/null 2>&1; then
        touch "$UPDATE_MARKER"
    else
        echo "Odin: could not enable one-click updates (odin-update.path); the WebUI" >&2
        echo "  will show the manual upgrade commands instead." >&2
    fi
fi
if [ "$FRESH_INSTALL" = true ]; then
    systemctl enable --now odin.service >/dev/null
elif [ -f "$STATE_FILE" ]; then
    case "$(cat "$STATE_FILE")" in
        active) systemctl restart odin.service ;;
        inactive) : ;;
        *) echo "Odin: invalid saved package service state." >&2; exit 1 ;;
    esac
    rm "$STATE_FILE"
elif systemctl is-active --quiet odin.service; then
    systemctl restart odin.service
fi
# The fresh install is provisioned and started: later runs are upgrades.
rm -f "$FRESH_MARKER"

echo ""
echo "============================================================"
echo "  Odin installed."
echo "============================================================"
echo "  Computer Python runtime and private state are provisioned; existing enablement is preserved."
echo "  Desktop packages are APT recommendations (headless: --no-install-recommends)."
echo "  Screen access, target configuration and GNOME extension enablement require your consent."
echo "  Computer setup: /usr/share/doc/odin/computer-use/PACKAGING.md"

if [ "$FRESH_INSTALL" = true ]; then
    SSH_PUB="$(cat "$APP_DIR/.ssh/id_ed25519.pub" 2>/dev/null || echo '(key not generated)')"
    cat << SETUPEOF

First-time setup: open the local WebUI and complete the guided setup:

  http://127.0.0.1:$WEB_PORT

The service is running in a loopback-only bootstrap context until setup is
complete. Enter the Discord token in the WebUI, then finish the existing
provider device authorization there. A valid Discord token attaches Odin to
Discord without a second service start.

For a remote host, use SSH port forwarding and open the same loopback URL
locally. Do not expose bootstrap setup through a public reverse proxy.

To inspect startup: sudo journalctl -u odin -f

Manual device-login fallback, if the WebUI flow is unavailable:
       sudo -u $SERVICE_USER $APP_DIR/.venv/bin/python $APP_DIR/scripts/codex_login.py \\
            --credentials-path $DATA_DIR/codex_auth.json
     Add --device on a headless server. Repeat to add more accounts for
     rate-limit rotation. (Or configure Kimi/Ollama in the web UI instead.)

Manual configuration notes:
       sudoedit $CONFIG_DIR/config.yml   # hosts, permissions, etc. (optional)

  Config file:    $CONFIG_DIR/config.yml
  Secrets (.env): $CONFIG_DIR/.env
  Full guide:     https://github.com/Calmingstorm/Odin#first-time-setup

  This host's SSH public key (add to remote hosts Odin should manage):
  $SSH_PUB

SETUPEOF
else
    echo ""
    echo "  Existing config preserved in $CONFIG_DIR."
    echo "  If the service was not running, start it with: sudo systemctl start odin"
fi
