# TapoVault (Tapo C500)

Docker app with a web GUI: connect to your Tapo camera with its **Camera
Account**, watch the live picture, press **Record**, and the video is saved
as segmented MP4/MKV files into a folder you choose on this server.
Manual recording only (nothing auto-starts after a reboot).

Plan & rationale: see [`docs/planning/PLAN.md`](docs/planning/PLAN.md).

## Run

```bash
cd /path/to/tapovault
docker compose up -d --build
```

- GUI: <http://<server-ip>:8099> — frontend is **TypeScript**
  (`app/frontend/main.ts`, compiled by the multi-stage Dockerfile to
  `/app/static/gui.js` and served at `/gui.js`); backend is Python/FastAPI.
  Note: rebuilding (`docker compose up -d --build`) restarts the app
  container and stops any active recording — press Record again afterwards.
- Recordings on the host: **`/path/to/recordings`** (bind-mounted to
  `/recordings` in the container). Change the target in
  `docker-compose.yml` if you ever want a different host folder — the GUI
  picker can only choose subfolders under that mount.
- Containers: `taporecorder` (GUI + ffmpeg recorder), `tapo-go2rtc`
  (stream relay/preview, ports 1984/8554). Both use host networking so they
  can reach the camera on your LAN. **LAN only** —
  do not expose these ports to the internet.

## One-time setup on the camera (phone, Tapo app)

1. Open the Tapo app → your C500 → ⚙️ → **Advanced Settings → Camera Account**.
   Create a username + password (6–32 chars). This is a *per-camera* login
   for local RTSP — **not** your TP-Link cloud account password.
2. Note the camera's IP (device info in the app). On your router, set a
   **DHCP reservation** for the camera so its IP never changes.
3. Optional but recommended: if RTSP recording refuses to start, remember
   TP-Link allows only **two of three** at once: Tapo Care cloud, SD-card
   recording, and NVR/RTSP recording. Disable one of the first two for this
   camera if needed.

## Use the GUI

1. **Cameras tab — Camera connection:** name, camera IP, Camera Account
   username/password, stream (`stream1` = HD 1080p, `stream2` = SD).
2. Click **Test connection** (runs `ffprobe`; shows codec/resolution or the
   exact error, e.g. authentication failed).
3. **Save settings.** The password is stored only in
   `config/settings.json` (chmod 600) and the generated `go2rtc/go2rtc.yaml`;
   it is never shown again in the GUI or logs. Leave the password field
   blank to keep the saved one. Saving also applies the new stream to the
   running go2rtc instantly via its API (go2rtc does not reload its config
   file by itself; the file on disk keeps the setting across restarts).
4. Live preview appears as an MJPEG stream served by this app itself on
   port 8099 (`/api/cameras/<id>/preview.mjpg`, via ffmpeg from the go2rtc relay — browsers
   can't play RTSP directly, and this way the browser never needs to reach
   go2rtc's ports 1984/8555). The "fullscreen" link next to it opens the
   same MJPEG preview full-window (`/preview-full`); the go2rtc WebRTC UI
   itself remains available manually at `:1984` (its ICE/UDP path can be
   finicky from some browsers/networks). The relay also
   solves Tapo's "one viewer per stream" limit: preview + recording share
   the single go2rtc→camera connection.
5. **Recording tab — format:** MP4 or MKV,
   segment length, audio on/off, optional retention (days / max GB,
   0 = off — oldest files are deleted first). Files land in a per-owner/per-camera folder automatically.
6. **Record** button starts ffmpeg; **Stop** finalizes the current file.
   If Wi-Fi/camera drops, ffmpeg reconnects every ~5 s automatically and
   the error is shown in the GUI.
7. **Playback tab:** **Play** recordings in the stage player,
   **download**, or **delete**. Files on disk:
   `<subfolder>/<camera>/YYYY-MM-DD/YYYY-MM-DD_HH-MM-SS.mp4|mkv`.

## Accounts (PostgreSQL 19)

User accounts live in the existing `postgres:19` container
(`<your-postgres-container>`, port 5432) in a dedicated database **`taporecorder`**
(role `taporecorder_app`; credentials in `config/db.env`, chmod 600, passed
to the app container via `env_file`). Passwords are hashed with
**Argon2id** (time=3, memory=64 MiB, parallelism=4; legacy PBKDF2 hashes
are upgraded transparently on login). Sessions are random tokens hashed in
the `sessions` table, sent as a 7-day HttpOnly `tr_session` cookie. All
data routes (settings, status, record, recordings, preview, thumb,
snapshot) require login; `/`, `/gui.js`, `/preview-full` and `/api/health`
are public shells, `/api/auth/me|login|register` handle sign-in.

- **First run:** open the GUI — with no users in the DB, the login screen
  switches to “Create account” and the first registered user becomes
  **admin** automatically.
- **Roles:** admins can create/delete other users (System tab → Admin
  section) and are the only ones who can register new accounts afterwards.
  Regular users can change their own password (System tab) and use the app.
- **Reset accounts** (back to first-run state):
  `docker exec <your-postgres-container> sh -c 'psql -U $POSTGRES_USER -d taporecorder -c "DELETE FROM users;"'`
  (sessions cascade-delete with their users.)

## Security notes

- **Never commit:** `config/settings.json`, `config/db.env`,
  `config/camera.key` (Fernet master key for camera passwords — losing it
  means re-entering camera credentials), `config/camera-ips.txt`,
  `go2rtc/go2rtc.yaml` (contains camera passwords in stream URLs), and
  `screenshots/` (home imagery). All are covered by `.gitignore` /
  `.dockerignore` — verify with `git status` before the first push.
- **go2rtc is bound to loopback only** (`127.0.0.1:1984/8554/8555`): its
  API/RTSP have no auth of their own, and the browser never talks to it
  directly (preview/recording go through this app), so nothing LAN-wide
  can pull streams or read stream URLs. Keep it that way.
- **Login throttling:** 5 failed app logins for a username+IP lock it for
  5 minutes (429). Camera-login failures are worse: the camera bans the
  source IP — camera traffic is pinned to source `<spare-lan-ip>` by
  `tapo-cam-route.service`; don’t hammer Test with wrong credentials.
- **Transport:** designed for a trusted home LAN over HTTP. For any
  access beyond that, put it behind an HTTPS reverse proxy (the session
  cookie automatically gets `Secure` when the request scheme is https).
- If your PostgreSQL instance publishes `5432` on the LAN, note that the
  app itself uses a least-privilege role that owns only its own database.

## Notes / troubleshooting

- **Tapo per-IP login ban:** repeated failed RTSP logins make the camera
  reject that source IP (401 even with correct credentials, while the same
  credentials work from another device). This server was banned on its
  primary IP `<server-ip>` after the many diagnostic attempts, so camera
  traffic is pinned to a spare LAN IP: alias `<spare-lan-ip>` on `<lan-interface>` +
  host route `<camera-ip>/32 dev <lan-interface> src <spare-lan-ip>` (camera IP),
  applied by the enabled systemd unit `tapo-cam-route.service`
  (`/etc/systemd/system/tapo-cam-route.service`). Verified working:
  `video h264 1920x1080, audio pcm_alaw`. Reserve `<spare-lan-ip>` for the
  server in your router’s DHCP settings so nothing else gets assigned it,
  and avoid repeated wrong-password attempts (keep the GUI’s working-login
  save warning intact — a successful Test records the working fingerprint).
  To roll back: `systemctl disable --now tapo-cam-route.service`.

- Settings survive restarts (`config/settings.json`); recording does **not**
  auto-restart (manual mode by design).
- `docker compose logs -f taporecorder tapo-go2rtc`
- Test manually from the server (same command the GUI uses):
  `ffprobe -rtsp_transport tcp rtsp://USER:PASS@CAMERA_IP:554/stream1`
- Disk: 1080p H.264 copy is roughly 0.5–1.5 GB/h. Check the free space on
  your recordings disk and set a retention limit if you record a lot.
- Phase 2 ideas (not in v1): PTZ buttons (C500 is pan/tilt, ONVIF port
  2020), motion/scheduled recording, multiple cameras, TP-Link cloud
  auto-discovery, GUI login password, and **downloading clips already on
  the camera's SD card** via the `pytapo` library (log in to the camera as
  `admin` with your TP-Link *cloud* password, list recordings by date,
  download over the LAN, remux to MP4 with ffmpeg — firmware-dependent,
  see docs/planning/PLAN.md §2/§10).
