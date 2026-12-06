# Viewer screenshots (fly_to + capture_viewer_screenshot)

The agent can **drive the 3D camera** and **capture a screenshot** of what the viewer shows. Two
extra chat tools are offered (only when the viewer is enabled):

- **`fly_to(objectids)`** — flies the camera to the given feature(s) (by GML objectid) and waits
  until it has arrived.
- **`capture_viewer_screenshot()`** — captures the current viewer view as a JPEG. No parameters:
  it captures exactly what the viewer shows now. You position the camera first with `fly_to`.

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

1. The agent calls `fly_to` / `capture_viewer_screenshot` (extra tools in the web-UI process).
2. The tool **enqueues** a command into a per-user in-memory queue
   (`production/webui/viz_commands.py`) and **blocks** until the viewer acks it (default 30 s).
3. A small JS loop in the page (`_vizPollOnce`, every 400 ms) polls
   `GET /api/viz/commands`, forwards the command to the viewer iframe, which runs it
   (`screenshot-bridge.js`) and sends the result back.
4. The parent posts the ack to `POST /api/viz/ack`; for a screenshot the image (a downscaled
   JPEG data-URL) is stored to disk and the tool unblocks.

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

Nothing to switch on: the two tools are available whenever `ENABLE_VIZ=true` (the same viewer
that powers highlighting and the flood scene). See [option3-docker-fullstack.md](option3-docker-fullstack.md).

### Configuration (all optional)

In `production/.env`:

```
# Where captured JPEGs are stored on the server (served read-only at /screenshots/...).
# Defaults to <DATA_DIR>/screenshots. Files are deleted 24 h after capture.
CITYDB_SCREENSHOT_DIR=/data/screenshots

# How long (seconds) fly_to / capture wait for the viewer before timing out. Default 30.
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
  have no geometry (same resolution logic as highlighting).
- **Capture failure / empty canvas** → the bridge re-tries `render()` once and reports the error;
  no image is attached.

## Files

- `production/webui/viz_commands.py` — the per-user command queue (enqueue / wait / ack).
- `production/webmap-overlay/screenshot-bridge.js` — viewer-side fly + capture, injected into the
  vendored client via the Dockerfile (next to `highlight-bridge.js`).
- `production/webui/app.py` — the two extra tools, the `/api/viz/commands` + `/api/viz/ack`
  endpoints, the `/screenshots/` static mount, the polling JS loop, and the answer-time image
  append + print CSS.
- `src/citydb_mcp/tools/highlight.py` — `resolve_highlight_targets` (reused for the fly-to target).

This is **v1** of the idea described in
[idea-for-future-viewer-screenshot.md](idea-for-future-viewer-screenshot.md). Not yet included
(follow-ups there): per-feature camera presets beyond the automatic bounding-sphere fit, multiple
screenshot grids, and server-side capture.
