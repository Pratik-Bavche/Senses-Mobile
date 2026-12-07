# SENSES AI — Mobile-to-Laptop Connectivity Prototype

> **Prototype Scope Notice:** This version is strictly a **text-and-acknowledgment connectivity demo**. It only forwards validated text messages from the mobile app to the laptop agent and returns simple acknowledgments. It does **not** execute shell commands, run scripts, capture audio, or perform any desktop/OS control.

---

## Architecture

Both the mobile app and the laptop agent initiate **outbound** connections to the cloud relay backend. The laptop never opens inbound ports, and the two devices do not need to be on the same Wi-Fi network once the backend is deployed to a public HTTPS/WSS host.

```text
+--------------------+   HTTPS + WSS (/ws/mobile)   +---------------------------+   WSS (/ws/agent) (outbound)   +--------------------+
|  Expo Mobile App   | <--------------------------> |   FastAPI Relay Backend   | <----------------------------> |   Laptop Agent     |
|     (mobile/)      |                              |         (server/)         |                                |      (agent/)      |
+--------------------+                              +---------------------------+                                +--------------------+
```

### Project Structure

```text
.
├── server/                 # Python FastAPI relay backend (REST pairing + WebSockets)
│   ├── app/
│   │   ├── config.py       # Env var configuration & production secret enforcement
│   │   ├── main.py         # FastAPI endpoints & WebSocket frame validation
│   │   ├── schemas.py      # Pydantic payload schemas
│   │   ├── security.py     # Pairing codes, HMAC-SHA256 short-lived tokens, refresh hashing
│   │   └── store.py        # In-memory pairing registry, ack timeout tracking & routing
│   ├── .env.example
│   ├── Dockerfile
│   ├── Procfile
│   └── requirements.txt
├── agent/                  # Python outbound laptop agent (display & ack only)
│   ├── agent.py            # Outbound WS client with exponential backoff & terminal display
│   ├── .env.example
│   └── requirements.txt
├── mobile/                 # React Native (Expo) mobile app
│   ├── src/
│   │   ├── api.ts          # Pairing claim, token refresh, WS URL derivation
│   │   └── types.ts        # TypeScript types for WS frames & message state
│   ├── App.tsx             # SENSES AI mobile UI (pairing, status, history, errors)
│   ├── app.json
│   ├── index.js
│   ├── package.json
│   ├── tsconfig.json
│   └── .env.example
└── README.md
```

---

## Environment Variables

Copy each `.env.example` to `.env` in its directory before running, or export the variables in your shell / cloud host.

### 1. Backend (`server/.env`)

| Variable | Default (Dev) | Description |
| --- | --- | --- |
| `SENSES_ENV` | `development` | Set to `production` when deployed; requires `SENSES_TOKEN_SECRET`. |
| `SENSES_HOST` | `0.0.0.0` | Bind host. |
| `SENSES_PORT` | `8000` | Bind port (`PORT` from cloud hosts overrides this). |
| `SENSES_TOKEN_SECRET` | *(ephemeral in dev)* | **Required in production.** Signing key for short-lived access tokens. |
| `SENSES_BOOTSTRAP_KEY` | *(empty)* | Optional shared key restricting which laptop agents can call `/api/pair/start`. |
| `SENSES_ACCESS_TOKEN_TTL_SECONDS` | `900` | Short-lived access token lifetime (seconds). |
| `SENSES_REFRESH_TOKEN_TTL_SECONDS` | `86400` | Rotating refresh token lifetime (seconds). |
| `SENSES_PAIRING_CODE_TTL_SECONDS` | `300` | Single-use pairing code lifetime (seconds). |
| `SENSES_MAX_MESSAGE_BYTES` | `4096` | Max raw WebSocket frame size in bytes. |
| `SENSES_MAX_TEXT_LENGTH` | `1000` | Max message text length in characters. |
| `SENSES_ACK_TIMEOUT_SECONDS` | `15` | Time before backend returns `ACK_TIMEOUT` to mobile. |
| `SENSES_AUTH_TIMEOUT_SECONDS` | `10` | Max wait for initial WebSocket `auth` frame. |
| `SENSES_ALLOWED_ORIGINS` | `*` | Comma-separated CORS origins (restrict in production). |

### 2. Laptop Agent (`agent/.env`)

| Variable | Default | Description |
| --- | --- | --- |
| `SENSES_BACKEND_URL` | `http://localhost:8000` | Backend HTTP/HTTPS base URL (`https://...` maps to `wss://...`). |
| `SENSES_ALLOW_INSECURE_WS` | `true` (example) | Must be `false` in production to enforce `https://` and `wss://`. |
| `SENSES_DEVICE_NAME` | *(hostname)* | Display name shown in the mobile app after pairing. |
| `SENSES_DEVICE_ID` | *(auto-generated)* | Persistent unique laptop ID (saved to `agent/.device_id` if unset). |
| `SENSES_BOOTSTRAP_KEY` | *(empty)* | Must match server `SENSES_BOOTSTRAP_KEY` if configured. |
| `SENSES_RECONNECT_BASE_SECONDS` | `1.0` | Initial exponential backoff delay. |
| `SENSES_RECONNECT_MAX_SECONDS` | `30.0` | Maximum exponential backoff delay. |

### 3. Mobile App (`mobile/.env`)

| Variable | Default | Description |
| --- | --- | --- |
| `EXPO_PUBLIC_BACKEND_URL` | `http://localhost:8000` | Default Backend URL pre-filled in the mobile pairing form. |

---

## Local Development Setup

> **Note on network reachability:** Local `http://localhost:8000` only works on the same machine (for example, testing the Expo web app or local emulator alongside the local server and agent). Cross-network connectivity from a phone outside your local network requires deploying `server/` to a TLS-enabled cloud host and configuring both `agent/` and `mobile/` with that deployed `https://` URL.

### Step 1: Start the FastAPI Backend (`server/`)

```powershell
cd server
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

### Step 2: Start the Laptop Agent (`agent/`)

In a new terminal:

```powershell
cd agent
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
python agent.py
```

The agent prints a **single-use, time-limited pairing code** (valid for 5 minutes by default).

### Step 3: Start the Expo Mobile App (`mobile/`)

In a third terminal:

```powershell
cd mobile
npm install
Copy-Item .env.example .env
npx expo start
```

> If your installed Expo Go app requires a different SDK version, run `npx expo install --fix` inside `mobile/`.

In the mobile app:
1. Enter the Backend URL (defaults to `EXPO_PUBLIC_BACKEND_URL`).
2. Enter the 6-character pairing code shown in the laptop agent terminal and tap **Pair Device**.
3. Once connected and the status shows **Connected • Laptop Online**, type a message and tap **Send** to see the laptop's acknowledgment.

---

## Cloud Deployment Notes

The backend in `server/` is provider-agnostic and includes both a `Dockerfile` and a `Procfile`:

- Set `SENSES_ENV=production` and a strong random `SENSES_TOKEN_SECRET` (`python -c "import secrets; print(secrets.token_urlsafe(32))"`).
- Deploy behind your cloud platform's TLS terminator so clients connect over `https://` and `wss://`.
- Update `agent/.env` (`SENSES_BACKEND_URL=https://<your-host>`, `SENSES_ALLOW_INSECURE_WS=false`) and `mobile/.env` (`EXPO_PUBLIC_BACKEND_URL=https://<your-host>`).
- Note: The prototype stores pairings and tokens in process memory; restarting the backend clears active pairings and requires re-pairing. Replace `RelayStore` with Redis/Postgres before multi-replica production scaling.

---

## Security & Pairing Design

### Current Prototype Controls
1. **Unique Device Identities**: Each laptop (`laptop-<uuid>`) and mobile client (`mobile-<uuid>`) has a distinct device identity bound inside signed tokens.
2. **Single-Use, Time-Limited Pairing Codes**: The laptop requests a 6-character pairing code (`POST /api/pair/start`) valid for 300 seconds. Claiming it (`POST /api/pair/claim`) atomically marks the code as used and binds `mobile_id` to that `laptop_id`.
3. **Short-Lived Signed Access Credentials & Rotating Refresh Tokens**: Access tokens are HMAC-SHA256 JWTs with a 15-minute TTL (`SENSES_ACCESS_TOKEN_TTL_SECONDS`). Clients authenticate on WebSocket connect via an initial `auth` frame (avoiding tokens in URL query logs) and rotate single-use refresh tokens via `POST /api/auth/refresh`.
4. **Transport Security**: Production agent configuration refuses `http://` / `ws://` when `SENSES_ALLOW_INSECURE_WS=false`, enforcing `https://` / `wss://` TLS.
5. **Input & Payload Validation**: The server enforces raw frame byte limits (`SENSES_MAX_MESSAGE_BYTES`), strict Pydantic schemas (`extra="forbid"`), role-scoped message types, and cross-device routing isolation.

### Required Before Adding Real Laptop Actions
Do **not** add shell execution, file access, or desktop control until all four controls are implemented:
1. **Strong Authentication**: Persist device identities, revoke compromised devices, and bind devices to verified user accounts (or mTLS/hardware-backed keys).
2. **Authorization & Capability Scoping**: Replace arbitrary text with a strict allowlist of typed capabilities (least privilege, no arbitrary shell strings).
3. **Explicit User Confirmation**: Require interactive confirmation on the laptop (or biometric/step-up approval for sensitive actions) before executing state-changing actions.
4. **Immutable Audit Logging**: Record every pairing, auth event, requested action, approval decision, and execution outcome with timestamps and device IDs.
