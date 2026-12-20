# Computer use: operator guide

**Before service start or network exposure, configure API authentication.**
If `web.api_token` is empty and there are no `web.api_tokens` entries or managed
tokens, the general API authentication gate is disabled. Set a strong private
token, restrict the listener and use TLS/access controls for remote API access.
Computer routes additionally require an authenticated administrator; that does
not secure other routes in a tokenless installation. Read [PACKAGING.md](PACKAGING.md).

Installing dependencies is not consent to observe or control a desktop. Enabling
the feature is not a task grant. Obtain the user's explicit, bounded task request
and keep the user present with Stop and administrator Disable available.

For the explicit native Hyprland route, setup and accepted best-effort residuals,
see [HYPRLAND-OPERATOR-R32.md](HYPRLAND-OPERATOR-R32.md). It never falls back to portals.

## Product contract and evidence

Computer use is default-off and available to authorized foreground conversations,
not autonomous agents, loops or schedules. Ordinary tools retain their normal
permissions; this is not a separate chat mode.

Attached use targets the
user's chosen window without an application launch profile. Ordinary applications,
menus, file pickers and document open/new/save/close/reopen are ordinary tasks.
Attached native scope does not deny applications by title or class. Names are
provenance, not task authorization; the assistant's tool-use restrictions and
the user's explicit task still govern what it may do. Process/window provenance,
fresh source/focus checks and input lifecycle gates remain. Eligibility is not
task success.

The tools provide click, double/right/middle click, drag/polyline, scroll, generic
keys, Unicode typing and bounded observation crops. Attached X11 currently uses
the shared-pointer fallback with the core keyboard, creating no extra master devices. Native
master removal crashed an ordinary application even after held input was released,
so independent attached input is not qualified or offered. Stop verifies the
original core-device identities and attachments after draining owned input.
Server-lifetime persistent devices belong only to isolated environments.
Independent per-window keyboard focus does not isolate widget focus inside a
window. Concurrent user input can overlap. Inspect actual session capabilities.
Unicode does not imply every character exists in the active keyboard layout;
unsupported characters must be reported, not silently replaced or resolved by
changing the user's keymap.

**Shared-X11 release boundary:** cooperative cancellation, controller EOF and
injector/helper failure can be handled by a surviving guardian, which fences the
injector and acknowledges ledger-owned release. Abrupt death of the guardian
itself loses the sole shared-input ledger. Its native consequence is untested;
there is **no proven universal server-side release guarantee** on this path.
The two-second lease and a `verified` release capability describe the supported
acknowledged path, not survival of every process failure. Missing/failed release
evidence remains unknown/quarantined, never replay permission. A settled worker
or an unchanged core-device hierarchy alone does not prove held input released.
See [RECOVERY.md](RECOVERY.md). This shared-X11 warning does not authorize
held-input fault tests on a user's desktop. For separately authorized Hyprland
fault qualification, use the intended KVM lab or an owner-approved supervised
venue under
`docs/computer-use/HYPRLAND-RECOVERY-QUALIFICATION-PLAN.md` in the source checkout;
that venue policy does not change shared-X11 release guarantees.

GNOME and KDE adapter registration is an implementation contract, not proof that
every version passes. Portal Wayland requires a successful same-stack disposable release
probe, trusted application scope and portal capabilities for each session.
wlroots/Hyprland support must not be inferred from the word Wayland. Historical
R8 results covered specific GNOME/Mutter 48.7 fixtures; R6/R7 application results
covered specific Xed, Drawing, Inkscape and Writer tasks. Those samples are neither
a current attached-app allowlist nor general qualification.

**Measured examples, not an application allowlist:** a real X11 Xed task completed
through the controller with crop delivery, Unicode, click variants, a context menu,
actual popup-menu item selection, save, exact UTF-8 verification, document
close/reopen and automatic detach. The
human/core pointer stayed unchanged and the application survived. A real topology
change invalidated old coordinates. Hardware DPMS sleep/wake is unit-tested but
not hardware-qualified. Unsupported keyboard characters are reported by index;
clipboard/IME fallback is not implemented.

**KDE limits:** the opt-in KWin scope companion loaded and returned authenticated
native-window metadata on stock Fedora 43 KWin 6.7.4. The tested Fedora 43 and
Rawhide KWin 6.7.4 stacks both failed held-button/Shift release after EI sender EOF.
They are refused with `compositor_held_button_eof_release_failed`; successful
ordinary input or scope loading does not override that failure. Install a vendor
fix and run qualification again. A full KDE controller input task is not qualified.
Remote desktop-worker transport is not implemented; remote WebUI access is not
remote computer control.

## Provision one local target

For packages follow [PACKAGING.md](PACKAGING.md). For source installs, provision
the `computer` Python extra and matching runtime assets/native helpers. Enable
and enabled startup safely create missing private state directories; a separate
manual `mkdir` is not required. Existing directories and receipts are never
repaired, replaced, or migrated. The selected root must be service-owned, mode
0700, outside the **running installation**, and contain no symlink components.
Unsafe ownership, modes, ancestors, or paths produce a typed provisioning error
with an operator remedy, rather than enabling an unsafe store.

The package default remains `/var/lib/odin/computer`. An unprivileged source
installation with an **implicit** default and no existing default store selects
`$XDG_STATE_HOME/odin/computer`, or `~/.local/state/odin/computer` when
`XDG_STATE_HOME` is unset. That selection is saved before the runtime is enabled,
so a restart uses the same receipts. Explicit configuration, including an
explicit `/var/lib/odin/computer`, is respected. An existing or inaccessible
default store is not silently bypassed. Disabled startup and status inspection
do not provision storage or start desktop helpers.

Verify both service and worker interpreters. Isolated
workers use system Python; installing extras only in a venv is insufficient.

Configure the target in **System > Computer > Settings > Desktop setup** before an
operator-authorized service restart. Review the changed fields and save the draft;
the panel reports pending restart settings. Computer provisioning is no longer in
Config Center. Saving does not install dependencies, change enablement, attach to
a desktop, or restart anything. A failed/uncertain save requires reloading saved
values before another attempt, not automatically replaying the save.
Display, environment, platform, storage and privilege settings are restart-pinned.
Only computer enablement toggles are live. Retain rollback configuration. Do not
restart a user's graphical session to test setup.

After a failed enable or status refresh, System > Computer preserves the last
successful status as **historical, not current**. A typed provisioning rejection
is reported as **not applied**; a lost mutation response remains **outcome
unknown**. Preserved fields never preserve input authority, frame access, or
consent. Refresh status independently before another operation. No failed or
partially completed action is automatically replayed. Emergency Pause and Stop
remain separate, server-authenticated revocation requests. The **Advanced**
section holds session IDs, diagnostics, export and recovery controls. Expanding
it does not capture a screenshot or start a recovery.

* **Isolated X11:** an owned disposable desktop launches a fixed Drawing or Xed
  profile. Provision systemd/bubblewrap/Xvfb/Openbox/D-Bus and native application
  dependencies. Export files from `/workspace/exports` while the task is alive;
  ending it destroys the sandbox. Missing one app does not block the other.
* **Existing-session X11:** measure the authorized display and RandR monitor
  names with `xrandr --listmonitors` and `xrandr --query` in that session. Configure
  `environment: existing_session`, `platform: x11`, `display`, `xauthority` and
  `monitor_names` from measurement, not another machine's connectors. Capture is
  monitor-wide, not application-private. Verify service-UID access. X11 capture
  permission alone does not grant application-process inspection: a service UID
  different from the desktop UID requires explicit worker privilege provisioning.
  `application_uid_mismatch` or `application_process_unreadable` means input is
  unavailable, even if screenshots work. Run the worker under the desktop identity
  or deliberately provision `runtime_sudo`; never remove process-identity checks.
  Blank
  Xauthority means `/dev/null`, not cookie discovery. Never use `xhost +` or
  publish cookies. Native X11 libraries and XTEST/XInput/XRes/RandR are required.
  **App launch policy:** `computer.open_app_allowlist` applies only to `open_app`
  on existing-session X11. Use `["*"]` (the default) to offer all eligible
  registrations, `[]` to disable app launches, or list up to 64 unique, exact,
  case-sensitive desktop IDs (for example, `[org.kde.krita.desktop]`). `"*"` must
  be used alone. In the provisioning panel, enter `*` alone, leave the field
  blank to disable app launches, or enter one desktop ID per line. Listing an ID
  does not make an ineligible registration launchable. This policy requires an
  Odin restart, does not restrict activation of existing windows, and never
  overrides `computer.enabled`.
  **Residual focus race:** the unfocused-window list is a read-only stacking
  snapshot, not a reservation of the top window. Focus acquisition chooses the
  top listed candidate at the anchor, then the guardian checks the native
  pointer hit, window identity, source topology and input state again before
  button-down. Another process or the human can still move/raise an overlapping
  window or change focus between that final check and XTEST dispatch. A failed
  preflight with affirmative `injected:false, sent:false` permits a fresh
  observation; an attempted dispatch without proven release is `release_unknown`
  and must not be replayed. Even a cleanly released click does not authorize
  typing until a new focused observation is delivered and inspected.
* **Existing-session Wayland:** configure `environment: existing_session`,
  `platform: wayland`, the desktop user's `wayland_uid`, exact local
  `wayland_bus_address`, and matching `wayland_guardian_binary`. Provision GI,
  GStreamer/PipeWire, portal RemoteDesktop/ScreenCast/ConnectToEIS, libei and the
  compositor's trusted scope provider. The packaged GNOME extension is inert
  until explicitly enabled by the user. Choose desktop/portal packages deliberately;
  do not replace a running compositor. The human selects a monitor and approves
  interaction in the portal for each task. A registered adapter does not replace
  the mandatory behavioral release probe.

KWin's provider uses a private, version-specific compositor ABI. It needs a
matching `odin-kwin-scope` companion package and explicit operator loading.
The main package contains the companion sources, not a universal binary. This
branch provides the companion build/package recipe but does not publish distro
binaries. Without a matching companion, KDE is not a zero-manual-step setup;
source builders must follow the shipped companion README. Do not install a
binary built for a different KWin ABI or load it into an untested real session.

Least-privilege service policy is independent. `runtime_sudo` is an explicitly
provisioned choice, not automatic escalation. Mixed shell and computer tools are
legitimate within the authorized task. They must not bypass unavailable desktop
permissions, uncertain input release or the user's task boundaries.

### Alternate input paths

If computer use is disabled or unavailable and the owner explicitly asks for a
direct desktop action, a different input path is not automatically forbidden.
Evaluate that path separately: require its own authorization and bounded task
consent, validate the intended target and current focus using that path's own
evidence, and verify its cleanup/outcome before reporting. Computer-use consent
does not silently transfer to another mechanism. A typed preflight refusal that
proves `not_dispatched` is not a safety guard against all other authorized work.

This does **not** permit routing around an active safety guard to perform the
same blocked input. If a guard refuses because target/focus/identity is wrong,
permissions are unavailable, or release/outcome is uncertain, do not use shell
injection, another desktop API, or a second tool to send the same input. Fix the
stated prerequisite under explicit authorization, or stop. In particular,
`release_unknown` remains a no-replay boundary regardless of which input tool is
available. See [RECOVERY.md](RECOVERY.md) for interpreting outcome evidence.

## First supervised task

1. Check service health and independent running-version evidence after authorized
   deployment. An installed package or checkout SHA alone is not proof.
2. Sign in as the same authorized owner used for the foreground task. Open
   **System > Computer**, keeping Stop and the Allow computer use switch visible. The
   owner and scoped credentials need local-host and all three computer-tool
   permissions; administrator status alone does not bypass them.
3. Enable and read back lifecycle status. Enable must not itself capture or start
   input. Native-image transport, desktop access and input capability are separate
   gates; an Enabled label proves none of them.
4. Open a new scratch document in the intended application and keep sensitive
   windows off the granted monitor. Request a short unsaved note, then Stop.
   Authorize any save separately to a new filename. Do not overwrite real work.
   For an attached session, omit `app` when starting. An explicit `app: xed` or
   `app: drawing` requests an isolated launch and is rejected while the configured
   environment is `existing_session`, never redirected onto the real desktop.
   Selecting the isolated environment is an operator configuration change.
5. Observe before acting; use fresh session/generation/source/observation bindings.
   Startup selects a granted monitor containing an eligible focused application
   when possible. Check `input_readiness` and `input_blocker`; device availability
   is not an actionable target. Wrong-monitor, privilege and
   missing-focus failures have separate static reasons. Status without a current
   observation does not claim input readiness.
   Inspect actual text/drawing and saved files. Pixel changes alone are not success.
   When an action returns verification pixels, inspect that new view and use its
   observation ID for the next action instead of taking a duplicate screenshot.
   A receipt without pixels grants no new input authority. If the view is stale,
   absent or no longer matches the intended target, obtain a fresh observation.
   Optional `task_context` notes on observe retain short goal/tool/color/brush
   descriptions across interruptions. They are caller hints, never verified
   application state or authority; actions and target changes mark them stale.
6. Exercise Pause/revoke and explicitly authorized resume only while the originating
   foreground task remains alive. Stop ends it. Inspect cleanup and verify the
   user's applications remain alive. Closing a document is an ordinary separately
   requested task, not Stop cleanup.

Use short bounded input chunks. Refresh evidence after topology/scale/power changes
and obtain fresh consent where required. Never act using an old transform or replay
unknown input. For cleanup failure, privacy and rollback, use [RECOVERY.md](RECOVERY.md).

## Attached X11: choosing an application and reading detail

Start without `app`. Inspect the overview's `window_map` when available. It lists
eligible applications on granted monitors, not every window on the desktop.
`source_rect` and `safe_interior_source` are monitor-local. Only
`safe_interior_delivered` refers to the current image. Never transfer a point
between monitors. Never guess a missing choice or bypass a blocker or modal.

When the desktop or a panel has focus, the map can show `focused_app: null`
and still offer switches. Use `activate_window`, not a click or keystroke, to
move to a listed application. An unknown focus owner is still a blocker.

* To switch windows, prefer `computer_act` with `operation: activate_window`
  and the target's `window_choice` from the current `window_map.windows`.
  This asks the window manager to activate the window without clicking its
  content. If necessary, `focus` is the single
  unmodified click fallback on an exposed, safe interior of the observed source.
  It is a real click and can affect the application.
* Only on explicit request to launch, use `operation: open_app` with one exact
  `desktop_id` from `window_map.open_apps`. The caller cannot supply an executable,
  file, URL, arguments or shell expression. System registrations in `/usr/local/share/applications`
  take precedence over `/usr/share/applications`. The session user's own entries
  can hide a system ID but never provide code. Hidden, terminal, desktop-specific
  and custom working-directory entries are excluded. The main `Exec` may include
  fixed, unquoted literal arguments after the trusted program (e.g. `--calc`).
  A single trailing `%f`, `%F`, `%u` or `%U` is omitted. Other field codes, `env`
  prefixes and environment assignments are refused. Bare program names use
  `/usr/local/bin:/usr/bin:/bin`.
  The registration and program (including scripts and link targets) must be
  root-owned and protected from group and other writes. The launcher rechecks
  eligibility and starts the app as the verified local session user, never as
  root, with a clean environment and umask `022`. This requires the user's
  systemd manager and bus, `systemd-run` with `--expand-environment=no`
  (systemd 254+), system Python 3 and the standard cgroup v2 user hierarchy.
  A transient service under that user's `app.slice` owns the editor independently
  of Odin. If that launch fails, there is no direct-process fallback or retry.
  The repository script `scripts/computer-feasibility/x11-launch-ownership.py`
  checks that the editor survives controller teardown in a disposable VM.
  Odin looks for a visible window for up to five seconds using exact unit membership,
  a startup ID, or a newly visible or newly focused matching window class.
  If a window is missing or unfocused, inspect the overview before considering
  activation. Do not launch again to resolve uncertainty.
* Both operations are standalone. Supply the current observation, session,
  consent and source binding, a unique action ID and `expect: {type: visual_change}`.
  A request sent to the window manager or launcher does not prove focus. Inspect
  the newly delivered pixels and focus evidence before typing. A repeated action
  ID can return a receipt, not a new view or a second dispatch.

Overviews use the versioned `box-v1` raster. Downscaling averages areas instead
of sampling one pixel per output pixel. Action points still map by their centers.
For small text, call `computer_observe` with the current session and generation
and `detail: {observation_id: ID, region: {x: 80, y: 40, width: 320, height: 160}}`.
These example numbers are **delivered-image** coordinates. Alternatively use
`detail: {observation_id: ID, preset: focused_window}`. Do not combine detail
with `source_id` or `crop`. The controller maps edges outwards and recaptures
source pixels rather than enlarging the old PNG. Use the new binding and image
coordinates. Pass the returned `return_to_overview` arguments to `computer_observe`
to go back to the same monitor. Explicit `crop` still uses source pixels.

If small text is still unreadable, `computer_observe` accepts `image_detail: high`
alongside either a full view or a native crop. It costs more tokens. The default
`auto` omits the Codex `detail` field. `high` marks only that observation's
image part, including when the same frame is retained and sent again. It does
not carry over to later captures, change coordinates, or affect other images.

A session may reuse a read-only worker; pause, close and turn end
revoke that channel. Its timings and `capture_counts` are diagnostic, not proof
of current identity, permission to inject, or successful release.

## Reading action and cleanup evidence

Native editable-field handles bind the actual accessibility node, root and ancestry
to the observed window. A visible field is not sufficient: discovery must retain
that identity, and replacement must return exact text readback. An Offscreen or
nonvisual toolkit node need not expose a Component interface. Unsupported toolkits
still use the explicitly selected pixel-region replacement path, which does not
claim native identity or semantic text readback. Accessibility enablement alone
does not certify either field availability or a successful edit.

For a connected shape, send one bounded multi-point polyline. For disconnected
details, use a `strokes` batch with a separate action ID for each stroke. Before
the next stroke, Odin requires complete native dispatch, confirmed release and
the same target and geometry. Partial dispatch, uncertain release or an
unexpected target change stops the batch. Never replay an attempted stroke.

Path evidence is diagnostic. The next stroke can start on earlier paint, and
a same-color pass or sparse brush can leave no measurable change without
stopping the batch. The result is **executed, visual review required**. Inspect
the final pixels to check the brush, color and marks. Cursor movement, toolbar
repaint and general raster changes do not prove a mark was painted.

For an ordinary `drag` with `visual_change`, the bound before/after raster
comparison determines the verdict. Path coverage is informational: a file
drop or object move need not leave a painted trail. `menu_visible: true` with
`newly_mapped: false` means an attributable menu was already visible; inspect
it rather than repeating the click. A verified `window_gone` can survive focus
handoff without granting input to the new foreground window. A verified return
from a dialog to its observed transient parent also ends the current plan. No
suffix is sent across a window transition.

If an expected repaint or window close has not happened yet, the attached X11
backend may take up to three more read-only samples within 450 ms after the first
sample. For `window_gone`, it checks the original client before attempting
focus recovery, even if another application already has focus. Only destruction
or unmapping of the client counts, not focus loss or a hidden window frame.
For a newly opened safe application dialog it allows up to 800 ms for
two consecutive views to agree on geometry and pixels. It preserves the opening
transition and discards an unsettled cached view rather than reusing it. Neither
path repeats input.

After a verified sequence step, a nearby repaint can leave the next control
untouched. A stationary native control or a solid swatch with four distinct
edges must still match exactly across the control, its rim and the click center
to use this exception. An unchanged center alone is not enough.

A measured new same-application dialog at the end of a sequence can complete that
step and return its image. No later step may operate inside the newly opened dialog
until a new view is delivered and inspected. Reusing any parent or child action ID
returns evidence only; it does not resume a partial sequence. Compact tool receipts
retain per-step status and uncertainty; detailed durable measurements remain in the
private evidence store.

Cleanup uses three-valued measurements. In shared X11 mode, an owned-worker fence
can establish `no_inflight_input`, while master restoration/removal are not
applicable because no owned masters were created. A global shared-server grab
probe is unsupported. These fields are `null` with explicit `cleanup_checks`
reasons, never invented `false` measurements or a claim that another client's
input was inspected. A reported negative measurement prevents a complete cleanup
certificate. Operator reconciliation preserves prior uncertainty rather than
rewriting an interrupted action as successful.

A session expires after 30 minutes without activity. Only an authorized request
from the session's owner, for its current generation, counts as activity and
moves that deadline forward; internal captures, authorization probes and repeated
receipt reads do not, and an expired session is never revived. Every session also
ends four hours after it starts, however active it is, and is limited to 2,000
actions. Activity cannot extend the four-hour limit, and there is no operator
renewal past it.
