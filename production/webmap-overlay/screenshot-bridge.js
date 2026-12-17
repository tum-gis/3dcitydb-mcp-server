// Bridge: lets the chat page drive the 3D viewer camera and capture screenshots.
//
// Parent -> viewer messages (same origin only, sent by the chat page's polling
// loop, see app.py):
//   {type: "fly", cmd_id, centroid: {lat, long, radius_m, height_m | null}}
//   {type: "zoom", cmd_id, zoom_m: number}          // >0 closer, <0 farther
//   {type: "view", cmd_id, view, objectids?, heading?, pitch?, turn_deg?, pitch_deg?}
//   {type: "look", cmd_id, position: {lat, long, height_m}, look_at: {lat, long, height_m}}
//   {type: "screenshot", cmd_id}
//   {type: "clear_highlight", cmd_id}       // clears the agent highlight (not selection)
//
// Viewer -> parent replies (posted to the parent, acked by the page over
// /viz/ack):
//   {type: "viz-result", cmd_id, ok: bool, message?: string, image?: dataURL}
//
// The capture recipe is the one the shipped 3DCityDB Web Map Client already
// uses (createScreenshot): a synchronous render() immediately before
// canvas.toDataURL() yields the current frame WITHOUT preserveDrawingBuffer.
// We downscale to ~1024 px wide and re-encode as JPEG (~100-200 KB) so the
// image stays small on disk and in the chat/PDF. The image bytes only travel
// viewer -> parent page -> server ack endpoint; they never enter the LLM
// context.
(function () {
    "use strict";

    var ORIGIN = window.location.origin;
    var TARGET_WIDTH = 1024;     // capture width in px
    var JPEG_QUALITY = 0.72;
    var FLY_SETTLE_MS = 12000;   // hard cap on waiting for the camera to stop
    var MIN_RANGE = 3;           // metres — zoom-in floor (Cesium clamps too)
    var MAX_RANGE = 50000;       // metres — zoom-out ceiling
    var EYE_HEIGHT_M = 1.7;      // "pedestrian" view: eye height above the surface

    // The highlight bridge (loaded before us) owns the tileset lookup and the
    // shared fly target shape; we reuse its tileset accessor for the height
    // fallback and never touch its highlight/selection state.
    function getTilesets() {
        return (window._citydbBridge && window._citydbBridge.getTilesets)
            ? window._citydbBridge.getTilesets() : [];
    }

    function isReady() {
        return typeof cesiumViewer !== "undefined" && !!cesiumViewer.scene &&
               getTilesets().length > 0;
    }

    function reply(cmdId, ok, extra) {
        extra = extra || {};
        var msg = { type: "viz-result", cmd_id: cmdId, ok: !!ok };
        if (extra.message) msg.message = extra.message;
        if (extra.image) msg.image = extra.image;
        try { window.parent.postMessage(msg, ORIGIN); } catch (e) { /* no parent */ }
    }

    // ── shared camera state ─────────────────────────────────────────────────
    // Remembers the last explicit view target (lat/long/height in DB SRS WGS84
    // geodetic) so relative commands ("zoom 100 m closer", "turn 20° right",
    // "look steeper from above") have something to hang off even when the most
    // recent camera move was a manual one. doFly/doView/doLook update it.
    var lastTarget = null;   // {lat, long, height_m}

    function tilesetHeight() {
        var ts = getTilesets();
        if (ts.length) {
            return Cesium.Cartographic.fromCartesian(ts[0].boundingSphere.center).height;
        }
        return 0;
    }

    // Synthesize a view target from the CURRENT camera pose: walk the look
    // direction until it reaches the tileset base height, and use that ground
    // point as the target. This is the target a "zoom" relative to the view
    // the user is actually looking at should use (as opposed to a possibly
    // stale remembered target from an earlier explicit command).
    function currentLookPoint() {
        var cam = cesiumViewer.camera;
        var pos = cam.position;
        // Look direction from heading + pitch (this Cesium build has no
        // camera.getDirection), expressed in the local ENU frame then mapped to
        // ECEF so it can be added to the (ECEF) camera position.
        var frame = Cesium.Transforms.eastNorthUpToFixedFrame(pos);
        var east = Cesium.Matrix4.getColumn(frame, 0, new Cesium.Cartesian3());
        var north = Cesium.Matrix4.getColumn(frame, 1, new Cesium.Cartesian3());
        var up = Cesium.Matrix4.getColumn(frame, 2, new Cesium.Cartesian3());
        var h = cam.heading, q = cam.pitch, cp = Math.cos(q);
        var l = new Cesium.Cartesian3(cp * Math.sin(h), cp * Math.cos(h), Math.sin(q));
        var dir = new Cesium.Cartesian3(
            east.x * l.x + north.x * l.y + up.x * l.z,
            east.y * l.x + north.y * l.y + up.y * l.z,
            east.z * l.x + north.z * l.y + up.z * l.z);
        // Walk along the look direction until the line descends to the tileset
        // base height (its bounding-sphere centre). The walk length is the TRUE
        // line-of-sight distance, so a subsequent zoom keeps the same view
        // direction even for steep angles (altitude alone would undercount it:
        // at pitch -α the distance is altitude/sin(α), not altitude).
        var baseH = tilesetHeight();
        var step = 5;  // metres
        var p = pos, s = 0, c;
        for (; s < 150000; s += step) {
            p = new Cesium.Cartesian3(p.x + dir.x * step, p.y + dir.y * step, p.z + dir.z * step);
            c = Cesium.Cartographic.fromCartesian(p);
            if (c.height <= baseH) break;
        }
        if (!isFinite(c.height) || c.height > baseH) {
            // Never reached the base (looking at/above the horizon): use a
            // generous synthetic range so relative commands still have a target.
            p = new Cesium.Cartesian3(pos.x + dir.x * 5000, pos.y + dir.y * 5000, pos.z + dir.z * 5000);
            c = Cesium.Cartographic.fromCartesian(p);
        }
        return {
            lat: Cesium.Math.toDegrees(c.latitude),
            long: Cesium.Math.toDegrees(c.longitude),
            height_m: c.height,
            derived: true
        };
    }

    // Resolve the effective view target: the remembered target (set by an
    // explicit fly_to/view/look) → synthesized from the CURRENT camera (position
    // + look direction), so relative commands also work before any fly ever
    // happened or when the last move was something that did not record a
    // target (e.g. the scratchpad auto-focus).
    function resolveTarget() {
        if (lastTarget) return lastTarget;
        return currentLookPoint();
    }

    // ── heading / pitch math (roll is always 0) ─────────────────────────────
    // Cesium convention: heading 0 = look North, positive clockwise (toward
    // East); pitch 0 = level, negative = looking down. Both derived from the
    // look direction in an East-North-Up frame at the camera.
    function headingPitchFrom(fromLLA, toLLA) {
        var fromPos = Cesium.Cartesian3.fromDegrees(
            fromLLA.long, fromLLA.lat, fromLLA.height_m);
        var toPos = Cesium.Cartesian3.fromDegrees(
            toLLA.long, toLLA.lat, toLLA.height_m);
        var frame = Cesium.Transforms.eastNorthUpToFixedFrame(fromPos);
        var delta = Cesium.Cartesian3.subtract(toPos, fromPos, new Cesium.Cartesian3());
        var dE = Cesium.Cartesian3.dot(delta, Cesium.Matrix4.getColumn(frame, 0, new Cesium.Cartesian3()));
        var dN = Cesium.Cartesian3.dot(delta, Cesium.Matrix4.getColumn(frame, 1, new Cesium.Cartesian3()));
        var dU = Cesium.Cartesian3.dot(delta, Cesium.Matrix4.getColumn(frame, 2, new Cesium.Cartesian3()));
        var heading = Math.atan2(dE, dN);      // 0 = N, π/2 = E, clockwise
        if (heading < 0) heading += 2 * Math.PI;
        var horiz = Math.sqrt(dE * dE + dN * dN);
        var pitch = horiz > 1e-9
            ? Math.atan2(dU, horiz)            // >0 looks up, <0 looks down
            : (dU >= 0 ? Math.PI / 2 : -Math.PI / 2);
        return { heading: heading, pitch: pitch };
    }

    // Camera position for (target, heading, pitch, range): the camera sits on
    // the OPPOSITE side of the target from where it looks — so with heading 0
    // (looking North, at -pitch below the horizon) it ends up South of and
    // above the target.
    function poseFromTarget(targetLLA, heading, pitch, range) {
        var target = Cesium.Cartesian3.fromDegrees(targetLLA.long, targetLLA.lat, targetLLA.height_m);
        var e = Cesium.Transforms.eastNorthUpToFixedFrame(target);
        var cosP = Math.cos(pitch);
        var offset = new Cesium.Cartesian3(
            -range * cosP * Math.sin(heading),  // East
            -range * cosP * Math.cos(heading),  // North
            -range * Math.sin(pitch));          // Up (negative pitch = camera above)
        var east = Cesium.Matrix4.getColumn(e, 0, new Cesium.Cartesian3());
        var north = Cesium.Matrix4.getColumn(e, 1, new Cesium.Cartesian3());
        var up = Cesium.Matrix4.getColumn(e, 2, new Cesium.Cartesian3());
        return Cesium.Cartesian3.add(
            target,
            new Cesium.Cartesian3(
                east.x * offset.x + north.x * offset.y + up.x * offset.z,
                east.y * offset.x + north.y * offset.y + up.y * offset.z,
                east.z * offset.x + north.z * offset.y + up.z * offset.z),
            new Cesium.Cartesian3());
    }

    function deg(d) { return (parseFloat(d) || 0) * Math.PI / 180; }

    // Keep pitch away from the poles (±90°): there the camera roll becomes
    // ambiguous and the view flips / tilts.
    function clampPitch(p) {
        var lim = 85 * Math.PI / 180;
        return Math.min(lim, Math.max(-lim, p));
    }

    // ── fly-and-settle ──────────────────────────────────────────────────────
    // Flies the camera to (position, heading, pitch, roll 0) and acks once the
    // camera has actually stopped. Settling requires BOTH the position AND the
    // view angles (heading + pitch) to be still for a few consecutive frames: a
    // pure rotation (turn_deg / pitch_deg) barely moves the camera, so position
    // alone would declare "settled" almost immediately and the next command
    // would cancel the still-spinning view. This is sampled each rendered
    // frame (not only moveEnd, which another mid-flight animation can swallow).
    // The timeout is a backstop so a command never hangs.
    function flyToPose(cmdId, position, heading, pitch, duration, onDone) {
        var settled = false;
        var lastPos = null, lastH = null, lastP = null, stable = 0, start = performance.now();
        var minSettleMs = Math.max(800, (duration || 2) * 1000 + 300);
        var removePost = null, pollTimer = null, timeoutTimer = null;
        var EPS = 2.0;        // metres of positional tolerance between two samples
        var EPS_ANGLE = 0.01; // radians of angle tolerance (~0.6°)
        var finish = function (ok, message) {
            if (settled) return;
            settled = true;
            if (typeof removePost === "function") removePost();
            if (pollTimer) clearInterval(pollTimer);
            if (timeoutTimer) clearTimeout(timeoutTimer);
            if (onDone) {
                try { onDone(ok); } catch (e) { /* state update must not break the ack */ }
            }
            reply(cmdId, ok, message ? { message: message } : {});
        };
        var angDiff = function (a, b) {
            var d = a - b;
            // wrap into [-π, π]
            while (d > Math.PI) d -= 2 * Math.PI;
            while (d < -Math.PI) d += 2 * Math.PI;
            return Math.abs(d);
        };
        var sample = function () {
            if (settled) return;
            var cam = cesiumViewer.camera;
            var p = cam.position;
            if (!p) return;
            var h = cam.heading, q = cam.pitch;
            var dPos = lastPos ? Cesium.Cartesian3.distance(p, lastPos) : 0;
            var dAng = (lastH == null) ? 0 :
                Math.sqrt(Math.pow(angDiff(h, lastH), 2) + Math.pow(q - lastP, 2));
            lastPos = p.clone();
            lastH = h; lastP = q;
            // Give a real fly time to begin (and a no-op time to reveal
            // itself); then require a few consecutive still samples (~450 ms
            // at 150 ms spacing) for BOTH position and view angles.
            if (performance.now() - start > minSettleMs && dPos < EPS && dAng < EPS_ANGLE) {
                if (++stable >= 3) finish(true);
            } else {
                stable = 0;
            }
        };
        removePost = cesiumViewer.scene.postRender.addEventListener(sample);
        pollTimer = setInterval(sample, 150);
        timeoutTimer = setTimeout(function () { finish(false, "camera did not settle in time"); }, FLY_SETTLE_MS);
        cesiumViewer.camera.flyTo({
            destination: position,
            orientation: {
                heading: heading,
                pitch: pitch,
                roll: 0
            },
            duration: duration
        });
    }

    // ── fly ─────────────────────────────────────────────────────────────────
    // Fly the camera to a bounding sphere around the centroid and ack once the
    // camera has actually stopped, so a following screenshot is never taken
    // mid-flight. The centroid becomes the remembered view target. The pose
    // math (heading 0 = camera south of the target, looking north) is exactly
    // equivalent to the previous flyToBoundingSphere(HeadingPitchRange(0, -20/
    // -35°, range)).
    function doFly(cmdId, centroid) {
        if (!centroid || centroid.lat == null || centroid.long == null) {
            reply(cmdId, false, { message: "no camera target for the given ids" });
            return;
        }
        if (!isReady()) {
            reply(cmdId, false, { message: "3D viewer not active — import data first" });
            return;
        }
        var radius = Math.max(parseFloat(centroid.radius_m) || 20, 3);
        var height = centroid.height_m;
        if (height == null) height = tilesetHeight();
        var small = radius < 25;
        var pitch = (small ? -20 : -35) * Math.PI / 180;
        var range = Math.max(radius / Math.sin((small ? 30 : 45) * Math.PI / 180 / 2) * (small ? 2.0 : 1.5), 35);
        var target = {
            lat: parseFloat(centroid.lat),
            long: parseFloat(centroid.long),
            height_m: height || 0,
            base_m: (centroid.base_m == null) ? null : parseFloat(centroid.base_m)
        };
        flyToPose(cmdId, poseFromTarget(target, 0, pitch, range),
            0, pitch, 2.0,
            function (ok) { if (ok) lastTarget = target; });
    }

    // ── zoom ────────────────────────────────────────────────────────────────
    // Move the camera closer (zoom_m > 0) or farther (zoom_m < 0) along its
    // current line of sight. Always derived from the ACTUAL current look point
    // (not the remembered target), so a zoom never re-orients the camera toward
    // a stale target from an earlier command — it only scales the view the
    // user is currently looking at. This matters when the last camera move was
    // the scratchpad auto-focus (which does not record a target).
    function doZoom(cmdId, zoomM) {
        if (!isReady()) {
            reply(cmdId, false, { message: "3D viewer not active — import data first" });
            return;
        }
        var d = parseFloat(zoomM);
        if (!isFinite(d) || d === 0) {
            reply(cmdId, false, { message: "zoom_m must be a non-zero number of metres" });
            return;
        }
        var target = currentLookPoint();
        var cam = cesiumViewer.camera;
        var targetPos = Cesium.Cartesian3.fromDegrees(target.long, target.lat, target.height_m);
        var curRange = Cesium.Cartesian3.distance(cam.position, targetPos);
        var newRange = Math.min(MAX_RANGE, Math.max(MIN_RANGE, curRange - d));
        if (Math.abs(newRange - curRange) < 1) {
            reply(cmdId, true, { message: "already at the " + (d > 0 ? "nearest" : "farthest") + " allowed position" });
            return;
        }
        // Keep the current line of sight: derive heading + pitch from the
        // camera position and the target, so the new pose lies exactly on the
        // old line (cam.heading alone is only the horizontal projection).
        var angles = headingPitchFrom(camLLA(), target);
        var heading = angles.heading;
        var pitch = clampPitch(angles.pitch);
        var pos = poseFromTarget(target, heading, pitch, newRange);
        flyToPose(cmdId, pos, heading, pitch, 1.5,
            function (ok) { if (ok) lastTarget = target; });
    }

    // Current camera position as {lat, long, height_m} (geodetic WGS84).
    function camLLA() {
        var c = Cesium.Cartographic.fromCartesian(cesiumViewer.camera.position);
        return {
            lat: Cesium.Math.toDegrees(c.latitude),
            long: Cesium.Math.toDegrees(c.longitude),
            height_m: c.height
        };
    }

    // ── view ────────────────────────────────────────────────────────────────
    // Re-frame the current view target (or the given objectids) with a preset
    // angle ("north", "pedestrian", "steep", "top", ...), explicit heading/
    // pitch in degrees, or a RELATIVE adjustment (turn_deg: + = rotate right,
    // pitch_deg: + = look up) applied to the camera's current angles. Roll is
    // always 0, so the horizon never tilts.
    function doView(cmdId, params) {
        if (!isReady()) {
            reply(cmdId, false, { message: "3D viewer not active — import data first" });
            return;
        }
        params = params || {};
        var cam = cesiumViewer.camera;

        // 1) Resolve the target: objectids arrive pre-resolved as `centroid`;
        //    otherwise the remembered target / current look point.
        var target = params.centroid && params.centroid.lat != null
            ? {
                lat: parseFloat(params.centroid.lat),
                long: parseFloat(params.centroid.long),
                height_m: (params.centroid.height_m == null) ? tilesetHeight() : parseFloat(params.centroid.height_m),
                base_m: (params.centroid.base_m == null) ? null : parseFloat(params.centroid.base_m),
                radius_m: parseFloat(params.centroid.radius_m) || null
            }
            : resolveTarget();

        var radius = target.radius_m || 50;
        var curRange = Math.max(Cesium.Cartesian3.distance(
            Cesium.Cartesian3.fromDegrees(target.long, target.lat, target.height_m),
            cam.position), 30);
        var heading = cam.heading;
        var pitch = cam.pitch;
        var newRange = curRange;

        // 2) Resolve the desired angles.
        if (params.view) {
            var v = String(params.view).toLowerCase();
            if (v === "pedestrian") {
                // Eye level (1.7 m above the ground under the target) looking
                // horizontally: the camera stays on its current side and simply
                // drops to eye height.
                var base = (target.base_m != null) ? target.base_m : target.height_m;
                target = { lat: target.lat, long: target.long,
                           height_m: base + EYE_HEIGHT_M, base_m: base, radius_m: radius };
                pitch = 0;
                newRange = Math.max(radius * 2, 30);
            } else {
                var preset = {
                    north: { heading: 0, pitch: -35 },
                    south: { heading: 180, pitch: -35 },
                    east: { heading: 90, pitch: -35 },
                    west: { heading: 270, pitch: -35 },
                    steep: { heading: null, pitch: -60 },
                    top: { heading: null, pitch: -75 }
                }[v];
                if (!preset) {
                    reply(cmdId, false, { message: "unknown view preset: " + params.view });
                    return;
                }
                if (preset.heading != null) heading = deg(preset.heading);
                pitch = clampPitch(deg(preset.pitch));
                // Frame the target sphere at the preset elevation: at pitch
                // -α the sphere of radius r fits from about r/sin(α).
                newRange = Math.max(radius / Math.sin(Math.abs(deg(preset.pitch))), radius * 1.6, 35);
            }
        } else if (params.heading != null || params.pitch != null) {
            if (params.heading != null) heading = deg(params.heading);
            if (params.pitch != null) pitch = clampPitch(deg(params.pitch));
        } else if (params.turn_deg != null || params.pitch_deg != null) {
            // Pure relative adjustment of the current angles.
            heading = (cam.heading + deg(params.turn_deg || 0)) % (2 * Math.PI);
            if (heading < 0) heading += 2 * Math.PI;
            pitch = Math.min(Math.PI / 2, Math.max(-Math.PI / 2,
                cam.pitch + deg(params.pitch_deg || 0)));
        } else {
            reply(cmdId, false, {
                message: "need a preset (north/south/east/west/pedestrian/steep/top), heading/pitch, or turn_deg/pitch_deg"
            });
            return;
        }

        pitch = clampPitch(pitch);
        var pos = poseFromTarget(target, heading, pitch, newRange);
        flyToPose(cmdId, pos, heading, pitch, 2.0,
            function (ok) { if (ok) lastTarget = target; });
    }

    // ── look ────────────────────────────────────────────────────────────────
    // Stand the camera at an explicit 3D position (DB SRS geodetic WGS84) and
    // point it at another. Heading/pitch are derived from the two points;
    // roll is always 0 so the view is never tilted.
    function doLook(cmdId, position, lookAt) {
        if (!isReady()) {
            reply(cmdId, false, { message: "3D viewer not active — import data first" });
            return;
        }
        if (!position || position.lat == null || position.long == null ||
            !lookAt || lookAt.lat == null || lookAt.long == null) {
            reply(cmdId, false, { message: "position and look_at each need lat and long" });
            return;
        }
        var target = {
            lat: parseFloat(lookAt.lat),
            long: parseFloat(lookAt.long),
            height_m: (lookAt.height_m == null) ? tilesetHeight() : parseFloat(lookAt.height_m)
        };
        var fromLLA = {
            lat: parseFloat(position.lat),
            long: parseFloat(position.long),
            height_m: (position.height_m == null) ? tilesetHeight() : parseFloat(position.height_m)
        };
        // Look FROM the camera position AT the target: headingPitchFrom(from, to)
        // points from its first arg toward its second, so the camera comes first.
        var angles = headingPitchFrom(fromLLA, target);
        var pos = Cesium.Cartesian3.fromDegrees(fromLLA.long, fromLLA.lat, fromLLA.height_m);
        flyToPose(cmdId, pos, angles.heading, angles.pitch, 2.0,
            function (ok) { if (ok) lastTarget = target; });
    }

    // ── screenshot ──────────────────────────────────────────────────────────
    // render() -> toDataURL() (the client's validated recipe), then downscale +
    // JPEG re-encode on an offscreen canvas. Async only because of Image load.
    function doScreenshot(cmdId) {
        if (!isReady()) {
            reply(cmdId, false, { message: "3D viewer not active — import data first" });
            return;
        }
        try {
            cesiumViewer.render();
            var src = cesiumViewer.canvas.toDataURL("image/png");
            var img = new Image();
            img.onload = function () {
                try {
                    var scale = Math.min(1, TARGET_WIDTH / img.width);
                    var w = Math.max(1, Math.round(img.width * scale));
                    var h = Math.max(1, Math.round(img.height * scale));
                    var canvas = document.createElement("canvas");
                    canvas.width = w; canvas.height = h;
                    var ctx2 = canvas.getContext("2d");
                    ctx2.fillStyle = "#0b1220"; ctx2.fillRect(0, 0, w, h);
                    ctx2.drawImage(img, 0, 0, w, h);
                    reply(cmdId, true, { image: canvas.toDataURL("image/jpeg", JPEG_QUALITY) });
                } catch (err) {
                    reply(cmdId, false, { message: "screenshot failed: " + err });
                }
            };
            img.onerror = function () { reply(cmdId, false, { message: "could not read the viewer frame" }); };
            img.src = src;
        } catch (err) {
            reply(cmdId, false, { message: "screenshot failed: " + err });
        }
    }

    // ── clear_highlight ─────────────────────────────────────────────────────
    // Delegates to the highlight bridge's applyClear (exposed as
    // window._citydbBridge.clearHighlight) — it clears the agent's orange
    // highlight only and never touches the cyan selection. No tileset is
    // required, so it works (and simply no-ops) even before tiles load.
    function doClearHighlight(cmdId) {
        try {
            if (window._citydbBridge && window._citydbBridge.clearHighlight) {
                window._citydbBridge.clearHighlight();
            }
            reply(cmdId, true);
        } catch (err) {
            reply(cmdId, false, { message: "clear_highlight failed: " + err });
        }
    }

    window.addEventListener("message", function (event) {
        if (event.origin !== ORIGIN || event.source !== window.parent) return;
        var data = event.data;
        if (!data || typeof data !== "object") return;
        // Every handler MUST reply (ack) — if one throws, ack the failure so
        // the waiting tool gets a clear error instead of a 30 s timeout.
        var dispatch = function () {
            if (data.type === "fly") doFly(data.cmd_id, data.centroid);
            else if (data.type === "zoom") doZoom(data.cmd_id, data.zoom_m);
            else if (data.type === "view") doView(data.cmd_id, data.params);
            else if (data.type === "look") doLook(data.cmd_id, data.position, data.look_at);
            else if (data.type === "screenshot") doScreenshot(data.cmd_id);
            else if (data.type === "clear_highlight") doClearHighlight(data.cmd_id);
        };
        try { dispatch(); }
        catch (err) {
            if (data.cmd_id) reply(data.cmd_id, false, { message: "viewer command failed: " + err });
            else throw err;
        }
    });
})();
