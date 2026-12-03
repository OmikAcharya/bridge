# bridge

> **Zero-friction mobile prompt router & terminal monitor for macOS.**  
> Speak into your phone. Prompts inject directly into your active terminal sessions with a standard-library daemon and no LAN listener in the default relay mode.

---

## Architecture

```text
┌───────────────────────────────────────────────────────────┐
│                    Mobile Device / Client                 │
│      Voice Dictation · Dynamic Island · Bento Controller  │
│      WebCrypto: CTR-HMAC-SHA256 (Key in URL hash #)       │
└─────────────────────────────┬─────────────────────────────┘
                              │
                              │ Outbound WSS (TLS)
                              │ Encrypted Envelope {nonce, ct, tag}
                              ▼
┌───────────────────────────────────────────────────────────┐
│              Public Ephemeral Relay (WSS)                 │
│         Shiftr / HiveMQ / EMQX                │
│         (Blind packet forwarder · Zero plaintext)         │
└─────────────────────────────┬─────────────────────────────┘
                              │
                              │ Outbound WSS (TLS)
                              ▼
┌───────────────────────────────────────────────────────────┐
│                 macOS Host Daemon (Python stdlib)         │
│  ├── P2P Relay: Authenticated envelope decrypt & verify   │
│  ├── Process Engine: Discovers interactive CLI agents     │
│  │   (Antigravity, Claude Code, OpenCode, Codex, Shells)  │
│  ├── Disambiguator: Resolves CWD, instance & TTY targets  │
│  └── Driver: Background AppleScript / OSA PTY injection   │
└──────────────┬───────────────────────────────┬────────────┘
               │                               │
   AppleScript │                   AppleScript │
               ▼                               ▼
     ┌───────────────────┐           ┌───────────────────┐
     │   Antigravity     │           │    Claude Code    │
     │ /dev/ttys006 · AGY│           │ /dev/ttys004 · CLI│
     └───────────────────┘           └───────────────────┘
```

---

## Why `bridge`

Modern developers use world-class voice dictation on their phones, but their terminal agents (Claude Code, Antigravity, Aider, Codex) live inside desktop terminal sessions. Moving text between them via screen sharing (VNC), SSH, or `tmux` introduces latency, non-native keybindings, or security exposure.

`bridge` replaces those workarounds with surgical PTY injection:

| Capability | Engineering Reality |
| :--- | :--- |
| **Targeted Delivery** | Routes through macOS automation. Terminal.app actions that need GUI keystrokes may bring the target tab forward. Clipboard-backed paste temporarily uses the macOS pasteboard. |
| **Loopback-Only Default (E2EE)** | Daemon binds strictly to `127.0.0.1`. Remote mobile connections route through an outbound end-to-end encrypted relay. Pairing keys are generated from 32 random bytes and carried in the client-side URL fragment. |
| **Zero Dependencies** | Host runs on 100% Python standard library (`socket`, `struct`, `hmac`, `hashlib`, `secrets`, `threading`). Client runs on vanilla WebCrypto and WebSockets. |
| **Multi-Session Disambiguation** | Discovers active agents and workspace paths. Sibling sessions in the same directory are automatically tagged and indexed (`bridge · #1`, `bridge · #2`) with idle agents prioritized over running tasks. |
| **Terminal Output** | The mobile client polls for recent terminal output and strips ANSI control sequences. |

---

## Quickstart

### 1. Launch the Daemon
```bash
git clone https://github.com/OmikAcharya/bridge.git
cd bridge
python3 main.py
```

### 2. Pair Mobile Client
Scan the ANSI QR code rendered in your terminal with your phone camera. The URL fragment contains the ephemeral pairing key. Keep the link private because it grants terminal control and access to recent output until Bridge stops. Run Bridge in a dedicated terminal tab, which discovery excludes to keep the pairing link out of remote tails.
```text
https://omikacharya.github.io/bridge/#p2p=1&room=...&key=...
```

### 3. Dictate & Route

Tap an agent tile or leave selection on **Auto-detect**. Speak your prompt and tap **Send**. Grant macOS Automation permission when requested. Actions that use GUI keystrokes also require Accessibility permission. If a selected session closes or its foreground process changes, select a session again.

---

## CLI & Runtime Options

```bash
# Default: Zero-exposure P2P relay (no inbound open ports)
python3 main.py

# Direct LAN mode (requires a trusted TLS certificate and bearer token)
python3 main.py --expose-lan

# Custom local listening port
python3 main.py 8765
```

### Configuration (`~/.bridge_config.json`)
Optional persistent target aliases and server defaults:
```json
{
  "port": 8765,
  "enable_legacy_paste": true,
  "targets": {
    "backend": {
      "name": "Claude — Backend API",
      "folder": "backend",
      "agent": "claude"
    }
  }
}
```

---

### Direct LAN mode

Set `BRIDGE_TLS_CERT` and `BRIDGE_TLS_KEY` to PEM file paths. The certificate must be trusted by your phone and cover the hostname or IP address used to connect. Set `BRIDGE_AUTH_TOKEN` to a random token generated with `python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`. Run `python3 main.py --expose-lan` and open the printed HTTPS pairing link. Set `BRIDGE_LAN_HOST` if you need to advertise a different hostname or address covered by the certificate.

Loopback authentication is optional. If you set a token for loopback, open `http://localhost:8765/#token=<url-encoded-token>` with your configured port.

## Security Model

- **Authenticated encryption**. The daemon and browser require authenticated envelopes. The daemon remembers terminal request IDs for the life of the pairing, up to 8,192 actions. Restart Bridge to rotate the key and pair again.
- **Trusted client**. A pairing fragment stays out of HTTP requests and is readable by the hosted page. Set `BRIDGE_CLIENT_URL` to an HTTPS client deployment you trust.
- **Broker selection**. Both peers reconnect to the broker selected for the pairing. Set `BRIDGE_RELAY_INDEX` to `0` (Shiftr), `1` (HiveMQ), or `2` (EMQX) before starting Bridge to change brokers.
- **macOS delivery**. The **Focused App** tile is enabled by default. Select it to send to the currently active Mac application. Set `enable_legacy_paste` to `false` in your config to disable it. Clipboard-backed actions restore prior contents if Bridge still owns the pasteboard. Paste-only mode accepts single-line text.

[Relay architecture and security model](docs/P2P_ARCHITECTURE.md)

## Test Suite

Run `python3 -m unittest discover -s tests -v`. JavaScript interoperability uses Node.js 22 or later and exercises the crypto and MQTT code shipped with the browser client. Set `BRIDGE_TEST_OFFLINE=1` to skip the public broker test.
