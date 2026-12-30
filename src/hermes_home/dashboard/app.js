// The admin dashboard. Everything from the server is inserted as text, never as
// markup: scene descriptions come from a model looking at a camera.
"use strict";

const REFRESH_MS = 30_000;
const $ = (id) => document.getElementById(id);
const SVG = "http://www.w3.org/2000/svg";

let zone; // display timezone, from the server
let serverNow = new Date(); // ages are measured against the server's clock
let range = "30d";
let recentCamera = ""; // "" is every camera
let lastGood = null;
let history = null;

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) if (v != null) node.setAttribute(k, v);
  node.append(...children.flat().filter((c) => c != null));
  return node;
}
function svg(tag, attrs, ...children) {
  const node = document.createElementNS(SVG, tag);
  for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
  node.append(...children);
  return node;
}

// ---- Formatting. null is always "unknown", never 0. ----
const UNKNOWN = "unknown";
const num = (n) => (n == null ? UNKNOWN : n.toLocaleString("en-US"));
const percent = (f, digits = 0) =>
  f == null ? UNKNOWN : `${(Math.floor(f * 100 * 10 ** digits) / 10 ** digits).toFixed(digits)}%`;
const words = (s) => s.replaceAll("_", " ");
const capital = (s) => s.charAt(0).toUpperCase() + s.slice(1);
function bytes(n) {
  if (n == null) return UNKNOWN;
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1000 && i < units.length - 1) { n /= 1000; i++; }
  return `${n >= 100 || i === 0 ? Math.round(n) : n.toFixed(1)} ${units[i]}`;
}
function age(iso) {
  if (!iso) return UNKNOWN;
  const minutes = Math.max(0, (serverNow - new Date(iso)) / 60_000);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${Math.floor(minutes)} min ago`;
  if (minutes < 48 * 60) return `${Math.floor(minutes / 60)} hr ago`;
  return `${Math.floor(minutes / 1440)} days ago`;
}
const show = (iso, options) =>
  iso ? new Intl.DateTimeFormat("en-US", { timeZone: zone, ...options }).format(new Date(iso)) : UNKNOWN;
const moment = (iso) => show(iso, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
const date = (iso) => show(iso, { month: "short", day: "numeric", year: "numeric" });
const clock = (iso) => show(iso, { hour: "numeric", minute: "2-digit", second: "2-digit" });
// A history column's date is already local: format it without shifting it.
const calendar = (day) =>
  new Intl.DateTimeFormat("en-US", { timeZone: "UTC", month: "short", day: "numeric" })
    .format(new Date(`${day}T00:00:00Z`));
function seconds(s) {
  if (s == null) return UNKNOWN;
  return Math.abs(s) < 90 ? `${Math.round(s)} sec` : `${Math.round(s / 60)} min`;
}
const mark = (kind) =>
  el("span", { class: `mark ${kind}`, "aria-hidden": "true" },
    { good: "✓", recovering: "↑", warning: "!", critical: "✕", unknown: "?" }[kind]);

// ---- Sections ----
function renderVerdict(s) {
  const [kind, text] = {
    healthy: ["good", "Healthy"],
    attention: ["warning", "Needs attention"],
    critical: ["critical", "Critical"],
  }[s.verdict];
  $("verdict").replaceChildren(mark(kind), text);
  document.title = s.verdict === "healthy" ? "hermes-home" : `${text}: hermes-home`;
  $("updated").textContent = `Updated ${clock(s.generated_at)}`;
}

function renderAttention(items) {
  if (!items.length) {
    $("attention").replaceChildren(el("li", {}, mark("good"), el("div", {}, "Nothing needs attention.")));
    return;
  }
  $("attention").replaceChildren(...items.map((i) => {
    const next = i.command ? el("p", {}, "Run ", el("code", {}, i.command))
      : i.doc ? el("p", {}, "See ", el("code", {}, i.doc)) : null;
    return el("li", {}, mark(i.severity), el("div", {},
      el("div", { class: "top-line" },
        el("strong", {}, i.severity === "critical" ? `Critical: ${i.title}` : i.title),
        i.since ? el("span", { class: "quiet" }, `Since ${moment(i.since)}`) : null),
      el("p", {}, i.detail), next));
  }));
}

function renderTiles(d) {
  const st = d.storage;
  const type = (key) => st.types.find((t) => t.key === key);
  const bad = d.cameras.filter((c) => failing(c) || c.status !== "healthy").length;
  const recovering = d.cameras.some((c) => c.recording_fault === "recovering");
  const added = (t) => `${num(t.added_7d)} in the last 7 days`;
  const tiles = [
    ["Database size", bytes(st.database_bytes),
      st.growth_bytes_per_day == null ? "Growth unknown" : `Growing about ${bytes(st.growth_bytes_per_day)} a day (estimate)`],
    ["Events stored", num(type("events").rows), added(type("events"))],
    ["Sensor readings", num(type("readings").rows), added(type("readings"))],
    ["Cameras recording", `${d.cameras.length - bad} of ${d.cameras.length}`,
      bad ? `${bad} with a problem` : recovering ? "Some recovering" : "All working"],
    ["Last full backup", st.last_backup ? age(st.last_backup.at) : "Unknown",
      st.last_backup ? bytes(st.last_backup.bytes) : "None recorded yet"],
  ];
  $("tiles").replaceChildren(...tiles.map(([label, value, note]) => el("div", {},
    el("dt", {}, label), el("dd", { class: "value" }, value), el("dd", { class: "note" }, note))));
}

function table(node, heads, rows) {
  node.replaceChildren(
    el("thead", {}, el("tr", {}, heads.map(([h, cls]) => el("th", { scope: "col", class: cls }, h)))),
    el("tbody", {}, rows.map((cells) => el("tr", {}, cells.map((c, i) => (i === 0
      ? el("th", { scope: "row" }, c)
      : el("td", { class: heads[i][1], "data-label": heads[i][0] }, c)))))));
}

function fill(fraction) {
  const bar = el("span", { class: "fill" });
  bar.style.width = `${Math.max(0, Math.min(1, fraction)) * 100}%`;
  return bar;
}

function renderStored(st) {
  const sized = st.types.some((t) => t.bytes != null);
  $("stored-note").textContent =
    (sized ? "Sizes include indexes and are measured every 5 minutes." : "Size unavailable: this SQLite build cannot measure tables.") +
    ` Recent changes waiting to be merged: ${bytes(st.wal_bytes)}.`;
  const types = [...st.types].sort((a, b) => (b.bytes ?? b.rows) - (a.bytes ?? a.rows));
  const largest = Math.max(1, ...types.map((t) => t.bytes ?? 0));
  table($("stored"),
    [["Type"], ["Size", "size"], ["Records", "num"], ["Last 7 days", "num"], ["Oldest"], ["Newest"], ["Retention"]],
    types.map((t) => [
      t.label,
      t.bytes == null ? UNKNOWN
        : el("span", { class: "meter" }, el("b", {}, bytes(t.bytes)), el("span", { class: "track" }, fill(t.bytes / largest))),
      num(t.rows),
      t.added_7d == null ? "–" : `+${num(t.added_7d)}`,
      t.oldest ? date(t.oldest) : "–",
      t.newest ? age(t.newest) : "–",
      t.kept,
    ]));
}

function sparkline(points, label) {
  const W = 84, H = 24, pad = 3;
  const known = points.filter((v) => v != null);
  const node = svg("svg", { class: "spark", viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": label });
  if (known.length < 2) return node;
  const low = Math.min(...known), high = Math.max(...known);
  const x = (i) => pad + (i / (points.length - 1)) * (W - 2 * pad);
  const y = (v) => (high === low ? H / 2 : H - pad - ((v - low) / (high - low)) * (H - 2 * pad));
  let path = "", pen = false;
  points.forEach((v, i) => { // a gap in the record is a gap in the line
    if (v == null) { pen = false; return; }
    path += `${pen ? "L" : "M"}${x(i).toFixed(1)} ${y(v).toFixed(1)}`;
    pen = true;
  });
  node.append(svg("path", { d: path }));
  return node;
}

function reading(m) {
  const unit = m.unit ? (m.unit.startsWith("°") || m.unit === "%" ? m.unit : ` ${m.unit}`) : "";
  const shown = (v) => (v == null ? UNKNOWN : m.on_off ? (v ? "On" : "Off")
    : `${v.toLocaleString("en-US", { maximumFractionDigits: Math.abs(v) >= 100 ? 0 : 1 })}${unit}`);
  const current = m.status === "ok";
  let state;
  if (m.status === "stale") state = [mark("warning"), `Out of date: last confirmed ${age(m.confirmed_through)}`];
  else if (m.status === "never_synced") state = [mark("warning"), "Never received"];
  else if (!current) state = [mark("warning"), `${capital(words(m.status))} since ${moment(m.value_since)}`];
  else {
    const spread = m.on_off || m.low == null || shown(m.low) === shown(m.high) ? "" : `, 24-hour range ${shown(m.low)} to ${shown(m.high)}`;
    const changed = `Changed ${age(m.value_since)}${spread}`;
    if (m.in_range === false) {
      const { min, max } = m.limits_now;
      const want = min != null && max != null ? `${min} to ${max}${unit}` : min != null ? `at least ${shown(min)}` : `at most ${shown(max)}`;
      state = [mark("warning"), `Out of range (expected ${want}). ${changed}`];
    } else if (m.in_range) state = [mark("good"), `In range. ${changed}`];
    else state = [changed];
  }
  return el("div", { class: "reading" },
    el("span", {}, capital(m.name)),
    el("span", { class: "value" }, m.status === "ok" || m.status === "stale" ? shown(m.value) : UNKNOWN),
    sparkline(m.trend, `${m.name}, last 24 hours`),
    el("span", { class: "state" }, state));
}

function renderReadings(sensors) {
  if (!sensors.length) {
    $("readings").replaceChildren(el("p", { class: "quiet" }, "No sensors are configured."));
    return;
  }
  const order = { sensor: 0, thermostat: 1, energy: 2 };
  $("readings").replaceChildren(...[...sensors].sort((a, b) => order[a.kind] - order[b.kind])
    .map((s) => el("div", { class: s.kind === "energy" ? "card energy" : "card" },
      el("h3", {}, s.name), el("div", { class: "list" }, s.measurements.map(reading)))));
}

// A recovering camera is recording: only the older part of its week was bad.
const failing = (c) => c.recording_fault === "week" || c.recording_fault === "day";

function cameraState(c) {
  if (c.status === "offline") return [mark("critical"), "Offline"];
  if (c.status === "degraded") return [mark("warning"), "Partly working"];
  if (c.status !== "healthy") return [mark("unknown"), "Unknown"];
  if (c.recording_fault === "week") return [mark("warning"), "Not recording"];
  if (c.recording_fault === "day") return [mark("warning"), "Losing events"];
  if (c.recording_fault === "recovering") return [mark("recovering"), "Recovering"];
  return [mark("good"), "Working"];
}

function renderCameras(cameras) {
  const days = cameras[0]?.window_days ?? 7;
  $("cameras-note").textContent =
    `Triggers and pictures cover the last ${days} days. Uptime covers 7 days and counts only time that was monitored.` +
    (cameras.some((c) => c.recording_fault === "recovering")
      ? " Recovering means most of the week's triggers were lost, but most of the latest ones were stored."
      : "");
  const rank = (c) => (c.status !== "healthy" ? 0 : failing(c) ? 1 : c.recording_fault ? 2 : 3);
  table($("cameras"),
    [["Camera"], ["State"], ["Last stored event"], ["Stored / triggers", "num"], ["Last confirmed picture"], ["Picture delay", "num"], ["Uptime", "num"]],
    [...cameras].sort((a, b) => rank(a) - rank(b) || a.name.localeCompare(b.name)).map((c) => [
      c.name,
      el("span", { class: "nowrap" }, cameraState(c)),
      c.last_event_at ? age(c.last_event_at) : "Never",
      `${num(c.stored)} / ${num(c.triggers)}`,
      (c.last_picture_at ? age(c.last_picture_at) : "Never") +
        (c.pictures_unconfirmed ? ` (${c.pictures_unconfirmed} stored without a picture time)` : ""),
      c.picture_delay_seconds == null ? "–" : seconds(c.picture_delay_seconds),
      percent(c.uptime, 1),
    ]));
}

function renderRecentMenu(cameras) {
  const menu = $("recent-camera");
  const wanted = [["", "All cameras"], ...cameras.map((c) => [c.key, c.name]).sort((a, b) => a[1].localeCompare(b[1]))];
  // Rebuilding would close an open menu, so only do it when the cameras changed.
  if (JSON.stringify(wanted) !== JSON.stringify([...menu.options].map((o) => [o.value, o.text]))) {
    menu.replaceChildren(...wanted.map(([key, name]) => el("option", { value: key }, name)));
    if (!cameras.some((c) => c.key === recentCamera)) recentCamera = "";
    menu.value = recentCamera;
  }
  menu.hidden = cameras.length < 2;
  $("recent-note").hidden = menu.hidden || Boolean(recentCamera);
  $("recent-note").textContent =
    "Busy cameras are limited here so the others stay visible. Choose a camera to see more of its events.";
}

function renderRecent(events) {
  if (!events.length) {
    $("recent").replaceChildren(el("li", {}, "Nothing stored yet."));
    return;
  }
  $("recent").replaceChildren(...events.map((e) => {
    const missing = e.analysis_status === "failed" ? "Description failed." : "No description.";
    return el("li", {},
      el("time", { datetime: e.occurred_at }, moment(e.occurred_at)),
      el("strong", {}, e.camera ?? words(e.event_type)),
      el("div", {}, el("p", {}, e.summary ?? missing),
        e.identified_people?.length ? el("p", { class: "tags" }, `Camera identified: ${e.identified_people.join(", ")}`) : null,
        e.tags.length ? el("p", { class: "tags" }, e.tags.map(words).join(", ")) : null));
  }));
}

function renderSystem(s) {
  const st = s.data?.storage, q = s.system.queue;
  const facts = [
    ["Checks", el("div", { class: "checks" }, s.system.checks.map((c) =>
      el("span", {}, mark(c.ok ? "good" : "critical"), `${capital(words(c.name))}${c.ok ? "" : " failing"}`)))],
    ["Queue", q ? `${num((q.pending ?? 0) + (q.processing ?? 0))} waiting (all time: ` +
      ["completed", "rejected", "failed"].map((k) => `${num(q[k] ?? 0)} ${k}`).join(", ") + ")" : UNKNOWN],
    ["Vision model", [s.system.vision_provider, s.system.vision_model].filter(Boolean).join(" / ")],
    ["Vision failures", s.system.vision_failures_24h == null ? UNKNOWN : `${num(s.system.vision_failures_24h)} in the last 24 hours`],
    ["Integrity check", `${s.system.integrity} (at startup)`],
    ["Schema version", s.system.schema ?? UNKNOWN],
    ["Disk", st?.disk_total_bytes ? `${bytes(st.disk_free_bytes)} free of ${bytes(st.disk_total_bytes)}` : UNKNOWN],
    ["Times shown in", s.timezone],
  ];
  $("system").replaceChildren(...facts.flatMap(([k, v]) => [el("dt", {}, k), el("dd", {}, v)]));
}

// ---- History ----
const SERIES = [["stored", "Stored", "s1"], ["rejected", "Rejected", "s2"], ["other", "Other", "s3"]];

function columnName(h, i) {
  const c = h.columns[i];
  const base = h.period === "week" ? `Week of ${calendar(c.date)}` : calendar(c.date);
  return i === h.columns.length - 1 ? `${base} (so far)` : base;
}

function niceStep(max) {
  const raw = Math.max(1, max / 4), power = 10 ** Math.floor(Math.log10(raw));
  return [1, 2, 5, 10].map((m) => m * power).find((s) => s >= raw);
}

function drawChart(h) {
  const box = $("chart");
  const W = Math.max(260, box.clientWidth), H = 220, left = 40, bottom = 24, top = 8;
  const plot = H - bottom - top;
  const totals = h.columns.map((c) => c.stored + c.rejected + c.other);
  const step = niceStep(Math.max(...totals)), max = Math.max(step, Math.ceil(Math.max(...totals) / step) * step);
  const y = (v) => top + plot - (v / max) * plot;
  const slot = (W - left) / h.columns.length, width = Math.min(24, Math.max(2, slot - 2));
  const chart = svg("svg", {
    viewBox: `0 0 ${W} ${H}`, tabindex: "0", role: "img",
    "aria-label": "Triggers over time. Use the left and right arrow keys to read each column, or the table below.",
  });
  for (let v = 0; v <= max; v += step) {
    chart.append(svg("line", { x1: left, x2: W, y1: y(v), y2: y(v), class: v ? "grid" : "base" }),
      svg("text", { x: left - 8, y: y(v) + 4, "text-anchor": "end" }, num(v)));
  }
  const every = Math.ceil(h.columns.length / Math.max(2, Math.floor((W - left) / 70)));
  const bands = [];
  h.columns.forEach((c, i) => {
    const mid = left + slot * (i + 0.5), x = mid - width / 2;
    const band = svg("rect", { x: left + slot * i, y: top, width: slot, height: plot, class: "band" });
    band.addEventListener("pointermove", (e) => point(i, e.clientX, e.clientY));
    bands.push(band);
    chart.append(band);
    let sum = 0;
    const parts = SERIES.filter(([k]) => c[k] > 0);
    parts.forEach(([k, , cls], n) => {
      const y1 = y(sum), y0 = y((sum += c[k]));
      const gap = n ? 2 : 0; // surface shows between the stacked parts
      const height = Math.max(1, y1 - y0 - gap);
      const r = n === parts.length - 1 ? Math.min(4, width / 2, height) : 0;
      const base = y0 + height;
      chart.append(svg("path", {
        class: cls, "pointer-events": "none",
        d: `M${x} ${base}V${y0 + r}Q${x} ${y0} ${x + r} ${y0}H${x + width - r}Q${x + width} ${y0} ${x + width} ${y0 + r}V${base}Z`,
      }));
    });
    // Counted back from today, so the newest column is always labeled.
    if ((h.columns.length - 1 - i) % every === 0) {
      const last = i === h.columns.length - 1 && slot < 40;
      chart.append(svg("text", { x: last ? W : mid, y: H - 6, "text-anchor": last ? "end" : "middle" }, calendar(c.date)));
    }
  });

  let at = -1;
  function point(i, cx, cy) {
    bands[at]?.classList.remove("on");
    at = i;
    bands[i].classList.add("on");
    const c = h.columns[i], tip = $("tip");
    tip.replaceChildren(el("p", {}, columnName(h, i)), ...SERIES.map(([k, label, cls]) =>
      el("div", {}, el("i", { class: cls }), el("b", {}, num(c[k])), label)));
    tip.hidden = false;
    if (cx == null) {
      const r = bands[i].getBoundingClientRect();
      cx = r.left + r.width / 2; cy = r.top + 20;
    }
    tip.style.left = `${Math.max(8, Math.min(cx + 14, innerWidth - tip.offsetWidth - 8))}px`;
    tip.style.top = `${Math.max(8, Math.min(cy + 14, innerHeight - tip.offsetHeight - 8))}px`;
  }
  function clear() {
    bands[at]?.classList.remove("on");
    at = -1;
    $("tip").hidden = true;
  }
  chart.addEventListener("pointerleave", clear);
  chart.addEventListener("blur", clear);
  chart.addEventListener("keydown", (e) => {
    const move = { ArrowLeft: -1, ArrowRight: 1 }[e.key];
    if (e.key === "Escape") clear();
    if (!move) return;
    e.preventDefault();
    point(at < 0 ? h.columns.length - 1 : Math.max(0, Math.min(h.columns.length - 1, at + move)));
  });
  $("tip").hidden = true;
  box.replaceChildren(chart);
}

function bars(node, counts, label) {
  const entries = Object.entries(counts);
  const most = Math.max(1, ...entries.map(([, n]) => n));
  node.replaceChildren(...(entries.length
    ? entries.map(([k, n]) => el("div", { class: "bar" }, el("span", {}, label(k)), el("span", {}, fill(n / most)), el("b", {}, num(n))))
    : [el("p", { class: "quiet" }, "Nothing in this period.")]));
}

function renderHistory(h) {
  const sum = (k) => h.columns.reduce((t, c) => t + c[k], 0);
  $("chart-title").textContent =
    `Triggers per ${h.period}: ${num(sum("stored"))} stored, ${num(sum("rejected"))} rejected`;
  drawChart(h);
  table($("chart-table"), [[capital(h.period)], ...SERIES.map(([, l]) => [l, "num"])],
    h.columns.map((c, i) => [columnName(h, i), num(c.stored), num(c.rejected), num(c.other)]).reverse());
  bars($("by-type"), h.events_by_type, (k) => capital(words(k.split(".").pop())));
  bars($("by-tag"), h.top_tags, (k) => capital(words(k)));
}

// ---- Loading ----
async function get(path) {
  const response = await fetch(path, { cache: "no-store", signal: AbortSignal.timeout(20_000) });
  if (!response.ok) throw new Error(`the server answered ${response.status}`);
  return response.json();
}

async function loadHistory() {
  const wanted = range;
  const h = await get(`/api/v1/dashboard/history?range=${wanted}`);
  if (wanted !== range) return; // another range was picked meanwhile
  // Redrawing would close an open tooltip, so only do it when something changed.
  if (JSON.stringify(h) !== JSON.stringify(history)) {
    history = h;
    renderHistory(h);
  }
}

let allRecent = []; // comes with the summary; one camera's list is asked for
async function loadRecent() {
  const wanted = recentCamera;
  const events = wanted
    ? (await get(`/api/v1/dashboard/events?camera=${encodeURIComponent(wanted)}`)).events
    : allRecent;
  if (wanted === recentCamera) renderRecent(events); // else another was picked meanwhile
}

async function refresh() {
  try {
    const s = await get("/api/v1/dashboard/summary");
    zone = s.timezone;
    serverNow = new Date(s.generated_at);
    renderVerdict(s);
    renderAttention(s.attention);
    renderSystem(s);
    if (s.data) {
      $("data").hidden = false;
      renderTiles(s.data);
      renderStored(s.data.storage);
      renderReadings(s.data.readings);
      renderCameras(s.data.cameras);
      renderRecentMenu(s.data.cameras);
      allRecent = s.data.recent_events;
      await loadRecent();
      await loadHistory();
    }
    lastGood = s.generated_at;
    $("offline").hidden = true;
  } catch (error) {
    // Old data must not pass for current: say so, and drop the verdict.
    $("verdict").replaceChildren(mark("unknown"), "Can’t refresh");
    document.title = "Can’t refresh: hermes-home";
    $("offline").textContent = lastGood
      ? `Can’t reach hermes-home (${error.message}). Everything below is from ${moment(lastGood)}. Trying again every 30 seconds.`
      : `Can’t load the dashboard (${error.message}). Trying again every 30 seconds.`;
    $("offline").hidden = false;
  }
}

function markRange() {
  for (const b of $("ranges").children) b.setAttribute("aria-pressed", String(b.dataset.range === range));
}
$("ranges").addEventListener("click", async (e) => {
  const picked = e.target.closest("button")?.dataset.range;
  if (!picked || picked === range) return;
  const before = range;
  range = picked;
  markRange();
  $("history").classList.add("busy");
  try {
    await loadHistory();
  } catch {
    if (range === picked) range = before; // the chart still shows the old range
    markRange();
  }
  $("history").classList.remove("busy");
});

$("recent-camera").addEventListener("change", async (e) => {
  const before = recentCamera;
  const picked = (recentCamera = e.target.value);
  $("recent").classList.add("busy");
  try {
    await loadRecent();
  } catch {
    if (recentCamera === picked) e.target.value = recentCamera = before; // the list still shows it
  }
  $("recent").classList.remove("busy");
  $("recent-note").hidden = Boolean(recentCamera);
});

let drawnWidth = 0;
new ResizeObserver(([entry]) => {
  const width = Math.round(entry.contentRect.width);
  if (history && width && width !== drawnWidth) drawChart(history);
  drawnWidth = width;
}).observe($("chart"));

let running = false;
async function tick() {
  if (running || document.hidden) return;
  running = true;
  try { await refresh(); } finally { running = false; }
}
document.addEventListener("visibilitychange", tick);
setInterval(tick, REFRESH_MS);
markRange();
tick();
