# GUI plan — tabs covering all current functions

**Status:** implemented 2026-12-13 (8 hash-routed tabs, snapshots + audit backends, jsdom 19/19), then visually rebuilt Frigate-style later the same day (52px icon rail with tooltips, zinc palette + muted blue-grey "selected" accent, Inter, borderless HUD overlays, review-style timeline/cards, toggle switches; own SVG icons, no Frigate code/assets copied). Scope: reorganize the *existing* GUI
into route-level tabs (Frigate-style pages), not add new camera features.
Based on internet research of Frigate (Live / Review / System / Configuration
/ Account routes), Viseron (left nav: Cameras, Recordings, Events, Timeline,
Profile), and Agent DVR (left links: Account, Servers, Files, Snapshots, Live).
The current app crams connection+recording+sharing+account into 4 sidebar
tabs next to the stage; this plan separates concerns into clear pages.

---

## 1. Navigation model

Left sidebar (desktop) / top bar (mobile), with the current user and Logout
pinned at the bottom. Every tab is a route: `#/live`, `#/playback`, etc.
Deep links + Back/Forward work; the active tab is restored on reload
(`sessionStorage` + URL hash, default `#/live`). Camera switcher stays in
the header and applies to Live, Playback, Snapshots and the Camera detail
page. Header also keeps the global REC indicator and a clock.

| # | Tab (route) | Main permission |
|---|---|---|
| 1 | **Live** (`#/live`) | ≥ view |
| 2 | **Playback** (`#/playback`) | ≥ view |
| 3 | **Snapshots** (`#/snapshots`) | ≥ view *(new tab)* |
| 4 | **Cameras** (`#/cameras`) | ≥ view |
| 5 | **Sharing** (`#/sharing`) | owner (hidden otherwise) |
| 6 | **Settings** (`#/settings`) | self (any logged-in) |
| 7 | **Users** (`#/users`) | admin only (hidden otherwise) |
| 8 | **System** (`#/system`) | ≥ view for camera stats, admin for host |

---

## 2. Tab-by-tab contents

### 1. Live
- One big stage: MJPEG preview from `/api/cameras/{id}/preview.mjpg`.
- HUD: camera name, LIVE badge, clock, REC + elapsed (all current).
- Transport row: **⏺ Record / ⏹ Stop** (disabled for view-only),
  **📸 Snapshot** (link to saved JPEG + “open in Snapshots”),
  ⟳ reload preview, fullscreen link.
- Current-file line, attempts, ffmpeg log tail (as today).
- Record button shows a hint when disabled: “view-only — ask the owner”.
- Camera switcher in the header selects this camera.

### 2. Playback
- Same stage, video element only (never the live image).
- Filters: **camera** (header), **day** (date picker), optional search by
  filename; timeline bar 00:00–24:00 with clickable segment blocks
  (live one pulses) and gaps; recording grid grouped by date with
  thumbnails, time/size, Download, Delete (≥ manage).
- “⬅ Back to live” returns to `#/live` (preserves selected camera).
- All filters map 1:1 to current `/api/recordings?camera_id=` and
  `/play/` endpoints.

### 3. Snapshots  ← new tab
- Grid of JPEGs for the selected camera
  (`<path_prefix>/snapshots/*.jpg`, served by `/play/`).
- Actions: take snapshot (same endpoint as Live), view full-size,
  download, delete (≥ manage).
- **Backend gap:** a list endpoint is needed
  (`GET /api/cameras/{id}/snapshots` returning filenames+mtime), because
  today’s `/api/recordings` only indexes video files. Everything else
  already exists. This is the only new server route in the whole plan.
- Empty state with a “📸 Take your first snapshot” button.

### 4. Cameras
- List of my cameras (owned + shared), each a card:
  name, IP, owner, my permission badge, live dot, REC state, bitrate,
  recording folder path (owner/manage only).
- Actions per camera (permission-gated):
  **Open live**, **Edit** (detail pane with the *existing* connection
  fields + Test connection + Save), **Delete** (owner, with the
  recordings-kept note), **Transfer ownership** (owner),
  **Duplicate-IP warning** display.
- “+ Add camera” wizard reuses the current create-mode form
  (name/IP/port/stream/user/pass/relay) with its IP-routing hint.
- Admin-only entry: **Claim legacy camera** button (unchanged).
- This tab *absorbs* the current “Camera” sidebar tab content wholesale.

### 5. Sharing
- Visible only when the selected camera is owned by me (or admin).
- Current shares table: user · permission · Revoke.
- Grant form: user dropdown (from `/api/users/public`), permission
  view/record/manage, Grant button.
- Transfer ownership form + “keep record access for me” checkbox.
- Unchanged API; it just moves out of the camera-edit sidebar into its
  own page. Hidden tab for non-owners to avoid empty/403 views.

### 6. Settings  (= “My account”)
- **Change password** (current + new, min 8) — same endpoint.
- Profile summary: username, role, account created, last login
  (from `/api/auth/me`).
- Preferences (local, no backend): default landing tab, recordings per
  page, timeline zoom — stored in `localStorage`.
- Session info: 7-day cookie note + Logout button.
- (The existing System-tab change-password block moves here; nothing
  new in the backend.)

### 7. Users  (admin only)
- Create user: username, password, role.
- Users table: username, role, created, last login, Delete
  (with last-admin / self-delete protections — existing).
- Link from here to any camera’s Sharing tab for convenience.
- Unchanged `/api/auth/users` endpoints; just its own page instead of
  the bottom of the Account tab.

### 8. System
- Per-camera tiles (selected camera): source connected, bitrate,
  recorder state, attempts, last error (existing status API).
- Host/disk tiles (admin only, since `/api/status` is admin):
  disk free/used %, recording counts, go2rtc reachable.
- Limit hint: `MAX_CONCURRENT_RECORDINGS` (read from the aggregate
  status once added, or a static note otherwise).
- Audit log viewer (admin): last 50 actions from the existing
  `audit_log` table — **small backend addition** `GET /api/audit`
  (read-only; table already written on every action).
- Help text: RTSP vs cloud account note, `.200` route note,
  rebuild-stops-recording warning (currently only in README).

---

## 3. Current → new mapping

| Current location | New location |
|---|---|
| Stage + transport (Live) | Tab 1 Live |
| Timeline + recordings grid | Tab 2 Playback |
| Snapshot button (transport) | Tab 1 + gallery in Tab 3 |
| Sidebar “Camera” tab | Tab 4 Cameras |
| Sidebar “Recording” tab | Tab 4 → camera detail pane (edit) |
| Sidebar “Sharing” tab | Tab 5 Sharing |
| Sidebar “Account” → change password | Tab 6 Settings |
| Sidebar “Account” → admin users | Tab 7 Users |
| Sidebar “Account” → stats/disk | Tab 8 System |
| Header camera switcher / clock / REC | unchanged (global) |
| Login / first-run register | unchanged (pre-tab gate) |

Nothing is removed: every current field/button has a destination.

## 4. Permissions summary

- Live/Playback/Snapshots: any camera with ≥ view; record/stop needs
  record; delete needs manage.
- Cameras: edit needs manage, delete/transfer/sharing needs owner.
- Sharing tab hidden unless owner.
- Users + host/disk/audit: admin only.
- Settings: always available (own account).
- Server enforcement unchanged; tabs simply hide what would 403.

## 5. API gaps (only two additions)

1. `GET /api/cameras/{id}/snapshots` — list JPEGs (name, size, mtime)
   under that camera’s `path_prefix/snapshots`, permission ≥ view.
2. `GET /api/audit` (admin) — last N audit rows (action, user, camera,
   ip, timestamp). Read-only, table already exists.

Everything else uses existing routes.

## 6. Implementation order (frontend-first, low risk)

1. **Routing shell:** sidebar + hash router + per-tab containers; move
   existing markup into tab panels without changing logic (Live and
   Playback keep their shared stage component).
2. **Split pages:** Cameras list/detail, Sharing, Settings, Users,
   System re-parented to their tabs; header camera switcher and REC
   stay global. TypeScript strict build must pass; jsdom smoke test of
   every tab (no Save/Test/Record clicks).
3. **Snapshots tab** (+ its list endpoint) and **audit viewer** (+ admin
   endpoint) — only backend changes, both small.
4. Polish: empty states, keyboard nav, mobile collapse, tests
   (jsdom: role-gated tab visibility per user, tab routing, forms).

## 7. Definition of done

- [ ] All 8 tabs render; role gates match §4
- [ ] Every pre-existing control still reachable somewhere
- [ ] Snapshots gallery lists/takes/downloads/deletes correctly
- [ ] No regression: record start/stop on the claimed C500 works
- [ ] tsc clean + jsdom tab-routing suite passes
- [ ] Recording not left stopped after any rebuild (stop/start protocol)
