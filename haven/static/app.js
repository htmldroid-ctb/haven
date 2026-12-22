"use strict";

const $ = (id) => document.getElementById(id);
const view = $("view"), dialog = $("dialog"), strip = $("strip");
let data = null;
let stripJob = null;      // the job shown at the bottom of the page
let hiddenJob = 0;        // the last failed job the owner has dismissed
let dialogTimer = null;
let search = "";          // what is typed in the app search box

/* ---- helpers ---- */

/** Builds an element. Text always goes in as text, so app output cannot inject HTML. */
function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (value === true) node.setAttribute(key, "");
    else node.setAttribute(key, value);
  }
  node.append(...children.flat().filter((c) => c !== null && c !== undefined && c !== false));
  return node;
}

function size(bytes, digits = 1) {
  const units = ["B", "KB", "MB", "GB", "TB", "PB"];
  let i = 0;
  while (bytes >= 1000 && i < units.length - 1) { bytes /= 1000; i++; }
  return `${bytes.toFixed(i === 0 || bytes >= 100 ? 0 : digits)} ${units[i]}`;
}

function when(seconds) {
  const date = new Date(seconds * 1000);
  const today = new Date().toDateString() === date.toDateString();
  return date.toLocaleString([], today
    ? { hour: "2-digit", minute: "2-digit" }
    : { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
}

async function api(path, body) {
  const options = body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Haven": "1" },
    body: JSON.stringify(body),
  };
  let reply, result;
  try {
    reply = await fetch(`/api/${path}`, options);
    result = await reply.json();
  } catch {
    throw new Error("The server did not answer. Check your connection and try again.");
  }
  if (reply.status === 401) { location.assign("/login"); throw new Error("Sign in again."); }
  if (!reply.ok) throw new Error(result.error || "Something went wrong.");
  return result;
}

/** Starts a job and follows it in the strip at the bottom. */
async function start(path, body = {}) {
  try {
    const { job } = await api(path, body);
    stripJob = job;
    await refresh();
  } catch (error) {
    tell(error.message);
  }
}

/* ---- dialogs ---- */

function openDialog(title, ...content) {
  clearInterval(dialogTimer);
  dialog.setAttribute("aria-label", title);
  dialog.replaceChildren(
    el("div", { class: "head" }, el("h2", {}, title),
      el("button", { type: "button", onclick: () => dialog.close() }, "Close")),
    ...content.filter(Boolean));
  if (!dialog.open) dialog.showModal();
}
dialog.addEventListener("close", () => clearInterval(dialogTimer));
dialog.addEventListener("click", (event) => { if (event.target === dialog) dialog.close(); });

const tell = (message) => openDialog("That did not work", el("p", {}, message));

/** Keeps a log box current without pulling the reader back down if they scrolled up. */
function follow(box, load, every) {
  const update = async () => {
    try {
      const atEnd = box.scrollHeight - box.scrollTop - box.clientHeight < 30;
      const text = await load();
      if (box.textContent !== text) {
        box.textContent = text;
        if (atEnd) box.scrollTop = box.scrollHeight;
      }
    } catch (error) { box.textContent = error.message; }
  };
  update();
  dialogTimer = setInterval(update, every);
}

function showJob(id, title) {
  const box = el("pre", { class: "log", tabindex: "0" }, "Loading");
  openDialog(title, box);
  follow(box, async () => (await api(`jobs/${id}`)).log || "Waiting for its turn", 1500);
}

function showLogs(app) {
  const box = el("pre", { class: "log", tabindex: "0" }, "Loading");
  openDialog(`${app.name} log`, box);
  follow(box, async () => (await api(`apps/${app.id}/logs`)).text || "The log is empty", 4000);
}

function showRemove(app) {
  const wipe = el("input", { type: "checkbox" });
  openDialog(`Remove ${app.name}`,
    el("p", {}, "The app is removed from this server. Your downloads and media stay where they are."),
    el("div", { class: "block" },
      el("label", { class: "check" }, wipe,
        el("span", {}, "Also delete its settings. Without this, reinstalling picks up where you left off.")),
      el("button", {
        type: "button", class: "danger", onclick: () => {
          dialog.close();
          start(`apps/${app.id}/remove`, { delete_settings: wipe.checked });
        },
      }, `Remove ${app.name}`)));
}

/** Installs an app, asking its questions first if it has any. */
function install(app) {
  if (app.needs.length) {
    openDialog(`Install ${app.name}`, el("p", {}, `${app.name} works on top of ${app.needs.join(" and ")}. Install that first.`));
    return;
  }
  if (!app.ask.length) { start(`apps/${app.id}/install`); return; }
  const form = el("form", {},
    app.ask.map((q) => el("label", {}, q.optional ? `${q.label} (optional)` : q.label,
      q.help && el("span", { class: "help" }, q.help),
      el("input", { type: "text", name: q.env, value: q.default, required: !q.optional, autocomplete: "off", spellcheck: "false" }))),
    el("p", { class: "error", hidden: true, role: "alert" }),
    el("button", { class: "main" }, `Install ${app.name}`));
  handle(form, async () => {
    const answers = Object.fromEntries(app.ask.map((q) => [q.env, form.elements[q.env].value.trim()]));
    const { job } = await api(`apps/${app.id}/install`, { answers });
    stripJob = job;
    dialog.close();
    await refresh();
  });
  openDialog(`Install ${app.name}`, form);
}

async function showLogin(app, target) {
  try {
    const login = await api(`apps/${app.id}/login`);
    target.replaceChildren(
      login.user || login.password ? el("dl", { class: "facts-list" },
        login.user && [el("dt", {}, "User name"), el("dd", { class: "key" }, login.user)],
        login.password && [el("dt", {}, "Password"), el("dd", { class: "key" }, login.password)]) : "",
      login.note ? el("p", {}, login.note) : "");
  } catch (error) { target.replaceChildren(el("p", { class: "error" }, error.message)); }
}

function manage(app) {
  const act = (label, action, body, kind) => el("button", {
    type: "button", class: kind, onclick: () => { dialog.close(); start(`apps/${app.id}/${action}`, body); },
  }, label);
  const running = app.state === "running";
  const login = el("div", {}, el("button", { type: "button", onclick: () => showLogin(app, login) }, "Show login"));
  const facts = el("dl", { class: "facts-list" },
    app.has_web && [el("dt", {}, "Address"), el("dd", {}, el("a", { href: app.open_url, target: "_blank", rel: "noopener" }, app.url.replace("https://", "")))],
    el("dt", {}, "Last changed"), el("dd", {}, when(app.updated_at)),
    el("dt", {}, "Version id"), el("dd", {}, app.version || "unknown"));
  for (const port of app.ports) facts.append(el("dt", {}, port.label || "Open port"), el("dd", {}, `port ${port.port} (${port.protocols.join(" and ").toUpperCase()})`));
  if (app.torrent_port) facts.append(el("dt", {}, "Torrent port"), el("dd", {}, `${app.torrent_port} (TCP and UDP)`));

  openDialog(app.name, facts,
    el("div", { class: "block" },
      el("div", { class: "acts" },
        running ? act("Restart", "restart") : act("Start", "start", {}, "main"),
        running && act("Stop", "stop"),
        act("Update", "update"),
        el("button", { type: "button", onclick: () => showLogs(app) }, "Show log"))),
    app.has_login && el("div", { class: "block" },
      el("h3", {}, "First login"),
      el("p", {}, `${app.name} has its own login as well. If you changed it in the app, your own password counts.`),
      login),
    app.can_undo && el("div", { class: "block" },
      el("h3", {}, "Undo the last update"),
      el("p", {}, "Brings back the previous version and the settings it had then. Anything you changed in the app since the update is lost."),
      act("Undo update", "undo_update")),
    app.can_be_direct && el("div", { class: "block" },
      el("h3", {}, "Phone and TV apps"),
      el("p", {}, app.direct
        ? `${app.name} can be reached without the Haven login. Its own accounts protect it.`
        : `Phone and TV apps cannot pass the Haven login. Turn this on to let them in with their ${app.name} account instead.`),
      act(app.direct ? "Put it behind the Haven login" : "Let phone and TV apps in", "direct", { on: !app.direct })),
    el("div", { class: "block" },
      el("button", { type: "button", class: "danger", onclick: () => showRemove(app) }, `Remove ${app.name}`)));
}

/* ---- pages ---- */

const busyWith = (app) => data.jobs.find((j) => j.app === app.id && ["queued", "running"].includes(j.status));

function stateOf(app) {
  const job = busyWith(app);
  if (job) {
    const words = { install: "Installing", remove: "Removing", update: "Updating", start: "Starting", stop: "Stopping", restart: "Restarting", undo_update: "Undoing update" };
    return ["busy", job.status === "queued" ? "Waiting" : words[job.action] || "Changing"];
  }
  if (app.status === "failed") return ["bad", "Not finished"];
  if (app.state === "running") return ["running", "Running"];
  if (app.state === "restarting") return ["bad", "Crashing"];
  if (app.state === "missing") return ["bad", "Missing"];
  return ["", "Stopped"];
}

const noted = () => { try { return JSON.parse(localStorage.getItem("noted")) || []; } catch { return []; } };
function dismiss(id) {
  try { localStorage.setItem("noted", JSON.stringify([...noted(), id])); } catch { /* private window */ }
  render(true);
}

function appRow(app) {
  const [kind, label] = stateOf(app);
  const busy = kind === "busy";
  const failed = app.status === "failed" && !busy;
  return el("li", { class: "row" },
    el("div", {}, el("h3", {}, app.name), el("p", { class: "soft" }, app.summary)),
    el("span", { class: `state ${kind}` }, label),
    el("div", { class: "acts" },
      failed
        ? [el("button", { type: "button", class: "main", onclick: () => install({ ...app, needs: [] }) }, "Try again"),
           el("button", { type: "button", onclick: () => showRemove(app) }, "Remove")]
        : [el("button", { type: "button", disabled: busy, onclick: () => manage(app) }, "Manage"),
           app.has_web && app.state === "running" && !busy && el("a", { class: "button main", href: app.open_url, target: "_blank", rel: "noopener" }, "Open")]),
    app.next_step && !busy && !failed && !noted().includes(app.id) && el("div", { class: "note" },
      el("span", {}, app.next_step),
      el("button", { type: "button", class: "plain", onclick: () => dismiss(app.id) }, "Done")));
}

const pages = {
  apps() {
    const mine = data.apps.filter((a) => a.installed);
    const rest = data.apps.filter((a) => !a.installed);
    const parts = [];
    if (data.proxy !== "running") {
      parts.push(el("p", { class: "error" }, "The HTTPS proxy is not running, so apps cannot be opened. On the server, run: sudo haven setup"));
    }
    for (const problem of data.problems) parts.push(el("p", { class: "error" }, `App definition skipped. ${problem}`));
    if (mine.length) {
      parts.push(el("section", {},
        el("div", { class: "head" }, el("h2", {}, "Your apps"),
          el("button", { type: "button", onclick: () => start("connect") }, "Reconnect apps"),
          el("button", { type: "button", onclick: () => start("update_all") }, "Update everything")),
        el("ul", { class: "rows" }, mine.map(appRow))));
    }
    if (rest.length) {
      const starters = rest.filter((a) => a.starter);
      if (starters.length > 1) {
        const all = async () => { for (const app of starters) await start(`apps/${app.id}/install`); };
        const names = starters.map((a) => a.name);
        parts.push(el("section", { class: "starter" },
          el("div", {}, el("h2", {}, mine.length ? "Complete the basic set" : "Start with the basic set"),
            el("p", {}, `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}, connected to each other.`)),
          el("button", { type: "button", class: "main", onclick: all }, `Install all ${starters.length}`)));
      }
      const list = el("div", {});
      const show = () => {
        const words = search.toLowerCase().split(/\s+/).filter(Boolean);
        const found = rest.filter((a) => words.every((w) => [a.id, a.name, a.summary, a.category, ...a.aliases].join(" ").toLowerCase().includes(w)));
        const groups = data.categories.map((name) => [name, found.filter((a) => a.category === name)]).filter(([, apps]) => apps.length);
        list.replaceChildren(...(groups.length ? groups.map(([name, apps]) => el("div", { class: "group" },
          el("h3", {}, name),
          el("ul", { class: "rows" }, apps.map((app) => el("li", { class: "row two" },
            el("div", {}, el("h4", {}, app.name),
              el("p", { class: "soft" }, app.summary, app.needs.length ? `. Needs ${app.needs.join(" and ")}.` : "", app.has_settings ? ". Your earlier settings are still here." : "")),
            el("div", { class: "acts" }, el("button", { type: "button", "aria-label": `Install ${app.name}`, onclick: () => install(app) }, "Install"))))))) : [el("p", {}, `No app matches "${search}".`)]));
      };
      const box = el("input", { type: "search", id: "search", value: search, placeholder: "Search by name or purpose", "aria-label": "Search apps", oninput: (event) => { search = event.target.value; show(); } });
      show();
      parts.push(el("section", {}, el("div", { class: "head" }, el("h2", {}, "Add an app"), box), list));
    }
    return parts;
  },

  activity() {
    const words = { queued: ["", "Waiting"], running: ["busy", "Working"], done: ["running", "Done"], failed: ["bad", "Failed"] };
    return el("section", {}, el("div", { class: "head" }, el("h2", {}, "Activity")),
      data.jobs.length ? el("ul", { class: "rows" }, data.jobs.map((job) => el("li", { class: "row" },
        el("div", {}, el("h3", {}, job.title),
          el("p", { class: "soft" }, when(job.created_at), job.error ? `. ${job.error}` : "")),
        el("span", { class: `state ${words[job.status][0]}` }, words[job.status][1]),
        el("div", { class: "acts" }, el("button", { type: "button", onclick: () => showJob(job.id, job.title) }, "Show log")))))
        : el("p", {}, "Installs, updates and backups will be listed here."));
  },

  backups() {
    const list = el("div", {}, el("p", { class: "soft" }, "Loading"));
    api("backups").then((items) => {
      list.replaceChildren(items.length ? el("ul", { class: "rows" }, items.map((item) => el("li", { class: "row two" },
        el("div", {}, el("h3", {}, when(item.created)), el("p", { class: "soft" }, `${item.name}, ${size(item.size)}${item.auto ? ", made automatically" : ""}`)),
        el("div", { class: "acts" }, el("button", {
          type: "button", onclick: () => openDialog("Delete this backup",
            el("p", {}, `${item.name} will be gone for good.`),
            el("div", { class: "block" }, el("button", {
              type: "button", class: "danger", onclick: async () => {
                try { await api("backups/delete", { name: item.name }); dialog.close(); render(true); } catch (error) { tell(error.message); }
              },
            }, "Delete backup"))),
        }, "Delete")))))
        : el("p", {}, "There are no backups yet. One is made every Sunday night, or make one now."));
    }).catch((error) => list.replaceChildren(el("p", { class: "error" }, error.message)));
    return [
      el("section", {},
        el("div", { class: "head" }, el("h2", {}, "Backups"),
          el("button", { type: "button", class: "main", onclick: () => start("backup") }, "Back up now")),
        el("p", { class: "soft" }, "A backup holds every app's settings, not your media. Each app pauses briefly while it is copied."),
        el("br"), list),
      el("section", {}, el("h2", {}, "Move to another server"), el("br"),
        el("p", {}, "Copy the backup file from /var/lib/haven/backups to the new server, install Haven there, then run: sudo haven restore <file>"),
        el("p", { class: "soft" }, "The files contain your indexer logins, so keep them private.")),
    ];
  },

  account() {
    const password = el("form", {},
      el("label", {}, "Current password", el("input", { type: "password", name: "current", autocomplete: "current-password", required: true })),
      el("label", {}, "New password", el("input", { type: "password", name: "new", autocomplete: "new-password", minlength: "10", required: true })),
      el("p", { class: "error", hidden: true, role: "alert" }),
      el("button", {}, "Change password"));
    handle(password, async (form) => {
      await api("password", { current: form.current.value, new: form.new.value });
      form.reset();
      openDialog("Password changed", el("p", {}, "Your other devices have been signed out."));
    });
    return el("section", { class: "columns" },
      el("div", {}, el("h2", {}, "Password"), password),
      el("div", {}, el("h2", {}, "Two-step sign-in"), data.two_step ? twoStepOff() : twoStepOn()),
      el("div", {}, el("h2", {}, "This device"),
        el("button", { type: "button", onclick: async () => { try { await api("logout", {}); } finally { location.assign("/login"); } } }, "Sign out"),
        el("p", { class: "soft" }, `Haven ${data.version}`)));
  },
};

function handle(form, run) {
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = form.querySelector("button"), error = form.querySelector(".error");
    button.disabled = true;
    error.hidden = true;
    try { await run(form); } catch (problem) { error.textContent = problem.message; error.hidden = false; }
    button.disabled = false;
  });
}

function twoStepOff() {
  const form = el("form", {},
    el("p", {}, "On. Signing in needs your password and a code from your phone."),
    el("label", {}, "Password", el("input", { type: "password", name: "password", autocomplete: "current-password", required: true })),
    el("p", { class: "error", hidden: true, role: "alert" }),
    el("button", {}, "Turn off"));
  handle(form, async () => { await api("two-step/off", { password: form.password.value }); await refresh(true); });
  return form;
}

function twoStepOn() {
  const form = el("form", {},
    el("p", {}, "Off. Turn it on to ask for a code from your phone as well as your password."),
    el("label", {}, "Password", el("input", { type: "password", name: "password", autocomplete: "current-password", required: true })),
    el("p", { class: "error", hidden: true, role: "alert" }),
    el("button", {}, "Set up two-step sign-in"));
  handle(form, async () => {
    const { secret, qr } = await api("two-step/start", { password: form.password.value });
    const confirm = el("form", {},
      el("p", {}, "Scan this with an authenticator app, or type in the key."),
      qr && el("img", { class: "qr", src: qr, alt: "QR code for your authenticator app" }),
      el("p", { class: "key" }, secret.match(/.{4}/g).join(" ")),
      el("label", {}, "Code from the app", el("input", { type: "text", name: "code", inputmode: "numeric", autocomplete: "one-time-code", maxlength: "7", required: true })),
      el("p", { class: "error", hidden: true, role: "alert" }),
      el("button", { class: "main" }, "Turn on"));
    handle(confirm, async () => {
      await api("two-step/confirm", { code: confirm.code.value });
      await refresh(true);
      openDialog("Two-step sign-in is on", el("p", {}, "If you lose your phone, run this on the server: sudo haven two-step-off"));
    });
    form.replaceWith(confirm);
    confirm.code.focus();
  });
  return form;
}

/* ---- drawing ---- */

function drawProfile() {
  const { points, every } = data.metrics;
  const last = points[points.length - 1] || [0, 0, 0];
  $("up").textContent = `${size(last[2])}/s`;
  $("down").textContent = `${size(last[1])}/s`;
  const peak = Math.max(125000, ...points.map((p) => Math.max(p[1], p[2])));
  const slots = 720;
  const line = (index, sign) => points.map((p, i) => {
    const x = 1000 * (slots - points.length + i + 1) / slots;
    // A square root scale keeps quiet hours visible next to one big download.
    return `${x.toFixed(1)} ${(100 - sign * 50 * Math.sqrt(p[index] / peak)).toFixed(1)}`;
  });
  const shape = (index, sign) => {
    const all = line(index, sign);
    if (!all.length) return "";
    return `M${all[0].split(" ")[0]} 100L${all.join("L")}L1000 100Z`;
  };
  $("land").setAttribute("d", shape(2, 1));
  $("water").setAttribute("d", shape(1, -1));
  $("scale").textContent = `busiest ${size(peak)}/s`;
  const minutes = Math.round(points.length * every / 60);
  $("span").textContent = minutes >= 59 ? "last hour" : `last ${Math.max(1, minutes)} min`;
}

function drawFacts() {
  const m = data.metrics;
  const fact = (name, value, extra) => el("div", {}, el("dt", {}, name), el("dd", {}, value, " ", el("small", {}, extra)));
  $("facts").replaceChildren(
    m.disk.total ? fact("Disk", `${size(m.disk.free)} free`, `of ${size(m.disk.total)}`) : fact("Disk", "Unknown", ""),
    fact("Memory", `${size(m.memory.used)} used`, `of ${size(m.memory.total)}`),
    fact("Processor", `${Math.round(m.cpu)}%`, "busy"),
    fact("Traffic this month", size(m.month.down + m.month.up), `${size(m.month.up)} out`));
}

async function drawStrip() {
  const active = data.jobs.find((j) => j.status === "running") || data.jobs.find((j) => j.status === "queued");
  const job = active || data.jobs.find((j) => j.id === stripJob);
  if (!job || job.id === hiddenJob || job.status === "done") {
    if (job && job.status === "done") stripJob = null;
    strip.hidden = true;
    return;
  }
  stripJob = job.id;
  const failed = job.status === "failed";
  let text = job.error || "";
  if (!failed) {
    try { text = ((await api(`jobs/${job.id}`)).log.trim().split("\n").pop() || "Waiting").replace(/^\d\d:\d\d:\d\d /, ""); } catch { /* next round */ }
  }
  strip.classList.toggle("failed", failed);
  strip.querySelector("strong").textContent = failed ? `${job.title} failed` : job.title;
  strip.querySelector(".line").textContent = text;
  strip.querySelector("button").onclick = () => { if (failed) { hiddenJob = job.id; strip.hidden = true; } showJob(job.id, job.title); };
  strip.hidden = false;
}

let lastView = "";
function render(force = false) {
  const name = pages[location.hash.slice(1)] ? location.hash.slice(1) : "apps";
  for (const link of document.querySelectorAll("nav a")) {
    if (link.hash === `#${name}`) link.setAttribute("aria-current", "page"); else link.removeAttribute("aria-current");
  }
  // Redraw only when something changed, so focus and typed text survive.
  const fingerprint = name + (name === "account" || name === "backups"
    ? JSON.stringify([data.two_step, name === "backups" && data.jobs.filter((j) => j.action === "backup" && j.status === "done").map((j) => j.id)])
    : JSON.stringify([data.apps, data.jobs, data.proxy, data.problems]));
  if (!force && fingerprint === lastView) return;
  lastView = fingerprint;
  const typing = document.activeElement && document.activeElement.id === "search" ? document.activeElement.selectionStart : null;
  view.replaceChildren(...[pages[name]()].flat());
  if (typing !== null && $("search")) { $("search").focus(); $("search").setSelectionRange(typing, typing); }
}

async function refresh(force = false) {
  data = await api("overview");
  $("domain").textContent = data.domain;
  drawProfile();
  drawFacts();
  render(force);
  await drawStrip();
}

async function loop() {
  let busy = false;
  if (!document.hidden) {
    try {
      await refresh();
      busy = data.jobs.some((j) => ["queued", "running"].includes(j.status));
    } catch (error) {
      if (!data) view.replaceChildren(el("p", { class: "error" }, error.message));
    }
  }
  setTimeout(loop, busy ? 1500 : 5000);
}
window.addEventListener("hashchange", () => data && render(true));
document.addEventListener("visibilitychange", () => { if (!document.hidden && data) refresh().catch(() => {}); });
loop();
