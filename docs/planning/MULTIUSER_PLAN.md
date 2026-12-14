# Multi-user / per-user cameras — plan

Status: **plan only, not implemented.** Builds on the current account system
(PostgreSQL 19, roles admin/user, sessions). Today every logged-in user
shares one global camera + recorder from `config/settings.json`; this plan
turns that into per-user cameras with sharing.

## 1. Concepts

- **Camera** — a physical Tapo device record (own IP, camera-account
  credentials, stream, recording defaults). Every camera has exactly one
  **owner** (a user).
- **Share** — owner (or admin) grants another user a permission level on a
  camera. Sharing is the correct way for two people to use the *same*
  physical camera — not adding it twice (duplicate adds risk the per-IP
  login ban and two competing recorders).
- **Effective permission** for a user on a camera =
  `owner` (if they own it) else their share level else none.
  Admins implicitly have owner-equivalent access to all cameras
  (see open question 1).

## 2. Permission levels (per camera)

| Capability | none | view | record | manage | owner/admin |
|---|:-:|:-:|:-:|:-:|:-:|
| Camera visible in lists/search | ☐ | ☑ | ☑ | ☑ | ☑ |
| Live preview | ☐ | ☑ | ☑ | ☑ | ☑ |
| Playback + download recordings | ☐ | ☑ | ☑ | ☑ | ☑ |
| Snapshot | ☐ | ☑ | ☑ | ☑ | ☑ |
| Start/stop recording for that camera | ☐ | ☐ | ☑ | ☑ | ☑ |
| Change recording settings (format/segment/retention/audio) | ☐ | ☐ | ☑ | ☑ | ☑ |
| Edit connection (IP/username/password/stream) | ☐ | ☐ | ☐ | ☑ | ☑ |
| Delete recordings | ☐ | ☐ | ☐ | ☑ | ☑ |
| Rename camera, transfer ownership | ☐ | ☐ | ☐ | ☐ | ☑ |
| Grant/revoke shares | ☐ | ☐ | ☐ | ☐ | ☑ |
| Delete camera | ☐ | ☐ | ☐ | ☐ | ☑ |

Rules:

- No permission → API returns **404** (camera existence not leaked);
  insufficient level on a visible camera → **403**.
- Regular users can **add their own cameras** (become owner) and see only
  owned + shared-to-them cameras. Admins see/manage **all** cameras and all
  user accounts (existing admin user management stays).
- Owners can always re-edit credentials; password fields masked, blank =
  keep saved (same semantics as today).

## 3. Data model (PostgreSQL, additive migrations)

```sql
cameras (
  id SERIAL PK,
  owner_id INT NOT NULL REFERENCES users(id),
  name TEXT NOT NULL,
  ip TEXT NOT NULL, rtsp_port INT DEFAULT 554, stream_path TEXT DEFAULT '/stream1',
  username TEXT NOT NULL DEFAULT '',
  password_enc TEXT NOT NULL DEFAULT '',        -- Fernet-encrypted, see §6
  use_relay BOOLEAN DEFAULT TRUE,
  format TEXT DEFAULT 'mp4', segment_minutes INT DEFAULT 10,
  include_audio BOOLEAN DEFAULT TRUE,
  retention_days INT DEFAULT 0, retention_max_gb NUMERIC DEFAULT 0,
  working_hash TEXT DEFAULT '', working_user TEXT DEFAULT '', working_ip TEXT DEFAULT '',
  created_at TIMESTAMPTZ DEFAULT now(), updated_at TIMESTAMPTZ DEFAULT now()
)
camera_shares (
  camera_id INT REFERENCES cameras(id) ON DELETE CASCADE,
  user_id   INT REFERENCES users(id)   ON DELETE CASCADE,
  permission TEXT CHECK (permission IN ('view','record','manage')),
  granted_by INT REFERENCES users(id), created_at TIMESTAMPTZ DEFAULT now(),
  PRIMARY KEY (camera_id, user_id)
)
audit_log (   -- optional in phase 2, recommended from the start
  id SERIAL PK, user_id INT, camera_id INT, action TEXT,  -- record_start/record_stop/delete_recording/share_grant/share_revoke/cred_change/transfer
  ip TEXT, created_at TIMESTAMPTZ DEFAULT now()
)
```

Recordings on disk move to per-owner layout:

```text
/path/to/recordings/users/<owner_username>/<camera_name>/<YYYY-MM-DD>/<file>.mp4
```

Playback/thumb/delete/copy-by-path APIs validate that the path belongs to a
camera the caller may access (prefix match against the camera's folder).

## 4. Backend API plan

| Endpoint | Who | Notes |
|---|---|---|
| `GET /api/cameras` | any user | owned + shared, each with `my_permission`, `owner_name` |
| `POST /api/cameras` | any user (own) / admin (any `owner_id`) | draft **Test** first (existing probe logic, per-camera `working_*` fingerprint + save-warning reused) |
| `GET /api/cameras/{id}` | ≥ view | credentials masked (`password_set` bool) |
| `PUT /api/cameras/{id}` | ≥ manage | blank password keeps saved |
| `DELETE /api/cameras/{id}` | owner/admin | stops its recorder, neutralizes its go2rtc stream; recording files are **kept** (moved to `_orphaned/…`), never auto-deleted |
| `POST /api/cameras/{id}/test` | ≥ manage for saved; own draft creds when creating | one probe, no loop |
| `GET/POST/DELETE /api/cameras/{id}/shares` | owner/admin | grant/revoke `{user_id, permission}` |
| `POST /api/cameras/{id}/transfer` | owner/admin | new owner; old owner loses access unless also shared |
| `POST /api/cameras/{id}/record/start|stop` | ≥ record | per-camera recorder |
| `GET /api/cameras/{id}/status` | ≥ view | recorder state + bitrate for that camera |
| `GET /api/cameras/{id}/preview.mjpg`, `/api/cameras/{id}/snapshot` | ≥ view | relay source per camera |
| `GET /api/recordings?camera_id=` (repeatable) | per-camera ≥ view | unfiltered = all accessible |
| `GET /play/…`, `/thumb/…`, `DELETE /api/recordings/…` | per-camera checks | delete requires ≥ manage |

Global `/api/status` becomes an aggregate (system tab): totals across
accessible cameras. The legacy global settings endpoints are retired once
the GUI is per-camera (settings.json remains the migration seed, see §7).

## 5. Recorder / go2rtc scaling

- `RecorderManager`: `dict[camera_id, Recorder]` — one ffmpeg thread per
  actively-recording camera, each pulling **its own go2rtc stream**
  (`cam_<id>`), segmented into that camera's folder with its own settings.
- go2rtc config is generated from the DB (all cameras): file write +
  per-stream `PUT /api/streams` on change (the mechanism already proven).
  Deleted cameras: source neutralized to a dead local address via API
  (go2rtc won't delete config streams at runtime); IDs use a serial and are
  never reused, stream names are `cam_<id>` forever.
- Per-camera route pinning for IP bans: the current host route pins one
  camera IP (`<camera-ip>`). **Generalize:** `tapo-cam-route.service`
  should pin *every* camera IP to the spare source IP `<spare-lan-ip>`
  (service regenerates host routes from a camera-IP list file the app
  writes, or simply pin a rule per camera IP at add-time — design detail
  for implementation phase). New cameras on other LANs are unaffected.
- Guardrails: env `MAX_CONCURRENT_RECORDINGS` (default e.g. 4) so many
  users can't CPU/disk-starve the box; per-camera retention applies as
  today; optional per-user quota (phase 2).

## 6. Security

- Camera passwords are **reversible credentials**, so they cannot be
  hashed like user passwords: encrypt with Fernet (AES) using a master key
  in `config/camera.key` (0600, generated on first start). Losing that key
  means re-entering camera passwords — document backup. Never returned by
  any API (masked/`password_set` only), never logged.
- Every endpoint server-side permission checks (above); frontend hiding is
  cosmetic only.
- Share picker needs a minimal user directory (`id`, `username` of all
  users) for authenticated users — acceptable on a home server; admins get
  the full user list (already exists).
- Audit log for record start/stop, recording delete, share changes,
  credential changes, ownership transfer (never credential values).
- Duplicate physical camera warning: if another owner already registered
  the same IP, warn (generic message for non-admins) and suggest asking
  the owner to share it instead of adding a competing copy.
- Login throttling per username/IP (in-memory counters; the app is a
  single process) — small addition while touching auth.

## 7. Migration from today's single-camera setup

1. Deploy schema + code with the current recorder going through the usual
   graceful stop → rebuild → resume cycle.
2. On startup, if `cameras` is empty and legacy `settings.json` has a
   camera IP: create one camera row from it with `owner_id = NULL`
   (“Unassigned legacy camera”), visible/claimable by admins only,
   encrypted password migrated from the plaintext settings.
3. First admin (you, on first GUI login) clicks **Claim** → becomes owner;
   recordings keep living under the legacy `Records/Tapo C500/…` path and
   are mapped to that camera (prefix alias), so nothing is moved/deleted.
   New recordings use the per-owner layout from then on.
4. Recorder manager starts from DB rows; the legacy path retires once the
   GUI is fully per-camera.

## 8. GUI plan (TypeScript, evolving the current rebuild)

- **Camera switcher** in the header (dropdown/grid of my cameras with
  owner/shared badges + status dots) — stage, transport, timeline and
  recordings all follow the selected camera.
- **My Cameras page/section:** cards per camera (status, bitrate,
  recording state), **Add camera** wizard (reuses the current Connection
  form fields + Test button), Edit (manage+), Delete (owner).
- **Share dialog** on a camera: pick user → permission (view/record/
  manage) → Grant; list current shares with Revoke.
- Stage transport respects permission: Record/Stop disabled with a hint
  (“view-only — ask the owner”) for view users; recording-settings fields
  disabled below `record`, connection fields below `manage`.
- Recordings library gains a camera filter (default: all accessible);
  System tab shows per-camera + aggregate stats and the audit log (admin).
- Admin extras: All Cameras overview, ownership transfer, user management
  (already in System tab).

## 9. Phases

1. **Schema + crypto + cameras CRUD + shares + permission checks**
   (backend only; current GUI keeps working against a compat shim that
   maps the admin's first owned camera to the existing screens).
2. **RecorderManager + go2rtc multi-stream + per-camera preview/record/
   playback/snapshot APIs**, generalized ban-route handling.
3. **GUI**: camera switcher, add/edit camera, share dialog, per-camera
   settings/limits in the UI.
4. **Migration & cutover**: legacy camera claim flow, recordings prefix
   alias, remove global settings path.
5. **Optional:** per-user disk quotas, PTZ controls (manage permission,
   ONVIF — C500 is pan/tilt), notifications, 2FA (TOTP) for user accounts.

## 10. Open questions

1. Should **admins see/playback everyone’s recordings** (superuser), or
   only cameras owned/shared with them (privacy-first)?
2. Default share permission: **view** (recommended) — confirm.
3. Can regular users **add unlimited own cameras**, or should new cameras
   need admin approval? (Plan assumes free add for own account.)
4. Recording **delete** at `manage` (plan) or also `record`?
5. Claim-legacy approach (§7) OK, i.e. your first admin account becomes
   owner of the current C500 and its recordings stay in place?

**Defaults assumed for implementation (override if user says otherwise):**
admin = superuser (sees all), default share = `view`, regular users may add
own cameras freely, recording-delete requires `manage`, legacy claim by
first admin with files left in place at `Records/Tapo C500/…`.

---

# Implementation status (2026-12-13)

- [x] WP0 Backup — `/tmp/opencode/backup-pre-multiuser/` (code, settings, db.env, pg_dump)
- [x] WP1 Fernet key `config/camera.key` (0600), `cameras` / `camera_shares` / `audit_log` tables (additive, `stream_name`, unique `path_prefix`)
- [x] WP2 Permission helpers: owner > manage > record > view; invisible → 404, insufficient → 403
- [x] WP3 Cameras CRUD, shares (grant/revoke/list), transfer, `/api/users/public`, duplicate-IP warning, claim-legacy (admin)
- [x] WP4 (core) RecorderManager-style per-camera recorders (`camera_recorders`), go2rtc `cam_<id>` streams (PUT live + written config), per-camera record/status/preview/snapshot, per-owner folders `users/<owner>/<camera>/<date>/`, retention scoped to each camera folder, `MAX_CONCURRENT_RECORDINGS` limit
- [x] WP4 (ban route) generalized: app writes `config/camera-ips.txt`; host script `/usr/local/lib/tapo-cam-routes.sh` + `tapo-cam-route.service` pin every listed LAN camera IP to source `<spare-lan-ip>` (verified apply/remove with a dummy IP; `.82` retains src `.200`).
- [x] WP5 GUI (TypeScript): camera switcher, add/edit/delete camera, per-camera live/playback/timeline/recordings, record/stop/snapshot per camera, Sharing tab (grant/revoke/transfer, owner only), permission-based disabling, claim-legacy button for admins. Uses only `/api/cameras/...` routes. 14/14 browser-engine checks passed (incl. form survives 30 s refresh).
  - Recording-settings now has its own endpoint (`POST /api/cameras/{id}/recording-settings`, needs **record**) — resolved the earlier deviation.
- [x] WP6 Cutover **done**: legacy camera claimed (id 14, stream name kept as `cam1`, `path_prefix=Records/Tapo C500`, files untouched), ownership transferred to the original admin account, legacy settings/record endpoints now return 409, recording resumed via the per-camera recorder and verified growing. `MAX_CONCURRENT_RECORDINGS` is compose-configurable (default 4) and tested at limit=2 → third start correctly 409.
- [x] Retention verified end-to-end (scoped per camera: oldest dummy pruned at its own max-GB, other files untouched).
- [x] WP7 (fake-camera part) 33/33 checks passed: auth gate, create/test, two owners recording simultaneously into separate folders (H.264), view/record/manage share rules, revoke → 404, legacy routes admin-only, delete keeps files. Real-camera smoke test intentionally not run (IP-ban risk; not needed for these checks).

Test data was removed afterwards (0 cameras, 0 shares, only the original admin account remains).

Note: a rebuild stops the recorder. Fragmented MP4 files cut mid-write remain playable (verified).

---

# Implementation handoff (for a lower-cost model — follow in order)

## Ground rules (do not violate)

1. **Never print passwords** (DB app password, camera passwords, user
   passwords): mask as `***`. DB superuser credentials live only in the
   `<your-postgres-container>` env (`POSTGRES_USER`/`POSTGRES_PASSWORD`) — read
   them programmatically inside scripts, never echo them or put them in
   chat, files in `/tmp`, or test scripts that persist.
2. **Recording is probably running** (check `GET /api/status` with an
   admin login first). Before *every* `docker compose up --build`:
   `POST /api/record/stop` (graceful finalize), rebuild, then
   `POST /api/record/start` again and verify a growing file. Never
   `docker compose down -v`.
3. **Camera auth budget:** the real camera bans source IPs after repeated
   failures (server egress is pinned to `<spare-lan-ip>` by
   `tapo-cam-route.service`). Against the *real* camera: at most ONE
   probe/`Test` per code change, correct credentials only, never loop.
   Do all iteration against the fake camera (WP7).
4. No `shell=True` anywhere; subprocess argument lists only.
5. Additive DB changes only (`CREATE TABLE IF NOT EXISTS`, new columns
   with defaults). Never drop/alter `users`/`sessions`.
6. Frontend is TypeScript (`app/frontend/main.ts`, strict). After any
   TS edit: build must pass `tsc` in Docker, then load-test the page in
   jsdom (load + tab + card-click only — never click Save/Test/Record in
   jsdom against the real camera/settings).
7. Every route that touches a camera checks permission **server-side**:
   no access → 404, insufficient level → 403. Hiding buttons is cosmetic.
8. Test accounts/cameras you create must be deleted again before handoff;
   final DB state must be exactly as found (currently: 0 users,
   registration open, real camera settings intact).

## WP0 — Backup (5 min)

```bash
cp -a app config/settings.json config/db.env /tmp/opencode/backup-pre-multiuser/
docker exec <your-postgres-container> sh -c 'pg_dump -U $POSTGRES_USER -d taporecorder' > /tmp/opencode/backup-pre-multiuser/taporecorder.sql
# verify: wc -c backup files > 0. This backup dir is the rollback target (WP8).
```

## WP1 — Dependencies, encryption key, schema

- `app/requirements.txt`: add `cryptography>=43,<46`.
- In `main.py` (near DB config): master key at `config/camera.key`
  (path from env `CAMERA_KEY_FILE`, default next to settings.json);
  generate with Fernet if missing (0600), load once at import.
- Helpers (exact semantics):
  ```python
  def enc_secret(plain: str) -> str:  # "" stays ""
      return _fernet.encrypt(plain.encode()).decode() if plain else ""
  def dec_secret(token: str) -> str:
      return _fernet.decrypt(token.encode()).decode() if token else ""
  ```
- `init_db()`: add `cameras`, `camera_shares`, `audit_log` tables per §3,
  plus `cameras.path_prefix TEXT NOT NULL` (immutable after creation) and
  indexes on `cameras(owner_id)`, `camera_shares(user_id)`.
- Acceptance: `docker exec taporecorder python3 -c` roundtrip
  `dec(enc("s3cr3t!")) == "s3cr3t!"` (print only `True`), key file 0600,
  app starts, `[db] schema ready` in logs.

## WP2 — Permission helpers (backend only)

```python
LEVELS = {"view": 1, "record": 2, "manage": 3, "owner": 4}
def camera_permission(user: dict, cam: dict) -> str | None:
    if user["role"] == "admin" or cam["owner_id"] == user["id"]:
        return "owner"
    # else look up camera_shares for (cam.id, user.id) -> permission or None
def get_camera_or_404(camera_id: int, user: dict) -> tuple[dict, str]:
    cam = fetch_camera(camera_id)            # row dict incl. decrypted pw internally only
    perm = camera_permission(user, cam) if cam else None
    if not cam or not perm:
        raise HTTPException(404, "Camera not found")
    return cam, perm
def require_level(perm: str, minimum: str) -> None:
    if LEVELS[perm] < LEVELS[minimum]:
        raise HTTPException(403, "Insufficient permission")
```
Acceptance: unit-style script with DB test users (created via API, deleted
after): owner→owner, share view→view, stranger→404, admin→owner.

## WP3 — Cameras + shares API

Endpoints per §4 table. Details:

- Create: `owner_id` = caller (admin may pass another user's id);
  `path_prefix = f"users/{owner_username}/{safe_name(name)}"` stored once.
- Update: blank `camera_password` keeps the stored one (same as today);
  any credential change writes an `audit_log` row
  (`action='cred_change'`, never values) and, if a `working_hash` exists
  and creds changed, does **not** auto-probe on PUT (probe only via the
  explicit test endpoint — avoids surprise camera attempts).
- Test endpoint: accepts draft creds inline (for create) or saved creds
  (for existing, requires ≥ manage); reuses existing `probe_rtsp` logic
  generalized to a camera dict; on success updates that camera's
  `working_*` only.
- Shares: `POST` body `{user_id, permission}` (owner/admin only);
  `GET` lists shares with usernames; `DELETE /shares/{user_id}` revokes.
  `GET /api/users/public` (any logged-in user) returns `[{id, username}]`
  only, for the share picker.
- Transfer: owner/admin sets `owner_id`; optionally also inserts a
  `record` share for the previous owner (checkbox in GUI later — API:
  `keep_share: bool`).
- Claim legacy (admin only): if no camera owns the legacy prefix
  `Records/Tapo C500`, create the camera from `settings.json` with
  `owner_id = caller`, `path_prefix = "Records/Tapo C500"`, encrypted
  password, record an audit row. Idempotent (409 if already claimed).
- Duplicate-IP warning on create: if another camera row (any owner) has
  the same `ip`, return `warning` text in the 201 response (admins see
  the owner name, regular users only “already registered”) — still create.
- Acceptance (curl/python suite vs fake users): create/list/get/update/
  delete own camera, stranger gets 404, view-share cannot PUT (403),
  manage-share can, owner shares→revoke→404, transfer works, claim-legacy
  idempotent. All with **fake camera IP only** (`127.0.0.1` test server) —
  no real-camera calls in this WP except none at all.

## WP4 — RecorderManager + go2rtc multi-stream

- Refactor the singleton `Recorder` into a class taking a camera snapshot
  dict + source URL + output dir (`RECORDINGS_ROOT/path_prefix/<date>`);
  keep the exact ffmpeg argument logic (wallclock/genpts, segment,
  `setts` rejection stands, benign-warning line filter stands).
- `RecorderManager`: `dict[int, Recorder]`, `start(camera_id, cam)`,
  `stop(camera_id)`, `status(camera_id)`, `stop_all()` for shutdown.
  Enforce `MAX_CONCURRENT_RECORDINGS` env (default 4) → 409 when full.
- go2rtc: `write_go2rtc_config_all(cameras)` writes all `cam_<id>`
  streams (decrypted creds, %21 encoding via existing `rtsp_url` logic
  generalized to camera rows); `push_go2rtc_stream(name, src)` per
  stream; on camera delete, PUT a dead source
  (`rtsp://127.0.0.1:59999/dead`) for `cam_<id>` and log it (documented
  limitation; IDs never reused).
- New per-camera routes: `…/record/start|stop`, `…/status` (includes
  that stream's `bytes_recv`), `…/preview.mjpg` (async MJPEG as today,
  source = `rtsp://127.0.0.1:8554/cam_<id>`), `…/snapshot`.
  Keep old global routes as aliases to the *legacy-claimed* camera until
  WP6, or remove them in WP6 only.
- Ban-route generalization: app writes distinct LAN camera IPs (only
  LAN ones) to `config/camera-ips.txt` on camera changes; host
  script `/usr/local/lib/tapo-cam-routes.sh` reads it and
  `ip route replace <ip>/32 dev <lan-interface> src <spare-lan-ip>` for each;
  update `tapo-cam-route.service` ExecStart to run the script (keep the
  current single-IP behavior as the script's built-in default when the
  file is absent). Verify with `ip route get <camera-ip>` (no packets
  sent to the camera for this check).
- Acceptance vs **fake camera**: add fake as a real DB camera, record
  6 s via its endpoint, file appears under
  `users/<owner>/<camera>/<date>/`, probes h264+aac, preview.mjpg
  streams, delete camera → recorder stops, stream neutralized.

## WP5 — GUI (TypeScript)

- Header: camera **switcher** (`<select id="camSwitch">`) fed by
  `GET /api/cameras`; entries labelled `Name (owner)`, `Name (shared by X)`.
  Persist choice in `localStorage` (`tr_camera_id`).
- Stage/transport/timeline/recordings all scoped to the selected camera
  (`?camera_id=…` on recordings; preview `#preview` src =
  `/api/cameras/<id>/preview.mjpg`; transport Record/Stop →
  `/api/cameras/<id>/record/start|stop`).
- `applyPerms(perm)`: record-perm gates Record/Stop + recording-settings
  fields; manage gates connection fields + delete-recording buttons;
  view-only shows a hint in `recInfo`. Server still enforces.
- Connection tab becomes per-camera (load on switch; **Save** → PUT;
  **Add camera** button clears to create mode → POST; Test uses draft
  creds). Share section (owner/admin): user select (from
  `/api/users/public`), permission select, Grant; shares list with Revoke.
- Keep every existing ID working where reused; new IDs: `camSwitch`,
  `addCamBtn`, `claimCamBtn` (admin, when an unclaimed legacy camera
  exists — discover via `GET /api/cameras` entry with `owner_name: null`),
  `shareUserSel`, `sharePermSel`, `shareGrantBtn`, `shareList`.
- Acceptance: `tsc` clean build; jsdom load (populated fields, switcher
  lists cameras), click card → playback, tabs switch; **no** Save/Test/
  Record clicks against real camera/settings in jsdom.

## WP6 — Cutover

- After claim-legacy: remove alias routes + legacy settings write path
  (keep `settings.json` read only inside claim). Global `/api/status`
  becomes aggregate for the System tab.
- Update README (accounts+cameras, key backup warning, route service).

## WP7 — Verification suite (fake-first, real camera last, once)

1. Fake MediaMTX auth server on `:18554` (user `testuser`, pass
   `testpass!`, path `fakecam`) as in earlier tests; publish testsrc via
   `docker exec taporecorder ffmpeg … rtsp://testuser:testpass!@127.0.0.1:18554/fakecam`.
2. Two test users (admin + user): admin creates camera A (fake, owner
   admin), user adds camera B (fake2 path, owner user). Record both 6 s
   **simultaneously**, stop both, both files exist under their owner
   prefixes, both probe h264.
3. Share A→user as `view`: user sees preview + plays A's recording,
   Record button disabled **and** API record/start → 403, PUT camera →
   403. Revoke → user gets 404 on A.
4. Delete camera B (owner user): recorder stopped, files retained under
   its prefix, `GET /api/cameras` no longer lists it.
5. **One** real-camera check: claim legacy (if not yet), start recording
   on the real camera via its endpoint, 6 s, stop, probe file. Exactly
   one start/stop cycle; if it returns 401, stop immediately and report
   (do not retry — possible IP ban; the `.200` route must be in place).
6. Cleanup: delete fake cameras, test users, fake containers/images,
   `/tmp/opencode` test files. Final state: real camera recording
   resumed (if it was on before), `registration_open` unchanged from
   before testing, settings intact.

## WP8 — Rollback (only if acceptance fails)

```bash
# stop recorder via API (admin cookie), then:
docker compose stop taporecorder
cp -a /tmp/opencode/backup-pre-multiuser/app/. app/      # old code
cp /tmp/opencode/backup-pre-multiuser/settings.json config/settings.json
docker exec -i <your-postgres-container> sh -c 'psql -U $POSTGRES_USER -d taporecorder' \
  < /tmp/opencode/backup-pre-multiuser/taporecorder.sql   # may need DROP DATABASE first if schema import conflicts
docker compose up -d --build taporecorder   # then resume recording via old GUI/API
```

## Definition of done

- [ ] Two users each own a camera, record simultaneously to their own folders
- [ ] Sharing view/record/manage behaves per §2 table (API-tested)
- [ ] Legacy C500 claimed by admin, old recordings playable under it
- [ ] Real camera: exactly one successful 6 s smoke record post-cutover
- [ ] No test users/cameras/files left; real recording resumed
- [ ] README updated; `MULTIUSER_PLAN.md` checkboxes in §§9–10 updated
