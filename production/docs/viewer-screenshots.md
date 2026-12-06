# Viewer camera control + screenshots

The agent can **drive the 3D camera** and **capture a screenshot** of what the viewer shows.
Five extra chat tools are offered (only when the viewer is enabled):

- **`fly_to(objectids)`** — flies the camera to the given feature(s) (by GML objectid) and waits
  until it has arrived.
- **`camera_zoom(zoom_m)`** — moves the camera **closer** (`zoom_m > 0`) or **farther**
  (`zoom_m < 0`) along its current line of sight, keeping the current view angle. Works right
  after `fly_to` **or** on the current view with no prior fly (e.g. after the user scrolled
  manually): *"zoom 100 m closer"*.
- **`camera_view(view | heading/pitch | turn_deg/pitch_deg, objectids?)`** — re-frames the
  current target (or the given `objectids`) with:
  - a **preset**: `north` / `south` / `east` / `west` (camera in that compass direction looking
    at the target), `pedestrian` (eye level 1.7 m above the ground, looking horizontally),
    `steep` (≈60° from above) or `top` (≈75° from above);
  - **explicit** `heading` (0=N, 90=E, clockwise) and/or `pitch` (negative = looking down); or
  - a **relative** adjustment of the current angle: `turn_deg` (positive = rotate right) and/or
    `pitch_deg` (positive = look further up) — *"turn the view 20° to the right"*,
    *"look a bit further up"*.
- **`camera_look(position, look_at)`** — places the camera at an explicit 3D point
  (`{lat, long, height_m}`, DB SRS geodetic WGS84) and points it at another: *"stand on the
  highest point of the tallest roof and look toward the second tallest"*. Heading/pitch are
  derived from the two points; the roll is always 0.
- **`capture_viewer_screenshot()`** — captures the current viewer view as a JPEG. No parameters:
  it captures exactly what the viewer shows now. You position the camera first (any of the
  camera tools above).

All camera tools set **roll = 0**, so the horizon never tilts. They are sequential (each blocks
until the camera has settled) and update the viewer **immediately** — no need to wait for the
final answer.

The captured image is appended to the answer as **`Screenshot 1`, `Screenshot 2`, …** (in capture
order), shown in the chat, and included in the **PDF export**. The model's text can refer to
"Screenshot 1" and the user sees the picture directly below it. The numbering is
**per conversation, not per answer**: successive queries that each capture a screenshot
continue the count (Screenshot 1, then Screenshot 2, …). It starts at 1 again only when the
user begins a new session (page reload / new tab) or presses **New conversation**.

Typical request: *"Fly to the three tallest buildings, one after another, and take a screenshot
of each"* → three captioned screenshots in the answer.

Because scratchpad items are now synced to the viewer **live** (as soon as a scratchpad tool
finishes, not only after the final answer), a flow like *"place a marker on the roof, take a
screenshot, remove the marker again"* works end-to-end: the marker is already rendered when the
screenshot is captured, and the removal is reflected in the viewer right away.

## How it works

The chatbot runs as a ReAct agent **inside the web-UI process**, but the 3D viewer runs in a
**separate Cesium iframe** (the vendored webmap client). A tool can't touch Cesium from Python,
so the bridge is a small command queue:

1. The agent calls a viewer tool (extra tools in the web-UI process).
2. The tool **enqueues** a command into a per-user in-memory queue
   (`production/webui/viz_commands.py`) and **blocks** until the viewer acks it (default 30 s).
   For `camera_view`, any `objectids` are first resolved to a centroid in the web-UI process
   (same resolution as `fly_to`); the viewer itself only receives a `{lat, long, …}` target.
3. A small JS loop in the page (`_vizPollOnce`, every 400 ms) polls
   `GET /api/viz/commands`, forwards the command to the viewer iframe, which runs it
   (`screenshot-bridge.js`) and sends the result back.
4. The parent posts the ack to `POST /api/viz/ack`; for a screenshot the image (a downscaled
   JPEG data-URL) is stored to disk and the tool unblocks.

The camera tools compute heading/pitch from the target and requested view in the bridge
(`screenshot-bridge.js`) and fly there with `camera.flyTo({destination, orientation})`. A
**settle check** waits until the camera has genuinely stopped — position **and** view angles
stable for a few frames — so a pure rotation (e.g. `turn_deg`) is not mistaken for "done" and a
following command never cancels a still-spinning view. A remembered "last view target"
(lat/long/height, plus ground level for the pedestrian preset) lets `camera_view` re-frame the
object under review, even after a manual move. `camera_zoom`, however, always derives its
target from the **live** camera look point: it walks the camera's line of sight forward until it
descends to the tileset base height — the walk length is the true line-of-sight distance, so a
zoom scales exactly the view the user is currently looking at and never re-aims it toward a
stale remembered target. That matters after the **scratchpad auto-focus** (saving a marker /
hull / coloured building) or a manual pan, neither of which records a remembered target; using
the remembered target there would make "zoom 15 m out" re-orient the camera toward whatever an
earlier explicit command framed, looking like an unwanted rotation.

**No end-of-turn re-fly.** Every turn also delivers a highlight payload that (when it carries
objects) re-frames and flies the camera to them. If the turn's **last** action was a camera
command (`fly_to` / `camera_zoom` / `camera_view` / `camera_look`), that final fly would undo
the deliberate camera pose — so the web-UI tracks a per-turn flag: camera tools set it, a new
`run_query` result resets it (a fresh result list is again what the answer is about). When the
flag is still set at the end of the turn, the highlight payload is sent without buildings and
centroid: the viewer keeps the last camera pose, while the scratchpad table stays in sync.

The whole round-trip is short (a screenshot is a single `render()` + `canvas.toDataURL()`), so the
agent feels responsive — there is **no "screenshot sent, please continue"** two-step.

### Image bytes never enter the LLM context

This is the key property. The screenshot bytes are sent straight from the browser to the `/api/viz/ack`
endpoint and stored on the server; they **never pass through the web-UI process's message history**.
The model only ever sees a short tool-result line:

```
Screenshot 2 saved: /screenshots/<user>/<turn>-2.jpg (reference it as "Screenshot 2")
```

A ~500 KB image would burn ~130 k tokens of context; the design above keeps that out entirely. The
image is added to the **displayed** message (and the PDF) after the model finishes; the tiny markdown
is what stays in history, so it can even re-enter context on a follow-up turn without cost.

## Enable it

Nothing to switch on: the tools are available whenever `ENABLE_VIZ=true` (the same viewer
that powers highlighting and the flood scene). See [option3-docker-fullstack.md](option3-docker-fullstack.md).

### Configuration (all optional)

In `production/.env`:

```
# Where captured JPEGs are stored on the server (served read-only at /screenshots/...).
# Defaults to <DATA_DIR>/screenshots. Files are deleted 24 h after capture.
CITYDB_SCREENSHOT_DIR=/data/screenshots

# How long (seconds) the camera tools / capture wait for the viewer before timing out.
# Default 30.
VIZ_COMMAND_TIMEOUT_S=30
```

The per-turn command queue itself expires any command older than 5 minutes, so a stale command is
never executed on a new import.

## Edge cases

- **Viewer not active / not imported yet** → both tools return a clear error telling the model to
  import data first (or that the tab is closed/hidden). The agent surfaces that instead of a
  phantom screenshot.
- **Tab hidden or closed** → the Cesium canvas doesn't render (or the ack never comes), so the
  command times out and the tool reports it.
- **`fly_to` on missing / non-tileable ids** → the tool reports exactly which ids weren't found or
  have no geometry (same resolution logic as highlighting). `camera_view` with `objectids`
  resolves the same way and reports the same error.
- **`camera_look` needs coordinates the model must find** → the tool description carries the
  exact `run_query` recipe (envelope transformed to SRID 4979 for geodetic WGS84
  lat/long/height, e.g. `ST_ZMax(ST_Transform(e,4979))` for a roof's high point), so the model
  queries the coordinates first, then calls `camera_look`.
- **Capture failure / empty canvas** → the bridge re-tries `render()` once and reports the error;
  no image is attached.
- **Any camera command throws in the viewer** → the bridge acks the failure with a message
  (e.g. `"viewer command failed: …"`) so the waiting tool gets a clear error instead of a 30 s
  timeout.

## Files

- `production/webui/viz_commands.py` — the per-user command queue (enqueue / wait / ack);
  `CMD_FLY` / `CMD_ZOOM` / `CMD_VIEW` / `CMD_LOOK` / `CMD_SCREENSHOT`.
- `production/webmap-overlay/screenshot-bridge.js` — viewer-side camera (fly / zoom / view /
  look) + capture, injected into the vendored client via the Dockerfile (next to
  `highlight-bridge.js`).
- `production/webui/app.py` — the five extra tools, the `/api/viz/commands` + `/api/viz/ack`
  endpoints, the `/screenshots/` static mount, the polling JS loop, and the answer-time image
  append + print CSS.
- `src/citydb_mcp/tools/highlight.py` — `resolve_highlight_targets` / `get_focus_positions`
  (reused for the fly-to target and the pedestrian ground level).
- `production/webui/llm_utils.py` — `build_camera_target` / `_add_base_m` (target + ground
  level for the camera tools).

This is **v1** of the idea described in
[idea-for-future-viewer-screenshot.md](idea-for-future-viewer-screenshot.md). Not yet included
(follow-ups there): multiple screenshot grids, and server-side capture.
