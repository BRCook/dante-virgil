"use strict";

// Everything shown here comes from the network (console names, for one), so
// the page is built with textContent and never from HTML strings.

const REFRESH_MS = 2000;
// Seconds without a heartbeat before a member counts as gone quiet.
const QUIET_AFTER = 5;
let status = null;
let session = { logged_in: false, password_set: false };
let replaying = null;  // a saved log being replayed (see replay.js): the page shows its moment, not live
// The web replayer (see replayer/offline.js): the page without a Virgil, replaying a log opened in the browser.
const webReplayer = typeof virgilOffline === "undefined" ? null : virgilOffline;
// The web replayer shows each setting as text, without the controls that change a Virgil.
const showControls = !webReplayer;
let lastInvite = null;
// What's been typed into each text field. A refresh keeps it.
const drafts = {};
let accountShown = null;

function draft(key, tag, attrs, initial = "") {
  const field = el(tag, attrs);
  field.value = key in drafts ? drafts[key] : initial;
  field.addEventListener("input", () => { drafts[key] = field.value; });
  return field;
}

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value === false || value === null || value === undefined) continue;
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (value === true) node.setAttribute(key, "");
    else node.setAttribute(key, value);
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

function replace(id, ...children) {
  document.getElementById(id).replaceChildren(...children.flat().filter(Boolean));
}

// Figures

// Every time offset on the page is in one unit, chosen in the header and
// remembered by the browser. The precision is the same in each: whole nanoseconds.
const UNITS = {
  ns: { label: "ns", scale: 1, format: new Intl.NumberFormat("en", { maximumFractionDigits: 0 }) },
  us: { label: "µs", scale: 1e3, format: new Intl.NumberFormat("en", { minimumFractionDigits: 3, maximumFractionDigits: 3 }) },
  ms: { label: "ms", scale: 1e6, format: new Intl.NumberFormat("en", { minimumFractionDigits: 6, maximumFractionDigits: 6 }) },
};
let unit = "ns";
try { unit = UNITS[localStorage.getItem("virgil-unit")] ? localStorage.getItem("virgil-unit") : "ns"; } catch { /* private browsing */ }

function magnitude(ns) {
  const u = UNITS[unit];
  return `${u.format.format(Math.abs(ns) / u.scale)} ${u.label}`;
}
const duration = (ns) => `${ns < 0 ? "-" : "+"}${magnitude(ns)}`;

function setUpUnits() {
  const select = document.getElementById("units");
  for (const [key, u] of Object.entries(UNITS)) select.append(el("option", { value: key }, u.label));
  select.value = unit;
  select.addEventListener("change", () => {
    unit = select.value;
    try { localStorage.setItem("virgil-unit", unit); } catch { /* private browsing */ }
    select.blur();
    render();
  });
}
// Light or dark: as the device is set ("auto"), or chosen for this browser.
const THEMES = { auto: "Auto", light: "Light", dark: "Dark" };
let theme = "auto";
try { theme = THEMES[localStorage.getItem("virgil-theme")] ? localStorage.getItem("virgil-theme") : "auto"; } catch { /* private browsing */ }

function applyTheme() {
  if (theme === "auto") delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme = theme;
  document.dispatchEvent(new Event("virgil-theme"));  // graphs.js redraws in the new colours
}
applyTheme();

function setUpTheme() {
  const select = document.getElementById("theme");
  for (const [key, label] of Object.entries(THEMES)) select.append(el("option", { value: key }, label));
  select.value = theme;
  select.addEventListener("change", () => {
    theme = select.value;
    try { localStorage.setItem("virgil-theme", theme); } catch { /* private browsing */ }
    select.blur();
    applyTheme();
  });
}
const ppm = (ppb) => `${ppb >= 0 ? "+" : "-"}${Math.abs(ppb / 1000).toFixed(3)} ppm`;

function describeState(state, leader) {
  if (!state) return "not heard from";
  if (state === "follower" && leader) return `following ${leader}`;
  if (state === "sync" && leader) return `syncing to ${leader}`;
  return { leader: "leader", listen: "listening", stopped: "stopped" }[state] || state;
}

// Talking to virgild

async function post(path, body = {}) {
  const reply = await fetch(path, {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json", "X-Virgil-Request": "1" },
    body: JSON.stringify(body),
  });
  const data = await reply.json().catch(() => ({}));
  if (!reply.ok) throw new Error(data.error || `refused (${reply.status})`);
  return data;
}

let noticeTimer = null;
function notice(message, fault = false) {
  const node = document.getElementById("notice");
  node.textContent = message;
  node.className = fault ? "notice fault" : "notice";
  node.hidden = false;
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => { node.hidden = true; }, fault ? 8000 : 4000);
}

async function act(path, body, done) {
  try {
    const data = await post(path, body);
    notice(done || data.message || "Done");
    await refresh();
    return data;
  } catch (error) {
    notice(error.message, true);
    if (String(error.message).startsWith("log in")) await loadSession();
    return null;
  }
}

// The parts of the page

function renderAccount() {
  const shown = `${session.password_set}/${session.logged_in}/${Boolean(replaying)}`;
  if (shown === accountShown) return;  // Don't rebuild the login form on every refresh.
  accountShown = shown;
  if (replaying) {
    // No logging in mid-replay: it would turn on controls that act on the live Virgil, beside a replayed moment.
    return replace("account", el("span", { class: "hint" }, "Replaying a log"));
  }
  const canChange = session.logged_in;
  if (!session.password_set) {
    return replace("account", el("span", { class: "hint" },
      "Read-only until a password is set using sudo virgilctl password"));
  }
  if (canChange) {
    return replace("account", el("button", { onclick: logout }, "Log out"));
  }
  const field = el("input", { type: "password", "aria-label": "Password", autocomplete: "current-password",
                              placeholder: "Password", required: true });
  const form = el("form", { class: "account", onsubmit: async (event) => {
    event.preventDefault();
    try {
      await post("/api/v1/login", { password: field.value });
      field.value = "";
      notice("Logged in");
      await loadSession();
    } catch (error) {
      notice(error.message, true);
    }
  } }, field, el("button", { type: "submit", class: "primary" }, "Log in"));
  replace("account", form);
}

async function logout() {
  await fetch("/api/v1/logout", { method: "POST", credentials: "same-origin" });
  notice("Logged out");
  await loadSession();
}

function collectWarnings() {
  const warnings = [];
  const ptp = status.ptp || {};
  for (const w of ptp.warnings || []) warnings.push({ text: w, fault: true });
  for (const d of status.dante_devices || []) for (const w of d.warnings || []) warnings.push({ text: w });
  const cert = status.web_certificate;
  if (cert && cert.days_left <= 0) warnings.push({ text: "The web certificate has expired", fault: true });
  else if (cert && cert.days_left < 30) warnings.push({ text: `The web certificate expires in ${Math.floor(cert.days_left)} days` });
  const auto = status.auto_trim || {};
  if (auto.paused) warnings.push({ text: `Auto-trim paused: ${auto.paused}. It resumes within 10 minutes.` });
  const na = status.netaudio;
  const dante = na && na.dante_interface;
  if (dante && ptp.interface && dante.name !== ptp.interface) {
    warnings.push({ text: dante.fixed
      ? `netaudio watches ${dante.name}, set by its --interface option. Dante devices on ${ptp.interface} are not being monitored.`
      : `netaudio watches ${dante.name || "every interface"}, not ${ptp.interface}. Virgil has asked it to switch.` });
  } else if (dante && dante.state === "waiting_for_address") {
    warnings.push({ text: `netaudio is waiting for ${dante.name} to get an IP address. Until then, Dante devices are not being monitored.` });
  }
  if (na && na.api_refused) {
    warnings.push({ text: "This netaudio doesn't offer the API Virgil uses (version 2). Dante devices are not being monitored." });
  } else if (na && na.reachable === false) {
    warnings.push({ text: "netaudio is unreachable (brcook-netaudio.service). Dante devices are not being monitored." });
  }
  const network = onSettings() ? status.network || {} : {};  // shown on the Settings page only
  if (network.ptp_default_route) {
    warnings.push({ text: `The PTP interface${ptp.interface ? ` (${ptp.interface})` : ""} has a default route.`, fault: true });
  }
  const off = NETWORK_SWITCHES.filter(([key]) => network[key] === false).map(([, , , name]) => name);
  if (off.length) warnings.push({ text: `Network management is off: ${off.join(", ")}.` });
  for (const m of (status.group || {}).members || []) {
    if (m.heard_ago === null || m.heard_ago > QUIET_AFTER) warnings.push({ text: `${m.name} isn't being heard from`, fault: true });
    for (const w of m.ptp_warnings || []) warnings.push({ text: `${m.name}: ${w}`, fault: true });
    for (const d of m.dante_devices || []) for (const w of d.warnings || []) warnings.push({ text: `${m.name}: ${w}` });
  }
  return warnings;
}

// PTP badges: v1 and v2, lit when a Virgil serves that version or a console follows it, outlined amber when
// a console leads it (or bridges this Virgil's PTPv2 into PTPv1), dim otherwise.
const STATE_WORDS = { following: "following", leading: "leading", bridging: "bridging PTPv2 into PTPv1",
  passive: "passive", listening: "listening", off: "off" };

function badge(version, look, title) {
  return el("span", { class: `badge ${look}`, title }, `v${version}`);
}

function servingBadges(serving) {
  if (!serving) return null;
  return el("span", { class: "badges" },
    badge(1, serving.v1 ? "lit" : "dim", serving.v1 ? `Serving PTPv1${serving.v1_reason ? `: ${serving.v1_reason}` : ""}`
      : `Not serving PTPv1${serving.v1_reason ? `: ${serving.v1_reason}` : ""}`),
    badge(2, serving.v2 ? "lit" : "dim", serving.v2 ? "Serving PTPv2" : "Not serving PTPv2"));
}

function deviceBadges(d) {
  if (!d.v1 && !d.v2) return null;
  const look = (state) => (state === "following" ? "lit" : state === "leading" || state === "bridging" ? "outline" : "dim");
  return el("span", { class: "badges" },
    [1, 2].map((n) => badge(n, look(d[`v${n}`]), `PTPv${n}: ${STATE_WORDS[d[`v${n}`]] || d[`v${n}`] || "unknown"}`)));
}

// A Dante device with a frequency offset beyond this gets an amber dot. Two devices' crystals can differ by a few
// ppm, and trim can't bring both near zero.
const PULL_WARNING_PPB = 10000;

function consoleRows(devices) {
  if (!devices || devices.length === 0) return null;
  return el("ul", { class: "consoles" }, devices.map((d) => {
    const following = d.follows_this_virgil;
    const offset = d.clock_offset_ppb;
    const settling = d.servo && d.servo !== "synchronized";
    const state = !following ? "fault"
      : (settling || (offset !== null && offset !== undefined && Math.abs(offset) > PULL_WARNING_PPB) ? "amber" : "ok");
    return el("li", { class: "console" },
      el("span", { class: "console-name", title: [d.model, d.servo && `servo ${d.servo}`].filter(Boolean).join(", ") },
        el("span", { class: `dot ${state}` }), d.name),
      deviceBadges(d) || el("span", {}),
      el("span", {}, offset === null || offset === undefined ? (following ? "locked" : "not following") : ppm(offset)));
  }));
}

function clockFacts(clock) {
  if (!clock) return [];
  const facts = [];
  if (clock.phc_offset_ns !== undefined) {
    facts.push(`PHC ${duration(clock.phc_offset_ns)} from system clock, ${clock.phc_locked ? "locked" : "settling"}`);
  } else if (clock.phc_trim_ppm !== undefined) {
    facts.push(`PHC running free, trim ${clock.phc_trim_ppm.toFixed(3)} ppm`);
  }
  return facts;
}

function virgils() {
  // This Virgil and its members, as one list: name, state, leader, clock, consoles.
  const own = {
    name: status.name, self: true, state: status.state, leader: status.leader, clock: status.clock,
    dante_devices: status.dante_devices, heard_ago: 0, serving: status.serving,
    addresses: status.addresses, ptp_address: status.ptp_address, headhunter: status.headhunter,
  };
  const members = ((status.group || {}).members || []).map((m) => ({ ...m, self: false }));
  return [own, ...members];
}

// A Virgil's management address above its PTP address, small, in its card's top right corner.
// The management address opens that Virgil's web UI. The PTP address, where the web UI doesn't answer, is copied.
function addressBadge(v) {
  const mgmt = (v.addresses || [])[0];
  const ptp = v.ptp_address;
  if (!mgmt && !ptp) return null;
  if (replaying || !showControls) {  // a replay shows the addresses as they were, not live ones to open
    return el("span", { class: "address-badge", title: "Management and PTP addresses" },
      ...[["M", mgmt], ["P", ptp]].filter(([, a]) => a).map(([label, a]) => el("span", {}, `${label}: ${a}`)));
  }
  const parts = [];
  if (mgmt) {
    parts.push(el("a", { href: `https://${mgmt}/`, target: "_blank", rel: "noopener noreferrer",
      title: `Open ${v.name}'s web UI` }, `M: ${mgmt}`));
  }
  if (ptp) {
    parts.push(el("button", { type: "button", class: "copy", title: `Copy ${v.name}'s PTP address`,
      onclick: () => copyText(ptp) }, `P: ${ptp}`));
  }
  return el("span", { class: "address-badge" }, ...parts);
}

// Headhunter's page on a host, from where Headhunter says it is: {port, https}.
function headhunterLink(page, host) {
  return `${page.https ? "https" : "http"}://${host}:${page.port}/`;
}

// "HH" beside a Virgil's name while Headhunter runs on its box. It opens that Headhunter's page.
function headhunterBadge(v) {
  const page = v.headhunter;
  if (!page) return null;
  const host = v.self ? location.hostname : (v.addresses || [])[0];
  if (replaying || !showControls || !host) {
    return el("span", { class: "badge hh", title: "Headhunter runs here" }, "HH");
  }
  return el("a", { class: "badge hh", href: headhunterLink(page, host), target: "_blank", rel: "noopener noreferrer",
    title: `Open Headhunter on ${v.name}` }, "HH");
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    notice(`Copied ${text}`);
  } catch {
    notice(`Couldn't copy ${text}`, true);
  }
}

function renderChain() {
  const all = virgils();
  const leaders = all.filter((v) => v.state === "leader");
  const others = all.filter((v) => v.state !== "leader");
  const order = [...leaders, ...others];
  const parts = [];
  order.forEach((v, index) => {
    if (index > 0) {
      const clock = v.clock || {};
      const following = v.state === "follower" || v.state === "sync";
      const silent = v.heard_ago === null || v.heard_ago > QUIET_AFTER;
      parts.push(el("div", { class: `link${silent || !following ? " fault" : ""}`, "aria-hidden": "true" },
        el("span", { class: "link-figure" },
          following && clock.system_offset_ns !== undefined ? duration(clock.system_offset_ns) : "—"),
        el("span", { class: "link-line" }),
        el("span", { class: "link-detail" },
          following && clock.rms_offset_ns !== undefined ? `RMS ${magnitude(clock.rms_offset_ns)}`
            : (silent ? "not heard" : describeState(v.state, v.leader)))));
    }
    const silent = !v.self && (v.heard_ago === null || v.heard_ago > QUIET_AFTER);
    parts.push(el("article", { class: `node${v.state === "leader" ? " leader" : ""}${silent ? " silent" : ""}` },
      el("div", { class: "node-head" },
        el("p", { class: "node-name" }, v.name, v.self ? " (this Virgil)" : "", headhunterBadge(v)),
        addressBadge(v)),
      el("span", { class: "node-role" }, describeState(v.state, v.leader === status.name ? "this Virgil" : v.leader),
        " ", servingBadges(v.serving)),
      el("div", { class: "node-facts" }, clockFacts(v.clock).map((f) => el("p", {}, f))),
      consoleRows(v.dante_devices)));
  });
  replace("chain", parts);
}

function renderThisVirgil() {
  const can = session.logged_in;
  const managing = !status.observing;
  const clock = status.clock || {};
  const ptp = status.ptp || {};
  const auto = status.auto_trim || {};
  const parts = [];

  const facts = [];
  if (clock.source) {
    const source = clock.source.startsWith("PHC") ? "PHC" : (status.leader || clock.source);
    facts.push(`System clock following ${source}: ${duration(clock.system_offset_ns)}` +
      (clock.rms_offset_ns !== undefined ? `, RMS ${magnitude(clock.rms_offset_ns)}` : ""));
  }
  facts.push(...clockFacts(clock));
  if (ptp.interface && ptp.link_up === false) facts.push(`PTP interface ${ptp.interface} has no link`);
  else if (ptp.identity) facts.push(`PTP grandmaster ${ptp.identity}`);
  if (status.waiting_for_network) facts.push("Waiting for the management network before electing");
  if (status.observing) facts.push("Observing only: roles are set by hand with virgilctl");
  parts.push(el("div", { class: "facts" }, facts.map((f) => el("p", {}, f))));
  if (!can && !replaying) {
    parts.push(el("p", { class: "hint" }, session.password_set ? "Log in to make changes."
      : "Changes are off until a password is set: sudo virgilctl password"));
  }

  const actions = el("div", { class: "row" });
  const netaudio = status.netaudio;
  if (netaudio && netaudio.ui_port && !replaying) {
    actions.append(el("a", { class: "button", href: `https://${location.hostname}:${netaudio.ui_port}/`,
      target: "_blank", rel: "noopener noreferrer",
      title: can ? "netaudio, on this Virgil" : "Log in first: netaudio can change the Dante devices' settings" },
      "Open netaudio"));
  }
  if (status.headhunter && !replaying) {
    actions.append(el("a", { class: "button", href: headhunterLink(status.headhunter, location.hostname),
      target: "_blank", rel: "noopener noreferrer", title: "Headhunter, on this Virgil" }, "Open Headhunter"));
  }
  if (status.state === "follower") {
    actions.append(el("button", { class: "primary", disabled: !can || !managing,
      onclick: () => act("/api/v1/lead") }, "Become leader"));
  }
  if (status.state === "stopped") {
    actions.append(el("button", { disabled: !can || !managing, onclick: () => act("/api/v1/start") },
      "Start timing"));
  } else {
    actions.append(el("button", { disabled: !can || !managing, onclick: () => {
      if (confirm(`Stop ${status.name}'s timing services? Its Dante devices will lose their clock.`)) act("/api/v1/stop");
    } }, "Stop timing"));
  }
  if (showControls) parts.push(actions);

  parts.push(el("h3", {}, "Trim"));
  if (!showControls) {
    parts.push(el("p", {}, `${ppm(status.trim_ppb || 0)}, ${auto.enabled ? "adjusted automatically" : "set by hand"}`));
  }
  const trimField = draft("trim", "input", { type: "number", step: "0.1", "aria-label": "Trim in ppm",
    disabled: !can }, ((status.trim_ppb || 0) / 1000).toFixed(3));
  if (showControls) parts.push(el("div", { class: "row" },
    el("label", {}, trimField, " ppm"),
    el("button", { disabled: !can, onclick: () => {
      const value = Number(trimField.value);
      if (!Number.isFinite(value)) return;
      act("/api/v1/trim", { ppm: value }, `Trim set to ${value.toFixed(3)} ppm`)
        .then((data) => { if (data) delete drafts.trim; });
    } }, "Set trim"),
    el("label", { class: "check" },
      el("input", { type: "checkbox", checked: !!auto.enabled, disabled: !can,
        onchange: (event) => act("/api/v1/auto-trim", { enabled: event.target.checked },
          event.target.checked ? "Auto-trim on" : "Auto-trim off") }),
      "Adjust automatically")));
  if (status.group && showControls) {
    parts.push(el("p", { class: "hint" }, "Automatic adjustment is shared by every Virgil in the group."));
  }
  const last = auto.last;
  parts.push(el("p", { class: "hint" }, status.state !== "leader" ? "The trim is only used while this Virgil leads."
    : auto.paused ? `Auto-trim paused: ${auto.paused}`
    : last ? `Last automatic change: ${ppm(last.from_ppb)} to ${ppm(last.to_ppb)}, with the Dante devices at ${ppm(last.consoles_ppb)}`
    : "No automatic changes yet."));

  parts.push(...ptpv1Section(can));
  // A replay leaves out what describes this Virgil now: its clock against this device's, and its interfaces.
  if (!replaying) parts.push(...timeSection(can));
  // Two columns on a wide screen: running this Virgil on the left, setting it up on the right.
  const setup = replaying ? [] : interfacesSection(can);
  replace("this-virgil", el("div", { class: "this-columns" },
    el("div", { class: "this-column" }, parts), el("div", { class: "this-column" }, setup)));
}

// The Settings page: what's set once, away from what's watched and changed during a show. Not in a replay.
const onSettings = () => location.hash === "#settings" && showControls && !replaying;

function showPage() {
  const settings = onSettings();
  document.getElementById("main-page").hidden = settings;
  document.getElementById("settings-page").hidden = !settings;
  // On the Settings page, the Settings button goes back, as Back does.
  const link = document.getElementById("settings-link");
  link.hidden = !showControls || !!replaying;
  link.setAttribute("href", settings ? "#" : "#settings");
  link.title = settings ? "Back to the main page" : "";
  if (settings) link.setAttribute("aria-current", "page");
  else link.removeAttribute("aria-current");
}

function renderSettings() {
  const can = session.logged_in;
  const left = [...networkSection(can), ...(interfaces ? webInterfacesPart(can)
    : [el("h3", {}, "Web UI"), el("p", { class: "hint" }, "Loading…")])];
  const right = [...ntpSection(can), ...certificateSection(), ...softwareSection(can)];
  const parts = [];
  if (!can) {
    parts.push(el("p", { class: "hint" }, session.password_set ? "Log in to make changes."
      : "Changes are off until a password is set: sudo virgilctl password"));
  }
  parts.push(el("div", { class: "this-columns" },
    el("div", { class: "this-column" }, left), el("div", { class: "this-column" }, right)));
  replace("settings", ...parts);
}

// chrony's hardware timestamps on the management interface, and whether it may share the PTP interface's NIC.
function ntpSection(can) {
  const ntp = status.ntp || {};
  const save = (body, done) => act("/api/v1/ntp", body, done);
  const enabled = el("input", { type: "checkbox", checked: ntp.enabled !== false, disabled: !can,
    onchange: (event) => save({ enabled: event.target.checked },
      event.target.checked ? "Hardware timestamps for NTP on" : "Hardware timestamps for NTP off") });
  const share = el("input", { type: "checkbox", checked: !!ntp.share, disabled: !can || ntp.enabled === false,
    onchange: (event) => save({ share: event.target.checked },
      event.target.checked ? "chrony may share the PTP interface's NIC" : "chrony won't share the PTP interface's NIC") });
  const now = ntp.interface ? `chrony uses hardware timestamps on ${ntp.interface}${ntp.shared ? ", shared with ptp4l" : ""}.`
    : `chrony uses software timestamps: ${ntp.reason || "unknown"}.`;
  const awake = status.processor_awake || {};
  const keepAwake = el("input", { type: "checkbox", checked: awake.enabled !== false, disabled: !can,
    onchange: (event) => act("/api/v1/processor-awake", { enabled: event.target.checked },
      event.target.checked ? "Keeping the processors awake" : "Letting the processors sleep") });
  return [
    el("h3", {}, "Processor"),
    el("div", {}, el("label", { class: "check", title: "Waking from a sleep state delays software timestamps by up to hundreds of microseconds. Costs a few watts." },
      keepAwake, "Keep the processors out of deep sleep")),
    el("h3", {}, "NTP"),
    el("div", {}, el("label", { class: "check", title: "chrony timestamps NTP in hardware on the management interface, where it can." },
      enabled, "Hardware timestamps for NTP")),
    el("div", {}, el("label", { class: "check", title: "Lets chrony use the PTP interface's NIC as well, when it has at least 3 transmit timestamp slots, measured." },
      share, "Share the PTP interface's NIC")),
    el("p", { class: "hint" }, now),
    el("p", { class: "hint" }, "A change restarts chrony. On a follower, the clock then settles again."),
  ];
}

// [setting, label, hover, name in the warning when it's off]
const NETWORK_SWITCHES = [
  ["manage_lease_names", "Name the DHCP leases", "Each chosen interface asks the DHCP server for a name: <hostname>-ptp and <hostname>-mgmt.",
    "DHCP lease names"],
  ["manage_gateway", "Keep the default route off the PTP interface", "Adds nogateway for the PTP interface to dhcpcd.conf, and removes a default route through it.",
    "default route on the PTP interface"],
  ["offer_interface_setup", "Offer to set up missing interfaces", "Offers to add a DHCP setup for a chosen interface that /etc/network/interfaces doesn't bring up.",
    "interface setup"],
];

function networkSection(can) {
  const network = status.network || {};
  const parts = [el("h3", {}, "Network")];
  for (const [key, label, tip] of NETWORK_SWITCHES) {
    const box = el("input", { type: "checkbox", checked: network[key] !== false, disabled: !can,
      onchange: () => saveNetworkSwitch(key, box) });
    parts.push(el("div", {}, el("label", { class: "check", title: tip }, box, label)));
  }
  return parts;
}

async function saveNetworkSwitch(key, box) {
  const body = { [key]: box.checked };
  for (let attempt = 0; attempt < 2; attempt++) {
    const reply = await fetch("/api/v1/network", {
      method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-Virgil-Request": "1" }, body: JSON.stringify(body),
    });
    const data = await reply.json().catch(() => ({}));
    if (reply.status === 409 && data.needs === "accept" && attempt === 0) {
      if (!confirm(`${data.message} Turn it off?`)) { box.checked = true; return; }
      body.accept = true;
      continue;
    }
    if (!reply.ok) { box.checked = !box.checked; notice(data.error || "Couldn't change that", true); return; }
    status.network = { ...(status.network || {}), ...data };
    notice(box.checked ? "Turned on" : "Turned off");
    return;
  }
}

const ENFORCE = {
  ptpv2: { heading: "Enforce native PTPv2", name: "native PTPv2" },
  aes67: { heading: "Enforce AES67", name: "AES67 mode" },
};
const enforceTip = (name) => `Turns ${name} back on automatically whenever it's turned off.`;
const onOff = (value) => (value === null || value === undefined ? "Unknown" : value ? "On" : "Off");
const ppmValue = (ppb) => `${ppb >= 0 ? "+" : "-"}${Math.abs(ppb / 1000).toFixed(3)}`;

// Every console in the group, each with the Clock Box it's plugged into, whose settings it uses.
function groupConsoles() {
  const entries = (status.dante_devices || []).map((d) => ({
    d, box: { id: status.id, name: status.name, self: true, reachable: true }, settings: status.device_settings || {} }));
  for (const m of (status.group || {}).members || []) {
    const reachable = m.heard_ago !== null && m.heard_ago !== undefined && m.heard_ago <= QUIET_AFTER;
    for (const d of m.dante_devices || []) {
      entries.push({ d, box: { id: m.id, name: m.name, self: false, reachable }, settings: m.device_settings || {} });
    }
  }
  return entries;
}

function renderConsoles() {
  const can = session.logged_in;
  const entries = groupConsoles();
  const parts = [];
  if (entries.length === 0) {
    parts.push(el("p", { class: "hint" }, (status.ptp || {}).link_up === false
      ? "No Virgil in the group has found a Dante device."
      : "No Dante devices heard yet."));
  } else {
    parts.push(devicesTable(entries, can));
    for (const { d } of entries.filter((e) => !e.d.mac && showControls)) {
      parts.push(el("p", { class: "hint" },
        `${d.name}'s settings can't be enforced until Virgil knows its MAC address.`));
    }
  }
  replace("consoles", parts);
}

function devicesTable(entries, can) {
  const header = el("tr", {},
    el("th", { scope: "col", class: "name" }, "Device"),
    el("th", { scope: "col", title: "The Clock Box responsible for this device." }, "Clock Box"),
    ["Model", "Address", "PTPv2", "AES67", "Frequency offset (ppm)"].map((h) => el("th", { scope: "col" }, h)),
    el("th", { scope: "col", title: "What it's doing on each PTP version" }, "PTP"),
    Object.values(ENFORCE).map((e) => el("th", { scope: "col", title: enforceTip(e.name) }, e.heading)));
  const rows = entries.map(({ d, box, settings }) => {
    const wanted = settings[d.mac] || {};
    const enforce = (setting, on) => {
      const { name, heading } = ENFORCE[setting];
      if (!showControls) return el("td", { "data-label": heading }, onOff(!!on));
      const title = !box.reachable ? `${box.name} isn't being heard from. Its Dante devices can't be changed.`
        : enforceTip(name);
      return el("td", { "data-label": heading }, el("input", {
        type: "checkbox", checked: !!on, disabled: !can || !d.mac || !box.reachable, title,
        "aria-label": `${heading} on ${d.name}`,
        onchange: (event) => act("/api/v1/device",
          { mac: d.mac, setting, enabled: event.target.checked, ...(box.self ? {} : { virgil: box.id }) },
          event.target.checked ? `${box.name} will enforce ${d.name}'s ${name}`
            : `${box.name} will no longer enforce ${d.name}'s ${name}`),
      }));
    };
    return el("tr", {},
      el("th", { scope: "row", class: "name" }, d.name),
      el("td", { "data-label": "Clock Box", class: "box-cell" }, el("span", {}, box.name,
        box.self ? el("span", { class: "this-box" }, " (this Virgil)") : null)),
      el("td", { "data-label": "Model" }, d.model || ""),
      el("td", { "data-label": "Address" }, d.address),
      el("td", { "data-label": "PTPv2" }, onOff(d.ptpv2)),
      el("td", { "data-label": "AES67" }, onOff(d.aes67)),
      el("td", { "data-label": "Frequency offset (ppm)" }, d.clock_offset_ppb === null || d.clock_offset_ppb === undefined
        ? "" : ppmValue(d.clock_offset_ppb)),
      el("td", { "data-label": "PTP" }, deviceBadges(d) || ""),
      enforce("ptpv2", wanted.native_ptpv2),
      enforce("aes67", wanted.aes67));
  });
  return el("div", { class: "table-wrap" }, el("table", { class: "devices" }, el("thead", {}, header),
    el("tbody", {}, rows)));
}

function ptpv1Section(can) {
  const serving = status.serving;
  if (!serving) return [];
  const parts = [el("h3", {}, "PTPv1")];
  const modes = [["fallback", "When no device bridges PTPv2 into PTPv1"], ["always", "Always"],
    ["only", "Instead of PTPv2"], ["off", "Off"]];
  if (showControls) {
    const select = el("select", { "aria-label": "Serve PTPv1", disabled: !can });
    for (const [value, label] of modes) select.append(el("option", { value }, label));
    select.value = serving.v1_mode;
    select.addEventListener("change", () => act("/api/v1/ptpv1", { mode: select.value }, "PTPv1 setting saved"));
    parts.push(el("div", { class: "row" }, el("label", { class: "field" }, "Serve PTPv1", select)));
  } else {
    const mode = modes.find(([value]) => value === serving.v1_mode);
    parts.push(el("p", {}, `Serve PTPv1: ${mode ? mode[1] : serving.v1_mode}`));
  }
  const facts = [serving.switching ? "Switching over. The old protocol stops once the Dante devices have moved to the new one."
    : serving.v1 ? `Serving PTPv1: ${serving.v1_reason}` : `Standing by: ${serving.v1_reason}`];
  if (serving.v1_mode === "only" && !serving.switching) {
    facts.push("ptp4l isn't running: this Virgil is not serving PTPv2");
  }
  const stamps = serving.v1_timestamps;
  if (serving.v1 && stamps && stamps.send !== "none yet" && stamps.receive !== "none yet"
      && !(stamps.send === "hardware" && stamps.receive === "hardware")) {
    facts.push(stamps.send === stamps.receive ? `Using ${stamps.send} timestamps`
      : `Using ${stamps.send} timestamps when sending, and ${stamps.receive} timestamps when receiving`);
  }
  const slots = (status.ptp || {}).tx_slots;
  if (slots && !slots.can_share && serving.v1_mode !== "off" && serving.v1_mode !== "only") {
    facts.push(`${status.ptp.interface} ${slots.reason}: PTPv1 will use software transmit timestamps`);
  }
  if (serving.v1 && serving.v1_followers && serving.v1_followers.length) facts.push(`Followed by ${serving.v1_followers.join(", ")}`);
  parts.push(el("div", { class: "facts" }, facts.map((f) => el("p", {}, f))));
  return parts;
}

// Time: how far this Virgil's clock is from the device the page is open on, and setting the group's from it.
let timeOffset = null;  // this Virgil's clock minus the device's, in seconds
// The same, from every status refresh: Virgil's timestamps (when logging started, when an invite expires) are judged
// by Virgil's clock, not this device's, which may be seconds out.
let virgilAhead = 0;
const virgilNow = () => Date.now() / 1000 + virgilAhead;
let syncArmedUntil = 0;
let syncCancelledAt = 0;  // for a word of approval, briefly, in the warning's place
const GOOD_CHOICE_FOR = 3000;

async function measureTime() {
  try {
    const before = Date.now();
    const reply = await fetch("/api/v1/time", { credentials: "same-origin", cache: "no-store" });
    const after = Date.now();
    const { now } = await reply.json();
    timeOffset = now - (before + after) / 2000;  // allowing for the round trip
  } catch {
    timeOffset = null;
  }
  return timeOffset;
}

function spanOfTime(seconds) {
  const s = Math.abs(seconds);
  if (s < 60) return `${s.toFixed(1)} s`;
  const days = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
  if (days) return `${days} ${days === 1 ? "day" : "days"} ${h} h`;
  if (h) return `${h} h ${m} min`;
  return `${m} min ${Math.round(s % 60)} s`;
}

// This Virgil's version, a newer one if GitHub has it, and members running other versions (see virgil.updates).
// Nothing is installed from here: updating a Clock Box is always someone's deliberate choice.
const RELEASES = "https://github.com/BRCook/dante-virgil/releases/";

// As virgil.features.describe says it.
function featureText(state) {
  const waiting = (state.waiting_for || []).map((w) => [w.name || "?", w.version]);
  if (!state.on) {
    if (!waiting.length) return `${state.label}: about to switch on`;
    return `${state.label}: waiting for ` + waiting.map(([name, version]) => version
      ? `${name} to be updated (it runs ${version})` : `${name} to be heard from`).join(", and ");
  }
  const tooOld = waiting.filter(([, version]) => version).map(([name, version]) => `${name} runs ${version}`);
  return tooOld.length ? `${state.label}: on, but ${tooOld.join(", and ")}, which doesn't support it: update it`
    : `${state.label}: on`;
}

function softwareSection(can) {
  const found = status.updates || {};
  const parts = [el("h3", {}, "Software"), el("p", {}, `Virgil ${status.version}`)];
  if (showControls && found.available && typeof found.url === "string" && found.url.startsWith(RELEASES)) {
    parts.push(el("p", { class: "update" }, el("strong", {}, `Virgil ${found.latest} is available. `),
      el("a", { href: found.url, target: "_blank", rel: "noopener noreferrer" }, "Release notes")));
  }
  // netaudio's own check, read from brcook-netaudio (GET /updates). It's upgraded on its own, with its own command.
  const netaudio = (status.netaudio || {}).updates;
  if (netaudio && netaudio.running && netaudio.running !== "unknown") parts.push(el("p", {}, `netaudio ${netaudio.running}`));
  if (showControls && netaudio && netaudio.available) {
    parts.push(el("p", { class: "update" }, el("strong", {}, `netaudio ${netaudio.latest} is available. `),
      netaudio.url ? el("a", { href: netaudio.url, target: "_blank", rel: "noopener noreferrer" }, "Release notes") : null));
    parts.push(el("p", { class: "hint" }, "Upgrade it on this Virgil with ", el("code", {}, netaudio.upgrade), "."));
  }
  for (const member of ((status.group || {}).members || [])) {
    if (member.version && member.version !== status.version) {
      parts.push(el("p", { class: "hint" }, `${member.name} runs Virgil ${member.version}.`));
    }
  }
  // The group's features (see virgil.features): each on, or waiting for a member to be updated or heard from.
  for (const state of status.features || []) {
    const text = featureText(state);
    parts.push(el("p", { class: text.endsWith(": on") ? "hint" : "update" }, text));
  }
  if (!showControls) return parts;  // checking for updates is about a Virgil now
  const checking = el("input", { type: "checkbox", checked: found.enabled !== false, disabled: !can,
    onchange: (event) => act("/api/v1/check-updates", { enabled: event.target.checked },
      event.target.checked ? "Checking for updates" : "Won't check for updates") });
  parts.push(el("label", { class: "check", title: "Checks GitHub once a day for a newer release. Nothing is downloaded or installed." }, checking, "Check for updates daily"));
  if (found.enabled !== false && found.checked) {
    parts.push(el("p", { class: "hint" }, found.error
      ? `Couldn't reach GitHub at ${clockTime(found.checked)}. It'll try again tomorrow.`
      : `Last checked at ${clockTime(found.checked)}.`));
  }
  return parts;
}

function timeSection(can) {
  const parts = [el("h3", {}, "Time")];
  if (timeOffset === null) return [...parts, el("p", { class: "hint" }, "Comparing with your device…")];
  const agrees = Math.abs(timeOffset) < 0.5;
  parts.push(el("p", { class: agrees ? "" : "caution" }, agrees
    ? "This Virgil's clock agrees with your device."
    : `This Virgil is ${spanOfTime(timeOffset)} ${timeOffset < 0 ? "behind" : "ahead of"} your device.`));
  const armed = Date.now() < syncArmedUntil;
  if (armed) {
    parts.push(el("div", { class: "danger-warning", role: "alert" },
      "YOU WILL ABSOLUTELY UNDOUBTEDLY AND UNEQUIVOCALLY CAUSE AUDIO TO STOP FLOWING FOR A FEW SECONDS IF YOU PRESS THIS BUTTON AGAIN"));
  } else if (Date.now() - syncCancelledAt < GOOD_CHOICE_FOR) {
    parts.push(el("div", { class: "good-choice", role: "status" }, "Good choice!"));
  }
  parts.push(el("div", { class: "row" },
    el("button", { class: armed ? "danger" : "", disabled: !can || agrees, onclick: async () => {
      if (Date.now() >= syncArmedUntil) {
        syncArmedUntil = Date.now() + 15000;
        renderThisVirgil();
        setTimeout(() => { syncArmedUntil = 0; renderThisVirgil(); }, 15000);
        return;
      }
      syncArmedUntil = 0;
      const offset = await measureTime();  // measured again, just before
      if (offset === null) return notice("Couldn't compare the clocks", true);
      const data = await act("/api/v1/time/sync", { delta: -offset }, "Done");
      if (data) {
        const others = data.resynchronised && data.resynchronised.length ? `; ${data.resynchronised.join(", ")} resynchronising` : "";
        notice(`Moved the group's clock by ${spanOfTime(data.moved_by)} on ${data.leader}${others}`);
        setTimeout(() => measureTime().then(renderThisVirgil), 3000);
      }
      renderThisVirgil();
    } }, "Sync time"),
    armed ? el("button", { onclick: () => {
      syncArmedUntil = 0;
      syncCancelledAt = Date.now();
      renderThisVirgil();
      setTimeout(renderThisVirgil, GOOD_CHOICE_FOR + 50);
    } }, "Cancel") : null));
  if (!armed) {
    parts.push(el("p", { class: "hint" }, "Sets every Virgil in the group to your device's time. Dante devices must re-lock. ", el("strong", {}, "This will interrupt audio.")));
  }
  return parts;
}

// The web certificate, for the ports people browse to, if someone has imported one.
function certificateSection() {
  const cert = status.web_certificate;
  const parts = [el("h3", {}, "Web certificate")];
  if (!cert && replaying) return [...parts, el("p", {}, "No certificate imported")];
  if (!cert) {
    parts.push(el("p", { class: "hint" }, "To use a custom certificate, run the following on this Virgil:"),
      el("p", { class: "command" }, el("code", {}, "sudo virgilctl tls import-web --cert fullchain.pem --key privkey.pem")));
    return parts;
  }
  const until = new Date(cert.not_after * 1000).toLocaleDateString([], { year: "numeric", month: "short", day: "numeric" });
  const names = cert.names.map((n) => n.replace(/^(IP Address|DNS):/, "")).join(", ");
  parts.push(el("div", { class: "facts" },
    el("p", {}, `${cert.subject}, issued by ${cert.issuer}${cert.self_signed ? " (self-signed)" : ""}`),
    el("p", { class: cert.days_left < 30 ? "caution" : "" }, `Valid until ${until} (${Math.max(0, Math.floor(cert.days_left))} days)`),
    el("p", {}, `Covers ${names || "no names at all"}`)));
  return parts;
}

// Interfaces: fetched when the page opens and after a change, not on every refresh.
let interfaces = null;
async function loadInterfaces() {
  try {
    const reply = await fetch("/api/v1/interfaces", { credentials: "same-origin", cache: "no-store" });
    interfaces = await reply.json();
  } catch {
    interfaces = null;
  }
}

function interfaceLabel(i) {
  // The name, the VLAN it is, the NIC type where Virgil knows it, and the driver.
  const vlan = i.vlan ? (i.vlan.id ? `VLAN ${i.vlan.id} on ${i.vlan.parent}` : `VLAN on ${i.vlan.parent}`) : null;
  if (!i.physical) return `${i.name} (${vlan || "virtual"})`;
  const facts = [vlan, i.nic || (i.profile ? i.profile.description : null), i.driver].filter(Boolean);
  return facts.length ? `${i.name} (${facts.join(", ")})` : i.name;
}

function interfaceFacts(i, forPtp) {
  // What's worth knowing about the chosen interface, as a small table under its dropdown: [label, value, look, hover].
  if (!i) return [];
  const facts = [];
  if (forPtp) {
    facts.push(["Timestamping", i.timestamping === "hardware" ? "Hardware" : "Software only",
      i.timestamping === "hardware" ? "" : "caution"]);
  }
  if (forPtp && i.tx_slots) {
    const slots = i.tx_slots;
    const value = slots.count === null ? "Unknown, so treated as 1"
      : slots.count === 0 ? "None (no hardware transmit timestamps)"
        : slots.short.replace(/ TX slots?/, "");
    facts.push(["TX slots", value, slots.can_share ? "" : "caution",
      `${slots.description}. PTPv1 and PTPv2 can share the NIC's transmit timestamps only if it has more than one `
        + "transmit slot."]);
  }
  if (!i.link_up) facts.push(["Link", "None", "caution"]);
  if (i.configured === false) {
    facts.push(["Set up in OS", "No", "caution",
      "Not set up in /etc/network/interfaces: this interface will not come up after a reboot"]);
  }
  const lease = (status && status.dhcp_names || {})[forPtp ? "ptp" : "mgmt"];
  if (lease) facts.push(["DHCP name", lease, "", "The name this interface gives the DHCP server"]);
  return facts.map(([label, value, look, hover]) => el("div", { class: "fact", title: hover || "" },
    el("dt", {}, label), el("dd", { class: look || "" }, value)));
}

function interfacesSection(can) {
  const parts = [el("h3", {}, "Interfaces")];
  if (!interfaces) return [...parts, el("p", { class: "hint" }, "Loading…")];
  const byName = (name) => interfaces.interfaces.find((i) => i.name === name);
  const choose = (key, label, options, current) => {
    const forPtp = key === "ptp";
    const select = el("select", { "aria-label": label, disabled: !can });
    if (!current) select.append(el("option", { value: "" }, "Choose…"));
    for (const i of options) select.append(el("option", { value: i.name }, interfaceLabel(i)));
    select.value = key in drafts ? drafts[key] : (current || "");
    const facts = el("dl", { class: "interface-facts", "aria-live": "polite" }, interfaceFacts(byName(select.value), forPtp));
    select.addEventListener("change", () => {
      drafts[key] = select.value;
      facts.replaceChildren(...interfaceFacts(byName(select.value), forPtp));
    });
    const row = el("div", { class: "interface-choice" }, el("label", { class: "field" }, label, select), facts);
    return { select, row };
  };
  const ptp = choose("ptp", "PTP (faces the Dante devices)",
    interfaces.interfaces.filter((i) => i.ptp_capable), interfaces.ptp_interface);
  const mgmt = choose("mgmt", "Management (communicates with other Virgils)",
    interfaces.interfaces, interfaces.mgmt_interface);
  parts.push(
    ptp.row,
    mgmt.row,
    el("p", { class: "hint" }, "Saving restarts Virgil. Changing the PTP interface resets the clock, and Dante devices must re-lock. ", el("strong", {}, "This will interrupt audio.")),
    el("div", { class: "row" }, el("button", { disabled: !can,
      onclick: () => saveInterfaces(ptp.select.value, mgmt.select.value) }, "Save interfaces")));
  const probing = el("input", { type: "checkbox", checked: (status.ptp || {}).probe_timestamps !== false, disabled: !can,
    onchange: (event) => act("/api/v1/probe-timestamps", { enabled: event.target.checked },
      event.target.checked ? "Will probe timestamp slots at the next setup" : "Won't probe timestamp slots") });
  parts.push(el("label", { class: "check", title: "During a setup from scratch, Virgil measures how many transmit timestamps the PTP "
    + "interface's NIC can hold." }, probing, "Probe timestamp slots at boot"));
  return parts;
}

// Where the web UI answers: every interface but the PTP one, or the ones picked. Management always answers.
function webInterfacesPart(can) {
  const chosen = "web_interfaces" in drafts ? drafts.web_interfaces : (interfaces.web_interfaces || "all");
  const picked = new Set(Array.isArray(chosen) ? chosen : []);
  const everything = el("input", { type: "radio", name: "web-interfaces", checked: chosen === "all", disabled: !can });
  const some = el("input", { type: "radio", name: "web-interfaces", checked: chosen !== "all", disabled: !can });
  const boxes = interfaces.interfaces.filter((i) => i.name !== "lo").map((i) => {
    const mgmt = i.name === interfaces.mgmt_interface;
    const ptp = i.name === interfaces.ptp_interface && !mgmt;
    const box = el("input", { type: "checkbox", value: i.name, checked: mgmt || picked.has(i.name),
      disabled: !can || mgmt || chosen === "all" });
    return el("label", { class: "check" }, box, i.name, mgmt ? " (management)" : ptp ? " (PTP)" : "");
  });
  const list = el("div", { class: "web-interfaces" }, ...boxes);
  const current = () => everything.checked ? "all"
    : [...list.querySelectorAll("input:checked")].map((box) => box.value).filter((n) => n !== interfaces.mgmt_interface);
  const changed = () => {
    drafts.web_interfaces = current();
    for (const box of list.querySelectorAll("input")) {
      box.disabled = !can || everything.checked || box.value === interfaces.mgmt_interface;
    }
  };
  everything.addEventListener("change", changed);
  some.addEventListener("change", changed);
  list.addEventListener("change", changed);
  return [
    el("h3", {}, "Web UI"),
    el("div", {}, el("label", { class: "check" }, everything, "All interfaces except PTP")),
    el("div", {}, el("label", { class: "check" }, some, "Only these:")),
    list,
    el("div", { class: "row" }, el("button", { disabled: !can, onclick: () => saveWebInterfaces(current()) }, "Save")),
  ];
}

async function saveWebInterfaces(setting) {
  const body = { web_interfaces: setting };
  for (let attempt = 0; attempt < 2; attempt++) {
    const reply = await fetch("/api/v1/web-interfaces", {
      method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-Virgil-Request": "1" }, body: JSON.stringify(body),
    });
    const data = await reply.json().catch(() => ({}));
    if (reply.status === 409 && data.needs === "ptp") {
      if (!confirm(data.message)) return;
      body.accept_ptp = true;
      continue;
    }
    if (!reply.ok) return notice(data.error || `refused (${reply.status})`, true);
    delete drafts.web_interfaces;
    notice("Saved");
    await loadInterfaces();
    return refresh();
  }
}

async function saveInterfaces(ptp, mgmt) {
  if (!ptp || !mgmt) return notice("Choose both interfaces first", true);
  if (interfaces && interfaces.ptp_interface && ptp !== interfaces.ptp_interface &&
      !confirm(`Change the PTP interface to ${ptp}? This resets the clock, and Dante devices must re-lock. `
        + "This will interrupt audio.")) {
    return;
  }
  const body = { ptp_interface: ptp, mgmt_interface: mgmt };
  for (let attempt = 0; attempt < 4; attempt++) {
    const reply = await fetch("/api/v1/interfaces", {
      method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-Virgil-Request": "1" }, body: JSON.stringify(body),
    });
    const data = await reply.json().catch(() => ({}));
    if (reply.status === 409 && data.needs === "software") {
      if (!confirm(`${data.message}\n\nUse it anyway?`)) return;
      body.accept_software = true;
      continue;
    }
    if (reply.status === 409 && data.needs === "profile") {
      body.accept_profile = confirm(data.message);
      continue;
    }
    if (reply.status === 409 && data.needs === "stanza") {
      body.add_stanzas = confirm(data.message);
      continue;
    }
    if (!reply.ok) return notice(data.error || `refused (${reply.status})`, true);
    delete drafts.ptp;
    delete drafts.mgmt;
    notice(data.message || "Saved");
    if (data.restarting) setTimeout(() => loadInterfaces().then(refresh), 6000);
    return;
  }
}

// A member heard from recently needs no mention; one that's gone quiet does.
function silence(heardAgo) {
  if (heardAgo !== null && heardAgo <= QUIET_AFTER) return null;
  return el("span", { class: "stale" },
    heardAgo === null ? " not heard from" : ` not heard for ${Math.round(heardAgo)} s`);
}

function renderGroup() {
  const can = session.logged_in;
  const group = status.group;
  const parts = [];
  if (!group && !showControls) {
    parts.push(el("p", {}, "This Virgil isn't in a group."));
  } else if (!group) {
    parts.push(el("p", {}, "This Virgil isn't in a group."));
    parts.push(el("div", { class: "row" }, el("button", { disabled: !can,
      onclick: () => act("/api/v1/group/create", {}, "Group created") }, "Create a group")));
    const token = draft("join", "textarea", { "aria-label": "Invite token",
      placeholder: "Paste an invite token from a member", disabled: !can });
    parts.push(el("h3", {}, "Join a group"), token,
      el("div", { class: "row" }, el("button", { class: "primary", disabled: !can, onclick: async () => {
        const data = await act("/api/v1/group/join", { token: token.value.trim() });
        if (data) {
          delete drafts.join;
          notice(`Joined, with ${data.members.join(", ")}`);
        }
      } }, "Join group")));
  } else {
    if (group.removed_notice) {
      parts.push(el("div", { class: "warning fault", role: "alert" }, `${group.removed_notice}.`,
        showControls ? " Leave the group to carry on alone." : ""));
    }
    parts.push(el("ul", { class: "plain members" }, group.members.map((m) => el("li", {},
      el("strong", {}, m.name), " ",
      el("span", { class: "hint" },
        describeState(m.state, m.leader === status.name ? "this Virgil" : m.leader) +
        (m.addresses && m.addresses.length ? `, at ${m.addresses.join(", ")}` : "")),
      silence(m.heard_ago), " ",
      !showControls ? null : el("button", { class: "small", disabled: !can, onclick: async () => {
        if (!confirm(`Remove ${m.name} from the group? It can only rejoin with a new invite.`)) return;
        await act("/api/v1/group/remove", { id: m.id },
          `Removed ${m.name} from the group. It still holds the web password's hash: change the password with `
            + "sudo virgilctl password");
      } }, "Remove from group")))));
    if (group.members.length === 0) parts.push(el("p", { class: "hint" }, "No other members yet."));
    if (showControls) parts.push(el("div", { class: "row" }, el("button", { disabled: !can, onclick: async () => {
      const data = await act("/api/v1/group/invite", { minutes: 60 }, "Invite made");
      if (data) { lastInvite = data; renderGroup(); }
    } }, "Make an invite"),
    el("button", { disabled: !can, onclick: async () => {
      if (!confirm("Leave the group? This Virgil can only rejoin with a new invite.")) return;
      await act("/api/v1/group/leave", {}, "Left the group");
    } }, "Leave group")));
    if (lastInvite && !replaying) {
      const field = el("textarea", { readonly: true, "aria-label": "Invite token" });
      field.value = lastInvite.token;
      const until = new Date(lastInvite.expires * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
      parts.push(field, el("div", { class: "row" },
        el("button", { onclick: async () => {
          try { await navigator.clipboard.writeText(lastInvite.token); notice("Copied"); }
          catch { field.select(); notice("Select the token and copy it"); }
        } }, "Copy"),
        el("span", { class: "hint" }, `Works once, until ${until}. Paste it into the new Virgil's page.`)));
    }
  }
  const others = status.other_virgils || [];
  if (others.length) {
    parts.push(el("h3", {}, "Other Virgils nearby"), el("ul", { class: "plain" }, others.map((o) =>
      el("li", {}, el("strong", {}, o.name), " ", el("span", { class: "hint" },
        `${o.group_id ? `in group ${o.group_id.slice(0, 8)}` : "not in a group"}, at ${o.addresses.join(", ")}`)))));
  }
  replace("group", parts);
}

// Alerts: lost locks, mutes and audio problems, from every Virgil in the group.
function clockTime(value) {
  const moment = typeof value === "number" ? new Date(value * 1000) : new Date(value);
  return Number.isNaN(moment.getTime()) ? "" : moment.toLocaleTimeString([], { hour12: false });
}

function collectAlerts() {
  const all = ((status.alerts || {}).open || []).map((a) => ({ ...a, virgil: null }));
  for (const m of (status.group || {}).members || []) {
    for (const a of m.alerts || []) all.push({ ...a, virgil: m.name });
  }
  return all;
}

// One bar per console, however many alerts it has, and at most a few bars:
// the banner has to stay a glance, not a page.
const MOST_BARS = 3;
// The cause before its effects: a lost lock is why audio mutes.
const ORDER = ["LOCK LOST", "AUDIO MUTED", "LATE PACKETS", "RECEIVE PROBLEM", "SUBSCRIPTION FAILED"];
const rank = (label) => (ORDER.includes(label) ? ORDER.indexOf(label) : ORDER.length);

function renderAlerts(alerts) {
  const byDevice = new Map();
  for (const a of alerts) {
    const key = `${a.virgil || ""}/${a.device}`;
    if (!byDevice.has(key)) byDevice.set(key, []);
    byDevice.get(key).push(a);
  }
  const groups = [...byDevice.values()].sort((x, y) =>
    (y.some((a) => a.severity === "error") - x.some((a) => a.severity === "error")));
  const bars = groups.slice(0, MOST_BARS).map((group) => {
    const first = group[0];
    const severe = group.some((a) => a.severity === "error");
    const labels = [...new Set(group.map((a) => a.label))].sort((x, y) => rank(x) - rank(y)).join(", ");
    const earliest = group.map((a) => a.since).filter(Boolean).sort()[0];
    const detail = group.length === 1
      ? `${first.title}${first.summary ? `. ${first.summary}` : ""}`
      : group.map((a) => a.title).join("; ");
    return el("div", { class: severe ? "alert" : "alert caution-alert" },
      el("strong", { class: "alert-label" }, labels),
      el("span", { class: "alert-text" }, `${first.device}${first.virgil ? ` (on ${first.virgil})` : ""}: ${detail}`),
      earliest ? el("span", { class: "alert-since" }, `since ${clockTime(earliest)}`) : null);
  });
  const hidden = groups.slice(MOST_BARS).reduce((n, group) => n + group.length, 0);
  if (hidden) {
    bars.push(el("p", { class: "alert-more" }, el("a", { href: "#events-heading" },
      `and ${hidden} more ${hidden === 1 ? "alert" : "alerts"}: see Events`)));
  }
  replace("alerts", bars);
}

const EVENTS_SHOWN = 10;
let eventsExpanded = false;

function renderEvents() {
  const alerts = status.alerts;
  // Alerts and the group's events, in one history, newest first (an older virgild only had alerts).
  const events = status.events || (alerts && alerts.recent) || [];
  const recovering = ((alerts && alerts.recovering) || []).map((a) => el("p", { class: "hint" },
    `${a.device} recovered from "${a.title}". The device reports that it's synchronised.`));
  const notes = [];
  if (!alerts) notes.push(el("p", { class: "hint" }, "Alerts need netaudio running on this Virgil."));
  else if (alerts.supported === false) {
    notes.push(el("p", { class: "hint" }, "Alerts require netaudio 2.0.0 or later."));
  }
  if (!events.length) {
    return replace("events", ...recovering, ...notes, el("p", { class: "hint" }, "Nothing has happened yet."));
  }
  const line = (e) => (e.event === "group"
    ? [el("strong", { class: "group-event" }, e.label), ` ${e.title}`]
    : [el("strong", { class: e.event === "opened" && e.severity === "error" ? "stale" : "" },
      e.event === "opened" ? e.label : `${e.label} ${e.event}`),
    ` ${e.device}: ${e.title}`,
    e.lasted_s !== undefined ? el("span", { class: "hint" }, ` (lasted ${Math.round(e.lasted_s)} s)`) : null]);
  // The latest few; the rest on request. A long history doesn't bury what's below.
  const shown = eventsExpanded ? events : events.slice(0, EVENTS_SHOWN);
  const more = events.length - shown.length;
  replace("events", ...recovering, el("ul", { class: "plain events" }, shown.map((e) => el("li", {},
    el("span", { class: "event-time" }, clockTime(e.t)), " ", ...line(e)))),
  more > 0 || eventsExpanded && events.length > EVENTS_SHOWN
    ? el("button", { onclick: () => { eventsExpanded = !eventsExpanded; renderEvents(); } },
      eventsExpanded ? "Show the latest only" : `Show all ${events.length}`)
    : null, ...notes);
}

// Recording: everything from a test session, from this Virgil and the group, as one file.
let recordings = [];
async function loadRecordings() {
  if (!session.logged_in) { recordings = []; return; }
  try {
    const reply = await fetch("/api/v1/recordings", { credentials: "same-origin", cache: "no-store" });
    recordings = reply.ok ? (await reply.json()).recordings : [];
  } catch { recordings = []; }
}

function download(url) {
  const link = el("a", { href: url, download: "" });
  document.body.append(link);
  link.click();
  link.remove();
}

const megabytes = (bytes) => `${(bytes / 1048576).toFixed(bytes < 104857600 ? 1 : 0)} MB`;

// How long since a time: until now, or until the moment a replay shows.
function elapsed(since) {
  const seconds = Math.max(0, Math.round((replaying && replaying.shown ? replaying.shown : virgilNow()) - since));
  const h = Math.floor(seconds / 3600), m = Math.floor((seconds % 3600) / 60), s = seconds % 60;
  return h ? `${h} h ${m} min` : m ? `${m} min ${s} s` : `${s} s`;
}

// How much each Virgil taking part has written so far: this one, then its members.
function recordingSizes(rec) {
  if (!rec.here) return `${megabytes(rec.size || 0)} so far on this Virgil (before compression)`;
  const others = ((status.group || {}).members || []).filter((m) => m.recording && m.recording.active)
    .map((m) => `${megabytes(m.recording.size || 0)} on ${m.name}`);
  return [`${megabytes(rec.size || 0)} so far`, ...others].join(", ")
    + " (before compression)";
}

// The figures that change as logging runs (how long, how big), updated where they are, without redrawing the
// section and its buttons.
function updateRecordingLive() {
  const rec = status && status.recording;
  if (!rec || !rec.active) return;
  for (const span of document.querySelectorAll("#recording .recording-elapsed")) span.textContent = elapsed(rec.since);
  const sizes = document.getElementById("recording-sizes");
  if (sizes) sizes.textContent = recordingSizes(rec);
}

function renderRecording() {
  const can = session.logged_in;
  const rec = status.recording;
  if (!rec) return replace("recording", el("p", { class: "hint" }, "Logging isn't available."));
  const parts = [];
  if (!rec.active && !showControls) {
    parts.push(el("p", {}, "Not logging"));
  } else if (!rec.active) {
    const group = el("input", { type: "checkbox", checked: true, disabled: !can });
    parts.push(el("div", { class: "row" },
      el("button", { class: "primary", disabled: !can, onclick: async () => {
        await act("/api/v1/recording/start", { group: group.checked }, "Logging");
      } }, "Start logging"),
      el("label", { class: "check" }, group, "Log the other Virgils in the group too")));
    if (!replaying) {
      parts.push(el("p", { class: "hint" }, can
        ? "Logs system performance data every 2 seconds. No audio."
        : "Log in to start logging."));
    }
  } else if (!rec.here) {
    parts.push(el("p", {}, el("strong", {}, `Logging since ${clockTime(rec.since)}`),
      " (", el("span", { class: "recording-elapsed" }, elapsed(rec.since)),
      showControls ? "), started from another Virgil's page. Stop it there to get the file." : "), started from another Virgil"));
    parts.push(el("p", { class: "hint", id: "recording-sizes" }, recordingSizes(rec)));
  } else {
    const note = draft("note", "input", { type: "text", "aria-label": "Note", placeholder: "What just happened?",
      maxlength: "500", disabled: !can, class: "note-field" });
    const addNote = async () => {
      const text = note.value.trim();
      if (!text) return;
      const data = await act("/api/v1/recording/note", { text }, "Noted");
      if (!data) return;
      // act() refreshes before returning, and a new note redraws this section: the box on the page by now may be a
      // new one, refilled from the draft. Clear whichever is there, if it still holds what was sent.
      delete drafts.note;
      for (const field of [note, document.querySelector(".note-field")]) {
        if (field && field.value.trim() === text) field.value = "";
      }
    };
    note.addEventListener("keydown", (event) => { if (event.key === "Enter") addNote(); });
    parts.push(el("p", {}, el("strong", { class: "stale" }, "● "), el("strong", {}, `Logging since ${clockTime(rec.since)}`),
      " (", el("span", { class: "recording-elapsed" }, elapsed(rec.since)), ")",
      rec.notes ? `, ${rec.notes} ${rec.notes === 1 ? "note" : "notes"}` : ""));
    parts.push(el("p", { class: "hint", id: "recording-sizes" }, recordingSizes(rec)));
    if (showControls) parts.push(el("div", { class: "row" }, note, el("button", { disabled: !can, onclick: addNote }, "Add note")));
    if (showControls) parts.push(el("div", { class: "row" }, el("button", { class: "primary", disabled: !can, onclick: async () => {
      notice("Stopping, and gathering the logs…");
      const data = await act("/api/v1/recording/stop", {}, "Logs saved");
      if (data && data.download) { download(data.download); await loadRecordings(); renderRecording(); }
    } }, "Stop logging and download")));
  }
  if (can && recordings.length) {
    parts.push(el("h3", {}, "Saved logs"));
    parts.push(el("ul", { class: "plain recordings" }, recordings.map((r) => el("li", {},
      el("span", {}, r.name),
      el("span", { class: "hint" }, `${megabytes(r.size)}, ${new Date(r.modified * 1000).toLocaleString([], { hour12: false })}`),
      el("a", { class: "button", href: `/api/v1/recordings/${encodeURIComponent(r.name)}`, download: "" }, "Download"),
      el("button", { onclick: () => showSummary(r.name) }, "Summary"),
      el("button", { onclick: () => startReplay(r.name) }, "Replay"),
      el("button", { onclick: async () => {
        if (!confirm(`Delete ${r.name}?`)) return;
        if (await act("/api/v1/recordings/delete", { name: r.name }, "Deleted")) { await loadRecordings(); renderRecording(); }
      } }, "Delete")))));
    if (recordings.length > 1) {
      parts.push(el("div", { class: "row" }, el("button", { onclick: async () => {
        if (!confirm(`Delete all ${recordings.length} logs?`)) return;
        if (await act("/api/v1/recordings/delete", { all: true }, "Deleted")) { await loadRecordings(); renderRecording(); }
      } }, "Delete all")));
    }
  }
  if (shownSummary) parts.push(...summaryView(shownSummary));
  replace("recording", parts);
}

// A saved log's summary (see virgil.summary), shown beneath the list.
let shownSummary = null;

async function showSummary(name) {
  try {
    const response = await fetch(`/api/v1/recordings/${encodeURIComponent(name)}/summary`);
    const data = await response.json();
    if (!response.ok) { notice(data.error || "Couldn't load the summary", true); return; }
    shownSummary = { name, data };
    summaryUnits.clear();
  } catch {
    notice("Couldn't load the summary", true);
    return;
  }
  renderRecording();
}

const SUMMARY_CHARTS = { offset: "Clock offset from the leader", phc: "PHC offset from system clock", trim: "Trim",
  latency: "Receive latency", late: "Late packets", console: "Frequency offset", rtt: "Ping round trip",
  jitter: "Ping jitter", loss: "Ping packet loss" };
// Status adds what the graphs don't have. (Its offset from the leader and PHC offset are the graphs' too.)
const SUMMARY_CLOCK = { rms_offset_ns: ["Clock RMS offset", "ns"], skew_ppm: ["Clock skew", "ppm"],
  frequency_ppm: ["Clock frequency", "ppm"] };
const SUMMARY_SECTIONS = [["Dante devices", ["latency", "late", "console"]], ["Ping", ["rtt", "jitter", "loss"]],
  ["Clock", ["offset", "phc", "trim"]]];
const SUMMARY_COLUMNS = ["min", "p1", "p5", "median", "mean", "p95", "p99", "max", "stdev"];

const plural = (n, noun) => `${n} ${noun}${n === 1 ? "" : "s"}`;
const SUMMARY_TIME_UNITS = [["ns", 1], ["µs", 1e3], ["ms", 1e6]];
const summaryUnits = new Map();  // a time row's chosen unit, kept while the summary is open (it's redrawn often)

function summaryRow(key, label, unit, stats, extra) {
  let divisor = 1, name = { per_s: "/s", percent: "%" }[unit] || unit || "";
  if (unit === "ns") {
    // Units from the typical value (the median): one outlier can't put a row in different units from its
    // neighbours; clicking the unit cycles the row through ns, µs and ms.
    const chosen = SUMMARY_TIME_UNITS.find(([n]) => n === summaryUnits.get(key));
    [name, divisor] = chosen || [...SUMMARY_TIME_UNITS].reverse().find(([, d]) => Math.abs(stats.median) >= d * 10 || d === 1);
  }
  const number = (v) => {
    const x = v / divisor;
    if (unit === "percent") return x.toFixed(2);  // to hundredths of a percent
    return Math.abs(x) >= 1000 ? Math.round(x).toLocaleString("en")
      : Math.abs(x) < 1 ? Number(x.toPrecision(3)).toString() : x.toFixed(2);
  };
  const unitCell = unit === "ns"
    ? el("td", {}, el("button", { class: "unit-cycle", title: "Change the unit", onclick: () => {
      const at = SUMMARY_TIME_UNITS.findIndex(([n]) => n === name);
      summaryUnits.set(key, SUMMARY_TIME_UNITS[(at + 1) % SUMMARY_TIME_UNITS.length][0]);
      renderRecording();
    } }, name))
    : el("td", { class: "hint" }, name);
  return el("tr", {}, el("th", { class: "name" }, label), unitCell,
    ...SUMMARY_COLUMNS.map((c) => el("td", {}, number(stats[c]))),
    el("td", {}, stats.count.toLocaleString("en")), el("td", { class: "hint" }, extra || ""));
}

// The whole group's table: sections of groups (a device, a network, a Virgil) of rows. As virgil.summary.layout does.
const SUMMARY_ROW_NAMES = [["latency/", "Receive latency: worst flow"], ["average/", "Receive latency: average"],
  ["late", "Late packets"], ["console", "Frequency offset"]];

function summaryLayout(virgils) {
  const subject = (key) => (key.includes("/") ? key.slice(key.indexOf("/") + 1) : key);
  const measurements = virgils.flatMap((v) => v.measurements || []);
  const settings = new Map(measurements.filter((m) => m.key.startsWith("limit/")).map((m) => [subject(m.key), m]));
  const clockFields = Object.keys(SUMMARY_CLOCK);
  const sections = [];
  for (const [section, charts] of SUMMARY_SECTIONS) {
    const found = measurements.filter((m) => charts.includes(m.chart) && !m.key.startsWith("limit/"));
    if (section === "Clock") {
      for (const v of virgils) {
        const clock = v.clock || v.chrony || {};  // "chrony" in summaries made before it was renamed
        for (const [field, [title, unit]] of Object.entries(SUMMARY_CLOCK)) {
          if (clock[field]) found.push({ ...clock[field], chart: "clock", key: `clock/${v.virgil}/${field}`, label: v.virgil, unit, title });
        }
      }
    }
    if (!found.length) continue;
    const order = [...charts, "clock"];
    const groups = new Map();
    for (const m of found) {
      const label = m.label || "";
      let group, name;
      if (section === "Dante devices") {
        group = label.replace(/ (worst flow|average)$/, "");
        name = SUMMARY_ROW_NAMES.find(([p]) => m.key.startsWith(p) || m.chart === p)[1];
      } else if (section === "Ping") {
        group = label.endsWith("(Dante)") ? "Dante" : "Mgmt";
        name = `${SUMMARY_CHARTS[m.chart]}: ${label.replace(/ \((Dante|Mgmt)\)$/, "")}`;
      } else {
        group = label;
        name = m.title || SUMMARY_CHARTS[m.chart] || m.chart;
      }
      let note = "";
      if (m.total !== undefined) note = `total ${Math.round(m.total).toLocaleString("en")}`;
      else if (m.lost !== undefined) note = `lost ${m.lost.toLocaleString("en")} of ${m.count.toLocaleString("en")}`;
      else if (m.key.startsWith("latency/") && settings.has(subject(m.key))) {
        note = `setting ${settings.get(subject(m.key)).median / 1e6} ms`;
      }
      let place = subject(m.key).replace(/\/dante$/, "");
      let field = 0;
      if (m.chart === "clock") {
        field = clockFields.indexOf(place.slice(place.lastIndexOf("/") + 1));
        place = place.slice(0, place.lastIndexOf("/"));
      }
      if (!groups.has(group)) groups.set(group, []);
      groups.get(group).push({ key: m.key, label: name, unit: m.unit, stats: m, note,
        order: [place, order.indexOf(m.chart), field, m.key.startsWith("latency/") ? 0 : 1] });
    }
    const compare = (a, b) => {
      for (let i = 0; i < a.length; i += 1) {
        if (a[i] < b[i]) return -1;
        if (a[i] > b[i]) return 1;
      }
      return 0;
    };
    const names = [...groups.keys()].sort((a, b) => (section === "Ping"
      ? compare([a !== "Dante" ? 1 : 0, a], [b !== "Dante" ? 1 : 0, b]) : compare([a], [b])));
    sections.push({ section, groups: names.map((g) => ({ group: g, rows: groups.get(g).sort((a, b) => compare(a.order, b.order)) })) });
  }
  return sections;
}

function summaryView({ name, data }) {
  const when = (t) => (t ? new Date(t * 1000).toLocaleString([], { hour12: false }) : "—");
  const virgils = data.virgils || [];
  const head = el("tr", {}, el("th", {}, ""), el("th", {}, ""), el("th", {}, "unit"), ...SUMMARY_COLUMNS.map((c) => el("th", {}, c)),
    el("th", {}, "readings"), el("th", {}, ""));
  const rows = [];
  for (const section of summaryLayout(virgils)) {
    rows.push(el("tr", { class: "section" }, el("th", { colspan: String(SUMMARY_COLUMNS.length + 5) }, section.section)));
    for (const group of section.groups) {
      group.rows.forEach((r, n) => {
        const row = summaryRow(r.key, r.label, r.unit, r.stats, r.note);
        if (n === 0) {
          // The group's name once, down the side, spanning its rows.
          row.prepend(el("th", { class: "group", rowspan: String(group.rows.length) }, el("span", {}, group.group)));
          row.classList.add("first");
        }
        rows.push(row);
      });
    }
  }
  const devices = virgils.flatMap((v) => (v.devices || []).map((d) => el("li", {}, el("strong", {}, `${d.name} (${v.virgil})`),
    ` following ${d.following_percent.toFixed(1)}%, synchronised ${d.synchronised_percent.toFixed(1)}%, `
    + `${d.late_packets === null ? "late packets unknown" : `${d.late_packets.toLocaleString("en")} new late packets`}`)));
  const alerts = virgils.flatMap((v) => (v.alerts || []).map((a) => el("li", {}, el("strong", {}, `${a.label}`),
    ` on ${a.device} (${v.virgil}): ${plural(a.times, "time")}, ${Math.round(a.seconds)} s in all`)));
  const events = virgils.reduce((n, v) => n + (v.events || []).length, 0);
  const notes = virgils.reduce((n, v) => n + (v.notes || []).length, 0);
  return [el("div", { class: "row summary-head" }, el("h3", {}, `Summary of ${name}`),
    el("button", { onclick: () => { shownSummary = null; summaryUnits.clear(); renderRecording(); } }, "Close")),
  ...virgils.map((v) => el("p", { class: "hint" }, el("strong", {}, v.virgil), ` ${when(v.from)} to ${when(v.to)}`)),
  el("div", { class: "summary-table" }, el("table", { class: "summary" }, head, ...rows)),
  el("p", {}, el("strong", {}, "Dante devices")), el("ul", { class: "plain" }, ...(devices.length ? devices : [el("li", {}, "None")])),
  el("p", {}, el("strong", {}, "Alerts")), el("ul", { class: "plain" }, ...(alerts.length ? alerts : [el("li", {}, "None")])),
  el("p", { class: "hint" }, `${plural(events, "group event")} and ${plural(notes, "note")}.`)];
}

// The page only changes what has actually changed, and nothing at all while
// someone has text selected, and copying from it works.
const shown = {};
function changed(key, data) {
  const signature = JSON.stringify(data);
  if (shown[key] === signature) return false;
  shown[key] = signature;
  return true;
}

// Everything is drawn afresh on the next render (as when leaving a replay).
function forgetRendered() {
  for (const key of Object.keys(shown)) delete shown[key];
}

function selecting() {
  const selection = window.getSelection();
  return selection && !selection.isCollapsed;
}

// A member's last heartbeat changes every refresh; only whether it's gone quiet matters for drawing.
function steady(member) {
  const { heard_ago: heardAgo, ...rest } = member;
  return { ...rest, quiet: heardAgo === null || heardAgo > QUIET_AFTER };
}

function render() {
  if (!status || selecting()) return;
  showPage();
  document.getElementById("name").textContent = status.name;
  document.title = `${status.name} · Virgil`;
  const role = document.getElementById("role");
  role.textContent = describeState(status.state, status.leader);
  role.className = status.state === "leader" ? "role leader" : "role";
  const badge = document.getElementById("recording-badge");
  badge.hidden = !(status.recording && status.recording.active);
  const alerts = collectAlerts();
  if (changed("alerts", alerts)) renderAlerts(alerts);
  if (changed("events", [status.alerts, status.events])) renderEvents();
  const warnings = collectWarnings();
  if (changed("warnings", warnings)) {
    replace("warnings", warnings.map((w) => el("p", { class: w.fault ? "warning fault" : "warning" }, w.text)));
  }
  renderAccount();
  const members = ((status.group || {}).members || []).map(steady);
  const { group, ...own } = status;
  if (changed("chain", [own, members, unit])) renderChain();
  // Don't redraw a form while someone's typing in it.
  const typing = document.activeElement && ["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement.tagName);
  if (!typing) {
    if (changed("this", [own, session, interfaces, unit, timeOffset && Math.round(timeOffset * 2), syncArmedUntil > Date.now(),
      ((group || {}).members || []).map((m) => m.version),
      Date.now() - syncCancelledAt < GOOD_CHOICE_FOR])) renderThisVirgil();
    // An invite this page is showing that's no longer outstanding has been used (or has expired): close it.
    if (lastInvite && group && !replaying && !(group.invites || []).some((i) => i.id === lastInvite.invite_id)) {
      notice(virgilNow() >= lastInvite.expires ? "The invite expired" : "The invite was used");
      lastInvite = null;
    }
    if (onSettings() && changed("settings", [own, session, interfaces, unit])) renderSettings();
    if (changed("group", [group && group.id, members, status.other_virgils, session, lastInvite,
      group && group.invites])) renderGroup();
    const consoleSnapshot = [status.dante_devices, status.device_settings, ((group || {}).members || [])
      .map((m) => [m.id, m.dante_devices, m.device_settings, m.heard_ago <= QUIET_AFTER])];
    if (changed("consoles", [consoleSnapshot, session])) renderConsoles();
    // The recording's elapsed time ticks along, and is redrawn with each refresh.
    // Redrawn only when its shape changes: the size grows with every reading, and is updated in place.
    const { size, ...shape } = status.recording || {};
    if (changed("recording", [shape, session, recordings])) renderRecording();
    updateRecordingLive();
  }
}

async function refresh() {
  if (replaying) return;  // the page shows the replayed moment
  try {
    const asked = Date.now();
    const reply = await fetch("/api/v1/status", { credentials: "same-origin", cache: "no-store" });
    status = await reply.json();
    if (typeof status.now === "number") {
      // How far ahead Virgil's clock is of this device's, allowing for the request's round trip.
      virgilAhead = status.now - (asked + Date.now()) / 2000;
    }
    render();
  } catch {
    replace("warnings", el("p", { class: "warning fault" }, "Can't reach this Virgil. Is virgild running?"));
  }
}

async function loadSession() {
  try {
    const reply = await fetch("/api/v1/session", { credentials: "same-origin", cache: "no-store" });
    session = await reply.json();
  } catch {
    session = { logged_in: false, password_set: false };
  }
  await loadRecordings();
  render();
}

setUpUnits();
setUpTheme();
window.addEventListener("hashchange", () => {
  delete shown.settings;
  render();
  window.scrollTo(0, 0);
});
if (webReplayer) {
  webReplayer.start();
} else {
  loadSession().then(loadInterfaces).then(measureTime).then(refresh);
  setInterval(measureTime, 30000);
  setInterval(refresh, REFRESH_MS);
}
