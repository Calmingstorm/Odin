# Bounded computer action sequences

`computer_act` accepts `operation=sequence` with `steps`, or `operation=strokes`
with `strokes`. The envelope carries the ordinary session, generation, consent,
source and delivered observation binding plus a unique aggregate `action_id`.
Do not supply a top-level `expect` for these two operations.

Each sequence step is an ordinary action's operation-specific fields, `expect`
and a unique `action_id`. Each disconnected stroke contains `action_id`, `points`
and `duration`; its expectation is visual change. Steps cannot override binding
or modal identity and cannot contain another sequence. All coordinates must be
planned against the same original delivered view. Confirmed input release is
required before the next step, including strokes. No connecting line is synthesized.
On shared X11, cooperative cleanup requires a surviving guardian and acknowledged
release. Abrupt death of its sole ledger owner has an untested native consequence
and no proven universal server-side release guarantee. Unknown release interrupts
the sequence; neither process absence nor a later observation permits replay.

## Limits and conservative behavior

- At most 16 steps, 512 total polyline points, 1,024 total text characters and
  eight seconds total requested stroke duration. Ordinary per-step limits still
  apply, including the one-second stroke duration and two-second native input
  lease. Wayland retains its stricter per-step text/postcondition limits.
- The dispatch/capture/authorization portion has a 60-second total wall deadline,
  further bounded by the original observation's age and session expiry. Release
  and stop cleanup may outlive this deadline; cleanup is not abandoned to meet it.
- All step structure, finite durations and mapped coordinates are checked before
  any step is sent. Runtime-dependent native keymap support, exact native window
  bounds and device readiness are still checked by each backend before its input.
- Each step must keep its original target binding. A stroke can start over
  earlier paint: its start pixels need not match, but the native press-time
  hit test still applies. Other pointer actions must match the neighborhood
  of their starting point in the original view, adjusted for the plan's own ink.
  Attached X11 keyboard steps retain exact native source/focus binding without
  requiring unrelated pixels to stay unchanged. Other keyboard paths require
  the original raster or the same focused native field. Earlier raster changes
  never authorize a new field, dialog or target.
- Native `replace_field` is accepted inside a sequence. Each original handle is
  reconciled to exactly one fresh node with identical native identity, root,
  ancestry and metadata, including text, focus, role and bounds. Unrelated raster
  changes do not reject an unchanged native field. Changed or ambiguous fields
  still interrupt without substitution. Pixel field replacement remains a
  single-action operation.
- Matching native text readback is not application adoption. Such replacements
  report `executed` with adoption unproven, so the sequence stops before another
  step. Explicit application commit and fresh evidence are required; there is no
  implicit Enter, default-button activation or automatic continuation.
- A step normally needs a verified result before the next step runs. Two
  exceptions allow continuation after full dispatch and confirmed release on
  the same target with a `visual_change` expectation: a stroke even without
  measurable ink, and a `key` no-op that leaves the image unchanged (for
  example, Home at the start of a line). The no-op exception does not cover
  typing or pointer actions. Both exceptions require final visual review and
  leave the next step's target checks in force. Neither proves task completion.
- X11 sequence captures disable the ordinary capture path's brief focus-settling
  retry. Any sampled changed binding interrupts rather than waiting for it to
  return. Native in-action focus/geometry/release guards remain unchanged. This is
  not a claim that every excursion between samples is detected.

## Receipts, interruption and recovery

The store reserves the plan and step IDs in one transaction before input. It
charges the session's action budget just before each step is dispatched, not
for the whole plan up front. If the budget runs out, earlier steps may already
have run; the remaining steps are not sent or charged. Each step has its own
durable receipt. The aggregate receipt includes the individual records even
after restart; replay never continues a partial plan.
Remaining undispatched steps are settled as known no-input receipts on a handled
interruption. A controller crash leaves pending receipts unknown, not retryable.

Known interruptions yield the latest captured frame to the ordinary image-delivery
path. The frame only becomes actionable after actual model delivery. Internal
checkpoint captures never acquire delivered authority. Unexpected dialogs end the
plan even when they belong to the same application; the model must inspect them.

Cancellation or unknown input outcome invokes the existing independent shielded
stop/cleanup path. Capture is never prioritized over uncertain input release.
When capture fails or cleanup revokes capture, the aggregate explicitly reports
the frame unavailable rather than inventing an interruption screenshot. A replay
contains receipt/evidence metadata, never a newly actionable image.

## Verification boundary

Behavioral regressions exercise original-view native reconciliation, changed and
ambiguous identities, unseen/stale frames, unknown injection, no replay, partial
dispatch and undispatched later steps. Native Xvfb event tests exercise bounded
stroke delivery and release. These do not certify application value adoption or
semantic drawing success on an operator's desktop. See the campaign review report
for exact-source quality and native qualification evidence.
