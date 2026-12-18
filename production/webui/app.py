"""Gradio chat UI for citydb-mcp."""

import json
import os
import re
import shutil
import threading
import time
from pathlib import Path
from datetime import datetime
from typing import Generator

# ── gradio_client boolean-schema fix ──────────────────────────────────────────
try:
    import gradio_client.utils as _gcu

    _orig_json_schema = _gcu._json_schema_to_python_type
    def _patched_json_schema(schema, defs=None):
        if isinstance(schema, bool):
            return "bool"
        return _orig_json_schema(schema, defs)
    _gcu._json_schema_to_python_type = _patched_json_schema

    _orig_get_type = _gcu.get_type
    def _patched_get_type(schema):
        if isinstance(schema, bool):
            return "bool"
        return _orig_get_type(schema)
    _gcu.get_type = _patched_get_type
except Exception as _e:
    print(f"Warning: could not patch gradio_client: {_e}")
# ──────────────────────────────────────────────────────────────────────────────

from dotenv import load_dotenv
load_dotenv(override=False)

import gradio as gr

from webui import __version__ as CHATBOT_VERSION
from webui.llm_utils import (
    ANTHROPIC_MODELS, OPENAI_MODELS,
    detect_default_provider, models_for_provider,
    get_ollama_models, get_openai_ollama_models,
    _rows_to_markdown_table,
    extract_highlight_payload, fallback_regex_extract, build_highlight_payload,
    extract_flood_scene, build_flood_payload,
    scratchpad_enabled, note_scratch_result, build_scratchpad_payload,
    scratchpad_tool_specs, format_full_result,
    _get_provider_ctx_limit, _estimate_tokens, _log_context_usage,
    _ollama_reachable, current_base_urls, build_settings_warning,
)
from webui.chat_runtime import (
    ChatTurnSettings,
    build_reasoning_transcript as _build_reasoning_transcript,
    build_tool_cache as _build_tool_cache,
    cache_is_fresh as _cache_is_fresh,
    format_tool_cache_note as _format_tool_cache_note,
    resolve_compact as _resolve_compact,
    summarize_story_ollama as _runtime_summarize_story_ollama,
    summarize_story_openai as _runtime_summarize_story_openai,
    prepare_chat_turn,
    stream_chat_turn,
    system_message_content as _system_message_content,
)
from webui.model_profiles import profile_for_model
from webui.session import (
    begin_turn, end_turn, stop_session, register_user, forget_session,
    touch_user, start_purge_timer, register_purge_hook, user_for,
    next_shot_number, undo_shot_number, reset_shot_counter,
)
from webui.mcp_client import (
    assemble_system_prompt_sync, run_tool_sync, list_tools_sync,
    get_server_instructions_sync,
)
import tempfile
from collections import deque

_LOCAL_PROVIDERS = ("ollama",)


def _history_with_duration(history: list, started: float) -> list:
  """Return a display-only history copy with the elapsed time appended."""
  display_history = [row[:] for row in history]
  if display_history and len(display_history[-1]) > 1:
    elapsed = time.perf_counter() - started
    display_history[-1][1] = (
      f"{display_history[-1][1]}\n\n"
      f"*Time to answer the question {elapsed:.3f} seconds*"
    )
  return display_history

_MAX_SELECTION_FEATURES = 200  # matches citydb_mcp.tools.highlight.MAX_OBJECTIDS


def _on_selection_sink(raw: str):
  """Parse the viewer's postMessage payload into a clean selection state.

  `raw` is untrusted browser input (relayed verbatim from select-bridge.js
  through the hidden textbox) — reject anything that doesn't match the
  expected shape instead of trusting it.
  """
  try:
    data = json.loads(raw) if raw else {}
  except (TypeError, ValueError):
    data = {}
  if not isinstance(data, dict):
    data = {}

  features = []
  for f in data.get("features") or []:
    if not isinstance(f, dict):
      continue
    oid = f.get("objectid")
    if not oid:
      continue
    classname = f.get("classname")
    features.append({
      "objectid": str(oid)[:200],
      "classname": str(classname)[:100] if classname else None,
    })
  features = features[:_MAX_SELECTION_FEATURES]

  badge = ""
  if features:
    # Which features, not just how many — a bare count doesn't say whether
    # this is one building or several once there's more than one selected.
    _max_shown = 6
    parts = [
      (f["classname"] + " " if f["classname"] else "") + f["objectid"]
      for f in features[:_max_shown]
    ]
    if len(features) > _max_shown:
      parts.append(f"… +{len(features) - _max_shown} more")
    badge = f"🖱 {len(features)} feature" + ("" if len(features) == 1 else "s") + " selected: " + "; ".join(parts)
  return {"features": features, "count": len(features)}, badge


_CTX_OPTIONS = ["8K (8,192)", "32K (32,768)",  "64K (65,536)","128K (131,072)", "256K (262,144)"]
_CTX_VALUES = {"8K (8,192)": 8192, "32K (32,768)": 32768, "64K (65,536)": 65536, "128K (131,072)": 131072, "256K (262,144)": 262144}
_CTX_DEFAULT = "128K (131,072)"

VARIANT = os.environ.get("CITYDB_MCP_VARIANT", "byod")
ENABLE_VIZ = os.environ.get("ENABLE_VIZ", "false").lower() == "true"

# The 3DCityDB Web Map Client is served at /webmap (WEBMAP_DIR, baked into the
# image — see production/docker/Dockerfile) and shown in an iframe next to the
# chat.
#
# Default terrain (auto-load-terrain.js) and base map (auto-load-basemap.js)
# are read from these env vars, defaulting to Germany-wide, freely licensed
# sources (basemap.de) — applied unconditionally, not just for one region's
# SRID. Set the *_URL to "" to disable a layer, or override all of these in
# .env for another country (see .env.example).
_TERRAIN_URL = os.environ.get("VIEWER_TERRAIN_URL", "https://web3d.basemap.de/cesium/dgm5-mesh/")
_TERRAIN_NAME = os.environ.get("VIEWER_TERRAIN_NAME", "DGM5 (basemap.de)")
_TERRAIN_TOOLTIP = os.environ.get("VIEWER_TERRAIN_TOOLTIP", "basemap.de - DGM5 (Germany)")

_WMS_URL = os.environ.get("VIEWER_WMS_URL", "https://sgx.geodatenzentrum.de/wms_basemapde?")
_WMS_LAYER = os.environ.get("VIEWER_WMS_LAYER", "de_basemapde_web_raster_farbe")
_WMS_NAME = os.environ.get("VIEWER_WMS_NAME", "WMS basemap.de")
_WMS_TOOLTIP = os.environ.get("VIEWER_WMS_TOOLTIP", "(C) basemap.de")
# basemap.de's WMS sends Access-Control-Allow-Origin: *, so no proxy is needed
# by default; this image does not ship the vendored client's own /proxy/
# endpoint. Only set this for a WMS that needs one.
_WMS_PROXY_URL = os.environ.get("VIEWER_WMS_PROXY_URL", "")

_WEBMAP_SRC = "/webmap/3dwebclient/index.html"
_webmap_params: dict = {}
if _TERRAIN_URL.strip():
    _webmap_params.update({
        "terrain_url": _TERRAIN_URL,
        "terrain_name": _TERRAIN_NAME,
        "terrain_tooltip": _TERRAIN_TOOLTIP,
    })
if _WMS_URL.strip() and _WMS_LAYER.strip():
    _webmap_params.update({
        "wms_url": _WMS_URL,
        "wms_layer": _WMS_LAYER,
        "wms_name": _WMS_NAME,
        "wms_tooltip": _WMS_TOOLTIP,
        "wms_proxy_url": _WMS_PROXY_URL,
    })
if _webmap_params:
    from urllib.parse import urlencode as _urlencode
    _WEBMAP_SRC += "?" + _urlencode(_webmap_params)

def _format_selection_note(features: list[dict]) -> str:
    """Render the viewer's current selection as a system-side scoping hint.

    `features` is the [{"objectid", "classname"}, ...] list from
    `selection_state` (already sanitized by `_on_selection_sink`).
    """
    truncated = len(features) > _MAX_SELECTION_FEATURES
    shown = features[:_MAX_SELECTION_FEATURES]
    lines = "\n".join(
        f["objectid"] + ("  " + f["classname"] if f.get("classname") else "")
        for f in shown
    )
    trunc_note = (
        f"\n(truncated to the first {_MAX_SELECTION_FEATURES} of {len(features)} selected features)"
        if truncated else ""
    )
    ids_literal = ", ".join(f"'{f['objectid']}'" for f in shown)
    return (
        f"[VIEWER SELECTION — {len(shown)} feature(s) the user has selected in the 3D view]\n"
        f"{lines}{trunc_note}\n\n"
        "When the user writes \"these\", \"the selected ones\", \"diese Gebäude\" or "
        "anything else demonstrative, they mean exactly these features and no "
        "others. Scope your SQL with  WHERE f.objectid IN (" + ids_literal + ")  "
        "and never widen beyond this list. If the user's question is clearly "
        "about the whole dataset instead, answer globally but say in one "
        "sentence that the selection was not applied."
    )


# ── System prompt cache (supports compact mode) ────────────────────────────────
_system_prompt_cache: dict = {}
_sp_lock = threading.Lock()


def _get_system_prompt(compact: bool = False, force_refresh: bool = False,
                       progress_path: str | None = None) -> str:
    cache_key = "compact" if compact else "full"
    with _sp_lock:
        if cache_key not in _system_prompt_cache:
            try:
                _system_prompt_cache[cache_key] = assemble_system_prompt_sync(
                    include_query_agent_extras=True,
                    compact=compact,
                    force_refresh=force_refresh,
                    progress_path=progress_path,
                )
                size = len(_system_prompt_cache[cache_key])
                print(f"[prompt] compact={compact}, size={size} chars", flush=True)
            except Exception as exc:
                _system_prompt_cache[cache_key] = (
                    f"[Warning: could not assemble system prompt: {exc}]"
                )
        return _system_prompt_cache[cache_key]


def _refresh_system_prompt() -> None:
    with _sp_lock:
        _system_prompt_cache.clear()
    # The DB just changed (e.g. after an import) — force the server to bypass
    # its own cache and rebuild from scratch.
    _get_system_prompt(compact=False, force_refresh=True)


_MAX_PROGRESS_LINES = 30
_REASSEMBLE_BTN_LABEL = (
    "Re-assemble system prompt (can take a while depending on DB size)"
)

# Set after a successful import (fullstack mode): the DB changed, so the
# cached system prompt no longer reflects it. We deliberately do NOT rebuild
# right away — the user may still import more files. Instead, switching to
# the Chat or System Prompt tab offers the rebuild via a popup (see build_ui).
_prompt_stale = False


# Stale-prompt popup helpers (module level so they may touch the global flag
# — nested functions inside build_ui cannot, since it would shadow the
# module global with a local name).
#
# The popup is a top-level gr.Column (NOT a tab, NOT a gr.HTML iframe —
# gr.HTML renders into an iframe and strips <script> tags, so a fixed
# overlay there would be clipped and its buttons unreachable). The column
# is styled as a full-page fixed overlay via the head= CSS on gr.Blocks
# (elem_id #stale-prompt-modal); the buttons are real Gradio buttons, so
# their .click handlers fire natively. "Not now" just hides the modal;
# "Yes" triggers the very same re-assembly stream as the button on the
# System Prompt tab (its small js hook only switches to that tab so the
# live progress is visible).
_STALE_PROMPT_MODAL_HTML = """<p style="font-size:1.05rem;font-weight:600;margin:0 0 10px">🔄 System prompt is out of date</p>
<p style="font-size:.9rem;line-height:1.45;margin:0 0 18px">The database was just changed by an import, so the cached system prompt no longer matches it — the agent would answer from a stale knowledge base. Re-assemble the prompt now? (This can take a while depending on the database size; the run is shown in the System Prompt tab.)</p>"""


def _offer_stale_popup_clear():
    """Tab-select handler (Chat *and* System Prompt): show the popup once
    and consume the stale flag.

    Consume (not keep) the flag so the offer appears exactly once per
    import run — the first tab switch after an import. "Not now" hides the
    modal (its button's .click handler sets visible=False); the flag is
    already False, so no further tab switch re-triggers the popup. If the
    user picks "Yes", its own .click handler starts the re-assembly
    stream (same generator as the Re-assemble button) and switches to the
    System Prompt tab via a small js hook.
    """
    global _prompt_stale
    if not _prompt_stale:
        return gr.update(visible=False)
    _prompt_stale = False
    return gr.update(visible=True)


def _refresh_system_prompt_stream() -> Generator[tuple, None, None]:
    """Re-assemble the full system prompt, streaming per-step progress.

    Yields a 4-tuple (button, status_text, msg_input, send_btn) on each
    update. Only the button and the status box actually change: the button
    and the chat controls were locked once up front (see the button wiring
    in build_ui) and are re-enabled on the final yield. The chat widgets at
    the top of the page are therefore never re-rendered during the stream —
    re-rendering them on every yield made the browser jump back to the top
    of the page with each new progress line.

    The assembly runs in the MCP server subprocess (a blocking call), so
    progress crosses the process boundary via a side file: the server appends
    one JSON record per step (start, then done) to the file passed through
    ``progress_path``, and this generator tails it. A step's line appears the
    moment it STARTS (so you always see what is currently running) and is
    completed in place when it finishes, e.g.

        Step 1/12: Retrieving database schema (table & column definitions) — finished in 1.2s
        Step 2/12: Retrieving SQL query guidelines — finished in 0.3s
        Step 3/12: Scanning object classes (CityGML hierarchy) —
        ...
        ✅ Rebuild complete — 12 step(s), 48.7s — prompt: 58,312 chars

    The side file is never part of the MCP stdout protocol or the prompt return
    value, so an agent calling the ``assemble_prompt`` tool sees nothing of it.
    """
    global _prompt_stale
    with _sp_lock:
        _system_prompt_cache.clear()
    _prompt_stale = False

    started = time.time()
    lines: deque[str] = deque(maxlen=_MAX_PROGRESS_LINES)
    state: dict = {
        "offset": 0, "error": None, "path": None,
        "started": {},  # step number -> monotonic start time
        "done": set(),  # step numbers whose "done" record was seen
        "max_step": 0, "total": 0,
    }
    stop_evt = threading.Event()

    def _worker():
        try:
            with tempfile.NamedTemporaryFile(
                prefix="citydb-assembly-progress-", suffix=".jsonl",
                delete=False,
            ) as pf:
                p = pf.name
            state["path"] = p  # publish before the assembly can write to it
            try:
                _get_system_prompt(
                    compact=False, force_refresh=True, progress_path=p,
                )
            finally:
                # Signal completion FIRST, then give the main thread a beat
                # to drain the last progress records before the side file is
                # deleted (unlinking before the stop signal could lose the
                # final "done" record in the drain race).
                stop_evt.set()
                time.sleep(0.5)
                try:
                    os.unlink(p)
                except OSError:
                    pass
        except Exception as exc:
            state["error"] = str(exc)
            stop_evt.set()

    t = threading.Thread(target=_worker, daemon=True)
    t.start()

    def _snap() -> tuple:
        # gr.update() no-ops for the locked controls — nothing to re-render.
        return gr.update(), "\n".join(lines), gr.update(), gr.update()

    yield _snap()

    while not stop_evt.wait(0.4):
        p = state["path"]
        if p is not None:
            try:
                if os.path.exists(p) and os.path.getsize(p) > state["offset"]:
                    with open(p, "r", encoding="utf-8") as f:
                        f.seek(state["offset"])
                        chunk = f.read()
                        state["offset"] = f.tell()
                    _parse_progress_records(chunk, state, lines)
            except OSError:
                pass
        yield _snap()

    # Final drain: the last "done" record may land in the same instant as the
    # stop signal — make sure every step line is closed before the summary.
    p = state["path"]
    if p is not None:
        try:
            if os.path.exists(p) and os.path.getsize(p) > state["offset"]:
                with open(p, "r", encoding="utf-8") as f:
                    f.seek(state["offset"])
                    chunk = f.read()
                    state["offset"] = f.tell()
                _parse_progress_records(chunk, state, lines)
        except OSError:
            pass

    if state["error"]:
        lines.append(f"⚠ Error: {state['error']}")
    else:
        elapsed = time.time() - started
        try:
            assembled = _system_prompt_cache.get("full", "")
            size = len(assembled)
            # The LLM actually receives the chat instructions + the assembled
            # prompt + the optional feature blocks (scratchpad, flood scene);
            # show both so the second number matches "Load / Refresh prompt".
            size_note = (
                f" — prompt: {size:,} chars"
                f" (whole system message: "
                f"{len(_system_message_content(assembled)):,} chars)"
                if size else ""
            )
        except Exception:
            size_note = ""
        # This line is only reached on successful completion, so every step
        # reported by the server is done; count from the records' "total"
        # (falling back to the highest step number seen).
        n_done = state["total"] or state["max_step"]
        lines.append(
            f"✅ Rebuild complete — {n_done} step(s), {elapsed:.1f}s{size_note}"
        )
    lines_final = "\n".join(lines)
    yield (
        gr.update(interactive=True, value=_REASSEMBLE_BTN_LABEL),
        lines_final,
        gr.update(interactive=True),
        gr.update(interactive=True),
    )


def _parse_progress_records(chunk: str, state: dict, lines: deque) -> None:
    """Apply JSONL progress records from a freshly read file chunk to `lines`.

    A "start" record immediately appends the step's line (still open, ending
    in " — ") so the status box shows what is running *right now*; the
    matching "done" record completes that line in place with the duration and
    a newline:  Step n/total: Label — finished in Xs
    """
    for raw in chunk.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        n, total = rec.get("step"), rec.get("total")
        label = rec.get("label", "").strip()
        if n is not None and total is not None:
            state["max_step"] = max(state["max_step"], n)
            state["total"] = max(state["total"], total)
        if rec.get("state") == "start":
            state["started"][n] = time.monotonic()
            lines.append(f"Step {n}/{total}: {label} —")
        elif rec.get("state") == "done":
            state["done"].add(n)
            t0 = state["started"].pop(n, None)
            dt = f" in {time.monotonic() - t0:.1f}s" if t0 else ""
            suffix = f" finished{dt}"
            for i in range(len(lines) - 1, -1, -1):
                if lines[i].endswith(" —"):
                    lines[i] += suffix
                    break
            else:  # open line already evicted by the deque cap — append fresh
                lines.append(f"Step {n}/{total}: {label} — finished{dt}")


# ── Status checks ──────────────────────────────────────────────────────────────

def _check_db_status() -> str:
    """Return 'ok', 'empty', or 'unreachable'."""
    import json as _json
    try:
        raw = run_tool_sync("run_query", {"sql": "SELECT COUNT(*) AS n FROM feature"})
        try:
            data = _json.loads(raw)
            if data.get("error"):
                return "unreachable"
            # run_query returns its rows under "results".
            rows = data.get("results") or data.get("preview_rows") or data.get("all_rows") or []
            if rows and int(rows[0].get("n", 1)) == 0:
                return "empty"
        except Exception:
            pass
        return "ok"
    except Exception:
        return "unreachable"


def _check_mcp_status() -> bool:
    try:
        run_tool_sync("get_lod_config", {})
        return True
    except Exception:
        return False


# Cached MCP server version (queried once, on first status-bar render).
_mcp_version_cache: str | None = None


def get_mcp_version() -> str:
    """Retrieve the MCP server version via the get_server_version tool.

    Falls back to the locally installed package version if the server is
    unreachable, so the status bar can always show *something*.
    """
    global _mcp_version_cache
    if _mcp_version_cache is None:
        try:
            _mcp_version_cache = str(run_tool_sync("get_server_version", {})).strip()
        except Exception:
            try:
                import importlib.metadata

                _mcp_version_cache = importlib.metadata.version("3dcitydb-mcp-server")
            except Exception:
                _mcp_version_cache = "unknown"
    return _mcp_version_cache


def _mcp_instructions_markdown() -> str:
    """Render the server's self-introduction text for the top of the MCP Inspector tab.

    The text is read live from the MCP server's ``instructions`` field (the one
    it sends to an AI agent during the initialize handshake), not copied here,
    so it always matches exactly what a client's agent reads.
    """
    try:
        instructions = get_server_instructions_sync()
    except Exception as exc:
        return f"Could not load the server description from the MCP server: {exc}"
    if not instructions:
        return "The MCP server sent no description."
    return instructions


def _mcp_tools_table_markdown() -> str:
    """Render the live MCP tool list as a markdown table for the MCP Inspector tab.

    The rows are read from the server's own list_tools, not from a static
    copy, so the user sees exactly the tools and descriptions an AI agent
    sees — and new/removed tools appear without any code change here.
    """
    try:
        tools = list_tools_sync()
    except Exception as exc:
        return f"Could not load the tool list from the MCP server: {exc}"
    if not tools:
        return "The MCP server returned no tools."
    lines = [
        f"The MCP server exposes {len(tools)} tools to the agent:",
        "",
        "| Tool | Description |",
        "|---|---|",
    ]
    for t in tools:
        desc = " ".join((t["description"] or "(no description)").split()).replace("|", "\\|")
        lines.append(f"| `{t['name']}` | {desc} |")
    return "\n".join(lines)


def _check_provider_status(provider: str, model: str) -> bool:
    if provider == "anthropic":
        return bool(os.environ.get("ANTHROPIC_API_KEY"))
    if provider == "openai":
        return bool(
            os.environ.get("OPENAI_API_KEY")
            or os.environ.get("OPENAI_BASE_URL")
            or os.environ.get("OPENAI_API_BASE")
        )
    if provider == "ollama":
        return _ollama_reachable()
    return False


def _dot(ok: bool) -> str:
    return "🟢" if ok else "🔴"


def _dot_db(status: str) -> str:
    if status == "ok":
        return "🟢"
    if status == "empty":
        return "🟠"
    return "🔴"


_DB_EMPTY_WARNING = (
    '<div style="background:#fff7ed;border:1px solid #fed7aa;border-radius:8px;'
    'padding:10px 14px;margin-bottom:8px;color:#9a3412;font-size:0.87rem;">'
    "⚠️ <strong style='color:#7c2d12;'>The database is empty</strong> — please import CityGML data first, "
    "or click <strong style='color:#7c2d12;'>Refresh assembled prompt</strong> in the MCP Inspector tab "
    "if you are sure the CityGML was already imported."
    "</div>"
)


_IMPORT_FIRST_WARNING = (
    '<div style="background:#fff7ed;border:1px solid #fb923c;border-radius:8px;'
    'padding:12px 16px;margin-bottom:8px;color:#9a3412;font-size:0.92rem;">'
    "📥 <strong style='color:#7c2d12;'>Import a file to start chatting.</strong> The database is empty — "
    "open the <strong style='color:#7c2d12;'>Import</strong> tab, choose a CityGML, CityJSON or IFC file "
    "and click <strong style='color:#7c2d12;'>Import</strong>."
    "</div>"
)


_STAGE_ICONS = {"pending": "○", "running": "⏳", "done": "✓", "error": "✗", "skipped": "–"}
_STAGE_COLORS = {"pending": "#64748b", "running": "#e2e8f0", "done": "#4ade80",
                 "error": "#f87171", "skipped": "#64748b"}


def _progress_html(stages: list[tuple[str, str]], elapsed: float | None = None) -> str:
    """Stage-based progress bar for the importer.

    `stages` is [(label, state)] with state in pending/running/done/error/skipped.
    The bar counts finished stages (a running one counts half) — the tools give
    no finer progress figure — and turns red on the first failed stage.
    """
    if not stages:
        return ""
    total = len(stages)
    finished = sum(1 for _, st in stages if st in ("done", "skipped"))
    running = any(st == "running" for _, st in stages)
    failed = any(st == "error" for _, st in stages)
    pct = round(100 * (finished + (0.5 if running else 0)) / total)
    if failed:
        color, title = "#ef4444", "Failed"
    elif finished == total:
        color, title = "#22c55e", "Done"
    else:
        color, title = "#3b82f6", f"{pct}%"
    clock = ""
    if elapsed is not None:
        clock = f' &nbsp;·&nbsp; {int(elapsed) // 60}:{int(elapsed) % 60:02d}'
    steps = "".join(
        f'<span style="color:{_STAGE_COLORS[st]};white-space:nowrap;">{_STAGE_ICONS[st]} {label}</span>'
        for label, st in stages
    )
    return (
        '<div style="margin:6px 0 10px;">'
        f'<div style="font-size:0.85rem;color:#cbd5e1;margin-bottom:4px;">{title}{clock}</div>'
        '<div style="background:#1e293b;border-radius:6px;height:10px;overflow:hidden;">'
        f'<div style="width:{pct}%;height:100%;background:{color};border-radius:6px;'
        'transition:width 0.4s ease;"></div></div>'
        f'<div style="display:flex;flex-wrap:wrap;gap:6px 18px;margin-top:8px;font-size:0.85rem;">{steps}</div>'
        '</div>'
    )


def _viewer_html(started: bool) -> str:
    """The 3D view's iframe, or a placeholder until there is data to show.

    The web map client is only started once the database has content, so it
    never loads an empty globe (and never asks for tiles that cannot exist yet).

    The iframe's src is DEFERRED (data-src; swapped in by the deferred-start
    gate in _RESIZE_JS once the iframe is actually visible — <script> tags inside gr.HTML are stripped, so the logic must
    live in the page-level JS). Cesium breaks when its container has zero
    size at Viewer-ctor time: the viewer iframe lives in the Chat tab, so
    after an import it is injected while the user is still on the Import tab
    — i.e. hidden. Chrome tolerates starting in a 0x0 container, Firefox
    does not: the Animation widget reads a theme color via getComputedStyle
    on the hidden element, ``Color.fromCssColorString("")`` returns
    undefined and the render loop dies with "An error occurred while
    rendering. Rendering has stopped." / ``this._dataSourceDisplay``.
    Loading only when visible sidesteps that entirely. The post-import tile
    reload (``window.location.reload()`` inside the iframe) is unaffected:
    the src attribute is set before any reload happens.
    """
    if started:
        return (
            f'<iframe id="cesium-iframe" data-src="{_WEBMAP_SRC}" '
            'sandbox="allow-scripts allow-same-origin" '
            'style="width:100%;height:540px;border:none;border-radius:6px;"></iframe>'
        )
    return (
        '<div id="viewer-placeholder" style="height:540px;display:flex;align-items:center;'
        "justify-content:center;text-align:center;padding:24px;border-radius:6px;"
        'border:1px dashed #475569;color:#94a3b8;font-size:0.92rem;">'
        "🗺️ The 3D view starts once the database contains data —<br>"
        "import a file in the Import tab first."
        "</div>"
    )


def _gate_state(db_status: str) -> dict:
    """UI state that depends on whether the database has data yet.

    In the fullstack variant an empty database locks the chat and sends the
    user to the Import tab; in BYOD there is no Import tab, so only the
    existing warning is shown. The 3D view starts only when the database is
    reachable and non-empty.
    """
    locked = VARIANT == "fullstack" and db_status == "empty"
    if db_status == "empty":
        warning = _IMPORT_FIRST_WARNING if VARIANT == "fullstack" else _DB_EMPTY_WARNING
    else:
        warning = ""
    return {
        "locked": locked,
        "warning": warning,
        "go_import": gr.update(visible=locked),
        "msg": gr.update(
            interactive=not locked,
            placeholder="Import a file to start chatting…" if locked else "Ask about your city model…",
        ),
        "send": gr.update(interactive=not locked),
        "viewer": _viewer_html(db_status == "ok"),
    }


def _make_ctx_bar(n_tok: int, ctx_limit: int) -> str:
    """Build the context-window progress-bar HTML shown under the chat input."""
    pct = min((n_tok / ctx_limit * 100) if ctx_limit > 0 else 0, 100)
    if pct <= 50:
        r = int(pct / 50 * 255)
        g = 210
    elif pct <= 80:
        r = 255
        g = int(210 - (pct - 50) / 30 * 160)
    else:
        r = 220
        g = int(50 - (pct - 80) / 20 * 50)
    g = max(0, g)
    bar_color = f"rgb({r},{g},40)"
    warn = " ⚠️" if pct > 80 else ""
    return (
        f'<div style="font-size:0.75rem;color:#94a3b8;padding:2px 0 2px;">Context window{warn}</div>'
        f'<div style="background:#1e293b;border-radius:4px;height:8px;overflow:hidden;margin-bottom:3px;">'
        f'  <div style="width:{pct:.1f}%;height:100%;background:{bar_color};'
        f'border-radius:4px;transition:width 0.4s ease,background 0.4s ease;"></div>'
        f'</div>'
        f'<div style="font-size:0.72rem;color:#64748b;padding-bottom:6px;">'
        f'{n_tok:,}&thinsp;/&thinsp;{ctx_limit:,} tokens ({pct:.0f}%)</div>'
    )


def _log_nav_html(page: int, total: int) -> str:
    if total == 0:
        return '<div style="text-align:center;font-size:0.78rem;color:#94a3b8;padding:2px 0;">—</div>'
    return (
        f'<div style="text-align:center;font-size:0.78rem;color:#94a3b8;padding:2px 0;">'
        f'Query {total - page + 1} / {total}</div>'
    )


def get_status_html(provider: str = "", model: str = "", prompt_mode_label: str = "", db_status: str | None = None) -> str:
    if db_status is None:
        db_status = _check_db_status()
    mcp_ok = _check_mcp_status()
    prov_ok = _check_provider_status(provider, model) if provider else False
    prov_label = f"Provider ({provider})" if provider else "Provider"
    mode_span = f'<span>📄 {prompt_mode_label}</span>' if prompt_mode_label else ""
    return (
        f'<div style="display:flex;gap:16px;font-size:0.85rem;padding:6px 0;">'
        f'<span>{_dot_db(db_status)} DB</span>'
        f'<span>{_dot(mcp_ok)} MCP server</span>'
        f'<span>{_dot(prov_ok)} {prov_label}</span>'
        f'{mode_span}'
        f'</div>'
    )


# ── SQL extraction ─────────────────────────────────────────────────────────────
_SQL_RE = re.compile(r"```sql\n(.*?)```", re.DOTALL | re.IGNORECASE)


def _extract_sql(text: str) -> str:
    matches = _SQL_RE.findall(text)
    return matches[-1].strip() if matches else ""


# ── Chat logic ─────────────────────────────────────────────────────────────────

def _ts() -> str:
    return datetime.now().strftime("%H:%M:%S.%f")[:-3]


def _esc_angle(text: str) -> str:
    """Escape < and > so raw HTML from the model's reasoning (e.g. mermaid
    <<abstract>> stereotypes, --|> arrows) is rendered as literal text by
    gr.Markdown instead of being parsed as (malformed) HTML tags."""
    return text.replace("<", "&lt;").replace(">", "&gt;")


_DISPLAY_MATH_RE = re.compile(r"\$\$")
_INLINE_MATH_RE = re.compile(r"(?<![\\$])\$(?!\$)")
# A longer unclosed tail is more likely a stray "$" (currency) than a formula
# still being typed — show it rather than freezing the bubble.
_MAX_HELD_MATH_CHARS = 1500


def _stream_safe_math(text: str) -> str:
    """Cut a streaming answer before an unclosed $$…$$ / $…$ formula.

    The chatbot re-renders the whole message (KaTeX included) on every
    streamed token; a half-written formula flips between raw TeX and broken
    math on each update, which looks like the app is glitching. Holding the
    tail back until the closing delimiter arrives makes each formula appear
    once, fully rendered. The final (non-streaming) update shows all text.
    """
    cut = None
    display = [m.start() for m in _DISPLAY_MATH_RE.finditer(text)]
    if len(display) % 2:
        cut = display[-1]
    else:
        inline = [m.start() for m in _INLINE_MATH_RE.finditer(text)]
        if len(inline) % 2:
            cut = inline[-1]
    if cut is None or len(text) - cut > _MAX_HELD_MATH_CHARS:
        return text
    return text[:cut]


# How many chat turns may run at the same time (Gradio's default is 1, so two
# users would wait for each other).
_WEBUI_CONCURRENCY = max(1, int(os.environ.get("WEBUI_CONCURRENCY", "4") or 4))

_USER_ID_JS = """
(_) => {
  let id = null;
  try { id = localStorage.getItem("citydb_user_id"); } catch (e) {}
  if (!id) {
    if (window.crypto && typeof crypto.randomUUID === "function") {
      id = crypto.randomUUID();
    } else if (window.crypto && typeof crypto.getRandomValues === "function") {
      const bytes = crypto.getRandomValues(new Uint8Array(16));
      bytes[6] = (bytes[6] & 0x0f) | 0x40;
      bytes[8] = (bytes[8] & 0x3f) | 0x80;
      const hex = Array.prototype.map.call(
        bytes, (b) => ("0" + b.toString(16)).slice(-2)
      ).join("");
      id = hex.slice(0, 8) + "-" + hex.slice(8, 12) + "-" +
        hex.slice(12, 16) + "-" + hex.slice(16, 20) + "-" + hex.slice(20);
    }
    try { if (id) localStorage.setItem("citydb_user_id", id); } catch (e) {}
  }
  return id || "";
}
"""


def _on_register_user(raw_user_id: str, request: gr.Request):
    session_id = getattr(request, "session_hash", None) or "local"
    user_id = register_user(session_id, raw_user_id)
    note = "" if user_id == (raw_user_id or "").strip().lower() else " (new id)"
    print(f"[session] tab {session_id[:8]} -> user {user_id[:8]}{note}", flush=True)
    if ENABLE_VIZ:
        # A returning user gets their saved items back in the viewer.
        return _scratch_state_value(build_scratchpad_payload(user_id))


def _scratch_state_value(payload):
    """Value for the hidden scratch_state textbox; the nonce makes a repeated
    payload (e.g. fly to the same item twice) still count as a change."""
    if payload is None:
        return gr.update()
    return json.dumps({**payload, "t": time.time()}, ensure_ascii=False, default=str)


def _import_notice(report: dict) -> dict:
    """Short text for the viewer's item list after an import."""
    if not report.get("ok"):
        return {"text": "Import failed: " + str(report.get("error") or "unknown error"), "error": True}
    lines = [f"Imported {report.get('imported', 0)} item(s)"
             + (f", {len(report['replaced'])} replaced" if report.get("replaced") else "") + "."]
    skipped = report.get("skipped") or []
    if skipped:
        shown = "; ".join(f"{s.get('name')}: {s.get('reason')}" for s in skipped[:3])
        more = f" (+{len(skipped) - 3} more)" if len(skipped) > 3 else ""
        lines.append(f"Skipped {len(skipped)}: {shown}{more}")
    missing = report.get("objects_not_found") or {}
    if missing:
        lines.append(f"{sum(missing.values())} object id(s) not found in this database "
                     f"({', '.join(missing)}); kept anyway.")
    return {"text": "\n".join(lines), "error": bool(skipped) and not report.get("imported")}


def _on_scratch_export(user_id: str):
    from citydb_mcp.tools import scratchpad

    try:
        data = scratchpad.export_items(user_id, chatbot_version=CHATBOT_VERSION)
    except Exception as exc:
        print(f"[scratchpad] viewer export failed: {exc}", flush=True)
        payload = build_scratchpad_payload(user_id)
        if payload is None:
            return gr.update()
        return _scratch_state_value({**payload, "notice": {"text": f"Export failed: {exc}", "error": True}})
    print(f"[scratchpad] viewer export: {len(data['items'])} item(s)", flush=True)
    payload = build_scratchpad_payload(user_id)
    if payload is None:
        return gr.update()
    filename = time.strftime("scratchpad-%Y-%m-%d-%H%M.json")
    return _scratch_state_value({**payload, "export": {"filename": filename, "data": data},
                                 "notice": {"text": f"Exported {len(data['items'])} item(s) to {filename}."}})


def _on_scratch_import(user_id: str, content):
    from citydb_mcp.tools import scratchpad

    if not isinstance(content, str):
        report = {"ok": False, "error": "no file content"}
    elif len(content.encode("utf-8", errors="replace")) > scratchpad.MAX_IMPORT_BYTES:
        report = {"ok": False, "error": "file too large (max 5 MB)"}
    else:
        report = scratchpad.import_items(user_id, content)
    print(f"[scratchpad] viewer import: ok={report.get('ok')} imported={report.get('imported')} "
          f"replaced={len(report.get('replaced') or [])} skipped={len(report.get('skipped') or [])} "
          f"error={report.get('error')}", flush=True)
    payload = build_scratchpad_payload(user_id)
    if payload is None:
        return gr.update()
    return _scratch_state_value({**payload, "notice": _import_notice(report)})


def _on_scratch_sink(raw: str, request: gr.Request):
    """A click in the viewer's item list (show / hide / delete / goto, export,
    import). `raw` is untrusted browser input; the action runs for this tab's
    user only."""
    from citydb_mcp.tools import scratchpad

    # the import content (max 5 MB) plus a little JSON around it
    if not isinstance(raw, str) or len(raw) > scratchpad.MAX_IMPORT_BYTES * 2 + 4096:
        return gr.update()
    try:
        data = json.loads(raw) if raw else {}
    except (TypeError, ValueError, RecursionError):
        data = {}
    if not isinstance(data, dict):
        return gr.update()
    action, name = data.get("action"), data.get("name")
    if action in ("export", "import"):
        user_id = user_for(getattr(request, "session_hash", None) or "local")
        if action == "export":
            return _on_scratch_export(user_id)
        return _on_scratch_import(user_id, data.get("content"))
    if action not in scratchpad.ACTIONS or not scratchpad.valid_name(name):
        return gr.update()
    user_id = user_for(getattr(request, "session_hash", None) or "local")
    print(f"[scratchpad] viewer {action} {name}: {scratchpad.apply_action(user_id, action, [name])}", flush=True)
    return _scratch_state_value(build_scratchpad_payload(user_id, [name] if action in ("goto", "show") else []))


def _touch_scratchpad(user_id: str) -> None:
    if not scratchpad_enabled():
        return
    try:
        from citydb_mcp.tools import scratchpad
        scratchpad.touch_user(user_id)
    except Exception as exc:
        print(f"[scratchpad] touch failed: {exc}", flush=True)


def _start_scratchpad() -> None:
    """Create table/view/query role once and delete expired users' items."""
    if not scratchpad_enabled():
        return
    from citydb_mcp.tools import scratchpad

    def _provision():
        print(f"[scratchpad] provision: {scratchpad.provision()}", flush=True)

    threading.Thread(target=_provision, name="scratchpad-provision", daemon=True).start()
    register_purge_hook(scratchpad.delete_user)


def _on_unload(request: gr.Request = None):
    session_id = getattr(request, "session_hash", None)
    if session_id:
        forget_session(session_id)


def chat_stream(
    user_message: str,
    history: list,
    provider: str,
    model: str,
    set_temperature: bool,
    temperature: float,
    enable_thinking: bool | str,
    prompt_mode: str,
    num_ctx_label: str,
    log_history: list | None = None,
    tool_cache: dict | None = None,
    reasoning_replay: bool = False,
    add_story: bool = False,
    reasoning_history: list | None = None,
    story_history: list | None = None,
    selection: dict | None = None,
    full_lists: bool = True,
    request: gr.Request = None,
) -> Generator[tuple, None, None]:
    """One chat turn of one browser tab. Binds the turn to the tab's session
    (own Stop flag, user id for tool calls); see webui/session.py."""
    session_id = getattr(request, "session_hash", None) or "local"
    ctx, turn = begin_turn(session_id)
    print(f"[session] turn {ctx.turn_id} user={ctx.user_id[:8]} session={session_id[:8]}", flush=True)
    touch_user(ctx.user_id)
    _touch_scratchpad(ctx.user_id)
    try:
        yield from _chat_turn(
            user_message, history, provider, model, set_temperature, temperature,
            enable_thinking, prompt_mode, num_ctx_label, log_history, tool_cache,
            reasoning_replay, add_story, reasoning_history, story_history, selection,
            ctx=ctx, turn=turn, full_lists=full_lists,
        )
    finally:
        end_turn(session_id, turn)


def _chat_turn(
    user_message: str,
    history: list,
    provider: str,
    model: str,
  set_temperature: bool,
    temperature: float,
    enable_thinking: bool | str,
    prompt_mode: str,
    num_ctx_label: str,
    log_history: list | None = None,
    tool_cache: dict | None = None,
    reasoning_replay: bool = False,
    add_story: bool = False,
    reasoning_history: list | None = None,
    story_history: list | None = None,
    selection: dict | None = None,
    *,
    ctx,
    turn,
    full_lists: bool = True,
) -> Generator[tuple, None, None]:
    if log_history is None:
        log_history = []
    # Reasoning trace per turn, index-aligned with `history`. See
    # _build_reasoning_transcript / the two toggles below.
    reasoning_history = list(reasoning_history) if reasoning_history else []
    # Distilled "how the answer was found" story per turn (index-aligned
    # with `history`). See the shared chat runtime's story distillation helper.
    story_history = list(story_history) if story_history else []
    # Cache value to emit alongside every yield. Starts as whatever the UI
    # passed in; reassigned after a successful tool result this turn.
    cache_out = tool_cache if _cache_is_fresh(tool_cache) else None
    _pending_sql = ""
    print(f"[chat] history has {len(history)} turns", flush=True)

    if not set_temperature:
      temperature = None

    effective_compact, mode_label = _resolve_compact(prompt_mode, provider, model)
    print(f"[chat] prompt_mode={prompt_mode!r}  effective_compact={effective_compact}  ({mode_label})", flush=True)

    # Resolve num_ctx (only meaningful for local providers)
    num_ctx = _CTX_VALUES.get(num_ctx_label, 131072) if provider in _LOCAL_PROVIDERS else None

    # UI sends "off"|"low"|"medium"|"high" (+"max" for OpenAI-compatible
    # endpoints) from the thinking dropdown; backends expect False (disabled)
    # or the level string (enabled). "max" is only offered in the GUI for the
    # OpenAI provider and is forwarded verbatim as reasoning_effort="max".
    if enable_thinking in ("off", ""):
        enable_thinking = False

    _NO_HL = gr.update()
    _NO_CTX = gr.update()
    # Send-button state for the turn: disabled for its whole duration (the
    # first yield below), re-enabled only in the terminal yields so the next
    # query can be sent once the answer is fully delivered (incl. the
    # optional story distillation), stopped, or failed.
    _SEND_OFF = gr.update(interactive=False)
    _SEND_ON = gr.update(interactive=True)

    if not user_message.strip():
        yield history, history, "*Idle.*", "", gr.update(), _NO_HL, _NO_CTX, gr.update(), gr.update(), gr.update(), gr.update(), gr.update(), cache_out, reasoning_history, story_history, gr.update()
        return

    answer_started = time.perf_counter()
    stop_update = gr.update(visible=True)

    history = history + [[user_message, "● ● ●"]]
    # Enable "prev" immediately if earlier turns already exist, instead of
    # leaving the log-nav buttons frozen in their last-completed-turn state
    # for the whole duration of this (possibly slow, local-model) turn.
    yield history, history, "*Idle.*", "", stop_update, _NO_HL, _NO_CTX, gr.update(), gr.update(), gr.update(), gr.update(interactive=len(log_history) > 0), gr.update(interactive=False), cache_out, reasoning_history, story_history, _SEND_OFF

    history[-1][1] = "*Connecting to knowledge base…*"
    yield history, history, "*Idle.*", "", gr.update(), _NO_HL, _NO_CTX, gr.update(), gr.update(), gr.update(), gr.update(), gr.update(), cache_out, reasoning_history, story_history, gr.update()
    sp = _get_system_prompt(compact=effective_compact)
    system_prompt = _system_message_content(sp, full_lists)  # only measured for the log line
    total_chars = len(system_prompt)
    print(f"[prompt] sys: {len(system_prompt)} chars, msgs: {len(history)}, total: {total_chars}", flush=True)

    leading_system_notes: list[str] = []
    if cache_out is not None:
        leading_system_notes.append(_format_tool_cache_note(cache_out))
        print(
            f"[chat] injected cached tool result: {cache_out['row_count']} rows, "
            f"age={int((__import__('time').time() - cache_out.get('ts', 0)))}s",
            flush=True,
        )

    # Viewer-only: inject the user's current 3D-view selection as a system
    # note right after the main system prompt (same position as the tool
    # cache above). Gated on ENABLE_VIZ so a selection can only ever exist,
    # and only ever be injected, when the 3D viewer is actually in use.
    if ENABLE_VIZ and selection and selection.get("features"):
        leading_system_notes.insert(0, _format_selection_note(selection["features"]))
        print(f"[chat] injected viewer selection: {len(selection['features'])} feature(s)", flush=True)

    prepared_turn = prepare_chat_turn(
        user_message,
        history[:-1],
        sp,
        ChatTurnSettings(
            provider=provider,
            model=model,
            temperature=temperature,
            enable_thinking=enable_thinking,
            prompt_mode=prompt_mode,
            num_ctx=num_ctx,
            full_lists=bool(full_lists),
        ),
        reasoning_history=reasoning_history,
        story_history=story_history,
        reasoning_replay=reasoning_replay,
        add_story=add_story,
        leading_system_notes=leading_system_notes,
    )
    messages = prepared_turn.messages
    ctx_limit = prepared_turn.context_limit
    dropped_turns = prepared_turn.dropped_messages
    used_tok = prepared_turn.estimated_tokens

    _story_blocks = [s for s in story_history if s]
    if _story_blocks:
        print(
            f"[chat] replaying {len(_story_blocks)} story note(s) behind their originating turns",
            flush=True,
        )

    ctx_bar_html = _make_ctx_bar(used_tok, ctx_limit)

    accumulated = ""
    _last_answer_yield = 0.0
    trace_lines: list[str] = []
    got_content = False
    collected_events: list = []
    _first_status_seen = False

    def log(line: str) -> str:
        trace_lines.append(f"`{_ts()}` {line}")
        return "\n\n".join(trace_lines)

    # Live raw-token streaming into Agent Activity (Ollama only — see local.py's
    # thinking_token events). Appends into the current block until a tool call
    # or a new turn starts a fresh one.
    _thinking_stream_idx: int | None = None

    def _stream_thinking(token: str) -> str:
        nonlocal _thinking_stream_idx
        if _thinking_stream_idx is None:
            trace_lines.append(f"`{_ts()}` 🧠 **Reasoning (live):**\n\n")
            _thinking_stream_idx = len(trace_lines) - 1
        # Escape < / > so raw mermaid (<<abstract>>, --|>) in the streamed
        # reasoning is shown as literal text, not parsed as bogus HTML.
        trace_lines[_thinking_stream_idx] += _esc_angle(token).replace("\n", "  \n")
        return "\n\n".join(trace_lines)

    trace_md = log(f"**User query:** {user_message[:200]}")
    if dropped_turns:
        trace_md = log(f"⚠️ **Context trimmed:** dropped {dropped_turns} oldest turn(s) to fit within the {ctx_limit:,}-token context window.")
        ctx_warning = (
            f"⚠️ **Context window almost full.** The **{dropped_turns}** oldest "
            f"turn(s) have been removed from the model's memory to fit within the "
            f"{ctx_limit:,}-token limit. The system prompt and all recent turns are preserved. "
            f"Start a **New conversation** if you want a clean slate."
        )
        history = history + [[None, ctx_warning]]
    yield history, history, trace_md, gr.update(), gr.update(), _NO_HL, ctx_bar_html, gr.update(), gr.update(), gr.update(), gr.update(), gr.update(), cache_out, reasoning_history, story_history, gr.update()

    def _render_tool_call(sql: str, it: int) -> str:
        return log(
            f"🔧 **Calling** `run_query` — iteration {it + 1}\n\n"
            f"```sql\n{sql}\n```"
        )

    def _render_tool_result(data: dict) -> str:
        rows = data.get("preview_rows", [])
        row_count = data.get("row_count", 0)
        err = data.get("error")
        it = data.get("iteration", 0)
        ms = data.get("execution_time_ms", 0)
        if err:
            return log(f"⚠️ **Error** (iter {it + 1}) — `{err}`")
        table = _rows_to_markdown_table(rows)
        return log(f"📊 **Result** — **{row_count}** row(s), {ms} ms\n\n{table}")

    # run_query for this user: the session context goes to the MCP server (so
    # the view my_scratchpad shows this user's items).
    scratch_focus: list[str] = []
    scratch_last = [False]  # was the latest tool call a scratchpad change?
    last_query_raw = [""]   # full result of the latest run_query (for the attached list)
    # Set when a camera command succeeds; RESET by run_query. If the last
    # meaningful action of the turn was camera movement, the end-of-turn
    # highlight must not re-fly the camera (that would undo the deliberate
    # pose); if a query result came afterwards, the camera legitimately
    # follows those results.
    _camera_touched = [False]
    # Set by the clear_highlight tool when the user asks the chatbot to clear
    # the viewer highlight. End of turn then hands over mode "clear". A later
    # query that resolves real objects re-arms "set" (reset below), so a fresh
    # highlight is not swallowed by a stale clear request.
    _highlight_cleared = [False]

    def _run_query_tool(sql: str) -> str:
        raw = run_tool_sync("run_query", {"sql": sql}, ctx=ctx.to_tool_ctx())
        scratch_last[0] = False
        last_query_raw[0] = raw
        _camera_touched[0] = False  # a new result list is what to focus on
        _highlight_cleared[0] = False  # new result: a fresh highlight is wanted
        return raw

    # The scratchpad tools: MCP tool calls with this user's context, offered
    # to the model next to run_query.
    def _scratch_tool(name: str):
        def run(args: dict) -> str:
            raw = run_tool_sync(name, args, ctx=ctx.to_tool_ctx())
            scratch_last[0] = note_scratch_result(raw, scratch_focus)
            last_query_raw[0] = ""  # the answer is about the tool call, not an earlier list
            return raw
        return run

    extra_tools = {spec["function"]["name"]: {"spec": spec, "run": _scratch_tool(spec["function"]["name"])}
                   for spec in scratchpad_tool_specs()}

    # ── Viewer tools (fly_to / capture_viewer_screenshot) ─────────────────
    # Offered only with a viewer. They run in THIS (web-UI) process, so they
    # can enqueue a command into viz_commands.QUEUE and block on it; the
    # browser's polling loop executes it in the Cesium iframe and acks it.
    # Only a short line (a URL) ever comes back to the model — image bytes
    # stay out of the LLM context (see docs/viewer-screenshots.md).
    shot_urls: list[str] = []
    if ENABLE_VIZ:
        from webui import viz_commands
        from webui.llm_utils import build_highlight_payload, build_camera_target, _add_base_m
        _VIZ_CMD_TIMEOUT = float(os.environ.get("VIZ_COMMAND_TIMEOUT_S", "30"))

        def _fly_tool(args: dict) -> str:
            # Return JSON (not a plain string): every extra tool's raw output is
            # parsed by scratch_tool_result, which treats a non-JSON string as an
            # error. A JSON {"message": ...} success yields error=None; a
            # {"error": ...} failure is reported exactly once.
            objectids = [str(o) for o in (args.get("objectids") or []) if str(o).strip()]
            if not objectids:
                return json.dumps({"error": "fly_to needs at least one objectid."})
            payload = build_highlight_payload(objectids)
            centroid = payload.get("centroid")
            if not centroid:
                missing = len(payload.get("missing", []))
                ntile = len(payload.get("not_tileable", []))
                detail = []
                if missing: detail.append(f"{missing} not found in the database")
                if ntile: detail.append(f"{ntile} have no geometry to fly to")
                return json.dumps({"error": "no camera target — " +
                                       ("; ".join(detail) if detail else "none of the ids are tileable")})
            _add_base_m(centroid, objectids)   # base_m → pedestrian camera preset
            result = viz_commands.QUEUE.run(ctx.user_id, viz_commands.CMD_FLY,
                                            {"centroid": centroid}, _VIZ_CMD_TIMEOUT)
            if not result.get("ok"):
                return json.dumps({"error": result.get('message', 'the 3D viewer did not respond')})
            _camera_touched[0] = True  # camera moved: don't undo it at end of turn
            return json.dumps({"message": "the 3D viewer has flown to the given feature(s)"})

        def _capture_tool(args: dict) -> str:
            # JSON, same reason as _fly_tool (see there): keeps a successful
            # capture out of the "error" path. The message carries the "refer to
            # it as Screenshot N" instruction the model is told to follow.
            # N is a per-user, per-SESSION counter (session.next_shot_number),
            # not a per-turn one: consecutive queries in the same conversation
            # continue the numbering (Screenshot 1, then Screenshot 2, …).
            # It restarts at 1 on a new session (reload / new tab) or when the
            # user presses "New conversation". The file name embeds the session
            # number (plus the turn id) so names stay unique across turns.
            n = next_shot_number(ctx.user_id, ctx.session_id)
            filename = f"{ctx.turn_id}-{n}.jpg"
            result = viz_commands.QUEUE.run(ctx.user_id, viz_commands.CMD_SCREENSHOT,
                                            {"filename": filename}, _VIZ_CMD_TIMEOUT)
            if not result.get("ok"):
                undo_shot_number(ctx.user_id)
                return json.dumps({"error": result.get('message', 'could not capture the 3D viewer')
                                   + " (the viewer may not be active — import data first, or the "
                                     "tab is closed/hidden)"})
            url = result.get("url")
            if not url:
                undo_shot_number(ctx.user_id)
                return json.dumps({"error": "the screenshot was taken but could not be stored on the server"})
            shot_urls.append((url, n))
            return json.dumps({"message": f"Screenshot {n} saved: {url} (reference it in your "
                                          f"answer as \"Screenshot {n}\")"})

        extra_tools["fly_to"] = {"spec": {"type": "function", "function": {
            "name": "fly_to",
            "description": (
                "Fly the 3D viewer's camera to the given feature(s) and wait until it has "
                "arrived. Takes a list of GML objectids. Use it BEFORE capture_viewer_screenshot "
                "to frame a feature, then capture. It does not highlight — it only moves the "
                "camera. If the ids are not found or have no geometry, it reports an error."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "objectids": {"type": "array", "items": {"type": "string"},
                                  "description": "GML objectids (f.objectid) to fly to."},
                },
                "required": ["objectids"],
            },
        }}, "run": _fly_tool}

        extra_tools["capture_viewer_screenshot"] = {"spec": {"type": "function", "function": {
            "name": "capture_viewer_screenshot",
            "description": (
                "Capture the current 3D viewer view as an image and attach it to the answer. "
                "No parameters — it captures exactly what the viewer shows now (position the "
                "camera first with fly_to). Returns a short line 'Screenshot N saved: <url>'. "
                "The image is appended to your answer AUTOMATICALLY — do NOT add your own "
                "screenshot/image markdown (no ![...](...)) and do NOT paste the URL; in the "
                "text just refer to it by name, e.g. \"Screenshot 1\". The image itself is "
                "shown to the user and exported to PDF, but never enters the conversation "
                "context. Call it once per view you want to keep. Fails clearly if the viewer "
                "is not active."
            ),
            "parameters": {"type": "object", "properties": {}},
        }}, "run": _capture_tool}

        # ── Camera tools (zoom / view / look) ───────────────────────────────
        # Fine-grained camera control beyond fly_to. The heavy lifting happens
        # in the viewer (screenshot-bridge.js): angles are heading (0=N,
        # clockwise) + pitch (negative = looking down) + roll 0, so the
        # horizon never tilts. Every tool returns JSON (see _fly_tool).

        def _camera_tool(cmd_type: str, prepare=None):
            def run(args: dict) -> str:
                payload = dict(args or {})
                if prepare is not None:
                    err = prepare(payload)
                    if err:
                        return json.dumps({"error": err})
                result = viz_commands.QUEUE.run(ctx.user_id, cmd_type,
                                                payload, _VIZ_CMD_TIMEOUT)
                if not result.get("ok"):
                    return json.dumps({"error": result.get(
                        "message", "the 3D viewer did not respond")})
                _camera_touched[0] = True  # camera moved: don't undo it at end of turn
                return json.dumps({"message": "the 3D viewer camera has been adjusted"})
            return run

        def _view_prepare(payload: dict) -> str | None:
            # camera_view may name objectids to frame; the bridge only knows the
            # resolved centroid, so resolve them here (same path as fly_to).
            objectids = [str(o) for o in (payload.get("objectids") or []) if str(o).strip()]
            payload.pop("objectids", None)
            if objectids:
                centroid = build_camera_target(objectids)
                if not centroid:
                    return ("no camera target — none of the given objectids have "
                            "geometry in the database")
                payload["centroid"] = centroid
            return None

        extra_tools["camera_zoom"] = {"spec": {"type": "function", "function": {
            "name": "camera_zoom",
            "description": (
                "Move the 3D viewer camera closer to (zoom_m > 0) or farther from "
                "(zoom_m < 0) what it is currently looking at, keeping the current "
                "view angle. Works right after fly_to OR on the current view without "
                "any prior fly (e.g. after the user scrolled manually). Use "
                "fly_to for 'show me X', camera_zoom for 'zoom in/out'. "
                "Returns a short confirmation line; the viewer moves and the "
                "change is visible immediately."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "zoom_m": {"type": "number",
                               "description": "Metres to move. Positive = closer "
                                              "(e.g. 100 = 100 m nearer), "
                                              "negative = farther (e.g. -500)."},
                },
                "required": ["zoom_m"],
            },
        }}, "run": _camera_tool(viz_commands.CMD_ZOOM)}

        extra_tools["camera_view"] = {"spec": {"type": "function", "function": {
            "name": "camera_view",
            "description": (
                "Change the 3D viewer's viewing angle around the current target "
                "(objectids, or the feature(s) just flown to, or the current "
                "look point). Pick ONE mode: "
                "(1) preset view — 'north'/'south'/'east'/'west' (camera placed "
                "in that compass direction looking at the target), 'pedestrian' "
                "(eye level 1.7 m below the target, looking horizontally), "
                "'steep' (looking down from ~60°) or 'top' (looking down from ~75°); "
                "(2) explicit heading (degrees from North, clockwise: 0=N, 90=E, "
                "180=S, 270=W) and/or pitch in degrees (negative = looking down, "
                "0 = horizontal); "
                "(3) RELATIVE adjustment of the current angle: turn_deg (positive = "
                "rotate right, negative = rotate left) and/or pitch_deg "
                "(positive = look further up, negative = look further down) — "
                "e.g. 'turn the view 20° to the right', 'look a bit further up'. "
                "The roll is always 0, so the horizon never tilts. Returns a "
                "short confirmation line."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "view": {"type": "string",
                             "description": "Preset: north | south | east | west | "
                                            "pedestrian | steep | top."},
                    "objectids": {"type": "array", "items": {"type": "string"},
                                  "description": "Optional GML objectids to frame; "
                                                 "defaults to the current target."},
                    "heading": {"type": "number",
                                "description": "Absolute compass heading in degrees "
                                               "(0=N, 90=E, clockwise)."},
                    "pitch": {"type": "number",
                              "description": "Absolute pitch in degrees "
                                             "(negative = looking down, 0 = level)."},
                    "turn_deg": {"type": "number",
                                 "description": "RELATIVE: rotate the current view "
                                                "by this many degrees (positive = "
                                                "to the right)."},
                    "pitch_deg": {"type": "number",
                                  "description": "RELATIVE: change the current "
                                                 "pitch by this many degrees "
                                                 "(positive = look up)."},
                },
            },
        }}, "run": _camera_tool(viz_commands.CMD_VIEW, prepare=_view_prepare)}

        extra_tools["camera_look"] = {"spec": {"type": "function", "function": {
            "name": "camera_look",
            "description": (
                "Place the 3D viewer camera at an explicit 3D position (WGS84 "
                "geodetic: lat/long in degrees, height_m above sea level) and "
                "point it at another such point. The view direction is computed "
                "automatically; the roll is always 0. Use it for 'stand on X and "
                "look toward Y' style requests. Obtain the coordinates with "
                "run_query, e.g. the highest point of a building's roof: "
                "SELECT ST_X(ST_Transform(e,4979)) AS long, "
                "ST_Y(ST_Transform(e,4979)) AS lat, ST_ZMax(ST_Transform(e,4979)) "
                "AS height_m FROM (SELECT envelope AS e FROM feature WHERE "
                "objectid = '<id>') s — SRID 4979 gives geodetic WGS84 with "
                "heights in metres. Returns a short confirmation line."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "position": {
                        "type": "object",
                        "properties": {
                            "lat": {"type": "number"},
                            "long": {"type": "number"},
                            "height_m": {"type": "number",
                                         "description": "Metres above sea level."},
                        },
                        "required": ["lat", "long"],
                        "description": "Where to place the camera."},
                    "look_at": {
                        "type": "object",
                        "properties": {
                            "lat": {"type": "number"},
                            "long": {"type": "number"},
                            "height_m": {"type": "number",
                                         "description": "Metres above sea level."},
                        },
                        "required": ["lat", "long"],
                        "description": "The point the camera should look at."},
                },
                "required": ["position", "look_at"],
            },
        }}, "run": _camera_tool(viz_commands.CMD_LOOK)}

        # ── clear_highlight ───────────────────────────────────────────────────
        # Lets the user ask the chatbot to remove the current highlight (the
        # orange agent highlight only — a cyan viewer selection survives, and the
        # viewer's own "Clear selection" button stays independent). Runs in THIS
        # process: enqueue the command, block on the ack, then flag the end-of
        # turn to hand over mode "clear" (so the highlight stays cleared even
        # after the model finishes with plain text). No parameters.
        def _clear_highlight_tool(args: dict) -> str:
            result = viz_commands.QUEUE.run(ctx.user_id, viz_commands.CMD_CLEAR,
                                            {}, _VIZ_CMD_TIMEOUT)
            if not result.get("ok"):
                return json.dumps({"error": result.get(
                    'message', 'the 3D viewer did not respond')})
            _highlight_cleared[0] = True
            return json.dumps({"message": "the 3D viewer highlight has been cleared"})

        extra_tools["clear_highlight"] = {"spec": {"type": "function", "function": {
            "name": "clear_highlight",
            "description": (
                "Remove the current highlight from the 3D viewer (the orange "
                "agent highlight only — it does not affect a user's cyan selection "
                "in the viewer). Use it when the user asks to clear / remove / "
                "turn off the highlight, e.g. 'clear the highlight' or 'Hervorhebung "
                "löschen'. No parameters. Returns a short confirmation line."
            ),
            "parameters": {"type": "object", "properties": {}},
        }}, "run": _clear_highlight_tool}

    # ── Main agentic loop (single dispatcher call) ─────────────────────────────
    try:
        for event, data in stream_chat_turn(
            ChatTurnSettings(
                provider=provider,
                model=model,
                temperature=temperature,
                enable_thinking=enable_thinking,
                prompt_mode=prompt_mode,
                num_ctx=num_ctx,
                full_lists=bool(full_lists),
            ),
            messages,
            tool_executor=_run_query_tool,
            turn=turn,
            extra_tools=extra_tools,
        ):
            collected_events.append((event, data))

            if event == "stopped":
                got_content = True
                history[-1][1] = "*Stopped.*"
                trace_md = log("⛔ **Stopped by user.**")
                story_history = story_history + [None]  # keep index alignment
                display_history = _history_with_duration(history, answer_started)
                yield display_history, history[:-1], trace_md, gr.update(), gr.update(visible=False), _NO_HL, _NO_CTX, gr.update(), gr.update(), gr.update(), gr.update(), gr.update(), cache_out, reasoning_history, story_history, _SEND_ON
                return

            elif event == "ping":
                yield history, history, trace_md, gr.update(), gr.update(), _NO_HL, _NO_CTX, gr.update(), gr.update(), gr.update(), gr.update(), gr.update(), cache_out, reasoning_history, story_history, gr.update()

            elif event == "status":
                history[-1][1] = f"*{data}*"
                if not _first_status_seen:
                    _first_status_seen = True
                    _q = user_message[:120] + ("…" if len(user_message) > 120 else "")
                    trace_md = log(f"⏳ **Processing query using model {model}:** {_q}")
                elif data not in ("Thinking…", "Formulating…", "Formulating query…", "Reasoning…"):
                    trace_md = log(f"⏳ **{data}**")
                yield history, history, trace_md, gr.update(), gr.update(), _NO_HL, _NO_CTX, gr.update(), gr.update(), gr.update(), gr.update(), gr.update(), cache_out, reasoning_history, story_history, gr.update()

            elif event == "context_update":
                ctx_bar_html = _make_ctx_bar(data["used"], ctx_limit)
                yield history, history, trace_md, gr.update(), gr.update(), _NO_HL, ctx_bar_html, gr.update(), gr.update(), gr.update(), gr.update(), gr.update(), cache_out, reasoning_history, story_history, gr.update()

            elif event == "thinking":
                got_content = True
                # Escape < / > (mermaid <<stereotypes>>, --|> arrows) so the
                # raw reasoning is displayed as literal text.
                trace_md = log(f"🧠 **Model reasoning:**\n\n> {_esc_angle(data.strip())}")
                yield history, history, trace_md, gr.update(), gr.update(), _NO_HL, _NO_CTX, gr.update(), gr.update(), gr.update(), gr.update(), gr.update(), cache_out, reasoning_history, story_history, gr.update()

            elif event == "thinking_token":
                got_content = True
                trace_md = _stream_thinking(data)
                yield history, history, trace_md, gr.update(), gr.update(), _NO_HL, _NO_CTX, gr.update(), gr.update(), gr.update(), gr.update(), gr.update(), cache_out, reasoning_history, story_history, gr.update()

            elif event == "tool_call":
                got_content = True
                _thinking_stream_idx = None
                sql = data.get("args", {}).get("sql", "")
                _pending_sql = sql
                it = data.get("iteration", 0)
                if data.get("tool", "run_query") != "run_query":
                    _pending_sql = ""
                    trace_md = log(
                        f"🔧 **Calling** `{data['tool']}` — iteration {it + 1}\n\n"
                        f"```json\n{json.dumps(data.get('args', {}), ensure_ascii=False, indent=1)[:3000]}\n```")
                else:
                    trace_md = _render_tool_call(sql, it)
                history[-1][1] = (
                    (accumulated + " *(running query…)*") if accumulated else "*Running query…*"
                )
                yield history, history, trace_md, gr.update(), gr.update(), _NO_HL, _NO_CTX, gr.update(), gr.update(), gr.update(), gr.update(), gr.update(), cache_out, reasoning_history, story_history, gr.update()

            elif event == "tool_result":
                trace_md = _render_tool_result(data)
                if not data.get("error") and data.get("tool", "run_query") == "run_query":
                    # MCP-path run_query: a fresh result list is now what the
                    # user's answer is about, so it re-arms the end-of-turn fly
                    # even if a camera command ran earlier this turn.
                    _camera_touched[0] = False
                    _highlight_cleared[0] = False  # a new result supersedes a clear
                    new_cache = _build_tool_cache(
                        sql=_pending_sql,
                        all_rows=data.get("all_rows") or data.get("preview_rows") or [],
                        row_count=int(data.get("row_count") or 0),
                    )
                    if new_cache is not None:
                        cache_out = new_cache
                # Live scratchpad sync: when a scratchpad tool just changed the
                # user's items, push them to the viewer NOW — not only at the
                # end of the turn. window._sendHighlight already forwards
                # payload["scratchpad"] to the viewer, so the marker a tool adds
                # mid-turn is drawn immediately (and a following remove tool
                # undoes it) instead of waiting for the final answer. The
                # buildings list is empty and mode is "keep": this push is about
                # the scratchpad layer only and must leave the current highlight
                # untouched (see the tri-state mode block at the end of the turn).
                if ENABLE_VIZ and scratch_last[0]:
                    _sp = build_scratchpad_payload(ctx.user_id, scratch_focus)
                    if _sp is not None and _camera_touched[0]:
                        # A camera command already positioned the camera this
                        # turn; an auto-fly to the scratchpad focus would undo
                        # it, so suppress focus on this mid-turn push too
                        # (items still draw, only the fly is skipped).
                        _sp = dict(_sp)
                        _sp["focus"] = []
                    # mode:"keep" — this push is about the scratchpad layer only;
                    # it must not clear the current highlight (the old binary
                    # model read the empty buildings list as "clear", so adding a
                    # scratchpad entity mid-turn wiped the prior highlight).
                    _live_hl = {"buildings": [], "centroid": None, "mode": "keep"}
                    if _sp is not None:
                        _live_hl["scratchpad"] = _sp
                else:
                    _live_hl = _NO_HL
                yield history, history, trace_md, gr.update(), gr.update(), _live_hl, _NO_CTX, gr.update(), gr.update(), gr.update(), gr.update(), gr.update(), cache_out, reasoning_history, story_history, gr.update()

            else:  # "final"
                got_content = True
                accumulated += data
                # Throttle: each yield re-renders the whole bubble (markdown,
                # KaTeX, mermaid); per-token yields make formulas flicker.
                _now = time.monotonic()
                if _now - _last_answer_yield < 0.15:
                    continue
                _last_answer_yield = _now
                history[-1][1] = _stream_safe_math(accumulated) + " ▌"
                yield history, history, trace_md, gr.update(), gr.update(), _NO_HL, _NO_CTX, gr.update(), gr.update(), gr.update(), gr.update(), gr.update(), cache_out, reasoning_history, story_history, gr.update()

    except Exception as exc:
        import traceback
        print(f"[chat] stream_chat_turn raised {type(exc).__name__}: {exc}", flush=True)
        traceback.print_exc()
        trace_md = log(f"❌ **Exception:** `{type(exc).__name__}: {exc}`")
        _exc_name = type(exc).__name__
        _exc_str = str(exc).lower()
        _is_auth = (
            _exc_name in ("AuthenticationError", "PermissionDeniedError", "UnauthorizedError")
            or "401" in str(exc)
            or "authentication" in _exc_str
            or "invalid_api_key" in _exc_str
            or "api key" in _exc_str
        )
        if _is_auth:
            _key_var = "ANTHROPIC_API_KEY" if provider == "anthropic" else "OPENAI_API_KEY" if provider == "openai" else "API key"
            history[-1][1] = (
                f"**Authentication failed.** Your `{_key_var}` appears to be invalid or missing. "
                f"Check the `.env` file and restart the server."
            )
        else:
            history[-1][1] = f"**Error `{_exc_name}`:** {exc}"
        # This turn is kept in `history` (as an error message) but produced no
        # usable reasoning — append a placeholder so reasoning_history stays
        # index-aligned with history turn-for-turn.
        reasoning_history = reasoning_history + [None]
        story_history = story_history + [None]  # keep index alignment
        display_history = _history_with_duration(history, answer_started)
        yield display_history, history, trace_md, gr.update(), gr.update(visible=False), _NO_HL, _NO_CTX, gr.update(), gr.update(), gr.update(), gr.update(), gr.update(), cache_out, reasoning_history, story_history, _SEND_ON
        return

    # ── Compute highlight payload and deliver final answer ─────────────────────
    if ENABLE_VIZ:
        highlight_payload = extract_highlight_payload(collected_events)
        if not highlight_payload["buildings"]:
            # No id column in the last result: look for ids in the answer text.
            # The resolver drops anything that is not a real objectid.
            highlight_payload = build_highlight_payload(fallback_regex_extract(accumulated))
        flood_scene = extract_flood_scene(collected_events)
        if flood_scene and scratch_last[0]:
            # A save's rows are only a preview of the saved set, not buildings
            # to focus on (that would start the route view).
            flood_scene["focus"] = []
        if flood_scene:
            flood_payload = build_flood_payload(flood_scene)
            if flood_payload:
                highlight_payload = {**highlight_payload, "flood": flood_payload}
            print(f"[viz] flood scene: level={flood_scene['level']} protection={flood_scene['protection']} "
                  f"focus={len(flood_scene['focus'])} "
                  f"buildings={len(flood_payload['buildings']) if flood_payload else 'FAILED'}", flush=True)
        # After a save the item shows the full result; highlighting the few
        # preview rows on top of it would only confuse.
        if scratch_last[0]:
            highlight_payload = {**highlight_payload, "buildings": []}
        # The user's saved items, every turn: the viewer mirrors the table.
        scratch_payload = build_scratchpad_payload(ctx.user_id, scratch_focus)
        if scratch_payload is not None:
            highlight_payload = {**highlight_payload, "scratchpad": scratch_payload}
        # The turn's last meaningful action was a camera command: the camera
        # is exactly where the user asked it to be. Re-highlighting + flying
        # to the answer's objects would undo that pose, so hand over a payload
        # without buildings/centroid (the browser skips the fly and the
        # highlight update, keeps the scratchpad sync). The scratchpad block
        # must also drop its focus list: the viewer auto-flies to every focus
        # item on sync, which would move the camera away from the deliberate
        # pose the camera command just set. Items still render — only the
        # auto-fly is suppressed.
        if _camera_touched[0]:
            highlight_payload = {**highlight_payload, "buildings": [], "centroid": None}
            if highlight_payload.get("scratchpad"):
                highlight_payload = {
                    **highlight_payload,
                    "scratchpad": {**highlight_payload["scratchpad"], "focus": []},
                }
            print("[viz] end-of-turn fly suppressed: last action was a camera command", flush=True)
        # ── Tri-state highlight mode ─────────────────────────────────────────
        # The viewer branches on an explicit "mode" instead of inferring it from
        # "is the buildings list empty":
        #   "set"   – real objects were resolved this turn: highlight + fly.
        #   "keep"  – the highlight is unchanged (a camera command was last, a
        #             scratchpad save, a screenshot, or a plain-text answer with
        #             no resolvable ids). The previous highlight must survive;
        #             the payload still carries the scratchpad/flood sync.
        #   "clear" – the user explicitly asked the chatbot to clear it.
        # The old binary model posted "clear" for ANY empty buildings list, so a
        # screenshot-only or text-only turn wiped the prior highlight. The
        # zeroing blocks above already empty `buildings` for the keep/clear
        # cases, so the mode is simply derived from the final state.
        if _highlight_cleared[0]:
            hl_mode = "clear"
        elif highlight_payload["buildings"]:
            hl_mode = "set"
        else:
            hl_mode = "keep"
        highlight_payload["mode"] = hl_mode
        if hl_mode != "set" and not _camera_touched[0]:
            print(f"[viz] end-of-turn mode={hl_mode}", flush=True)
    else:
        highlight_payload = _NO_HL

    # Track this turn's raw reasoning so it can optionally be replayed into
    # context on later turns. Always append something (even None) so
    # reasoning_history stays index-aligned with history turn-for-turn.
    # Non-reasoning models produce no thinking events → empty transcript → None.
    turn_transcript = _build_reasoning_transcript(collected_events)
    reasoning_history = reasoning_history + [turn_transcript or None]

    trace_md = log("✅ **Final answer delivered**")
    # Strip anything the model generated itself despite RULE 7 (a self-
    # imitated "How I solved it" section) so it never re-enters the context
    # as assistant output and reinforces the imitation. The UI shows the
    # cleaned text as well.
    _self_story = re.compile(
        r"\[?(?:how i solved it|verified queries|auto-generated summary"
        r"|so habe ich es gelöst)\b.*",
        re.IGNORECASE | re.DOTALL,
    )
    clean = _self_story.split(accumulated, maxsplit=1)[0].rstrip()
    if clean != accumulated:
        print("[chat] stripped self-generated story section from history", flush=True)
    # Long result: the model showed 5 rows (RULE 1); attach the whole list.
    full_result = format_full_result(last_query_raw[0])
    history[-1][1] = clean + full_result
    # Screenshots captured this turn: append them (in capture order) to the
    # answer the user sees and that exports to PDF. The image BYTES never enter
    # the LLM context — only the short "Screenshot N saved: <url>" tool lines
    # the model already saw. The markdown here is tiny, so it's safe even if the
    # display history re-enters context next turn (it lets the model refer back
    # to "Screenshot 1" on a follow-up).
    if shot_urls:
        # Defense in depth: some models write the screenshot markdown
        # themselves despite RULE 8. Strip a copy of an image we are about
        # to append (dedup) so the picture never shows twice.
        for url, _n in shot_urls:
            _pat = re.compile(
                r"!\[[^\]]*\]\(\s*" + re.escape(url) + r"\s*\)[ \t]*\n?"
            )
            if _pat.search(clean):
                clean = _pat.sub("", clean).rstrip()
                print(f"[viz] stripped model-written duplicate of {url}", flush=True)
        # Each URL carries the SESSION screenshot number (1, 2, 3, … across
        # the whole conversation), so the caption matches what the model
        # told the user and stays consecutive across successive queries.
        shots_md = "\n\n".join(
            f"![Screenshot {n}]({url})" for url, n in shot_urls
        )
        history[-1][1] = clean + full_result + "\n\n" + shots_md
        print(f"[viz] appending {len(shot_urls)} screenshot(s) to the answer", flush=True)
    # First final yield: the answer is complete, so deliver it TOGETHER WITH
    # the highlight payload — the browser highlights and flies the camera
    # immediately, without waiting for the optional story distillation
    # below (an extra blocking generation that can take a long while on
    # local models). _n is already the final log-page count; the second
    # yield only re-sends trace/state, not the highlight payload.
    updated_log_history = list(log_history) + [{"query": user_message, "trace": trace_md}]
    display_history = _history_with_duration(history, answer_started)
    _n = len(updated_log_history)
    # Stop button stays visible here: the optional story distillation below
    # is still running and the user should be able to cancel it.
    yield (
      display_history, history, trace_md, gr.update(),
        gr.update(),
        highlight_payload, ctx_bar_html,
        updated_log_history,
        1,
        _log_nav_html(1, _n),
        gr.update(interactive=_n > 1),
        gr.update(interactive=False),
        cache_out,
        reasoning_history,
        story_history,
        gr.update(),  # send button stays disabled until the distillation below finishes
    )
    # Optional story distillation — AFTER the answer is on screen and the
    # camera has started flying. One extra blocking generation per
    # tool-using turn. Best-effort: keeps state aligned on failure and
    # logs the outcome. Skipped if the user hit Stop in the meantime.
    if add_story and provider in ("ollama", "openai") and not turn.stopped():
        if any(e == "tool_call" for e, _ in collected_events):
            story_transcript = _build_reasoning_transcript(collected_events)
            if story_transcript:
                if provider == "openai":
                    story, story_error = _runtime_summarize_story_openai(
                        story_transcript, user_message, model
                    )
                else:
                    story, story_error = _runtime_summarize_story_ollama(
                        story_transcript, user_message, model, num_ctx
                    )
                if story:
                    story_history = story_history + [story]
                    quoted = story.replace("\n", "\n> ")
                    trace_md = log(f"📖 **Distilled story added to context:**\n\n> {quoted}")
                else:
                    story_history = story_history + [None]
                    trace_md = log(f"📖 **Story distillation skipped:** {story_error}")
            else:
                story_history = story_history + [None]
        else:
            # No tool calls this turn — nothing to distill.
            story_history = story_history + [None]
    else:
        story_history = story_history + [None]
    # Second final yield: deliver the (possibly updated) trace and story
    # state. _NO_HL keeps the browser from re-triggering the highlight
    # fly-to; only the trace panel and the state widgets change.
    yield (
      history, history, trace_md, gr.update(),
        gr.update(visible=False),
        _NO_HL, _NO_CTX,
        gr.update(),
        1,
        gr.update(),
        gr.update(interactive=_n > 1),
        gr.update(interactive=False),
        cache_out,
        reasoning_history,
        story_history,
        _SEND_ON,
    )
    print(f"[chat] done. final response length={len(accumulated)}", flush=True)


# ── Provider helpers ───────────────────────────────────────────────────────────

def on_provider_change(provider: str, thinking: str, current_model: str = "") -> tuple:
    models = models_for_provider(provider)
    # Keep the user's model if it exists in the new provider's list (so a
    # settings restore that sets provider and model together doesn't lose
    # the model); otherwise fall back to the first available model.
    default = current_model if current_model in models else (models[0] if models else "")
    is_ollama = provider == "ollama"
    openai_ollama = provider == "openai" and bool(get_openai_ollama_models())
    warn = ""
    if is_ollama and not models:
        warn = "No models found — is OLLAMA_BASE_URL set and reachable?"
    elif is_ollama and default:
        # The model dropdown is about to be reset to `default`, so classify
        # that — not the stale model of the previous provider.
        warn = profile_for_model(default).warning
    info = (
        "Detected Ollama through OPENAI_BASE_URL; models were downloaded from the Ollama server."
        if openai_ollama
        else "Type a custom model name when using OPENAI_BASE_URL to point at vLLM, llama.cpp, or another OpenAI-compatible server."
    )
    # "max" is only offered for the OpenAI provider; reset the value when
    # switching to a provider that does not send reasoning_effort.
    thinking_choices = ["off", "low", "medium", "high"] + (
        ["max"] if provider == "openai" else []
    )
    thinking_value = thinking if thinking in thinking_choices else "medium"
    return (
        gr.update(choices=models, value=default, info=info),
        gr.update(visible=is_ollama or openai_ollama),
        gr.update(visible=is_ollama, value=warn),
        gr.update(),                            # prompt_mode_radio: unchanged (stays "auto")
        gr.update(visible=is_ollama or provider == "openai"),  # story_checkbox
        gr.update(visible=is_ollama or provider == "openai"),  # reasoning_replay_checkbox
        gr.update(visible=is_ollama),           # num_ctx_dropdown: only for local
        gr.update(choices=thinking_choices, value=thinking_value),  # thinking_dropdown
    )


def refresh_provider_models(provider: str) -> gr.update:
    models = models_for_provider(provider)
    default = models[0] if models else ""
    openai_ollama = provider == "openai" and bool(get_openai_ollama_models())
    info = (
        "Detected Ollama through OPENAI_BASE_URL; models were downloaded from the Ollama server."
        if openai_ollama
        else "Type a custom model name when using OPENAI_BASE_URL to point at vLLM, llama.cpp, or another OpenAI-compatible server."
    )
    return gr.update(choices=models, value=default, info=info)


def _rediscover_models(provider: str, attempts: int = 3, delay: float = 1.0) -> tuple:
    """Re-run model discovery for ``provider``, with a short bounded retry.

    Model discovery also happens at build time, but on a freshly started
    container the local (Ollama) endpoint may not be reachable yet. In that case
    OpenAI mode silently falls back to the static model list and the "Refresh
    models" button stays hidden, with no way to trigger a re-scan. This is called
    from the page-load handler (after a browser connects, i.e. once the stack has
    had time to come up) and retries a few times in case the endpoint is still
    warming up.

    Returns ``(models, openai_ollama)`` where ``openai_ollama`` is True when
    OpenAI mode is actually backed by a reachable Ollama-compatible endpoint.
    """
    import time as _time

    def _once() -> tuple:
        # (models, local_ok)
        if provider == "openai":
            ollama = get_openai_ollama_models()
            return (ollama or OPENAI_MODELS), bool(ollama)
        if provider == "ollama":
            found = get_ollama_models()
            return found, bool(found)
        return models_for_provider(provider), True

    # Only retry when a local endpoint is actually configured and came back empty;
    # otherwise a real OpenAI/Anthropic config would needlessly wait.
    retryable = (
        (provider == "ollama" and bool(os.environ.get("OLLAMA_BASE_URL", "").strip()))
        or (provider == "openai" and os.environ.get("OPENAI_API_KEY", "").strip().lower() == "ollama")
    )
    models, local_ok = _once()
    for _ in range(max(0, attempts - 1)):
        if not (retryable and not local_ok):
            break
        _time.sleep(delay)
        models, local_ok = _once()
    openai_ollama = bool(local_ok) if provider == "openai" else False
    return models, openai_ollama


# ── Import tab (fullstack only) ────────────────────────────────────────────────

def build_import_tab(
    reload_tiles_state: gr.State | None = None,
    msg_input: gr.Textbox | None = None,
    send_btn: gr.Button | None = None,
    db_warning: gr.HTML | None = None,
    go_import_btn: gr.Button | None = None,
    viewer_html: gr.HTML | None = None,
) -> None:
    from webui.importer import (
        DATA_DIR, convert_ifc_to_citygml, import_city_file, list_gml_files,
        make_readable, run_tiler,
    )

    with gr.Tab("Import CityGML / CityJSON / IFC"):
        gr.Markdown("### Import a CityGML, CityJSON, or IFC file into 3DCityDB")
        gr.Markdown(
            "Place your file in `./production/data/`, then select it below and click **Import** — "
            "or upload it with the **Upload file** button.  \n"
            "Supported formats: `.gml`, `.xml` (CityGML) · `.json`, `.jsonl` (CityJSON) · "
            "`.ifc` (IFC BIM — converted to CityGML 3.0 first) · `.gz`, `.gzip`, `.zip` (compressed)"
        )
        with gr.Row():
            file_dropdown = gr.Dropdown(
                choices=list_gml_files(),
                label="City model file",
                info="Files in ./production/data/",
                scale=4,
            )
            refresh_files_btn = gr.Button("Refresh", scale=1, size="sm")

        gr.Markdown(
            "Upload one or more CityGML/CityJSON files directly from your computer — "
            "they are copied into `./production/data/` and automatically selected "
            "in the dropdown above.",
            elem_id="upload-hint",
        )
        upload_file = gr.File(
            label="Upload file",
            file_count="multiple",
            file_types=[".gml", ".xml", ".json", ".jsonl", ".ifc", ".gz", ".gzip", ".zip"],
        )

        collision_md = gr.Markdown(visible=False)
        with gr.Row(visible=False) as overwrite_row:
            overwrite_cancel_btn = gr.Button("Cancel", variant="stop", scale=1)
            overwrite_confirm_btn = gr.Button("Overwrite", variant="primary", scale=1)

        format_radio = gr.Radio(
            choices=["auto", "citygml", "cityjson", "ifc"],
            value="auto",
            label="Format",
            info="Auto-detect works for most files, including .ifc. Override 'ifc' to force IFC "
                 "conversion regardless of filename, or override for plain .zip archives whose "
                 "format cannot be inferred from the filename.",
        )

        with gr.Group(visible=False) as ifc_options_group:
            gr.Markdown(
                "**IFC conversion options** (passed to the `ifc-to-citygml3` converter; "
                "shown only when an `.ifc` file is selected)"
            )
            ifc_georef_checkbox = gr.Checkbox(
                label="Georeference to Oktoberfest / Munich",
                value=False,
                info="Use when the IFC model carries no real-world georeferencing of its own.",
            )
            ifc_no_storeys_checkbox = gr.Checkbox(
                label="Skip storeys",
                value=False,
                info="Don't create Storey features from the IFC building structure.",
            )
            ifc_unrelated_checkbox = gr.Checkbox(
                label="Group unrelated doors/windows into a dummy BuildingConstructiveElement",
                value=False,
                info="For IFC models where door/window openings aren't properly related to a wall.",
            )

        auto_tile_checkbox = gr.Checkbox(
            label="Generate 3D tiles after import",
            value=ENABLE_VIZ,
            visible=ENABLE_VIZ,
            info="Required to see new buildings in the 3D View. "
                 "Adds 1–10 minutes depending on dataset size.",
        )

        import_btn = gr.Button("Import", variant="primary")
        import_progress = gr.HTML(value=_progress_html([]))
        # Set to "ok" only when every step succeeded (no longer used for a
        # tab jump — after an import the user stays on the Import tab, as
        # they may import more files; the stale-prompt popup is offered the
        # moment they switch to the Chat or System Prompt tab themselves).
        nav_flag = gr.Textbox(value="", visible=False)
        import_log = gr.Textbox(
            label="Import log",
            lines=20,
            max_lines=40,
            interactive=False,
            show_copy_button=True,
        )

        refresh_files_btn.click(
            fn=lambda: gr.update(choices=list_gml_files()),
            outputs=file_dropdown,
        )

        def _is_ifc_selection(filename: str, fmt_override: str) -> bool:
            """Single source of truth for "does this file/format combo route
            through the IFC converter" — shared by the ifc_options_group
            visibility toggle below and the actual pipeline routing in
            run_import_and_tile(), so the two can't disagree."""
            if fmt_override == "ifc":
                return True
            if fmt_override in ("citygml", "cityjson"):
                return False
            return bool(filename) and filename.lower().endswith(".ifc")

        def _toggle_ifc_options(filename, fmt_override):
            return gr.update(visible=_is_ifc_selection(filename, fmt_override))

        file_dropdown.change(
            fn=_toggle_ifc_options,
            inputs=[file_dropdown, format_radio],
            outputs=ifc_options_group,
        )
        format_radio.change(
            fn=_toggle_ifc_options,
            inputs=[file_dropdown, format_radio],
            outputs=ifc_options_group,
        )

                # ── File upload (browser file picker → ./production/data/) ────────────
        _UPLOAD_OUTPUTS = [file_dropdown, import_log, overwrite_row,
                           collision_md, upload_file]

        def _extract_upload_items(value):
            """Normalize the gr.File value into a list of (src_path, safe_name)."""
            if not value:
                return []
            if isinstance(value, (str, dict)):
                value = [value]
            out = []
            for it in value:
                if isinstance(it, dict):
                    path = it.get("path") or ""
                    name = it.get("name") or os.path.basename(path)
                else:
                    path = str(it)
                    name = os.path.basename(path)
                name = Path(name).name  # sanitize — no path traversal
                if path and name:
                    out.append((path, name))
            return out

        def _move_uploads(items, overwrite: bool) -> tuple[str, list[str]]:
            """Move uploaded files into DATA_DIR. Skips existing names unless
            overwrite is True. Returns (log text, list of moved names)."""
            lines, moved = [], []
            for path, name in items:
                target = DATA_DIR / name
                if not overwrite and target.exists():
                    lines.append(f"⚠ Skipped `{name}` (already exists).")
                    continue
                shutil.move(path, target)
                make_readable(target)
                moved.append(name)
                lines.append(f"✓ Uploaded `{name}` "
                             f"({target.stat().st_size / 1e6:.1f} MB)")
            if not lines:
                lines.append("Nothing to upload.")
            return "\n".join(lines) + "\n", moved

        def _dropdown_update(moved_names):
            choices = list_gml_files()
            first_new = next((n for n in moved_names if n in choices), None)
            return gr.update(choices=choices, value=first_new)

        def _upload_noop():
            return (gr.update(), "", gr.update(visible=False),
                    gr.update(visible=False), gr.update(value=None))

        def check_upload(value):
            items = _extract_upload_items(value)
            if not items:
                return _upload_noop()
            existing = [n for _, n in items if (DATA_DIR / n).exists()]
            if not existing:
                log, moved = _move_uploads(items, overwrite=False)
                return (_dropdown_update(moved), log, gr.update(visible=False),
                        gr.update(visible=False, value=""),
                        gr.update(value=None))
            msg = ("### Overwrite existing file(s)?\n\n"
                   "The following file(s) already exist in `./production/data/`:\n\n"
                   + "\n".join(f"- `{n}`" for n in existing)
                   + ("\n\nNew files will be uploaded as well. Overwrite the "
                      "existing one(s)?" if len(existing) < len(items)
                      else "\n\nOverwrite the existing file(s)?"))
            return (gr.update(), "", gr.update(visible=True),
                    gr.update(visible=True, value=msg), gr.update())

        def confirm_overwrite(value):
            log, moved = _move_uploads(_extract_upload_items(value), overwrite=True)
            return (_dropdown_update(moved), log, gr.update(visible=False),
                    gr.update(visible=False), gr.update(value=None))

        def cancel_overwrite():
            return (gr.update(),
                    "Upload cancelled — no files were moved.\n",
                    gr.update(visible=False), gr.update(visible=False),
                    gr.update(value=None))

        upload_file.change(
            fn=check_upload,
            inputs=upload_file,
            outputs=_UPLOAD_OUTPUTS,
        )
        overwrite_confirm_btn.click(
            fn=confirm_overwrite,
            inputs=upload_file,
            outputs=_UPLOAD_OUTPUTS,
        )
        overwrite_cancel_btn.click(
            fn=cancel_overwrite,
            inputs=[],
            outputs=_UPLOAD_OUTPUTS,
        )

        tiling_done = reload_tiles_state is not None
        extra_outputs = [reload_tiles_state] if tiling_done else []
        lock_chat = msg_input is not None and send_btn is not None

        def run_import_and_tile(filename: str, fmt_override: str, auto_tile: bool,
                                 ifc_georef: bool = False, ifc_no_storeys: bool = False,
                                 ifc_unrelated_bce: bool = False, current_reload: int = 0):
            do_ifc = _is_ifc_selection(filename, fmt_override)
            do_tiles = bool(auto_tile) and ENABLE_VIZ
            labels = {
                "ifc": "Convert IFC → CityGML 3.0",
                "import": "Import into 3DCityDB",
                "tiles": "Generate 3D tiles",
            }
            keys = (["ifc"] if do_ifc else []) + ["import"] + (["tiles"] if do_tiles else [])
            state = {k: "pending" for k in keys}
            t0 = time.time()

            def _pack(log_val: str, reload_val: int, finished: bool, dropdown_update=None, nav: str = ""):
                out = [log_val, _progress_html([(labels[k], state[k]) for k in keys], time.time() - t0)]
                if tiling_done:
                    out.append(reload_val)
                out.append(dropdown_update if dropdown_update is not None else gr.update())
                if lock_chat:
                    chat_update = gr.update(interactive=finished)
                    out.extend([chat_update, chat_update])
                out.append(nav)
                return tuple(out)

            log = ""
            no_change = current_reload
            import_filename = filename
            import_fmt = fmt_override
            yield _pack(log, no_change, False)

            # ── Stage 0: IFC → CityGML 3.0 conversion (only when selected) ─────────
            if do_ifc:
                state["ifc"] = "running"
                log += "Stage 0/2: Converting IFC to CityGML 3.0...\n"
                yield _pack(log, no_change, False)

                conversion_succeeded = False
                for line in convert_ifc_to_citygml(
                    filename, ifc_georef, ifc_no_storeys, ifc_unrelated_bce
                ):
                    log += line
                    if "Conversion finished successfully" in line:
                        conversion_succeeded = True
                    yield _pack(log, no_change, False)

                if not conversion_succeeded:
                    state["ifc"] = "error"
                    log += "\nSkipping database import because IFC conversion did not succeed.\n"
                    yield _pack(log, no_change, True)
                    return
                state["ifc"] = "done"

                # citydb-tool imports the generated CityGML file, not the .ifc.
                import_filename = Path(filename).stem + ".gml"
                import_fmt = "citygml"
                log += f"\nContinuing with generated file: {import_filename}\n"
                yield _pack(log, no_change, False, gr.update(choices=list_gml_files(), value=import_filename))

            # ── Import into 3DCityDB ───────────────────────────────────────────────
            state["import"] = "running"
            yield _pack(log, no_change, False)
            import_succeeded = False
            for line in import_city_file(import_filename, import_fmt):
                log += line
                if "Import finished successfully" in line:
                    import_succeeded = True
                yield _pack(log, no_change, False)

            if not import_succeeded:
                state["import"] = "error"
                log += "\nImport did not succeed — skipping the remaining steps.\n"
                yield _pack(log, no_change, True)
                return
            state["import"] = "done"

            # ── Agent prompt (deferred) ──────────────────────────────────────────
            # Do NOT rebuild the prompt here: the user may still import more
            # files. The prompt cache is invalidated and a popup offers the
            # rebuild the moment the user switches to the Chat or System
            # Prompt tab (see the Tab.select handlers in build_ui).
            global _prompt_stale
            _prompt_stale = True
            log += ("\n✓ Database updated. The agent's system prompt is now out of date — "
                    "you will be asked to re-assemble it when you switch to the "
                    "Chat or System Prompt tab (you can also do this manually in "
                    "System Prompt → Re-assemble). Import more files now if you "
                    "like; only the last rebuild is needed.\n")
            yield _pack(log, no_change, False)

            if not do_tiles:
                yield _pack(log, no_change, True, nav="ok")
                return

            # ── 3D tiles ───────────────────────────────────────────────────────────
            state["tiles"] = "running"
            log += "\n" + "═" * 60 + "\n"
            log += "Starting 3D tile generation...\n"
            log += "═" * 60 + "\n"
            yield _pack(log, no_change, False)

            tiler_ok = False
            for line in run_tiler():
                log += line
                if "3D tile generation finished successfully" in line:
                    tiler_ok = True
                yield _pack(log, no_change, False)

            if not tiler_ok:
                state["tiles"] = "error"
                log += (
                    "\n⚠ Tile generation did not finish. The chat works, but the 3D view has no "
                    "new tiles — use Recreate 3D tiles” in the Chat tab to retry.\n"
                )
                yield _pack(log, no_change, True)
                return

            state["tiles"] = "done"
            log += "\n✓ 3D tiles ready — the 3D viewer is reloading the tileset.\n"
            yield _pack(log, current_reload + 1, True, nav="ok")

        _import_event = import_btn.click
        if lock_chat:
            _import_event = import_btn.click(
                fn=lambda: (gr.update(interactive=False), gr.update(interactive=False)),
                outputs=[msg_input, send_btn],
            ).then

        _import_done = _import_event(
            fn=run_import_and_tile,
            inputs=[file_dropdown, format_radio, auto_tile_checkbox,
                    ifc_georef_checkbox, ifc_no_storeys_checkbox, ifc_unrelated_checkbox]
                   + ([reload_tiles_state] if tiling_done else []),
            outputs=[import_log, import_progress] + extra_outputs + [file_dropdown]
                    + ([msg_input, send_btn] if lock_chat else []) + [nav_flag],
        )

        if lock_chat and db_warning is not None and go_import_btn is not None:
            def _sync_after_import():
                # Re-check the database: a successful import unlocks the chat and
                # starts the 3D view (now with tiles); a failed one on an empty
                # database keeps them locked.
                g = _gate_state(_check_db_status())
                out = [g["warning"], g["go_import"], g["msg"], g["send"]]
                if viewer_html is not None:
                    out.append(g["viewer"])
                return tuple(out)

            _import_done = _import_done.then(
                fn=_sync_after_import,
                outputs=[db_warning, go_import_btn, msg_input, send_btn]
                        + ([viewer_html] if viewer_html is not None else []),
            )

        # No tab jump after a successful import: the user stays where they
        # are (they may import more files). The stale-prompt popup is shown
        # only when the user themselves switches to the Chat or System
        # Prompt tab (see the Tab.select handlers in build_ui); its "Yes"
        # button then switches to the System Prompt tab and starts the
        # re-assembly.


# ── Main UI ────────────────────────────────────────────────────────────────────

# Print / PDF export (🖨 button → window.print).
# Verified against the Gradio 5.50 DOM: a single .message-wrap wraps the whole
# conversation; each bubble is a .message-row.user-row / .message-row.bot-row
# (role classes .user / .bot live on inner divs); math renders via KaTeX
# (span.katex / span.katex-display); mermaid renders to <svg> inside .prose.
# IMPORTANT: this must NOT go into gr.Blocks(css=...) — Gradio rewrites every
# selector to be scoped under .gradio-container .contain and drops @page rules,
# which breaks printing for elements outside that scope (footer, body::before).
# It is injected at runtime as an unscoped <style> element by _RESIZE_JS.
_PRINT_CSS = """
@media print {
  @page { size: A4; margin: 15mm 12mm; }

  html, body {
    background: #ffffff !important;
    color: #1e293b !important;
  }
  .gradio-container {
    background: #ffffff !important;
    color: #1e293b !important;
    max-width: 100% !important;
  }

  /* Hide all UI chrome: header, settings panel, tabs, trace,
     Cesium viewer, input row, per-message buttons, footer. */
  .header-bar,
  #top-row > .column:first-of-type,
  #top-row > .splitter,
  #chat-row > .column:nth-of-type(2),
  #chat-row > .splitter,
  .chat-input-row,
  .chat-footer-row,
  .tab-container,
  .tab-wrapper,
  #agent-trace,
  .log-nav-header,
  .log-nav-row,
  .message-buttons,
  .message-buttons-left,
  .message-buttons-right,
  .mermaid-toolbar,
  /* chatbot block corner UI: floating "Chatbot" label + icon buttons (trash) */
  .wrapper:has([aria-label="chatbot conversation"]) > label,
  .wrapper:has([aria-label="chatbot conversation"]) > .icon-button-wrapper,
  footer,
  iframe {
    display: none !important;
  }

  /* Chat column expands to full page width */
  #top-row, #chat-row { display: block !important; }
  #top-row > .column:last-of-type,
  #chat-row > .column:first-child {
    width: 100% !important;
    max-width: 100% !important;
    min-width: 0 !important;
    flex: none !important;
  }

  /* Kill every viewport/fixed-height constraint so content flows across pages.
     Gradio pins fixed heights all the way down the chain (gradio-container,
     main.fillable, the chatbot .block with overflow:auto, the 500px log
     "wrapper" div) — if any of them keeps its viewport height, print output
     is clipped to the first screenful and shows a scrollbar. */
  body, main, .gradio-container, .contain, .wrap,
  [aria-label="chatbot conversation"],
  :has([aria-label="chatbot conversation"]) {
    height: auto !important;
    max-height: none !important;
  }
  /* Gradio lays the whole app out with nested flex (body > gradio-app >
     .gradio-container > main > .wrap > ...). Chrome paginates through flex
     containers fine, but Firefox keeps the first page almost empty because
     the flex chain is treated as one unsplittable flow. Force plain block
     flow everywhere in print so text starts directly under the title. */
  body,
  .gradio-container,
  main,
  main > .gradio-container,
  .contain,
  .wrap,
  :has([aria-label="chatbot conversation"]) {
    display: block !important;
  }
  [aria-label="chatbot conversation"],
  .wrapper:has([aria-label="chatbot conversation"]),
  .block:has([aria-label="chatbot conversation"]) {
    overflow: visible !important;
  }

  /* Chatbot area: no scroll, no fixed height, no border */
  .bubble-wrap, .message-wrap {
    height: auto !important;
    min-height: 0 !important;
    max-height: none !important;
    overflow: visible !important;
    border: none !important;
    border-radius: 0 !important;
    padding: 0 !important;
  }

  /* Bubbles: full width, question vs. answer clearly separated.
     Verified real Gradio 5.50 DOM: ONE .message-wrap wraps the whole
     conversation; the role lives on each .message-row.user-row /
     .message-row.bot-row (with .user / .bot divs inside). */
  .message-wrap .message-row,
  .message-row { display: block !important; }
  .message-row.user-row,
  .message-row.bot-row,
  .message-wrap.user,
  .message-wrap.bot {
    width: 100% !important;
    max-width: 100% !important;
    margin: 0 0 12px 0 !important;
    padding: 10px 14px !important;
    border-radius: 6px !important;
    text-align: left !important;
    box-shadow: none !important;
  }
  /* Neutralize Gradio's inner bubble styling so the row IS the bubble */
  .message-row > .flex-wrap,
  .message-row .message {
    background: transparent !important;
    border: none !important;
    padding: 0 !important;
    margin: 0 !important;
    border-radius: 0 !important;
  }
  .message-row.user-row,
  .message-wrap.user {
    background: #eef2f7 !important;
    border: 1px solid #cbd5e1 !important;
  }
  .message-row.user-row::before,
  .message-wrap.user::before {
    content: "❓ User" !important;
    display: block !important;
    font-size: 0.75rem !important;
    font-weight: 700 !important;
    letter-spacing: 0.05em;
    text-transform: uppercase;
    color: #0f766e;
    margin-bottom: 6px;
  }
  .message-row.bot-row,
  .message-wrap.bot {
    background: #ffffff !important;
    border: 1px solid #e2e8f0 !important;
  }
  .message-row.bot-row::before,
  .message-wrap.bot::before {
    content: "🤖 Assistant (" attr(data-model) ")" !important;
    display: block !important;
    font-size: 0.75rem !important;
    font-weight: 700 !important;
    letter-spacing: 0.05em;
    text-transform: uppercase;
    color: #0369a1;
    margin-bottom: 6px;
  }

  /* Markdown content: print-safe light colors (also for dark mode) */
  .message-wrap .prose,
  .message-wrap .prose p,
  .message-wrap .prose li,
  .message-wrap .prose td { color: #1e293b !important; }
  .message-wrap .prose h1, .message-wrap .prose h2,
  .message-wrap .prose h3, .message-wrap .prose h4,
  .message-wrap .prose h5 { color: #0f172a !important; }
  .message-wrap .prose a { color: #0369a1 !important; }
  .answer-duration {
    font-size: 0.78em !important;
    color: #64748b !important;
  }
  .message-wrap .prose code {
    background: #e2e8f0 !important; color: #374151 !important;
    border-radius: 3px; padding: 1px 4px; font-size: 0.85em;
  }
  .message-wrap .prose pre {
    background: #f1f5f9 !important;
    border: 1px solid #cbd5e1 !important;
    border-radius: 4px;
    padding: 10px 12px;
    overflow: visible !important;
    white-space: pre-wrap !important;
    word-break: break-word !important;
    break-inside: avoid;
    page-break-inside: avoid;
  }
  .message-wrap .prose pre code {
    background: transparent !important; padding: 0; color: #1e293b !important;
  }
  .message-wrap .prose table { border-collapse: collapse; width: 100%; font-size: 0.85rem; }
  .message-wrap .prose th, .message-wrap .prose td {
    border: 1px solid #cbd5e1; padding: 4px 8px;
  }
  .message-wrap .prose th { background: #e2e8f0 !important; font-weight: 600; }
  .message-wrap .prose blockquote {
    border-left: 3px solid #93c5fd; color: #64748b !important;
  }
  .message-wrap .prose img { max-width: 100%; }
  .message-wrap .prose hr { border: none; border-top: 1px solid #cbd5e1; }

  /* Math (KaTeX): never split across pages */
  .katex { break-inside: avoid; page-break-inside: avoid; }
  .katex-display {
    break-inside: avoid;
    page-break-inside: avoid;
    margin: 12px 0 !important;
    overflow: hidden !important;
  }

  /* Mermaid diagrams (rendered to <svg> by the markdown renderer) */
  .message-wrap .prose svg {
    max-width: 100% !important;
    height: auto !important;
    break-inside: avoid;
    page-break-inside: avoid;
    display: block;
    margin: 10px auto;
  }

  /* Static export header */
  body::before {
    content: attr(data-print-title);
    display: block;
    width: 100%;
    font-size: 1.05rem;
    font-weight: 600;
    color: #0f172a;
    border-bottom: 2px solid #334155;
    padding-bottom: 6px;
    margin-top: 8px;
    margin-bottom: 14px;
  }

  /* Viewer screenshots appended to the answer: keep each on one page and
     sized to the bubble. !important to override Gradio's markdown img max. */
  .message-row img[src^="/screenshots/"],
  .message-wrap img[src^="/screenshots/"] {
    display: block !important;
    max-width: 100% !important;
    height: auto !important;
    margin: 8px 0 !important;
    border: 1px solid #cbd5e1 !important;
    border-radius: 6px !important;
    break-inside: avoid !important;
    page-break-inside: avoid !important;
  }
}
"""


# Per-user settings persistence: each settings widget saves its value into
# localStorage (keyed by user id) on change, and a demo.load js handler
# restores the saved values before the Python _on_load handler runs (see the
# wiring in build_ui). The server-side LLM base URLs are stored alongside so
# a later .env change (e.g. after a stack restart) can be reported in the
# status bar. The helpers themselves live in the main page script
# ("Per-user settings persistence" section).
_SETTINGS_KEYS = (
    "provider", "model", "thinking", "prompt_mode", "story",
    "full_lists", "reasoning_replay", "set_temperature", "temperature", "num_ctx",
)

_SETTINGS_SAVE_JS = r"""
(function (value) {
  if (typeof window.__citydbSettingsSave !== "function") return;
  var patch = { __KEY__: value };
  // When saving the model, also capture the current provider so the
  // restore handler knows which provider the model belongs to. Without
  // this, a model saved while the provider radio was at its build-time
  // default (never user-clicked) comes back as provider=null and
  // _on_load replaces the model with the default of the (wrong) provider.
  if ("__KEY__" === "model") {
    // Gradio renders the radio label as a plain div (no <legend>), so find
    // the provider group by the radio values themselves: the only radios on
    // the page with exactly these values are the provider radios.
    var r = null;
    var all = document.querySelectorAll('input[type=radio]');
    for (var i = 0; i < all.length && !r; i++) {
      var v = all[i].value;
      if (v === "anthropic" || v === "openai" || v === "ollama") {
        if (all[i].checked) r = all[i];
        else {
          // walk up to the shared fieldset and find its checked radio
          var fs = all[i].closest('fieldset');
          if (fs) { var c = fs.querySelector('input[type=radio]:checked'); if (c) r = c; }
        }
      }
    }
    if (r) patch.provider = r.value;
  }
  window.__citydbSettingsSave(patch);
})
"""

# js= PRE-PROCESSOR for the demo.load whose fn is _on_load. It runs in the
# browser just before the load event is sent to the server; its return list
# replaces the values sent to the server (see the single settings_state
# input). The widgets are restored SERVER-SIDE from that JSON in _on_load:
# a separate js-only load handler cannot be relied on (Gradio fires it in
# parallel with the Python handler), and a js function cannot feed an fn
# that declares no inputs — Gradio only sends the js return value when the
# handler has at least one input (verified against gradio 5.50).
_SETTINGS_RESTORE_JS = r"""
async (_win, _event_data) => {
  var saved = window.__citydbSettingsLoad ? window.__citydbSettingsLoad() : null;
  return [saved ? JSON.stringify(saved) : null];
}
"""


# Client-side drag-to-resize for the column rows marked `resizable-row`.
# Injected via gr.Blocks(js=...) because gr.HTML sanitizes its content and
# would strip <script> tags. Gradio expects a function expression of the form
# "async (_win, _event_data) => { ... }" — wrapping this as plain statements
# crashes the Svelte mount and breaks the whole UI. Do NOT name a parameter
# `window`: it would shadow the global `window` and arrive undefined.
# Runs once per page load;
# polls briefly because tab contents may render a tick after initial page load.
_RESIZE_JS = """
async (_win, _event_data) => {
  if (window.__citydbSplitsInit) return;
  window.__citydbSplitsInit = true;

  var SPECS = [
    { id: "top-row",  storage: "citydb.split.top",  minLeft: 60, minRight: 480 },
    { id: "chat-row", storage: "citydb.split.chat", minLeft: 320, minRight: 260 }
  ];

  function isCol(el) {
    return el.classList.contains("column") ||
      el.classList.contains("col") ||
      el.classList.contains("gr-column");
  }

  function setupRow(spec) {
    var row = document.getElementById(spec.id);
    if (!row || row.__splitterSet) return;

    // Resolve the columns live on every call: Svelte replaces the column
    // elements on re-renders (tab switches, streaming updates), so a one-time
    // closure capture would point at a detached node and style changes would
    // have no visible effect.
    function getCols() {
      var cs = [];
      for (var i = 0; i < row.children.length; i++) {
        var el = row.children[i];
        // A collapsed settings panel doesn't count, so the main area takes
        // the whole row while it is hidden.
        if (el.id === "settings-column" && el.classList.contains("settings-collapsed")) continue;
        if (el !== row.querySelector(".splitter") && isCol(el)) cs.push(el);
      }
      return { left: cs[0], right: cs[1] };
    }
    function hasCols() {
      var n = 0;
      for (var i = 0; i < row.children.length; i++) {
        if (isCol(row.children[i])) n++;
      }
      return n >= 2;
    }
    if (!hasCols()) return;  // columns not rendered yet — poll() retries

    row.__splitterSet = true;
    var handle = document.createElement("div");
    handle.className = "splitter";
    row.appendChild(handle);

    // Factory inline style captured from the fresh columns (Gradio:
    // "flex-grow: 1; min-width: min(220px, 100%)") — used by the dblclick
    // reset.
    var factoryStyle = getCols().left.getAttribute("style");

    function position() {
      var c = getCols();
      if (c.left) handle.style.left = c.left.getBoundingClientRect().width + "px";
      // While the settings panel is collapsed the splitter has nothing to
      // split (only one column in the row) — hide it.
      if (row.id === "top-row") {
        var s = document.getElementById("settings-column");
        handle.style.display = (s && s.classList.contains("settings-collapsed")) ? "none" : "";
      }
    }
    function clamp(w) {
      var maxW = row.getBoundingClientRect().width - spec.minRight - 12;
      return Math.max(spec.minLeft, Math.min(w, maxW));
    }
    function apply(w) {
      // gr.Row is a flexbox (not grid): pin the left column to a fixed width,
      // let the right column absorb the remaining space.
      var c = getCols();
      if (!c.left || !c.right) return;
      c.left.style.flex = "0 0 " + w + "px";
      c.left.style.width = w + "px";
      c.left.style.maxWidth = w + "px";
      c.right.style.flex = "1 1 0px";
      c.right.style.width = "auto";
      c.right.style.maxWidth = "none";
      position();
    }

    // Restore previous split (survives reloads)
    var saved = null;
    try { saved = JSON.parse(localStorage.getItem(spec.storage) || "null"); } catch (e) {}
    if (saved && typeof saved.w === "number") apply(clamp(saved.w));
    else position();
    // Exposed for window._toggleSettings: while the settings panel is
    // collapsed the main column is the only one in the row, so the usual
    // two-column apply() does not apply. __fillLeft lets it absorb the
    // whole row; __restore brings back the previously saved split.
    row.__fillLeft = function () {
      var c = getCols();
      if (!c.left) return;
      c.left.style.flex = "1 1 0px";
      c.left.style.width = "auto";
      c.left.style.maxWidth = "none";
    };
    row.__restore = function () {
      var s = null;
      try { s = JSON.parse(localStorage.getItem(spec.storage) || "null"); } catch (e) {}
      if (s && typeof s.w === "number") apply(clamp(s.w));
      else position();
    };


    handle.addEventListener("mousedown", function (e) {
      e.preventDefault();
      var c0 = getCols();
      if (!c0.left) return;
      // Dragging the top-row splitter re-expands a collapsed settings panel.
      if (spec.id === "top-row" && c0.left.classList.contains("settings-collapsed")) {
        c0.left.classList.remove("settings-collapsed");
      }
      var startX = e.clientX, startW = c0.left.getBoundingClientRect().width, lastW = startW;
      handle.classList.add("active");
      document.body.classList.add("splitting");
      function onMove(ev) {
        lastW = clamp(startW + (ev.clientX - startX));
        apply(lastW);
      }
      function onUp() {
        document.removeEventListener("mousemove", onMove);
        document.removeEventListener("mouseup", onUp);
        handle.classList.remove("active");
        document.body.classList.remove("splitting");
        try { localStorage.setItem(spec.storage, JSON.stringify({ w: lastW })); } catch (e) {}
      }
      document.addEventListener("mousemove", onMove);
      document.addEventListener("mouseup", onUp);
    });

    // Double-click resets to the default ratio
    handle.addEventListener("dblclick", function () {
      var c = getCols();
      if (!c.left || !c.right) return;
      c.left.style.cssText = factoryStyle || "";
      c.right.style.cssText = factoryStyle || "";
      try { localStorage.removeItem(spec.storage); } catch (e) {}
      position();
    });

    var rt = null;
    window.addEventListener("resize", function () {
      clearTimeout(rt);
      rt = setTimeout(function () {
        var c = getCols();
        if (c.left) apply(clamp(c.left.getBoundingClientRect().width));
      }, 120);
    });
  }

  // Rows may render a tick later (tab lazy rendering) — retry briefly.
  var tries = 0;
  (function poll() {
    var pending = SPECS.some(function (s) { return !document.getElementById(s.id); });
    SPECS.forEach(setupRow);
    if (pending && ++tries < 100) setTimeout(poll, 200);
  })();

  // ── Settings panel collapse/expand ─────────────────
  // #settings-column is an in-flow gr.Column inside #top-row. Collapsed
  // state lives in localStorage (default: expanded). While collapsed the
  // panel is hidden entirely and a "Settings" tab button appears in the
  // menu line (before Chat) to bring it back; clicking it removes the
  // tab again.
  function settingsCol() { return document.getElementById("settings-column"); }
  function settingsTabBtn() { return document.querySelector(".tab-container button.settings-tab-btn"); }
  function visibleTabNav() {
    var navs = document.querySelectorAll(".tab-container");
    for (var j = 0; j < navs.length; j++)
      if (navs[j].className.indexOf("visually-hidden") < 0) return navs[j];
    return null;
  }
  function showSettingsTab() {
    var nav = visibleTabNav();
    if (!nav || settingsTabBtn()) return;
    var b = document.createElement("button");
    b.type = "button";
    // Copy the tab buttons' class but drop "selected": the fake tab is never
    // the active tab, and keeping it would draw the selection underline.
    // Use a plain string split (no regex) so backslash escapes are not a
    // factor — className tokens are single-space separated.
    var cls = String(nav.children[0].className)
      .split(" ")
      .filter(function (t) { return t && t !== "selected"; })
      .join(" ");
    b.className = cls + " settings-tab-btn";
    b.textContent = "Settings";
    b.addEventListener("click", function () { window._toggleSettings(false); });
    nav.insertBefore(b, nav.firstChild);
  }
  function hideSettingsTab() {
    var b = settingsTabBtn();
    if (b && b.parentNode) b.parentNode.removeChild(b);
  }
  window._toggleSettings = function (force) {
    var c = settingsCol();
    if (!c) return;
    var collapsed = force === undefined ? !c.classList.contains("settings-collapsed") : force;
    c.classList.toggle("settings-collapsed", collapsed);
    try { localStorage.setItem("citydb.settings.collapsed", collapsed ? "1" : "0"); } catch (e) {}
    if (collapsed) showSettingsTab(); else hideSettingsTab();
    // While collapsed the main column is the only one in the row: let it
    // absorb the full width and hide the splitter; on expand restore the
    // previously saved split.
    setTimeout(function () {
      var r = document.getElementById("top-row");
      if (!r || !r.__fillLeft) return;
      var h = r.querySelector(":scope > .splitter");
      if (collapsed) {
        r.__fillLeft();
        if (h) h.style.display = "none";
      } else {
        if (h) h.style.display = "";
        r.__restore();
      }
    }, 60);
  };
  // Keep the fake tab in sync if Svelte re-renders the tab bar.
  (function watchTabNav() {
    if (!document.querySelector(".tab-wrapper")) { setTimeout(watchTabNav, 200); return; }
    new MutationObserver(function () {
      var c = settingsCol();
      if (c && c.classList.contains("settings-collapsed")) showSettingsTab();
    }).observe(document.querySelector(".tab-wrapper"), { childList: true, subtree: true });
  })();
  // Apply the persisted state once the panel has rendered (default: open).
  (function applySettingsState() {
    var c = settingsCol();
    if (!c) { setTimeout(applySettingsState, 200); return; }
    var collapsed = false;
    try { collapsed = localStorage.getItem("citydb.settings.collapsed") === "1"; } catch (e) {}
    if (collapsed) window._toggleSettings(true);
  })();
  // The collapse button is a plain DOM element inside the settings header
  // (see gr.HTML in app.py), so bind its click here rather than via Gradio.
  (function bindSettingsCollapse() {
    var b = document.getElementById("settings-collapse");
    if (!b) { setTimeout(bindSettingsCollapse, 200); return; }
    b.addEventListener("click", function () { window._toggleSettings(true); });
  })();

  // ── Defer the Cesium viewer start until its iframe is actually visible ──
  // The viewer iframe lives in the Chat tab. After an import it is injected
  // while the user is still on the Import tab — i.e. hidden in a 0x0
  // container. Chrome tolerates a Cesium Viewer ctor in a 0x0 container,
  // Firefox does not: the Animation widget reads its theme color via
  // getComputedStyle on the hidden element, Color.fromCssColorString("")
  // returns undefined, and the render loop dies with "An error occurred
  // while rendering. Rendering has stopped." + "_dataSourceDisplay is
  // undefined". _viewer_html() therefore emits the URL as data-src; only
  // start the iframe here once it has real size. The polling interval runs
  // until activation and is cheap enough to leave running otherwise.
  var cesiumGate = setInterval(function () {
    var f = document.getElementById("cesium-iframe");
    if (!f) return;
    // 1) Deferred first start: begin the iframe only once it has real size.
    //    (A tileset that finished generating while the viewer was not yet
    //    started is picked up by the first load — no reload needed.)
    if (f.dataset.src) {
      if (f.offsetParent === null) return;              // hidden tab (display:none)
      if (!f.getBoundingClientRect().width) return;     // 0x0 container
      f.src = f.dataset.src;
      delete f.dataset.src;
      window.__citydbPendingReload = false;
      return;
    }
    // 2) Deferred reload: _reloadTiles() was called while the (already
    //    started) iframe was hidden — reloading it now would crash Cesium
    //    the same way. Fire it once the iframe is visible again.
    if (window.__citydbPendingReload && f.offsetParent !== null) {
      window.__citydbPendingReload = false;
      var t = vizWindow();
      if (t) t.postMessage({ type: "reload_tiles" }, window.location.origin);
    }
  }, 150);
  window.__citydbCesiumGate = cesiumGate;

  // Gradio rebuilds the chatbot DOM when a follow-up query starts. Keep
  // completed answer timings display-only and restore them after that rebuild
  // without adding them to the Python conversation history.
  (function watchAnswerDurations() {
    var timings = window._answerDurations || [];
    window._answerDurations = timings;
    var timingRe = /Time to answer the question [0-9]+[.][0-9]{3} seconds/;
    function normalize(text) {
      return text.replace(timingRe, "").replace(/ +/g, " ")
        .split(String.fromCharCode(10)).join(" ")
        .split(String.fromCharCode(13)).join(" ")
        .split(String.fromCharCode(9)).join(" ").trim();
    }
    function scan() {
      document.querySelectorAll(".message-row.bot-row .prose, .message-wrap.bot .prose").forEach(function (prose) {
        var durationNode = Array.from(prose.querySelectorAll(".answer-duration"))[0];
        if (!durationNode) {
          Array.from(prose.querySelectorAll("p")).some(function (paragraph) {
            if (timingRe.test(paragraph.textContent || "")) {
              paragraph.classList.add("answer-duration");
              durationNode = paragraph;
              return true;
            }
            return false;
          });
        }
        var base = normalize(prose.textContent || "");
        if (durationNode) {
          var timing = durationNode.textContent.trim();
          if (!timings.some(function (item) { return item.base === base; })) {
            timings.push({ base: base, timing: timing });
          }
        } else {
          var saved = timings.find(function (item) { return item.base === base; });
          if (saved) {
            var paragraph = document.createElement("p");
            paragraph.className = "answer-duration";
            var emphasis = document.createElement("em");
            emphasis.textContent = saved.timing;
            paragraph.appendChild(emphasis);
            prose.appendChild(paragraph);
          }
        }
      });
    }
    var observer = new MutationObserver(function () { scan(); });
    observer.observe(document.body, { childList: true, subtree: true });
    scan();
  })();

  // ── PDF export via the native browser print dialog ─────────────────────
  // Inject the print CSS as an UNSCOPED <style> element at runtime.
  // Gradio rewrites every gr.Blocks(css=...) selector to be scoped under
  // ".gradio-container .contain" and drops @page rules — that breaks printing
  // for elements outside that scope (the footer, the body::before header).
  // The _RESIZE_JS string is passed through gr.Blocks(js=...) untouched, so a
  // style tag added here keeps @page and matches document-level elements.
  if (!document.getElementById("citydb-print-css")) {
    var st = document.createElement("style");
    st.id = "citydb-print-css";
    st.textContent = __PRINT_CSS__;
    document.head.appendChild(st);
  }

  // ── Keep the scroll position when focus falls back to <body> ─────────
  // When a focused control is disabled or removed from the DOM (the
  // "Re-assemble system prompt" button is disabled the moment it is
  // clicked), the browser moves focus to <body> and auto-scrolls so the
  // focused element is visible — i.e. it scrolls the page to another
  // position. With the assembly status box being updated in place that
  // makes the log jump around with every update. Track the last real
  // scroll position and restore it whenever focus lands on body/html.
  var lastScrollY = 0;
  window.addEventListener("scroll", function () {
    lastScrollY = window.scrollY;
  }, { passive: true });
  document.addEventListener("focusin", function (e) {
    var t = e.target;
    if (t === document.body || t === document.documentElement) {
      if (lastScrollY > 0) {
        requestAnimationFrame(function () {
          window.scrollTo(0, lastScrollY);
        });
      }
    }
  });

  // ── Keep the chat scrolled up while the answer streams ───────────────
    // Both gr.Chatbot(...) instances are built with autoscroll=False: with
    // the default (True) Gradio resets the chat's scrollTop to scrollHeight
    // on every value change. chat_stream() yields on every stream event —
    // every reasoning token, ping and status — so during a query the view
    // is yanked to the bottom tens of times a second and the user cannot
    // scroll up to read the earlier history (and Gradio 5.50's internal
    // "user scrolled up" flag is sticky, so its autoscroll stops working
    // permanently after the first scroll-up anyway).
    // So this block owns all chat scrolling:
    //   • while the user is AT the bottom → follow the stream ourselves
    //     (chatFollowToBottom, driven every frame);
    //   • once the user scrolls >60px away from the bottom → pin the view
    //     to that position and keep it there for as long as they stay up,
    //     regardless of how much content streams in;
    //   • unpin when the user scrolls back to the bottom by gesture,
    //     submits a new message, or clicks Gradio's "Scroll down" button,
    //     so the view follows the stream / the new turn again.
    var PIN_THRESHOLD = 60;   // px from the bottom = "user scrolled up"
    var chatPinned = false;
    var chatPinnedTop = 0;
    var chatFollowing = true; // at the bottom → keep following the stream
  function chatScrollEl() {
    var conv = document.querySelector('[aria-label="chatbot conversation"]');
    if (!conv) return null;
    var el = conv;
    while (el && el !== document.body) {
      if (el.scrollHeight > el.clientHeight &&
          /auto|scroll/.test(getComputedStyle(el).overflowY)) return el;
      el = el.parentElement;
    }
    return null;
  }
  function chatDistanceFromBottom(el) {
    return el.scrollHeight - el.scrollTop - el.clientHeight;
  }
  function chatRestore(el) {
    if (chatPinned && el.scrollTop !== chatPinnedTop) {
      el.scrollTop = chatPinnedTop;
    }
  }
  function chatFollowToBottom(el) {
    if (chatFollowing && !chatPinned &&
        el.scrollHeight - el.scrollTop - el.clientHeight > 2) {
      el.scrollTop = el.scrollHeight;
    }
  }
  // ── Per-element bookkeeping ─────────────────────────────────────────
  // Svelte swaps the chat's scrollable element on re-renders (tab
  // switches, the "Thinking…" bubble being replaced by the answer), so
  // every scroll operation must resolve the CURRENT live element rather
  // than a captured one. Handlers are attached per-element; the
  // MutationObserver + interval enforce the position on whatever element
  // is live right now.
  var chatObs = null;
  var chatObsEl = null;
  var chatHandlerEl = null;
  var lastGestureT = 0;   // shared: a wheel/touch/keydown stamps the time

  // Resolve the currently-live scrollable element.
  function chatLiveEl() { return chatScrollEl(); }

  // Gesture stamping. A wheel/touch/keydown fires BEFORE the scroll it
  // causes, so we only record the time here; the scroll handler below
  // decides (with the fresh position) whether it was "to the bottom".
  function chatStampGesture() { lastGestureT = performance.now(); }
  function chatGesture() {
    chatStampGesture();
    // Any input gesture while at the bottom resumes following.
    var el = chatLiveEl();
    if (el && !chatPinned && chatDistanceFromBottom(el) <= PIN_THRESHOLD) {
      chatFollowing = true;
    }
  }

  function chatAttachHandlers(el) {
    if (el === chatHandlerEl) return;
    chatHandlerEl = el;
    el.addEventListener("wheel", chatGesture, { passive: true });
    el.addEventListener("touchmove", chatGesture, { passive: true });
    // A scrollbar drag ends in a mouseup over the scrollbar itself
    // (right edge). A mouseup in the content area is a click / text
    // selection — not a scroll gesture, so it must not count (a plain
    // click must not accidentally unpin).
    el.addEventListener("mouseup", function (e) {
      var r = el.getBoundingClientRect();
      if (e.clientX >= r.right - 16) chatGesture();
    }, { passive: true });
    el.addEventListener("scroll", function () {
      // Re-resolve the live element: the scroll event may have fired on
      // a now-stale element if Svelte swapped mid-event.
      var live = chatLiveEl();
      if (!live) return;
      // At-bottom is only meaningful when a real gesture is in flight —
      // Gradio's autoscroll yank always lands exactly at the bottom but
      // is never preceded by one (and with autoscroll=False there is no
      // yank at all, so this branch mostly guards the user's own scrolls).
      var atBottom = chatDistanceFromBottom(live) <= PIN_THRESHOLD;
      var gestureAtBottom = atBottom && performance.now() - lastGestureT < 300;
      if (chatPinned) {
        // Our restore runs as a microtask right after each Svelte render
        // — before any scroll event fires — so an event that still sees
        // the pinned position is a byproduct of the restore, not input.
        if (Math.abs(live.scrollTop - chatPinnedTop) < 1) return;
        if (gestureAtBottom) {
          // Reached the bottom by an explicit gesture: the user chose to
          // follow the stream again.
          chatPinned = false;
          chatFollowing = true;
        } else if (!atBottom) {
          // User moved up OR down but did not reach the bottom: track
          // them.
          chatPinnedTop = live.scrollTop;
        } else {
          // At the bottom without a recent gesture: treat as a yank and
          // restore to the pinned position.
          chatRestore(live);
        }
      } else if (gestureAtBottom) {
        chatPinned = false;
        chatFollowing = true;
      } else if (!atBottom) {
        chatPinned = true;
        chatPinnedTop = live.scrollTop;
        chatFollowing = false;
      }
      // else: at the bottom without a gesture (user sitting at the
      // bottom) — nothing to do; the follow loop keeps the view with
      // the stream.
    }, { passive: true });
  }

  function chatAttach() {
    var el = chatScrollEl();
    if (!el) return;
    chatAttachHandlers(el);
    // Re-observe when the element swaps.
    if (el === chatObsEl) return;
    if (chatObs) chatObs.disconnect();
    chatObsEl = el;
    chatObs = new MutationObserver(function () {
      // Runs as a microtask after every Svelte DOM mutation — i.e. after
      // the content changed and before the next paint.
      var live = chatLiveEl();
      if (live && chatPinned) chatRestore(live);
    });
    chatObs.observe(el, { childList: true, subtree: true,
                          characterData: true });
  }

  // Single interval: enforce the pinned position or follow the stream on
  // whatever element is live right now. ~60fps via requestAnimationFrame
  // would be smoother, but the interval is robust to element swaps (it
  // never holds a reference) and cheap.
  setInterval(function () {
    var el = chatLiveEl();
    if (!el) return;
    if (chatPinned) chatRestore(el);
    else chatFollowToBottom(el);
  }, 16);

  function chatUnpin() {
    chatPinned = false;
    chatFollowing = true;   // follow the new turn to the bottom
  }
  // New message submitted, or the user pressed Gradio's own "Scroll down"
  // button (shown when scrolled up) → follow the bottom again.
  document.addEventListener("click", function (e) {
    var t = e.target;
    if (!t || !t.closest) return;
    if (t.closest("#send-btn")) {
      chatUnpin();
    } else if (t.closest('button[aria-label="Scroll down"]')) {
      chatUnpin();
    }
  }, { passive: true });
  document.addEventListener("keydown", function (e) {
    if (e.key === "Enter" && !e.shiftKey) {
      var t = e.target;
      // #msg-input is the wrapper div; the actual control is the
      // <textarea> inside it.
      if (t && t.closest && t.closest("#msg-input")) chatUnpin();
    }
  }, { passive: true });
  // Svelte swaps the chat element on re-renders (tab switches, streaming),
  // so resolve it lazily on every interval tick, like the splitter code.
  setInterval(chatAttach, 400);
  chatAttach();

  // ── No math rendering in the "Agent activity" trace panel ────────────
  // Gradio's markdown renderer applies KaTeX page-wide, which would mangle
  // TeX snippets inside SQL / agent output. Keep formulas there as raw
  // text: whenever a rendered .katex / .katex-display node appears in
  // #agent-trace, replace it with its TeX source (the annotation element
  // inside the (visually hidden) MathML carries it verbatim). The observer
  // is recursive — Svelte swaps the #agent-trace element itself on
  // re-renders (tab switches, streaming updates), so each fresh element
  // gets its own observer.
  var traceObservers = new WeakSet();
  function rawTex(katexEl) {
    var ann = katexEl.querySelector("annotation[encoding='application/x-tex']");
    if (ann && ann.textContent) return ann.textContent;
    var text = (katexEl.textContent || "").replace(/\\s+/g, " ").trim();
    return (text ? "\\(" + text + "\\)" : "(formula)");
  }
  function demoteMathInTrace(root) {
    var done = [];
    for (var i = 0; i < root.childNodes.length; i++) {
      var n = root.childNodes[i];
      if (n.nodeType !== 1) continue;
      var k = n.classList && (n.classList.contains("katex") ||
        n.classList.contains("katex-display")) ? n
        : n.querySelector ? n.querySelector(".katex, .katex-display") : null;
      if (!k) continue;
      var code = document.createElement("code");
      code.textContent = (k.classList.contains("katex-display") ? "$$" : "$") +
        rawTex(k) + (k.classList.contains("katex-display") ? "$$" : "$");
      k.replaceWith(code);
      done.push(code);
    }
    return done;
  }
  function watchTraceMath(el) {
    if (!el || traceObservers.has(el)) return;
    traceObservers.add(el);
    var ob = new MutationObserver(function (muts) {
      muts.forEach(function (m) {
        m.addedNodes.forEach(function (n) {
          if (n.nodeType !== 1 || !n.querySelector) return;
          if (n.classList && (n.classList.contains("katex") ||
              n.classList.contains("katex-display"))) {
            if (n.parentNode) demoteMathInTrace(n.parentNode);
          } else if (n.querySelector(".katex, .katex-display")) {
            demoteMathInTrace(n);  // katex node(s) nested in the added subtree
          }
        });
      });
    });
    ob.observe(el, { childList: true, subtree: true });
  }
  (function watchTracePoll() {
    var t = document.getElementById("agent-trace");
    if (t) {
      watchTraceMath(t);
      return; // element exists — observer now handles all streaming updates
    }
    setTimeout(watchTracePoll, 200);
  })();

  // ── Mermaid error boxes: show raw source + error message ─────────────
  // Gradio's markdown renderer calls mermaid.run() without error handling:
  // on invalid syntax Mermaid replaces the .mermaid node's content with an
  // error SVG (aria-roledescription="error", "Syntax error in text" +
  // "mermaid version X.Y.Z"). The generated source survives only in the
  // error SVG, and the on-screen message is generic.
  // Strategy: (1) as soon as a .mermaid node is added, recover its COMPLETE
  // source — the HTML parser corrupts stereotypes like "<<abstract>>" before
  // mermaid sees them — and remember it (before mermaid.run mutates the node),
  // (2) when the error SVG appears, replace the node with a descriptive
  // message and the raw source in <pre><code> so the user can read and copy it.
  //
  // Recover the exact mermaid source for a .mermaid node from the message
  // bubble's aria-label. Gradio's markdown renderer injects the fenced source
  // UNESCAPED into <div class="mermaid">, so a classDiagram stereotype such as
  // "<<abstract>>" is parsed by the HTML parser as a bogus <abstract> element
  // and the COMPLETE source never reaches the DOM node — mermaid then renders
  // (or errors on) the corrupted fragment. But the bubble element carries the
  // RAW message markdown in its aria-label ("bot's message: ```mermaid …```"),
  // uncorrupted. We extract the matching fenced block, keyed by the node's
  // position among the bubble's .mermaid nodes, and return it (or null if the
  // node has no labelled bubble, e.g. inside the agent-trace panel).
  function mermaidSourceFromLabel(node) {
    var el = node;
    while (el && el !== document.body) {
      var label = el.getAttribute ? el.getAttribute("aria-label") : null;
      if (label && /'s message:/.test(label)) {
        var fences = [];
        var re = /```mermaid\\s*\\n([\\s\\S]*?)```/g;
        var m;
        while ((m = re.exec(label)) !== null) fences.push(m[1].trim());
        if (!fences.length) return null;
        var all = el.querySelectorAll ? el.querySelectorAll(".mermaid") : [];
        var idx = 0;
        for (var k = 0; k < all.length; k++) { if (all[k] === node) { idx = k; break; } }
        return fences[idx] != null ? fences[idx] : fences[0];
      }
      el = el.parentElement;
    }
    return null;
  }
  // mermaid 11.x's run() pipeline (the path Gradio uses to render ```mermaid```
  // blocks) reads the node's innerHTML, entity-decodes it, then runs it through
  // ts-dedent, which strips the MINIMUM common leading indent. For a
  // classDiagram whose body lines are all indented >= 4 (the usual case), that
  // strips 4 spaces from every line, pushing a struct's closing brace to column
  // 0. mermaid 11's class lexer rejects an EMPTY struct whose closing } sits at
  // column 0 ("Expecting 'MEMBER', got 'STRUCT_STOP'"), so an otherwise-valid
  // diagram — one that parses fine via parse()/render() and renders on external
  // mermaid sites — fails ONLY through run(). Prepending a column-0 "%%" line
  // forces ts-dedent's min-indent to 0 (the %% line itself sits at column 0),
  // making the transform a no-op so run() sees the original indentation. "%%" is
  // a valid, inert comment in class diagrams only, so gate on that type.
  function neutralizeDedent(src) {
    var t = (src == null) ? "" : String(src);
    if (/^\\s*classDiagram\\b/i.test(t)) return "%%\\n" + t;
    return t;
  }
  // Concrete parse error for a source string: import the SAME mermaid module
  // Gradio's Vite build serves (assets/mermaid.core-<hash>.js, already cached
  // in the browser's module registry) and call mermaid.parse() — it rejects
  // with the Jison message, e.g.
  //   "Parse error on line 4: … Expecting 'STRUCT_STOP', 'MEMBER', …"
  // (Gradio's renderer calls mermaid.run() WITHOUT a catch, so that rejection
  // message is lost; the rendered error SVG only says "Syntax error in text").
  // The hashed module URL is read from the Performance Resource Timing API —
  // Gradio loads mermaid as an ESM import, so no <script> tag exposes it.
  function mermaidParseError(source) {
    return new Promise(function (resolve) {
      var done = false;
      function finish(d) { if (!done) { done = true; resolve(d); } }
      try {
        var s = String(source || "");
        if (!s.trim()) return finish("");
        // Drop the column-0 "%%" line neutralizeDedent() may have prepended —
        // it is an inert comment and not part of the generated source.
        s = s.replace(/^%%[^\\n]*\\n/, "");
        var src = null;
        var entries = performance.getEntriesByType("resource");
        for (var i = 0; i < entries.length; i++) {
          if (entries[i].name.indexOf("mermaid.core") !== -1) {
            src = entries[i].name;
            break;
          }
        }
        if (!src) return finish("");
        import(src).then(function (mod) {
          for (var k in mod) {
            var v = mod[k];
            if (v && v.default && typeof v.default.parse === "function") {
              var api = v.default;
              api.parse(s)
                .then(function () { finish(""); })
                .catch(function (e) {
                  finish(String((e && e.message) || e || "").trim());
                });
              return;
            }
          }
          finish("");
        }).catch(function () { finish(""); });
      } catch (e) { finish(""); }
    });
  }
  function mermaidFallback(mermaidNode, errSvg) {
    var source = (mermaidNode && mermaidNode.__mermaidSource != null)
      ? mermaidNode.__mermaidSource
      : "";
    var wrap = document.createElement("div");
    wrap.className = "mermaid-error-fallback";
    var msg = document.createElement("p");
    msg.className = "mermaid-fallback-msg";
    // Backup: read the error SVG's <text> nodes ("Syntax error in text"
    // header and "mermaid version X.Y.Z" are skipped — mermaid 11 does not
    // embed the parse error in the SVG, but keep this for other versions).
    function readErrDetails(svg) {
      var d = "";
      if (!svg || !svg.querySelectorAll) return d;
      var ts = svg.querySelectorAll("text");
      for (var i = 0; i < ts.length; i++) {
        var s = (ts[i].textContent || "").trim();
        if (!s) continue;
        if (/^syntax error in text$/i.test(s)) continue;
        if (/^mermaid version /i.test(s)) continue;
        d += (d ? " — " : "") + s;
      }
      return d.replace(/\\s+/g, " ").trim();
    }
    var GENERIC = "⚠️ Mermaid syntax error — the diagram could not be rendered. " +
      "The generated source is shown below; copy and fix it.";
    msg.textContent = GENERIC;
    var pre = document.createElement("pre");
    var code = document.createElement("code");
    code.textContent = source || "(source not available)";
    pre.appendChild(code);
    wrap.appendChild(msg);
    wrap.appendChild(pre);
    if (mermaidNode && mermaidNode.parentNode) mermaidNode.replaceWith(wrap);
    // Upgrade the generic message with the concrete parse error (async — the
    // mermaid module is fetched by the browser, parse() rejects with the
    // Jison message). Falls back to the generic message if anything fails.
    var d = readErrDetails(errSvg);
    if (d) msg.textContent = "⚠️ Mermaid syntax error: " + d;
    mermaidParseError(source).then(function (detail) {
      if (detail && wrap.isConnected) {
        msg.textContent = "⚠️ Mermaid syntax error: " + detail;
      }
    });
  }
  // ── Mermaid copy toolbar: [⧉ SVG] [🖼 PNG] [</> Code] above every diagram ──
  // [⧉ SVG]  → serializes the rendered <svg> (with xmlns) and writes it to the
  //            clipboard as image/svg+xml + text/plain, so it can be pasted
  //            into PowerPoint / other programs as a vector graphic.
  //            Hidden on browsers without SVG clipboard support (Firefox).
  // [🖼 PNG]  → rasterizes the SVG to a 2x PNG (white bg) + text/plain; works
  //            everywhere, including Firefox.
  // [</> Code] → copies the raw mermaid text (node.__mermaidSource, captured
  //            before mermaid mutated the node — without the dedent "%%" prefix)
  //            for pasting into an editor or an external mermaid renderer.
  // [🖼 PNG] → rasterized PNG copy (2x), works on ALL browsers incl. Firefox.
  // On browsers without image/svg+xml clipboard support (Firefox, all
  // versions) the SVG button is hidden entirely — the PNG button covers it.
  function svgClipboardSupported() {
    return !!(window.ClipboardItem && ClipboardItem.supports &&
              ClipboardItem.supports("image/svg+xml"));
  }
  function mermaidCopyButtons(node) {
    var svg = node.querySelector("svg:not([aria-roledescription='error'])");
    if (!svg || node.querySelector(".mermaid-toolbar")) return;
    var bar = document.createElement("div");
    bar.className = "mermaid-toolbar";
    function mkBtn(label, title, kind) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "mermaid-tool-btn";
      b.textContent = label;
      b.title = title;
      b.setAttribute("data-mermaid-copy", kind);
      bar.appendChild(b);
      return b;
    }
    var svgBtn = mkBtn("⧉ SVG",
      "Copy the rendered diagram as an SVG vector graphic to the clipboard. " +
      "Paste it into PowerPoint, Word, draw.io, Inkscape, Figma, etc. — it stays " +
      "sharp at any zoom level and text remains editable where supported.",
      "svg");
    mkBtn("🖼 PNG",
      "Copy the rendered diagram as a rasterized PNG image (2× resolution, white " +
      "background) to the clipboard. Paste it anywhere an image can be pasted — " +
      "email, chat, slides, documents. Works in every browser, including Firefox.",
      "png");
    mkBtn("</> Code",
      "Copy the original Mermaid source text (unrendered) to the clipboard. " +
      "Paste it into an editor, share it, or render it with any Mermaid tool " +
      "(mermaid.live, GitHub, Obsidian, ...).",
      "code");
    if (!svgClipboardSupported()) svgBtn.style.display = "none";
    svg.parentNode.insertBefore(bar, svg);
  }
  // Click handling is done via ONE delegated listener on document, not per
  // button: Gradio re-renders the chat message on each streaming chunk and
  // Svelte can swap the button's inner DOM nodes, which drops any listener
  // attached directly to a button. A document-level listener survives all of
  // that and resolves the LIVE .mermaid node / SVG at click time.
  (function mermaidCopyDelegate() {
    if (document.__mermaidCopyDelegate) return;
    document.__mermaidCopyDelegate = true;
    function flash(btn, ok) {
      if (!btn) return;
      var old = btn.textContent;
      btn.textContent = ok ? "✓" : "✗";
      setTimeout(function () { btn.textContent = old; }, 1200);
    }
    // Serialize the diagram as a SELF-CONTAINED standalone SVG.
    // Critical: mermaid keeps ALL diagram styling (fonts, node/edge classes,
    // marker colors) in a separate <style> tag in the document — selectors are
    // prefixed with the svg's id — NOT inside the <svg> element itself. A
    // plain cloneNode() export therefore loses every style: text falls back
    // to serif, edges/misdrawn splines, illegible labels. So we:
    //   1. clone the svg,
    //   2. pin explicit pixel width/height from the viewBox (the live svg
    //      uses width="100%"),
    //   3. embed the matching document <style> block inside the clone.
    function serializeStandaloneSvg(svg) {
      var vb = (svg.getAttribute("viewBox") || "").trim().split(/\\s+/).map(Number);
      var clone = svg.cloneNode(true);
      clone.setAttribute("xmlns", "http://www.w3.org/2000/svg");
      if (vb.length === 4 && vb[2] > 0 && vb[3] > 0) {
        clone.setAttribute("width", String(vb[2]));
        clone.setAttribute("height", String(vb[3]));
      }
      var id = svg.id;
      if (id) {
        var styleEl = null;
        var allStyles = document.querySelectorAll("style");
        for (var i = 0; i < allStyles.length; i++) {
          if (allStyles[i].textContent.indexOf("#" + id) !== -1) {
            styleEl = allStyles[i];
            break;
          }
        }
        if (styleEl) {
          var st = document.createElementNS("http://www.w3.org/2000/svg", "style");
          st.textContent = styleEl.textContent;
          clone.insertBefore(st, clone.firstChild);
        }
      }
      return new XMLSerializer().serializeToString(clone);
    }
    // Rasterize the SVG to a 2x PNG blob and write it to the clipboard.
    // Needed because Firefox (all versions) does NOT support image/svg+xml
    // clipboard items — the whole clipboard.write() promise rejects and the
    // clipboard is left unchanged. Chrome/Edge/Opera accept SVG natively.
    // `text` must be the SELF-CONTAINED serialization from
    // serializeStandaloneSvg() (styles embedded) or the image loses all
    // mermaid styling.
    function writePngToClipboard(svg, text) {
      var vb = (svg.getAttribute("viewBox") || "").trim().split(/\\s+/).map(Number);
      var vw = (vb.length === 4 && vb[2] > 0) ? vb[2] : svg.clientWidth;
      var vh = (vb.length === 4 && vb[3] > 0) ? vb[3] : svg.clientHeight;
      if (!vw || !vh) return Promise.reject(new Error("Cannot determine SVG size"));
      var scale = 2;
      var c = document.createElement("canvas");
      c.width = Math.round(vw * scale);
      c.height = Math.round(vh * scale);
      var ctx = c.getContext("2d");
      var img = new Image();
      return new Promise(function (resolve, reject) {
        img.onload = function () {
          ctx.fillStyle = "#ffffff";
          ctx.fillRect(0, 0, c.width, c.height);
          ctx.drawImage(img, 0, 0, c.width, c.height);
          c.toBlob(function (blob) {
            if (!blob) return reject(new Error("PNG rasterization failed"));
            navigator.clipboard.write([
              new ClipboardItem({
                "image/png":    blob,
                "text/plain":   new Blob([text], { type: "text/plain" })
              })
            ]).then(resolve, reject);
          }, "image/png");
        };
        img.onerror = function () { reject(new Error("SVG rasterization failed")); };
        img.src = "data:image/svg+xml;charset=utf-8," + encodeURIComponent(text);
      });
    }
    function copySvg(mNode) {
      var svg = mNode.querySelector("svg:not([aria-roledescription='error'])");
      if (!svg) return null;
      var text = serializeStandaloneSvg(svg);
      // Very old browsers without async clipboard.write(): best-effort text.
      if (!navigator.clipboard || !navigator.clipboard.write) {
        return navigator.clipboard
          ? navigator.clipboard.writeText(text)
          : null;
      }
      var svgWrite = navigator.clipboard.write([
        new ClipboardItem({
          "image/svg+xml": new Blob([text], { type: "image/svg+xml" }),
          "text/plain":    new Blob([text], { type: "text/plain" })
        })
      ]);
      if (!window.ClipboardItem || !ClipboardItem.supports) {
        // No supports() probe (older Chrome): try SVG, fall back to PNG if
        // the write is rejected.
        return svgWrite.catch(function (err) {
          try { return writePngToClipboard(svg, text); } catch (e) { throw err; }
        });
      }
      if (!ClipboardItem.supports("image/svg+xml")) {
        return writePngToClipboard(svg, text); // safety net; button is hidden
      }
      return svgWrite;
    }
    function copyPng(mNode) {
      var svg = mNode.querySelector("svg:not([aria-roledescription='error'])");
      if (!svg) return null;
      var text = serializeStandaloneSvg(svg);
      return writePngToClipboard(svg, text);
    }
    document.addEventListener("click", function (e) {
      var btn = e.target && e.target.closest ? e.target.closest(".mermaid-tool-btn") : null;
      if (!btn) return;
      var bar = btn.closest(".mermaid-toolbar");
      if (!bar) return;
      // The toolbar div is always a direct child of the .mermaid node, but
      // resolve defensively in case Gradio ever wraps it.
      var mNode = bar.closest(".mermaid") || bar.parentElement;
      if (!mNode) return;
      e.preventDefault();
      e.stopPropagation();
      var kind = btn.getAttribute("data-mermaid-copy");
      var p;
      try {
        p = kind === "code"
          ? navigator.clipboard.writeText(
              mNode.__mermaidSource != null ? mNode.__mermaidSource : "")
          : kind === "png"
            ? copyPng(mNode)
            : copySvg(mNode);
      } catch (err) { flash(btn, false); return; }
      if (p && p.then) {
        p.then(function () { flash(btn, true); },
               function () { flash(btn, false); });
      } else {
        flash(btn, true);
      }
    }, false);
  })();
  (function watchMermaidErrors() {
    var ob = new MutationObserver(function (muts) {
      muts.forEach(function (m) {
        m.addedNodes.forEach(function (n) {
          if (n.nodeType !== 1) return;
          // mermaid.run() mutates the .mermaid node's children in place,
          // so on later mutations the .mermaid node is an ANCESTOR of the
          // added node — check itself, ancestors, and descendants.
          var found = [];
          var anc = n;
          while (anc && anc.nodeType === 1) {
            if (anc.classList && anc.classList.contains("mermaid")) found.push(anc);
            anc = anc.parentElement;
          }
          if (n.querySelectorAll) {
            var desc = n.querySelectorAll(".mermaid");
            for (var j = 0; j < desc.length; j++) found.push(desc[j]);
          }
          for (var i = 0; i < found.length; i++) {
            var node = found[i];
            if (node.__mermaidFallbackDone) continue;
            // Capture the raw source on the node's first appearance, before
            // mermaid.run() mutates it. The canonical source comes from the
            // message bubble's aria-label (see mermaidSourceFromLabel); the
            // DOM text is only a fallback because the HTML parser corrupts
            // any "<<stereotype>>" before mermaid ever sees the node.
            if (!node.__mermaidSource &&
                !node.querySelector("svg, [id^='dmermaid'], .error-text")) {
              var full = mermaidSourceFromLabel(node);
              if (full != null) {
                // Overwrite the corrupted text synchronously so that the
                // upcoming mermaid.run() (a later microtask/rAF) reads the
                // complete source and renders the real diagram.
                // neutralizeDedent() prepends a column-0 "%%" anchor to
                // classDiagram sources so run()'s ts-dedent step becomes a
                // no-op (see that helper for the full rationale).
                node.textContent = neutralizeDedent(full);
                node.__mermaidSource = full.trim();
              } else {
                // No labelled bubble (agent-trace): best effort — unwrap the
                // bogus "<<stereotype>>" tags the parser created. Each bogus
                // element stands in for a literal "<name>" token; replace it
                // with that text and hoist its (text) children back into
                // place. Uppercase in the stereotype is unrecoverable (the
                // parser lowercases it).
                var bogus = node.querySelectorAll ? node.querySelectorAll("*") : [];
                for (var b = bogus.length - 1; b >= 0; b--) {
                  var el = bogus[b];
                  var p = el.parentNode;
                  p.insertBefore(
                    document.createTextNode("<" + el.tagName.toLowerCase() + ">"),
                    el
                  );
                  while (el.firstChild) p.insertBefore(el.firstChild, el);
                  el.remove();
                }
                node.__mermaidSource = (node.textContent || "").trim();
                // Same classDiagram dedent guard as the labelled path above.
                node.textContent = neutralizeDedent(node.__mermaidSource);
              }
            }
            // Keep mermaid as plain text in the "Agent activity" trace panel
            // (same rationale as the KaTeX demotion above): once mermaid has
            // started rendering (an svg, dmermaid wrapper, or error marker is
            // present), swap the whole node for its captured source in a
            // <pre>. The chatbot messages keep the rendered diagram.
            if (node.closest && node.closest("#agent-trace") &&
                node.querySelector("svg, [id^='dmermaid'], .error-text")) {
              node.__mermaidFallbackDone = true;
              var pre = document.createElement("pre");
              var code = document.createElement("code");
              code.textContent = (node.__mermaidSource != null)
                ? node.__mermaidSource : "(source not available)";
              pre.appendChild(code);
              if (node.parentNode) node.replaceWith(pre);
              continue;
            }
            // Mermaid 11 marks the error svg via aria-roledescription, but it
            // sets that attribute AFTER the childList mutations — so detect the
            // error through its childList-visible children instead. The
            // message is in the .error-text <text> elements; wait for those
            // before replacing (an .error-icon alone only arms the detection,
            // the texts arrive in a later mutation batch).
            var errText = node.querySelector(".error-text");
            var errAttr = node.querySelector('svg[aria-roledescription="error"]');
            if (errText || errAttr) {
              node.__mermaidFallbackDone = true;
              var mark = errText || errAttr;
              var errSvg = mark.closest ? mark.closest("svg") : (mark.ownerSVGElement || mark);
              mermaidFallback(node, errSvg);
            }
            // Success path: rendering finished with a real <svg> → attach the
            // copy toolbar right above it. Skip error nodes (detected through
            // their childList-visible markers, see above), the agent-trace
            // panel (kept as raw text), and double-insertion.
            if (!node.__mermaidButtonsDone &&
                !node.querySelector(".error-text, .error-icon, svg[aria-roledescription='error']") &&
                node.querySelector("svg") &&
                !node.querySelector(".mermaid-toolbar") &&
                !(node.closest && node.closest("#agent-trace"))) {
              node.__mermaidButtonsDone = true;
              mermaidCopyButtons(node);
            }
          }
        });
      });
    });
    ob.observe(document.body, { childList: true, subtree: true });
  })();

  // window.print() renders whatever is already in the DOM — Gradio's
  // markdown renderer (KaTeX for $$…$$, mermaid for ```mermaid``` blocks)
  // has produced the final HTML/SVG, so the print CSS (see _PRINT_CSS above)
  // is all that is needed. A short delay lets a still-streaming answer settle
  // before the print dialog opens.
  (function () {
    var printButton = document.getElementById("export-pdf-btn");
    if (printButton) {
      var hint = "Print conversation (or save as PDF)";
      printButton.title = hint;
      var innerButton = printButton.querySelector("button");
      if (innerButton) innerButton.title = hint;
    }
  })();

  window._exportPdf = function () {
    var now = new Date();
    // Date getters and toLocaleTimeString() use the browser's local timezone.
    var printDateTime = now.getFullYear() + "-" +
      String(now.getMonth() + 1).padStart(2, "0") + "-" +
      String(now.getDate()).padStart(2, "0") + ", " +
      now.toLocaleTimeString();
    document.body.setAttribute(
      "data-print-title",
      "3DCityDB-MCP — Chat-Export — " + printDateTime +
      " (__VERSIONS__)"
    );
    var modelControl = document.querySelector("#model-dropdown input") ||
      document.querySelector("#model-dropdown [role='combobox']");
    var model = modelControl && modelControl.value ? modelControl.value : "unknown model";
    document.querySelectorAll(".message-row.bot-row, .message-wrap.bot").forEach(function (node) {
      node.setAttribute("data-model", model);
    });
    var prev = document.title;
    document.title = "3DCityDB-Chat-" + new Date().toISOString().slice(0, 10);
    setTimeout(function () {
      window.print();
      // Restore after the print dialog closed (some browsers fire
      // afterprint; do it both ways to be safe).
      document.title = prev;
    }, 300);
  };
  window.addEventListener("afterprint", function () {
    document.title = "3DCityDB-MCP";
    document.body.removeAttribute("data-print-title");
  });

  // ── 3D viewer bridge (used when ENABLE_VIZ is on) ─────────────────────────
  // Lives here and not in a gr.HTML <script>: Gradio strips those, which
  // left window._sendHighlight undefined. The viewer iframe is served from
  // this same origin, so messages are addressed to it explicitly.
  function vizWindow() {
    var iframe = document.getElementById("cesium-iframe");
    return iframe && iframe.contentWindow ? iframe.contentWindow : null;
  }
  window._sendHighlight = function (payload) {
    var target = vizWindow();
    if (!target) return;
    // Tri-state mode: "set" highlights + flies, "clear" clears, "keep" (default
    // for a missing field) leaves the current highlight alone. The old code
    // posted "clear" for any empty buildings list, so a screenshot-only /
    // camera-only / text-only turn wiped a previous turn's highlight.
    var mode = (payload && payload.mode) || "keep";
    if (mode === "clear") {
      target.postMessage({ type: "clear" }, window.location.origin);
    } else if (mode === "set") {
      target.postMessage(
        { type: "highlight",
          buildings: (payload && payload.buildings) || [],
          centroid: (payload && payload.centroid) || null,
          missing: (payload && payload.missing) || [],
          not_tileable: (payload && payload.not_tileable) || [] },
        window.location.origin
      );
    }
    // Flood scene (flood-bridge.js): sent after the highlight so the scene
    // can colour on top of it and own the camera for focus buildings.
    if (payload && payload.flood) {
      console.log("[chat] sending flood scene to the viewer:", payload.flood.level);
      target.postMessage(
        Object.assign({ type: "flood", centroid: payload.centroid || null }, payload.flood),
        window.location.origin
      );
    }
    if (payload && payload.scratchpad) window._sendScratchpad(payload.scratchpad);
  };
  // ── Viewer command loop (screenshot-bridge.js): fly_to / capture ──────────
  // The blocking agent tools (fly_to, capture_viewer_screenshot) enqueue a
  // command and wait. This loop polls /viz/commands for our user id, runs the
  // command in the Cesium iframe via postMessage, and posts the iframe's
  // "viz-result" reply back to /viz/ack. Only one command is in flight at a
  // time (the server FIFOs them), so a single sequential poller is enough.
  var _vizCmdInFlight = false;
  function _vizUserId() {
    try { return localStorage.getItem("citydb_user_id") || ""; } catch (e) { return ""; }
  }
  async function _vizPollOnce() {
    var uid = _vizUserId();
    if (!uid) return;
    var res;
    try { res = await fetch("/viz/commands?user=" + encodeURIComponent(uid)); }
    catch (e) { return; }
    if (!res.ok) return;
    var body = await res.json();
    var cmd = body && body.cmd;
    if (!cmd) return;
    var target = vizWindow();
    if (!target) return;  // iframe not up yet; retried on the next poll
    _vizCmdInFlight = true;
    try {
      if (cmd.type === "fly") target.postMessage(
        { type: "fly", cmd_id: cmd.cmd_id, centroid: cmd.payload.centroid },
        window.location.origin);
      else if (cmd.type === "zoom") target.postMessage(
        { type: "zoom", cmd_id: cmd.cmd_id, zoom_m: cmd.payload.zoom_m },
        window.location.origin);
      else if (cmd.type === "view") target.postMessage(
        { type: "view", cmd_id: cmd.cmd_id, params: cmd.payload },
        window.location.origin);
      else if (cmd.type === "look") target.postMessage(
        { type: "look", cmd_id: cmd.cmd_id, position: cmd.payload.position,
          look_at: cmd.payload.look_at },
        window.location.origin);
      else if (cmd.type === "screenshot") target.postMessage(
        { type: "screenshot", cmd_id: cmd.cmd_id }, window.location.origin);
      else if (cmd.type === "clear_highlight") target.postMessage(
        { type: "clear_highlight", cmd_id: cmd.cmd_id }, window.location.origin);
    } finally { _vizCmdInFlight = false; }
  }
  // Exposed on window (like _sendHighlight / _sendScratchpad) so the viewer
  // -> parent message listener below can call it; this script is a module, so
  // a bare `function _vizAck` would be local to this scope and invisible there.
  window._vizAck = function (data) {
    var uid = _vizUserId();
    fetch("/viz/ack", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ user: uid, cmd_id: data.cmd_id, ok: !!data.ok,
                             message: data.message || null,
                             image: data.type === "viz-result" ? data.image || null : null }),
    }).catch(function () {});
  }
  window.__vizPollTimer = setInterval(_vizPollOnce, 400);
  // Spatial scratchpad (scratchpad-bridge.js): the user's saved items. The
  // last list is kept, so a viewer that loads later can ask for it again.
  window._sendScratchpad = function (payload) {
    // kept for a viewer that loads later, without the one-off notice
    window.__citydbScratchpad = Object.assign({}, payload, { notice: null });
    var target = vizWindow();
    if (!target) return;
    target.postMessage(Object.assign({ type: "scratchpad" }, payload), window.location.origin);
  };
  // Export from the viewer's item list: the server puts the file into the
  // scratch_state payload once; it is saved here and not passed on.
  window._downloadScratchpad = function (exp) {
    if (!exp || !exp.data) return;
    var name = /^[A-Za-z0-9_.-]{1,80}$/.test(exp.filename || "") ? exp.filename : "scratchpad.json";
    var blob = new Blob([JSON.stringify(exp.data, null, 2)], { type: "application/json" });
    var a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = name;
    document.body.appendChild(a);
    a.click();
    setTimeout(function () { URL.revokeObjectURL(a.href); a.remove(); }, 1000);
  };
  window._reloadTiles = function () {
    var f = document.getElementById("cesium-iframe");
    if (!f || f.offsetParent === null) {
      // The viewer tab is hidden: reloading the iframe now would (re)start
      // Cesium in a 0x0 container and crash it (Firefox). Defer — the gate
      // interval fires the reload once the iframe is visible again.
      window.__citydbPendingReload = true;
      return;
    }
    var target = vizWindow();
    if (target) target.postMessage({ type: "reload_tiles" }, window.location.origin);
  };

  // Viewer -> parent: a selection made in the 3D view (select-bridge.js),
  // relayed into the hidden `selection_sink` textbox so Gradio's Python side
  // can react to it. Only accepted from the viewer iframe itself, same origin.
  window.addEventListener("message", function (event) {
    if (event.origin !== window.location.origin) return;
    var iframe = document.getElementById("cesium-iframe");
    if (!iframe || event.source !== iframe.contentWindow) return;
    var data = event.data;
    if (!data) return;
    if (data.type === "selection") {
      var ta = document.querySelector("#selection-sink textarea");
      if (!ta) return;
      ta.value = JSON.stringify(data);
      ta.dispatchEvent(new Event("input", { bubbles: true }));
    } else if (data.type === "scratchpad-ready") {
      if (window.__citydbScratchpad) window._sendScratchpad(window.__citydbScratchpad);
    } else if (data.type === "scratchpad-action") {
      var sink = document.querySelector("#scratch-sink textarea");
      if (!sink) return;
      var msg = { action: data.action, name: data.name, t: data.t };
      if (data.action === "import" && typeof data.content === "string") msg.content = data.content;
      sink.value = JSON.stringify(msg);
      sink.dispatchEvent(new Event("input", { bubbles: true }));
    } else if (data.type === "selection_done") {
      // "Finish" in the viewer's selection panel: the selection itself was
      // already synced (every add/remove posts immediately), this is just
      // "I'm done, take me to the chat" — move focus to the message box.
      var input = document.querySelector("#msg-input textarea");
      if (input) input.focus();
    } else if (data.type === "viz-result") {
      // A viewer command (fly / screenshot) finished; ack it to the server so
      // the blocking agent tool can return. (screenshot-bridge.js)
      if (window._vizAck) window._vizAck(data);
    }
  });

  // ── Per-user settings persistence ─────────────────────────────────────────
  // The settings panel's values are saved to localStorage keyed by the user
  // id, so a page reload restores them. The server-side LLM base URLs are
  // stored alongside so a later .env change can be detected and reported.
  window.__citydbSettingsKey = function () {
    var uid = "";
    try { uid = localStorage.getItem("citydb_user_id") || ""; } catch (e) {}
    return uid ? "citydb.settings." + uid : null;
  };
  window.__citydbSettingsLoad = function () {
    var key = window.__citydbSettingsKey();
    if (!key) return null;
    try { return JSON.parse(localStorage.getItem(key) || "null"); } catch (e) { return null; }
  };
  window.__citydbSettingsSave = function (patch) {
    var key = window.__citydbSettingsKey();
    if (!key || !patch) return;
    var s;
    try { s = JSON.parse(localStorage.getItem(key) || "{}"); } catch (e) { s = {}; }
    Object.keys(patch).forEach(function (k) { s[k] = patch[k]; });
    // Record the server-side LLM base URLs next to the settings (fetched
    // once per page load, see below) so a later .env change can be reported
    // on the next load; keep a previous snapshot if the fetch has not
    // resolved yet.
    var urls = window.__citydbBaseUrls || (s.openai_base_url || s.ollama_base_url ?
      { openai: s.openai_base_url, ollama: s.ollama_base_url } : null);
    if (urls) { s.openai_base_url = urls.openai || ""; s.ollama_base_url = urls.ollama || ""; }
    try { localStorage.setItem(key, JSON.stringify(s)); } catch (e) {}
  };
  // One-time fetch of the server's current LLM base URLs (no keys) so they
  // can be stored with the per-user settings (see __citydbSettingsSave).
  (function () {
    try {
      fetch("/api/llm-base-urls")
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (urls) { if (urls) window.__citydbBaseUrls = urls; })
        .catch(function () {});
    } catch (e) {}
  })();
}
""".replace("__PRINT_CSS__", json.dumps(_PRINT_CSS)).replace(
    "__VERSIONS__",
    "MCP Server v" + get_mcp_version() + " \u00b7 ChatBot v" + CHATBOT_VERSION,
)


def build_ui() -> gr.Blocks:
    detected_provider = detect_default_provider()
    initial_provider = detected_provider or "anthropic"
    initial_models = models_for_provider(initial_provider)
    initial_model = initial_models[0] if initial_models else ""
    no_provider = detected_provider is None
    initial_is_ollama = initial_provider == "ollama"
    initial_openai_ollama = initial_provider == "openai" and bool(get_openai_ollama_models())
    if initial_is_ollama and not initial_models:
        initial_dynamic_warn = "No models found — is OLLAMA_BASE_URL set and reachable?"
    elif initial_is_ollama and initial_model:
        initial_dynamic_warn = profile_for_model(initial_model).warning
    else:
        initial_dynamic_warn = ""
    initial_model_info = (
      "Detected Ollama through OPENAI_BASE_URL; models were downloaded from the Ollama server."
      if initial_openai_ollama
      else "Type a custom model name when using OPENAI_BASE_URL to point at vLLM, llama.cpp, or another OpenAI-compatible server."
    )

    with gr.Blocks(
        title="3DCityDB-MCP",
        theme=gr.themes.Soft(
            primary_hue="slate",
            font=[gr.themes.GoogleFont("Open Sans"), "ui-sans-serif", "sans-serif"],
            font_mono=[gr.themes.GoogleFont("JetBrains Mono"), "ui-monospace", "monospace"],
        ),
        # Gradio's default centers content in a ~1280px column, leaving wide
        # side margins — a real loss with ENABLE_VIZ, where that space is
        # split between chat and an already-small 3D view. fill_width alone
        # doesn't override the theme's own inner max-width on
        # .gradio-container/.contain, hence the explicit rule via `head=`
        # below: selectors passed through `css=` get rewritten by Gradio to
        # nest under `.gradio-container .contain`, which would turn a rule
        # targeting `.gradio-container` itself into a non-matching, wrongly
        # nested selector (see the _PRINT_CSS comment above for the same
        # issue) — `head=` injects into <head> unscoped, so it isn't rewritten.
        fill_width=True,
        # Stale-prompt popup: a top-level gr.Column styled as a full-page
        # fixed overlay (see #stale-prompt-modal in build_ui). head= is used
        # because css= selectors get scoped under .gradio-container .contain,
        # which would clip a position:fixed rule. The inner card is the
        # .sp-card column; its buttons are real Gradio buttons wired in
        # build_ui ("Not now" hides the modal, "Yes" starts the re-assembly
        # stream directly and just switches to the System Prompt tab).
        head=(
            "<style>.gradio-container, .contain { max-width: 100% !important; } "
            "#top-row, #chat-row { max-width: 100% !important; } "
            "#stale-prompt-modal { position: fixed !important; inset: 0 !important; "
            "z-index: 10000 !important; display: flex !important; align-items: center !important; "
            "justify-content: center !important; padding: 24px !important; "
            "background: rgba(15,23,42,.55) !important; margin: 0 !important; } "
            # The visible card (text + buttons) is one inner gr.Column with
            # the sp-card class (a direct child of the overlay column, which
            # is only the dimmed backdrop). Gradio columns carry
            # flex: 1 1 auto, so without flex:none the card stretches to
            # the full viewport height; max-width keeps it a compact card.
            "#stale-prompt-modal .sp-card { background: #fff; color: #0f172a; "
            "border-radius: 12px; padding: 22px 24px; max-width: 540px; "
            "width: 100%; flex: none !important; "
            "box-shadow: 0 12px 40px rgba(0,0,0,.35); } "
            "#stale-prompt-modal button { max-width: none !important; } "
            "</style>"
        ),
        js=_RESIZE_JS,
        css="""
        /* gr.Textbox(visible=False) is not just CSS-hidden by Gradio 5 — the
           whole component (including its <textarea>) is never mounted in the
           DOM. select-bridge.js's reverse channel needs a real, queryable
           textarea to write into, so selection-sink is visible=True and
           hidden this way instead: present in the DOM, invisible to the eye. */
        #selection-sink, #scratch-sink, #scratch-state, #settings-state { position: absolute !important; width: 1px !important; height: 1px !important;
          padding: 0 !important; margin: -1px !important; overflow: hidden !important; opacity: 0 !important; }
        .header-bar { background: #1e293b; padding: 16px 24px; border-radius: 8px; margin-bottom: 8px; }
        .header-bar h1 { color: #f8fafc; margin: 0; font-size: 1.4rem; }
        .header-bar p  { color: #94a3b8; margin: 4px 0 0; font-size: 0.85rem; }
        #send-btn, #stop-btn { min-width: 48px !important; width: 48px !important; padding: 0 !important; font-size: 1.1rem !important; }
        #set-temperature-checkbox {
          align-self: center !important;
          display: flex !important;
          align-items: center !important;
        }
        #set-temperature-checkbox label {
          white-space: nowrap !important;
          align-items: center !important;
          margin: 0 !important;
        }
        .temperature-row,
        #set-temperature-checkbox,
        #set-temperature-checkbox .wrap {
          overflow: visible !important;
          background: transparent !important;
          background-color: transparent !important;
          background-image: none !important;
          border: 0 !important;
          box-shadow: none !important;
          padding-top: 0 !important;
          padding-bottom: 0 !important;
          min-height: 0 !important;
        }
        #set-temperature-checkbox * {
          background: transparent !important;
          background-color: transparent !important;
          background-image: none !important;
        }
        .temperature-row { flex-wrap: nowrap !important; }
        .temperature-row > div:first-child {
          background: transparent !important;
          background-color: transparent !important;
          background-image: none !important;
          border: 0 !important;
          box-shadow: none !important;
        }
        .temperature-row > div:first-child * {
          background: transparent !important;
          background-color: transparent !important;
          background-image: none !important;
          border-color: transparent !important;
          box-shadow: none !important;
        }
        .temperature-row input[type="number"] {
          background: #ffffff !important;
          border: 1px solid #d1d5db !important;
          border-radius: 8px !important;
          box-shadow: 0 1px 2px rgba(0, 0, 0, 0.05) !important;
        }
        #set-temperature-checkbox input[type="checkbox"] {
          appearance: auto !important;
          width: 16px !important;
          height: 16px !important;
          margin: 0 8px 0 0 !important;
          border: 1px solid #cbd5e1 !important;
          border-radius: 4px !important;
          background: #ffffff !important;
          accent-color: #2563eb !important;
        }
        .answer-duration { font-size: 0.78em !important; color: #64748b; }

        /* ── Agent trace: light mode (default) ───────────────────── */
        #agent-trace {
            max-height: """ + ("300px" if ENABLE_VIZ else "600px") + """; overflow-y: auto;
            font-size: 0.82rem; line-height: 1.6;
            background: #f8fafc;
            border: 1px solid #cbd5e1;
            border-radius: 6px; padding: 10px 14px;
            color: #1e293b;
            font-family: "JetBrains Mono", "Fira Code", ui-monospace, monospace;
        }
        #agent-trace strong { color: #0369a1; }
        #agent-trace code { background: #e2e8f0; color: #374151; border-radius: 3px; padding: 1px 4px; font-size: 0.78rem; }
        #agent-trace pre {
            background: #f1f5f9 !important;
            border: 1px solid #cbd5e1;
            border-radius: 4px; padding: 8px 12px; overflow-x: auto; color: #1e293b;
        }
        #agent-trace pre code { background: transparent; padding: 0; color: inherit; }
        #agent-trace table { border-collapse: collapse; width: 100%; margin-top: 4px; }
        #agent-trace th { background: #e2e8f0; color: #0369a1; text-align: left; padding: 4px 8px; border: 1px solid #cbd5e1; font-size: 0.78rem; }
        #agent-trace td { padding: 3px 8px; border: 1px solid #e2e8f0; color: #374151; font-size: 0.78rem; }
        #agent-trace tr:nth-child(even) td { background: #f1f5f9; }
        #agent-trace tr:nth-child(odd)  td { background: #ffffff; }
        #agent-trace hr { border: none; border-top: 1px solid #e2e8f0; margin: 8px 0; }
        #agent-trace blockquote { border-left: 3px solid #93c5fd; margin: 4px 0; padding: 4px 10px; color: #64748b; }
        #agent-trace::-webkit-scrollbar { width: 6px; }
        #agent-trace::-webkit-scrollbar-track { background: #f1f5f9; }
        #agent-trace::-webkit-scrollbar-thumb { background: #94a3b8; border-radius: 3px; }
        .trace-panel-label { font-weight: 600; font-size: 0.9rem; color: #0369a1; }

        /* ── Agent trace: dark mode (Gradio adds .dark to <html>) ── */
        .dark #agent-trace {
            background: #0f172a;
            border-color: #1e293b;
            color: #cbd5e1;
        }
        .dark #agent-trace strong { color: #7dd3fc; }
        .dark #agent-trace code { background: #1e293b; color: #94a3b8; }
        .dark #agent-trace pre { background: #1e293b !important; border-color: #334155; color: #e2e8f0; }
        .dark #agent-trace th { background: #1e293b; color: #7dd3fc; border-color: #334155; }
        .dark #agent-trace td { border-color: #1e293b; color: #cbd5e1; }
        .dark #agent-trace tr:nth-child(even) td { background: #0f172a; }
        .dark #agent-trace tr:nth-child(odd)  td { background: #111827; }
        .dark #agent-trace hr { border-top-color: #1e293b; }
        .dark #agent-trace blockquote { border-left-color: #334155; color: #94a3b8; }
        .dark #agent-trace::-webkit-scrollbar-track { background: #0f172a; }
        .dark #agent-trace::-webkit-scrollbar-thumb { background: #334155; }
        .dark .trace-panel-label { color: #7dd3fc; }

        /* ── Log nav (above trace title) ─────────────────────────── */
        .log-nav-header { display:flex; align-items:center; justify-content:space-between; margin-bottom:4px; }
        .log-nav-header .trace-panel-label { margin:0; }
        .log-nav-controls { display:flex; align-items:center; gap:4px; }
        .log-nav-btn { min-width:32px !important; max-width:32px !important; padding:0 !important; height:28px !important; font-size:0.9rem !important; }

        /* Settings panel (in-flow column, collapsible).
           Styled as a boxed panel so it reads as a settings area even
           without Gradio's sidebar chrome. While collapsed the whole
           panel is hidden and a "Settings" tab (injected by _RESIZE_JS)
           appears in the menu line to bring it back (state in
           localStorage, default open). getCols() skips the panel while
           collapsed so the main area takes the full row width. */
        #settings-column {
            background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 8px;
            padding: 6px 12px 12px 12px; align-self: flex-start;
        }
        .dark #settings-column { background: #0f172a; border-color: #1e293b; }
        #settings-column > .block:first-child { margin-top: 0 !important; }
        /* "Settings" heading + collapse button on one line */
        #settings-column .settings-header {
            display: flex; align-items: center; gap: 10px;
            margin: 0 0 8px 0;
        }
        #settings-column .settings-header h3 {
            font-size: 1.15rem; font-weight: 600; line-height: 1.2;
        }
        .settings-collapse-btn {
            border: 1px solid #cbd5e1; background: #f8fafc; color: #475569;
            border-radius: 4px; font-size: 0.72rem; line-height: 1;
            padding: 4px 10px; cursor: pointer;
        }
        .settings-collapse-btn:hover { background: #e2e8f0; border-color: #94a3b8; }
        .dark .settings-collapse-btn { background: #1e293b; color: #cbd5e1; border-color: #334155; }
        .dark .settings-collapse-btn:hover { background: #334155; }
        #settings-column.settings-collapsed {
            display: none !important;
        }

        /* ── Resizable column sections ─────────────────────────── */
        .resizable-row { position: relative; }
        /* Under the chat input: the context bar takes the width, the
           "New conversation" button keeps its own height, centred. */
        .resizable-row > div { min-width: 0 !important; }
        .splitter {
            position: absolute; top: 0; width: 8px; height: 100%;
            transform: translateX(-50%);
            cursor: col-resize; z-index: 30;
        }
        .splitter::after {
            content: ""; display: block; width: 2px; height: 100%;
            margin: 0 auto; background: transparent;
            transition: background 0.15s ease;
        }
        .splitter:hover::after, .splitter.active::after { background: #3b82f6; }
        body.splitting, body.splitting * { cursor: col-resize !important; user-select: none !important; }
        body.splitting iframe { pointer-events: none; }
        /* ── Mermaid error fallback (injected by _RESIZE_JS) ────────── */
        .mermaid-error-fallback { border: 1px solid #fca5a5; background: #fef2f2; border-radius: 6px; padding: 10px 12px; margin: 10px 0; }
        .mermaid-error-fallback .mermaid-fallback-msg { margin: 0 0 8px 0; font-size: 0.85rem; font-weight: 600; color: #b91c1c; }
        .mermaid-error-fallback pre { margin: 0; white-space: pre-wrap; word-break: break-word; background: #fff; border: 1px solid #fecaca; border-radius: 4px; padding: 8px; font-size: 0.8rem; }
        .dark .mermaid-error-fallback { background: #450a0a; border-color: #7f1d1d; }
        .dark .mermaid-error-fallback .mermaid-fallback-msg { color: #fca5a5; }
        .dark .mermaid-error-fallback pre { background: #1e293b; border-color: #7f1d1d; color: #e2e8f0; }

        /* ── Mermaid copy toolbar (inserted by _RESIZE_JS) ─────────── */
        .mermaid-toolbar { display: flex; justify-content: flex-end; gap: 4px; margin: 0 0 4px 0; }
        .mermaid-tool-btn {
            border: 1px solid #cbd5e1; background: #f8fafc; color: #475569;
            border-radius: 4px; font-size: 0.72rem; line-height: 1;
            padding: 3px 8px; cursor: pointer;
        }
        .mermaid-tool-btn:hover { background: #e2e8f0; border-color: #94a3b8; }
        .dark .mermaid-tool-btn { background: #1e293b; color: #cbd5e1; border-color: #334155; }
        .dark .mermaid-tool-btn:hover { background: #334155; }

                /* Viewer screenshots in the chat: show them larger.
                   Gradio's default chatbot CSS caps every markdown image at a ~387 px
                   square (max-width AND max-height), so a capture is squeezed into a
                   squarish thumbnail even when the bubble has plenty of horizontal
                   room. Screenshots are the one image kind that is always a
                   full-viewport capture, so let them fill the bubble width (capped at
                   760 px) and drop the height cap so the aspect ratio is preserved.
                   In a narrow column they simply stay 100 % of that column, so this
                   only visibly enlarges them when there is room. */
                .message-row img[src^="/screenshots/"],
                .message-wrap img[src^="/screenshots/"] {
                    width: 100% !important;
                    max-width: 760px !important;
                    max-height: none !important;
                    height: auto !important;
                    margin: 6px auto !important;
                    border: 1px solid #cbd5e1;
                    border-radius: 6px;
                }
                .dark .message-row img[src^="/screenshots/"],
                .dark .message-wrap img[src^="/screenshots/"] { border-color: #334155; }

                /* NOTE: the @media print / PDF-export styles are injected at runtime
           as an unscoped <style> element via _RESIZE_JS (see _PRINT_CSS above).
           Gradio's gr.Blocks(css=...) rewrites every selector to be scoped
           under .gradio-container .contain and drops @page rules, which would
           break printing of elements outside that scope (footer, body::before). */
        """,
    ) as demo:

        with gr.Row(elem_classes="header-bar"):
            gr.HTML(
                "<h1>3DCityDB v5 MCP Server and Chatbot</h1>"
                "<p>Natural-language interface for CityGML-based 3D city models "
                f"&nbsp;&middot;&nbsp; 3DCityDB MCP Server v{get_mcp_version()} "
                f"&nbsp;&middot;&nbsp; ChatBot v{CHATBOT_VERSION} "
                f"&nbsp;&middot;&nbsp; {'Fullstack' if VARIANT == 'fullstack' else 'BYOD'} mode</p>"
            )

        if no_provider:
            gr.HTML(
                '<div style="background:#fee2e2;border:1px solid #fca5a5;border-radius:8px;'
                'padding:12px 16px;margin-bottom:8px;color:#991b1b;font-size:0.9rem;">'
                "<strong>No LLM provider configured.</strong> "
                "Set at least one of <code>ANTHROPIC_API_KEY</code>, <code>OPENAI_API_KEY</code> "
                "(or <code>OPENAI_BASE_URL</code> for a local OpenAI-compatible server), "
                "or <code>OLLAMA_BASE_URL</code> (reachable) "
                "in your <code>.env</code> file and restart the server."
                "</div>"
            )

        reload_tiles_state = gr.State(0) if ENABLE_VIZ else None


        with gr.Row(elem_classes="resizable-row", elem_id="top-row"):

            # -- Settings panel (in-flow, collapsible) ---------------------
            # Restored as a real gr.Column (instead of a fixed gr.Sidebar) so
            # #top-row keeps its drag splitter and sits below the header; the
            # panel can be collapsed into a "Settings" tab in the menu line (JS in _RESIZE_JS,
            # state persisted in localStorage; default: expanded).
            with gr.Column(scale=1, elem_id="settings-column"):
                # Settings heading + collapse button share one line so the
                # button doesn't waste a row of its own. Collapsing hides the
                # panel and inserts a "Settings" tab into the menu line
                # (JS in _RESIZE_JS; state in localStorage).
                gr.HTML(
                    '<div class="settings-header">'
                    "<h3 style=\"margin:0;\">Settings</h3>"
                    '<button id="settings-collapse" type="button" class="settings-collapse-btn">'
                    "\u25b4 Collapse</button>"
                    "</div>"
                )
                provider_radio = gr.Radio(
                    choices=["anthropic", "openai", "ollama"],
                    value=initial_provider,
                    label="Provider / API",
                )
                model_dropdown = gr.Dropdown(
                    choices=initial_models,
                    value=initial_model,
                    label="Model",
              elem_id="model-dropdown",
                    allow_custom_value=True,
                    info=initial_model_info,
                )
                dynamic_warn = gr.Markdown(
                    visible=initial_is_ollama,
                    value=initial_dynamic_warn,
                )
                refresh_ollama_btn = gr.Button(
              "Refresh models", size="sm", visible=initial_is_ollama or initial_openai_ollama
                )
                with gr.Row(equal_height=True, elem_classes="temperature-row"):
                    set_temperature_checkbox = gr.Checkbox(
                    label="Set temperature",
                    value=False,
                    scale=0,
                  min_width=150,
                  elem_id="set-temperature-checkbox",
                    )
                    temperature_slider = gr.Number(
                  minimum=0.0, maximum=1.0, step=0.05,
                  value=0.1, label="", show_label=False, interactive=False,
                  scale=0,
                  min_width=100,
                    )
                thinking_dropdown = gr.Dropdown(
                    choices=["off", "low", "medium", "high"]
                  + (["max"] if initial_provider == "openai" else []),
                    # Default to a moderate reasoning level for both providers.
                    # "max"/"high" break tool-calling on small models (especially
                    # via OpenAI-compatible endpoints with reasoning_effort), so
                    # "medium" is the safe default.
                    value="medium",
                    label="Thinking",
              info="Reasoning level for thinking-capable models: Ollama uses "
                    "think; OpenAI-compatible endpoints use reasoning_effort. "
                    "off / low / medium / high"
                    + (" (incl. max)" if initial_provider == "openai" else "")
                    + ". Slower but more thorough.",
                )
                prompt_mode_radio = gr.Radio(
                    choices=["auto", "compact", "full"],
                    value="auto",
                    label="Prompt mode",
                    info="Auto picks compact for small local models. Override for complex queries.",
                )
                story_checkbox = gr.Checkbox(
                    label="Keep a distilled summary of how the answer was found",
                    value=True,
                    visible=initial_is_ollama or initial_provider == "openai",
                    info="After each turn that used the database, distills the successful path "
                     "(purpose + working SQL + short result) into a compact story carried "
                     "into later turns, so follow-ups can adapt earlier queries. "
                     "Adds one extra blocking generation per tool-using turn.",
                )
                full_lists_checkbox = gr.Checkbox(
                    label="Show every row in result tables",
                    value=True,
                    info="Lists all rows (e.g. every building ID) in the answer's table. "
                     "Unchecked: results with more than 10 rows show 5 example rows, which "
                     "answers faster. The full result is attached below the answer as "
                     "CSV and JSON either way.",
                )
                reasoning_replay_checkbox = gr.Checkbox(
                    label="Include all reasoning steps in context",
                    value=False,
                    visible=initial_is_ollama or initial_provider == "openai",
                    info="Feeds each turn's full reasoning trace back into context on later "
                     "turns. Increases token usage significantly.",
                )
                num_ctx_dropdown = gr.Dropdown(
                    choices=_CTX_OPTIONS,
                    value=_CTX_DEFAULT,
                    label="Context window (Ollama)",
                    visible=initial_is_ollama,
                    info="Tokens available to the model. 128K recommended for complex queries.",
                )
                reset_btn = gr.Button("New conversation", size="sm")
                context_bar = gr.HTML(
                    value="",
                    elem_id="context-bar",
                )
                gr.Markdown("---")
                status_bar = gr.HTML(value=get_status_html(initial_provider, initial_model))
                gr.Markdown(
                    "**API keys** are read from environment variables:  \n"
                    "`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`,  \n"
                    "`OLLAMA_BASE_URL`  \n"
                    "Set `OPENAI_BASE_URL` to route the OpenAI provider to vLLM, "
                    "llama.cpp, or another OpenAI-compatible server."
                )


            # ── Main area ─────────────────────────────────────────────────────

            with gr.Column(scale=4):

                # Stale-prompt popup (top level — must NOT live inside a tab;
                # components in a non-selected tab are not mounted at all, so
                # the modal has to be a direct child of this column). It is a
                # plain gr.Column styled as a full-page fixed overlay by the
                # #stale-prompt-modal rule in the gr.Blocks head= CSS above —
                # NOT a gr.HTML: gr.HTML renders into an iframe (a fixed
                # overlay would be clipped) and strips <script> tags (the
                # buttons could never reach the page). The buttons are real
                # Gradio buttons: the .select() handlers on the Chat /
                # System Prompt tabs open it, "Not now" hides it (wired
                # just below), and "Yes" starts the re-assembly stream
                # directly (wired at the System Prompt tab where the
                # re-assemble button lives).
                with gr.Column(visible=False, elem_id="stale-prompt-modal",
                                elem_classes="sp-modal") as stale_prompt_modal:
                    # The outer column is only the dimmed full-page backdrop;
                    # the visible card (text + buttons) is this inner column,
                    # styled as one white box by the #stale-prompt-modal
                    # .sp-card rule in the gr.Blocks head= CSS.
                    with gr.Column(elem_classes="sp-card"):
                        gr.Markdown(_STALE_PROMPT_MODAL_HTML)
                        with gr.Row(equal_height=False):
                            sp_yes_btn = gr.Button("Yes, re-assemble now",
                                                   variant="primary")
                            sp_no_btn = gr.Button("Not now",
                                                  variant="secondary")

                # "Not now" just hides the modal (the stale flag was already
                # consumed when the popup opened, so no further tab switch
                # re-triggers it). "Yes" needs the re-assemble button, which
                # lives inside the System Prompt tab defined below — so its
                # handler is wired there (right next to the button's own
                # .click wiring).
                sp_no_btn.click(fn=lambda: gr.update(visible=False),
                                inputs=[], outputs=[stale_prompt_modal])

                with gr.Tab("Chat") as chat_tab:
                    viewer_html = None
                    if ENABLE_VIZ:
                        # Not equal_height: stretching the right column to the chat's
                        # height spread the "3D view" header and the viewer apart.
                        with gr.Row(equal_height=False, elem_classes="resizable-row", elem_id="chat-row"):
                            with gr.Column(scale=1, min_width=360):
                                db_warning = gr.HTML(value="")
                                go_import_btn = gr.Button(
                                    "📥 Go to the Import tab", variant="primary", visible=False,
                                )
                                chatbot = gr.Chatbot(
                                    height=460,
                                    type="tuples",
                                    render_markdown=True,
                                    sanitize_html=True,
                                    allow_tags=False,
                                    # Gradio's autoscroll yanks the view to the bottom on every
                                    # value change (tens of times/second during a stream) and its
                                    # "user scrolled up" flag is sticky in 5.50, so it cannot be
                                    # relied on. _RESIZE_JS disables it here and manages the
                                    # follow-to-bottom / scroll-pinning behaviour itself.
                                    autoscroll=False,
                                    latex_delimiters=[
                                        {"left": "$$", "right": "$$", "display": True},
                                        {"left": "$", "right": "$", "display": False},
                                    ],
                                )
                                # Set by select-bridge.js (in the viewer) via the
                                # selection_sink textbox below. Empty when nothing
                                # is selected.
                                selection_badge = gr.Markdown("", elem_id="selection-badge")
                                with gr.Row(elem_classes="chat-input-row"):
                                    msg_input = gr.Textbox(
                                        placeholder="Assembling agent context, please wait…",
                                        label="", scale=8, lines=1,
                                        interactive=False,
                                        elem_id="msg-input",
                                    )
                                    send_btn = gr.Button("➤", variant="primary", scale=0, min_width=48, elem_id="send-btn", interactive=False)
                                    stop_btn = gr.Button("⏹", variant="stop", scale=0, min_width=48, elem_id="stop-btn", visible=False)
                                    export_pdf_btn = gr.Button("🖨", variant="secondary", scale=0, min_width=48, elem_id="export-pdf-btn")

                            with gr.Column(scale=1, min_width=360):
                                with gr.Row():
                                    gr.Markdown("**3D view**")
                                    refresh_tiles_btn = gr.Button(
                                        "🔄 Recreate 3D tiles", size="sm", scale=0, min_width=160,
                                    )
                                # Hidden until "Recreate 3D tiles" has something to say
                                # (empty, it left a gap between the header and the viewer).
                                tiles_status = gr.Markdown("", elem_id="tiles-status", visible=False)
                                # Filled with the iframe by _on_load / after an import,
                                # once the database has data.
                                viewer_html = gr.HTML(value=_viewer_html(False))

                                def _refresh_tiles(current_reload: int):
                                    # Re-tile on demand, e.g. after editing the database
                                    # directly. Bumping reload_tiles_state makes the viewer
                                    # reload (see reload_tiles_state.change below).
                                    from webui.importer import run_tiler
                                    busy = gr.update(value="⏳ Tiling…", interactive=False)
                                    idle = gr.update(value="🔄 Recreate 3D tiles", interactive=True)

                                    def status(text: str):
                                        return gr.update(value=text, visible=True)

                                    log = ""
                                    yield busy, status("*Generating 3D tiles…*"), current_reload
                                    for chunk in run_tiler():
                                        log += chunk
                                        tail = "\n".join(log.replace("\r", "\n").splitlines()[-12:])
                                        yield busy, status(f"```\n{tail}\n```"), current_reload
                                    if "3D tile generation finished successfully" in log:
                                        yield idle, status("✓ 3D tiles recreated — reloading the viewer."), current_reload + 1
                                    else:
                                        tail = "\n".join(log.replace("\r", "\n").splitlines()[-12:])
                                        yield idle, status(f"⚠ Tiling did not finish.\n\n```\n{tail}\n```"), current_reload

                                refresh_tiles_btn.click(
                                    fn=_refresh_tiles,
                                    inputs=[reload_tiles_state],
                                    outputs=[refresh_tiles_btn, tiles_status, reload_tiles_state],
                                )

                        with gr.Row():
                            with gr.Column():
                                gr.HTML(
                                    '<div class="log-nav-header">'
                                    '<span class="trace-panel-label">🔍 Agent activity</span>'
                                    '<span class="log-nav-controls" id="log-nav-placeholder"></span>'
                                    '</div>'
                                )
                                with gr.Row(elem_classes="log-nav-row", visible=True):
                                    log_prev_btn = gr.Button("←", size="sm", min_width=32, interactive=False, elem_classes="log-nav-btn")
                                    log_page_label = gr.HTML(_log_nav_html(0, 0))
                                    log_next_btn = gr.Button("→", size="sm", min_width=32, interactive=False, elem_classes="log-nav-btn")
                                agent_trace = gr.Markdown(
                                    value="*Idle — waiting for first query.*",
                                    elem_id="agent-trace",
                                    # Keep TeX raw here (also the JS demotion below):
                                    # rendering it on every streamed token flickers.
                                    latex_delimiters=[],
                                )

                    else:
                        with gr.Row(equal_height=False, elem_classes="resizable-row", elem_id="chat-row"):
                            with gr.Column(scale=3, min_width=380):
                                db_warning = gr.HTML(value="")
                                go_import_btn = gr.Button(
                                    "📥 Go to the Import tab", variant="primary", visible=False,
                                )
                                chatbot = gr.Chatbot(
                                    height=500,
                                    type="tuples",
                                    render_markdown=True,
                                    sanitize_html=True,
                                    allow_tags=False,
                                    # See the other Chatbot above: autoscroll is disabled and the
                                    # follow/pin behaviour is handled by _RESIZE_JS instead.
                                    autoscroll=False,
                                    latex_delimiters=[
                                        {"left": "$$", "right": "$$", "display": True},
                                        {"left": "$", "right": "$", "display": False},
                                    ],
                                )
                                with gr.Row(elem_classes="chat-input-row"):
                                    msg_input = gr.Textbox(
                                        placeholder="Assembling agent context, please wait…",
                                        label="", scale=8, lines=1,
                                        interactive=False,
                                        elem_id="msg-input",
                                    )
                                    send_btn = gr.Button("➤", variant="primary", scale=0, min_width=48, elem_id="send-btn", interactive=False)
                                    stop_btn = gr.Button("⏹", variant="stop", scale=0, min_width=48, elem_id="stop-btn", visible=False)
                                    export_pdf_btn = gr.Button("🖨", variant="secondary", scale=0, min_width=48, elem_id="export-pdf-btn")

                            with gr.Column(scale=2, min_width=300):
                                gr.HTML(
                                    '<div class="log-nav-header">'
                                    '<span class="trace-panel-label">🔍 Agent activity</span>'
                                    '<span class="log-nav-controls" id="log-nav-placeholder"></span>'
                                    '</div>'
                                )
                                with gr.Row(elem_classes="log-nav-row", visible=True):
                                    log_prev_btn = gr.Button("←", size="sm", min_width=32, interactive=False, elem_classes="log-nav-btn")
                                    log_page_label = gr.HTML(_log_nav_html(0, 0))
                                    log_next_btn = gr.Button("→", size="sm", min_width=32, interactive=False, elem_classes="log-nav-btn")
                                agent_trace = gr.Markdown(
                                    value="*Idle — waiting for first query.*",
                                    elem_id="agent-trace",
                                    # Keep TeX raw here (also the JS demotion below):
                                    # rendering it on every streamed token flickers.
                                    latex_delimiters=[],
                                )

                if VARIANT == "fullstack":
                    build_import_tab(
                        reload_tiles_state if ENABLE_VIZ else None,
                        msg_input=msg_input,
                        send_btn=send_btn,
                        db_warning=db_warning,
                        go_import_btn=go_import_btn,
                        viewer_html=viewer_html,
                    )

                with gr.Tab("MCP Inspector"):
                    gr.Markdown("### MCP server description")
                    gr.Markdown(
                        "The text the server sends to an AI agent when it is "
                        "attached — shown here verbatim, read live from the server:"
                    )
                    mcp_instructions_md = gr.Markdown(_mcp_instructions_markdown())
                    gr.Markdown("### Active MCP tools")
                    # Filled via _mcp_tools_table_markdown on page load (see the
                    # demo.load() below) — Gradio's gr.Markdown has no .load() in
                    # this version.
                    mcp_tools_md = gr.Markdown(_mcp_tools_table_markdown())

                with gr.Tab("System Prompt") as system_prompt_tab:
                    gr.Markdown("### Re-assemble system prompt")
                    gr.Markdown(
                        "Rebuild the prompt from the current database contents "
                        "(schema, object classes, examples, guidelines, …) and "
                        "watch each step below. This should be done after an import; "
                        "the UI also offers it via a popup when you switch tabs."
                    )
                    refresh_prompt_btn = gr.Button(_REASSEMBLE_BTN_LABEL)
                    # Auto-growing box: starts small (2 lines) and expands
                    # with the streamed output, capped just above the
                    # expected content (12 progress lines + summary) so it
                    # never becomes a giant fixed-size pane.
                    prompt_status = gr.Textbox(
                        label="",
                        lines=2,
                        max_lines=15,
                        interactive=False,
                        show_copy_button=True,
                        placeholder='Click "Re-assemble system prompt" to watch the rebuild steps.',
                    )
                    # Lock button + chat input immediately (a double-click
                    # must not start a second assembly); the generator
                    # re-enables everything on its final yield. The button
                    # itself is locked here (not in the generator) so its
                    # label can switch to "Re-assembling…" while running.
                    _start_reassemble = (
                        lambda: (
                            gr.update(interactive=False, value="Re-assembling system prompt…"),
                            gr.update(interactive=False),
                            gr.update(interactive=False),
                        )
                    )
                    refresh_prompt_btn.click(
                        fn=_start_reassemble,
                        outputs=[refresh_prompt_btn, msg_input, send_btn],
                    ).then(
                        fn=_refresh_system_prompt_stream,
                        outputs=[refresh_prompt_btn, prompt_status, msg_input, send_btn],
                    )

                    # The popup's "Yes, re-assemble now" button (defined in
                    # the top-level stale_prompt_modal) starts the exact
                    # same stream — no browser-side bridge, no artificial
                    # button clicks: one click handler, one generator.
                    # The little js hook just makes sure the user is left
                    # on the System Prompt tab so the live progress box is
                    # visible while the run happens.
                    sp_yes_btn.click(
                        fn=lambda: (
                            gr.update(interactive=False, value="Re-assembling system prompt…"),
                            gr.update(interactive=False),
                            gr.update(interactive=False),
                            gr.update(visible=False),
                        ),
                        # js only has the side effect of switching to the
                        # System Prompt tab; it returns no value, so
                        # Gradio falls back to the normal fn call.
                        js="""() => {
  var t = Array.prototype.find.call(
    document.querySelectorAll('button[role="tab"]'),
    function (b) { return b.textContent.trim() === 'System Prompt'; });
  if (t) t.click();
}""",
                        outputs=[refresh_prompt_btn, msg_input, send_btn, stale_prompt_modal],
                    ).then(
                        fn=_refresh_system_prompt_stream,
                        outputs=[refresh_prompt_btn, prompt_status, msg_input, send_btn],
                    )

                    gr.Markdown("### Assembled system prompt")
                    gr.Markdown(
                        "The full prompt sent to the LLM as context — assembled live "
                        "from the MCP server tools (schema, examples, guidelines, …)."
                    )
                    load_prompt_btn = gr.Button("Load / Refresh prompt", variant="secondary")
                    prompt_size_info = gr.Markdown("")
                    prompt_viewer = gr.Textbox(
                        label="",
                        lines=30,
                        max_lines=60,
                        interactive=False,
                        show_copy_button=True,
                        placeholder='Click "Load / Refresh prompt" to view the assembled prompt.',
                    )

                    def _load_and_show_prompt(prompt_mode: str, provider: str, model: str,
                                              full_lists: bool = True):
                        effective_compact, label = _resolve_compact(prompt_mode, provider, model)
                        sp = _get_system_prompt(compact=effective_compact)
                        # Exactly the system message of a chat turn, including the
                        # scratchpad / flood-scene blocks (they used to be missing here).
                        full = _system_message_content(sp, bool(full_lists))
                        size_label = f"**Current prompt:** {len(full):,} chars ({label}, {len(full)//3:,} tokens est.)"
                        return full, size_label

                    load_prompt_btn.click(
                        fn=_load_and_show_prompt,
                        inputs=[prompt_mode_radio, provider_radio, model_dropdown, full_lists_checkbox],
                        outputs=[prompt_viewer, prompt_size_info],
                    )

                    # ── Stale-prompt popup wiring (fullstack mode) ────────────────
                    # After a successful import the cached prompt no longer reflects
                    # the database — the import deliberately skips the rebuild (the
                    # user may import more files) and only sets _prompt_stale.
                    # Switching to the Chat or System Prompt tab then offers the
                    # rebuild in the top-level stale_prompt_modal above; "Yes"
                    # hides it and triggers the re-assembly stream directly
                    # (the little js hook on the button switches to this tab).
                    chat_tab.select(fn=_offer_stale_popup_clear,
                                    inputs=[], outputs=[stale_prompt_modal])
                    system_prompt_tab.select(fn=_offer_stale_popup_clear,
                                             inputs=[], outputs=[stale_prompt_modal])

        # ── State ─────────────────────────────────────────────────────────────
        # (Resizable section dividers: script is injected via gr.Blocks(js=_RESIZE_JS)
        # above, targeting the rows marked `resizable-row`.)
        history_state = gr.State([])
        highlight_state = gr.JSON(visible=False, value={"buildings": [], "centroid": None})
        log_history_state = gr.State([])
        log_page_state = gr.State(0)
        # Holds the last successful tool result so the agent can answer
        # follow-up questions without re-querying. See _build_tool_cache.
        tool_cache_state = gr.State(None)
        # Ollama-only: per-turn raw reasoning trace (index-aligned with
        # history_state). See _build_reasoning_transcript.
        reasoning_state = gr.State([])

        # Per-turn distilled "how the answer was found" story (index-aligned
        # with history_state). See the shared chat runtime's story distillation helper.
        story_state = gr.State([])
        # The user's current 3D-viewer selection: {"features": [{"objectid",
        # "classname"}, ...], "count": int}. Defined unconditionally so
        # send_inputs has the same arity whether or not ENABLE_VIZ is on;
        # stays empty (never touched) when there is no viewer.
        selection_state = gr.State({"features": [], "count": 0})

        # Per-user settings: hidden carrier for the saved-settings JSON that
        # the js pre-processor of the demo.load below hands to _on_load
        # (Gradio only sends a js function's return value when the handler
        # declares at least one input). Hidden via the sinks CSS rule.
        settings_state = gr.Textbox(visible=True, elem_id="settings-state", label="", value="")

        if ENABLE_VIZ:
            highlight_state.change(
                fn=None,
                inputs=[highlight_state],
                outputs=[],
                js="(payload) => { window._sendHighlight(payload); }"
            )
            reload_tiles_state.change(
                fn=None,
                inputs=[reload_tiles_state],
                outputs=[],
                js="(_) => { window._reloadTiles(); }"
            )
            # Sink the viewer's postMessage listener (in the js= block above)
            # writes into; its .change runs on the Python side to parse the
            # (untrusted, browser-supplied) payload defensively. visible=True
            # + CSS (not visible=False) — see the #selection-sink rule above:
            # Gradio does not mount an invisible component's <textarea> at
            # all, and outside JS needs a real element to write into.
            selection_sink = gr.Textbox(visible=True, elem_id="selection-sink", label="")
            # Spatial scratchpad: the user's items for the viewer (on load and
            # after a click in its list), and the sink for those clicks.
            # A JSON string in a (CSS-hidden) textbox: a gr.JSON output of a
            # load event reached the browser as a Python repr string.
            scratch_state = gr.Textbox(visible=True, elem_id="scratch-state", label="", value="")
            scratch_state.change(
                fn=None, inputs=[scratch_state], outputs=[],
                js=("(raw) => { if (!raw) return; var p = JSON.parse(raw);"
                    " if (p.export) { window._downloadScratchpad(p.export); delete p.export; }"
                    " window._sendScratchpad(p); }"),
            )
            scratch_sink = gr.Textbox(visible=True, elem_id="scratch-sink", label="")
            scratch_sink.change(fn=_on_scratch_sink, inputs=[scratch_sink],
                                outputs=[scratch_state], queue=False)
            selection_sink.change(
                fn=_on_selection_sink,
                inputs=[selection_sink],
                outputs=[selection_state, selection_badge],
                queue=False,
            )

        send_inputs = [
            msg_input, history_state, provider_radio, model_dropdown,
            set_temperature_checkbox, temperature_slider,
            thinking_dropdown, prompt_mode_radio, num_ctx_dropdown,
            log_history_state, tool_cache_state,
            reasoning_replay_checkbox, story_checkbox,
            reasoning_state, story_state, selection_state, full_lists_checkbox,
        ]
        # send_btn is the last output: chat_stream disables it in the turn's
        # first yield and re-enables it only in the terminal ones (answer
        # fully delivered incl. story distillation, stop, or error). Yields
        # with fewer outputs than declared leave it untouched.
        send_outputs = [chatbot, history_state, agent_trace, msg_input, stop_btn, highlight_state, context_bar, log_history_state, log_page_state, log_page_label, log_prev_btn, log_next_btn, tool_cache_state, reasoning_state, story_state, send_btn]

        submit_event = msg_input.submit(fn=chat_stream, inputs=send_inputs, outputs=send_outputs)
        click_event = send_btn.click(fn=chat_stream, inputs=send_inputs, outputs=send_outputs)

        def _on_stop_click(request: gr.Request):
            session_id = getattr(request, "session_hash", None) or "local"
            stopped = stop_session(session_id)
            print(f"[app] Stop button clicked (session={session_id[:8]}, running={stopped})", flush=True)
            return gr.update(visible=False)

        stop_btn.click(fn=_on_stop_click, outputs=[stop_btn], queue=False)

        set_temperature_checkbox.change(
          fn=lambda enabled: gr.update(interactive=enabled),
          inputs=set_temperature_checkbox,
          outputs=temperature_slider,
        )

        # Per-user settings persistence: every settings widget merges its
        # value into the localStorage object on change (fn=None + js only,
        # no Python round-trip, queue=False so it never blocks behind a
        # running chat turn). On page load the _SETTINGS_RESTORE_JS load
        # handler (registered before _on_load below) puts the saved values
        # back into the widgets. Note: model values that arrive as data
        # propagation from on_provider_change do not re-fire model_dropdown's
        # .change, so a provider switch only persists the model once the
        # user touches the dropdown — _on_load's "model not listed for
        # provider" warning makes that visible.
        for _widget, _key in (
            (provider_radio, "provider"),
            (model_dropdown, "model"),
            (thinking_dropdown, "thinking"),
            (prompt_mode_radio, "prompt_mode"),
            (story_checkbox, "story"),
            (full_lists_checkbox, "full_lists"),
            (reasoning_replay_checkbox, "reasoning_replay"),
            (set_temperature_checkbox, "set_temperature"),
            (temperature_slider, "temperature"),
            (num_ctx_dropdown, "num_ctx"),
        ):
            _widget.change(
                fn=None,
                inputs=[_widget],
                js=_SETTINGS_SAVE_JS.replace("__KEY__", _key),
                outputs=[],
                queue=False,
            )

        # PDF export: pure client-side (window.print + @media print CSS).
        # fn=None + js= means no Python round-trip is needed — same pattern
        # as the highlight_state.change(js=...) wiring below.
        export_pdf_btn.click(
            fn=None, inputs=[], outputs=[], queue=False,
            js="() => { if (window._exportPdf) window._exportPdf(); }",
        )

        # Note: the settings collapse button is a plain DOM element rendered
        # via gr.HTML (see the "settings-header" HTML block above), so its
        # click handler is bound directly in JS (window._toggleSettings)
        # rather than wired through Gradio here.

        provider_radio.change(
            fn=on_provider_change,
            inputs=[provider_radio, thinking_dropdown, model_dropdown],
            outputs=[
                model_dropdown, refresh_ollama_btn, dynamic_warn, prompt_mode_radio, story_checkbox,
                reasoning_replay_checkbox, num_ctx_dropdown, thinking_dropdown,
            ],
        )
        refresh_ollama_btn.click(
          fn=refresh_provider_models,
          inputs=provider_radio,
          outputs=model_dropdown,
        )

        def _update_model_warn(model: str) -> str:
            return profile_for_model(model).warning

        model_dropdown.change(
            fn=_update_model_warn,
            inputs=model_dropdown,
            outputs=dynamic_warn,
        )

        def _update_status(provider: str, model: str, prompt_mode: str) -> str:
            _, label = _resolve_compact(prompt_mode, provider, model)
            return get_status_html(provider, model, prompt_mode_label=label)

        provider_radio.change(
            fn=_update_status,
            inputs=[provider_radio, model_dropdown, prompt_mode_radio],
            outputs=status_bar,
        )
        model_dropdown.change(
            fn=_update_status,
            inputs=[provider_radio, model_dropdown, prompt_mode_radio],
            outputs=status_bar,
        )

        def _on_prompt_mode_change(prompt_mode: str, provider: str, model: str, history: list):
            effective, label = _resolve_compact(prompt_mode, provider, model)
            # Evict + pre-warm the newly selected prompt variant.
            new_key = "compact" if effective else "full"
            with _sp_lock:
                _system_prompt_cache.pop(new_key, None)
            threading.Thread(target=lambda: _get_system_prompt(compact=effective), daemon=True).start()

            # Warn when switching to full on a local model.
            if not effective and provider in _LOCAL_PROVIDERS:
                warning = (
                    f"⚠️ **Prompt mode: {label}.** The full prompt will be used for the "
                    "next query — this is significantly larger and will consume more of the "
                    "context window. Switch back to **auto** or **compact** if the model "
                    "starts ignoring instructions or truncating answers."
                )
                new_history = history + [[None, warning]]
                return gr.update(value=new_history), new_history, get_status_html(provider, model, prompt_mode_label=label)
            return gr.update(), history, get_status_html(provider, model, prompt_mode_label=label)

        prompt_mode_radio.change(
            fn=_on_prompt_mode_change,
            inputs=[prompt_mode_radio, provider_radio, model_dropdown, history_state],
            outputs=[chatbot, history_state, status_bar],
        )

        def navigate_logs(direction: int, log_history: list, log_page: int):
            n = len(log_history)
            if n == 0:
                return gr.update(), _log_nav_html(0, 0), gr.update(interactive=False), gr.update(interactive=False), 0
            new_page = max(1, min(n, log_page + direction))
            entry = log_history[n - new_page]
            return (
                entry["trace"],
                _log_nav_html(new_page, n),
                gr.update(interactive=new_page < n),
                gr.update(interactive=new_page > 1),
                new_page,
            )

        def clear_chat(provider: str = "", model: str = "", prompt_mode: str = "auto", num_ctx_label: str = _CTX_DEFAULT, request: gr.Request = None):
            # A cleared context is a fresh conversation for the user: the
            # viewer-screenshot numbering starts at 1 again.
            _sid = getattr(request, "session_hash", None)
            if _sid:
                reset_shot_counter(user_for(_sid))
            effective_compact, _ = _resolve_compact(prompt_mode, provider, model)
            sp = _get_system_prompt(compact=effective_compact)
            base_msgs = [{"role": "system", "content": _system_message_content(sp)}]
            base_tok = _estimate_tokens(base_msgs)
            num_ctx = _CTX_VALUES.get(num_ctx_label, 131072) if provider in _LOCAL_PROVIDERS else None
            ctx_limit_reset = num_ctx if num_ctx else (_get_provider_ctx_limit(provider, model) if provider else 131072)
            reset_bar = _make_ctx_bar(base_tok, ctx_limit_reset)
            return (
                [],
                [],
                "*Idle — waiting for first query.*",
                "",
                # mode "clear": a fresh conversation drops the old highlight.
                {"buildings": [], "centroid": None, "mode": "clear"},
                reset_bar,
                [],
                0,
                _log_nav_html(0, 0),
                gr.update(interactive=False),
                gr.update(interactive=False),
                None,
                [],
                [],
            )

        reset_btn.click(
            fn=clear_chat,
            inputs=[provider_radio, model_dropdown, prompt_mode_radio, num_ctx_dropdown],
            outputs=[chatbot, history_state, agent_trace, msg_input,
                     highlight_state, context_bar,
                     log_history_state, log_page_state, log_page_label, log_prev_btn, log_next_btn,
                     tool_cache_state, reasoning_state, story_state],
        )
        chatbot.clear(
            fn=clear_chat,
            inputs=[provider_radio, model_dropdown, prompt_mode_radio, num_ctx_dropdown],
            outputs=[chatbot, history_state, agent_trace, msg_input,
                     highlight_state, context_bar,
                     log_history_state, log_page_state, log_page_label, log_prev_btn, log_next_btn,
                     tool_cache_state, reasoning_state, story_state],
        )

        def _context_bar_now(provider: str, model: str, prompt_mode: str, num_ctx_label: str,
                             history: list, full_lists: bool):
            """The context bar for the current settings and conversation, so a
            change of provider, model or context size shows its own limit at
            once (it used to keep the previous provider's until the next turn)."""
            if not provider:
                return gr.update()
            effective_compact, _ = _resolve_compact(prompt_mode, provider, model)
            msgs = [{"role": "system", "content": _system_message_content(
                _get_system_prompt(compact=effective_compact), bool(full_lists))}]
            for user_msg, assistant_msg in history or []:
                if user_msg:
                    msgs.append({"role": "user", "content": user_msg})
                if assistant_msg:
                    msgs.append({"role": "assistant", "content": assistant_msg})
            num_ctx = _CTX_VALUES.get(num_ctx_label, 131072) if provider in _LOCAL_PROVIDERS else None
            limit = num_ctx or _get_provider_ctx_limit(provider, model)
            return _make_ctx_bar(_estimate_tokens(msgs), limit)

        # The provider change resets the model dropdown, which fires
        # model_dropdown.change, so the model and context-size events cover it.
        for _ctx_trigger in (model_dropdown, num_ctx_dropdown):
            _ctx_trigger.change(
                fn=_context_bar_now,
                inputs=[provider_radio, model_dropdown, prompt_mode_radio, num_ctx_dropdown,
                        history_state, full_lists_checkbox],
                outputs=[context_bar],
            )

        log_prev_btn.click(
            fn=lambda h, p: navigate_logs(1, h, p),
            inputs=[log_history_state, log_page_state],
            outputs=[agent_trace, log_page_label, log_prev_btn, log_next_btn, log_page_state],
        )
        log_next_btn.click(
            fn=lambda h, p: navigate_logs(-1, h, p),
            inputs=[log_history_state, log_page_state],
            outputs=[agent_trace, log_page_label, log_prev_btn, log_next_btn, log_page_state],
        )

        go_import_btn.click(
            fn=None, inputs=[], outputs=[],
            js="() => { const t = [...document.querySelectorAll('button[role=\"tab\"]')]"
               ".find(b => /Import/.test(b.textContent)); if (t) t.click(); }",
        )

        _ASSEMBLING_HTML = (
            '<div style="display:flex;gap:16px;font-size:0.85rem;padding:6px 0;color:#94a3b8;">'
            "⏳ The context is being assembled, please wait…</div>"
        )

        def _on_load(saved_settings_json: str | None = None):
            # Per-user settings: the saved JSON is handed over by the js
            # pre-processor of THIS load event (Gradio runs the client-side
            # js function right before sending the event, and its return
            # value feeds the handler's inputs). A separate js-only load
            # handler cannot be relied on — Gradio fires it in parallel with
            # this Python handler, so the widget values would still be the
            # build-time defaults. Every saved value is therefore applied
            # via this handler's OUTPUTS (the trailing outputs below), and
            # the provider is re-derived server-side: Gradio's radio DOM
            # does not expose the value until a real click, so the saved
            # provider is often missing while the saved model is present —
            # in that case the first provider whose model list contains the
            # saved model wins.
            saved_settings = None
            if saved_settings_json:
                try:
                    saved_settings = json.loads(saved_settings_json)
                except (ValueError, TypeError):
                    saved_settings = None
            if not isinstance(saved_settings, dict):
                saved_settings = {}

            provider, model = initial_provider, initial_model
            prompt_mode = prompt_mode_radio.value
            num_ctx_label = num_ctx_dropdown.value
            thinking_val = saved_settings.get("thinking") or "medium"
            saved_pm = saved_settings.get("prompt_mode")
            prompt_mode_val = saved_pm if saved_pm in ("auto", "compact", "full") else prompt_mode
            story_val = saved_settings.get("story")
            full_lists_val = saved_settings.get("full_lists")
            reasoning_replay_val = saved_settings.get("reasoning_replay")
            set_temp_val = saved_settings.get("set_temperature")
            temp_val = saved_settings.get("temperature")
            num_ctx_val = saved_settings.get("num_ctx")

            provider_update = gr.update()
            if saved_settings.get("model"):
                model = saved_settings["model"]
                saved_provider = saved_settings.get("provider")
                if saved_provider in ("anthropic", "openai", "ollama") \
                        and model in models_for_provider(saved_provider):
                    provider = saved_provider
                    provider_update = gr.update(value=saved_provider)
                else:
                    # No (usable) saved provider — infer it from the model so
                    # the model discovery below uses the right list and the
                    # radio shows the right selection.
                    for p in ("ollama", "openai", "anthropic"):
                        if model in models_for_provider(p):
                            saved_settings["provider"] = p
                            provider = p
                            provider_update = gr.update(value=p)
                            break
            settings_warning = build_settings_warning(saved_settings)

            def _upd(v):
                # Saved value: set it explicitly. No saved value: leave the
                # widget as the build-time default.
                return gr.update(value=v) if v is not None else gr.update()

            settings_updates = (
                gr.update(value=thinking_val),           # thinking_dropdown
                gr.update(value=prompt_mode_val),        # prompt_mode_radio
                _upd(story_val),                         # story_checkbox
                _upd(full_lists_val),                    # full_lists_checkbox
                _upd(reasoning_replay_val),              # reasoning_replay_checkbox
                _upd(set_temp_val),                      # set_temperature_checkbox
                _upd(temp_val),                          # temperature_slider
                _upd(num_ctx_val),                       # num_ctx_dropdown
            )

            # Yield an immediate placeholder so the user sees our own message
            # instead of Gradio's generic "Processing" queue indicator while
            # the (potentially slow) initial context assembly finishes.
            yield (
                (
                    _ASSEMBLING_HTML,
                    gr.update(),
                    "",
                    gr.update(interactive=False, placeholder="Assembling agent context, please wait…"),
                    gr.update(interactive=False),
                    gr.update(),
                    gr.update(),
                    gr.update(),  # go_import_btn
                    gr.update(),  # mcp_instructions_md (already filled at build time)
                    gr.update(),  # mcp_tools_md (already filled at build time)
                )
                + ((gr.update(),) if viewer_html is not None else ())  # viewer_html
                + (gr.update(),) + settings_updates  # provider + settings widgets
            )

            # Re-discover models now that a browser has connected. Model discovery
            # also runs at build time, but on a freshly started container the local
            # (Ollama) endpoint may not have been reachable yet, leaving OpenAI mode
            # on the static fallback list with the Refresh button hidden. Re-run it
            # here (with a short retry) so the dropdown reflects the real models.
            models, openai_ollama = _rediscover_models(provider)
            if models and model not in models:
                model = models[0]
            is_ollama = provider == "ollama"
            model_info = (
                "Detected Ollama through OPENAI_BASE_URL; models were downloaded from the Ollama server."
                if openai_ollama
                else "Type a custom model name when using OPENAI_BASE_URL to point at vLLM, llama.cpp, or another OpenAI-compatible server."
            )
            dropdown_upd = gr.update(choices=models, value=model, info=model_info)
            refresh_upd = gr.update(visible=is_ollama or openai_ollama)

            _, label = _resolve_compact(prompt_mode_val, provider, model)
            db_status = _check_db_status()
            # clear_chat() calls _get_system_prompt(), which blocks on _sp_lock
            # until the startup pre-warm thread has finished assembling the
            # context — so by the time we get here it is safe to unlock input.
            context_bar_html = clear_chat(provider, model, prompt_mode_val,
                                          num_ctx_val or num_ctx_label)[5]
            status_html = get_status_html(provider, model, prompt_mode_label=label, db_status=db_status)
            # Endpoint-change warning computed from the parsed saved settings
            # at the top of this handler (see provider inference there).
            if settings_warning:
                status_html += settings_warning
            gate = _gate_state(db_status)
            if gate["locked"]:
                gr.Warning("Import a file to start chatting — open the Import tab.")
            yield (
                status_html,
                context_bar_html,
                gate["warning"],
                gate["msg"],
                gate["send"],
                dropdown_upd,
                refresh_upd,
                gate["go_import"],
                _mcp_instructions_markdown(),
                _mcp_tools_table_markdown(),
            ) + ((gate["viewer"],) if viewer_html is not None else ()) + (
                (provider_update,)
            ) + settings_updates

        # Stale-prompt popup: the modal is the top-level #stale-prompt-modal
        # column (fixed overlay via the gr.Blocks head= CSS). "Not now"
        # hides it (plain .click handler above); "Yes" starts the re-assembly
        # stream directly (handler wired in the System Prompt tab, right next
        # to the button's own wiring) and only uses a js hook to switch to
        # that tab. Nothing else to wire here.

        # Session layer: the browser keeps a durable user id in localStorage
        # (made on the first visit) and hands it over once per page load; the
        # server binds it to this tab's session. See webui/session.py.
        user_id_box = gr.Textbox(visible=False)
        demo.load(
            fn=_on_register_user,
            inputs=[user_id_box],
            outputs=[scratch_state] if ENABLE_VIZ else [],
            js=_USER_ID_JS,
            queue=False,
        )
        demo.unload(_on_unload)
        # Per-user settings restore: the js= pre-processor of this ONE load
        # event reads the saved settings in the browser and hands them over
        # as the handler's single input; _on_load applies every saved value
        # via its outputs. A separate js-only load handler would NOT work:
        # Gradio fires load handlers in parallel, so the Python handler
        # would read the widget values before the client-side restore
        # lands.
        demo.load(
            fn=_on_load,
            inputs=[settings_state],
            js=_SETTINGS_RESTORE_JS,
            outputs=[status_bar, context_bar, db_warning, msg_input, send_btn,
                     model_dropdown, refresh_ollama_btn, go_import_btn,
                     mcp_instructions_md, mcp_tools_md]
                    + ([viewer_html] if viewer_html is not None else [])
                    + [provider_radio, thinking_dropdown, prompt_mode_radio,
                       story_checkbox, full_lists_checkbox,
                       reasoning_replay_checkbox, set_temperature_checkbox,
                       temperature_slider, num_ctx_dropdown],
        )

    return demo


if __name__ == "__main__":
    # Pre-warm both prompt variants so the first query never waits on the MCP server.
    threading.Thread(target=_get_system_prompt, daemon=True).start()
    threading.Thread(target=lambda: _get_system_prompt(compact=True), daemon=True).start()

    detected = detect_default_provider()

    _start_scratchpad()
    start_purge_timer()
    demo = build_ui()

    if ENABLE_VIZ:
        import uvicorn
        from fastapi import FastAPI
        from fastapi.staticfiles import StaticFiles

        class _NoCacheStaticFiles(StaticFiles):
            # Tiles are regenerated in place (same file names, new content), and
            # the viewer's overlay scripts change with every update, so the
            # browser must revalidate (a cheap 304 when unchanged) instead of
            # serving a stale tileset or an old flood/scratchpad bridge.
            async def get_response(self, path, scope):
                response = await super().get_response(path, scope)
                response.headers["Cache-Control"] = "no-cache"
                return response

        _tiles_dir = os.environ.get("TILES_DIR", "/tiles")
        _webmap_dir = os.environ.get("WEBMAP_DIR", "/app/webmap")

        fastapi_app = FastAPI()

        # Per-user settings: the browser stores these server-side LLM base
        # URLs with the user's settings so a later .env change can be
        # detected on the next page load (build_settings_warning). URLs
        # only — never keys.
        @fastapi_app.get("/api/llm-base-urls")
        def _api_llm_base_urls():
            return current_base_urls()

        if os.path.isdir(_tiles_dir):
            fastapi_app.mount("/tiles", _NoCacheStaticFiles(directory=_tiles_dir), name="tiles")
        else:
            print(f"[viz] WARNING: tiles directory not found at {_tiles_dir} — /tiles will 404", flush=True)
        if os.path.isdir(_webmap_dir):
            fastapi_app.mount("/webmap", _NoCacheStaticFiles(directory=_webmap_dir, html=True), name="webmap")
        else:
            print(f"[viz] WARNING: web map client not found at {_webmap_dir} — /webmap will 404", flush=True)

        # ── selection API for the viewer's tree panel (select-bridge.js) ─────
        # Read-only; same-origin as the iframe, so no CORS setup is needed.
        # Errors come back as {"error": ...} with a 200 status, so the panel
        # can show a message instead of a dead fetch.
        from fastapi import Query
        from fastapi.responses import JSONResponse
        from citydb_mcp.tools.highlight import MAX_OBJECTIDS
        from citydb_mcp.tools.selection import get_feature_tree, describe_selection
        from webui.llm_utils import _get_resolver_db

        @fastapi_app.get("/api/feature-tree")
        def _api_feature_tree(objectid: str = ""):
            try:
                return get_feature_tree(_get_resolver_db(), objectid)
            except Exception as exc:
                print(f"[viz] /api/feature-tree failed: {exc}", flush=True)
                return JSONResponse({"error": str(exc)})

        @fastapi_app.get("/api/selection-info")
        def _api_selection_info(objectid: list[str] = Query(default=[])):
            try:
                return describe_selection(_get_resolver_db(), objectid[:MAX_OBJECTIDS])
            except Exception as exc:
                print(f"[viz] /api/selection-info failed: {exc}", flush=True)
                return JSONResponse({"error": str(exc)})

        # ── viewer screenshots (screenshot-bridge.js) ──────────────────────
        # The chat page polls /viz/commands for the next viewer command for its
        # user id, runs it in the Cesium iframe, and posts the result back to
        # /viz/ack (a screenshot arrives as a data URL). Acks resolve the
        # blocking agent tool (viz_commands.QUEUE). Images are stored under
        # data/screenshots/<user>/ and served at /screenshots.
        from webui import viz_commands
        from webui.session import _valid_user_id
        from webui.importer import DATA_DIR
        _SCREENSHOT_DIR = os.environ.get(
            "CITYDB_SCREENSHOT_DIR", os.path.join(DATA_DIR, "screenshots"))
        _MAX_SCREENSHOT_BYTES = 8 * 1024 * 1024  # a 1024px JPEG is ~100-200 KB; cap generously

        def _store_screenshot(user: str, filename: str, data_url: str) -> str | None:
            """Write an acked screenshot to disk; return the served URL path,
            or None on any failure (the ack still succeeds, the tool just gets
            no usable image). ``filename`` comes from the server, not the
            browser, so it is already safe; re-validate defensively."""
            import base64, re
            if _valid_user_id(user) is None or \
               not re.fullmatch(r"[A-Za-z0-9_.\-]{1,120}\.jpg", filename):
                return None
            m = re.match(r"^data:image/(?:jpeg|jpg|png);base64,(.+)$", data_url or "", re.DOTALL)
            if not m:
                return None
            raw = base64.b64decode(m.group(1), validate=True)
            if not (0 < len(raw) <= _MAX_SCREENSHOT_BYTES):
                return None
            try:
                dest = os.path.join(_SCREENSHOT_DIR, user, filename)
                # keep the resolved path inside the screenshot dir
                if not os.path.realpath(dest).startswith(os.path.realpath(_SCREENSHOT_DIR)):
                    return None
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with open(dest, "wb") as fh:
                    fh.write(raw)
            except Exception as exc:
                print(f"[viz] screenshot store failed: {exc}", flush=True)
                return None
            return f"/screenshots/{user}/{filename}"

        if os.path.isdir(DATA_DIR):
            os.makedirs(_SCREENSHOT_DIR, exist_ok=True)
            fastapi_app.mount(
                "/screenshots",
                _NoCacheStaticFiles(directory=_SCREENSHOT_DIR, html=False),
                name="screenshots")

        @fastapi_app.get("/viz/commands")
        def _viz_commands(user: str = ""):
            uid = _valid_user_id(user)
            cmd = viz_commands.QUEUE.next_pending(uid) if uid else None
            return JSONResponse({"cmd": cmd})

        @fastapi_app.post("/viz/ack")
        def _viz_ack(payload: dict):
            user = _valid_user_id(payload.get("user") or "") or ""
            cmd_id = str(payload.get("cmd_id") or "")
            ok = bool(payload.get("ok"))
            image = payload.get("image") or None
            message = payload.get("message") or None
            url = None
            if ok and image:
                meta = viz_commands.QUEUE.payload_of(cmd_id) or {}
                url = _store_screenshot(user, meta.get("filename") or "", image)
            accepted = viz_commands.QUEUE.ack(cmd_id, ok, image=image,
                                             message=message, url=url)
            return JSONResponse({"accepted": accepted})

        demo.queue(default_concurrency_limit=_WEBUI_CONCURRENCY)
        fastapi_app = gr.mount_gradio_app(fastapi_app, demo, path="/")

        uvicorn.run(
            fastapi_app,
            host="0.0.0.0",
            port=int(os.environ.get("GRADIO_PORT", "7860")),
        )
    else:
        demo.queue(default_concurrency_limit=_WEBUI_CONCURRENCY)
        demo.launch(
            server_name="0.0.0.0",
            server_port=int(os.environ.get("GRADIO_PORT", "7860")),
            show_api=False,
            share=False,
        )
