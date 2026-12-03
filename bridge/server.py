"""
HTTP Server and Web Interface for Prompt Bridge.
"""

import sys
import os
import json
import socket
import secrets
import logging
import ipaddress
import ssl
import threading
import urllib.parse
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

from bridge.models import PromptRequest, valid_prompt
from bridge.config import Config
from bridge.discovery import SessionDiscovery, session_is_current
from bridge.targets import TargetManager
from bridge.adapters.factory import AdapterFactory, get_adapter
from bridge.router import PromptRouter
from bridge.compressor import format_raw_tail
from bridge.p2p import P2PManager
from bridge.qrcode import print_qr_code

logger = logging.getLogger("PromptBridge.Server")


def get_lan_ip() -> str:
    """Detects primary LAN IPv4 address with fallback to local interface inspection."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        if not ip.startswith("127."):
            return ip
    except Exception:
        pass

    try:
        hostname = socket.gethostname()
        for ip in socket.gethostbyname_ex(hostname)[2]:
            if not ip.startswith("127."):
                return ip
    except Exception:
        pass

    return "127.0.0.1"


def get_mdns_hostname() -> str:
    """Returns local mDNS hostname (e.g. my-mac.local) for reliable LAN addressing."""
    try:
        h = socket.gethostname()
        if not h.endswith(".local"):
            return f"{h}.local"
        return h
    except Exception:
        return ""



HTML_PATH = Path(__file__).resolve().parent.parent / "docs" / "index.html"


def get_html_bytes() -> bytes:
    """Loads frontend HTML content from docs/index.html with fallback."""
    if HTML_PATH.is_file():
        return HTML_PATH.read_bytes()
    return b"<!DOCTYPE html><html><body><h1>Prompt Bridge</h1><p>docs/index.html not found.</p></body></html>"


# Module-level alias for backward compatibility
HTML_TEMPLATE = get_html_bytes().decode("utf-8")


class BridgeServer(ThreadingHTTPServer):
    """Threading HTTP server with graceful client disconnect handling and TCP_NODELAY."""
    daemon_threads = True
    allow_reuse_address = True

    tls_context = None

    def server_activate(self):
        self._request_slots = threading.BoundedSemaphore(32)
        super().server_activate()

    def process_request(self, request, client_address):
        if not self._request_slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._request_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._request_slots.release()

    def get_request(self):
        sock, addr = super().get_request()
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.settimeout(10)
            if self.tls_context:
                sock = self.tls_context.wrap_socket(sock, server_side=True, do_handshake_on_connect=False)
            return sock, addr
        except OSError:
            sock.close()
            raise

    def handle_error(self, request, client_address):
        """Suppress noisy tracebacks for normal socket disconnects/resets."""
        exc_type, exc_val, _ = sys.exc_info()
        if exc_type and (
            issubclass(exc_type, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, TimeoutError, socket.error))
            or isinstance(exc_val, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, TimeoutError, socket.error))
        ):
            logger.debug("Client connection reset/aborted (%s): %s", client_address, exc_val)
            return
        super().handle_error(request, client_address)


MAX_BODY_SIZE = 64 * 1024  # 64 KB limit to prevent memory exhaustion DoS


class BridgeRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 10

    def log_message(self, format, *args):
        return

    def _send(self, status, body=b"", content_type="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status, data):
        self._send(status, json.dumps(data).encode("utf-8"))

    def _error(self, status, message):
        if self.command == "POST":
            self.close_connection = True
        self._json(status, {"success": False, "error": message})

    def _is_authenticated(self):
        token = self.server.config.auth_token
        if not token:
            return True
        auth = self.headers.get("Authorization", "")
        provided = auth[7:].strip() if auth.startswith("Bearer ") else ""
        return any(secrets.compare_digest(value.encode("utf-8"), token.encode("utf-8"))
                   for value in (provided, self.headers.get("X-Auth-Token", "")))

    def _is_same_origin(self):
        scheme = "https" if self.server.tls_context else "http"
        host = self.headers.get("Host", "")
        try:
            parsed = urllib.parse.urlsplit(f"{scheme}://{host}")
            if (not parsed.hostname or parsed.username is not None or parsed.path
                    or parsed.query or parsed.fragment or len(self.headers.get_all("Host", [])) != 1):
                return False
            if not self.server.tls_context:
                if parsed.hostname != "localhost":
                    if not ipaddress.ip_address(parsed.hostname).is_loopback:
                        return False
                if (parsed.port or 80) != self.server.server_port:
                    return False
        except ValueError:
            return False
        origin = self.headers.get("Origin")
        return (self.headers.get("Sec-Fetch-Site", "").lower() != "cross-site"
                and (origin is None or origin.lower() == f"{scheme}://{host.lower()}"))

    def _authorize(self):
        if not self._is_same_origin():
            self._error(403, "Invalid request origin or host")
            return False
        if not self._is_authenticated():
            self._error(401, "Unauthorized")
            return False
        return True

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        if not self._is_same_origin():
            self._error(403, "Invalid request origin or host")
            return
        path, _, query = self.path.partition("?")
        if path in ("/", "/index.html"):
            self._send(200, get_html_bytes(), "text/html; charset=utf-8")
        elif path == "/ping":
            if self._authorize():
                self._json(200, {"status": "ok"})
        elif path in ("/favicon.ico", "/favicon.svg", "/favicon.png", "/apple-touch-icon.png"):
            asset = HTML_PATH.parent / path.lstrip("/")
            if asset.is_file():
                types = {".ico": "image/x-icon", ".svg": "image/svg+xml", ".png": "image/png"}
                self._send(200, asset.read_bytes(), types[asset.suffix])
            else:
                self._error(404, "Not found")
        elif path in ("/targets", "/terminal/tail", "/p2p/info"):
            if not self._authorize():
                return
            if path == "/targets":
                targets = self.server.target_manager.get_targets()
                default = self.server.target_manager.pick_auto(targets)
                self._json(200, {"targets": [t.to_client_dict() for t in targets],
                                 "default_target": default.id if default else "auto"})
            elif path == "/p2p/info":
                manager = self.server.p2p_manager
                self._json(200, {"success": True, "room": manager.room_id if manager else ""})
            else:
                self._terminal_tail(query)
        else:
            self._error(404, "Not found")

    def _terminal_tail(self, query):
        params = urllib.parse.parse_qs(query)
        target_id = params.get("target", ["auto"])[0]
        try:
            count = min(200, max(1, int(params.get("lines", ["40"])[0])))
        except ValueError:
            count = 40
        manager = self.server.target_manager
        target = manager.resolve(target_id)
        if target and target.id == "focused":
            target = manager.resolve("auto") or target
        if not target or not session_is_current(target):
            self._error(404, "Target session not found")
            return
        raw = get_adapter(target).get_history(target, lines=max(count, 50))
        content = format_raw_tail(raw, lines=count)[-15000:]
        self._json(200, {"success": True, "target_id": target.id, "target_name": target.name,
                         "mode": "raw", "content": content, "is_busy": target.is_busy})

    def do_POST(self):
        if self.path.partition("?")[0] != "/prompt":
            self._error(404, "Not found")
            return
        if not self._authorize():
            return
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") or len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit():
            self._error(400, "Invalid Content-Length")
            return
        if len(lengths[0].lstrip("0")) > 5:
            self._error(413, "Payload exceeds maximum allowed size (64KB)")
            return
        length = int(lengths[0].lstrip("0") or "0")
        if length > MAX_BODY_SIZE:
            self._error(413, "Payload exceeds maximum allowed size (64KB)")
            return
        try:
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError("Incomplete request")
            data = json.loads(body)
        except (ValueError, RecursionError):
            self._error(400, "Invalid JSON request")
            return
        if not isinstance(data, dict):
            self._error(400, "Invalid prompt request")
            return
        request = PromptRequest(prompt=data.get("prompt", ""), target=data.get("target", "auto"),
                                action=data.get("action", "execute"))
        if not valid_prompt(request):
            self._error(400, "Prompt cannot be empty or contain invalid fields")
            return
        try:
            result = self.server.router.route(request)
        except Exception:
            logger.exception("Prompt delivery failed")
            self._error(500, "Delivery status unknown")
            return
        self._json(200 if result.success else 400, result.to_dict())


def create_server(config: Optional[Config] = None, p2p_manager: Optional[P2PManager] = None,
                  expose_lan: bool = False) -> BridgeServer:
    config = config or Config()
    if config.auth_token is not None and (
        not isinstance(config.auth_token, str)
        or not config.auth_token.isascii()
        or any(not (32 < ord(char) < 127) for char in config.auth_token)
    ):
        raise ValueError("auth_token must contain only printable ASCII without spaces")
    lan = expose_lan or config.expose_lan
    context = None
    if lan:
        if not config.tls_cert or not config.tls_key:
            raise ValueError("Direct LAN mode requires BRIDGE_TLS_CERT and BRIDGE_TLS_KEY")
        if not config.auth_token or len(config.auth_token) < 32:
            raise ValueError("Direct LAN mode requires a random BRIDGE_AUTH_TOKEN of at least 32 characters")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(config.tls_cert, config.tls_key)

    manager = TargetManager(discovery=SessionDiscovery(), config=config)
    server = BridgeServer(("0.0.0.0" if lan else "127.0.0.1", config.port), BridgeRequestHandler)
    server.config = config
    server.target_manager = manager
    server.router = PromptRouter(target_manager=manager, adapter_factory=AdapterFactory())
    server.p2p_manager = p2p_manager
    server.tls_context = context
    return server


def run(port: Optional[int] = None, expose_lan: bool = False, p2p: bool = True,
        enable_focused_app: bool = False):
    """Starts the Prompt Bridge HTTP server with default P2P Zero-Exposure WebRTC pairing."""
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] [%(name)s] [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S"
    )

    config = Config()
    if port is not None:
        config.port = port
    if expose_lan:
        config.expose_lan = True

    if enable_focused_app:
        config.enable_legacy_paste = True

    p2p_manager = P2PManager() if p2p and not config.expose_lan else None
    server = create_server(config, p2p_manager=p2p_manager)
    with server:
        try:
            if config.expose_lan:
                host = os.environ.get("BRIDGE_LAN_HOST") or get_mdns_hostname() or get_lan_ip()
                fragment = urllib.parse.urlencode({"token": config.auth_token})
                url = f"https://{host}:{server.server_port}/#{fragment}"
                try:
                    print(print_qr_code(url), flush=True)
                except ValueError:
                    pass
                print(f"LAN pairing: {url}", flush=True)
                print("Use a hostname or address covered by the TLS certificate.", flush=True)
            elif p2p_manager:
                p2p_manager.start_relay(server.router, server.target_manager)
                print(p2p_manager.get_pairing_banner(), flush=True)
            else:
                print(f"Local client: http://localhost:{server.server_port}", flush=True)
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nPrompt Bridge stopped.")
        finally:
            if p2p_manager:
                p2p_manager.stop()
