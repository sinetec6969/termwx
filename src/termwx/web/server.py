"""`termwx web`: one Hub, shared by every browser on the tailnet.

Pages are server-rendered fragments; a small script swaps them in and listens on
/events (Server-Sent Events) for "this section changed", then re-fetches whatever
page is open. Every control is a POST to /api/… and changes the shared state that
all devices see, saved to the termwx config as the TUI would.

Bind to 127.0.0.1 and publish it with `tailscale serve` (see the README).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import functools
import hashlib
import json
import logging
import mimetypes
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path

from jinja2 import Environment, PackageLoader, select_autoescape
from starlette.applications import Starlette
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from .. import units as U
from ..api.http import FetchError
from ..config import Config
from ..hub import Hub
from ..models import Location
from . import views as V
from .radar import ERRORS as RADAR_ERRORS
from .radar import MapService, RadarService
from .richhtml import clamp_cols

log = logging.getLogger("termwx.web")
mimetypes.add_type("text/javascript", ".mjs")  # ES modules must be served as JavaScript
KEEPALIVE = 20  # seconds between SSE comments, so proxies keep the stream open
SCENE_FPS = 8

env = Environment(loader=PackageLoader("termwx.web", "templates"), autoescape=select_autoescape(["html"]),
                  trim_blocks=True, lstrip_blocks=True)
env.filters["tojson_attr"] = lambda v: json.dumps(v)


@functools.cache
def _version() -> str:
    """The asset version in ?v= URLs and the service worker's cache name.

    The package version plus a fingerprint of the static files: the package version
    alone doesn't change between installs of new code, and then phones keep running a
    cached app.js against the new pages.
    """
    from importlib.metadata import PackageNotFoundError, version

    try:
        v = version("termwx")
    except PackageNotFoundError:
        v = "dev"
    h = hashlib.sha256()
    static = files("termwx.web") / "static"
    for f in sorted(_walk(static), key=lambda f: str(f)):
        h.update(str(f).removeprefix(str(static)).encode())
        h.update(f.read_bytes())
    return f"{v}-{h.hexdigest()[:8]}"


def _walk(d):
    for f in d.iterdir():
        if f.is_dir():
            yield from _walk(f)
        elif f.is_file():
            yield f


def _cols(request: Request) -> int:
    return clamp_cols(request.query_params.get("cols") or request.cookies.get("cols"))


def render(name: str, **ctx) -> str:
    return env.get_template(name).render(**ctx)


# ── pages ────────────────────────────────────────────────────────────────────
async def shell(request: Request) -> HTMLResponse:
    hub: Hub = request.app.state.hub
    first = request.query_params.get("p", "now")
    first = first if first in V.PAGES else "now"
    cols = _cols(request)
    body = render(f"{first}.html", **V.page(hub, first, cols))
    html = render("shell.html", top=V.topbar(hub), sections=V.PAGE_SECTIONS, version=_version(),
                  first=first, body=body, cols=cols)
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


async def page(request: Request) -> HTMLResponse:
    name = request.path_params["page"]
    if name not in V.PAGES:
        return HTMLResponse("no such page", 404)
    hub: Hub = request.app.state.hub
    ctx = V.page(hub, name, _cols(request))
    return HTMLResponse(render(f"{name}.html", **ctx), headers={"Cache-Control": "no-store"})


async def topbar(request: Request) -> HTMLResponse:
    return HTMLResponse(render("topbar.html", top=V.topbar(request.app.state.hub)),
                        headers={"Cache-Control": "no-store"})


async def scene(request: Request) -> JSONResponse:
    hub: Hub = request.app.state.hub
    q = request.query_params
    try:
        start, n = int(q.get("tick", 0)), max(1, min(96, int(q.get("n", 48))))
    except ValueError:
        return JSONResponse({"error": "bad tick/n"}, 400)
    frames = await asyncio.to_thread(V.scene_frames, hub, _cols(request), start, n)
    return JSONResponse({"frames": frames, "fps": SCENE_FPS, "tick": start},
                        headers={"Cache-Control": "no-store"})


async def events(request: Request) -> StreamingResponse:
    hub: Hub = request.app.state.hub
    return StreamingResponse(event_stream(hub, request), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


async def event_stream(hub: Hub, request):
    q = hub.subscribe()
    try:
        yield f"event: hello\ndata: {json.dumps(hub.revs)}\n\n"
        while True:
            try:
                section, rev = await asyncio.wait_for(q.get(), KEEPALIVE)
            except TimeoutError:
                if await request.is_disconnected():
                    return
                yield ": keepalive\n\n"
                continue
            yield f"data: {json.dumps({'section': section, 'rev': rev})}\n\n"
    finally:
        hub.unsubscribe(q)


# ── radar ────────────────────────────────────────────────────────────────────
def _radar_view(request: Request):
    hub: Hub = request.app.state.hub
    q = request.query_params
    loc = hub.location
    try:
        lat = float(q["lat"]) if "lat" in q else (loc.lat if loc else 39.0)
        lon = float(q["lon"]) if "lon" in q else (loc.lon if loc else -96.0)
        span = float(q.get("span") or hub.config.radar.span_mi)
        w, h = int(q.get("w", 800)), int(q.get("h", 1000))
    except ValueError:
        return None
    return RadarService.view(lat, lon, span, w, h)


async def radar_meta(request: Request) -> JSONResponse:
    svc: RadarService = request.app.state.radar
    hub: Hub = request.app.state.hub
    view = _radar_view(request)
    if view is None:
        return JSONResponse({"error": "bad view"}, 400)
    q = request.query_params
    try:
        dx, dy, zoom = float(q.get("dx", 0)), float(q.get("dy", 0)), int(q.get("zoom", 0))
    except ValueError:
        dx = dy = zoom = 0
    if dx or dy:
        view = view.panned(dx, dy)
    if zoom:
        from .. import radar as R

        span = R.zoom_span(view.span_mi, zoom)
        if span != hub.config.radar.span_mi:
            hub.config.radar.span_mi = float(span)
            hub._save()
        view = view.spanned(span)
    view = RadarService.view(view.lat, view.lon, view.span_mi, view.width, view.height)
    try:
        meta = await svc.meta(view)
    except RADAR_ERRORS as e:
        return JSONResponse({"covered": True, "frames": [], "error": f"radar unavailable: {e}"})
    return JSONResponse(meta, headers={"Cache-Control": "no-store"})


async def radar_frame(request: Request) -> Response:
    svc: RadarService = request.app.state.radar
    view = _radar_view(request)
    try:
        when = datetime.strptime(request.query_params["t"], "%Y%m%d%H%M").replace(tzinfo=UTC)
        scale = max(1.0, min(4.0, float(request.query_params.get("scale", 1))))
    except (KeyError, ValueError):
        return Response("bad frame time", 400)
    if view is None:
        return Response("bad view", 400)
    try:
        png = await svc.frame(view, when, scale)
    except RADAR_ERRORS as e:
        return Response(f"radar unavailable: {e}", 502)
    return Response(png, media_type="image/png", headers={"Cache-Control": "private, max-age=3600"})


# ── the interactive radar map ────────────────────────────────────────────────
IMMUTABLE = {"Cache-Control": "public, max-age=31536000, immutable"}
NO_STORE = {"Cache-Control": "no-store"}


async def map_outline(request: Request) -> Response:
    data = MapService.outline_gz(request.path_params["name"])
    if data is None:
        return Response("not found", 404)
    return Response(data, media_type="application/json",
                    headers={"Content-Encoding": "gzip", "Cache-Control": "public, max-age=86400"})


async def radar_sites(request: Request) -> JSONResponse:
    return JSONResponse(MapService.sites_json(), headers={"Cache-Control": "public, max-age=86400"})


async def radar_state(request: Request) -> JSONResponse:
    svc: MapService = request.app.state.map
    return JSONResponse(svc.state(), headers=NO_STORE)


def _loop_args(request: Request):
    """(site, product, tilt) from ?site=&product=&tilt=, defaulting to the saved settings."""
    from ..nexrad import products as P
    from ..nexrad import sites as S

    svc: MapService = request.app.state.map
    q = request.query_params
    site = S.get(q.get("site", "")) if q.get("site") else svc.site()
    product = P.pick(q.get("product") or svc.hub.config.radar.product, site)
    try:
        tilt = max(0, min(product.tilts_for(site) - 1, int(q.get("tilt", svc.hub.config.radar.tilt))))
    except ValueError:
        tilt = 0
    return site, product, tilt


async def radar_markers(request: Request) -> JSONResponse:
    svc: MapService = request.app.state.map
    site, product, tilt = _loop_args(request)
    if site is None:
        return JSONResponse({"frames": {}}, headers=NO_STORE)
    try:
        out = await svc.markers(site, product, tilt)
    except RADAR_ERRORS as e:
        return JSONResponse({"frames": {}, "error": str(e)}, headers=NO_STORE)
    return JSONResponse(out, headers=NO_STORE)


async def radar_loop(request: Request) -> JSONResponse:
    svc: MapService = request.app.state.map
    site, product, tilt = _loop_args(request)
    if site is None:
        return JSONResponse({"frames": [], "error": "no radar site near here"}, headers=NO_STORE)
    try:
        out = await svc.loop(site, product, tilt)
    except RADAR_ERRORS as e:
        return JSONResponse({"frames": [], "error": f"radar unavailable: {e}"}, headers=NO_STORE)
    return JSONResponse(out, headers=NO_STORE)


async def radar_scan(request: Request) -> Response:
    svc: MapService = request.app.state.map
    try:
        data = await svc.scan_bin(request.path_params["key"], request.query_params.get("product"))
    except RADAR_ERRORS as e:
        return Response(f"radar unavailable: {e}", 502)
    if data is None:
        return Response("not found", 404)
    return Response(data, media_type="application/octet-stream", headers=IMMUTABLE)


async def radar_mosaic_frames(request: Request) -> JSONResponse:
    svc: MapService = request.app.state.map
    try:
        frames = await svc.mosaic_frames()
    except RADAR_ERRORS as e:
        return JSONResponse({"frames": [], "error": f"mosaic unavailable: {e}"}, headers=NO_STORE)
    return JSONResponse({"frames": frames}, headers=NO_STORE)


async def radar_mosaic_tile(request: Request) -> Response:
    svc: MapService = request.app.state.map
    pp, q = request.path_params, request.query_params
    hole = None
    if "hole" in q:  # lat,lon,radius_km: the selected site's own range, drawn from its scans instead
        try:
            la, lo, km = (float(v) for v in q["hole"].split(","))
            hole = (round(la, 3), round(lo, 3), max(10.0, min(500.0, km)) * 1000.0)
        except ValueError:
            return Response("bad hole", 400)
    try:
        png = await svc.mosaic_tile(pp["stamp"], int(pp["z"]), int(pp["x"]), int(pp["y"]), hole)
    except RADAR_ERRORS:
        return Response(status_code=204)  # a missing tile just stays transparent
    if png is None:
        return Response("not found", 404)
    return Response(png, media_type="image/png", headers=IMMUTABLE)


async def radar_overlays(request: Request) -> JSONResponse:
    svc: MapService = request.app.state.map
    try:
        w, s, e, n = (float(v) for v in request.query_params["bbox"].split(","))
    except (KeyError, ValueError):
        return JSONResponse({"error": "bbox=west,south,east,north"}, 400)
    try:
        fc = await svc.overlays(w, s, e, n)
    except RADAR_ERRORS:
        fc = {"type": "FeatureCollection", "features": []}
    return JSONResponse(fc, headers=NO_STORE)


async def radar_placefiles(request: Request) -> JSONResponse:
    svc: MapService = request.app.state.map
    try:
        w, s, e, n = (float(v) for v in request.query_params["bbox"].split(","))
    except (KeyError, ValueError):
        return JSONResponse({"error": "bbox=west,south,east,north"}, 400)
    return JSONResponse(await svc.placefiles(w, s, e, n), headers=NO_STORE)


async def radar_placefile_sheet(request: Request) -> Response:
    """An icon sheet one of the configured placefiles uses (already downloaded; never fetches)."""
    png = request.app.state.hub.radar_placefiles.sheet_png(request.query_params.get("u", ""))
    if png is None:
        return Response("not found", 404)
    return Response(png, media_type="image/png", headers={"Cache-Control": "max-age=3600"})


# ── controls ─────────────────────────────────────────────────────────────────
async def _body(request: Request) -> dict:
    try:
        data = await request.json()
    except (ValueError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _ok(**extra) -> JSONResponse:
    return JSONResponse({"ok": True, **extra})


def _bad(msg: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"ok": False, "error": msg}, status)


async def search(request: Request) -> JSONResponse:
    hub: Hub = request.app.state.hub
    text = (request.query_params.get("q") or "").strip()
    if not text:
        return JSONResponse({"results": []})
    try:
        results = await hub.search(text)
    except FetchError as e:
        return _bad(str(e), 502)
    return JSONResponse({"results": [{**r.to_dict(), "label": r.label, "coords": r.coords} for r in results]})


async def api(request: Request) -> JSONResponse:
    hub: Hub = request.app.state.hub
    action = request.path_params["action"]
    d = await _body(request)
    try:
        if action == "location":
            if d.get("auto"):
                await hub.autolocate()
            else:
                hub.set_location(Location.from_dict(d))
        elif action == "favorite":
            return _ok(favorite=hub.toggle_favorite())
        elif action == "units":
            units = d.get("units") or (U.METRIC if hub.config.units == U.IMPERIAL else U.IMPERIAL)
            if units not in (U.IMPERIAL, U.METRIC):
                return _bad("units must be imperial or metric")
            hub.set_units(units)
        elif action == "refresh":
            hub.refresh()
        elif action == "airport":
            hub.set_aviation_station(str(d.get("icao", "")))
        elif action == "runway":
            from .. import aviation as A

            text = str(d.get("value", "")).strip()
            if not text:
                hub.set_runway(None, None)
            elif text in dict(hub.runway_ends()):
                hub.set_runway(text, None)
            else:
                hdg = A.parse_runway_heading(text)
                if hdg is None:
                    return _bad(f"“{text}” is not a runway (e.g. 18, 36L) or heading (e.g. 175)")
                ident = text.upper().replace("RWY", "").strip()
                hub.set_runway(ident if len(ident.rstrip("LRC")) <= 2 else "", hdg)
        elif action == "drone/tick":
            hub.toggle_drone_tick(str(d["id"]))
        elif action == "drone/clear":
            hub.clear_drone_ticks()
        elif action == "drone/plan":
            from .. import drone as D

            alt = d.get("altitude_ft")
            if alt is not None and not 0 < int(alt) <= D.MAX_ALTITUDE_FT:
                return _bad(f"Part 107 altitude is 1–{D.MAX_ALTITUDE_FT} ft AGL")
            win = d.get("window_hours")
            hub.set_drone_plan(window_hours=int(win) if win is not None else None,
                               altitude_ft=int(alt) if alt is not None else None)
        elif action == "sats/update":
            hub.update_tles()
        elif action == "sats/settings":
            if "min_elevation" in d:
                hub.set_sat_min_elevation(float(d["min_elevation"]))
            if "tle_refresh_hours" in d:
                hub.set_tle_interval(float(d["tle_refresh_hours"]))
            if "track" in d:
                track = d["track"]
                if isinstance(track, str):
                    track = [t for t in track.replace("\n", ",").split(",")]
                hub.set_sat_track([str(t) for t in track])
        elif action == "radar":
            err = request.app.state.map.update(d)
            if err:
                return _bad(err)
            return _ok(state=request.app.state.map.state())
        elif action.startswith("push/"):
            return await _push_action(hub, action, d)
        elif action == "alerts/nearby":
            miles = float(d["miles"])
            if not 0 <= miles <= 100:
                return _bad("nearby distance is 0–100 miles")
            hub.set_nearby(miles)
        elif action == "radar/counties":
            hub.config.radar.counties = not hub.config.radar.counties
            hub._save()
            hub._changed("settings")
        else:
            return _bad("unknown action", 404)
    except (KeyError, TypeError, ValueError) as e:
        return _bad(f"bad request: {e}")
    except FetchError as e:
        return _bad(str(e), 502)
    return _ok()


# ── app ──────────────────────────────────────────────────────────────────────
async def _push_action(hub: Hub, action: str, d: dict) -> JSONResponse:
    push = hub.push
    if push is None:
        return _bad("notifications aren't available (install termwx[web])", 501)
    if action == "push/subscribe":
        if not push.subscribe(d.get("subscription"), str(d.get("label") or "")[:80]):
            return _bad("that isn't a usable push subscription")
        from .push import Message

        n = 0
        if not d.get("quiet"):  # a browser re-registering by itself shouldn't buzz
            n = await push.send(Message("termwx alerts are on", "Warnings for "
                                        f"{hub.location.name if hub.location else 'your location'} will show up here.",
                                        "termwx-test"), str(d["subscription"]["endpoint"]))
        hub.refresh_alerts()  # anything already active goes out now
        return _ok(subscribed=True, delivered=bool(n), devices=len(push.subscriptions))
    endpoint = str(d.get("endpoint") or "")
    if action == "push/unsubscribe":
        push.unsubscribe(endpoint)
        return _ok(subscribed=False, devices=len(push.subscriptions))
    if action == "push/status":
        return _ok(subscribed=push.has(endpoint), devices=len(push.subscriptions))
    if action == "push/test":
        if not push.has(endpoint):
            return _bad("this device isn't subscribed")
        from .push import Message

        n = await push.send(Message("termwx test", "Notifications work on this device.", "termwx-test"), endpoint)
        return _ok(delivered=bool(n))
    return _bad("unknown action", 404)


async def push_key(request: Request) -> JSONResponse:
    push = request.app.state.hub.push
    return JSONResponse({"available": push is not None, "key": push.public_key if push else ""},
                        headers={"Cache-Control": "no-store"})


class CsrfGuard:
    """Controls need a custom header (so a cross-site form or fetch can't send one without
    a CORS preflight we never approve) and must not come from another site."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["method"] not in ("GET", "HEAD", "OPTIONS"):
            headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
            if headers.get("x-termwx") != "1" or headers.get("sec-fetch-site", "same-origin") == "cross-site":
                await JSONResponse({"ok": False, "error": "forbidden"}, 403)(scope, receive, send)
                return
        await self.app(scope, receive, send)


async def manifest(request: Request) -> Response:
    return Response(render("manifest.webmanifest"), media_type="application/manifest+json")


async def service_worker(request: Request) -> Response:
    body = (files("termwx.web") / "static" / "sw.js").read_text()
    return Response(body.replace("__VERSION__", _version()), media_type="text/javascript",
                    headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


def create_app(hub: Hub, start_hub: bool = True) -> Starlette:
    @contextlib.asynccontextmanager
    async def lifespan(app):
        app.state.hub = hub
        if hub.push is None:
            try:
                from .push import PushService
            except ImportError:  # cryptography missing: no phone notifications, everything else works
                log.warning("phone notifications are off: install termwx[web] for the cryptography package")
            else:
                hub.push = PushService(hub.config.path.parent)
        app.state.radar = RadarService(hub)
        app.state.map = MapService(app.state.radar)
        if start_hub:
            await hub.start()
        try:
            yield
        finally:
            await hub.stop()
            if hub.push is not None:
                await hub.push.aclose()

    static = StaticFiles(directory=str(files("termwx.web") / "static"))
    app = Starlette(
        routes=[
            Route("/", shell),
            Route("/p/{page}", page),
            Route("/f/topbar", topbar),
            Route("/scene", scene),
            Route("/events", events),
            Route("/push/key", push_key),
            Route("/radar/meta", radar_meta),
            Route("/radar/frame.png", radar_frame),
            Route("/map/{name}.json", map_outline),
            Route("/radar/sites.json", radar_sites),
            Route("/radar/state", radar_state),
            Route("/radar/loop", radar_loop),
            Route("/radar/markers", radar_markers),
            Route("/radar/scan/{key}.bin", radar_scan),
            Route("/radar/mosaic/frames", radar_mosaic_frames),
            Route("/radar/mosaic/{stamp}/{z:int}/{x:int}/{y:int}.png", radar_mosaic_tile),
            Route("/radar/overlays", radar_overlays),
            Route("/radar/placefiles", radar_placefiles),
            Route("/radar/placefile-sheet", radar_placefile_sheet),
            Route("/api/search", search),
            Route("/api/{action:path}", api, methods=["POST"]),
            Route("/manifest.webmanifest", manifest),
            Route("/sw.js", service_worker),
            Mount("/static", static, name="static"),
        ],
        lifespan=lifespan,
    )
    app.add_middleware(CsrfGuard)
    app.add_middleware(GZipMiddleware, minimum_size=1024)  # scans, the map library; SSE is left alone
    return app


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="termwx web", description="Serve termwx as a mobile web page.")
    p.add_argument("--host", default="127.0.0.1",
                   help="address to listen on (default 127.0.0.1; publish with `tailscale serve`)")
    p.add_argument("--port", type=int, default=8787)
    p.add_argument("--config", type=Path, help="settings file (default: the termwx config shared with the TUI)")
    p.add_argument("-l", "--location", help='place to start with: "City, ST", ZIP, or "lat,lon"')
    p.add_argument("--demo-alert", action="store_true", help="inject sample alerts to preview alert handling")
    args = p.parse_args(argv)

    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    cfg = Config.load(args.config)
    hub = Hub(cfg, location_query=args.location, demo_alert=args.demo_alert)
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        log.warning("listening on %s: anyone who can reach it can see and change your termwx settings", args.host)
    uvicorn.run(create_app(hub), host=args.host, port=args.port, log_level="warning", proxy_headers=True)
    return 0
