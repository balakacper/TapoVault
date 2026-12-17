# TapoVault

Self-hosted, multi-user NVR for TP-Link Tapo cameras (tested on the Tapo C500).
Watch live feeds, control pan/tilt, and record to your own disk — with
per-user accounts, per-camera permissions, and everything kept on your LAN.
No cloud, no Tapo Care subscription, no footage leaving your network.

![CI](https://github.com/balakacper/TapoVault/actions/workflows/ci.yml/badge.svg)
![License MIT](https://img.shields.io/badge/license-MIT-blue)

## Features

- **Multi-camera, multi-user** — PostgreSQL-backed accounts (admin/user roles),
  each user adds and owns their own cameras and shares them with
  `view` / `record` / `manage` permissions. Nobody sees cameras they have
  no access to.
- **Live view** — in-browser MJPEG preview per camera, served by the app
  itself (no extra ports exposed to the browser), plus a dashboard with
  live tiles for all your cameras.
- **PTZ control** — pan/tilt pad on the live view (ONVIF, hold-to-move,
  server-side watchdog stop), needs `manage` permission.
- **Manual recording** — segmented MP4 (fragmented) or MKV files,
  stream-copy video (no re-encode), audio transcoded to AAC for MP4,
  per-camera segment length/retention, auto-reconnect on drops.
- **Playback** — 24 h timeline scrubber, thumbnail grid grouped by day,
  in-browser player, downloads, snapshots gallery.
- **Secure by design** — Argon2id password hashing, DB-backed sessions,
  camera credentials encrypted at rest (AES/Fernet), login throttling,
  full audit log (record start/stop, shares, credential changes…).
- **Camera-friendly** — handles Tapo’s one-viewer-per-stream limit via a
  go2rtc relay, and includes a workaround for Tapo’s per-IP login lockouts.

## Quick start

### Requirements

- Docker + Docker Compose
- A Tapo camera on the same LAN, with a **Camera Account** created in the
  Tapo app (camera settings → Advanced Settings → Camera Account).
  Note: this is a *per-camera* login for local RTSP/ONVIF — different from
  your TP-Link cloud account password.
- PostgreSQL 19 reachable from the host (a standalone container is fine)

### 1. Create the database and role

```sql
CREATE ROLE taporecorder_app LOGIN PASSWORD 'change-me-to-a-strong-password';
CREATE DATABASE taporecorder OWNER taporecorder_app;
```

### 2. Configure and run

```bash
git clone https://github.com/balakacper/TapoVault.git
cd TapoVault
cp config/db.env.example config/db.env
chmod 600 config/db.env
# edit config/db.env (and the recordings bind mount in docker-compose.yml
# to point at a folder you own, e.g. ./recordings with uid 1000 ownership)
docker compose up -d --build
```

Open `http://<your-server>:8099` and create the first account — it becomes
the admin automatically. Then use **+ Add camera**, run **Test connection**,
save, and you’re live.

> The app container runs as uid `1000`; make sure your recordings folder is
> writable by that user (e.g. `chown 1000:1000 /path/to/recordings`).

## Cameras & permissions

| Permission | Can do |
|---|---|
| `view` | Live preview, playback + downloads, snapshots |
| `record` | …plus start/stop recording and its settings (format, segment length, retention, audio) |
| `manage` | …plus edit camera connection, delete recordings, PTZ |
| `owner` | …plus share the camera, transfer ownership, delete the camera |

Admins have owner-equivalent access to all cameras and manage user
accounts (**Users** tab). Owners share cameras from the **Sharing** tab.
Sharing — not adding the same physical camera twice — is the supported
way for two people to use one camera.

## Recording

- Press **⏺ Record** on the Live page; **⏹ Stop** finalizes the current file.
- Files land in `<recordings>/<owner>/<camera>/<YYYY-MM-DD>/`, one per
  segment (default 10 minutes, configurable per camera).
- Optional **retention** (days and/or max GB, per camera) deletes oldest
  files first — scoped strictly to that camera’s folder.
- `MAX_CONCURRENT_RECORDINGS` (compose env, default `4`) caps how many
  cameras may record at once.
- Recording is manual by design and does **not** auto-start after a
  restart or rebuild — scheduled/motion modes are on the roadmap
  (see `ROADMAP.md`).

## Configuration

| Setting | Where | Notes |
|---|---|---|
| DB credentials | `config/db.env` (from `db.env.example`) | `PGHOST/PGPORT/PGDATABASE/PGUSER/PGPASSWORD` |
| Recordings location | bind mount in `docker-compose.yml` | edit the host path to your disk |
| Concurrent recordings | `MAX_CONCURRENT_RECORDINGS` env | default `4` |
| Timezone | `TZ` env in compose | default `Europe/Warsaw` |
| Camera passwords | encrypted in DB | master key in `config/camera.key` (auto-generated, 0600) — **back it up**; losing it means re-entering camera credentials |

Ports: the app listens on **8099** (host networking, LAN-facing).
go2rtc is bound to **loopback only** (1984/8554/8555) — its API/RTSP have
no auth of their own, and the browser never talks to go2rtc directly.

## Security notes

- Hashes: Argon2id for user passwords (legacy PBKDF2 upgraded on login);
  sessions are random tokens hashed in the DB (7-day HttpOnly cookie).
- Login throttling: 5 failed attempts lock a username+IP for 5 minutes.
- Camera passwords are Fernet-encrypted in the database and never returned
  by the API or written to logs.
- **Never commit:** `config/settings.json` (legacy), `config/db.env`,
  `config/camera.key`, `config/camera-ips.txt`, `go2rtc/go2rtc.yaml`
  (contains camera passwords in stream URLs), or `screenshots/` — all
  covered by `.gitignore` / `.dockerignore`; verify with `git status`.
- Designed for a trusted home LAN over HTTP. For remote access put it
  behind an HTTPS reverse proxy (the session cookie gains `Secure`
  automatically when the request scheme is https).

## Troubleshooting

- **`401 Unauthorized` on Test** — the username/password pair isn’t the
  camera’s. Use the per-camera **Camera Account** (not your TP-Link cloud
  login). The GUI warns when you save credentials different from the last
  login that passed a test.
- **Camera suddenly rejects even correct logins from the server, but works
  from your phone/PC** — Tapo bans a source IP after repeated failures.
  Stop trying, wait for the lockout to expire or reboot the camera in the
  app, and route server→camera traffic via a spare LAN IP
  (`ip addr add <spare-ip>/24 dev <lan-iface>` +
  `ip route replace <camera-ip>/32 dev <lan-iface> src <spare-ip>`,
  persisted by a systemd unit like `tapo-cam-route.service`).
- **Manually testing with ffprobe in a terminal:** quote the URL —
  `ffprobe -rtsp_transport tcp 'rtsp://USER:PASS@<camera-ip>:554/stream1'`.
  Unquoted, a trailing `!`/`$` in the password is mangled by the shell,
  and `%21`-encoding is not accepted by every camera stack.
- **Live preview black** — reload the preview; if go2rtc was just
  restarted it needs a few seconds to reconnect to the camera.
- **Docker logs:** `docker compose logs -f taporecorder tapo-go2rtc`

## Development

```text
app/main.py              FastAPI backend (ffmpeg/go2rtc/PostgreSQL)
app/gui.html             page markup + styles
app/frontend/main.ts     TypeScript frontend (compiled to static/gui.js)
docs/planning/           historical design plans
ROADMAP.md               planned features
```

```bash
cd app/frontend && npm ci && npx tsc --noEmit   # type-check
docker compose up -d --build                    # full rebuild
```

CI (GitHub Actions) type-checks the frontend, compiles + smoke-imports
the backend, and builds the Docker image on every push/PR.

## License

MIT — see [`LICENSE`](LICENSE). Third-party components (notably go2rtc,
also MIT) are listed in [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).

### Camera profiles

Adding a camera starts from a **profile** instead of a blank form:

- **Built-in profiles** for common Tapo models (C500, C200/C210, C100/C110,
  C120/C320, C410/C420, generic Tapo/RTSP) pre-fill port, stream path,
  relay, format and retention defaults, with short setup notes per model.
  You only supply the camera IP and its Camera Account credentials.
- **Custom profiles** (per user, in PostgreSQL) save your current form
  settings — optionally including the camera password (encrypted) — so
  the next same-model camera is a two-field job. Delete them from the
  same picker. Built-ins are listed by `GET /api/camera-profiles` and
  custom ones managed by `POST/DELETE /api/camera-profiles`.
