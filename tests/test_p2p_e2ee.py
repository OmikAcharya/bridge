"""
End-to-End integration tests for P2P Zero-Exposure relay and E2EE cryptography.
Verifies cross-language WebCrypto compatibility, encrypted prompt delivery,
tamper resistance, and room cryptographic isolation.
"""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import os
import unittest
import json
import subprocess
import threading
from unittest.mock import MagicMock, patch

from bridge.config import Config
from bridge.p2p import P2PManager, P2PCrypto
from bridge.models import Target, PromptRequest, DeliveryResult
from bridge.router import PromptRouter
from bridge.targets import TargetManager
from bridge.adapters.factory import AdapterFactory
from bridge.discovery import SessionDiscovery


def shipped_relay_client():
    html = (Path(__file__).resolve().parents[1] / "docs" / "index.html").read_text()
    start = html.index("        function hexToBytes")
    end = html.index("        let p2pCrypto", start)
    return html[start:end]


class TestP2PEndToEndE2EE(unittest.TestCase):

    def setUp(self):
        self.config = Config()
        self.config.enable_legacy_paste = False
        self.discovery = MagicMock(spec=SessionDiscovery)
        self.target_manager = TargetManager(discovery=self.discovery, config=self.config)
        self.adapter_factory = MagicMock(spec=AdapterFactory)
        self.mock_adapter = MagicMock()
        self.mock_adapter.name = "MockAppleTerminal"
        self.mock_adapter.send.return_value = DeliveryResult(
            success=True,
            target_id="claude-backend",
            target_name="Claude Code — backend",
            adapter_used="MockAppleTerminal",
            message="Delivered directly to session"
        )
        self.mock_adapter.get_history.return_value = "Line 1\nLine 2\nDone test."
        self.adapter_factory.get_adapter.return_value = self.mock_adapter

        self.router = PromptRouter(target_manager=self.target_manager, adapter_factory=self.adapter_factory)

        self.target = Target(
            id="claude-backend",
            name="Claude Code — backend",
            display_name="Claude Code — backend [ttys001]",
            agent="claude",
            agent_name="Claude Code",
            cwd="/Users/mac/Projects/backend",
            folder="backend",
            tty="/dev/ttys001",
            application="Terminal"
        )
        self.discovery.get_active_targets.return_value = [self.target]

        self.room_id = "testroom_42"
        self.auth_key = "secret_e2ee_token_987654321"
        self.manager = P2PManager(room_id=self.room_id, auth_key=self.auth_key)
        self.client_crypto = P2PCrypto(self.auth_key)

    def test_e2ee_prompt_delivery_roundtrip(self):
        """Client encrypts prompt -> Host decrypts and executes -> Host encrypts result -> Client decrypts."""
        class MockRelayClient:
            def __init__(self):
                self.published_messages = []
            def publish(self, topic, payload):
                self.published_messages.append((topic, json.loads(payload)))

        relay_client = MockRelayClient()

        # 1. Phone prepares prompt request
        prompt_req = {
            "id": 101,
            "action": "prompt",
            "prompt": "run unit tests",
            "target": "claude-backend",
            "act": "execute"
        }
        encrypted_req_envelope = self.client_crypto.encrypt(json.dumps(prompt_req))

        # 2. Host receives and handles encrypted message from phone topic
        self.manager._handle_p2p_message(
            client=relay_client,
            reply_topic=f"pb/{self.room_id}/phone",
            payload_str=json.dumps(encrypted_req_envelope),
            router=self.router,
            target_manager=self.target_manager
        )

        # 3. Verify host published encrypted reply to phone topic
        self.assertEqual(len(relay_client.published_messages), 1)
        topic, encrypted_resp_envelope = relay_client.published_messages[0]
        self.assertEqual(topic, f"pb/{self.room_id}/phone")

        # 4. Phone decrypts response
        decrypted_json = self.client_crypto.decrypt(encrypted_resp_envelope)
        resp_data = json.loads(decrypted_json)

        self.assertEqual(resp_data["id"], 101)
        self.assertEqual(resp_data["action"], "prompt_response")
        self.assertTrue(resp_data["success"])
        self.assertEqual(resp_data["result"]["target_id"], "claude-backend")

        # Verify router and adapter were called with exact decrypted text
        self.mock_adapter.send.assert_called_once_with(
            target=self.target,
            text="run unit tests",
            action="execute"
        )

    def test_e2ee_tail_fetch_roundtrip(self):
        """Client requests encrypted activity log tail -> Host compresses and returns encrypted tail."""
        class MockRelayClient:
            def __init__(self):
                self.published_messages = []
            def publish(self, topic, payload):
                self.published_messages.append((topic, json.loads(payload)))

        relay_client = MockRelayClient()

        tail_req = {
            "id": 102,
            "action": "get_tail",
            "target": "claude-backend",
            "mode": "raw",
            "lines": 30
        }
        enc_req = self.client_crypto.encrypt(json.dumps(tail_req))

        with patch("bridge.p2p.get_adapter") as mock_get_adapter:
            mock_adapter = MagicMock()
            mock_adapter.get_history.return_value = "Line 1\nLine 2\nDone test."
            mock_get_adapter.return_value = mock_adapter

            self.manager._handle_p2p_message(
                client=relay_client,
                reply_topic=f"pb/{self.room_id}/phone",
                payload_str=json.dumps(enc_req),
                router=self.router,
                target_manager=self.target_manager
            )

        self.assertEqual(len(relay_client.published_messages), 1)
        _, enc_resp = relay_client.published_messages[0]
        dec_resp = json.loads(self.client_crypto.decrypt(enc_resp))

        self.assertEqual(dec_resp["id"], 102)
        self.assertEqual(dec_resp["action"], "tail_response")
        self.assertTrue(dec_resp["success"])
        self.assertIn("Line 1", dec_resp["content"])

    def test_e2ee_get_targets_roundtrip_and_sanitization(self):
        """Client requests targets -> Host decrypts, sanitizes cmd & metadata, and responds with compact encrypted targets."""
        class MockRelayClient:
            def __init__(self):
                self.published_messages = []
            def publish(self, topic, payload):
                self.published_messages.append((topic, json.loads(payload)))

        relay_client = MockRelayClient()

        # Create target with very long cmd and excess metadata
        long_cmd_target = Target(
            id="test-long-agent",
            name="Test Long Agent",
            display_name="Test Long Agent [ttys002]",
            agent="claude",
            agent_name="Claude Code",
            cwd="/Users/mac/Projects/big",
            folder="big",
            tty="/dev/ttys002",
            cmd="python3 -m some.module.with.very.long.arguments " + "arg " * 100,
            metadata={
                "compact_cwd": "~/Projects/big",
                "short_cmd": "python3",
                "tty_short": "ttys002",
                "extra_raw_env": "A" * 5000,
                "extra_procs": [1, 2, 3] * 100
            }
        )
        self.discovery.get_active_targets.return_value = [self.target, long_cmd_target]

        req = {"id": 105, "action": "get_targets"}
        enc_req = self.client_crypto.encrypt(json.dumps(req))

        self.manager._handle_p2p_message(
            client=relay_client,
            reply_topic=f"pb/{self.room_id}/phone",
            payload_str=json.dumps(enc_req),
            router=self.router,
            target_manager=self.target_manager
        )

        self.assertEqual(len(relay_client.published_messages), 1)
        _, enc_resp = relay_client.published_messages[0]
        # Response must remain compact (< 16KB encrypted) to prevent broker packet drop
        self.assertLess(len(json.dumps(enc_resp)), 16000)

        dec_resp = json.loads(self.client_crypto.decrypt(enc_resp))
        self.assertEqual(dec_resp["id"], 105)
        self.assertEqual(dec_resp["action"], "targets_response")
        self.assertEqual(len(dec_resp["targets"]), 2)

        # Raw commands and process metadata are omitted from the wire.
        sanitized = next(t for t in dec_resp["targets"] if t["id"] == "test-long-agent")
        self.assertNotIn("cmd", sanitized)
        self.assertNotIn("pid", sanitized)
        self.assertNotIn("extra_raw_env", sanitized.get("metadata", {}))
        self.assertEqual(sanitized["metadata"].get("compact_cwd"), "~/Projects/big")


    def test_mini_mqtt_client_socket_eof_handling(self):
        """MiniMQTTClient cleanly sets running=False when socket receives EOF."""
        from bridge.p2p import MiniMQTTClient
        import socket
        client = MiniMQTTClient()
        client.running = True
        # Mock socket that returns empty bytes on recv (EOF)
        mock_sock = MagicMock(spec=socket.socket)
        mock_sock.recv.return_value = b""
        client.sock = mock_sock
        chunk = client._recv_exact(10)
        self.assertIsNone(chunk)
        self.assertFalse(client.running)

    def test_mini_mqtt_client_coalesced_packets_buffering(self):
        """MiniMQTTClient parses multiple coalesced MQTT packets in buffer without extra data corruption."""
        from bridge.p2p import MiniMQTTClient
        import struct

        client = MiniMQTTClient()

        def make_publish_pkt(topic: str, payload_str: str) -> bytes:
            top_b = topic.encode("utf-8")
            pay_b = payload_str.encode("utf-8")
            body = struct.pack(">H", len(top_b)) + top_b + pay_b
            rem = len(body)
            hdr = bytearray([0x30])
            while True:
                b = rem % 128
                rem //= 128
                if rem > 0:
                    b |= 128
                hdr.append(b)
                if rem <= 0:
                    break
            return bytes(hdr) + body

        p1_json = json.dumps({"id": 1, "action": "get_targets", "key": self.auth_key})
        p2_json = json.dumps({"id": 2, "action": "get_tail", "key": self.auth_key})

        pkt1 = make_publish_pkt(f"pb/{self.room_id}/mac", p1_json)
        pkt2 = make_publish_pkt(f"pb/{self.room_id}/mac", p2_json)

        # Both packets arrive coalesced in buffer
        client._buf.extend(pkt1 + pkt2)

        # First message
        msg1 = client.recv_message(timeout=0.1)
        self.assertIsNotNone(msg1)
        top1, pay1 = msg1
        self.assertEqual(top1, f"pb/{self.room_id}/mac")
        data1 = json.loads(pay1)  # Must not raise JSONDecodeError: Extra data
        self.assertEqual(data1["id"], 1)

        # Second message
        msg2 = client.recv_message(timeout=0.1)
        self.assertIsNotNone(msg2)
        top2, pay2 = msg2
        self.assertEqual(top2, f"pb/{self.room_id}/mac")
        data2 = json.loads(pay2)  # Must not raise JSONDecodeError
        self.assertEqual(data2["id"], 2)

        self.assertEqual(len(client._buf), 0)

    def test_handle_p2p_message_rejects_trailing_data(self):
        """Reject malformed envelopes rather than processing a valid JSON prefix."""
        class MockRelayClient:
            def __init__(self):
                self.published_messages = []
            def publish(self, topic, payload):
                self.published_messages.append((topic, json.loads(payload)))

        relay_client = MockRelayClient()
        req = {"id": 999, "action": "ping"}
        envelope = self.client_crypto.encrypt(json.dumps(req))

        # Payload with trailing extra data (such as extra characters or formatting artifact)
        malformed_payload_str = json.dumps(envelope) + "  \x30\x97extra_data"

        self.manager._handle_p2p_message(
            client=relay_client,
            reply_topic=f"pb/{self.room_id}/phone",
            payload_str=malformed_payload_str,
            router=self.router,
            target_manager=self.target_manager
        )

        self.assertEqual(relay_client.published_messages, [])

    def test_only_authenticated_prompts_are_delivered_once(self):
        relay = MagicMock()
        request = {"id": "one-delivery", "action": "prompt", "prompt": "sample", "target": self.target.id, "act": "paste"}
        handle = self.manager._handle_p2p_message
        args = (self.router, self.target_manager)
        topic = f"pb/{self.room_id}/phone"
        handle(relay, topic, json.dumps(dict(request, key=self.manager.auth_key)), *args)
        self.mock_adapter.send.assert_not_called()
        relay.publish.assert_not_called()

        ciphertext = json.dumps(self.client_crypto.encrypt(json.dumps(request)))
        handle(relay, topic, ciphertext, *args)
        handle(relay, topic, ciphertext, *args)
        handle(relay, topic, json.dumps(self.client_crypto.encrypt(json.dumps(request))), *args)
        conflict = dict(request, prompt="different")
        handle(relay, topic, json.dumps(self.client_crypto.encrypt(json.dumps(conflict))), *args)
        self.mock_adapter.send.assert_called_once()
        responses = [json.loads(self.client_crypto.decrypt(json.loads(call.args[1])))
                     for call in relay.publish.call_args_list]
        self.assertEqual(len(responses), 4)
        self.assertEqual(responses[0], responses[1])
        self.assertEqual(responses[0], responses[2])
        self.assertFalse(responses[3]["success"])

    def test_in_flight_prompt_is_reserved_before_routing(self):
        relay = MagicMock()
        entered = threading.Event()
        release = threading.Event()

        def route(_request):
            entered.set()
            if not release.wait(timeout=3):
                raise RuntimeError("Test did not release the first request")
            return self.mock_adapter.send.return_value

        message = {"id": "concurrent", "action": "prompt", "prompt": "sample"}
        payload = json.dumps(self.client_crypto.encrypt(json.dumps(message)))
        args = (relay, f"pb/{self.room_id}/phone", payload, self.router, self.target_manager)
        with patch.object(self.router, "route", side_effect=route) as dispatch:
            with ThreadPoolExecutor(max_workers=1) as worker:
                first = worker.submit(self.manager._handle_p2p_message, *args)
                try:
                    self.assertTrue(entered.wait(timeout=3))
                    self.manager._handle_p2p_message(*args)
                    response = json.loads(self.client_crypto.decrypt(json.loads(relay.publish.call_args.args[1])))
                    self.assertFalse(response["success"])
                    self.assertIn("in progress", response["error"])
                finally:
                    release.set()
                first.result(timeout=3)
            dispatch.assert_called_once()

    def test_shipped_mqtt_buffers_partial_and_coalesced_packets(self):
        node_script = shipped_relay_client() + """
        const client = Object.create(NanoMQTTWS.prototype);
        const messages = [];
        client.incoming = new Uint8Array();
        client.dec = new TextDecoder();
        client.isConnack = true;
        client.onMessage = (topic, content) => messages.push([topic, content]);
        const packet = [0x30, 4, 0, 1, 97, 98];
        client._receive(new Uint8Array(packet.slice(0, 3)));
        if (messages.length) process.exit(1);
        client._receive(new Uint8Array([...packet.slice(3), ...packet]));
        if (JSON.stringify(messages) !== '[["a","b"],["a","b"]]') process.exit(2);
        """
        node_proc = subprocess.run(["node", "-e", node_script], capture_output=True, text=True, timeout=5)
        self.assertEqual(node_proc.returncode, 0, node_proc.stderr)

    def test_e2ee_tamper_mitm_rejection(self):
        """If intermediate relay modifies any byte of ciphertext or nonce, MAC failure triggers zero response."""
        class MockRelayClient:
            def __init__(self):
                self.published_messages = []
            def publish(self, topic, payload):
                self.published_messages.append((topic, json.loads(payload)))

        relay_client = MockRelayClient()

        req = {"id": 103, "action": "ping"}
        valid_envelope = self.client_crypto.encrypt(json.dumps(req))

        # MITM attacker flips single character in ciphertext
        tampered_envelope = dict(valid_envelope)
        c = tampered_envelope["ct"]
        tampered_envelope["ct"] = ("ff" if c[:2] != "ff" else "00") + c[2:]

        self.manager._handle_p2p_message(
            client=relay_client,
            reply_topic=f"pb/{self.room_id}/phone",
            payload_str=json.dumps(tampered_envelope),
            router=self.router,
            target_manager=self.target_manager
        )

        # Host must discard tampered message and never publish
        self.assertEqual(len(relay_client.published_messages), 0)

    def test_e2ee_room_isolation_different_keys(self):
        """Client with wrong key cannot decrypt messages from room."""
        req = {"id": 104, "action": "ping"}
        envelope = self.client_crypto.encrypt(json.dumps(req))

        different_key_crypto = P2PCrypto("different_unauthorized_key_999")
        with self.assertRaises(ValueError):
            different_key_crypto.decrypt(envelope)

    def test_cross_language_webcrypto_node_interoperability(self):
        """Verifies Python E2EE encryption can be decrypted by Node WebCrypto and vice versa."""
        node_script = shipped_relay_client() + '''
        (async () => {
            const peer = new E2EECryptoClient("shared_test_key_xyz");
            const input = JSON.parse(process.argv[1]);
            const plaintext = await peer.decrypt(input);
            for (const invalid of [{ id: 1, action: "pong" }, { ...input, tag: "00".repeat(32) }]) {
                const accepted = await peer.decrypt(invalid).then(() => true, () => false);
                if (accepted) throw new Error("Unauthenticated response accepted");
            }
            const reply = await peer.encrypt("Reply from Node WebCrypto: " + plaintext);
            console.log(JSON.stringify(reply));
        })().catch(err => { console.error(err); process.exit(1); });
        '''

        py_crypto = P2PCrypto("shared_test_key_xyz")
        py_envelope = py_crypto.encrypt("Hello from Python E2EE!")

        node_proc = subprocess.run(
            ["node", "-e", node_script, json.dumps(py_envelope)],
            capture_output=True,
            text=True,
            timeout=5.0
        )
        self.assertEqual(node_proc.returncode, 0, f"Node process failed: {node_proc.stderr}")

        node_envelope = json.loads(node_proc.stdout.strip())
        decrypted_in_py = py_crypto.decrypt(node_envelope)
        self.assertEqual(decrypted_in_py, "Reply from Node WebCrypto: Hello from Python E2EE!")

    @unittest.skipIf(os.environ.get("BRIDGE_TEST_OFFLINE") == "1", "Live broker disabled for offline verification")
    def test_e2ee_live_network_roundtrip(self):
        """Live end-to-end network test: Node WebCrypto/WebSocket client <-> Broker <-> Python daemon."""
        import secrets
        import time

        test_room = "e2e_live_" + secrets.token_hex(4)
        test_key = secrets.token_urlsafe(16)
        manager = P2PManager(room_id=test_room, auth_key=test_key)

        try:
            manager.start_relay(router=self.router, target_manager=self.target_manager)
            time.sleep(1.5)
            if not manager.relay_client or not manager.relay_client.running:
                self.skipTest("Live broker unreachable in test environment")

            node_test_script = shipped_relay_client() + """
            const args = process.argv.slice(1);
            const room = args[0];
            const key = args[1];
            const peer = new E2EECryptoClient(key);

            const pendingRequests = new Map();
            let reqSeq = 1;

            async function p2pRequest(client, action, params = {}, timeoutMs = 8000) {
                const id = reqSeq++;
                const msg = { ...params, id, action };
                const encrypted = await peer.encrypt(JSON.stringify(msg));

                return new Promise((resolve, reject) => {
                    const timer = setTimeout(() => {
                        if (pendingRequests.has(id)) {
                            pendingRequests.delete(id);
                            reject(new Error(`Timeout for action ${action} (id=${id})`));
                        }
                    }, timeoutMs);

                    pendingRequests.set(id, {
                        resolve: (data) => {
                            clearTimeout(timer);
                            resolve(data);
                        }
                    });

                    client.publish(`pb/${room}/mac`, JSON.stringify(encrypted));
                });
            }

            const client = new NanoMQTTWS(
                { url: "wss://public.cloud.shiftr.io:443/mqtt", username: "public", password: "public" },
                "test_node_" + Math.random().toString(16).slice(2, 8),
                async (topic, payload) => {
                    try {
                        if (topic !== `pb/${room}/phone`) return;
                        const data = JSON.parse(await peer.decrypt(JSON.parse(payload)));
                        if (data && data.id && pendingRequests.has(data.id)) {
                            const { resolve } = pendingRequests.get(data.id);
                            pendingRequests.delete(data.id);
                            resolve(data);
                        }
                    } catch(e) {}
                },
                async () => {
                    client.subscribe(`pb/${room}/phone`);
                    try {
                        // 1. Ping
                        const pingRes = await p2pRequest(client, "ping");
                        if (pingRes.action !== "pong") throw new Error("Ping failed");

                        // 2. Targets
                        const targetsRes = await p2pRequest(client, "get_targets");
                        if (!Array.isArray(targetsRes.targets)) throw new Error("Targets failed");

                        // 3. Prompt
                        const promptRes = await p2pRequest(client, "prompt", {
                            target: "claude-backend",
                            prompt: "e2e network test prompt",
                            act: "execute"
                        });
                        if (!promptRes.success) throw new Error("Prompt failed");

                        console.log("SUCCESS");
                        process.exit(0);
                    } catch(err) {
                        console.error("NODE ERROR:", err);
                        process.exit(1);
                    }
                }
            );

            setTimeout(() => {
                console.error("NODE TIMEOUT");
                process.exit(1);
            }, 10000);
            """

            node_proc = subprocess.run(
                ["node", "-e", node_test_script, test_room, test_key],
                capture_output=True,
                text=True,
                timeout=12.0
            )
            self.assertEqual(node_proc.returncode, 0, f"Live E2E peer test failed: {node_proc.stderr}")
            self.assertIn("SUCCESS", node_proc.stdout)
        finally:
            manager.stop()



if __name__ == "__main__":
    unittest.main()
