# Architecture Specification: Peer-to-Peer (P2P) Zero-Exposure Remote Bridge

## Problem Statement

When connecting mobile devices to local development machines over untrusted networks (public Wi-Fi, coffee shops, airports, cellular 5G):
1. **Network Exposure Risk**: Binding an unencrypted HTTP or SSH server to local network interfaces (`0.0.0.0`) exposes listening ports to local port scanning, packet sniffing, and untrusted network traffic.
2. **Access Point (AP) Isolation & NAT**: Public Wi-Fi networks frequently enable AP isolation (preventing devices on the same subnet from routing packets to each other), and cellular carrier networks enforce Carrier-Grade NAT (CGNAT), blocking direct inbound TCP connections.

---

## Architecture: Zero-Exposure End-to-End Encrypted Relay

`bridge` implements an outbound zero-knowledge relay architecture combining standard library socket transport with native browser WebCrypto:

```text
┌────────────────────────────────────────────────────────────────────────┐
│                              Mobile Client                             │
│       (Browser Native WebCrypto + WebSocket MQTT Client NanoMQTTWS)    │
└───────────────────────────────────┬────────────────────────────────────┘
                                    │
                                    │ Encrypted Payload {nonce, ct, tag}
                                    ▼
┌────────────────────────────────────────────────────────────────────────┐
│                        Public Relay Broker (WSS)                       │
│                  (Shiftr / HiveMQ / EMQX)                  │
└───────────────────────────────────┬────────────────────────────────────┘
                                    │
                                    │ Outbound TLS WebSocket
                                    ▼
┌────────────────────────────────────────────────────────────────────────┐
│                       macOS Host Daemon (main.py)                      │
│                  (Pure Python Stdlib MiniMQTTClient)                   │
└───────────────────────────────────┬────────────────────────────────────┘
                                    │
                                    │ Background PTY Injection
                                    ▼
                        Target Terminal Session
```

---

## Cryptographic Protocol Specification

### 1. Key Derivation & Ephemeral Rooms
- On startup, the host generates:
  - `room_id`: 12-character random hex string (`secrets.token_hex(6)`).
  - `auth_key`: URL-safe secret generated from 32 random bytes (`secrets.token_urlsafe(32)`).
- The key is communicated to the mobile client exclusively through the URL hash fragment:
  `https://omikacharya.github.io/bridge/#p2p=1&room=<room_id>&key=<auth_key>`
- Browsers exclude URL fragments from HTTP requests. The hosted client can read the fragment and must be trusted with the key.

### 2. Subkey Derivation
From the master key $K_{\text{master}}$, separate keys are derived for encryption and authentication:
- $K_{\text{digest}} = \text{SHA-256}(K_{\text{master}})$
- $K_{\text{enc}} = \text{HMAC-SHA256}(K_{\text{digest}}, \text{"enc"})$
- $K_{\text{mac}} = \text{HMAC-SHA256}(K_{\text{digest}}, \text{"mac"})$

### 3. Encryption (CTR Stream Cipher)
- For message plaintext $P$:
  - A 16-byte cryptographically secure random nonce $N$ is generated.
  - Keystream blocks are computed: $B_i = \text{HMAC-SHA256}(K_{\text{enc}}, N \mathbin{\Vert} \text{counter}_{32}(i))$ for $i \in [0, \lceil |P| / 32 \rceil - 1]$.
  - Ciphertext $C = P \oplus \text{truncate}(B_0 \mathbin{\Vert} B_1 \mathbin{\Vert} \dots, |P|)$.

### 4. Authentication (Encrypt-then-MAC)
- The authentication tag is computed over the concatenated nonce and ciphertext:
  $T = \text{HMAC-SHA256}(K_{\text{mac}}, N \mathbin{\Vert} C)$
- The resulting transport envelope is formatted as JSON:
  `{"nonce": "<hex>", "ct": "<hex>", "tag": "<hex>"}`

### 5. Decryption & Tamper Verification
- Upon receipt of an envelope $\{N, C, T\}$:
  1. Compute expected tag $T' = \text{HMAC-SHA256}(K_{\text{mac}}, N \mathbin{\Vert} C)$.
  2. Verify the tag using `secrets.compare_digest` on the host and WebCrypto HMAC verification in the browser.
  3. If verification fails, the payload is immediately dropped with zero execution or feedback.
  4. If verification passes, keystream is regenerated and ciphertext is XOR-decrypted to recover $P$.

---

## Transport Layer Mechanics

### Host Implementation (`bridge/p2p.py`)
- Uses Python standard library `socket`, `ssl`, `struct`, and `threading`.
- Implements `MiniMQTTClient` and connects over TLS WebSockets to the selected broker. The pairing URL selects the same broker for the browser. Both peers reconnect to that broker.
- Subscribes to `pb/<room_id>/mac` and publishes responses to `pb/<room_id>/phone`.

### Client Implementation (`bridge/server.py`, `docs/index.html`)
- Uses native browser `WebSocket` over TLS and marks the daemon online after an authenticated round trip.
- Implements `NanoMQTTWS`, a lightweight binary MQTT client with credential support.
- Subscribes to `pb/<room_id>/phone` and publishes requests to `pb/<room_id>/mac`.

---

## Security Properties

| Property | Implementation |
| --- | --- |
| Loopback default | The daemon binds to loopback by default. The phone and host make outbound relay connections. Direct LAN mode requires a TLS certificate and bearer token. |
| Confidentiality and integrity | Separate encryption and MAC keys, fresh 128-bit nonces, and HMAC verification before dispatch. Both peers discard unauthenticated envelopes. |
| Terminal-action replay protection | The daemon atomically reserves each terminal request ID for the life of the pairing and returns the recorded result for a duplicate. While delivery is in progress, a duplicate receives an unconfirmed status. |
| Response correlation | The browser generates a random request ID and requires the verified reply to match both the request ID and expected response action. |
| Relay visibility | The relay can see room identifiers, message timing, and sizes. It can drop, delay, or repeat traffic. |
| Pairing credential | Anyone with the key can control sessions and read recent output. The daemon excludes its own terminal tab from discovery because it displays the pairing credential. Restart the daemon to rotate the key. |
