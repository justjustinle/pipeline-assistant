// Shared helpers for the three pages.
const $ = (id) => document.getElementById(id);
const money = new Intl.NumberFormat(undefined, { style: "currency", currency: "USD", maximumFractionDigits: 0 });
const moneyShort = (v) => {
  const a = Math.abs(v);
  if (a >= 1e6) return "$" + (v / 1e6).toFixed(a >= 1e7 ? 0 : 2) + "M";
  if (a >= 1e3) return "$" + Math.round(v / 1e3) + "k";
  return money.format(v);
};
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const SOURCE_LABEL = { salesforce: "Salesforce", ifs_cloud: "IFS Cloud", jobs_app: "Jobs app" };

async function api(path, opts = {}) {
  const res = await fetch(path, { ...opts, headers: { "content-type": "application/json", ...(opts.headers || {}) } });
  let body = null;
  try { body = await res.json(); } catch { /* not JSON */ }
  if (!res.ok && res.status !== 503) {
    const err = new Error((body && body.detail) || `${res.status} ${res.statusText}`);
    err.status = res.status;
    throw err;
  }
  return body;
}

function toast(msg) {
  const t = $("toast");
  t.textContent = msg;
  t.classList.add("show");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => t.classList.remove("show"), 3500);
}

function utc(iso) { return iso ? new Date(iso.endsWith("Z") ? iso : iso + "Z") : null; }

function ageText(minutes) {
  if (minutes == null) return "never";
  if (minutes < 1) return `${Math.round(minutes * 60)}s ago`;
  if (minutes < 60) return `${Math.round(minutes)} min ago`;
  const h = minutes / 60;
  return h < 48 ? `${Math.round(h)} h ago` : `${Math.round(h / 24)} days ago`;
}

function overdueText(hours) {
  if (hours == null) return "";
  const d = Math.floor(hours / 24), h = Math.round(hours % 24);
  return d ? `${d}d ${h}h` : `${h}h`;
}

function renderFreshness(el, fresh, target) {
  el.innerHTML = fresh.map((f) => {
    const title = f.status === "stale"
      ? `Older than the ${target}-minute target.${f.last_error ? " Last error: " + f.last_error : ""}`
      : f.status === "never" ? "Not synced yet" : `Within the ${target}-minute target`;
    return `<span class="chip ${f.status}" title="${esc(title)}"><span class="dot"></span>${esc(f.label)} · ${ageText(f.age_minutes)}</span>`;
  }).join("");
}

function navHtml(active, pending) {
  const link = (href, label, key, extra = "") =>
    `<a href="${href}" class="${active === key ? "active" : ""}">${label}${extra}</a>`;
  return link("/", "Dashboard", "dash")
    + link("/review", "Match review", "review", pending ? `<span class="badge" id="pendingBadge">${pending}</span>` : `<span id="pendingBadge"></span>`)
    + link("/ops", "Operations", "ops");
}

// "Live" mode: run one pipeline cycle a minute while a page is open. On a real
// deployment the scheduled worker does this; on the free demo host there is no
// minute-level scheduler, so open pages drive it. The lock stops overlaps.
const Live = {
  key: "liveMode",
  on() { return localStorage.getItem(this.key) !== "off"; },
  set(v) { localStorage.setItem(this.key, v ? "on" : "off"); },
  timer: null,
  start(onCycle) {
    const tick = async () => {
      try { const r = await api("/api/cycle", { method: "POST" }); onCycle && onCycle(r); }
      catch (e) { toast("Cycle failed: " + e.message); }
    };
    this.stop();
    tick();
    this.timer = setInterval(tick, 60000);
  },
  stop() { clearInterval(this.timer); this.timer = null; },
};
