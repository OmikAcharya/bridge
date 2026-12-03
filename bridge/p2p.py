"""
Peer-to-Peer (P2P) Zero-Exposure Relay & Terminal Bridge for Prompt Bridge.
Enables instant, end-to-end encrypted (E2EE) remote terminal interaction over public networks
without exposing local ports or IP addresses.
"""

import os
import secrets
import struct
import base64
import socket
from concurrent.futures import ThreadPoolExecutor
import hmac
import hashlib
import threading
import time
import json
import logging
from urllib.parse import urlencode, urlsplit
from typing import Dict, Any, Optional, Tuple

from bridge.qrcode import print_qr_code
from bridge.models import PromptRequest, valid_prompt
from bridge.compressor import format_raw_tail
from bridge.discovery import session_is_current
from bridge.adapters.factory import get_adapter

logger = logging.getLogger("PromptBridge.P2P")

DEFAULT_HOSTED_CLIENT_URL = os.environ.get("BRIDGE_CLIENT_URL", "https://omikacharya.github.io/bridge")
DEFAULT_MQTT_BROKERS = [
    ("public.cloud.shiftr.io", 443, True, "/mqtt", "public", "public"),
    ("broker.hivemq.com", 8884, True, "/mqtt", None, None),
    ("broker.emqx.io", 8084, True, "/mqtt", None, None),
]
DEFAULT_MQTT_BROKER = os.environ.get("BRIDGE_MQTT_BROKER", "public.cloud.shiftr.io")
DEFAULT_MQTT_PORT = int(os.environ.get("BRIDGE_MQTT_PORT", "443"))


MAX_PACKET_SIZE = 256 * 1024
MAX_PROMPT_REQUESTS = 8192


class P2PCrypto:
    """
    Standard-library CTR + Encrypt-then-MAC (HMAC-SHA256) Authenticated Encryption.
    Provides true zero-knowledge end-to-end encryption between Phone and Mac.
    """

    def __init__(self, raw_key: str):
        self.master_key = hashlib.sha256(raw_key.encode("utf-8")).digest()
        self.k_enc = hmac.new(self.master_key, b"enc", hashlib.sha256).digest()
        self.k_mac = hmac.new(self.master_key, b"mac", hashlib.sha256).digest()

    def encrypt(self, plaintext: str) -> dict:
        """Encrypts plaintext string into an authenticated {nonce, ct, tag} envelope."""
        data = plaintext.encode("utf-8")
        nonce = secrets.token_bytes(16)
        keystream = b"".join(
            hmac.new(self.k_enc, nonce + struct.pack(">I", i), hashlib.sha256).digest()
            for i in range((len(data) + 31) // 32)
        )[:len(data)]
        ciphertext = bytes(b ^ k for b, k in zip(data, keystream))
        tag = hmac.new(self.k_mac, nonce + ciphertext, hashlib.sha256).hexdigest()
        return {"nonce": nonce.hex(), "ct": ciphertext.hex(), "tag": tag}

    def decrypt(self, envelope: dict) -> str:
        """Verifies MAC and decrypts ciphertext envelope into plaintext string."""
        if not isinstance(envelope, dict) or "nonce" not in envelope or "ct" not in envelope or "tag" not in envelope:
            raise ValueError("Malformed ciphertext envelope")

        nonce = bytes.fromhex(envelope["nonce"])
        if len(nonce) != 16:
            raise ValueError("Invalid nonce length")
        ciphertext = bytes.fromhex(envelope["ct"])
        tag = envelope["tag"]

        expected_tag = hmac.new(self.k_mac, nonce + ciphertext, hashlib.sha256).hexdigest()
        if not secrets.compare_digest(tag, expected_tag):
            raise ValueError("MAC verification failed - message tampered or wrong key")

        keystream = b"".join(
            hmac.new(self.k_enc, nonce + struct.pack(">I", i), hashlib.sha256).digest()
            for i in range((len(ciphertext) + 31) // 32)
        )[:len(ciphertext)]
        return bytes(b ^ k for b, k in zip(ciphertext, keystream)).decode("utf-8")


class MiniMQTTClient:
    """Pure Python standard library MQTT v3.1.1 client supporting raw TCP and WSS."""

    def __init__(
        self,
        host: str = DEFAULT_MQTT_BROKER,
        port: int = DEFAULT_MQTT_PORT,
        client_id: str = "",
        is_ws: Optional[bool] = None,
        path: str = "/mqtt",
        username: Optional[str] = None,
        password: Optional[str] = None,
    ):
        self.host = host
        self.port = port
        self.is_ws = (port == 443) if is_ws is None else is_ws
        self.path = path or "/mqtt"
        self.username = username
        self.password = password
        self.client_id = (client_id or f"mac_pb_{secrets.token_hex(4)}").encode("utf-8")
        self.sock: Optional[socket.socket] = None
        self.running = False
        self._lock = threading.RLock()
        self._buf = bytearray()
        self.last_pong = 0.0

    def connect(self) -> bool:
        with self._lock:
            self._buf.clear()
            if self.sock:
                try:
                    self.sock.close()
                except Exception:
                    pass
            raw_sock = socket.create_connection((self.host, self.port), timeout=6)
            if self.is_ws:
                import ssl
                ctx = ssl.create_default_context()
                self.sock = ctx.wrap_socket(raw_sock, server_hostname=self.host)
                ws_key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
                req = (
                    f"GET {self.path} HTTP/1.1\r\n"
                    f"Host: {self.host}\r\n"
                    f"Upgrade: websocket\r\n"
                    f"Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Key: {ws_key}\r\n"
                    f"Sec-WebSocket-Version: 13\r\n"
                    f"Sec-WebSocket-Protocol: mqtt\r\n\r\n"
                )
                self.sock.sendall(req.encode())
                header = bytearray()
                deadline = time.monotonic() + 6
                while not header.endswith(b"\r\n\r\n") and len(header) < 8192:
                    part = self._recv_exact(1, deadline)
                    if not part:
                        raise ConnectionError("Incomplete WebSocket handshake")
                    header.extend(part)
                status, *headers = header.decode("ascii").split("\r\n")
                fields = dict((key.lower(), value.strip()) for key, _, value in
                              (line.partition(":") for line in headers if ":" in line))
                accept = base64.b64encode(hashlib.sha1(
                    (ws_key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")
                ).digest()).decode("ascii")
                if (not header.endswith(b"\r\n\r\n") or status.split()[1:2] != ["101"]
                        or fields.get("sec-websocket-accept") != accept
                        or fields.get("sec-websocket-protocol") != "mqtt"):
                    raise ConnectionError(f"WS handshake failed on {self.host}")
            else:
                self.sock = raw_sock

            cid = self.client_id
            uname = self.username.encode("utf-8") if self.username else None
            pword = self.password.encode("utf-8") if self.password else None
            flags = 0xC2 if (uname and pword) else 0x02

            payload = struct.pack(">H", len(cid)) + cid
            if uname:
                payload += struct.pack(">H", len(uname)) + uname
            if pword:
                payload += struct.pack(">H", len(pword)) + pword

            var_header = b"\x00\x04MQTT\x04" + bytes([flags]) + b"\x00\x3c"
            rem = len(var_header) + len(payload)
            pkt = bytearray([0x10])
            while True:
                b = rem % 128
                rem //= 128
                if rem > 0:
                    b |= 128
                pkt.append(b)
                if rem <= 0:
                    break
            pkt.extend(var_header + payload)

            self._send_raw(pkt)
            resp = self._recv_raw_packet(timeout=5.0)
            if not resp or len(resp) != 4 or resp[0] != 0x20 or resp[3] != 0x00:
                raise ConnectionError(f"MQTT Connack rejected: {list(resp) if resp else 'None'}")
            self.running = True
            self.last_pong = time.monotonic()
            return True

    def _send_raw(self, pkt: bytes):
        try:
            if self.is_ws:
                mask = secrets.token_bytes(4)
                masked = bytes([b ^ mask[i % 4] for i, b in enumerate(pkt)])
                rem = len(pkt)
                if rem < 126:
                    h = bytes([0x82, 0x80 | rem])
                elif rem < 65536:
                    h = bytes([0x82, 0x80 | 126]) + struct.pack(">H", rem)
                else:
                    h = bytes([0x82, 0x80 | 127]) + struct.pack(">Q", rem)
                self.sock.sendall(h + mask + masked)
            else:
                self.sock.sendall(pkt)
        except Exception:
            self.running = False
            raise

    def _recv_exact(self, n: int, deadline: Optional[float] = None) -> Optional[bytes]:
        buf = bytearray()
        while len(buf) < n:
            try:
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise socket.timeout()
                    self.sock.settimeout(remaining)
                chunk = self.sock.recv(n - len(buf))
                if not chunk:
                    self.running = False
                    return None
                buf.extend(chunk)
            except (socket.timeout, TimeoutError):
                if buf:
                    self.running = False
                return None
            except Exception:
                self.running = False
                return None
        return bytes(buf)

    def _extract_packet_from_buf(self) -> Optional[bytes]:
        if len(self._buf) < 2:
            return None
        multiplier = 1
        rem_len = 0
        idx = 1
        found = False
        while idx < len(self._buf) and idx <= 4:
            b = self._buf[idx]
            rem_len += (b & 127) * multiplier
            multiplier *= 128
            idx += 1
            if (b & 128) == 0:
                found = True
                break
        if not found:
            if idx == 5:
                self.running = False
                self._buf.clear()
            return None
        if rem_len > MAX_PACKET_SIZE:
            self.running = False
            self._buf.clear()
            return None
        total_len = idx + rem_len
        if len(self._buf) >= total_len:
            pkt = bytes(self._buf[:total_len])
            del self._buf[:total_len]
            return pkt
        return None

    def _recv_raw_packet(self, timeout: float = 1.0) -> Optional[bytes]:
        pkt = self._extract_packet_from_buf()
        if pkt:
            return pkt
        if not self.sock:
            return None

        deadline = time.monotonic() + timeout
        try:
            while self.sock and time.monotonic() < deadline:
                rem_time = max(0.05, deadline - time.monotonic())
                self.sock.settimeout(rem_time)
                if self.is_ws:
                    head = self._recv_exact(2, deadline)
                    if not head:
                        return None
                    opcode = head[0] & 0x0F
                    has_mask = bool(head[1] & 0x80)
                    rem = head[1] & 0x7F
                    if rem == 126:
                        ext = self._recv_exact(2, deadline)
                        if not ext:
                            self.running = False
                            return None
                        rem = struct.unpack(">H", ext)[0]
                    elif rem == 127:
                        ext = self._recv_exact(8, deadline)
                        if not ext:
                            self.running = False
                            return None
                        rem = struct.unpack(">Q", ext)[0]

                    if rem > MAX_PACKET_SIZE or (opcode >= 8 and rem > 125):
                        self.running = False
                        return None
                    mask = self._recv_exact(4, deadline) if has_mask else None
                    if has_mask and not mask:
                        self.running = False
                        return None

                    payload = self._recv_exact(rem, deadline)
                    if payload is None:
                        self.running = False
                        return None
                    if has_mask and mask:
                        payload = bytes([b ^ mask[i % 4] for i, b in enumerate(payload)])

                    # RFC 6455: reply to ping with pong
                    if opcode == 0x9:
                        mask_p = secrets.token_bytes(4)
                        masked_b = bytes([b ^ mask_p[i % 4] for i, b in enumerate(payload)])
                        with self._lock:
                            self.sock.sendall(bytes([0x8A, 0x80 | len(payload)]) + mask_p + masked_b)
                        continue
                    elif opcode == 0x8:  # Close
                        self.running = False
                        return None
                    elif opcode == 0xA:  # Pong
                        continue
                    elif opcode in (0x0, 0x2):  # MQTT bytes, including continuation frames
                        if len(self._buf) + len(payload) > MAX_PACKET_SIZE + 5:
                            self.running = False
                            self._buf.clear()
                            return None
                        self._buf.extend(payload)
                        pkt = self._extract_packet_from_buf()
                        if pkt:
                            return pkt
                    else:
                        continue
                else:
                    chunk = self.sock.recv(4096)
                    if not chunk:
                        self.running = False
                        return None
                    self._buf.extend(chunk)
                    pkt = self._extract_packet_from_buf()
                    if pkt:
                        return pkt
        except (socket.timeout, TimeoutError):
            return self._extract_packet_from_buf()
        except Exception:
            self.running = False
            return None
        return self._extract_packet_from_buf()

    def subscribe(self, topic: str):
        with self._lock:
            if not self.sock:
                return
            top_b = topic.encode("utf-8")
            msg_id = 1
            payload = struct.pack(">H", msg_id) + struct.pack(">H", len(top_b)) + top_b + b"\x00"
            pkt = bytearray([0x82, len(payload)]) + payload
            self._send_raw(pkt)
            ack = self._recv_raw_packet(timeout=5.0)
            if ack != b"\x90\x03\x00\x01\x00":
                raise ConnectionError("Relay subscription rejected")

    def publish(self, topic: str, payload_str: str):
        with self._lock:
            if not self.sock:
                return
            top_b = topic.encode("utf-8")
            pay_b = payload_str.encode("utf-8")
            var_header = struct.pack(">H", len(top_b)) + top_b
            body = var_header + pay_b
            rem = len(body)
            pkt = bytearray([0x30])  # PUBLISH QoS 0
            while True:
                b = rem % 128
                rem //= 128
                if rem > 0:
                    b |= 128
                pkt.append(b)
                if rem <= 0:
                    break
            pkt.extend(body)
            self._send_raw(pkt)

    def ping(self):
        with self._lock:
            if self.sock:
                try:
                    self._send_raw(b"\xC0\x00")
                except Exception:
                    pass

    def recv_message(self, timeout: float = 1.0) -> Optional[Tuple[str, str]]:
        pkt = self._recv_raw_packet(timeout=timeout)
        if not pkt:
            return None
        if pkt == b"\xd0\x00":
            self.last_pong = time.monotonic()
            return None
        if (pkt[0] & 0xF0) != 0x30:
            return None
        qos = (pkt[0] >> 1) & 0x03
        idx = 1
        multiplier = 1
        rem_len = 0
        while True:
            b = pkt[idx]
            idx += 1
            rem_len += (b & 127) * multiplier
            multiplier *= 128
            if (b & 128) == 0:
                break
        var_header_start = idx
        if idx + 2 > len(pkt) or qos == 3:
            return None
        top_len = struct.unpack(">H", pkt[idx:idx+2])[0]
        idx += 2
        if not top_len or idx + top_len + (2 if qos else 0) > len(pkt):
            return None
        topic = pkt[idx:idx+top_len].decode("utf-8", errors="ignore")
        idx += top_len
        if qos > 0 and idx + 2 <= len(pkt):
            pkt_id = struct.unpack(">H", pkt[idx:idx+2])[0]
            idx += 2
            try:
                with self._lock:
                    self._send_raw(struct.pack(">BBH", 0x40, 2, pkt_id))
            except Exception:
                pass
        payload_end = var_header_start + rem_len
        try:
            return topic, pkt[idx:payload_end].decode("utf-8")
        except UnicodeDecodeError:
            return None

    def close(self):
        self.running = False
        with self._lock:
            self._buf.clear()
            if self.sock:
                try:
                    self._send_raw(b"\xE0\x00")  # DISCONNECT
                    self.sock.close()
                except Exception:
                    pass
                self.sock = None


class P2PManager:
    """Manages ephemeral P2P rooms, cryptographic pairing keys, and background relay worker."""

    def __init__(self, room_id: Optional[str] = None, auth_key: Optional[str] = None, client_url: Optional[str] = None):
        self.room_id = room_id or secrets.token_hex(6)
        self.auth_key = auth_key or secrets.token_urlsafe(32)
        self.client_url = (client_url or DEFAULT_HOSTED_CLIENT_URL).rstrip("/")
        parsed = urlsplit(self.client_url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.query or parsed.fragment):
            raise ValueError("BRIDGE_CLIENT_URL must be an HTTPS URL without credentials, query, or fragment")
        self.crypto = P2PCrypto(self.auth_key)
        self.relay_client: Optional[MiniMQTTClient] = None
        self.worker_thread: Optional[threading.Thread] = None
        self.running = False
        self.active_broker_idx = int(os.environ.get("BRIDGE_RELAY_INDEX", "0"))
        if not 0 <= self.active_broker_idx < len(DEFAULT_MQTT_BROKERS):
            raise ValueError("BRIDGE_RELAY_INDEX must be 0, 1, or 2")
        self._prompt_lock = threading.Lock()
        self._prompt_results = {}

    def generate_p2p_url(self) -> str:
        """Constructs secure P2P pairing URL pointing to the hosted static web client."""
        fragment = urlencode({"p2p": 1, "room": self.room_id, "key": self.auth_key,
                              "broker": self.active_broker_idx})
        return f"{self.client_url}/#{fragment}"

    def get_pairing_banner(self) -> str:
        url = self.generate_p2p_url()
        try:
            qr = print_qr_code(url)
        except ValueError:
            qr = "Pairing URL exceeds QR capacity. Open the URL below."
        return "\n".join([
            "", "P2P ZERO-EXPOSURE TERMINAL BRIDGE",
            qr, f"Pairing URL: {url}",
            "Anyone with this link can control Bridge until it stops. Keep it private.", ""
        ])

    def start_relay(self, router, target_manager):
        """Starts background P2P relay worker to service phone requests with zero open ports."""
        if self.running:
            return
        self.running = True
        self.worker_thread = threading.Thread(
            target=self._relay_loop,
            args=(router, target_manager),
            daemon=True,
            name="PromptBridge-P2PWorker"
        )
        self.worker_thread.start()

    def _relay_loop(self, router, target_manager):
        topic_mac = f"pb/{self.room_id}/mac"
        topic_phone = f"pb/{self.room_id}/phone"
        host, port, is_ws, path, uname, pword = DEFAULT_MQTT_BROKERS[self.active_broker_idx]
        slots = threading.BoundedSemaphore(16)
        workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="BridgeRelay")
        try:
            while self.running:
                client = MiniMQTTClient(host=host, port=port, is_ws=is_ws, path=path,
                                        username=uname, password=pword,
                                        client_id=f"pb_mac_{secrets.token_hex(8)}")
                try:
                    client.connect()
                    client.subscribe(topic_mac)
                    self.relay_client = client
                    last_ping = time.monotonic()
                    while self.running and client.running:
                        msg = client.recv_message(timeout=1)
                        if msg and msg[0] == topic_mac and slots.acquire(blocking=False):
                            task = workers.submit(self._handle_live_message, client, topic_phone,
                                                  msg[1], router, target_manager)
                            task.add_done_callback(lambda _: slots.release())
                        now = time.monotonic()
                        if now - client.last_pong > 45:
                            raise ConnectionError("Relay heartbeat timed out")
                        if now - last_ping > 20:
                            client.ping()
                            last_ping = now
                except (OSError, ValueError) as exc:
                    logger.debug("Relay connection failed: %s", exc)
                finally:
                    client.close()
                if self.running:
                    time.sleep(2)
        finally:
            workers.shutdown(wait=True, cancel_futures=True)

    def _handle_live_message(self, client, topic, payload, router, target_manager):
        if self.running and client.running:
            self._handle_p2p_message(client, topic, payload, router, target_manager)

    def _handle_p2p_message(self, client: MiniMQTTClient, reply_topic: str, payload_str: str, router, target_manager):
        if len(payload_str) > MAX_PACKET_SIZE:
            return
        try:
            envelope = json.loads(payload_str)
            req = json.loads(self.crypto.decrypt(envelope))
        except (ValueError, TypeError, KeyError, RecursionError):
            return
        if not isinstance(req, dict):
            return
        req_id = req.get("id")
        if type(req_id) not in (str, int) or len(str(req_id)) > 128:
            return
        action = req.get("action")
        try:
            response_payload = None

            if action == "ping":
                response_payload = {
                    "id": req_id,
                    "action": "pong",
                    "status": "ok"
                }

            elif action == "get_targets":
                targets = target_manager.get_targets() if target_manager else []
                targets_dict = [target.to_client_dict() for target in targets]
                default = target_manager.pick_auto(targets) if target_manager else None
                response_payload = {
                    "id": req_id,
                    "action": "targets_response",
                    "targets": targets_dict,
                    "default_target": default.id if default else "auto"
                }

            elif action == "get_tail":
                target_id = req.get("target", "auto")
                lines_count = min(200, max(1, int(req.get("lines", 40))))

                target = target_manager.resolve(target_id) if target_manager else None
                if target and target.id == "focused":
                    alt_target = target_manager.resolve("auto") if target_manager else None
                    if alt_target and alt_target.id != "focused":
                        target = alt_target

                if not target or not session_is_current(target):
                    response_payload = {
                        "id": req_id,
                        "action": "tail_response",
                        "success": False,
                        "error": f"Target '{target_id}' not found"
                    }
                else:
                    adapter = get_adapter(target)
                    raw_history = adapter.get_history(target, lines=max(lines_count, 50))
                    content = format_raw_tail(raw_history, lines=lines_count)
                    if len(content) > 15000:
                        content = content[-15000:]
                    response_payload = {
                        "id": req_id,
                        "action": "tail_response",
                        "success": True,
                        "target_id": target.id,
                        "target_name": target.name,
                        "mode": "raw",
                        "content": content,
                        "is_busy": target.is_busy
                    }

            elif action == "prompt":
                prompt_text = req.get("prompt", "")
                target_id = req.get("target", "auto")
                act = req.get("act", "execute")

                prompt_req = PromptRequest(prompt=prompt_text, target=target_id, action=act)
                response_payload = self._route_prompt_once(req_id, prompt_req, router)


            if response_payload is not None:
                envelope = self.crypto.encrypt(json.dumps(response_payload))
                client.publish(reply_topic, json.dumps(envelope))
        except Exception:
            logger.exception("Error processing P2P message")

    def _route_prompt_once(self, request_id, request, router):
        response = {"id": request_id, "action": "prompt_response", "success": False}
        if not valid_prompt(request):
            return dict(response, error="Invalid prompt request.")
        fingerprint = hashlib.sha256(
            json.dumps([request.prompt, request.target, request.action]).encode()
        ).digest()
        # Keep prompt IDs for the life of the pairing key. Eviction would permit replay.
        with self._prompt_lock:
            previous = self._prompt_results.get(request_id)
            if previous is not None:
                digest, result = previous
                if digest == fingerprint:
                    return result
                return dict(response, error="Request ID already used.")
            if len(self._prompt_results) >= MAX_PROMPT_REQUESTS:
                return dict(response, error="Pairing request limit reached. Restart Bridge to pair again.")
            self._prompt_results[request_id] = (fingerprint, dict(response, error="Delivery is in progress or unknown."))
        try:
            result = router.route(request) if router else None
            if result is not None:
                response = dict(response, success=result.success, result=result.to_dict())
        except Exception:
            logger.exception("Prompt delivery failed")
            response = dict(response, error="Delivery status unknown.")
        with self._prompt_lock:
            self._prompt_results[request_id] = (fingerprint, response)
        return response

    def stop(self):
        self.running = False
        if self.relay_client:
            self.relay_client.close()
