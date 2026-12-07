"""termwx command-line entry point."""

from __future__ import annotations

import argparse
import asyncio
import sys
from importlib.metadata import PackageNotFoundError, version

from .config import Config
from .units import IMPERIAL, METRIC


def _version() -> str:
    try:
        return version("termwx")
    except PackageNotFoundError:
        return "unknown"


def _probe_graphics() -> None:
    """Let textual-image ask the terminal about kitty/sixel graphics and cell size.

    It has to happen before Textual takes over the terminal; the radar page then
    only looks at what was found. Any failure just means half-block radar.
    """
    try:
        import textual_image.renderable  # noqa: F401
        import textual_image.widget  # noqa: F401
    except Exception:  # noqa: BLE001
        pass


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["setup"]:
        from .setup_wizard import main as setup

        return setup(argv[1:])
    if argv[:1] == ["web"]:
        try:
            from .web.server import main as web
        except ImportError as e:
            print(f"termwx web needs the optional web dependencies ({e.name}).\n"
                  "Install them with:  pip install 'termwx[web]'   (or re-run ./install.sh --web)", file=sys.stderr)
            return 1
        return web(argv[1:])

    p = argparse.ArgumentParser(
        prog="termwx",
        description="Ultimate terminal weather.",
        epilog="Run `termwx setup` to choose your location, units, airport and preferences.",
    )
    p.add_argument("--version", action="version", version=f"termwx {_version()}")
    p.add_argument("-l", "--location", help='place to show: "City, ST", ZIP, or "lat,lon"')
    p.add_argument("-u", "--units", choices=[IMPERIAL, METRIC], help="override saved units")
    p.add_argument("--once", action="store_true", help="print a snapshot and exit (no TUI)")
    p.add_argument(
        "--airport",
        metavar="ICAO",
        help='aviation station to use instead of the nearest one, e.g. KCLT ("auto" = nearest; saved)',
    )
    p.add_argument("--aviation", action="store_true", help="with --once: print a larger aviation snapshot")
    p.add_argument("--demo-alert", action="store_true", help="inject sample alerts to preview alert handling")
    p.add_argument("--no-anim", action="store_true", help="disable the animated scene")
    args = p.parse_args(argv)

    cfg = Config.load()
    units = args.units or cfg.units
    if args.airport:
        ident = args.airport.strip().upper()
        cfg.aviation_station = "" if ident == "AUTO" else ident

    if args.once:
        from .once import snapshot

        return asyncio.run(snapshot(cfg, args.location, units, demo=args.demo_alert, aviation_detail=args.aviation))

    if cfg.radar.graphics != "off":
        _probe_graphics()

    from .app import TermWx

    if args.units:
        cfg.units = args.units
    if args.no_anim:
        cfg.animate = False
    app = TermWx(cfg, location_query=args.location, demo_alert=args.demo_alert)
    app.run()
    return app.return_code or 0


if __name__ == "__main__":
    sys.exit(main())
