// pastsearch companion: a browsing companion for the web's past.
// Plain JavaScript, no library, no build step. It reads the pastsearch HTTP API of the server that
// served it (five calls, listed in API_CALLS below) and nothing else. Everything that came from the
// API is inserted as text. The only links it makes open a capture on the Wayback Machine, in a new
// tab, with no referrer, and only when the person clicks.
'use strict';

// The five calls the page makes. tests/test_companion.py parses this block and checks every entry
// against the server's OpenAPI document, so keep it strict JSON between the two markers.
const API_CALLS = /* API_CALLS:BEGIN */ {
  "coverage":    {"method": "GET", "path": "/v1/coverage",    "params": []},
  "search_past": {"method": "GET", "path": "/v1/search_past", "params": ["query", "date_from", "date_to", "limit"]},
  "fetch":       {"method": "GET", "path": "/v1/fetch",       "params": ["url", "when", "max_chars"]},
  "history":     {"method": "GET", "path": "/v1/history",     "params": ["answer_id", "hit_id"]},
  "trails":      {"method": "GET", "path": "/v1/trails",      "params": ["answer_id", "hit_id", "limit"]}
} /* API_CALLS:END */;

// Every link the page makes starts with this and stays under it.
const WAYBACK_PREFIX = "https://web.archive.org/web/";

const SEARCH_LIMIT = 30;
const STORED_TEXT_CHARS = 20000;
const TRAILS_LIMIT = 20;
const QUOTE_CHARS = 300;

// dating.PERIOD_ORDER and dating.PERIOD_EVIDENCE of the server.
const PERIOD_ORDER = ["P1", "P2", "E", "P3", "B", "L", "U"];
const PERIOD_EVIDENCE = ["P1", "P2", "E"];
const LABEL_WORDS = {
  P1: "dated and captured in the period",
  P2: "captured in the period, no date on the page",
  E: "written before the period, captured in it",
  P3: "dated in the period, later capture: text may have changed",
  B: "captured before the period",
  L: "captured after the period",
  U: "dates conflict or cannot be read",
};
const BASIS_WORDS = {
  dateline: "its own date",
  capture: "its capture date",
  bookmark: "a bookmark",
  unknown: "no date",
};
const EVIDENCE_WORDS = {
  bookmark: "bookmarked by",
  listing: "listed in a directory by",
  citation: "cited by",
  post: "posted about by",
};
// coverage.LANE_STATUSES of the server, and the plan statuses of the coverage tool, in words.
const STATUS_WORDS = {
  searched: "searched",
  skipped_offline: "offline",
  skipped_budget: "daily budget spent",
  skipped_cap: "request cap reached",
  not_enabled: "not enabled",
  not_ingested: "not ingested yet",
  timeout: "timed out",
  error: "failed",
  upstream_cooldown: "cooling down",
  rate_limited: "rate limited",
  ready: "ready",
};
const TRAIL_WORDS = {
  outlink: "Linked from the page",
  blogroll: "In its blogroll",
  same_voice: "More from the same voice",
  co_tagged: "Bookmarked with the same tags",
};
const VOICE_KIND_WORDS = {
  personal: "a person's own pages",
  organisation: "an organisation",
  media: "a publication",
  unknown: "kind not known",
};
const ABSENCE_SENTENCE =
  "No evidence was found in the sources searched. That is not evidence that none existed.";

// h() refuses every tag outside this list and every attribute outside the next one.
const ALLOWED_TAGS = new Set([
  "a", "article", "blockquote", "button", "code", "dd", "details", "div", "dl", "dt", "em",
  "figcaption", "figure", "h2", "h3", "h4", "header", "kbd", "label", "li", "nav", "ol", "p",
  "section", "small", "span", "strong", "summary", "textarea", "ul",
]);
const ALLOWED_ATTRIBUTES = new Set([
  "class", "disabled", "for", "hidden", "id", "lang", "readonly", "rel", "role", "rows",
  "tabindex", "target", "title", "type",
]);

// ------------------------------------------------------------------ element building

let idCounter = 0;

// A fresh element id, built from a counter (never from API text).
function nextId(prefix) {
  idCounter += 1;
  return `${prefix}-${idCounter}`;
}

// Whether `value` is a link the page may make: under WAYBACK_PREFIX, with no white space, backslash
// or control character, and no piece of its path (before the first ? or #) that is "." or ".."
// once decoded. A browser collapses such pieces, which would open another part of the site.
function isSafeWaybackLink(value) {
  if (typeof value !== "string" || !value.startsWith(WAYBACK_PREFIX)) return false;
  if (/[\\\s\u0000-\u001f\u007f-\u009f]/.test(value)) return false;
  const path = value.split(/[?#]/)[0];
  for (const piece of path.split("/")) {
    let decoded;
    try {
      decoded = decodeURIComponent(piece);
    } catch (err) {
      return false;
    }
    for (const part of decoded.split(/[/\\]/)) {
      if (part === "." || part === "..") return false;
    }
  }
  return true;
}

function checkAttribute(tag, name, value) {
  const lower = String(name).toLowerCase();
  if (lower.startsWith("on")) throw new Error(`h: event attributes are not allowed (${lower})`);
  if (lower === "href") {
    if (tag !== "a" || !isSafeWaybackLink(String(value))) throw new Error("h: href must be a Wayback Machine link");
    return;
  }
  if (!ALLOWED_ATTRIBUTES.has(lower) && !/^aria-[a-z]+$/.test(lower)) {
    throw new Error(`h: attribute not allowed (${lower})`);
  }
}

// The only function that creates elements and sets attributes. Strings among `children` become
// text nodes, so text from the API is never read as HTML.
function h(tag, attrs, children) {
  if (typeof tag !== "string" || !ALLOWED_TAGS.has(tag)) throw new Error(`h: tag not allowed (${String(tag)})`);
  const names = attrs ? Object.keys(attrs) : [];
  for (const name of names) checkAttribute(tag, name, attrs[name]);
  const el = document.createElement(tag);
  for (const name of names) {
    const value = attrs[name];
    if (value === null || value === undefined || value === false) continue;
    el.setAttribute(name, value === true ? "" : String(value));
  }
  appendAll(el, children);
  return el;
}

function appendAll(el, children) {
  const list = Array.isArray(children) ? children : [children];
  for (const child of list) {
    if (child === null || child === undefined || child === false || child === "") continue;
    if (Array.isArray(child)) appendAll(el, child);
    else if (typeof child === "string" || typeof child === "number") el.appendChild(document.createTextNode(String(child)));
    else el.appendChild(child);
  }
}

// A fault in this page is said in the status line and never left unhandled.
function reportFault(err) {
  if (typeof document !== "undefined" && document.getElementById) {
    const status = document.getElementById("status");
    if (status) status.textContent = "Something in this page went wrong. What you had open is still here.";
  }
  if (typeof console !== "undefined") console.warn("pastsearch companion:", err && err.name ? err.name : "error");
}

// An event handler that cannot throw out: it runs at once (so preventDefault still works), and a
// fault, or a promise it returns that fails, goes to reportFault.
function guarded(handler) {
  return (event) => {
    try {
      const result = handler(event);
      if (result && typeof result.then === "function") result.then(null, reportFault);
    } catch (err) {
      reportFault(err);
    }
  };
}

function on(el, type, handler) {
  el.addEventListener(type, guarded(handler));
  return el;
}

// Calls an optional action; the renderers work without any (the tests call them so).
function act(actions, name, ...args) {
  if (actions && typeof actions[name] === "function") actions[name](...args);
}

// ------------------------------------------------------------------ plain values

function textOf(value) {
  if (typeof value === "string") return value;
  if (typeof value === "number" && Number.isFinite(value)) return String(value);
  return "";
}

function digitsOf(value) {
  return typeof value === "string" ? value.replace(/[^0-9]/g, "") : "";
}

// The 14 digits of a capture time (an ISO date-time or a Wayback timestamp), or null.
function ts14(value) {
  const d = digitsOf(value);
  return d.length >= 14 ? d.slice(0, 14) : null;
}

// YYYY-MM-DD (or YYYY-MM, or YYYY) of a date, or null.
function dayText(value) {
  const d = digitsOf(value);
  if (d.length >= 8) return `${d.slice(0, 4)}-${d.slice(4, 6)}-${d.slice(6, 8)}`;
  if (d.length >= 6) return `${d.slice(0, 4)}-${d.slice(4, 6)}`;
  if (d.length >= 4) return d.slice(0, 4);
  return null;
}

// "YYYY-MM-DD HH:MM" of a capture time, or null.
function captureStamp(value) {
  const t = ts14(value);
  return t ? `${t.slice(0, 4)}-${t.slice(4, 6)}-${t.slice(6, 8)} ${t.slice(8, 10)}:${t.slice(10, 12)}` : null;
}

function captureText(value) {
  const stamp = captureStamp(value);
  return stamp ? `${stamp} UTC` : dayText(value);
}

function utcDay(date) {
  const pad = (n) => String(n).padStart(2, "0");
  return `${date.getUTCFullYear()}-${pad(date.getUTCMonth() + 1)}-${pad(date.getUTCDate())}`;
}

function plural(n, one, many) {
  return `${n} ${n === 1 ? one : many || `${one}s`}`;
}

// Text cut to `max` characters at a word boundary, with "..." when it was longer.
function clampChars(text, max) {
  const s = textOf(text).replace(/\s+/g, " ").trim();
  if (s.length <= max) return s;
  let cut = s.slice(0, max);
  const space = cut.lastIndexOf(" ");
  if (space > 0) cut = cut.slice(0, space);
  return `${cut.replace(/[\s,;:.]+$/, "")}...`;
}

// The date forms the API accepts: the pattern and length of date_from and date_to in the tools'
// schemas (tests/test_companion.py checks that the two agree). A date the server would refuse is
// caught here, so the page does not send a request that can only fail.
const DATE_FORM = /^([0-9]{4}(-[0-9]{2}(-[0-9]{2}(T[0-9]{2}:[0-9]{2}(:[0-9]{2})?Z?)?)?)?|[0-9]{4,14})$/;
const DATE_MAX_CHARS = 20;

// Also refused here, because the server refuses them after the pattern: an odd number of digits
// (a timestamp is read in pairs after the year), year 0000, a month outside 01 to 12, a day the
// month does not have, an hour above 23, a minute above 59 or a second above 60.
// tests/fixtures/companion_dates.json lists values the server accepts and refuses; the Python test
// checks them against the server and the node check against this function.
function isDateForm(value) {
  if (typeof value !== "string" || value.length > DATE_MAX_CHARS || !DATE_FORM.test(value)) return false;
  const d = value.replace(/[^0-9]/g, "");
  if (d.length % 2 !== 0) return false;
  const part = (from, to) => Number(d.slice(from, to));
  const year = part(0, 4);
  if (year < 1) return false;
  if (d.length >= 6) {
    const month = part(4, 6);
    if (month < 1 || month > 12) return false;
    if (d.length >= 8) {
      const leap = (year % 4 === 0 && year % 100 !== 0) || year % 400 === 0;
      const days = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1];
      const day = part(6, 8);
      if (day < 1 || day > days) return false;
    }
  }
  if (d.length >= 10 && part(8, 10) > 23) return false;
  if (d.length >= 12 && part(10, 12) > 59) return false;
  if (d.length >= 14 && part(12, 14) > 60) return false;
  return true;
}

function isWebAddress(url) {
  return typeof url === "string" && /^https?:\/\/[^\s/?#]+/i.test(url);
}

function knownLabel(label) {
  return Object.prototype.hasOwnProperty.call(LABEL_WORDS, label) ? label : "U";
}

function labelWords(label) {
  return Object.prototype.hasOwnProperty.call(LABEL_WORDS, label) ? LABEL_WORDS[label] : "label not known";
}

function wordsFor(table, key, fallback) {
  return typeof key === "string" && Object.prototype.hasOwnProperty.call(table, key) ? table[key] : fallback;
}

function titleOf(hit) {
  return textOf(hit && hit.title) || textOf(hit && hit.url) || "Untitled page";
}

function voiceOf(hit) {
  return textOf(hit && hit.voice) || textOf(hit && hit.host) || textOf(hit && hit.url);
}

function lanesOf(hit) {
  if (hit && Array.isArray(hit.lanes) && hit.lanes.length) return hit.lanes.map(textOf).filter(Boolean);
  const lane = textOf(hit && hit.lane);
  return lane ? [lane] : [];
}

function isEvidence(label) {
  return PERIOD_EVIDENCE.includes(label);
}

// ------------------------------------------------------------------ links and citations

// The Wayback Machine link of a hit, and whether it only names a day ("nearest capture").
function waybackLink(hit) {
  const none = { href: null, approximate: false };
  if (!hit || typeof hit !== "object") return none;
  const url = textOf(hit.url);
  let candidate = null;
  let approximate = false;
  if (typeof hit.replay_url === "string" && hit.replay_url.startsWith(WAYBACK_PREFIX)) {
    candidate = hit.replay_url;
  } else if (isWebAddress(url) && ts14(hit.capture_ts)) {
    candidate = `${WAYBACK_PREFIX}${ts14(hit.capture_ts)}/${url}`;
  } else if (isWebAddress(url) && digitsOf(hit.evidence_date).length >= 8) {
    candidate = `${WAYBACK_PREFIX}${digitsOf(hit.evidence_date).slice(0, 8)}/${url}`;
    approximate = true;
  }
  if (candidate === null || !isSafeWaybackLink(candidate)) return none;
  return { href: candidate, approximate };
}

// The one kind of link out: a capture on the Wayback Machine, or null when none can be made safely.
function waybackHref(hit) {
  return waybackLink(hit).href;
}

// A citation of one hit, with the person's UTC date as "Accessed" (`now` defaults to the clock).
function citationText(hit, now) {
  const url = textOf(hit && hit.url);
  const title = textOf(hit && hit.title);
  const label = textOf(hit && hit.label) || "U";
  const words = labelWords(label);
  const stamp = captureStamp(hit && hit.capture_ts);
  const href = waybackHref(hit);
  const day = utcDay(now instanceof Date ? now : new Date());
  const middle = stamp
    ? `Archived copy captured ${stamp} UTC by the Internet Archive's Wayback Machine (period label ${label}: ${words}).`
    : `No archived capture time is known (period label ${label}: ${words}).`;
  const link = href ? `${href}.` : "No Wayback Machine link is known.";
  return `${title || url}. ${url}. ${middle} ${link} Accessed ${day}.`;
}

// The anchor that opens a capture: the only place an href is set.
function waybackAnchor(hit, text) {
  const link = waybackLink(hit);
  if (!link.href) return null;
  const anchor = h("a", {
    class: "wayback-link",
    href: link.href,
    target: "_blank",
    rel: "noopener noreferrer",
  }, [text || "Open on the Wayback Machine", h("span", { class: "visually-hidden" }, [" (opens in a new tab)"])]);
  if (!link.approximate) return anchor;
  return h("span", { class: "wayback-approx" }, [
    anchor,
    h("small", { class: "approx-note" }, ["nearest capture to that date (link form not checked)"]),
  ]);
}

// ------------------------------------------------------------------ small pieces

function badge(label) {
  const code = knownLabel(label);
  return h("span", { class: `badge lab-${code}` }, [
    h("span", { class: "badge-code" }, [textOf(label) || "U"]),
    " ",
    h("span", { class: "badge-words" }, [labelWords(label)]),
  ]);
}

function fact(term, value) {
  if (value === null || value === undefined || value === "") return null;
  return h("div", { class: "fact" }, [h("dt", null, [term]), h("dd", null, [value])]);
}

function evidenceText(hit) {
  const basis = textOf(hit && hit.evidence_basis);
  if (!basis) return null;
  const date = dayText(hit.evidence_date);
  const count = Number.isInteger(hit.evidence_count) && hit.evidence_count > 0 ? hit.evidence_count : null;
  const parts = [`${wordsFor(EVIDENCE_WORDS, basis, basis)} ${date || "an unknown date"}`];
  if (count !== null) parts.push(`(${plural(count, "signal")})`);
  return parts.join(" ");
}

function hitFacts(hit) {
  return h("dl", { class: "facts" }, [
    fact("Captured", captureText(hit.capture_ts)),
    fact("Dated", dayText(hit.dateline)),
    fact("Date known from", wordsFor(BASIS_WORDS, hit.date_basis, "no date")),
    fact("Evidence", evidenceText(hit)),
    fact("Found by", lanesOf(hit).join(", ")),
  ]);
}

function quoteBlock(hit) {
  const snippet = clampChars(hit && hit.snippet, QUOTE_CHARS);
  if (!snippet) return h("p", { class: "no-quote" }, ["No quote is shown for this page."]);
  const when = dayText(hit.capture_ts);
  return h("figure", { class: "quote" }, [
    h("figcaption", null, [when ? `from the capture of ${when}` : "from the stored copy"]),
    h("blockquote", null, [h("p", null, [snippet])]),
  ]);
}

// ------------------------------------------------------------------ renderers
// Each takes the API data it shows and returns a detached element built with h(). None reads or
// writes the page; callbacks come in through `actions` and are optional.

// One result card.
function renderCard(hit, actions) {
  const title = titleOf(hit);
  const read = h("button", { type: "button", class: "card-read", "aria-label": `Read: ${title}` }, ["Read"]);
  on(read, "click", () => act(actions, "read", hit));
  act(actions, "track", hit, read);
  return h("article", { class: "card" }, [
    h("p", { class: "card-host" }, [textOf(hit.host)]),
    h("h4", { class: "card-title" }, [title]),
    badge(hit.label),
    hitFacts(hit),
    quoteBlock(hit),
    h("div", { class: "card-actions" }, [read]),
  ]);
}

// The cards of one answer, grouped by label (in PERIOD_ORDER) or by voice, after the filters.
function renderResults(hits, options) {
  const o = options || {};
  const list = (Array.isArray(hits) ? hits : []).filter((hit) => hit && typeof hit === "object")
    .filter((hit) => !o.datelineOnly || hit.date_basis === "dateline")
    .filter((hit) => !o.voice || voiceOf(hit) === o.voice);
  const root = h("div", { class: "groups" }, []);
  if (!list.length) {
    root.appendChild(h("p", { class: "no-match" }, ["No page matches these choices."]));
    return root;
  }
  const groups = new Map();
  for (const hit of list) {
    const key = o.groupBy === "voice" ? voiceOf(hit) : knownLabel(hit.label);
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(hit);
  }
  let keys = [...groups.keys()];
  if (o.groupBy === "voice") keys.sort((a, b) => groups.get(b).length - groups.get(a).length || a.localeCompare(b));
  else keys = PERIOD_ORDER.filter((label) => groups.has(label));
  for (const key of keys) {
    const members = groups.get(key);
    const head = o.groupBy === "voice"
      ? h("h3", { class: "group-head group-voice" }, [h("span", { class: "group-name" }, [key]), " ", h("span", { class: "group-count" }, [plural(members.length, "page")])])
      : h("h3", { class: "group-head" }, [badge(key), " ", h("span", { class: "group-count" }, [plural(members.length, "page")])]);
    root.appendChild(h("section", { class: "group" }, [head, h("div", { class: "cards" }, members.map((hit) => renderCard(hit, o.actions)))]));
  }
  return root;
}

// The summary line, written by this page from the answer (not a reply).
function renderSummary(data) {
  const hits = data && Array.isArray(data.hits) ? data.hits : [];
  const voices = data && Array.isArray(data.voices) ? data.voices : [];
  const evidence = hits.filter((hit) => hit && isEvidence(hit.label)).length;
  return h("p", { class: "summary-line" }, [
    `${plural(hits.length, "page")} from ${plural(voices.length, "voice")}; ${evidence} ${evidence === 1 ? "is" : "are"} evidence from the period (P1, P2, E).`,
  ]);
}

function laneLine(name, entry) {
  const e = entry && typeof entry === "object" ? entry : {};
  const status = textOf(e.status);
  const parts = [wordsFor(STATUS_WORDS, status, status || "no outcome")];
  if (status === "searched" && Number.isInteger(e.hits)) parts.push(plural(e.hits, "page"));
  const reason = textOf(e.reason);
  if (reason) parts.push(reason);
  if (e.window && typeof e.window === "object" && (e.window.from || e.window.to)) {
    parts.push(`covers ${dayText(e.window.from) || "the start"} to ${dayText(e.window.to) || "now"}`);
  }
  if (Number.isFinite(e.retry_after_s) && e.retry_after_s > 0) parts.push(`try again in ${e.retry_after_s} s`);
  return h("li", { class: status === "searched" || status === "ready" ? "lane" : "lane lane-skipped" }, [
    h("span", { class: "lane-name" }, [textOf(name)]),
    " ",
    h("span", { class: "lane-status" }, [parts.join("; ")]),
  ]);
}

// What one answer searched and what it did not: the envelope's coverage.
function renderCoverage(cov) {
  const root = h("section", { class: "coverage-block", "aria-label": "Coverage of this answer" }, []);
  if (!cov || typeof cov !== "object") {
    root.appendChild(h("p", { class: "coverage-none" }, ["The server reported no coverage for this answer."]));
    return root;
  }
  root.appendChild(h("h3", { class: "label" }, ["What was searched"]));
  const lanes = cov.lanes && typeof cov.lanes === "object" ? cov.lanes : {};
  const names = Object.keys(lanes).sort();
  root.appendChild(names.length
    ? h("ul", { class: "lanes" }, names.map((name) => laneLine(name, lanes[name])))
    : h("p", null, ["No source was searched."]));
  const w = cov.window && typeof cov.window === "object" ? cov.window : null;
  if (w && (w.from || w.to)) {
    root.appendChild(h("p", { class: "coverage-line" }, [`Period covered: ${dayText(w.from) || "the start"} to ${dayText(w.to) || "now"}.`]));
  }
  const remote = cov.remote && typeof cov.remote === "object" ? cov.remote : null;
  const used = remote && Number.isInteger(remote.used) ? String(remote.used) : "not reported";
  let line = `Requests to the Internet Archive for this answer: ${used}`;
  if (remote && Number.isInteger(remote.left_undone) && remote.left_undone > 0) line += ` (${remote.left_undone} left undone)`;
  root.appendChild(h("p", { class: "coverage-line" }, [`${line}.`]));
  const version = cov.exclusions && typeof cov.exclusions === "object" ? textOf(cov.exclusions.version) : "";
  if (version) root.appendChild(h("p", { class: "coverage-line" }, [`Exclusion ledger version ${version}.`]));
  const notes = Array.isArray(cov.notes) ? cov.notes.filter((n) => n && textOf(n.text)) : [];
  if (cov.evidence_thin === true && !notes.some((n) => n.kind === "evidence_thin")) {
    root.appendChild(h("p", { class: "coverage-line" }, ["Little period evidence was found in what was searched."]));
  }
  if (notes.length) root.appendChild(h("ul", { class: "coverage-notes" }, notes.map((n) => h("li", null, [textOf(n.text)]))));
  if (cov.hits === 0) root.appendChild(h("p", { class: "absence" }, [ABSENCE_SENTENCE]));
  return root;
}

// What this install can search, from the coverage call: shown before the first question.
function renderInstall(data) {
  const d = data && typeof data === "object" ? data : {};
  const root = h("section", { class: "coverage-block", "aria-label": "What this server can search" }, [
    h("h3", { class: "label" }, ["What this server can search"]),
  ]);
  const lanes = Array.isArray(d.lanes) ? d.lanes : [];
  root.appendChild(h("ul", { class: "lanes" }, lanes.map((lane) => laneLine(lane && lane.name, lane))));
  const steps = Array.isArray(d.fetch_steps) ? d.fetch_steps : [];
  if (steps.length) {
    root.appendChild(h("p", { class: "coverage-line" }, [
      `Looking up one page: ${steps.map((s) => `${textOf(s && s.name)} ${wordsFor(STATUS_WORDS, s && s.status, textOf(s && s.status))}`).join(", ")}.`,
    ]));
  }
  const version = d.exclusions && typeof d.exclusions === "object" ? textOf(d.exclusions.version) : "";
  if (version) root.appendChild(h("p", { class: "coverage-line" }, [`Exclusion ledger version ${version}.`]));
  return root;
}

// The timeline of one answer: one button per bucket, its bar split by label.
function renderTimeline(buckets, options) {
  const o = options || {};
  const list = (Array.isArray(buckets) ? buckets : []).filter((b) => b && typeof b === "object" && textOf(b.start));
  const root = h("div", { class: "timeline-inner" }, []);
  const head = h("div", { class: "timeline-head" }, [h("h3", { class: "label", id: "timeline-title" }, ["Pages by period"])]);
  if (o.narrowed) {
    const whole = h("button", { type: "button", class: "quiet-button" }, ["Show the whole period"]);
    on(whole, "click", () => act(o.actions, "whole"));
    head.appendChild(whole);
  }
  root.appendChild(head);
  root.appendChild(h("ul", { class: "legend" }, PERIOD_ORDER.map((label) => h("li", null, [
    h("span", { class: `swatch lab-${label}`, "aria-hidden": "true" }, []), ` ${label} ${LABEL_WORDS[label]}`,
  ]))));
  const max = Math.max(1, ...list.map((b) => (Number.isInteger(b.total) ? b.total : 0)));
  const chosen = list.findIndex((b) => b.start === o.selected);
  const reachable = chosen >= 0 ? chosen : 0;
  const buttons = [];
  const group = h("div", { class: "timeline", role: "group", "aria-labelledby": "timeline-title" }, []);
  list.forEach((bucket, index) => {
    const total = Number.isInteger(bucket.total) ? bucket.total : 0;
    const counts = bucket.counts && typeof bucket.counts === "object" ? bucket.counts : {};
    const evidence = PERIOD_EVIDENCE.reduce((sum, label) => sum + (Number.isInteger(counts[label]) ? counts[label] : 0), 0);
    const selected = o.selected === bucket.start;
    const height = total > 0 ? Math.max(1, Math.round((total / max) * 20)) : 0;
    const segments = PERIOD_ORDER.filter((label) => Number.isInteger(counts[label]) && counts[label] > 0)
      .map((label) => h("span", { class: `seg lab-${label} s${Math.max(1, Math.round((counts[label] / Math.max(total, 1)) * 20))}` }, []));
    const button = h("button", {
      type: "button",
      class: total > 0 ? "tl-bucket" : "tl-bucket is-empty",
      "aria-pressed": selected ? "true" : "false",
      "aria-label": `${textOf(bucket.start)}: ${plural(total, "page")}, ${evidence} evidence from the period`,
      tabindex: index === reachable ? "0" : "-1",
    }, [
      h("span", { class: "tl-count", "aria-hidden": "true" }, [String(total)]),
      h("span", { class: "tl-track", "aria-hidden": "true" }, [h("span", { class: `tl-bar b${height}` }, segments)]),
      h("span", { class: "tl-label", "aria-hidden": "true" }, [textOf(bucket.start)]),
    ]);
    on(button, "click", () => act(o.actions, "pick", bucket.start));
    on(button, "keydown", (event) => {
      const moves = { ArrowRight: index + 1, ArrowDown: index + 1, ArrowLeft: index - 1, ArrowUp: index - 1, Home: 0, End: buttons.length - 1 };
      if (!Object.prototype.hasOwnProperty.call(moves, event.key)) return;
      const target = buttons[Math.min(buttons.length - 1, Math.max(0, moves[event.key]))];
      event.preventDefault();
      for (const b of buttons) b.setAttribute("tabindex", b === target ? "0" : "-1");
      target.focus();
    });
    buttons.push(button);
    group.appendChild(button);
  });
  root.appendChild(group);
  root.appendChild(h("p", { class: "visually-hidden" }, ["Choose a period to ask again for it alone. Arrow keys move between periods."]));
  return root;
}

// The voices of one answer; choosing one filters the cards (no call).
function renderVoices(voices, options) {
  const o = options || {};
  const list = (Array.isArray(voices) ? voices : []).filter((v) => v && typeof v === "object" && textOf(v.voice));
  const root = h("div", { class: "voices-inner" }, [h("h3", { class: "label" }, ["Voices"])]);
  const rows = h("ul", { class: "voice-list" }, []);
  for (const v of list) {
    const labels = v.labels && typeof v.labels === "object" ? v.labels : {};
    const counts = PERIOD_ORDER.filter((label) => Number.isInteger(labels[label]) && labels[label] > 0)
      .map((label) => `${label} ${labels[label]}`).join(", ");
    const pressed = o.selected === v.voice;
    const pick = h("button", { type: "button", class: "voice-pick", "aria-pressed": pressed ? "true" : "false" }, [textOf(v.voice)]);
    on(pick, "click", () => act(o.actions, "pick", v.voice));
    rows.appendChild(h("li", { class: "voice" }, [
      pick,
      h("span", { class: "voice-facts" }, [
        `${wordsFor(VOICE_KIND_WORDS, v.kind, "kind not known")}; ${plural(Number.isInteger(v.hits) ? v.hits : 0, "page")}${counts ? `; ${counts}` : ""}`,
      ]),
    ]));
  }
  root.appendChild(rows);
  const all = h("button", { type: "button", class: "quiet-button", disabled: !o.selected }, ["Show all voices"]);
  on(all, "click", () => act(o.actions, "all"));
  root.appendChild(all);
  return root;
}

// Pages gone from the live web (local mode), with archived copies when the server found them.
function renderDeadPages(data) {
  const dead = data && Array.isArray(data.dead_pages) ? data.dead_pages : [];
  const copies = data && Array.isArray(data.archived_of_dead) ? data.archived_of_dead : [];
  const root = h("section", { class: "dead-inner", "aria-label": "Gone from the live web" }, [
    h("h3", { class: "label" }, ["Gone from the live web"]),
  ]);
  root.appendChild(h("ul", { class: "dead-list" }, dead.filter((p) => p && typeof p === "object").map((p) => {
    const copy = copies.find((c) => c && c.url === p.url) || null;
    const status = Number.isInteger(p.status) ? `status ${p.status}` : "no answer";
    return h("li", null, [
      h("span", { class: "dead-url" }, [textOf(p.url)]),
      " ",
      h("span", { class: "dead-why" }, [`(${[status, textOf(p.reason)].filter(Boolean).join("; ")})`]),
      " ",
      copy ? waybackAnchor({ url: copy.url, replay_url: copy.replay_url, capture_ts: copy.capture_ts }, `Archived copy of ${captureText(copy.capture_ts) || "an unknown date"}`) : h("span", { class: "dead-none" }, ["no archived copy found"]),
    ]);
  })));
  return root;
}

// The trails from one result; a trail to a result of the current answer opens that card.
function renderTrails(data, options) {
  const o = options || {};
  const trails = data && Array.isArray(data.trails) ? data.trails : [];
  const known = o.hitIds instanceof Set ? o.hitIds : new Set(Array.isArray(o.hitIds) ? o.hitIds : []);
  const root = h("section", { class: "trails", "aria-label": "Trails" }, [h("h3", { class: "label" }, ["Trails"])]);
  if (!trails.length) {
    root.appendChild(h("p", null, ["No trail leads on from this page in this answer."]));
    return root;
  }
  root.appendChild(h("ul", { class: "trail-list" }, trails.filter((t) => t && typeof t === "object").map((t) => {
    const parts = [
      h("span", { class: "trail-kind" }, [wordsFor(TRAIL_WORDS, t.kind, textOf(t.kind) || "Trail")]),
      ": ",
      h("span", { class: "trail-url" }, [textOf(t.url)]),
    ];
    if (textOf(t.note)) parts.push(h("small", { class: "trail-note" }, [` (${textOf(t.note)})`]));
    if (typeof t.hit_id === "string" && known.has(t.hit_id)) {
      const open = h("button", { type: "button", class: "quiet-button trail-open", "aria-label": `Open this result: ${textOf(t.url)}` }, ["Open this result"]);
      on(open, "click", () => act(o.actions, "open", t.hit_id));
      parts.push(" ", open);
    }
    return h("li", { class: "trail" }, parts);
  })));
  return root;
}

// The versions of one address held by the Wayback Machine, from the history call.
function renderVersions(data, coverage, options) {
  const d = data && typeof data === "object" ? data : {};
  const versions = Array.isArray(d.versions) ? d.versions : [];
  const root = h("section", { class: "versions", "aria-label": "Versions on the Wayback Machine" }, [
    h("h3", { class: "label" }, ["Versions on the Wayback Machine"]),
  ]);
  const lane = coverage && coverage.lanes && typeof coverage.lanes === "object" ? coverage.lanes.wayback : null;
  if (lane && typeof lane === "object") {
    const status = textOf(lane.status);
    root.appendChild(h("p", { class: "versions-status" }, [
      `Wayback Machine: ${wordsFor(STATUS_WORDS, status, status || "no outcome")}${textOf(lane.reason) ? `; ${textOf(lane.reason)}` : ""}.`,
    ]));
  }
  if (!versions.length) {
    root.appendChild(h("p", null, ["No version of this address was listed."]));
    return root;
  }
  root.appendChild(h("ul", { class: "version-list" }, versions.filter((v) => v && typeof v === "object").map((v) => {
    const first = captureText(v.first_ts) || "an unknown time";
    const last = captureText(v.last_ts);
    const span = last && last !== first ? `${first} to ${last}` : first;
    const facts = [plural(Number.isInteger(v.captures) ? v.captures : 0, "capture")];
    if (textOf(v.statuscode)) facts.push(`status ${textOf(v.statuscode)}`);
    if (textOf(v.digest)) facts.push(`content ${textOf(v.digest).slice(0, 8)}`);
    return h("li", { class: "version" }, [
      h("span", { class: "version-span" }, [span]),
      " ",
      h("span", { class: "version-facts" }, [`(${facts.join(", ")})`]),
      " ",
      waybackAnchor({ url: d.url, replay_url: v.replay_url, capture_ts: v.first_ts }, "Open this version"),
    ]);
  })));
  return root;
}

// An error's message as the middle of a sentence: no closing full stop, which the caller adds.
function errorWords(error) {
  const e = error && typeof error === "object" ? error : {};
  return textOf(e.message).trim().replace(/[.\s]+$/, "") || "the server did not say why";
}

// An error envelope's error, in words, with the wait it asks for.
function renderError(error, lead) {
  const e = error && typeof error === "object" ? error : {};
  const message = errorWords(e);
  const parts = [`${lead || "That did not work"}: ${message}`];
  if (textOf(e.kind)) parts.push(` (${textOf(e.kind)})`);
  parts.push(".");
  if (Number.isFinite(e.retry_after_s) && e.retry_after_s > 0) parts.push(` Try again in ${e.retry_after_s} s.`);
  return h("p", { class: "error-line" }, [parts.join("")]);
}

// The reading pane for one hit. Shared mode: built from the hit alone. Local mode: the stored copy
// from the fetch call as well (`options.stored`, the fetch envelope's data).
function renderReader(hit, options) {
  const o = options || {};
  const stored = o.stored && typeof o.stored === "object" ? o.stored : null;
  const page = stored && stored.page && typeof stored.page === "object" ? stored.page : null;
  const shown = page ? { ...hit, ...page, label: hit.label, lanes: hit.lanes, lane: hit.lane } : hit;
  const root = h("div", { class: "reader-inner" }, []);

  const close = h("button", { type: "button", class: "quiet-button reader-close", "aria-label": "Close the reading pane" }, ["Close"]);
  on(close, "click", () => act(o.actions, "close"));
  root.appendChild(h("header", { class: "reader-banner" }, [
    h("div", { class: "banner-top" }, [h("p", { class: "label banner-kicker" }, ["Archived page"]), close]),
    h("h2", { class: "reader-title", id: "reader-title", tabindex: "-1" }, [titleOf(shown)]),
    h("p", { class: "reader-url" }, [textOf(shown.url)]),
    badge(hit.label),
  ]));

  const facts = hitFacts(shown);
  if (page && textOf(page.digest)) facts.appendChild(fact("Content digest", textOf(page.digest)));
  if (stored && textOf(stored.fetched_via)) facts.appendChild(fact("Found through", textOf(stored.fetched_via)));
  root.appendChild(facts);
  if (page && ts14(page.capture_ts) && ts14(page.capture_ts) !== ts14(hit.capture_ts)) {
    root.appendChild(h("p", { class: "reader-note" }, [ts14(hit.capture_ts)
      ? `This stored copy was captured ${captureText(page.capture_ts)}, not at the capture the search found (${captureText(hit.capture_ts)}).`
      : `This stored copy was captured ${captureText(page.capture_ts)}; the search result itself gave no capture time.`,
    ]));
  }
  root.appendChild(quoteBlock(hit));

  const actionsRow = h("div", { class: "reader-actions" }, []);
  // The main link is the hit's own, the one "Copy citation" cites. When the stored copy is another
  // capture, its link is offered as well, labelled as such.
  const hitHref = waybackHref(hit);
  const pageHref = page ? waybackHref({ ...page, evidence_date: null }) : null;
  const anchor = hitHref ? waybackAnchor(hit) : (pageHref ? waybackAnchor({ ...page, evidence_date: null }) : null);
  actionsRow.appendChild(anchor || h("p", { class: "no-link" }, ["No Wayback Machine link is known for this page."]));
  if (hitHref && pageHref && pageHref !== hitHref) {
    actionsRow.appendChild(waybackAnchor({ ...page, evidence_date: null }, "Open the capture of the stored copy"));
  }
  const copy = h("button", { type: "button", class: "quiet-button" }, ["Copy citation"]);
  on(copy, "click", () => act(o.actions, "copy", hit));
  actionsRow.appendChild(copy);
  root.appendChild(actionsRow);
  if (textOf(o.copyNote)) root.appendChild(h("p", { class: "copy-note" }, [textOf(o.copyNote)]));
  if (textOf(o.copyFallback)) {
    root.appendChild(h("div", { class: "copy-fallback" }, [
      h("p", null, ["Copying did not work in this browser. The citation is selected below: copy it with Ctrl+C or Cmd+C."]),
      h("textarea", { readonly: true, rows: "4", class: "copy-text", "aria-label": "Citation text" }, [textOf(o.copyFallback)]),
    ]));
  }

  const more = h("div", { class: "reader-more" }, []);
  const versionsButton = h("button", { type: "button", class: "quiet-button", disabled: !!o.versionsLoading }, [
    "List versions", h("small", { class: "button-cost" }, [" (asks the Wayback Machine once)"]),
  ]);
  on(versionsButton, "click", () => act(o.actions, "versions", hit));
  const trailsButton = h("button", { type: "button", class: "quiet-button", disabled: !!o.trailsLoading }, ["Trails"]);
  on(trailsButton, "click", () => act(o.actions, "trails", hit));
  more.appendChild(versionsButton);
  more.appendChild(trailsButton);
  root.appendChild(more);
  if (o.versionsLoading) root.appendChild(h("p", { class: "loading" }, ["Asking the Wayback Machine for the versions..."]));
  if (o.versions && typeof o.versions === "object") {
    root.appendChild(o.versions.ok === true
      ? renderVersions(o.versions.data, o.versions.coverage, o)
      : renderError(o.versions.error, "The versions could not be listed"));
  }
  if (o.trailsLoading) root.appendChild(h("p", { class: "loading" }, ["Finding trails..."]));
  if (o.trails && typeof o.trails === "object") {
    root.appendChild(o.trails.ok === true
      ? renderTrails(o.trails.data, o)
      : renderError(o.trails.error, "The trails could not be found"));
  }

  if (o.fullText) {
    const block = h("section", { class: "stored", "aria-label": "Stored copy" }, [
      h("h3", { class: "label" }, ["Stored copy held on this machine"]),
    ]);
    if (o.storedLoading) block.appendChild(h("p", { class: "loading" }, ["Reading the stored copy..."]));
    if (o.storedError) block.appendChild(renderError(o.storedError, "The stored copy could not be read"));
    if (stored) {
      if (stored.truncated === true) block.appendChild(h("p", { class: "stored-part" }, ["Shown in part."]));
      const notes = Array.isArray(stored.notes) ? stored.notes.map(textOf).filter(Boolean) : [];
      if (notes.length) block.appendChild(h("ul", { class: "stored-notes" }, notes.map((n) => h("li", null, [n]))));
      const text = textOf(stored.text);
      block.appendChild(text
        ? h("div", { class: "stored-text", tabindex: "0", role: "region", "aria-label": "Stored text" }, [text])
        : h("p", null, ["No stored text was returned for this page."]));
    }
    root.appendChild(block);
  } else {
    root.appendChild(h("p", { class: "reader-note" }, [
      "This server does not show stored text. Open the page on the Wayback Machine to read it.",
    ]));
  }
  return root;
}

// ------------------------------------------------------------------ talking to the server

function offlineEnvelope() {
  return {
    ok: false,
    data: null,
    error: { kind: "offline", message: "the server could not be reached", retry_after_s: null },
    coverage: null,
    warnings: [],
    request: null,
    api: "v1",
    version: null,
  };
}

// The one way this page talks to the server: GET of one API_CALLS entry. Resolves with the
// envelope, ok or not; a network failure resolves with an offline envelope. Never rejects for a
// server or network failure; throws only for a call or parameter this page does not know.
async function apiGet(name, params) {
  if (!Object.prototype.hasOwnProperty.call(API_CALLS, name)) throw new Error(`apiGet: unknown call ${name}`);
  const call = API_CALLS[name];
  const query = new URLSearchParams();
  for (const key of Object.keys(params || {})) {
    if (!call.params.includes(key)) throw new Error(`apiGet: ${name} takes no parameter ${key}`);
  }
  for (const key of call.params) {
    const value = params ? params[key] : undefined;
    if (value === null || value === undefined || value === "") continue;
    query.append(key, String(value));
  }
  const text = query.toString();
  let response;
  try {
    response = await fetch(text ? `${call.path}?${text}` : call.path, {
      method: call.method,
      headers: { "Accept": "application/json" },
      credentials: "same-origin",
      cache: "no-store",
      referrerPolicy: "no-referrer",
    });
  } catch (err) {
    return offlineEnvelope();
  }
  let body = null;
  try {
    body = await response.json();
  } catch (err) {
    body = null;
  }
  if (body && typeof body === "object" && typeof body.ok === "boolean" && (body.ok ? "data" in body : body.error && typeof body.error === "object")) {
    return body;
  }
  const env = offlineEnvelope();
  env.error = { kind: "internal", message: `the server answered with status ${response.status} and no readable answer`, retry_after_s: null };
  return env;
}

// ------------------------------------------------------------------ the page

const state = {
  mode: null,
  fullText: false,
  busy: false,
  asked: null,
  narrowed: null,
  answer: null,
  answerEnv: null,
  groupBy: "label",
  datelineOnly: false,
  voice: null,
  reader: null,
  readButtons: new Map(),
  path: [],
  pathIndex: -1,
  slashKey: true,
};

function byId(id) {
  return document.getElementById(id);
}

function setChildren(node, children) {
  node.replaceChildren();
  appendAll(node, children);
}

function show(node, visible) {
  if (visible) node.removeAttribute("hidden");
  else node.setAttribute("hidden", "");
}

function announce(text) {
  byId("status").textContent = text;
}

// Runs one page action; a fault in this page is reported in the status line, never left unhandled.
function run(task) {
  Promise.resolve().then(task).catch(reportFault);
}

function keptQuestionsText(days) {
  if (days === 0) return "This server does not store the questions it is asked.";
  if (Number.isInteger(days) && days > 0) {
    return `This server keeps the questions it is asked for ${plural(days, "day")}, for the operator's review.`;
  }
  return "This server may keep the questions it is asked.";
}

async function start() {
  try {
    await startInner();
  } catch (err) {
    showFatal({ kind: "internal", message: "the page could not read the server's answer", retry_after_s: null });
  }
}

async function startInner() {
  show(byId("fatal"), false);
  const env = await apiGet("coverage", {});
  if (env.ok !== true || !env.data || typeof env.data !== "object") {
    showFatal(env.error);
    return;
  }
  const d = env.data;
  state.mode = textOf(d.mode) || null;
  state.fullText = !!(d.capabilities && d.capabilities.full_text === true);
  byId("mode-line").textContent = state.fullText
    ? "Local mode, on this machine: stored copies are shown in the reading pane."
    : "Shared server: stored page text is not shown here; each result opens on the Wayback Machine.";
  const notice = byId("notice");
  notice.textContent = textOf(d.notice);
  show(notice, !!textOf(d.notice));
  byId("kept-questions").textContent = keptQuestionsText(d.questions_kept_days);
  const examples = Array.isArray(d.examples) ? d.examples.filter((e) => e && textOf(e.query)) : [];
  const exampleBox = byId("examples");
  if (examples.length) {
    setChildren(exampleBox, [
      h("h3", { class: "label" }, ["Try"]),
      h("ul", { class: "example-list" }, examples.map((e) => {
        const period = [dayText(e.date_from), dayText(e.date_to)];
        const words = period[0] && period[1] ? (period[0] === period[1] ? ` (${period[0]})` : ` (${period[0]} to ${period[1]})`)
          : period[0] ? ` (from ${period[0]})` : period[1] ? ` (up to ${period[1]})` : "";
        const button = h("button", { type: "button", class: "example" }, [`${textOf(e.query)}${words}`]);
        on(button, "click", () => {
          byId("ask-query").value = textOf(e.query);
          byId("ask-from").value = textOf(e.date_from);
          byId("ask-to").value = textOf(e.date_to);
          run(() => ask({ query: textOf(e.query), date_from: textOf(e.date_from), date_to: textOf(e.date_to) }, "ask"));
        });
        return h("li", null, [button]);
      })),
    ]);
  } else {
    setChildren(exampleBox, []);
  }
  setChildren(byId("coverage"), [renderInstall(d)]);
  show(byId("app"), true);
}

function showFatal(error) {
  const box = byId("fatal");
  const again = h("button", { type: "button", class: "quiet-button" }, ["Try again"]);
  on(again, "click", () => run(start));
  setChildren(box, [
    h("h2", null, ["The companion could not start"]),
    renderError(error, "The server's coverage could not be read"),
    again,
  ]);
  show(byId("app"), false);
  show(box, true);
}

function readForm() {
  return {
    query: byId("ask-query").value.trim(),
    date_from: byId("ask-from").value.trim(),
    date_to: byId("ask-to").value.trim(),
  };
}

// Asks search_past. `record` is "ask", "narrow" or null (a step of the path being revisited).
async function ask(question, record, narrowed) {
  if (state.busy) return;
  if (!question.query) {
    announce("Write a topic first.");
    byId("ask-query").focus();
    return;
  }
  if (!question.date_from && !question.date_to) {
    announce("Give a period: a year in From, To or both.");
    byId("ask-from").focus();
    return;
  }
  for (const [key, id, name] of [["date_from", "ask-from", "From"], ["date_to", "ask-to", "To"]]) {
    if (question[key] && !isDateForm(question[key])) {
      announce(`${name} must be a year (2004), a month (2004-06) or a day (2004-06-15).`);
      byId(id).focus();
      return;
    }
  }
  state.busy = true;
  const results = byId("results");
  results.setAttribute("aria-busy", "true");
  byId("ask-button").setAttribute("disabled", "");
  announce("Searching...");
  try {
    const env = await apiGet("search_past", {
      query: question.query,
      date_from: question.date_from,
      date_to: question.date_to,
      limit: SEARCH_LIMIT,
    });
    if (!narrowed || !state.asked) state.asked = { ...question };
    state.narrowed = narrowed || null;
    state.answerEnv = env;
    state.answer = env.ok === true && env.data && typeof env.data === "object" ? env.data : null;
    state.voice = null;
    closeReader(false);
    drawAnswer();
    if (record && env.ok === true) {
      const label = narrowed ? `Narrowed to ${narrowed}` : `Asked: ${clampChars(question.query, 60)}`;
      pushPath({ kind: record, label, question: { ...question }, narrowed: narrowed || null, asked: { ...state.asked } });
    }
    if (env.ok !== true) {
      announce(`That did not work: ${errorWords(env.error)}.`);
    } else if (state.answer && Array.isArray(state.answer.hits) && state.answer.hits.length) {
      announce(byId("summary").textContent);
    } else {
      announce(ABSENCE_SENTENCE);
    }
  } finally {
    state.busy = false;
    results.removeAttribute("aria-busy");
    byId("ask-button").removeAttribute("disabled");
  }
  // The control that asked (a timeline period, a path step) may have been rebuilt: then focus
  // moves to the new results. An ask from the form keeps focus in the form.
  const active = document.activeElement;
  if (!active || active === document.body || !active.isConnected) results.focus();
}

function currentHits() {
  return state.answer && Array.isArray(state.answer.hits) ? state.answer.hits.filter((hit) => hit && typeof hit === "object") : [];
}

function drawAnswer() {
  const env = state.answerEnv;
  const data = state.answer;
  const asked = state.asked;
  const title = byId("map-title");
  if (asked) {
    const period = asked.date_from && asked.date_to
      ? (asked.date_from === asked.date_to ? `in ${asked.date_from}` : `from ${asked.date_from} to ${asked.date_to}`)
      : asked.date_from ? `from ${asked.date_from}` : `up to ${asked.date_to}`;
    title.textContent = `${clampChars(asked.query, 80)}, ${state.narrowed ? `narrowed to ${state.narrowed}` : period}`;
  }
  const warnings = env && Array.isArray(env.warnings) ? env.warnings.map(textOf).filter(Boolean) : [];
  if (!env || env.ok !== true) {
    setChildren(byId("summary"), [renderError(env && env.error)]);
  } else {
    setChildren(byId("summary"), [renderSummary(data), warnings.length ? h("ul", { class: "warnings" }, warnings.map((w) => h("li", null, [w]))) : null]);
  }
  setChildren(byId("coverage"), [env && env.coverage ? renderCoverage(env.coverage) : renderCoverage(null)]);
  const hits = currentHits();
  const timeline = byId("timeline");
  const buckets = data && Array.isArray(data.timeline) ? data.timeline : [];
  if (buckets.length) {
    setChildren(timeline, [renderTimeline(buckets, {
      selected: state.narrowed,
      narrowed: !!state.narrowed,
      actions: {
        pick: (start) => run(() => ask({ ...state.asked, date_from: start, date_to: start }, "narrow", start)),
        whole: () => run(() => ask({ ...state.asked }, "ask", null)),
      },
    })]);
  } else if (state.narrowed) {
    const whole = h("button", { type: "button", class: "quiet-button" }, ["Show the whole period"]);
    on(whole, "click", () => run(() => ask({ ...state.asked }, "ask", null)));
    setChildren(timeline, [whole]);
  } else {
    setChildren(timeline, []);
  }
  show(timeline, buckets.length > 0 || !!state.narrowed);
  drawVoices();
  show(byId("controls"), hits.length > 0);
  drawResults();
  const dead = byId("dead-pages");
  const hasDead = !!(data && Array.isArray(data.dead_pages) && data.dead_pages.length);
  setChildren(dead, hasDead ? [renderDeadPages(data)] : []);
  show(dead, hasDead);
}

function drawVoices() {
  const box = byId("voices");
  const voices = state.answer && Array.isArray(state.answer.voices) ? state.answer.voices : [];
  setChildren(box, voices.length ? [renderVoices(voices, {
    selected: state.voice,
    actions: {
      pick: (voice) => { state.voice = state.voice === voice ? null : voice; drawVoices(); drawResults(); },
      all: () => { state.voice = null; drawVoices(); drawResults(); },
    },
  })] : []);
  show(box, voices.length > 0);
}

function drawResults() {
  const results = byId("results");
  const hits = currentHits();
  state.readButtons = new Map();
  if (!state.answerEnv) {
    setChildren(results, []);
    return;
  }
  if (state.answerEnv.ok !== true) {
    setChildren(results, [h("p", { class: "results-note" }, ["Nothing to show. Your question is still in the box: change it or ask again."])]);
    return;
  }
  if (!hits.length) {
    setChildren(results, [h("div", { class: "empty" }, [h("p", { class: "absence" }, [ABSENCE_SENTENCE])])]);
    return;
  }
  setChildren(results, [renderResults(hits, {
    groupBy: state.groupBy,
    voice: state.voice,
    datelineOnly: state.datelineOnly,
    actions: {
      read: (hit) => openReader(hit, true),
      track: (hit, button) => {
        if (typeof hit.hit_id === "string") state.readButtons.set(hit.hit_id, button);
        if (state.reader && state.reader.hit === hit) button.setAttribute("aria-current", "true");
      },
    },
  })]);
}

// ------------------------------------------------------------------ reading pane

const overlayQuery = typeof window !== "undefined" && window.matchMedia ? window.matchMedia("(max-width: 1099px)") : null;

// Below 1100 pixels the pane covers the window; everything behind it is made inert.
function syncInert() {
  const covering = !!state.reader && !!overlayQuery && overlayQuery.matches;
  for (const node of document.querySelectorAll(".skip-link, .masthead, #notice, .path, .ask-col, .map, .foot")) {
    if (covering) node.setAttribute("inert", "");
    else node.removeAttribute("inert");
  }
}

function drawReader() {
  const pane = byId("reader");
  const r = state.reader;
  if (!r) {
    setChildren(pane, []);
    return;
  }
  setChildren(pane, [renderReader(r.hit, {
    fullText: state.fullText,
    stored: r.stored,
    storedLoading: r.storedLoading,
    storedError: r.storedError,
    versions: r.versions,
    versionsLoading: r.versionsLoading,
    trails: r.trails,
    trailsLoading: r.trailsLoading,
    hitIds: new Set(currentHits().map((hit) => hit.hit_id)),
    copyNote: r.copyNote,
    copyFallback: r.copyFallback,
    actions: {
      close: () => closeReader(true),
      copy: (hit) => run(() => copyCitation(hit)),
      versions: (hit) => run(() => loadVersions(hit)),
      trails: (hit) => run(() => loadTrails(hit)),
      open: (hitId) => {
        const target = currentHits().find((hit) => hit.hit_id === hitId);
        if (target) openReader(target, true);
      },
    },
  })]);
  if (r.copyFallback) {
    const area = pane.querySelector("textarea");
    if (area) {
      area.focus();
      area.select();
    }
  }
}

function openReader(hit, record, answerId) {
  state.reader = {
    hit,
    answerId: answerId !== undefined ? answerId : (state.answer ? textOf(state.answer.answer_id) || null : null),
    stored: null,
    storedLoading: state.fullText,
    storedError: null,
    versions: null,
    versionsLoading: false,
    trails: null,
    trailsLoading: false,
    copyNote: "",
    copyFallback: "",
  };
  const reader = state.reader;
  drawReader();
  show(byId("reader"), true);
  byId("app").classList.add("reading");
  syncInert();
  drawResults();
  const heading = byId("reader-title");
  if (heading) heading.focus();
  announce(`Opened: ${titleOf(hit)}.`);
  if (record) pushPath({ kind: "open", label: `Opened: ${clampChars(titleOf(hit), 60)}`, hit, answerId: reader.answerId });
  if (state.fullText) run(() => loadStored(reader));
}

async function loadStored(reader) {
  const env = await apiGet("fetch", { url: textOf(reader.hit.url), when: ts14(reader.hit.capture_ts), max_chars: STORED_TEXT_CHARS });
  if (state.reader !== reader) return;
  reader.storedLoading = false;
  if (env.ok === true && env.data && typeof env.data === "object") reader.stored = env.data;
  else reader.storedError = env.error;
  redrawReaderKeepingFocus();
  announce(env.ok === true ? "The stored copy is shown." : "The stored copy could not be read.");
}

async function loadVersions(hit) {
  const reader = state.reader;
  if (!reader || reader.versionsLoading) return;
  reader.versionsLoading = true;
  redrawReaderKeepingFocus();
  const env = await apiGet("history", { answer_id: reader.answerId, hit_id: textOf(hit.hit_id) });
  if (state.reader !== reader) return;
  reader.versionsLoading = false;
  reader.versions = env;
  redrawReaderKeepingFocus();
  const list = byId("reader").querySelector(".versions h3, .error-line");
  if (list) {
    list.setAttribute("tabindex", "-1");
    list.focus();
  }
  const versions = env.ok === true && env.data && Array.isArray(env.data.versions) ? env.data.versions : [];
  announce(env.ok === true ? `${plural(versions.length, "version")} listed.` : "The versions could not be listed.");
}

async function loadTrails(hit) {
  const reader = state.reader;
  if (!reader || reader.trailsLoading) return;
  reader.trailsLoading = true;
  redrawReaderKeepingFocus();
  const env = await apiGet("trails", { answer_id: reader.answerId, hit_id: textOf(hit.hit_id), limit: TRAILS_LIMIT });
  if (state.reader !== reader) return;
  reader.trailsLoading = false;
  reader.trails = env;
  redrawReaderKeepingFocus();
  const list = byId("reader").querySelector(".trails h3, .error-line");
  if (list) {
    list.setAttribute("tabindex", "-1");
    list.focus();
  }
  const trails = env.ok === true && env.data && Array.isArray(env.data.trails) ? env.data.trails : [];
  announce(env.ok === true ? `${plural(trails.length, "trail")} found.` : "The trails could not be found.");
}

// Redraws the pane; focus that was inside it goes back to the pane's heading.
function redrawReaderKeepingFocus() {
  const pane = byId("reader");
  const inside = pane.contains(document.activeElement);
  drawReader();
  if (inside) {
    const heading = byId("reader-title");
    if (heading) heading.focus();
  }
}

function closeReader(restoreFocus) {
  const hit = state.reader ? state.reader.hit : null;
  state.reader = null;
  drawReader();
  show(byId("reader"), false);
  byId("app").classList.remove("reading");
  syncInert();
  if (!restoreFocus) return;
  drawResults();
  const button = hit && typeof hit.hit_id === "string" ? state.readButtons.get(hit.hit_id) : null;
  (button || byId("results")).focus();
}

async function copyText(text) {
  try {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch (err) {
    return false;
  }
  return false;
}

async function copyCitation(hit) {
  const reader = state.reader;
  if (!reader) return;
  const text = citationText(hit);
  const done = await copyText(text);
  if (state.reader !== reader) return;
  reader.copyNote = done ? "Citation copied." : "";
  reader.copyFallback = done ? "" : text;
  drawReader();
  announce(done ? "Citation copied." : "Copying did not work; the citation is selected for you to copy.");
}

// ------------------------------------------------------------------ the path strip

function pushPath(entry) {
  state.path.push(entry);
  state.pathIndex = state.path.length - 1;
  drawPath();
}

function drawPath() {
  const list = byId("path-list");
  if (!state.path.length) {
    setChildren(list, [h("li", { class: "path-empty" }, ["Nothing yet."])]);
  } else {
    setChildren(list, state.path.map((entry, index) => {
      const button = h("button", {
        type: "button",
        class: entry.kind === "open" ? "path-button path-open" : "path-button",
        "aria-current": index === state.pathIndex ? "step" : null,
        title: entry.label,
      }, [entry.label]);
      on(button, "click", () => run(() => revisit(index)));
      return h("li", { class: "path-step" }, [index > 0 ? h("span", { class: "path-sep", "aria-hidden": "true" }, [" > "]) : null, button]);
    }));
  }
  const opened = state.path.some((entry) => entry.kind === "open");
  const copy = byId("copy-path");
  if (opened) copy.removeAttribute("disabled");
  else copy.setAttribute("disabled", "");
}

async function revisit(index) {
  const entry = state.path[index];
  if (!entry) return;
  state.pathIndex = index;
  if (entry.kind === "open") {
    openReader(entry.hit, false, entry.answerId);
  } else {
    state.asked = { ...entry.asked };
    byId("ask-query").value = entry.asked.query;
    byId("ask-from").value = entry.asked.date_from;
    byId("ask-to").value = entry.asked.date_to;
    await ask(entry.question, null, entry.narrowed);
  }
  drawPath();
}

async function copyPath() {
  const seen = new Set();
  const lines = [];
  for (const entry of state.path) {
    if (entry.kind !== "open") continue;
    const line = citationText(entry.hit);
    const key = `${textOf(entry.hit.url)}|${textOf(entry.hit.capture_ts)}`;
    if (seen.has(key)) continue;
    seen.add(key);
    lines.push(line);
  }
  if (!lines.length) return;
  const text = lines.join("\n");
  if (await copyText(text)) {
    announce(`${plural(lines.length, "citation")} copied.`);
    return;
  }
  const area = h("textarea", { readonly: true, rows: "6", class: "copy-text", "aria-label": "Citations of the opened pages" }, [text]);
  const nav = document.querySelector(".path");
  const old = nav.querySelector(".copy-fallback");
  if (old) old.remove();
  const box = h("div", { class: "copy-fallback" }, [h("p", null, ["Copying did not work in this browser. The citations are selected below: copy them with Ctrl+C or Cmd+C."]), area]);
  nav.appendChild(box);
  area.focus();
  area.select();
  announce("Copying did not work; the citations are selected for you to copy.");
}

// ------------------------------------------------------------------ wiring

function wire() {
  on(byId("ask-form"), "submit", (event) => {
    event.preventDefault();
    run(() => ask(readForm(), "ask", null));
  });
  on(byId("skip-link"), "click", () => {
    const results = byId("results");
    (results.firstChild ? results : byId("main")).focus();
  });
  on(byId("copy-path"), "click", () => run(copyPath));
  const byLabel = byId("group-label");
  const byVoice = byId("group-voice");
  const setGroup = (value) => {
    state.groupBy = value;
    byLabel.setAttribute("aria-pressed", value === "label" ? "true" : "false");
    byVoice.setAttribute("aria-pressed", value === "voice" ? "true" : "false");
    drawResults();
  };
  on(byLabel, "click", () => setGroup("label"));
  on(byVoice, "click", () => setGroup("voice"));
  on(byId("dateline-only"), "change", (event) => {
    state.datelineOnly = !!event.target.checked;
    drawResults();
  });
  on(byId("slash-key"), "change", (event) => {
    state.slashKey = !!event.target.checked;
  });
  on(document, "keydown", (event) => {
    if (event.key === "Escape" && state.reader) {
      event.preventDefault();
      closeReader(true);
      return;
    }
    if (event.key !== "/" || !state.slashKey || event.ctrlKey || event.metaKey || event.altKey) return;
    const target = event.target;
    const tag = target && target.tagName ? target.tagName.toLowerCase() : "";
    if (tag === "input" || tag === "textarea" || tag === "select" || (target && target.isContentEditable)) return;
    event.preventDefault();
    byId("ask-query").focus();
  });
  if (overlayQuery) {
    const sync = guarded(() => syncInert());
    if (typeof overlayQuery.addEventListener === "function") overlayQuery.addEventListener("change", sync);
    else if (typeof overlayQuery.addListener === "function") overlayQuery.addListener(sync);
  }
  // The last net: a fault that escaped every guard is still said in the status line.
  window.addEventListener("unhandledrejection", (event) => {
    event.preventDefault();
    reportFault(event.reason);
  });
  window.addEventListener("error", () => reportFault(null));
}

function boot() {
  const note = byId("boot-note");
  if (note) note.setAttribute("hidden", "");
  try {
    wire();
    drawPath();
  } catch (err) {
    reportFault(err);
  }
  run(start);
}

if (typeof module === "object" && module.exports) {
  module.exports = { h, waybackHref, labelWords, citationText, renderCard, renderCoverage,
                     renderTimeline, renderVoices, renderTrails, renderVersions, renderReader,
                     renderResults, renderSummary, renderInstall, renderDeadPages, renderError,
                     keptQuestionsText, clampChars, isSafeWaybackLink, isDateForm, guarded,
                     apiGet, API_CALLS };
} else {
  document.addEventListener("DOMContentLoaded", boot);
}
