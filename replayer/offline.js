"use strict";
// Virgil's replay, without virgild: the web replayer's part of the page (see replayer/build.py).
//
// The page is Virgil's own (index.html, app.js, graphs.js, replay.js), and replays a log as it does on a Clock Box:
// it asks for the session's overview, then for each moment. Here, this file answers those requests in the browser,
// as virgil/replay.py answers them in virgild: it reads the log someone opens, keeping only what replay needs,
// indexes it, and draws each moment's graphs with the same thinning as virgil/graphs.py. The log is never uploaded.
//
// Its core (VirgilReplay) also runs under Node, for the tests that compare it with replay.py.

const VirgilReplay = (() => {
  const OVERVIEW_SLICES = 800;
  const MAX_WINDOW = 600;
  const GRAPH_SPAN = 40;  // each logged graph window covers this long (see virgil.recording)
  const MAX_POINTS = 300;
  const WORST_PREFIXES = ["latency/", "rtt/", "jitter/", "late/"];
  // What replay needs from each Virgil's log; the rest (diagnostics, the journal) is skipped as it's read.
  const KEPT = ["status.jsonl", "graphs.jsonl", "events.jsonl", "notes.log", "summary.json"];
  const decoder = new TextDecoder();

  // Reading archives: a group's .tar (holding each Virgil's .tar.gz), or one Virgil's .tar.gz.

  class StreamReader {
    constructor(stream) {
      this.reader = stream.getReader();
      this.chunk = null;
      this.at = 0;
      this.done = false;
    }

    async ready() {
      while (!this.chunk || this.at >= this.chunk.length) {
        if (this.done) return false;
        const { done, value } = await this.reader.read();
        if (done) {
          this.done = true;
          return false;
        }
        this.chunk = value;
        this.at = 0;
      }
      return true;
    }

    // The next n bytes, or null if the stream ends first. With keep false, they're skipped.
    async read(n, keep = true) {
      const into = keep ? new Uint8Array(n) : null;
      let got = 0;
      while (got < n) {
        if (!(await this.ready())) return null;
        const take = Math.min(n - got, this.chunk.length - this.at);
        if (into) into.set(this.chunk.subarray(this.at, this.at + take), got);
        this.at += take;
        got += take;
      }
      return keep ? into : true;
    }
  }

  const text = (bytes, start, length) => {
    const end = bytes.subarray(start, start + length).indexOf(0);
    return decoder.decode(bytes.subarray(start, start + (end < 0 ? length : end)));
  };

  function octal(bytes, start, length) {
    if (bytes[start] & 0x80) {  // base-256, for sizes over 8 GB
      let value = 0;
      for (let i = start + 1; i < start + length; i += 1) value = value * 256 + bytes[i];
      return value;
    }
    const digits = text(bytes, start, length).trim();
    return digits ? parseInt(digits, 8) : 0;
  }

  const NOT_A_LOG = "this isn't a log saved by Virgil: open a group's .tar or a Clock Box's .tar.gz";

  // A tar header's checksum: the sum of its bytes, with the checksum's own eight counted as spaces.
  function checksumOK(header) {
    let sum = 0;
    for (let i = 0; i < 512; i += 1) sum += i >= 148 && i < 156 ? 32 : header[i];
    return sum === octal(header, 148, 8);
  }

  // Calls wanted(path, size) for each file, and file(path, bytes) for those it wanted.
  async function readTar(stream, wanted, file) {
    const reader = new StreamReader(stream);
    let longName = null;
    for (;;) {
      const header = await reader.read(512);
      if (!header || header.every((b) => b === 0)) return;
      if (!checksumOK(header)) throw new Error(NOT_A_LOG);
      const size = octal(header, 124, 12);
      if (!Number.isSafeInteger(size) || size < 0) throw new Error(NOT_A_LOG);
      const padded = Math.ceil(size / 512) * 512;
      const type = header[156] ? String.fromCharCode(header[156]) : "0";
      if (type === "x" || type === "L") {  // a long name for the next entry (pax or GNU)
        const data = await reader.read(padded);
        if (!data) return;
        const body = decoder.decode(data.subarray(0, size));
        if (type === "L") longName = body.replace(/\0+$/, "");
        else longName = (body.match(/^\d+ path=(.*)$/m) || [])[1] || longName;
        continue;
      }
      const ustar = text(header, 257, 6).startsWith("ustar");
      const prefix = ustar ? text(header, 345, 155) : "";
      const path = longName || (prefix ? `${prefix}/${text(header, 0, 100)}` : text(header, 0, 100));
      longName = null;
      if ((type === "0" || type === "7") && wanted(path, size)) {
        const data = await reader.read(size);
        if (!data || !(await reader.read(padded - size, false))) return;
        await file(path, data);
      } else if (!(await reader.read(padded, false))) {
        return;
      }
    }
  }

  async function isGzip(blob) {
    const start = new Uint8Array(await blob.slice(0, 2).arrayBuffer());
    return start[0] === 0x1f && start[1] === 0x8b;
  }

  const gunzip = (blob) => blob.stream().pipeThrough(new DecompressionStream("gzip"));
  const base = (path) => path.split("/").pop();
  const folderOf = (path) => path.split("/").slice(0, -1).join("/");

  // Every Virgil's files in an archive, by folder: { folder: { "status.jsonl": bytes, ... } }.
  async function readArchive(blob, folders = {}) {
    const stream = (await isGzip(blob)) ? gunzip(blob) : blob.stream();
    const nested = [];
    await readTar(stream, (path) => KEPT.includes(base(path)) || path.endsWith(".tar.gz"), async (path, data) => {
      if (path.endsWith(".tar.gz")) nested.push(data);
      else (folders[folderOf(path)] ||= {})[base(path)] = data;
    });
    for (const data of nested) await readArchive(new Blob([data]), folders);
    return folders;
  }

  // Indexing: where each line starts and ends, by its time.

  function timeOf(bytes, start, end) {
    let head = "";
    for (let i = start; i < Math.min(end, start + 48); i += 1) head += String.fromCharCode(bytes[i]);
    const found = head.match(/^\{\s*"t"\s*:\s*(-?[0-9][0-9.eE+-]*)/);
    if (found) return Number(found[1]);
    try {
      const t = JSON.parse(decoder.decode(bytes.subarray(start, end))).t;
      return typeof t === "number" ? t : null;
    } catch {
      return null;
    }
  }

  function lines(bytes) {
    const found = [];
    for (let start = 0; start < bytes.length;) {
      let end = bytes.indexOf(10, start);
      if (end < 0) end = bytes.length;
      if (end > start) found.push([start, end]);
      start = end + 1;
    }
    return found;
  }

  function index(bytes) {
    if (!bytes) return [];
    const found = [];
    for (const [start, end] of lines(bytes)) {
      const t = timeOf(bytes, start, end);
      if (t !== null && Number.isFinite(t)) found.push([t, start, end]);
    }
    return found.sort((a, b) => a[0] - b[0] || a[1] - b[1]);
  }

  function parseLine(bytes, start, end) {
    try {
      const record = JSON.parse(decoder.decode(bytes.subarray(start, end)));
      return record && typeof record === "object" && !Array.isArray(record) ? record : null;
    } catch {
      return null;
    }
  }

  // Each Dante device's worst-flow latency (the worst in each slice) and late packets (the count in each), as
  // replay._overview works it out.
  function overview(graphs, start, end, devices) {
    const width = Math.max((end - start) / OVERVIEW_SLICES, 1e-9);
    let previous = -Infinity;
    const lateBefore = {};
    for (const [lineStart, lineEnd] of lines(graphs)) {
      const record = parseLine(graphs, lineStart, lineEnd);
      const t0 = record && record.t;
      if (typeof t0 !== "number") continue;
      const since = previous;
      previous = t0;
      for (const s of record.series || []) {
        const key = s.key || "";
        if (!key.startsWith("latency/") && !key.startsWith("late/")) continue;
        let label = s.label || key;
        if (label.endsWith(" worst flow")) label = label.slice(0, -" worst flow".length);
        const d = devices[label] ||= { worst_ns: new Array(OVERVIEW_SLICES).fill(null), late: new Array(OVERVIEW_SLICES).fill(0) };
        for (const [rel, value] of s.points || []) {
          const t = t0 + rel;
          if (t <= since || typeof value !== "number") continue;
          const i = Math.min(OVERVIEW_SLICES - 1, Math.max(0, Math.trunc((t - start) / width)));
          if (key.startsWith("latency/")) {
            d.worst_ns[i] = d.worst_ns[i] === null ? value : Math.max(d.worst_ns[i], value);
          } else {
            const before = lateBefore[key];
            if (before !== undefined && t - before > 0 && t - before <= 60) d.late[i] += value * (t - before);
            lateBefore[key] = t;
          }
        }
      }
    }
  }

  // A log, read and indexed: what replay.prepare writes as index.json, and the files kept for each moment.
  async function prepare(blob, name, phase = () => {}) {
    phase("unpacking");
    let folders;
    try {
      folders = await readArchive(blob);
    } catch (error) {
      // A damaged gzip stream, say. (A file that isn't a tar at all already says so.)
      throw error.message === NOT_A_LOG ? error : new Error(`couldn't read this log: ${error.message}`);
    }
    phase("indexing");
    const virgils = [];
    const events = [];
    const notes = [];
    let summary = null;
    for (const folder of Object.keys(folders).sort()) {
      const files = folders[folder];
      // The group's summary (beside the members' logs in a group's bundle), or else the first Virgil's.
      if (files["summary.json"] && (!files["status.jsonl"] || !summary)) {
        try {
          summary = JSON.parse(decoder.decode(files["summary.json"]));
        } catch { /* a log can be replayed without its summary */ }
      }
      if (!files["status.jsonl"]) continue;
      const status = index(files["status.jsonl"]);
      let virgil = base(folder) || name;
      if (status.length) {
        const first = parseLine(files["status.jsonl"], status[0][1], status[0][2]);
        virgil = (first && first.status && first.status.name) || virgil;
      }
      virgils.push({ virgil, folder, files, status, graphs: index(files["graphs.jsonl"]) });
      for (const [start, end] of files["events.jsonl"] ? lines(files["events.jsonl"]) : []) {
        const event = parseLine(files["events.jsonl"], start, end);
        if (event && typeof event.t === "number") events.push({ ...event, virgil });
      }
      if (files["notes.log"]) {
        for (const line of decoder.decode(files["notes.log"]).split("\n")) {
          if (!line) continue;
          const space = line.indexOf(" ");
          notes.push({ at: space < 0 ? line : line.slice(0, space), text: space < 0 ? "" : line.slice(space + 1), virgil });
        }
      }
    }
    if (!virgils.length) throw new Error(NOT_A_LOG);
    const times = virgils.flatMap((v) => v.status.map((s) => s[0]));
    const start = times.length ? times.reduce((a, b) => Math.min(a, b)) : 0;
    const end = times.length ? times.reduce((a, b) => Math.max(a, b)) : 0;
    const devices = {};
    for (const v of virgils) {
      if (!v.files["graphs.jsonl"]) continue;
      const found = {};
      overview(v.files["graphs.jsonl"], start, end, found);
      for (const d of Object.values(found)) d.late = d.late.map((n) => Math.round(n));
      Object.assign(devices, found);
    }
    for (const v of virgils) {  // only what each moment reads
      v.files = { "status.jsonl": v.files["status.jsonl"], "graphs.jsonl": v.files["graphs.jsonl"] };
    }
    return {
      name, from: start, to: end, slices: OVERVIEW_SLICES, overview: devices, virgils,
      events: events.sort((a, b) => a.t - b.t), notes, summary, recent: new Map(),
    };
  }

  // The session, for the timeline: as Replays.overview answers.
  function overviewOf(log) {
    const { name, from, to, slices, events, notes } = log;
    return { name, from, to, slices, overview: log.overview, events, notes, virgils: log.virgils.map((v) => v.virgil) };
  }

  // Thinning graphs, as virgil/graphs.py's Recorder does.

  const combineFor = (key) => (WORST_PREFIXES.some((prefix) => key.startsWith(prefix)) ? "worst" : "mean");
  const round = (value, places) => Number(value.toFixed(places));

  function percentile(ordered, fraction) {
    const position = fraction * (ordered.length - 1);
    const low = Math.trunc(position);
    const high = Math.min(low + 1, ordered.length - 1);
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low);
  }

  function summary(chart, key, points) {
    const values = points.map((p) => p[1]);
    if (!values.length) return null;
    const worst = () => values.reduce((best, v) => (Math.abs(v) > Math.abs(best) ? v : best));
    if (chart === "offset" || chart === "phc") return { kind: "peak", value: worst() };
    if (chart === "latency") {
      if (key.startsWith("average/")) {
        const ordered = [...values].sort((a, b) => a - b);
        return { kind: "median", value: percentile(ordered, 0.5), spread: percentile(ordered, 0.9) - percentile(ordered, 0.1) };
      }
      if (key.startsWith("latency/")) return { kind: "max", value: Math.max(...values) };
      return null;
    }
    if (chart === "rtt" || chart === "jitter") return { kind: "max", value: Math.max(...values) };
    if (chart === "late") {
      let total = 0;
      for (let i = 1; i < points.length; i += 1) {
        const gap = points[i][0] - points[i - 1][0];
        if (gap > 0 && gap <= 60) total += points[i][1] * gap;
      }
      return { kind: "total", value: total };
    }
    if (chart === "console" || chart === "trim") return { kind: "range", low: Math.min(...values), high: Math.max(...values) };
    if (chart === "loss") return { kind: "mean", value: values.reduce((a, b) => a + b, 0) / values.length };
    return null;
  }

  class Recorder {
    constructor() {
      this.series = new Map();
    }

    add(key, chart, label, unit, t, value, combine) {
      if (typeof value !== "number") return;
      if (!this.series.has(key)) this.series.set(key, { chart, label, unit, combine, points: [] });
      this.series.get(key).points.push([t, value]);
    }

    window(seconds, now, maxPoints = MAX_POINTS) {
      const start = now - seconds;
      const bucket = Math.max(seconds / maxPoints, 1e-9);
      const result = [];
      for (const key of [...this.series.keys()].sort()) {
        const series = this.series.get(key);
        const inside = series.points.filter(([t]) => t >= start);
        const buckets = new Map();
        for (const [t, value] of inside) {
          const i = Math.trunc((t - start) / bucket);
          if (!buckets.has(i)) buckets.set(i, []);
          buckets.get(i).push(value);
        }
        if (!buckets.size) continue;
        const points = [...buckets.keys()].sort((a, b) => a - b).map((i) => {
          const values = buckets.get(i);
          const value = series.combine === "worst"
            ? values.reduce((best, v) => (Math.abs(v) > Math.abs(best) ? v : best))
            : values.reduce((a, b) => a + b, 0) / values.length;
          return [round(start + (i + 0.5) * bucket - now, 2), round(value, 3)];
        });
        result.push({ key, chart: series.chart, label: series.label, unit: series.unit, points,
          summary: summary(series.chart, key, inside) });
      }
      return result;
    }
  }

  // Moments: as replay.moment and Replays.at answer.

  function bisectRight(rows, t) {
    let low = 0, high = rows.length;
    while (low < high) {
      const mid = (low + high) >> 1;
      if (t < rows[mid][0]) high = mid; else low = mid + 1;
    }
    return low;
  }

  function bisectLeft(rows, t) {
    let low = 0, high = rows.length;
    while (low < high) {
      const mid = (low + high) >> 1;
      if (rows[mid][0] < t) low = mid + 1; else high = mid;
    }
    return low;
  }

  // Logged graph windows recently read, parsed: consecutive moments mostly share them.
  function graphRecord(log, v, row) {
    const key = `${v.folder}|${row[1]}`;
    if (log.recent.has(key)) {
      const record = log.recent.get(key);
      log.recent.delete(key);
      log.recent.set(key, record);
      return record;
    }
    const record = parseLine(v.files["graphs.jsonl"], row[1], row[2]);
    log.recent.set(key, record);
    if (log.recent.size > 256) log.recent.delete(log.recent.keys().next().value);
    return record;
  }

  function moment(log, v, t, window) {
    let status = null, age = null;
    const i = bisectRight(v.status, t) - 1;
    if (i >= 0) {
      const record = parseLine(v.files["status.jsonl"], v.status[i][1], v.status[i][2]);
      status = record ? record.status : null;
      age = t - v.status[i][0];
    }
    const recorder = new Recorder();
    const first = bisectLeft(v.graphs, t - window);
    const last = bisectRight(v.graphs, t + GRAPH_SPAN);
    let previous = first > 0 ? v.graphs[first - 1][0] : -Infinity;
    for (const row of v.graphs.slice(first, last)) {
      const record = graphRecord(log, v, row);
      const since = previous;
      previous = row[0];
      if (!record) continue;
      for (const s of record.series || []) {
        if (typeof s.key !== "string") continue;
        for (const [rel, value] of s.points || []) {
          const at = row[0] + rel;
          if (since < at && at <= t) {
            recorder.add(s.key, s.chart ?? null, s.label ?? null, s.unit ?? null, at, value, combineFor(s.key));
          }
        }
      }
    }
    return { status: status === undefined ? null : status, age, series: recorder.window(window, t) };
  }

  function at(log, t, window) {
    window = Math.max(1, Math.min(MAX_WINDOW, window));
    const statuses = {};
    let series = [];
    for (const v of log.virgils) {
      const found = moment(log, v, t, window);
      statuses[v.virgil] = { status: found.status, age: found.age };
      series = series.concat(found.series);
    }
    return { t, window, statuses, series };
  }

  return { prepare, overviewOf, at, Recorder, readArchive };
})();

if (typeof module !== "undefined") module.exports = VirgilReplay;

// The page's side: answering its requests, and the screen to open a log from. Only in a browser.
const virgilOffline = typeof window === "undefined" ? null : (() => {
  const offline = { log: null, file: null, state: "none", phase: "starting", error: null };
  const realFetch = window.fetch.bind(window);
  const reply = (data, status = 200) => new Response(JSON.stringify(data), {
    status, headers: { "Content-Type": "application/json" } });

  async function load(file) {
    offline.state = "preparing";
    offline.phase = "starting";
    const current = () => offline.file === file;  // a log closed while it was read is let go
    try {
      const log = await VirgilReplay.prepare(file, file.name, (phase) => { if (current()) offline.phase = phase; });
      if (!current()) return;
      offline.log = log;
      offline.state = "ready";
    } catch (error) {
      if (!current()) return;
      offline.state = "failed";
      offline.error = error && error.message ? error.message : String(error);
    }
  }

  // The requests the page sends to virgild, answered here.
  window.fetch = async (input, init = {}) => {
    const url = typeof input === "string" ? input : input.url;
    if (!url.startsWith("/api/v1/")) return realFetch(input, init);
    const query = new URL(url, window.location.href);
    const path = query.pathname;
    const method = (init.method || "GET").toUpperCase();
    if (path === "/api/v1/session") return reply({ logged_in: false, password_set: false });
    if (path === "/api/v1/graphs") return reply({ window: Number(query.searchParams.get("window")) || 300, series: [] });
    if (path === "/api/v1/replay" && method === "POST") {
      if (!offline.file) return reply({ error: "open a log first" }, 400);
      load(offline.file);
      return reply({ state: "preparing", phase: "starting" });
    }
    if (path === "/api/v1/replay") {
      if (offline.state === "ready") {
        document.body.classList.remove("offline-empty");
        return reply({ state: "ready", overview: VirgilReplay.overviewOf(offline.log) });
      }
      if (offline.state === "failed") return reply({ state: "failed", error: offline.error });
      return reply({ state: offline.state, phase: offline.phase });
    }
    if (path === "/api/v1/replay/at") {
      const t = Number(query.searchParams.get("t"));
      const window_ = Number(query.searchParams.get("window") || 300);
      if (!offline.log || !Number.isFinite(t) || !Number.isFinite(window_)) return reply({ error: "no log is open" }, 409);
      return reply(VirgilReplay.at(offline.log, t, window_));
    }
    if (method === "POST") return reply({ error: "Nothing can be changed in the web replayer" }, 403);
    return reply({ error: "Not available in the web replayer" }, 404);
  };

  function landing(error = null) {
    const input = el("input", { type: "file", accept: ".tar,.gz,.tgz", id: "offline-file",
      onchange: (event) => { if (event.target.files[0]) open(event.target.files[0]); } });
    return el("section", { class: "panel offline-open", id: "offline-open" },
      el("h2", {}, "Replay a Virgil log"),
      el("p", {}, "Open a log saved by Virgil: a group's ", el("code", {}, "-group.tar"), ", or one Clock Box's ",
        el("code", {}, ".tar.gz"), ". It's read here, in your browser, and never uploaded."),
      el("label", { class: "offline-drop" }, input, el("span", {}, "Choose a log, or drop it here")),
      error ? el("p", { class: "warning fault" }, error) : null,
      el("p", { class: "hint" }, el("a", { href: "https://github.com/BRCook/dante-virgil", rel: "noopener noreferrer" },
        "Virgil on GitHub")));
  }

  function showLanding(error = null) {
    document.body.classList.add("offline-empty");
    replace("account");
    replace("alerts");
    replace("warnings");
    accountShown = null;
    document.getElementById("name").textContent = "Replay";
    document.title = "Virgil replay";
    document.getElementById("role").textContent = "";
    const old = document.getElementById("offline-open");
    const fresh = landing(error);
    if (old) old.replaceWith(fresh);
    else document.querySelector("main").prepend(fresh);
  }

  function open(file) {
    offline.file = file;
    offline.log = null;
    offline.state = "none";
    document.getElementById("offline-open").remove();
    startReplay(file.name);
  }

  // Called by app.js, instead of connecting to a virgild.
  function start() {
    showLanding();
    document.addEventListener("dragover", (event) => {
      event.preventDefault();
      if (!replaying) document.body.classList.add("offline-dragging");
    });
    document.addEventListener("dragleave", (event) => {
      if (!event.relatedTarget) document.body.classList.remove("offline-dragging");
    });
    document.addEventListener("drop", (event) => {
      event.preventDefault();
      document.body.classList.remove("offline-dragging");
      const file = event.dataTransfer && event.dataTransfer.files[0];
      if (file && !replaying) open(file);
    });
  }

  // Called by replay.js on leaving a replay: back to the opening screen, letting the log go.
  function exit() {
    offline.log = null;
    offline.file = null;
    offline.state = "none";
    status = null;
    graphData = null;
    shownSummary = null;
    forgetRendered();
    showLanding(offline.error);
    offline.error = null;
  }

  // Extra controls in the replay's header: whose view to show, and the session's summary.
  function controls() {
    const log = offline.log;
    if (!log) return [];
    const names = log.virgils.map((v) => v.virgil);
    if (!names.includes(replaying.own)) replaying.own = names[0];
    const view = names.length > 1 ? el("label", { class: "replay-jump" }, "View from: ",
      el("select", { "aria-label": "Whose view to show", onchange: (event) => {
        replaying.own = event.target.value;
        seekReplay(replaying.t);
      } }, ...names.map((n) => el("option", { value: n, ...(n === replaying.own ? { selected: "" } : {}) }, n)))) : null;
    // The summary is drawn by the Logging section, as the live page draws a saved log's.
    const summary = log.summary ? el("button", { onclick: () => {
      shownSummary = { name: log.name, data: log.summary };
      summaryUnits.clear();
      renderRecording();
      document.getElementById("recording").scrollIntoView({ behavior: "smooth" });
    } }, "Summary") : null;
    return [view, summary];
  }

  return { start, exit, controls, open };
})();
