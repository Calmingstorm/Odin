# Bounded source-local raster rendering

`src/computer/render.py` is an **offline render helper**, not working capture,
a display backend, input mapping authority, consent UI, or Stage 6 evidence.
It follows R1 source-local geometry and R2/R3 authority decisions. Nothing here
discovers a display, opens a capture file, changes tool availability, or operates
the active workstation. Existing `analyze_image` and transport helpers are unchanged.

## API and capability

`source_allocation_bytes(width, height, mode)` validates the packed source layout
before a backend allocates it. `render_frame(pixels, source, mode=..., ...)` accepts
only immutable owned `bytes`, tightly packed 8-bit RGB/RGBA in top-to-bottom rows,
and one `SourceGeometry`. No arbitrary encoded-file decoder is exposed.
`renderer_available()` explicitly probes Pillow. Importing the module has no
optional dependency or display import side effects. Missing Pillow gives the
static `render_dependency_unavailable: Pillow required` error; no fallback capture.
The development venv had Pillow 12.3.0 during implementation. Packaging is handled
by the parent integration task, not silently installed or changed by this helper.

`RenderedFrame` contains PNG bytes (excluded from repr), exact `FrameMetadata`,
and the count of encode attempts. The renderer stamps `raster_version="box-v1"`
(`src.computer.vision.BOX_RASTER_VERSION`) on every frame, including 1:1 frames.
Legacy/unstamped metadata reads as `None`, not as BOX. The version is not a caller
option. View, preflight, release and checkpoints use the same raster recipe; do
not compare versions or retain active bindings across a renderer change. PNG
digests still identify the delivered bytes; cross-build PNG byte equality is not
guaranteed if Pillow or zlib changes. Use `observation_image(png, metadata)` for
native transport and `frame_summary` for pixel-free audit, never log the original
raster, PNG, or native block dictionary.

## Bounds and sampling

* Source packed bytes: at most **64 MiB**, independent of the delivered cap.
  Dimensions are strictly positive integers within `MAX_SOURCE_DIMENSION`.
  This is not a promise of 64 MiB total RSS. Backend native capture buffers,
  conversions, retained frames, process limits, and concurrency need separate bounds.
* Default delivered bounding box: 1600x1000, no enlargement. Every image remains
  at most **2,000,000 pixels and 2 MiB PNG**, including caller-specified boxes.
* The renderer reads the source crop via a strided view of the original bytes.
  Pillow only decodes that rectangle (the whole source for an overview); no
  intermediate packed crop copy. Full-width RGBA can be mapped from the input
  without decoding a copy. Each Pillow source-sized intermediate uses at most
  four bytes per crop pixel (at most 86 MiB for accepted RGB, 64 MiB for RGBA).
  Rotation can briefly retain two such rasters; resize may use crop-sized
  filtering or alpha-conversion buffers and axis coefficients. These are in
  addition to the input, delivered raster and encoder buffers, not a total RSS
  cap. Source dimensions/bytes and delivered dimensions/pixels are checked first.
* The uniform rational scale is selected by at most 20 binary-search steps.
  Dimensions use metadata's half-up nearest rounding, separate from the filter.
  Crop happens in source coordinates, then clockwise rotation (0/90/180/270),
  then Pillow BOX resize. RGBA downscales use Pillow's premultiplied-alpha
  behavior. A 1:1 result bypasses filtering and preserves every channel byte.
  Input still maps the delivered center through the same exact raster-edge
  transform, independent of which source pixels contributed to its color.
* The requested raster rotation is explicit and does not automatically replay
  `SourceGeometry.rotation`. Capture adapters must normalize and describe their
  actual raster orientation correctly. Metadata is never a desktop-wide scale.
* The PNG sink refuses writes beyond 2 MiB. An oversized PNG triggers a halved
  scale and resampling from the original source, never repeated blur. At most
  **three encode attempts**; exhaustion is an explicit pixel-free failure.
  Extreme aspect ratios which round one axis to zero fail rather than falsifying
  a uniform transform. Normal 1080p/1440p/4K sources fit independent source bounds.
* A **single synthetic 7920x2520 RGB source** fits (59,875,200 bytes) and is tested.
  The same RGBA geometry exceeds 64 MiB and is explicitly rejected. It is NOT a
  license to stitch unrelated monitor grants into a shared action plane. Backends
  needing larger native formats must negotiate tiled/bounded capture separately.

## Remaining caller obligations

1. Authorize the specific source and foreground task before capture and rendering.
   Validate source revision, scope, consent generation, and session ownership again
   across await boundaries. Caller-supplied provenance is not validated authority.
2. Perform source allocation preflight **before capture**, not only after handing
   bytes to this helper. Bound native buffers, stride/format conversions, concurrency,
   retention and process resources. This helper cannot undo an upstream allocation.
3. Supply a trustworthy capture timestamp/clock basis and fresh immutable bytes.
   Render time is not capture time. Matching overview/detail must come from the
   same capture with identical binding, including raster rotation.
4. Keep input reach separate: source-pixel transforms do not grant source-local
   input mapping. No global origin or multi-monitor action surface is created.
5. Handle dependency/resource failures, evidence TTL/quota, privacy and provider
   capability admission. Deliver through `observation_image` and frame planning;
   maintain one current source overview plus one matching detail at most.
6. Integrate the helper into a separately verified capture backend only after the
   parent integration decision. This module does not activate any runtime path.

## Offline evidence

The original `tests/test_computer_render.py` checks four-color RGB/RGBA source overviews
and native-size crops at 1080p/1440p/4K/7920-wide, per-pixel exact rotated/cropped
sampling including rounded dimensions, random RGBA forcing byte-cap resampling,
source preflight and strict rejection, bounded retries/sink, optional imports,
and actual render output in final serialized native Codex/Ollama HTTP request
bodies (mocked transport, no network). This is real pixel rendering evidence,
not evidence of capture freshness, GUI operation, or a supported live backend.
Old assertions about nearest-neighbor colors or Pillow seeing only the delivered
raster need revised expectations for BOX; the 1:1 and geometry contracts remain.

Recorded development validation (2026-09-07): renderer suite **45 passed**;
targeted Ruff check for both new Python files passed; import/availability probe
passed; `git diff --check` passed. Combined renderer/vision suite: **152 passed,
1 failed** in the existing
`test_existing_foreground_dispatch_does_not_audit_pixels` assertion that a tagged
`analyze_image` fixture survives foreground history retirement. The renderer does
not change that existing path; the integration owner was notified. Excluding only
that test gives **152 passed, 1 deselected**. This is not a full-suite pass claim.

Parent reconciliation: the foreground compatibility test subsequently passed
unchanged, and the final focused `tests/test_computer*.py` run passed **413 tests**.
Packaging now declares `computer = ["Pillow>=12.3,<13"]`, includes it in the `all`
extra, and declares Pillow for development tests. Pillow12.3.0 was already present
in the project venv; no package was installed on the host for this increment.
The rendered-raster tests remain distinct from GUI task completion.
