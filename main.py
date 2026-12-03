#!/usr/bin/env python3
"""
Prompt Bridge: Voice dictation & text relay from mobile to Mac.
Direct input router for specific, already-running terminal agent instances.
"""

import argparse
from bridge.server import run


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Prompt Bridge: Zero-Exposure P2P Remote Dictation for Terminal Agents")
    parser.add_argument("port", nargs="?", type=int, default=None, help="Port to listen on (default: 8765)")
    parser.add_argument("--port", "-p", dest="opt_port", type=int, default=None, help="Port to listen on (default: 8765)")
    parser.add_argument(
        "--expose-lan",
        action="store_true",
        default=False,
        help="Enable authenticated HTTPS LAN access (requires a TLS certificate, key and token)"
    )

    parser.add_argument(
        "--enable-focused-app",
        action="store_true",
        help="Show the Focused App target for the active Mac window",
    )

    args = parser.parse_args()
    port = args.opt_port if args.opt_port is not None else args.port
    try:
        run(port=port, expose_lan=args.expose_lan, enable_focused_app=args.enable_focused_app)
    except (ValueError, OSError) as exc:
        parser.exit(1, f"bridge: {exc}\n")
