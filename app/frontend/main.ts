// TapoVault GUI (TypeScript, no framework).
// Compiled at Docker build time to /app/static/gui.js and served by the
// Python backend. Page-per-tab structure (see GUI_PLAN.md): Live, Playback,
// Snapshots, Cameras, Sharing, Settings, Users, System — hash-routed.

type Perm = "view" | "record" | "manage" | "owner";

interface Cam {
  id: number; name: string; ip: string; rtsp_port: number; stream_path: string;
  username: string; password_set: boolean; use_relay: boolean; format: string;
  segment_minutes: number; include_audio: boolean; retention_days: number;
  retention_max_gb: number; owner_id: number | null; owner_name: string | null;
  my_permission: Perm; stream_name: string; path_prefix: string | null;
  working: boolean; recording: boolean;
}
interface CamStatus {
  recorder: { recording: boolean; started_at: number | null; current_file: string | null; attempts: number; last_error: string; log_tail: string[] };
  source_connected: boolean; bytes_recv: number;
}
interface RecordingItem { path: string; name: string; size: number; mtime: number; }
interface SnapItem { path: string; name: string; size: number; mtime: number; }
interface AuthUser { id: number; username: string; role: string; is_active: boolean; created_at: string; last_login_at: string | null; }
interface MeResp { user: AuthUser | null; registration_open: boolean; }
interface ShareRow { user_id: number; username: string; permission: string; }
interface PubUser { id: number; username: string; }
interface CamProfile {
  id: string; name: string; builtin: boolean; description: string;
  rtsp_port: number; stream_path: string; username: string; has_password: boolean;
  use_relay: boolean; format: string; segment_minutes: number; include_audio: boolean;
  retention_days: number; retention_max_gb: number;
}
interface AuditRow { id: number; action: string; ip: string | null; created_at: string; username: string | null; camera_name: string | null; }

const LEVEL: Record<Perm, number> = { view: 1, record: 2, manage: 3, owner: 4 };
const PAGES = ["home", "live", "playback", "snapshots", "cameras", "sharing", "settings", "users", "system"] as const;
type Page = (typeof PAGES)[number];

function $<T extends HTMLElement = HTMLElement>(id: string): T {
  const el = document.getElementById(id);
  if (!el) throw new Error("missing element #" + id);
  return el as T;
}
const inputVal = (id: string): string => $<HTMLInputElement | HTMLSelectElement>(id).value;
const isChecked = (id: string): boolean => $<HTMLInputElement>(id).checked;
const errMsg = (e: unknown): string => (e instanceof Error ? e.message : String(e));
const fmt = (n: number): string => {
  if (!n && n !== 0) return "–";
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < 4) { n /= 1024; i++; }
  return n.toFixed(1) + " " + u[i];
};
const esc = (s: unknown): string =>
  String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c] as string));
const can = (perm: Perm | null | undefined, min: Perm): boolean => !!perm && LEVEL[perm] >= LEVEL[min];

async function api<T = unknown>(path: string, opts?: RequestInit): Promise<T> {
  const r = await fetch(path, opts);
  const t = await r.text();
  let j: unknown = null;
  try { j = t ? JSON.parse(t) : null; } catch { /* non-JSON */ }
  if (!r.ok) {
    const detail = (j as { detail?: string } | null)?.detail;
    throw new Error(detail || t || ("HTTP " + r.status));
  }
  return (j ?? {}) as T;
}
const jsonOpts = (method: string, body: unknown): RequestInit => ({
  method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
});

// ---- state -----------------------------------------------------------------
let cams: Cam[] = [];
let selected: Cam | null = null;
let editing = false;
let mode: "live" | "play" = "live";
let currentPage: Page = "live";
let recordingsCache: RecordingItem[] = [];
let snapshotsCache: SnapItem[] = [];
let currentRecName: string | null = null;
let isRecording = false;
let startedAt: number | null = null;
let lastBytes: number | null = null;
let lastBitT = 0;
let bitrate: number | null = null;
let profilesCache: CamProfile[] = [];
let currentUser: AuthUser | null = null;
let authMode: "login" | "register" = "login";
let registrationOpen = false;
let booted = false;
let mediaQuery = "";
const selectedPaths = new Set<string>();
let viewerKind: "video" | "image" = "video";
let viewerList: Array<RecordingItem | SnapItem> = [];
let viewerIndex = -1;
let viewerOffset = 0;

const dateOf = (p: string): string => { const m = p.match(/(\d{4}-\d{2}-\d{2})/); return m ? (m[1] as string) : ""; };
const timeOf = (p: string): string => {
  const m = p.match(/_(\d{2})-(\d{2})-(\d{2})/) ?? p.match(/(\d{2})[-:](\d{2})[-:](\d{2})/);
  return m ? `${m[1]}:${m[2]}` : "";
};
const minsOf = (p: string): number | null => {
  const m = p.match(/_(\d{2})-(\d{2})-(\d{2})/);
  return m ? (+(m[1] as string)) * 60 + (+(m[2] as string)) : null;
};
const matchesQuery = (it: RecordingItem | SnapItem): boolean =>
  !mediaQuery || `${it.path} ${timeOf(it.path)} ${fmt(it.size)}`.toLowerCase().includes(mediaQuery);
const filteredRecordings = (): RecordingItem[] => recordingsCache.filter(matchesQuery);
const filteredSnapshots = (): SnapItem[] => snapshotsCache.filter(matchesQuery);

// ---- routing ----------------------------------------------------------------
function pageFromHash(): Page {
  const h = location.hash.replace(/^#\/?/, "") as Page;
  return PAGES.includes(h) ? h : "home";
}

function showPage(name: string, push = true): void {
  let page = (PAGES as readonly string[]).includes(name) ? (name as Page) : "home";
  // Stop dashboard preview streams while off-page (saves an ffmpeg per camera).
  if (page !== "home") {
    document.querySelectorAll<HTMLImageElement>("#homeGrid img").forEach((im) => im.removeAttribute("src"));
  }
  if (page === "users" && currentUser?.role !== "admin") page = "settings";
  if (page === "sharing" && selected?.my_permission !== "owner") page = "live";
  currentPage = page;
  updateSelectionBar();
  document.querySelectorAll<HTMLElement>(".page").forEach((p) =>
    p.classList.toggle("active", p.id === "page-" + page));
  document.querySelectorAll<HTMLButtonElement>(".sideBtn").forEach((b) =>
    b.classList.toggle("active", b.dataset.page === page));
  if (push) history.pushState(null, "", "#/" + page);
  if (page === "home") renderDashboard();
  if (page === "snapshots") void loadSnapshots();
  if (page === "sharing") void loadShares();
  if (page === "system") void loadAudit();
  if (page === "cameras") renderCamCards();
}

document.querySelectorAll<HTMLButtonElement>(".sideBtn").forEach((btn) => {
  btn.onclick = (): void => showPage(btn.dataset.page ?? "live");
});
window.addEventListener("hashchange", () => showPage(pageFromHash(), false));

// ---- cameras ----------------------------------------------------------------
function camLabel(c: Cam): string {
  const who = c.owner_name ?? "unassigned";
  const role = c.my_permission === "owner" ? "owner" : c.my_permission;
  return `${c.name} (${who} · ${role})`;
}

async function legacyClaimable(): Promise<boolean> {
  if (currentUser?.role !== "admin") return false;
  if (cams.some((c) => c.path_prefix === "Records/Tapo C500")) return false;
  try {
    const s = await api<{ camera_ip: string }>("/api/settings");
    return !!s.camera_ip;
  } catch { return false; }
}

async function loadCameras(): Promise<void> {
  const r = await api<{ cameras: Cam[] }>("/api/cameras");
  cams = r.cameras;
  const sel = $<HTMLSelectElement>("camSwitch");
  const prev = selected?.id ?? Number(localStorage.getItem("tr_camera_id") || 0);
  sel.innerHTML = "";
  for (const c of cams) {
    const o = document.createElement("option");
    o.value = String(c.id);
    o.textContent = camLabel(c);
    sel.appendChild(o);
  }
  const claimShow = await legacyClaimable();
  document.querySelectorAll<HTMLElement>(".claimCamBtn").forEach((el) => el.classList.toggle("hidden", !claimShow));
  renderCamCards();
  renderDashboard();
  if (editing) return; // never clobber a form being filled in
  if (!cams.length) {
    const o = document.createElement("option");
    o.textContent = "No cameras yet — add one";
    o.value = "";
    sel.appendChild(o);
    selectCamera(null);
    return;
  }
  const keep = cams.find((c) => c.id === prev) ?? (cams[0] as Cam);
  sel.value = String(keep.id);
  if (!selected || selected.id !== keep.id) selectCamera(keep);
  else applyPerms();
}

function renderCamCards(): void {
  const wrap = $<HTMLDivElement>("camList");
  wrap.innerHTML = "";
  if (!cams.length) {
    wrap.innerHTML = '<p class="muted small">No cameras yet — use “+ Add camera”.</p>';
    return;
  }
  for (const c of cams) {
    const card = document.createElement("div");
    card.className = "camCard" + (selected && selected.id === c.id ? " sel" : "");
    card.innerHTML =
      `<span class="dot ${c.recording ? "on" : ""}"></span>` +
      `<span style="flex:1;min-width:180px"><b>${esc(c.name)}</b> · ${esc(c.my_permission)}` +
      `<br><span class="muted small">${esc(c.username || "—")} @ ${esc(c.ip || "—")} · owner ${esc(c.owner_name ?? "unassigned")}</span></span>`;
    const open = document.createElement("button");
    open.textContent = "Open live";
    open.onclick = (): void => { selectCamera(c); showPage("live"); };
    card.appendChild(open);
    const edit = document.createElement("button");
    edit.textContent = "Edit";
    edit.onclick = (): void => { selectCamera(c); showPage("cameras"); };
    card.appendChild(edit);
    if (c.my_permission === "owner") {
      const del = document.createElement("button");
      del.className = "danger";
      del.textContent = "Delete";
      del.onclick = async (): Promise<void> => {
        if (!confirm(`Delete camera "${c.name}"? Its recordings stay on disk.`)) return;
        try { await api(`/api/cameras/${c.id}`, { method: "DELETE" }); if (selected?.id === c.id) selected = null; await loadCameras(); }
        catch (err) { alert(errMsg(err)); }
      };
      card.appendChild(del);
    }
    wrap.appendChild(card);
  }
}

async function loadProfiles(): Promise<void> {
  try {
    const r = await api<{ profiles: CamProfile[] }>("/api/camera-profiles");
    profilesCache = r.profiles;
  } catch { profilesCache = []; }
  const sel = $<HTMLSelectElement>("f_profile");
  const cur = sel.value;
  sel.innerHTML = "";
  const manual = document.createElement("option");
  manual.value = "";
  manual.textContent = "Manual (custom settings)";
  sel.appendChild(manual);
  const mkGroup = (label: string, items: CamProfile[]): void => {
    if (!items.length) return;
    const g = document.createElement("optgroup");
    g.label = label;
    for (const p of items) {
      const o = document.createElement("option");
      o.value = p.id;
      o.textContent = p.name;
      g.appendChild(o);
    }
    sel.appendChild(g);
  };
  mkGroup("Built-in profiles", profilesCache.filter((p) => p.builtin));
  mkGroup("My profiles", profilesCache.filter((p) => !p.builtin));
  sel.value = cur || "";
  updateProfileUi();
}

function updateProfileUi(): void {
  const ref = inputVal("f_profile");
  const prof = profilesCache.find((p) => p.id === ref);
  $("profileHelp").textContent = prof ? prof.description : "Pick a profile to pre-fill sensible defaults — you only need the camera IP and its Camera Account password.";
  $<HTMLButtonElement>("delProfileBtn").classList.toggle("hidden", !(prof && !prof.builtin));
  const pw = $<HTMLInputElement>("f_pass");
  if (prof?.has_password && !pw.value) {
    pw.placeholder = "saved in this profile — leave blank to use it";
  } else if (!selected?.password_set && !editing) {
    pw.placeholder = "not set";
  }
}

function applyProfile(ref: string): void {
  const prof = profilesCache.find((p) => p.id === ref);
  updateProfileUi();
  if (!prof) return;
  $<HTMLInputElement>("f_port").value = String(prof.rtsp_port);
  $<HTMLSelectElement>("f_stream").value = prof.stream_path;
  if (prof.username) $<HTMLInputElement>("f_user").value = prof.username;
  $<HTMLInputElement>("f_relay").checked = prof.use_relay;
  $<HTMLSelectElement>("f_format").value = prof.format;
  $<HTMLInputElement>("f_seg").value = String(prof.segment_minutes);
  $<HTMLSelectElement>("f_audio").value = prof.include_audio ? "1" : "0";
  $<HTMLInputElement>("f_retdays").value = String(prof.retention_days);
  $<HTMLInputElement>("f_retgb").value = String(prof.retention_max_gb);
  updateProfileUi();
}

$<HTMLSelectElement>("f_profile").onchange = (): void => applyProfile(inputVal("f_profile"));

$<HTMLButtonElement>("saveProfileBtn").onclick = async (): Promise<void> => {
  const name = prompt("Profile name (e.g. \"Hallway C500\"):");
  if (!name || !name.trim()) return;
  const body = camBody();
  try {
    const r = await api<{ profile: CamProfile }>("/api/camera-profiles", jsonOpts("POST", { ...body, name: name.trim() }));
    await loadProfiles();
    $<HTMLSelectElement>("f_profile").value = r.profile.id;
    updateProfileUi();
    $("saveResult").innerHTML = '<span class="okmsg">Profile "' + esc(r.profile.name) + '" saved.</span>';
  } catch (err) {
    $("saveResult").innerHTML = '<span class="err">' + esc(errMsg(err)) + "</span>";
  }
};

$<HTMLButtonElement>("delProfileBtn").onclick = async (): Promise<void> => {
  const ref = inputVal("f_profile");
  if (!ref.startsWith("custom:")) return;
  if (!confirm("Delete this profile?")) return;
  try {
    await api("/api/camera-profiles/" + ref.slice("custom:".length), { method: "DELETE" });
    await loadProfiles();
  } catch (err) { alert(errMsg(err)); }
};

function fillForm(c: Cam | null): void {
  $<HTMLInputElement>("f_name").value = c?.name ?? "";
  $<HTMLInputElement>("f_ip").value = c?.ip ?? "";
  $<HTMLInputElement>("f_port").value = String(c?.rtsp_port ?? 554);
  $<HTMLSelectElement>("f_stream").value = c?.stream_path ?? "/stream1";
  $<HTMLInputElement>("f_user").value = c?.username ?? "";
  $<HTMLInputElement>("f_pass").value = "";
  $<HTMLInputElement>("f_pass").placeholder = c?.password_set ? "•••••••• saved — leave blank to keep" : "not set";
  $<HTMLInputElement>("f_relay").checked = c ? c.use_relay : true;
  $<HTMLSelectElement>("f_format").value = c?.format ?? "mp4";
  $<HTMLInputElement>("f_seg").value = String(c?.segment_minutes ?? 10);
  $<HTMLSelectElement>("f_audio").value = (c ? c.include_audio : true) ? "1" : "0";
  $<HTMLInputElement>("f_retdays").value = String(c?.retention_days ?? 0);
  $<HTMLInputElement>("f_retgb").value = String(c?.retention_max_gb ?? 0);
  $("testResult").textContent = "";
  $("saveResult").textContent = "";
  $("camEditorTitle").textContent = c ? "Camera settings" : "Add camera";
  $<HTMLSelectElement>("f_profile").value = "";
  updateProfileUi();
}

function selectCamera(c: Cam | null): void {
  selectedPaths.clear();
  closeViewer();
  selected = c;
  editing = false;
  if (c) localStorage.setItem("tr_camera_id", String(c.id));
  fillForm(c);
  $("hudCam").textContent = c ? c.name : "—";
  $("hdrCam").textContent = c ? c.name : "No camera";
  $("stageTitle").textContent = c ? c.name : "Camera";
  $("shareCamName").textContent = c ? c.name : "this camera";
  $("sysOwner").textContent = c ? (c.owner_name ?? "unassigned") : "—";
  $("sysCam").textContent = c ? `${c.username || "—"} @ ${c.ip || "—"}` : "—";
  $<HTMLSelectElement>("camSwitch").value = c ? String(c.id) : "";
  $("camModeHint").textContent = c ? `Your access: ${c.my_permission}` : "Select a camera, or add one with “+ Add camera”.";
  if (c) $("navSharing").classList.toggle("hidden", c.my_permission !== "owner");
  if (currentPage === "sharing" && c?.my_permission !== "owner") showPage("live", false);
  setPreview();
  applyPerms();
  renderCamCards();
  renderDashboard();
  void loadRecordings();
  if (currentPage === "snapshots") void loadSnapshots();
  if (currentPage === "sharing") void loadShares();
  void pollCamera();
}

function enterCreateMode(): void {
  editing = true;
  selected = null;
  fillForm(null);
  const c500 = profilesCache.find((p) => p.id === "builtin:tapoc500");
  if (c500) {
    $<HTMLSelectElement>("f_profile").value = c500.id;
    applyProfile(c500.id);
  }
  $("camModeHint").textContent = "New camera — fill in the details and press “Save camera”.";
  showPage("cameras");
  applyPerms();
}

function camBody(): Record<string, unknown> {
  return {
    name: inputVal("f_name").trim(),
    ip: inputVal("f_ip").trim(),
    rtsp_port: +inputVal("f_port") || 554,
    stream_path: inputVal("f_stream"),
    username: inputVal("f_user"),
    password: inputVal("f_pass"),
    use_relay: isChecked("f_relay"),
    format: inputVal("f_format"),
    segment_minutes: +inputVal("f_seg") || 10,
    include_audio: inputVal("f_audio") === "1",
    retention_days: +inputVal("f_retdays") || 0,
    retention_max_gb: +inputVal("f_retgb") || 0,
    profile_id: inputVal("f_profile"),
  };
}

function updatePtzVisibility(): void {
  const show = mode === "live" && can(selected?.my_permission, "manage");
  $("ptzPad").classList.toggle("hidden", !show);
}

function applyPerms(): void {
  const perm = selected?.my_permission ?? null;
  const hasCam = !!selected;
  const canRecord = can(perm, "record");
  const canManage = can(perm, "manage");
  $<HTMLButtonElement>("startBtn").disabled = !hasCam || !canRecord || !selected?.ip;
  $<HTMLButtonElement>("snapBtn").disabled = !hasCam;
  for (const id of ["f_name", "f_ip", "f_port", "f_stream", "f_user", "f_pass", "f_relay", "f_profile"]) {
    $<HTMLInputElement | HTMLSelectElement>(id).disabled = !(editing || canManage);
  }
  $<HTMLButtonElement>("saveProfileBtn").disabled = !(editing || canManage);
  $<HTMLButtonElement>("saveCamBtn").disabled = !(editing || canManage);
  $<HTMLButtonElement>("testBtn").disabled = !hasCam || !canManage;
  $<HTMLButtonElement>("delCamBtn").classList.toggle("hidden", !hasCam || perm !== "owner");
  $<HTMLButtonElement>("delCamBtn").disabled = perm !== "owner";
  for (const id of ["f_format", "f_seg", "f_audio", "f_retdays", "f_retgb"]) {
    $<HTMLInputElement | HTMLSelectElement>(id).disabled = !canRecord || editing;
  }
  $<HTMLButtonElement>("saveRecBtn").disabled = !canRecord || editing;
  $("recPermHint").classList.toggle("hidden", canRecord || !hasCam);
  $("recPermHint").textContent = canRecord ? "" : "Recording settings need record access — ask the camera owner.";
  $("navSharing").classList.toggle("hidden", perm !== "owner");
  updatePtzVisibility();
}

$<HTMLSelectElement>("camSwitch").onchange = (): void => {
  const c = cams.find((x) => String(x.id) === inputVal("camSwitch"));
  if (c) selectCamera(c);
};
$<HTMLButtonElement>("newCamBtn").onclick = enterCreateMode;
$<HTMLButtonElement>("addCamBtn2").onclick = enterCreateMode;

$<HTMLFormElement>("settingsForm").onsubmit = async (e: Event): Promise<void> => {
  e.preventDefault();
  $("saveResult").textContent = "Saving…";
  try {
    if (editing) {
      const r = await api<{ camera: Cam; warning?: string | null }>("/api/cameras", jsonOpts("POST", camBody()));
      $("saveResult").innerHTML = '<span class="okmsg">Camera created. Run “Test connection” next.</span>';
      if (r.warning) $("saveResult").innerHTML += '<br><span class="err">' + esc(r.warning) + "</span>";
      await loadCameras();
      const nc = cams.find((c) => c.id === r.camera.id);
      if (nc) selectCamera(nc);
    } else if (selected) {
      const r = await api<{ camera: Cam }>(`/api/cameras/${selected.id}`, jsonOpts("PUT", camBody()));
      $("saveResult").innerHTML = '<span class="okmsg">Saved. Credentials changed → run “Test connection”.</span>';
      selected = r.camera;
      await loadCameras();
      const nc = cams.find((c) => c.id === r.camera.id);
      if (nc) selectCamera(nc);
    }
  } catch (err) {
    $("saveResult").innerHTML = '<span class="err">' + esc(errMsg(err)) + "</span>";
  }
};

$<HTMLButtonElement>("saveRecBtn").onclick = async (): Promise<void> => {
  if (!selected) return;
  try {
    const r = await api<{ camera: Cam }>(`/api/cameras/${selected.id}/recording-settings`, jsonOpts("POST", {
      format: inputVal("f_format"),
      segment_minutes: +inputVal("f_seg") || 10,
      include_audio: inputVal("f_audio") === "1",
      retention_days: +inputVal("f_retdays") || 0,
      retention_max_gb: +inputVal("f_retgb") || 0,
    }));
    selected = r.camera;
    $("saveResult").innerHTML = '<span class="okmsg">Recording settings saved (apply from next recording start).</span>';
    renderTimeline();
  } catch (err) {
    $("saveResult").innerHTML = '<span class="err">' + esc(errMsg(err)) + "</span>";
  }
};

$<HTMLButtonElement>("testBtn").onclick = async (): Promise<void> => {
  if (!selected) return;
  $("testResult").textContent = "Testing (ffprobe, up to 20s)…";
  try {
    const r = await api<{ ok: boolean; streams?: string[]; error?: string }>(
      `/api/cameras/${selected.id}/test`, { method: "POST" });
    $("testResult").innerHTML = r.ok
      ? '<span class="okmsg">OK: ' + esc((r.streams || []).join(", ") || "stream found") + "</span>"
      : '<span class="err">Failed: ' + esc(r.error || "unknown") + "</span>";
    await loadCameras();
  } catch (err) {
    $("testResult").textContent = errMsg(err);
  }
};

$<HTMLButtonElement>("delCamBtn").onclick = async (): Promise<void> => {
  if (!selected) return;
  if (!confirm(`Delete camera "${selected.name}"? Its recordings stay on disk.`)) return;
  try {
    await api(`/api/cameras/${selected.id}`, { method: "DELETE" });
    selected = null;
    await loadCameras();
  } catch (err) {
    $("saveResult").innerHTML = '<span class="err">' + esc(errMsg(err)) + "</span>";
  }
};

async function claimLegacy(): Promise<void> {
  if (!confirm("Adopt the camera from the old single-camera setup under your account? Its recordings stay in place.")) return;
  try {
    await api("/api/cameras/claim-legacy", { method: "POST" });
    await loadCameras();
  } catch (err) { alert(errMsg(err)); }
}
document.querySelectorAll<HTMLButtonElement>(".claimCamBtn").forEach((b) => {
  b.onclick = (): void => { void claimLegacy(); };
});

// ---- home dashboard ---------------------------------------------------------
function renderDashboard(): void {
  $("dashCams").textContent = String(cams.length);
  $("dashRec").textContent = cams.filter((c) => c.recording).length + " / " + cams.length;
  const g = $<HTMLDivElement>("homeGrid");
  g.innerHTML = "";
  $("homeEmpty").classList.toggle("hidden", cams.length > 0);
  const live = currentPage === "home";
  for (const c of cams) {
    const card = document.createElement("div");
    card.className = "recCard";
    card.innerHTML =
      (live ? `<img src="/api/cameras/${c.id}/preview.mjpg" alt="">` : `<img alt="">`) +
      `<div class="meta"><b>${esc(c.name)}</b> · ${esc(c.my_permission)}${c.recording ? " · ● REC" : ""}` +
      `<br><span>${esc(c.owner_name ?? "unassigned")} @ ${esc(c.ip || "—")}</span></div>` +
      `<div class="acts"><button data-act="open">Open live</button></div>`;
    const openBtn = card.querySelector<HTMLButtonElement>('[data-act="open"]');
    if (openBtn) {
      openBtn.onclick = (e: MouseEvent): void => { e.stopPropagation(); selectCamera(c); showPage("live"); };
    }
    card.onclick = (): void => { selectCamera(c); showPage("live"); };
    g.appendChild(card);
  }
}

// ---- stage -----------------------------------------------------------------
function setMode(m: "live" | "play"): void {
  mode = m;
  $("preview").classList.toggle("hidden", m !== "live");
  $("player").classList.toggle("hidden", m !== "play");
  $("liveBadge").classList.toggle("hidden", m !== "live");
  $("modeLive").classList.toggle("active", m === "live");
  $("modePlay").classList.toggle("active", m === "play");
  $("reloadPreview").classList.toggle("hidden", m !== "live");
  $("previewFull").classList.toggle("hidden", m !== "live");
  $("backLiveBtn").classList.toggle("hidden", m !== "play");
  $("recBadge").classList.toggle("hidden", m !== "live" || !isRecording);
  updatePtzVisibility();
}

// PTZ pad: hold to move (re-sends every 800 ms), release sends Stop.
// The server also has a 4 s watchdog Stop, so a stuck button can't run away.
let ptzTimer: number | undefined;
async function ptzSend(dir: string): Promise<void> {
  if (!selected) return;
  try { await api(`/api/cameras/${selected.id}/ptz/move`, jsonOpts("POST", { direction: dir, speed: 0.6 })); }
  catch { /* watchdog on the server still stops the camera */ }
}
async function ptzStopSend(): Promise<void> {
  if (!selected) return;
  try { await api(`/api/cameras/${selected.id}/ptz/stop`, { method: "POST" }); } catch { /* watchdog stops anyway */ }
}
document.querySelectorAll<HTMLButtonElement>(".ptzBtn[data-dir]").forEach((btn) => {
  const dir = btn.dataset.dir ?? "";
  btn.addEventListener("pointerdown", (e: Event) => {
    e.preventDefault();
    void ptzSend(dir);
    if (dir !== "home") {
      window.clearInterval(ptzTimer);
      ptzTimer = window.setInterval(() => { void ptzSend(dir); }, 800);
    }
  });
  const stop = (): void => {
    window.clearInterval(ptzTimer);
    if (dir !== "home") void ptzStopSend();
  };
  btn.addEventListener("pointerup", stop);
  btn.addEventListener("pointercancel", stop);
  btn.addEventListener("pointerleave", stop);
  btn.addEventListener("contextmenu", (e: Event) => e.preventDefault());
});

function setPreview(): void {
  if (!selected) { $<HTMLImageElement>("preview").removeAttribute("src"); return; }
  $<HTMLImageElement>("preview").src = `/api/cameras/${selected.id}/preview.mjpg?t=${Date.now()}`;
  $<HTMLAnchorElement>("previewFull").href = location.origin + `/preview-full?cam=${selected.id}`;
}

function openViewer(kind: "video" | "image", index: number, offset = 0): void {
  viewerKind = kind;
  viewerList = kind === "image" ? [...filteredSnapshots()] : [...filteredRecordings()];
  viewerIndex = index;
  viewerOffset = offset;
  if (!viewerList[viewerIndex]) return;
  $("assetViewer").classList.remove("hidden");
  document.body.style.overflow = "hidden";
  updateViewer();
}

function closeViewer(): void {
  const v = $<HTMLVideoElement>("viewerPlayer");
  v.pause();
  v.removeAttribute("src");
  v.load();
  viewerIndex = -1;
  $("assetViewer").classList.add("hidden");
  document.body.style.overflow = "";
}

function updateViewer(): void {
  const item = viewerList[viewerIndex];
  if (!item) { closeViewer(); return; }
  const isVideo = viewerKind === "video";
  const player = $<HTMLVideoElement>("viewerPlayer");
  const img = $<HTMLImageElement>("viewerImg");
  player.classList.toggle("hidden", !isVideo);
  img.classList.toggle("hidden", isVideo);
  if (isVideo) {
    const url = "/play/" + encodeURI(item.path);
    if (player.dataset.path !== item.path) {
      player.dataset.path = item.path;
      player.onloadedmetadata = (): void => {
        if (viewerOffset > 0) { try { player.currentTime = viewerOffset; } catch { /* not ready */ } }
      };
      player.src = url;
      player.load();
    }
    void player.play().catch(() => undefined);
  } else {
    player.pause();
    img.src = "/play/" + encodeURI(item.path);
  }
  const dl = $<HTMLAnchorElement>("viewerDownload");
  dl.href = "/play/" + encodeURI(item.path) + "?download=1";
  $<HTMLButtonElement>("viewerDelete").classList.toggle("hidden", !can(selected?.my_permission, "manage"));
  $<HTMLButtonElement>("viewerPrev").toggleAttribute("disabled", viewerIndex <= 0);
  $<HTMLButtonElement>("viewerNext").toggleAttribute("disabled", viewerIndex >= viewerList.length - 1);
  $("viewerTitle").textContent = `${dateOf(item.path)} ${timeOf(item.path)}`;
  $("viewerSub").textContent = `${selected?.name ?? "Camera"} · ${isVideo ? "Video" : "Snapshot"} · ${viewerIndex + 1} of ${viewerList.length}`;
  const dlRows: Array<[string, string]> = [
    ["Type", isVideo ? "Video recording" : "Snapshot (JPEG)"],
    ["Date", dateOf(item.path)],
    ["Time", timeOf(item.path)],
    ["Size", fmt(item.size)],
    ["Camera", selected?.name ?? "—"],
    ["Modified", new Date(item.mtime * 1000).toLocaleString()],
  ];
  $<HTMLDListElement>("viewerDetailsList").innerHTML =
    dlRows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("");
  $("viewerPath").textContent = item.path;
}

function stepViewer(delta: number): void {
  const next = viewerIndex + delta;
  if (next < 0 || next >= viewerList.length) return;
  viewerIndex = next;
  viewerOffset = 0;
  updateViewer();
}

$<HTMLButtonElement>("viewerClose").onclick = closeViewer;
$<HTMLButtonElement>("viewerPrev").onclick = (): void => stepViewer(-1);
$<HTMLButtonElement>("viewerNext").onclick = (): void => stepViewer(1);
$<HTMLButtonElement>("viewerDelete").onclick = async (): Promise<void> => {
  const item = viewerList[viewerIndex];
  if (!item) return;
  if (!confirm("Delete " + item.path + "?")) return;
  try {
    await api("/api/recordings/" + encodeURI(item.path), { method: "DELETE" });
    selectedPaths.delete(item.path);
    if (viewerKind === "image") await loadSnapshots(); else await loadRecordings();
    viewerList = viewerKind === "image" ? [...filteredSnapshots()] : [...filteredRecordings()];
    if (!viewerList.length) { closeViewer(); return; }
    viewerIndex = Math.min(viewerIndex, viewerList.length - 1);
    viewerOffset = 0;
    updateViewer();
    updateSelectionBar();
  } catch (err) { alert(errMsg(err)); }
};
window.addEventListener("keydown", (e: KeyboardEvent) => {
  if ($("assetViewer").classList.contains("hidden")) return;
  if (e.key === "Escape") closeViewer();
  else if (e.key === "ArrowLeft") stepViewer(-1);
  else if (e.key === "ArrowRight") stepViewer(1);
});

// Selection (Immich-style multi-select with floating action bar)
function updateSelectionBar(): void {
  const bar = $("selectionBar");
  const n = selectedPaths.size;
  bar.classList.toggle("hidden", !(n > 0 && (currentPage === "playback" || currentPage === "snapshots")));
  $("selectionCount").textContent = n + " selected";
  $<HTMLButtonElement>("selDelete").disabled = !can(selected?.my_permission, "manage");
}

function toggleSelected(path: string, card: HTMLElement): void {
  if (selectedPaths.has(path)) selectedPaths.delete(path);
  else selectedPaths.add(path);
  card.classList.toggle("is-selected", selectedPaths.has(path));
  const btn = card.querySelector<HTMLButtonElement>('[data-act="select"]');
  if (btn) btn.textContent = selectedPaths.has(path) ? "✓" : "";
  updateSelectionBar();
}

$<HTMLButtonElement>("selClear").onclick = (): void => {
  selectedPaths.clear();
  renderGrid();
  void loadSnapshots();
  updateSelectionBar();
};
$<HTMLButtonElement>("selDownload").onclick = async (): Promise<void> => {
  for (const path of selectedPaths) {
    const a = document.createElement("a");
    a.href = "/play/" + encodeURI(path) + "?download=1";
    a.download = path.split("/").pop() ?? "";
    document.body.appendChild(a);
    a.click();
    a.remove();
    await new Promise((r) => setTimeout(r, 300));
  }
};
$<HTMLButtonElement>("selDelete").onclick = async (): Promise<void> => {
  const paths = [...selectedPaths];
  if (!paths.length || !confirm(`Delete ${paths.length} item(s)?`)) return;
  let failed = 0;
  for (const path of paths) {
    try {
      await api("/api/recordings/" + encodeURI(path), { method: "DELETE" });
      selectedPaths.delete(path);
    } catch { failed++; }
  }
  if (currentPage === "snapshots") await loadSnapshots(); else await loadRecordings();
  updateSelectionBar();
  if (failed) alert(failed + " item(s) could not be deleted.");
};

function playRec(item: RecordingItem, offset: number): void {
  const list = filteredRecordings();
  const idx = list.findIndex((x) => x.path === item.path);
  if (idx >= 0) openViewer("video", idx, offset);
  else { viewerList = [item]; viewerIndex = 0; viewerKind = "video"; viewerOffset = offset; $("assetViewer").classList.remove("hidden"); document.body.style.overflow = "hidden"; updateViewer(); }
}


$<HTMLButtonElement>("startBtn").onclick = async (): Promise<void> => {
  if (!selected) return;
  try { await api(`/api/cameras/${selected.id}/record/start`, { method: "POST" }); void pollCamera(); }
  catch (e) { alert(errMsg(e)); }
};
$<HTMLButtonElement>("stopBtn").onclick = async (): Promise<void> => {
  if (!selected) return;
  try { await api(`/api/cameras/${selected.id}/record/stop`, { method: "POST" }); }
  catch (e) { alert(errMsg(e)); }
  void pollCamera();
  void loadRecordings();
};

async function takeSnapshot(): Promise<void> {
  if (!selected) return;
  const buttons = [$<HTMLButtonElement>("snapBtn"), $<HTMLButtonElement>("snapBtn2")];
  buttons.forEach((b) => { b.disabled = true; });
  try {
    const r = await api<{ path: string }>(`/api/cameras/${selected.id}/snapshot`, { method: "POST" });
    const a = $<HTMLAnchorElement>("snapLink");
    a.href = "/play/" + encodeURI(r.path);
    a.textContent = "📸 " + (r.path.split("/").pop() ?? "snapshot") + " (view)";
    a.classList.remove("hidden");
    if (currentPage === "snapshots") await loadSnapshots();
  } catch (err) { alert(errMsg(err)); }
  finally { buttons.forEach((b) => { b.disabled = false; }); }
}
$<HTMLButtonElement>("snapBtn").onclick = (): void => { void takeSnapshot(); };
$<HTMLButtonElement>("snapBtn2").onclick = (): void => { void takeSnapshot(); };

$<HTMLButtonElement>("modeLive").onclick = (): void => {
  if (mode !== "live") { $<HTMLVideoElement>("player").pause(); setMode("live"); setPreview(); }
};
$<HTMLButtonElement>("modePlay").onclick = (): void => {
  if (recordingsCache.length) playRec(recordingsCache[0]!, 0);
};
$<HTMLButtonElement>("backLiveBtn").onclick = (): void => {
  const v = $<HTMLVideoElement>("player");
  v.pause(); v.removeAttribute("src"); v.load();
  setMode("live"); setPreview();
};
$<HTMLButtonElement>("reloadPreview").onclick = setPreview;

// ---- playback ----------------------------------------------------------------
function renderTimeline(): void {
  const tl = $<HTMLDivElement>("timeline");
  tl.innerHTML = "";
  const day = inputVal("datePick");
  const items = filteredRecordings().filter((it) => dateOf(it.path) === day);
  if (!items.length) {
    tl.innerHTML = '<div class="empty">No recordings on ' + esc(day || "this day") + "</div>";
    return;
  }
  const segDur = (selected?.segment_minutes || 10) * 60;
  for (const it of items) {
    const mins = minsOf(it.path);
    if (mins === null) continue;
    const b = document.createElement("button");
    b.className = "seg" + (currentRecName && it.name === currentRecName ? " live" : "");
    b.style.left = (mins / 1440) * 100 + "%";
    b.style.width = Math.max((segDur / 86400) * 100, 0.4) + "%";
    b.title = timeOf(it.path) + " · " + fmt(it.size) + " — click to play from here";
    b.onclick = (e: MouseEvent): void => {
      const frac = Math.min(1, Math.max(0, (e.offsetX || 0) / (b.clientWidth || 1)));
      playRec(it, frac * segDur);
    };
    tl.appendChild(b);
  }
}

function renderGrid(): void {
  const g = $<HTMLDivElement>("recGrid");
  g.innerHTML = "";
  const items = filteredRecordings();
  $("recCount").textContent = mediaQuery
    ? `(${items.length} of ${recordingsCache.length})`
    : "(" + recordingsCache.length + ")";
  $<HTMLButtonElement>("modePlay").disabled = !recordingsCache.length;
  if (!recordingsCache.length) {
    g.innerHTML = '<p class="muted small">No recordings for this camera yet.</p>';
    return;
  }
  if (!items.length) {
    g.innerHTML = '<p class="muted small">No recordings match your search.</p>';
    return;
  }
  let lastDate: string | null = null;
  for (const it of items) {
    const d = dateOf(it.path);
    if (d && d !== lastDate) {
      lastDate = d;
      const h = document.createElement("div");
      h.className = "dateHead";
      h.textContent = d;
      g.appendChild(h);
    }
    const card = document.createElement("div");
    card.className = "recCard" + (selectedPaths.has(it.path) ? " is-selected" : "");
    card.innerHTML =
      `<div class="thumbWrap"><img loading="lazy" src="/thumb/${encodeURI(it.path)}" alt="">` +
      `<button type="button" class="selectCheck" data-act="select" aria-label="Select recording">${selectedPaths.has(it.path) ? "✓" : ""}</button>` +
      `<button type="button" class="playOverlay" data-act="play" aria-label="Play recording at ${esc(timeOf(it.path))}"><span class="playChip">▶ Play</span></button>` +
      `<span class="tileMeta">${esc(timeOf(it.path))}</span><span class="durationBadge">${esc(fmt(it.size))}</span></div>`;
    card.onclick = (): void => playRec(it, 0);
    const selBtn = card.querySelector<HTMLButtonElement>('[data-act="select"]');
    if (selBtn) {
      selBtn.onclick = (e: MouseEvent): void => { e.stopPropagation(); toggleSelected(it.path, card); };
    }
    const playBtn = card.querySelector<HTMLButtonElement>('[data-act="play"]');
    if (playBtn) {
      playBtn.onclick = (e: MouseEvent): void => { e.stopPropagation(); playRec(it, 0); };
    }
    g.appendChild(card);
  }
}

async function loadRecordings(): Promise<void> {
  if (!selected) { recordingsCache = []; renderTimeline(); renderGrid(); return; }
  const d = await api<{ items: RecordingItem[] }>(`/api/recordings?camera_id=${selected.id}`);
  recordingsCache = d.items || [];
  if (!inputVal("datePick") && recordingsCache.length) {
    const latest = dateOf(recordingsCache[0]!.path);
    if (latest) $<HTMLInputElement>("datePick").value = latest;
  }
  for (const path of [...selectedPaths]) {
    if (!recordingsCache.some((it) => it.path === path)) selectedPaths.delete(path);
  }
  updateSelectionBar();
  renderTimeline();
  renderGrid();
  $("dashRecs").textContent = recordingsCache.length + " files";
}

// ---- snapshots page ----------------------------------------------------------
async function loadSnapshots(): Promise<void> {
  const g = $<HTMLDivElement>("snapGrid");
  if (!selected) {
    snapshotsCache = [];
    $("snapCount").textContent = "";
    g.innerHTML = '<p class="muted small">Select a camera first.</p>';
    return;
  }
  try {
    const d = await api<{ items: SnapItem[] }>(`/api/cameras/${selected.id}/snapshots`);
    snapshotsCache = d.items || [];
  } catch (e) {
    g.innerHTML = '<p class="muted small">Could not load snapshots: ' + esc(errMsg(e)) + "</p>";
    return;
  }
  const items = filteredSnapshots();
  $("snapCount").textContent = mediaQuery ? `(${items.length} of ${snapshotsCache.length})` : "(" + snapshotsCache.length + ")";
  g.innerHTML = "";
  if (!snapshotsCache.length) {
    g.innerHTML = '<p class="muted small">No snapshots yet — press “Take snapshot”.</p>';
    return;
  }
  if (!items.length) {
    g.innerHTML = '<p class="muted small">No snapshots match your search.</p>';
    return;
  }
  let lastDate: string | null = null;
  for (const it of items) {
    const idx = items.indexOf(it);
    const d = dateOf(it.path);
    if (d && d !== lastDate) {
      lastDate = d;
      const h = document.createElement("div");
      h.className = "dateHead";
      h.textContent = d;
      g.appendChild(h);
    }
    const card = document.createElement("div");
    card.className = "recCard" + (selectedPaths.has(it.path) ? " is-selected" : "");
    card.innerHTML =
      `<div class="thumbWrap"><img loading="lazy" src="/play/${encodeURI(it.path)}" alt="">` +
      `<button type="button" class="selectCheck" data-act="select" aria-label="Select snapshot">${selectedPaths.has(it.path) ? "✓" : ""}</button>` +
      `<button type="button" class="playOverlay" data-act="view" aria-label="View snapshot at ${esc(timeOf(it.path))}"><span class="playChip">⤢ View</span></button>` +
      `<span class="tileMeta">${esc(timeOf(it.path))}</span><span class="durationBadge">${esc(fmt(it.size))}</span></div>`;
    card.onclick = (): void => openViewer("image", idx);
    const selBtn = card.querySelector<HTMLButtonElement>('[data-act="select"]');
    if (selBtn) {
      selBtn.onclick = (e: MouseEvent): void => { e.stopPropagation(); toggleSelected(it.path, card); };
    }
    const viewBtn = card.querySelector<HTMLButtonElement>('[data-act="view"]');
    if (viewBtn) {
      viewBtn.onclick = (e: MouseEvent): void => { e.stopPropagation(); openViewer("image", idx); };
    }
    g.appendChild(card);
  }
}

$<HTMLButtonElement>("refreshSnaps").onclick = (): void => { void loadSnapshots(); };
$<HTMLButtonElement>("refreshRecs").onclick = (): void => { void loadRecordings(); };
$<HTMLInputElement>("datePick").onchange = renderTimeline;

$<HTMLInputElement>("mediaSearch").addEventListener("input", () => {
  mediaQuery = $<HTMLInputElement>("mediaSearch").value.trim().toLowerCase();
  if (currentPage === "snapshots") { void loadSnapshots(); return; }
  if (currentPage !== "playback") showPage("playback");
  renderTimeline();
  renderGrid();
});

function applyZoom(px: number): void {
  document.documentElement.style.setProperty("--thumb-min", px + "px");
  $<HTMLInputElement>("zoomRange").value = String(px);
}
$<HTMLInputElement>("zoomRange").addEventListener("input", () => {
  const px = +inputVal("zoomRange") || 210;
  applyZoom(px);
  try { localStorage.setItem("tr_thumb_min", String(px)); } catch { /* private mode */ }
});

// ---- sharing -----------------------------------------------------------------
async function loadShares(): Promise<void> {
  if (!selected) return;
  const id = selected.id;
  try {
    const [sh, users] = await Promise.all([
      api<{ shares: ShareRow[] }>(`/api/cameras/${id}/shares`),
      api<{ users: PubUser[] }>("/api/users/public"),
    ]);
    if (!selected || selected.id !== id) return;
    const list = $<HTMLDivElement>("shareList");
    list.innerHTML = "";
    if (!sh.shares.length) list.innerHTML = '<p class="muted small">Not shared with anyone.</p>';
    for (const s of sh.shares) {
      const row = document.createElement("div");
      row.className = "shareRow";
      row.innerHTML = `<span><b>${esc(s.username)}</b> · ${esc(s.permission)}</span>`;
      const b = document.createElement("button");
      b.textContent = "Revoke";
      b.onclick = async (): Promise<void> => {
        try { await api(`/api/cameras/${id}/shares/${s.user_id}`, { method: "DELETE" }); void loadShares(); }
        catch (err) { $("shareMsg").innerHTML = '<span class="err">' + esc(errMsg(err)) + "</span>"; }
      };
      row.appendChild(b);
      list.appendChild(row);
    }
    const others = users.users.filter((u) => u.id !== selected?.owner_id);
    for (const sel of [$<HTMLSelectElement>("shareUserSel"), $<HTMLSelectElement>("xferUserSel")]) {
      sel.innerHTML = "";
      for (const u of others) {
        const o = document.createElement("option");
        o.value = String(u.id);
        o.textContent = u.username;
        sel.appendChild(o);
      }
    }
    if (!others.length) $("shareMsg").textContent = "No other users yet.";
  } catch (err) {
    $("shareMsg").innerHTML = '<span class="err">' + esc(errMsg(err)) + "</span>";
  }
}

$<HTMLButtonElement>("shareGrantBtn").onclick = async (): Promise<void> => {
  if (!selected) return;
  const uid = +inputVal("shareUserSel");
  if (!uid) return;
  try {
    await api(`/api/cameras/${selected.id}/shares`, jsonOpts("POST",
      { user_id: uid, permission: inputVal("sharePermSel") }));
    $("shareMsg").innerHTML = '<span class="okmsg">Access granted.</span>';
    void loadShares();
  } catch (err) { $("shareMsg").innerHTML = '<span class="err">' + esc(errMsg(err)) + "</span>"; }
};

$<HTMLButtonElement>("xferBtn").onclick = async (): Promise<void> => {
  if (!selected) return;
  const uid = +inputVal("xferUserSel");
  if (!uid || !confirm("Transfer ownership of this camera?")) return;
  try {
    await api(`/api/cameras/${selected.id}/transfer`, jsonOpts("POST",
      { owner_id: uid, keep_share: isChecked("xferKeep") }));
    $("shareMsg").innerHTML = '<span class="okmsg">Ownership transferred.</span>';
    await loadCameras();
  } catch (err) { $("shareMsg").innerHTML = '<span class="err">' + esc(errMsg(err)) + "</span>"; }
};

// ---- status polling ------------------------------------------------------------
async function pollCamera(): Promise<void> {
  if (!selected) return;
  const id = selected.id;
  try {
    const s = await api<CamStatus>(`/api/cameras/${id}/status`);
    if (!selected || selected.id !== id) return;
    const r = s.recorder;
    isRecording = !!r.recording;
    startedAt = r.started_at;
    const wasCurrent = currentRecName;
    currentRecName = r.current_file;
    $("srcDot").className = "dot " + (s.source_connected ? "ok" : "");
    $("recPill").classList.toggle("hidden", !r.recording);
    if (mode === "live") $("recBadge").classList.toggle("hidden", !r.recording);
    $("startBtn").classList.toggle("hidden", r.recording);
    $("stopBtn").classList.toggle("hidden", !r.recording);
    applyPerms();
    if (r.recording) {
      $("recInfo").textContent = "Recording: " + (r.current_file || "starting…") +
        " · since " + new Date((r.started_at ?? 0) * 1000).toLocaleTimeString() +
        (r.last_error ? " · " + r.last_error : "");
    } else if (selected) {
      $("recInfo").textContent = can(selected.my_permission, "record")
        ? "Ready — press Record to start saving to disk."
        : "View-only — ask the owner for record access.";
    }
    const log = [...(r.log_tail || []), r.last_error].filter(Boolean);
    $("recLog").classList.toggle("hidden", !log.length);
    $("recLog").textContent = log.join(String.fromCharCode(10));
    $("hdrStatus").textContent = s.source_connected ? "● camera connected" : "○ no live source";
    $("sysSource").textContent = s.source_connected ? "● Connected" : "○ No source";
    $("sysRecState").textContent = r.recording ? "● Recording" : "Stopped";
    $("sysErr").textContent = r.last_error || "—";
    if (typeof s.bytes_recv === "number" && s.bytes_recv > 0) {
      const now = Date.now();
      if (lastBytes !== null && now - lastBitT >= 3000) {
        const rate = (s.bytes_recv - lastBytes) / ((now - lastBitT) / 1000);
        bitrate = bitrate ? bitrate * 0.6 + rate * 0.4 : rate;
        $("sysBitrate").textContent = ((bitrate * 8) / 1e6).toFixed(2) + " Mbps";
      }
      if (lastBytes === null || now - lastBitT >= 3000) { lastBytes = s.bytes_recv; lastBitT = now; }
    }
    if (currentRecName && currentRecName !== wasCurrent) renderTimeline();
  } catch (e) {
    $("hdrStatus").textContent = "status error: " + errMsg(e);
  }
}

async function pollGlobalDisk(): Promise<void> {
  // Disk totals live on the admin-only legacy /api/status (recording count
  // is per-camera above). Best-effort: silently skip for non-admins.
  try {
    const s = await api<{ disk: { total: number; free: number; used_percent: number } }>("/api/status");
    $<HTMLDivElement>("diskBar").style.width = (s.disk.used_percent || 0) + "%";
    $("diskInfo").textContent = fmt(s.disk.free) + " free of " + fmt(s.disk.total) + " (" + (s.disk.used_percent || 0) + "% used)";
    $("dashDisk").textContent = fmt(s.disk.free) + " free";
  } catch { /* not an admin: leave disk tile dashed */ }
}

// ---- system: audit -------------------------------------------------------------
async function loadAudit(): Promise<void> {
  const wrap = $("auditWrap");
  if (currentUser?.role !== "admin") { wrap.classList.add("hidden"); return; }
  wrap.classList.remove("hidden");
  try {
    const r = await api<{ audit: AuditRow[] }>("/api/audit?limit=100");
    const el = $<HTMLDivElement>("auditList");
    el.innerHTML = "";
    if (!r.audit.length) { el.innerHTML = '<p class="muted small">No audit events yet.</p>'; return; }
    for (const a of r.audit) {
      const row = document.createElement("div");
      row.className = "shareRow";
      const when = new Date(a.created_at).toLocaleString();
      row.innerHTML =
        `<span><b>${esc(a.action)}</b> · ${esc(a.username ?? "—")} · ${esc(a.camera_name ?? "—")}` +
        `<br><span class="muted small">${esc(when)} · ${esc(a.ip ?? "")}</span></span>`;
      el.appendChild(row);
    }
  } catch (e) {
    $("auditList").innerHTML = '<p class="muted small">Audit unavailable: ' + esc(errMsg(e)) + "</p>";
  }
}
$<HTMLButtonElement>("auditRefresh").onclick = (): void => { void loadAudit(); };

// ---- account / users -------------------------------------------------------------
function showApp(user: AuthUser): void {
  currentUser = user;
  $("authScreen").classList.add("hidden");
  $("appHeader").classList.remove("hidden");
  $("appMain").classList.remove("hidden");
  $("currentUser").textContent = user.username + " (" + user.role + ")";
  const isAdmin = user.role === "admin";
  $("navUsers").classList.toggle("hidden", !isAdmin);
  $("profileInfo").textContent =
    `${user.username} · role ${user.role} · member since ${new Date(user.created_at).toLocaleDateString()}` +
    (user.last_login_at ? ` · last login ${new Date(user.last_login_at).toLocaleString()}` : "");
  if (isAdmin) void loadUsers();
}

$<HTMLButtonElement>("currentUser").onclick = (): void => showPage("settings");
$<HTMLButtonElement>("logoBtn").onclick = (): void => showPage("home");

async function loadUsers(): Promise<void> {
  try {
    const r = await api<{ users: AuthUser[] }>("/api/auth/users");
    const wrap = $<HTMLDivElement>("userList");
    wrap.innerHTML = "";
    for (const u of r.users) {
      const row = document.createElement("div");
      row.className = "userRow";
      row.innerHTML = `<span><b>${esc(u.username)}</b> · ${esc(u.role)}</span>`;
      if (currentUser && u.id !== currentUser.id) {
        const b = document.createElement("button");
        b.textContent = "Delete";
        b.onclick = async (): Promise<void> => {
          if (!confirm("Delete user " + u.username + "?")) return;
          await api("/api/auth/users/" + u.id, { method: "DELETE" });
          await loadUsers();
        };
        row.appendChild(b);
      }
      wrap.appendChild(row);
    }
  } catch { /* non-admins never see this page */ }
}

$<HTMLButtonElement>("changePwBtn").onclick = async (): Promise<void> => {
  try {
    await api("/api/auth/change-password", jsonOpts("POST",
      { current_password: inputVal("cpCurrent"), new_password: inputVal("cpNew") }));
    $("cpMsg").innerHTML = '<span class="okmsg">Password changed. You stay signed in on this device.</span>';
    $<HTMLInputElement>("cpCurrent").value = "";
    $<HTMLInputElement>("cpNew").value = "";
  } catch (err) {
    $("cpMsg").innerHTML = '<span class="err">' + esc(errMsg(err)) + "</span>";
  }
};

$<HTMLButtonElement>("auCreateBtn").onclick = async (): Promise<void> => {
  try {
    const r = await api<{ user: AuthUser }>("/api/auth/register", jsonOpts("POST",
      { username: inputVal("auUser").trim(), password: inputVal("auPass"), role: inputVal("auRole") }));
    $("auMsg").innerHTML = '<span class="okmsg">Created ' + esc(r.user.username) + ".</span>";
    $<HTMLInputElement>("auPass").value = "";
    await loadUsers();
  } catch (err) {
    $("auMsg").innerHTML = '<span class="err">' + esc(errMsg(err)) + "</span>";
  }
};

// ---- auth ------------------------------------------------------------------
function setAuthMode(m: "login" | "register"): void {
  authMode = m;
  $("authPass2Wrap").classList.toggle("hidden", m !== "register");
  $<HTMLButtonElement>("authSubmit").textContent = m === "register" ? "Create account" : "Log in";
  $("authMsg").textContent = m === "register" ? "First run — create your admin account." : "Sign in to continue.";
  const t = $<HTMLAnchorElement>("authToggle");
  if (m === "login") {
    t.textContent = registrationOpen ? "No account yet? Create the first (admin) account" : "";
    t.classList.toggle("hidden", !registrationOpen);
  } else {
    t.textContent = "Back to login";
    t.classList.remove("hidden");
  }
}

$<HTMLFormElement>("loginForm").onsubmit = async (e: Event): Promise<void> => {
  e.preventDefault();
  $("authErr").textContent = "";
  const u = inputVal("authUser").trim();
  const p = inputVal("authPass");
  try {
    let user: AuthUser;
    if (authMode === "register") {
      if (p !== inputVal("authPass2")) { $("authErr").textContent = "Passwords do not match."; return; }
      user = (await api<{ user: AuthUser }>("/api/auth/register", jsonOpts("POST", { username: u, password: p }))).user;
      registrationOpen = false;
    } else {
      user = (await api<{ user: AuthUser }>("/api/auth/login", jsonOpts("POST", { username: u, password: p }))).user;
    }
    showApp(user);
    await bootApp();
  } catch (err) {
    $("authErr").textContent = errMsg(err);
  }
};

$<HTMLAnchorElement>("authToggle").onclick = (e: Event): void => {
  e.preventDefault();
  setAuthMode(authMode === "login" ? "register" : "login");
  $("authErr").textContent = "";
};

$<HTMLButtonElement>("logoutBtn").onclick = async (): Promise<void> => {
  try { await api("/api/auth/logout", { method: "POST" }); } catch { /* cookie cleared anyway */ }
  location.reload();
};

async function bootApp(): Promise<void> {
  if (booted) return;
  booted = true;
  setMode("live");
  showPage(pageFromHash(), false);
  applyZoom(Number(localStorage.getItem("tr_thumb_min") || 210) || 210);
  await loadProfiles();
  await loadCameras();
  void pollGlobalDisk();
  window.setInterval(() => { void pollCamera(); void pollGlobalDisk(); }, 2000);
  window.setInterval(() => { void loadCameras(); void loadRecordings(); }, 30000);
}

setInterval(() => {
  const t = new Date().toLocaleTimeString();
  $("clock").textContent = t;
  $("hudClock").textContent = t;
  if (isRecording && startedAt) {
    const sec = Math.max(0, Math.floor(Date.now() / 1000 - startedAt));
    const h = Math.floor(sec / 3600);
    const m = String(Math.floor((sec % 3600) / 60)).padStart(2, "0");
    const ss = String(sec % 60).padStart(2, "0");
    $("recElapsed").textContent = h + ":" + m + ":" + ss;
  }
}, 1000);

void (async (): Promise<void> => {
  try {
    const me = await api<MeResp>("/api/auth/me");
    registrationOpen = me.registration_open;
    if (me.user) {
      showApp(me.user);
      await bootApp();
    } else {
      setAuthMode(me.registration_open ? "register" : "login");
    }
  } catch (e) {
    setAuthMode("login");
    $("authErr").textContent = "Cannot reach the account database: " + errMsg(e);
  }
})();
