# Tapo Recorder — Plan (v1, for approval before building)

Goal: a Docker app (following your existing pattern in `/path/to/<app>/`)
with a web GUI where you:

1. connect to your Tapo camera (account / IP),
2. see the live picture,
3. press Record (or run 24/7 / scheduled) and save videos into a folder you choose,
4. browse / play / download the saved recordings from the same GUI.

No code is written yet — this file is the plan. Build starts only after the
open questions at the bottom are answered.

---

## 1. The important distinction: two different "accounts"

Tapo has **two unrelated logins**, and confusing them is the #1 cause of failure:

| Account | Where you create it | Used for | Needed here? |
|---|---|---|---|
| **TP-Link / Tapo cloud account** (your app login, email + password) | Tapo phone app sign-up | Cloud (Tapo Care), app viewing, listing your devices | Optional — only to auto-discover camera name/IP |
| **Camera Account / Device Account** (per camera, username + password you invent) | Tapo app → camera → ⚙️ Settings → Advanced Settings → **Camera Account** | Local RTSP/ONVIF stream: `rtsp://<user>:<pass>@<camera-IP>:554/stream1` | **Yes — this is the reliable one for recording** |

Plan: the GUI's primary connection form is **Camera IP + Camera Account**
(local, works with no internet/cloud subscription). A cloud-account login
(python library `pytapo`, unofficial TP-Link API) is an *optional Phase-2
convenience* to auto-fill the device list/IP — it is not required to record,
and we will not depend on it. Fallback if RTSP login fails on your firmware:
go2rtc's proprietary `tapo://` mode using your cloud password (MD5/SHA256 hash).

## 2. What "save recorded videos" can realistically mean

- **A. Record the live stream to your disk going forward (recommended, feasible).**
  Like an NVR: we pull the RTSP stream and write segmented files
  (e.g. every 10 min) into your chosen folder. Works regardless of whether
  the camera has an SD card or Tapo Care. This is what the app will do.
- **B. Download videos already recorded on the camera's SD card / Tapo Cloud.**
  *Correction after internet research (2026-12-13):* SD-card download **is**
  possible locally (same LAN) with the unofficial `pytapo` library: you log
  in to the camera with username `admin` + your **TP-Link cloud password**,
  list recordings per date (`getRecordings("YYYYMMDD")`), and the camera
  streams each clip over its encrypted media protocol (port 8800); ffmpeg
  remuxes TS→MP4. The `download` request runs ~10× realtime; `playback`
  runs 1×. Caveats: needs `ffmpeg`, newer firmware may use encryption
  `encrypt_type 4` (V4) which pytapo (V3) cannot log into (`-40211`), and
  Tapo Care *cloud* clips are app-only (no API). SD download via pytapo is
  therefore a feasible **Phase 2 add-on tab** in this GUI — but per your
  decision, Phase 1 is A only.

## 3. Known Tapo constraints the design must handle

1. **One viewer per stream.** Tapo allows only one client on `/stream1`
   (and one on `/stream2`). If the GUI preview *and* the recorder both
   connect directly to the camera, one of them gets "connection refused".
   → Solution in this design: a relay (`go2rtc`) holds the single connection
   to the camera; GUI preview (WebRTC) and recorder both pull from go2rtc.
2. **Codecs vary by firmware.** `/stream1` may be H.264 or H.265 (HEVC);
   `/stream2` is usually H.264 640×360. Audio is often PCMA/G.711, which
   does **not** fit MP4. → Recorder defaults to `-c:v copy` (no re-encode,
   near-zero CPU), format choice in GUI: **MKV (copy audio as-is, safest)**
   or **fragmented MP4 (video copy + audio transcoded to AAC or dropped)**.
   Fragmented MP4 also stays playable if power is lost mid-file.
3. **Camera IP must be stable.** → Recommend a DHCP reservation for the
   camera on your router (your LAN is `<lan-subnet>`, server is `.3`).
4. **Disk fills fast.** Rule of thumb at copy quality: ~0.5–1 GB/hour per
   camera (1080p H.264 ≈ 10–20 GB/day; H.265 less). Auto-retention
   (delete oldest after N days / N GB) is therefore mandatory, not optional.

## 4. Proposed architecture (Docker Compose, 2 containers)

```
Tapo camera ──RTSP (1 connection)──▶ go2rtc (relay + WebRTC for browser)
                                          │                 │
                                   LAN RTSP │                 │ preview in GUI
                                          ▼                 ▼
                                     recorder (ffmpeg)   browser live view
                                          │
                                          ▼ segments every 10 min
                              /recordings/<camera>/<date>/2026-…​.mp4
                              (host folder bind-mounted — you pick it)
```

- **`taporecorder` (custom app)** — Python (FastAPI) backend + simple web UI.
  Serves the GUI, stores settings, spawns/stops ffmpeg, enforces retention,
  lists/plays/downloads recordings.
- **`go2rtc`** (`alexxit/go2rtc`, stock image) — single camera connection,
  browser preview via WebRTC (browsers cannot play RTSP directly).

Layout, matching your other apps:

```
/path/to/tapovault/
├── docker-compose.yml        # host networking, like your jellyfin stack
├── Dockerfile                # python + ffmpeg
├── app/                      # GUI + recorder code
├── config/                   # settings.json (chmod 600, passwords masked in UI/logs)
├── go2rtc/go2rtc.yaml        # GENERATED by the GUI from your settings (single source)
└── recordings/               # default bind mount (can point elsewhere, see §6)
```

Ports (checked free on this host; LAN-only): GUI **8099**
(`http://<server-ip>:8099`), go2rtc internal 1984/8554.
Runs as `1000:1000` like jellyfin so recorded files are owned by you.

## 5. GUI screens (Phase 1)

1. **Setup / Connection** — camera name, IP, Camera Account username/password,
   stream choice (`stream1` HD / `stream2` SD), RTSP port (554),
   **[Test connection]** button (runs ffprobe, shows codec/resolution or the
   exact error). Optional tabs: ONVIF (port 2020) / Tapo-cloud-password mode.
2. **Dashboard** — live preview, camera online?, REC indicator + current file
   name, disk used/free, start/stop recording buttons.
3. **Recording settings** — mode: *Manual* / *Continuous 24/7* / *Schedule*
   (later phase); segment length (5/10/15/30 min); format MKV vs MP4;
   include audio on/off; retention: keep N days or N GB, then delete oldest.
4. **Folder picker** — see §6.
5. **Recordings browser** — grouped by camera → date, click to play in
   browser, download, delete. (Videos are not copied; they're served from
   the folder on disk.)

Phase 2 (only if wanted): motion-triggered recording (ONVIF events),
multiple cameras, PTZ buttons (ONVIF), TP-Link cloud auto-discovery
(`pytapo`), GUI login password, AI object detection (= switch to Frigate,
see §8).

## 6. About "selected folder" in Docker — read this

A GUI running inside Docker **cannot** browse your whole host filesystem;
it can only see folders you mount into the container in `docker-compose.yml`.

So the flow is: **you choose the host folder once** (in compose, before
starting — e.g. `/path/to/tapovault/recordings` or a folder on
`/mnt/<your-disk>`, which currently has ~413 GB free), and the GUI then lets you
pick/create subfolders under it (per camera/date automatically).

⚠️ Warning found on this host: `/path/to/old-recordings/` already contains a test
recording from 2026-01-11, but `/path/to/old-recordings` sits on the **root filesystem
(only ~17 GB free)** — 24/7 recording there would fill the system disk
within a day or two. Recommend mounting recordings on `/mnt/<your-disk>` instead;
final choice is yours (open question below).

## 7. Recorder behaviour

- ffmpeg pulls from go2rtc locally (`rtsp://127.0.0.1:8554/<camera>`),
  `-c:v copy`, segmented files named by start time
  (`<camera>/2026-12-13/14-05-10.mp4`), timestamps reset per segment.
- Auto-reconnect loop (every ~5 s) if camera/Wi-Fi drops; recording resumes
  automatically; errors shown in GUI instead of silent failure.
- Retention job deletes oldest segments first; refuses to record if the
  target disk is >95% full (protects the server).
- Credentials never written to logs; RTSP URL masked everywhere in the UI.

## 8. Alternatives considered

| Option | Verdict |
|---|---|
| **This custom app** (FastAPI + ffmpeg + go2rtc) | ✅ Recommended: exactly your ask (account form + folder + record button), runs on 1 camera with minimal CPU/RAM, fits the usual self-hosted Docker layout |
| Frigate (ready-made NVR + AI detection) | Powerful, but no account/folder GUI (hand-written YAML), heavier, object detection needs tuning/Coral for speed. Choose this instead only if person/car detection + alerts are the real goal |
| MediaMTX or Agent DVR / Shinobi | Capable, but generic — you still configure files by hand; less aligned with "connect my account, pick folder" |
| ffmpeg one-liner (no GUI) | You already proved this works (Jan test file); rejected because you asked for a GUI |

## 9. Build phases & verification

0. **Prerequisite check (you, 5 min, phone app):** create the Camera Account,
   note the camera IP, set a DHCP reservation. Then prove RTSP works *before*
   any coding, e.g. VLC → Media → Open Network Stream →
   `rtsp://<user>:<pass>@<IP>:554/stream1`, or ffprobe from this server.
   If this fails, the model/firmware needs the ONVIF/Tapo-protocol fallback
   and we adjust the plan — better to know now.
1. Skeleton: compose + Dockerfile + GUI shell on `:8099`, settings persisted.
2. Connection: test button (ffprobe), go2rtc config generated from settings,
   live WebRTC preview in the GUI.
3. Recorder: start/stop, segmented copy files, auto-reconnect, retention.
4. Recordings browser: play/download/delete, disk-usage display, folder picker.
5. Hardening: masked secrets, LAN-only binding note, restart-persistence
   (recording resumes after `docker compose` restart if mode = continuous).
6. Verification: record ≥1 h, play files in VLC/browser, kill Wi-Fi/camera
   power mid-record (file must survive + auto-resume), fill-test retention
   with a tiny quota, reboot host and confirm auto-start.

Estimated effort once questions are answered: Phase 1–4 is a small app
(one backend file + one page + compose/Dockerfile); no AI/ML involved.

## 10. Decisions (confirmed by user, 2026-12-12)

1. Camera: **Tapo C500** (1080p H.264, RTSP + ONVIF, PTZ — PTZ controls are a
   possible Phase 2, not in v1). Verified against TP-Link spec DB: RTSP on
   554 enable via Camera Account, `/stream1` main, `/stream2` sub.
2. Meaning: **A — record the live stream to disk** (not SD/cloud download).
3. Mode: **manual only** — recording starts/stops from the GUI Record button;
   nothing auto-records on container/host restart.
4. Folder: **`/path/to/recordings`** (host) bind-mounted to `/recordings`
   in the container; GUI folder picker selects subfolders under it.
5. Count: **1 camera** in v1 (settings model stays single-camera).

## 11. Open questions (original, for reference)

1. **Camera model** (e.g. C200/C210/C100/C120…)? Determines H.264 vs H.265
   and RTSP/ONVIF support.
2. **Which meaning of "recorded videos"?** A (record live to your disk,
   recommended) or B (download existing SD/cloud recordings — see §2)?
3. **Recording mode:** continuous 24/7, manual only (press Record), or
   schedule/motion?
4. **Target folder:** default `/path/to/tapovault/recordings`,
   `/mnt/<your-disk>/...` (≈413 GB free), or the existing `/path/to/old-recordings`
   (⚠️ root disk, ~17 GB free)?
5. **One camera or several?** (Design supports several; Phase 1 can start
   with one.)
6. Confirm you can create the **Camera Account** in the Tapo app and have
   its username/password + camera IP ready (please don't paste the password
   in chat — you'll type it into the GUI yourself).
