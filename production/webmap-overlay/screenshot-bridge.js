// Bridge: lets the chat page drive the 3D viewer camera and capture screenshots.
//
// Parent -> viewer messages (same origin only, sent by the chat page's polling
// loop, see app.py):
//   {type: "fly", cmd_id, centroid: {lat, long, radius_m, height_m | null}}
//   {type: "screenshot", cmd_id}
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
// viewer -> page -> server ack endpoint; they never enter the LLM context.
(function () {
    "use strict";

    var ORIGIN = window.location.origin;
    var TARGET_WIDTH = 1024;     // capture width in px
    var JPEG_QUALITY = 0.72;
    var FLY_SETTLE_MS = 12000;   // hard cap on waiting for the camera to stop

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

    // ── fly ─────────────────────────────────────────────────────────────────
    // Fly the camera to a bounding sphere around the centroid and ack once the
    // camera has actually stopped (moveEnd), so a following screenshot is never
    // taken mid-flight. A timeout acks ok=false so the tool never hangs.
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
        if (height == null) {
            var ts = getTilesets();
            if (ts.length) {
                height = Cesium.Cartographic.fromCartesian(ts[0].boundingSphere.center).height;
            }
        }
        var center = Cesium.Cartesian3.fromDegrees(
            parseFloat(centroid.long), parseFloat(centroid.lat), height || 0);
        var small = radius < 25;
        var range = Math.max(radius / Math.sin((small ? 30 : 45) * Math.PI / 180 / 2) * (small ? 2.0 : 1.5), 35);

        // Settling is detected from the camera's ACTUAL position each rendered
        // frame, not only from moveEnd. moveEnd is swallowed when another camera
        // animation interrupts this one — which happens when the scratchpad
        // bridge's own flyTo (fired on a scratchpad push with a focus) starts
        // mid-flight — and that was the cause of spurious "did not settle"
        // timeouts. A position-based check is immune to that: we wait until the
        // camera genuinely stops, whoever last moved it. moveEnd stays as a
        // fast path, the timeout is only a backstop.
        var settled = false;
        var lastPos = null, stable = 0, start = performance.now();
        var removeEnd = null, removePost = null, pollTimer = null, timeoutTimer = null;
        var EPS = 2.0;  // metres of positional tolerance between two samples
        var finish = function (ok, message) {
            if (settled) return;
            settled = true;
            if (typeof removeEnd === "function") removeEnd();
            if (typeof removePost === "function") removePost();
            if (pollTimer) clearInterval(pollTimer);
            if (timeoutTimer) clearTimeout(timeoutTimer);
            reply(cmdId, ok, message ? { message: message } : {});
        };
        // Sample the camera position; call it often enough that the "stopped
        // moving" verdict comes out promptly. postRender covers render-on
        // demand (it only fires while frames are produced, so a 150 ms
        // interval additionally guards the idle scene); together they make
        // the check independent of Cesium's animation bookkeeping.
        var sample = function () {
            if (settled) return;
            var p = cesiumViewer.camera.position;
            if (!p) return;
            var d = lastPos ? Cesium.Cartesian3.distance(p, lastPos) : 0;
            lastPos = p.clone();
            // Give a real fly time to begin (and a no-op time to reveal
            // itself) before trusting "stopped moving"; then require a few
            // consecutive still samples (~450 ms at 150 ms spacing).
            if (performance.now() - start > 800 && d < EPS) {
                if (++stable >= 3) finish(true);
            } else {
                stable = 0;
            }
        };
        removeEnd = cesiumViewer.camera.moveEnd.addEventListener(function () { finish(true); });
        removePost = cesiumViewer.scene.postRender.addEventListener(sample);
        pollTimer = setInterval(sample, 150);
        timeoutTimer = setTimeout(function () { finish(false, "camera did not settle in time"); }, FLY_SETTLE_MS);

        cesiumViewer.camera.flyToBoundingSphere(
            new Cesium.BoundingSphere(center, radius),
            {
                offset: new Cesium.HeadingPitchRange(0, (small ? -20 : -35) * Math.PI / 180, range),
                duration: 2.0,
            });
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

    window.addEventListener("message", function (event) {
        if (event.origin !== ORIGIN || event.source !== window.parent) return;
        var data = event.data;
        if (!data || typeof data !== "object") return;
        if (data.type === "fly") doFly(data.cmd_id, data.centroid);
        else if (data.type === "screenshot") doScreenshot(data.cmd_id);
    });
})();
