# TapoVault roadmap

Inspiration: Frigate, Viseron, Agent DVR, Shinobi, WINK Archiver,
nvr-monitor, and Tapo-specific projects (pytapo, go2rtc, TapoControl).
This document lists gaps vs. those projects and a prioritized plan.
Effort: S (hours) / M (1–2 days) / L (several days). Impact = user value.

## Already at parity (keep)

Multi-user accounts + per-camera permissions, camera CRUD + connection
test, live preview, manual segmented recording, timeline + thumbnail
playback, snapshots, audit log, storage/retention settings, dark GUI
with camera switcher, Docker Compose deployment.

## Gap analysis vs. comparable projects

| Capability | Peers | TapoVault | Effort |
|---|---|---|---|
| Continuous / scheduled recording | Frigate, Viseron, WINK (core feature) | manual only | M |
| Motion events + recording on motion | Frigate, Viseron, Agent DVR | none (camera-side Tapo detection unused) | L |
| Event markers on timeline + review view | Frigate Review, Viseron Timeline | segment blocks only | M (needs events) |
| PTZ controls (C500 pan/tilt) | Viseron, Agent DVR, Frigate (ONVIF) | none | S–M |
| Notifications (webhook/Telegram/MQTT) | Frigate, Viseron, Agent DVR | none | S–M |
| Live wall (multi-camera grid) | Frigate Live grid, Agent DVR layouts | Dashboard cards ≈ close | S |
| Clip export (in/out range merged) | WINK, Frigate exports | per-file download only | M |
| Camera discovery (ONVIF/cloud) | Agent DVR, Frigate SimpleUI | manual IP entry | M |
| SD-card clip download (Tapo-specific) | pytapo users | not implemented | M |
| Storage analytics per camera/user | WINK storage overview, Shinobi stats | disk total only | S |
| Demo mode (no hardware needed) | nvr-monitor, rtsp-nvr-dashboard | none | S |
| CI (build/typecheck on push) | most public projects | none | S |
| 2FA / OIDC / LDAP | Agent DVR (LDAP), media servers | password only | M–L |
| Light theme / i18n | Frigate appearance, Viseron | dark only, EN only | S–M |
| API tokens + Home Assistant/MQTT | Frigate, Agent DVR | cookie login only | M |

## Phase 1 — quick wins & credibility (do first)

1. **Continuous + scheduled recording modes** (M, high impact)
   Per-camera `recording_mode`: `manual` (today) | `continuous` |
   `schedule` (JSON windows). RecorderManager starts/stops accordingly;
   survives restarts. This is the single biggest functional gap vs every
   peer NVR — manual-only is unusual outside a demo.
2. **PTZ panel for the C500** (S–M)
   ONVIF Profile S on port 2020 (same Camera Account): pan/tilt arrows,
   stop, position presets. Gate at `manage` permission. The C500 is a
   pan/tilt camera — peers all surface this.
3. **GitHub Actions CI** (S)
   On push/PR: `tsc --noEmit`, `py_compile`, Docker build. Cheap trust
   signal for a public repo.
4. **Demo mode** (S)
   `DEMO_MODE=1` seeds a synthetic camera (ffmpeg `testsrc` via the
   relay) so screenshots/first-run work without hardware — also enables
   safe public screenshots for the README.
5. **Storage analytics** (S)
   Per-camera byte totals in System tab (computed from the recordings
   index), replacing the single disk tile with a per-camera breakdown.

## Phase 2 — core NVR behaviour

6. **Motion/event recording** (L)
   Prefer camera-generated events (ONVIF PullPoint; Tapo app detection
   must be enabled on-device) over software motion analysis. Store
   `events` (time, camera, kind), show markers on the playback timeline,
   optional pre/post-roll by keeping a short rolling buffer segment.
   Fallback/complement: ffmpeg `scdet` on the substream.
7. **Notifications** (M)
   Generic webhook POST (JSON) + Telegram bot, fired on: recording
   start/stop, snapshot, motion event (once #6 exists), camera offline.
   Per-user opt-in URLs in Settings.
8. **Clip export (in/out range)** (M)
   Mark in/out on the playback timeline → merged MP4 export (stream-copy
   where possible) into `exports/`, linked from Playback.
9. **Live wall layout on Live page** (S)
   The Dashboard cards already stream every camera; formalize as a
   Live-tab layout option (single / grid) reusing those tiles.

## Phase 3 — Tapo-specific & platform

10. **SD-card downloads via pytapo** (M, detailed in `docs/planning/MULTIUSER_PLAN.md` §2)
    Cloud-password login *to the camera on the LAN*, list recordings by
    date, download+remux. Firmware `encrypt_type` caveats apply.
11. **Camera discovery** (M)
    ONVIF WS-Discovery on the LAN, and/or Tapo cloud device list via
    pytapo — “Add camera” wizard with one-click fill-in.
12. **Integrations** (M)
    API tokens (scoped, revocable) for scripts; MQTT state publishing
    (camera online / recording) for Home Assistant without a custom
    integration.
13. **Account hardening** (M)
    Optional TOTP 2FA for admins, session list + revoke in Settings,
    password-reset flow.
14. **Per-user disk quotas** (S–M)
    Quota column per user/camera enforced in retention sweeps.

## Phase 4 — polish

15. Light theme toggle alongside dark (CSS variables already tokenized).
16. i18n (EN/PL first) for the GUI strings.
17. PWA manifest (installable on phones) + player niceties
    (speed 0.5–4×, frame step, digital zoom, keyboard shortcuts).
18. Recording integrity manifest (optional SHA-256 per file, verifiable
    export) — niche, only if users ask.

## Explicitly not planned

- Two-way talk / siren via the proprietary Tapo protocol (go2rtc
  `tapo://`): fragile across firmwares (401/LAT issues) and out of scope
  for a recorder; documented as rejected in `docs/planning/PLAN.md` research.
- AI object detection in-process: peers that do this (Frigate/Viseron)
  are detector-first products; TapoVault can *consume* camera/ONVIF
  events instead of competing there.
- Replacing the Python backend: ffmpeg/go2rtc/PostgreSQL split works and
  is tested; a rewrite would be risk without user-visible gain.
