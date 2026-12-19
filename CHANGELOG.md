# Changelog

All notable changes to the 3DCityDB MCP Server and ChatBot are documented here.
Both components are versioned together. The format is loosely based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/). This file was created
with 1.2.0; the 1.0.x and 1.1.0 entries below were reconstructed from the
published GitHub release notes and the commit history.

## [Unreleased]

### Added
- **Per-user settings persistence.** The settings panel (provider, model,
  thinking level, prompt mode, story / full-lists / reasoning-replay
  toggles, temperature, context size) is now saved per user in the
  browser's localStorage (key `citydb.settings.<user id>`) and restored on
  every page load — different users on the same machine keep separate
  settings, and a user's settings survive browser restarts. If the user
  picked a model without touching the provider selection, the provider is
  inferred server-side from the saved model on the next load. The server-side
  LLM base URLs are recorded alongside the settings (new read-only
  `/api/llm-base-urls` endpoint, URLs only — never keys); if they change in
  the `.env` since the user's last save (e.g. after a stack restart that
  points at another Ollama host) or the saved model is no longer available
  there, an amber warning appears under the status bar pointing out the
  mismatch and the model fallback.
- **`clear_highlight` viewer tool.** When the 3D viewer is enabled
  (`ENABLE_VIZ=true`), the user can now ask the chatbot to clear the current
  highlight (e.g. "clear the highlight" / "Hervorhebung löschen"). The agent
  calls the new `clear_highlight()` tool, which clears only the orange *agent*
  highlight — a user's cyan *selection* in the viewer is left untouched, and
  the viewer's own "Clear selection" button keeps working independently. No
  parameters. (The same mechanism will later back explicit voice commands.)

### Fixed
- **Import failed for files added with the Upload button.** On Docker setups
  that enforce Linux file permissions, importing an uploaded file stopped with
  `java.nio.file.AccessDeniedException`: the upload was stored readable by the
  web UI's user only, while citydb-tool runs as another user. Uploaded files
  are now readable by all users; files uploaded with an earlier version are
  corrected when they are imported.
- **3D tile generation crashed with `No module named 'pygeofilter'`.** The
  `latest` image of citydb-3dtiler had moved to 1.0.0, which lacked two Python
  packages. See *Changed* for the pinned version.
- **Previous highlight wrongly reset by a screenshot- / camera- /
  text-only turn.** The viewer previously inferred "clear the highlight" from
  an *empty* building list in the payload, so any turn that resolved no new
  objects — a screenshot-only answer, a camera-only command, a plain-text
  answer with no resolvable objectids, or saving a scratchpad item — wiped the
  highlight from the previous turn. The highlight payload now carries an
  explicit tri-state `mode`:
  - **`set`** — real objects were resolved this turn: highlight + fly as before.
  - **`keep`** — the current highlight is left untouched (a camera command was
    last, a scratchpad save, a screenshot, or a text-only answer); the payload
    still syncs the scratchpad and any flood scene.
  - **`clear`** — the user explicitly asked to clear it (the new
    `clear_highlight` tool, or "New conversation").
  The same fix is applied to the **live mid-turn scratchpad sync**: saving a
  scratchpad entity no longer clears the current highlight (it used to read the
  empty building list as "clear"). Flood and scratchpad forwarding are unchanged
  across all three modes.
- **Chat input wiped while a turn was still finishing.** Every streaming
  yield of a chat turn sent an empty value for the chat input field, so text
  the user had already typed while reasoning / tool calls / story
  distillation were still running disappeared when the turn's final yields
  were applied. The input is now cleared exactly once — the moment a message
  is submitted — and left untouched for the rest of the turn.
- **FeatureSet transparency ignored in the 3D viewer.** A scratchpad
  featureset stores an `alpha` (opacity) value, and the save/update tools
  report it as applied, but the viewer only read the colour and always
  painted the tiles' features fully opaque (`alpha = 1`). "Show the trees
  in red with 90 % transparency" coloured the trees red but never made
  them translucent. The viewer now applies the stored `alpha` to the
  feature colour (geometry items already did), so featuresets — and the
  flood scene's rendering of them — honour the requested opacity.

### Changed
- **citydb-3dtiler is pinned to 1.0.1** instead of `latest`, so a new upstream
  build can no longer break tile generation unnoticed. The image is downloaded
  once on the next tiling run.
- **Send button stays disabled for the whole turn.** The ➤ send button is
  now grayed out (and non-functional) while a query is being answered —
  including the optional story distillation at the end of the turn — and is
  re-enabled once the answer is fully delivered, or when the user stops the
  turn (or it fails). Typing into the input field remains possible during
  the turn (see the fix above).

## [1.3.0]

### Added
- **Viewer screenshots: `fly_to` + `capture_viewer_screenshot` tools.** When the 3D viewer is
  enabled (`ENABLE_VIZ=true`), the agent can now fly the camera to a feature (`fly_to(objectids)`)
  and capture the current viewer view as a JPEG (`capture_viewer_screenshot()`). Captures are
  appended to the answer as **`Screenshot 1`, `Screenshot 2`, …**, shown in the chat and included
  in the PDF export. The image bytes never enter the LLM context — the model only sees a short
  "Screenshot N saved: <url>" line. A per-user command queue (`viz_commands.py`) bridges the web-UI
  process to the Cesium viewer iframe. Configurable via `CITYDB_SCREENSHOT_DIR` and
  `VIZ_COMMAND_TIMEOUT_S`. See `production/docs/viewer-screenshots.md`.
- **Fine-grained 3D camera control: `camera_zoom` / `camera_view` / `camera_look` tools.** When
  the 3D viewer is enabled, the agent can now steer the camera beyond the automatic `fly_to`
  bounding-sphere fit:
  - `camera_zoom(zoom_m)` — move closer (`> 0`) or farther (`< 0`) along the current line of
    sight; works with *or* without a prior `fly_to` (it hangs off the current/last view target).
  - `camera_view(view | heading/pitch | turn_deg/pitch_deg, objectids?)` — re-frame the target
    with a preset (`north`/`south`/`east`/`west`, `pedestrian` eye-level, `steep`, `top`),
    explicit compass `heading`/`pitch`, or a **relative** `turn_deg` (rotate right/left) /
    `pitch_deg` (look up/down) applied to the current angle.
  - `camera_look(position, look_at)` — place the camera at an explicit 3D point and point it at
    another (e.g. "stand on the tallest roof and look at the second tallest"); the model finds
    the coordinates via `run_query` (SRID 4979 geodetic WGS84).
  All tools keep **roll = 0** (no tilted view), are sequential (each waits until the camera has
  settled — position *and* view angles stable), and update the viewer immediately. See
  `production/docs/viewer-screenshots.md`.
- **Live scratchpad sync to the 3D viewer.** Scratchpad item changes (add / update / remove) are
  now pushed to the viewer as soon as the responsible tool finishes — not only after the final
  answer. Markers placed mid-turn are visible immediately (and a following remove undoes them on
  the spot), so a "place marker → screenshot → remove marker" flow now works end-to-end, with the
  marker actually visible in the screenshot.

### Changed
- **Highlighting no longer waits for the story summary.** The answer is now
  delivered together with the 3D highlight (camera flies off immediately),
  while the optional "how the answer was found" distillation runs after the
  answer is on screen and is delivered as a follow-up log entry — saving the
  whole distillation time (seconds to minutes on local models) before the
  viewer reacts. The **Stop button now stays visible** for as long as that
  distillation is still running (it used to hide as soon as the answer was on
  screen), and is hidden only once every output of the turn — including the
  story summary — has been generated.
- **Consecutive screenshot numbers within a conversation.** `capture_viewer_screenshot`
  now numbers its captures per conversation instead of per answer: the screenshot in a
  second query is "Screenshot 2", not "Screenshot 1" again. The counter restarts at 1 on
  a new session (page reload / new tab) or when the user presses "New conversation".
- **Larger viewer screenshots in the chat.** Screenshot images now fill the
  message width (capped at 760 px) instead of Gradio's default ~387 px square
  cap, and keep their aspect ratio. In a narrow chat column they simply scale
  down, so the change is only visible when there is horizontal room.
- **No end-of-turn re-fly after a camera command.** When a turn's last action
  is a camera tool (`fly_to` / `camera_zoom` / `camera_view` / `camera_look`),
  the usual end-of-turn highlight no longer re-flies the camera to the answer's
  objects — that would undo the deliberate camera pose. A per-turn flag is set by
  any camera tool and reset by a new `run_query` result (a fresh list is again
  what to focus on); if still set when the answer is delivered, the highlight
  payload is sent without buildings/centroid, so the viewer keeps the last camera
  pose while the scratchpad table stays in sync. Pure query turns are unaffected.

### Fixed
- **`fly_to` "camera did not settle in time" errors.** Settle detection in the
  viewer bridge is now position-based (samples the camera position every frame
  and waits for it to hold still) instead of relying on Cesium's `moveEnd`
  event, which is swallowed when another camera animation (e.g. the scratchpad
  auto-focus after saving a group) interrupts the flight.
- **`camera_look` facing the wrong way (180°).** `doLook` called
  `headingPitchFrom(target, fromLLA)` — with the two arguments swapped — so the
  camera was oriented from the look-at point back toward its own position,
  i.e. facing directly away from the requested target. It now calls
  `headingPitchFrom(fromLLA, target)`, so "stand on X and look at Y" points the
  camera at Y as intended.
- **`camera_zoom` re-orienting the view toward a stale target.** `doZoom` used
  `resolveTarget()`, which returns the *remembered* view target (`lastTarget`)
  when one exists. When the most recent camera move was the **scratchpad
  auto-focus** (saving a marker / hull / coloured building) or a **manual**
  pan, `lastTarget` still pointed at whatever an earlier explicit
  `fly_to` / `camera_view` / `camera_look` had framed — so a subsequent
  "zoom 15 m out" re-aimed the camera toward that stale building, looking
  like an unwanted rotation instead of a pure zoom. `doZoom` now always
  derives its target from the **live** camera look point
  (`currentLookPoint()`, the LOS walk), so a zoom scales exactly the view the
  user is currently looking at, never re-orienting it. The remembered target
  is still used by `camera_view` (which re-frames the object under review).
- **Camera pose overridden by scratchpad auto-focus after a camera command.**
  Even after the end-of-turn re-fly suppression, a turn that *saved* scratchpad
  items (markers / a coloured building) still ended zoomed to them instead of
  holding the `camera_look` pose, because the scratchpad bridge auto-flies to
  every entry in `scratchpad.focus` on *each* sync — both the live mid-turn push
  and the end-of-turn highlight. When the turn's last action was a camera
  command, both syncs now send an empty `focus` (the items are still drawn;
  only the auto-fly is skipped), so the deliberate camera pose is preserved.
- **`camera_zoom` drifting the view direction without a prior `fly_to`.**
  When no view target was remembered (e.g. the user scrolled manually), the
  fallback target was synthesized by projecting the look direction only the
  camera's altitude onto the ground — a distance that undercounts the true
  line of sight at steep angles (at pitch −α it is altitude/sin α, not
  altitude). The bridge now walks the look direction in 5 m steps until it
  descends to the tileset base height, so the derived distance matches the
  actual view direction and a following `camera_zoom` moves along the exact
  same line.
- **`capture_viewer_screenshot` / `fly_to` shown as errors in the Agent
  activity log.** Both tools now return structured JSON results like all other
  tools, so successful calls no longer get parsed as errors by the log.
- **Duplicate screenshots in the answer.** The model was sometimes instructed
  (tool description + system prompt RULE 8) not to write its own screenshot
  markdown, and the server now strips a model-written copy of the screenshot
  before appending the canonical one.

## [1.2.2]

### Changed
- Gradio web UI default port back to `7860` (was `7811` since 1.2.1;
  `GRADIO_PORT` still overrides).
- Default thinking level is `medium` for both the Ollama and the OpenAI
  provider (`high`/`max` break tool calling on small local models).
- Web UI refinements: the Settings collapse button sits on the "Settings"
  heading row (no wasted row), the "Scratchpad items" heading, the context
  bar next to "New conversation", a settings-collapse tab in the menu line,
  and an emoji rendering fix.
- Query-grain prompt rules (stop double-counting features with multiple
  addresses): RULE 0 asks for one row per feature on list questions
  (`GROUP BY f.objectid`, `array_agg` for multi-valued attributes; grouping
  by street also groups by city), RULE 1c treats a repeated objectid across
  rows as a query-grain error, and Pattern 9 is included only when the
  database actually contains addresses. The synthesized "buildings in
  street" example is fixed (it used a 1:N join without `GROUP BY`).
- Scratchpad 3D lines are drawn as plain polylines instead of Cesium
  `polylineVolume` pipes (the pipes crashed the viewer on purely vertical
  segments); `size_m` no longer applies to lines.
- Scene labels in the 3D viewer are drawn only for non-empty saved labels
  (the item list still shows the name).
- Scratchpad class `Surface3D` renamed to `CompositeSurface3D`; the
  `save_to_scratchpad` tool now distinguishes a connected 3D surface
  (`CompositeSurface3D`) from disjoint flat 3D polygons (`MultiPolygon3D`).
- Scratchpad prompt: the `[SCRATCHPAD]` block in the system prompt is short
  (3,307 -> about 860 characters) and says first when to use the tools (the
  user explicitly asks to create, draw, save, keep, mark or pin something, or
  to manage saved items) and when not: questions that find, list, count,
  compare or "show me" data are answered with `run_query` only. The how-to
  (columns, classes, boxes, heights, opacity) moved into the tool
  descriptions, which also start with the rule; the example that saved "tall
  buildings" (an ordinary question) is gone.
- Anti-hallucination rules for the chat: the `[SCRATCHPAD]` block gains a
  REPORT rule (an item may be described as saved/changed/deleted only after
  a scratchpad tool confirmed it in this turn), and the tool-use discipline
  now covers all side-effect claims (saved, changed, deleted, shown/hidden,
  queried) — a plan or a quoted tool schema is not a result.
- Wording: the `CG_3DAlphaWrapping` prompt line now says it creates a 3D
  polyhedral surface and that `relative_alpha` tightens the wrap.
- Bumped the MCP server, ChatBot and PyPI library version from 1.2.1 to
  1.2.2.

## [1.2.1]

### Security
- **HTTP/SSE transport requires authentication.** `3dcitydb-mcp-sse` now
  requires `Authorization: Bearer <token>` on `/mcp`, `/sse` and `/messages/`
  (`/health` stays open). The token is read from `CITYDB_MCP_AUTH_TOKEN`.
  Without it, the server only runs unauthenticated on a loopback address; on
  any other bind address it generates a token on first start, stores it in
  `mcp_auth_token` (mode 0600; `/app/data` in Docker, otherwise the user's
  config directory, or `CITYDB_MCP_AUTH_TOKEN_FILE`) and enforces it.
- **Safe defaults.** `--host` defaults to `127.0.0.1` (was `0.0.0.0`). The
  fullstack compose file publishes the MCP port on `127.0.0.1` only.
- **DNS-rebinding protection** for both HTTP transports: `Host` and `Origin`
  are checked; `localhost`, `127.0.0.1` and `[::1]` are accepted on any port,
  `CITYDB_MCP_ALLOWED_HOSTS` adds names.
- **No user impersonation over HTTP.** The HTTP server ignores the
  client-supplied `_ctx` session context, so HTTP clients use the shared
  `CITYDB_SCRATCHPAD_MCP_USER` scratchpad identity. The web UI (stdio) is
  unchanged.
- `/health` no longer returns database error details.
- Limits: `CITYDB_MCP_MAX_CONNECTIONS` (default 32) for the HTTP server and a
  per-statement `statement_timeout` (`CITYDB_STATEMENT_TIMEOUT_MS`, default
  600000 ms = 10 minutes, `0` disables) on every database connection.
- New `SECURITY.md` on reporting vulnerabilities privately.

### Added
- `save_to_scratchpad` can create **several items in one call**: an
  `item_name` column makes one item per value (e.g. one group per energy
  class, one marker per building), each with its own label and colour
  (`label` / `color` columns).
- Scratchpad **export and import** in the 3D viewer's item list (two icon
  buttons): export downloads all of the user's items as a JSON file that names
  the generator, the MCP server and chatbot versions and the export date and
  time (UTC); import adds the items of such a file (same names are replaced).
  The file is checked as untrusted input.

### Changed
- **Default ports moved off commonly used ones:** MCP HTTP/SSE server
  `8080` → `8811` (`--port`, `MCP_SSE_PORT`), Gradio web UI `7860` → `7811`
  (`GRADIO_PORT`). The compose files take both ports from these variables.
  Update your `.mcp.json` / client configuration and bookmarks.
- `.mcp.json` points at `http://localhost:8811/mcp/` and sends
  `Authorization: Bearer ${CITYDB_MCP_AUTH_TOKEN}`.
- Minimum `mcp` version raised to 1.10 (`mcp.server.transport_security`).
- Bumped the MCP server and ChatBot version from 1.2.0 to 1.2.1.
- The viewer's item list is English only ("My items"; it was German in
  German-language browsers) and stays visible when empty.
- The settings column is a sidebar that is closed by default (toggle at the
  left edge), so the chat and the 3D viewer get the whole width. "New
  conversation" and the context-window bar moved below the chat input.
- The viewer's selection panel opens from a pointer icon in the top-right
  toolbar (teal while selecting, with the number of selected features) instead
  of sitting bottom-left over the clock and timeline.

### Fixed
- "Load / Refresh prompt" shows the whole system message the model gets,
  including the scratchpad and flood-scene blocks (they were missing there and
  in the prompt sizes shown after a rebuild and in "Clear chat").
- A configured Ollama (`OLLAMA_BASE_URL`) stays the default provider when the
  server does not answer at startup (e.g. while it loads a model); the UI no
  longer falls back to anthropic with "No LLM provider configured".
- The context-window bar follows a change of provider, model or context size
  at once (it kept the previous provider's limit until the next turn).
- `save_to_scratchpad` takes `alpha` (opacity, e.g. 0.7 for 30 % transparency);
  it used to be dropped without a word, so the item kept 0.8 while the answer
  said otherwise. Unknown tool arguments are now an error, a `Polygon2D` on a
  one-part `MULTIPOLYGON` (an alpha shape) is stored as `MultiPolygon2D`
  instead of being refused, and a save reports the stored colour and opacity.
- The database prompt lists the 2D alpha shape (`CG_OptimalAlphaShape`) and
  `CG_3DConvexHull`; `CG_3DAlphaWrapping` and extruding an area are probed at
  startup and replaced by a workaround note where this PostGIS cannot run them. The note
  says that only the 3D wrapping is missing, the 2D alpha shape works.
- Context window of Ollama models: the model family's `<family>.context_length`
  is read (e.g. `gptoss.context_length`; only `llama.` / `general.` were), and
  Ollama models in OpenAI mode use the server's context (the size the model is
  loaded with, else its maximum) instead of a fixed 200,000.

## [1.2.0]

### Added
- **Spatial scratchpad** — a per-user "staging area" the chatbot fills with
  saved, reusable results: *featuresets* (named sets of buildings) and
  *geometries* (pins, points, lines, draped 2D areas, extruded 3D solids,
  convex hulls) with per-item name, colour, opacity and 2D/3D class. Managed
  through four new MCP tools (`save_to_scratchpad`, `update_scratchpad_item`,
  `scratchpad_action`, `list_scratchpad`) and a per-user `my_scratchpad` SQL
  view, isolated by a read-only database role and a `security_barrier` view.
  Saved items are shown in the 3D viewer (bottom-right "My items" list) and can
  be shown, hidden, re-styled, re-flown-to and deleted; every change is written
  to a JSONL audit log. Opt-in via `CITYDB_SCRATCHPAD=true`.
  See `production/docs/scratchpad.md`.
- **Session layer** — per-user identity (a uuid in the browser's
  `localStorage`, no login), per-tab Stop, and parallel chat turns, replacing
  the previous process-wide globals. A sanitized user context is passed to MCP
  tool calls (`_ctx`) and is the basis for the scratchpad's per-user isolation.
  Opt-in concurrency via `WEBUI_CONCURRENCY`. See
  `production/docs/session-layer.md`.
- **Flood scene** — a "bathtub" flood visualization in the 3D viewer, triggered
  by a `flood_level_m` column in a query result: a water surface is drawn at
  that height and every building is coloured red (flooded), green (protected by
  a `protection_m` barrier) or grey (dry), with a level slider, gauge and
  warning levels. Works with any model, including local Ollama. Opt-in via
  `FLOOD_SCENE=true`. See `production/docs/flood-scene.md`.
- **"Show every row in result tables" chat setting** — toggle (default on) to
  control whether long query results list every row or show a few example rows
  plus a collapsible CSV/JSON attachment.
- **README** — split the Features section into *MCP Server* and *ChatBot*
  features; added dedicated sections advertising the scratchpad and flood
  scene; extended the coordinate-reference-system table with Dimensionality and
  Units-of-measure columns plus Japanese PLATEAU (EPSG:6697), Dutch
  (EPSG:7415) and US survey-foot (EPSG:32614) entries.

### Changed
- Bumped the MCP server and ChatBot version from 1.1.0 to 1.2.0.

## [1.1.0]

### Added
- **LLM benchmarking tool suite** — a new, reusable suite for repeatable
  multi-LLM evaluation of the chatbot:
  - **Benchmark runner** — run a set of queries (with ground-truth answers)
    from a `questions.csv` against multiple LLMs (OpenAI, Anthropic, Ollama)
    configured in a `models.csv`; each query is repeated N times and results
    are written to a CSV for comparison. Lines starting with `#` in the CSVs
    are skipped (line numbers are still counted).
  - **CLI chatbot** (`3dcitydb-chat`) — behaves exactly like the WebGUI
    chatbot (OpenAI / Anthropic / Ollama, distilled context summaries,
    optional reasoning steps, temperature, thinking mode, prompt mode, and live
    context-size monitoring with capping) and shares its chat runtime with the
    WebGUI, so improvements apply to both.
  - **Grading web app** — grade benchmark results in the browser
    (correctness, completeness, relevance, clarity, language conformity +
    comments), edit ground-truth answers, and jump between results
    (Previous / Next, ±20, next ungraded).
  - **Answer-story column** — benchmark result CSVs gain a column with the
    distilled "how the answer was found" story (or a note when the answer came
    from context / built-in knowledge).
  - Documentation in `production/docs/benchmarking.md`, including how to run
    benchmarks and the grading app in Docker.
- **Shared chat runtime** extracted between the WebGUI and the new CLI, keeping
  their behaviour in lockstep.

### Changed
- Bumped the MCP server and ChatBot version from 1.0.1 to 1.1.0.

## [1.0.1]

Patch release fixing the HTTP/SSE deployment for modern MCP clients.

### Added
- **Streamable HTTP transport** — a new endpoint `http://your-server:8080/mcp`
  for modern MCP clients (e.g. VS Code), served by the same MCP server as the
  existing `/sse` endpoint. Both run in the same process; `/sse` and `/health`
  are unchanged.

### Fixed
- **405 Method Not Allowed for modern MCP clients** — modern clients speak the
  Streamable HTTP transport (they POST to the configured URL and only fall back
  to SSE on a 404). The 1.0.0 SSE server only accepted GET on `/sse`, so such
  clients got `405` and never connected. Point a modern client at
  `http://localhost:8080/mcp/`.

### Changed
- Bumped the MCP server and ChatBot version from 1.0.0 to 1.0.1.

No breaking changes; stdio and Gradio-UI deployments are unaffected.

## [1.0.0]

The headline feature: a **3D viewer for the Chat Assistant** (new deployment
option 3b).

### Added
- **Deployment option 3b — Fullstack + 3D viewer.** Layering
  `docker-compose.fullstack.viz.yml` on top of the fullstack stack embeds the
  3DCityDB Web Map Client (Cesium) into the Chat tab. The model is streamed as
  3D Tiles generated on demand by a `citydb-3dtiler` container.
- **Answer highlighting** — features listed in an answer are highlighted in 3D
  and the camera flies to them.
- **Viewer-to-chat selection** — toggle selection mode, click features (with a
  panel to pick the right level: a wall, its building, its siblings), and the
  chatbot receives the selection as a `[VIEWER SELECTION]` context block so
  questions can say "these buildings" / "die ausgewählten Objekte".
- **New MCP tools for the viewer** (offered only when `ENABLE_VIZ=true`):
  `resolve_highlight_targets`, `get_feature_tree`, and `describe_selection`.
- **Viewer configuration** via `VIEWER_TERRAIN_*` and `VIEWER_WMS_*`
  environment variables (defaults: basemap.de DGM5 terrain + WMS base map).

### Changed
- **WebUI:** live progress for system-prompt re-assembly (per-step progress
  streamed, button disabled while running, scroll preserved); the post-import
  prompt rebuild is deferred and offered via a popup; the MCP Inspector now
  reads the live server self-description and tool list from the running MCP
  server instead of hard-coding them.
- **MCP server:** `assemble_prompt` and `run_query` are listed first in
  `list_tools()` so clients present the two primary tools up top.
- Bumped the MCP server, Python package, and Chat Assistant to **1.0.0**.

### Fixed
- **Firefox 3D viewer crash** — starting the Cesium viewer while its iframe is
  hidden (e.g. right after an import) broke the render loop in Firefox. The
  viewer now starts — and tile reloads — only once the viewer tab is visible.
- Stale highlights / camera no longer survive a tile reload; the start-view
  zoom uses `zoomToStartPosition`.
