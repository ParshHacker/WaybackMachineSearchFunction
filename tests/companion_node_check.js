// Checks the companion's renderers in plain node, with no package and no browser:
//   node tests/companion_node_check.js        (from the repository root)
// tests/test_companion.py runs it when node is installed and skips it when not. It loads
// pastsearch/web/app.js as a module against a minimal fake document, runs every render* function
// on every companion fixture, and asserts that text from the API only ever becomes text.
'use strict';

const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");

// ------------------------------------------------------------------ the fake document

const created = [];     // every element the page asked for, in order
const textNodes = [];   // every text node the page asked for

class FakeText {
  constructor(text) {
    this.nodeType = 3;
    this.data = String(text);
  }
  get textContent() {
    return this.data;
  }
}

class FakeElement {
  constructor(tag) {
    this.nodeType = 1;
    this.tagName = String(tag).toUpperCase();
    this.attributes = {};
    this.children = [];
    this.listeners = {};
  }
  appendChild(child) {
    assert.ok(child && (child instanceof FakeElement || child instanceof FakeText), "appendChild of something that is not a node");
    this.children.push(child);
    return child;
  }
  setAttribute(name, value) {
    this.attributes[name] = String(value);
  }
  getAttribute(name) {
    return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null;
  }
  addEventListener(type, handler) {
    assert.strictEqual(typeof handler, "function");
    (this.listeners[type] = this.listeners[type] || []).push(handler);
  }
  dispatch(type, event) {
    for (const handler of this.listeners[type] || []) handler(event || { preventDefault() {} });
  }
  focus() {
    this.focused = true;
  }
  get textContent() {
    return this.children.map((c) => c.textContent).join("");
  }
  set textContent(value) {
    this.children = [new FakeText(value)];
  }
}

globalThis.document = {
  createElement(tag) {
    const el = new FakeElement(tag);
    created.push(el);
    return el;
  },
  createTextNode(text) {
    const node = new FakeText(text);
    textNodes.push(node);
    return node;
  },
};

const app = require(path.join(__dirname, "..", "pastsearch", "web", "app.js"));

function fixture(name) {
  return JSON.parse(fs.readFileSync(path.join(__dirname, "fixtures", `companion_${name}.json`), "utf8"));
}

// Every element and text node under `el`.
function walk(el, out) {
  const acc = out || { elements: [], texts: [] };
  if (el instanceof FakeText) {
    acc.texts.push(el.data);
    return acc;
  }
  acc.elements.push(el);
  for (const child of el.children) walk(child, acc);
  return acc;
}

function isElement(value) {
  return value instanceof FakeElement;
}

function findAll(el, predicate) {
  return walk(el).elements.filter(predicate);
}

function textIn(el) {
  return walk(el).texts;
}

// Asserts that `needle` appears in a text node of `root` and in no attribute but aria-label and title.
function assertOnlyText(root, needle, what) {
  const seen = walk(root);
  assert.ok(seen.texts.some((t) => t.includes(needle)), `${what} is not in any text node: ${needle}`);
  for (const el of seen.elements) {
    for (const [name, value] of Object.entries(el.attributes)) {
      if (name === "aria-label" || name === "title") continue;
      assert.ok(!value.includes(needle), `${what} reached the attribute ${name} of <${el.tagName}>`);
    }
  }
}

let checks = 0;
function check(name, fn) {
  fn();
  checks += 1;
  if (process.env.COMPANION_CHECK_VERBOSE) console.log(`ok ${name}`);
}

const NOW = new Date(Date.UTC(2026, 11, 17, 9, 30, 0));
const shared = fixture("search_past_shared");
const local = fixture("search_past_local");
const coverage = fixture("coverage");
const fetched = fixture("fetch_local");
const history = fixture("history");
const trails = fixture("trails");
const failure = fixture("error");
const hostile = fixture("hostile");
const firstHit = shared.data.hits[0];

// ------------------------------------------------------------------ every renderer on every fixture

// `others`: also render the pane with the history and trails fixtures (real Wayback links).
function renderAnswer(env, others) {
  const data = env.data;
  const out = [];
  const hitIds = new Set(data.hits.map((hit) => hit.hit_id));
  for (const hit of data.hits) {
    out.push(app.renderCard(hit));
    out.push(app.renderReader(hit, { fullText: false }));
    out.push(app.renderReader(hit, { fullText: true, storedLoading: true }));
    out.push(app.renderReader(hit, { fullText: true, storedError: failure.error, versions: failure, trails: failure }));
    if (others) out.push(app.renderReader(hit, { fullText: false, versions: history, trails, hitIds, copyNote: "Citation copied.", copyFallback: app.citationText(hit, NOW) }));
  }
  for (const groupBy of ["label", "voice"]) {
    out.push(app.renderResults(data.hits, { groupBy }));
    out.push(app.renderResults(data.hits, { groupBy, datelineOnly: true }));
    for (const v of data.voices) out.push(app.renderResults(data.hits, { groupBy, voice: v.voice }));
  }
  out.push(app.renderSummary(data));
  out.push(app.renderCoverage(env.coverage));
  out.push(app.renderTimeline(data.timeline, {}));
  if (data.timeline.length) out.push(app.renderTimeline(data.timeline, { selected: data.timeline[0].start, narrowed: true }));
  out.push(app.renderVoices(data.voices, {}));
  if (data.voices.length) out.push(app.renderVoices(data.voices, { selected: data.voices[0].voice }));
  out.push(app.renderDeadPages(data));
  return out;
}

check("every renderer runs on every fixture and returns an element", () => {
  const all = [
    ...renderAnswer(shared, true),
    ...renderAnswer(local, true),
    app.renderInstall(coverage.data),
    app.renderCoverage(coverage.coverage),
    app.renderCoverage(null),
    app.renderReader(firstHit, { fullText: true, stored: fetched.data }),
    app.renderVersions(history.data, history.coverage),
    app.renderTrails(trails.data, { hitIds: shared.data.hits.map((hit) => hit.hit_id) }),
    app.renderTrails({ trails: [] }, {}),
    app.renderError(failure.error),
    app.renderResults([], {}),
    app.renderTimeline([], {}),
    app.renderVoices([], {}),
  ];
  for (const el of all) assert.ok(isElement(el), "a renderer returned something that is not an element");
});

check("every hit title and snippet is text, in no attribute but aria-label and title", () => {
  for (const env of [shared, local]) {
    for (const groupBy of ["label", "voice"]) {
      const root = app.renderResults(env.data.hits, { groupBy });
      for (const hit of env.data.hits) {
        assertOnlyText(root, hit.title, "a title");
        if (hit.snippet) assertOnlyText(root, hit.snippet, "a snippet");
      }
    }
    for (const hit of env.data.hits) {
      const pane = app.renderReader(hit, { fullText: false });
      assertOnlyText(pane, hit.title, "a title in the reading pane");
    }
  }
});

check("the stored text is shown in local mode only, with its notes", () => {
  const withText = app.renderReader(firstHit, { fullText: true, stored: fetched.data });
  assertOnlyText(withText, fetched.data.text, "the stored text");
  assert.ok(textIn(withText).includes("Stored copy held on this machine"));
  const part = app.renderReader(firstHit, { fullText: true, stored: { ...fetched.data, truncated: true } });
  assert.ok(textIn(part).includes("Shown in part."));
  const sharedPane = app.renderReader(firstHit, { fullText: false, stored: fetched.data });
  assert.ok(!textIn(sharedPane).some((t) => t.includes("Stored copy held on this machine")));
});

// ------------------------------------------------------------------ links

check("waybackHref: the four cases", () => {
  assert.strictEqual(app.waybackHref(firstHit), firstHit.replay_url);
  assert.strictEqual(
    app.waybackHref({ url: "https://www.example.com/a.html", replay_url: null, capture_ts: "2005-06-01T12:34:56Z" }),
    "https://web.archive.org/web/20050601123456/https://www.example.com/a.html",
  );
  assert.strictEqual(
    app.waybackHref({ url: "https://www.example.com/a.html", replay_url: null, capture_ts: null, evidence_date: "2004-05-17" }),
    "https://web.archive.org/web/20040517/https://www.example.com/a.html",
  );
  assert.strictEqual(app.waybackHref({ url: "https://www.example.com/a.html", replay_url: null, capture_ts: null, evidence_date: null }), null);
  // A replay link that is not on the Wayback Machine is not used; the capture time is.
  assert.strictEqual(
    app.waybackHref({ url: "https://www.example.com/a.html", replay_url: "https://www.example.net/web/x", capture_ts: "2005-06-01T12:34:56Z" }),
    "https://web.archive.org/web/20050601123456/https://www.example.com/a.html",
  );
});

check("waybackHref: unsafe candidates give null", () => {
  assert.strictEqual(app.waybackHref({ url: "https://www.example.com/", replay_url: "https://web.archive.org/web/../save/http://www.example.com/" }), null);
  assert.strictEqual(app.waybackHref({ url: "https://www.example.com/", replay_url: "https://web.archive.org/web/2005/http://www.example.com/%2e%2e/%2E%2E/save/x" }), null);
  assert.strictEqual(app.waybackHref({ url: "https://www.example.com/", replay_url: "https://web.archive.org/web/2005/http://www.example.com/a b" }), null);
  assert.strictEqual(app.waybackHref({ url: "https://www.example.com/", replay_url: "https://web.archive.org/web/2005/http://www.example.com/a\\b" }), null);
  assert.strictEqual(app.waybackHref({ url: "https://www.example.com/", replay_url: "https://web.archive.org/web/2005/http://www.example.com/%zz" }), null);
  assert.strictEqual(app.waybackHref({ url: "https://www.example.com/a/../../save/x", replay_url: null, capture_ts: "2005-06-01T00:00:00Z" }), null);
  assert.strictEqual(app.waybackHref({ url: "https://www.example.com/a\u0007b", replay_url: null, capture_ts: "2005-06-01T00:00:00Z" }), null);
  assert.strictEqual(app.waybackHref({ url: "javascript:alert(1)", replay_url: "javascript:alert(1)", capture_ts: "2005-06-01T00:00:00Z" }), null);
  // Dots after the first ? or # are not path pieces and do not make a link unsafe.
  assert.strictEqual(
    app.waybackHref({ url: "https://www.example.com/a?x=../y", replay_url: null, capture_ts: "2005-06-01T00:00:00Z" }),
    "https://web.archive.org/web/20050601000000/https://www.example.com/a?x=../y",
  );
});

check("the Wayback anchor opens a new tab with no referrer, and nothing else is a link", () => {
  const pane = app.renderReader(firstHit, { fullText: false });
  const anchors = findAll(pane, (el) => el.tagName === "A");
  assert.strictEqual(anchors.length, 1);
  assert.strictEqual(anchors[0].attributes.href, firstHit.replay_url);
  assert.strictEqual(anchors[0].attributes.target, "_blank");
  assert.strictEqual(anchors[0].attributes.rel, "noopener noreferrer");
  assert.ok(anchors[0].textContent.startsWith("Open on the Wayback Machine"));
  const approx = app.renderReader({ ...firstHit, replay_url: null, capture_ts: null, evidence_date: "2004-05-17" }, {});
  assert.ok(textIn(approx).includes("nearest capture to that date (link form not checked)"));
  // A stored copy of another capture: the hit's link stays first (it is what the citation cites),
  // and the stored copy's own link is offered after it, labelled.
  const otherPage = { ...fetched.data.page, capture_ts: "2004-01-02T03:04:05Z", replay_url: "https://web.archive.org/web/20040102030405/https://www.example.com/garden/rain-barrel.html" };
  const both = app.renderReader(firstHit, { fullText: true, stored: { ...fetched.data, page: otherPage } });
  const bothLinks = findAll(both, (el) => el.tagName === "A");
  assert.deepStrictEqual(bothLinks.map((a) => a.attributes.href), [firstHit.replay_url, otherPage.replay_url]);
  assert.ok(bothLinks[1].textContent.startsWith("Open the capture of the stored copy"));
  assert.ok(app.citationText(firstHit, NOW).includes(firstHit.replay_url));
  const none = app.renderReader({ ...firstHit, replay_url: null, capture_ts: null }, {});
  assert.strictEqual(findAll(none, (el) => el.tagName === "A").length, 0);
  assert.ok(textIn(none).includes("No Wayback Machine link is known for this page."));
  for (const el of created) {
    if (el.attributes.href !== undefined) assert.ok(el.attributes.href.startsWith("https://web.archive.org/web/"), "an href off the Wayback Machine");
  }
});

// ------------------------------------------------------------------ words

check("citationText, exactly", () => {
  assert.strictEqual(
    app.citationText(firstHit, NOW),
    "My Rain Barrel Page. https://www.example.com/garden/rain-barrel.html. Archived copy captured 1999-05-02 10:20 UTC by the Internet Archive's Wayback Machine (period label E: written before the period, captured in it). https://web.archive.org/web/19990502102000/https://www.example.com/garden/rain-barrel.html. Accessed 2026-12-17.",
  );
  const bookmark = local.data.hits.find((hit) => hit.lane === "delicious");
  assert.strictEqual(
    app.citationText(bookmark, NOW),
    "Barrel kits compared. https://bookmarks.example.net/garden/barrel-kits. No archived capture time is known (period label U: dates conflict or cannot be read). https://web.archive.org/web/20040517/https://bookmarks.example.net/garden/barrel-kits. Accessed 2026-12-17.",
  );
  assert.strictEqual(
    app.citationText({ url: "https://www.example.org/x", title: null, label: "B", capture_ts: null, replay_url: null }, NOW),
    "https://www.example.org/x. https://www.example.org/x. No archived capture time is known (period label B: captured before the period). No Wayback Machine link is known. Accessed 2026-12-17.",
  );
});

check("labels in words", () => {
  assert.strictEqual(app.labelWords("P1"), "dated and captured in the period");
  assert.strictEqual(app.labelWords("P2"), "captured in the period, no date on the page");
  assert.strictEqual(app.labelWords("E"), "written before the period, captured in it");
  assert.strictEqual(app.labelWords("P3"), "dated in the period, later capture: text may have changed");
  assert.strictEqual(app.labelWords("B"), "captured before the period");
  assert.strictEqual(app.labelWords("L"), "captured after the period");
  assert.strictEqual(app.labelWords("U"), "dates conflict or cannot be read");
});

check("kept questions in words", () => {
  assert.strictEqual(app.keptQuestionsText(0), "This server does not store the questions it is asked.");
  assert.strictEqual(app.keptQuestionsText(30), "This server keeps the questions it is asked for 30 days, for the operator's review.");
  assert.strictEqual(app.keptQuestionsText(undefined), "This server may keep the questions it is asked.");
  assert.strictEqual(app.keptQuestionsText("0"), "This server may keep the questions it is asked.");
});

check("summary line and coverage", () => {
  assert.strictEqual(app.renderSummary(shared.data).textContent, "4 pages from 3 voices; 3 are evidence from the period (P1, P2, E).");
  const cov = textIn(app.renderCoverage(shared.coverage));
  assert.ok(cov.includes("Requests to the Internet Archive for this answer: 0."));
  assert.ok(cov.includes("Exclusion ledger version 2026-12-01.3."));
  assert.ok(cov.includes("Period covered: 1999 to 2005."));
  assert.ok(cov.some((t) => t.startsWith("not enabled; not served in shared mode (licence)")));
  assert.ok(!cov.includes("No evidence was found in the sources searched. That is not evidence that none existed."));
  const empty = textIn(app.renderCoverage({ ...shared.coverage, hits: 0 }));
  assert.ok(empty.includes("No evidence was found in the sources searched. That is not evidence that none existed."));
});

check("timeline buttons, their labels and the arrow keys", () => {
  const picked = [];
  const root = app.renderTimeline(shared.data.timeline, { actions: { pick: (start) => picked.push(start) } });
  const buttons = findAll(root, (el) => el.tagName === "BUTTON");
  assert.strictEqual(buttons.length, shared.data.timeline.length);
  const y2003 = buttons[shared.data.timeline.findIndex((b) => b.start === "2003")];
  assert.strictEqual(y2003.attributes["aria-label"], "2003: 1 page, 1 evidence from the period");
  assert.strictEqual(buttons.filter((b) => b.attributes.tabindex === "0").length, 1);
  buttons[0].dispatch("keydown", { key: "ArrowRight", preventDefault() {} });
  assert.strictEqual(buttons[1].attributes.tabindex, "0");
  assert.strictEqual(buttons[0].attributes.tabindex, "-1");
  assert.ok(buttons[1].focused);
  buttons[1].dispatch("click");
  assert.deepStrictEqual(picked, [shared.data.timeline[1].start]);
  // Narrowed to a period that is not one of the buckets: one bucket stays reachable by Tab.
  const narrowed = findAll(app.renderTimeline(shared.data.timeline, { selected: "1990", narrowed: true }), (el) => el.tagName === "BUTTON");
  assert.strictEqual(narrowed.filter((b) => b.attributes.tabindex === "0").length, 1);
  assert.ok(narrowed.some((b) => b.textContent === "Show the whole period"));
});

check("voices filter the cards, with no call", () => {
  const picks = [];
  const root = app.renderVoices(shared.data.voices, { actions: { pick: (v) => picks.push(v) } });
  const buttons = findAll(root, (el) => el.tagName === "BUTTON" && el.attributes.class === "voice-pick");
  buttons[0].dispatch("click");
  assert.deepStrictEqual(picks, [shared.data.voices[0].voice]);
  const only = app.renderResults(shared.data.hits, { voice: shared.data.voices[0].voice });
  assert.strictEqual(findAll(only, (el) => el.tagName === "ARTICLE").length, shared.data.voices[0].hits);
  const datelines = app.renderResults(shared.data.hits, { datelineOnly: true });
  assert.strictEqual(findAll(datelines, (el) => el.tagName === "ARTICLE").length, shared.data.hits.filter((hit) => hit.date_basis === "dateline").length);
});

check("a trail to a result of the answer opens that card", () => {
  const opened = [];
  const ids = shared.data.hits.map((hit) => hit.hit_id);
  const root = app.renderTrails(trails.data, { hitIds: ids, actions: { open: (id) => opened.push(id) } });
  const opens = findAll(root, (el) => el.tagName === "BUTTON");
  assert.strictEqual(opens.length, 2);
  opens[0].dispatch("click");
  assert.deepStrictEqual(opened, [trails.data.trails[0].hit_id]);
  for (const t of trails.data.trails) assertOnlyText(root, t.url, "a trail address");
});

check("versions list their links and the Wayback lane", () => {
  const root = app.renderVersions(history.data, history.coverage);
  const anchors = findAll(root, (el) => el.tagName === "A");
  assert.deepStrictEqual(anchors.map((a) => a.attributes.href), history.data.versions.map((v) => v.replay_url));
  assert.ok(textIn(root).includes("Wayback Machine: searched."));
});

check("errors in words, with the wait", () => {
  assert.strictEqual(
    app.renderError(failure.error).textContent,
    "That did not work: too many requests from this caller; wait and try again (rate_limited). Try again in 30 s.",
  );
});

check("the short quote is cut at a word boundary", () => {
  const long = `${"word ".repeat(100)}end`;
  const cut = app.clampChars(long, 300);
  assert.ok(cut.length <= 303 && cut.endsWith("...") && !cut.includes("wor..."));
  assert.strictEqual(app.clampChars("short", 300), "short");
});

check("h refuses unsafe tags and attributes", () => {
  assert.throws(() => app.h("script", {}, []));
  assert.throws(() => app.h("iframe", {}, []));
  assert.throws(() => app.h("img", {}, []));
  assert.throws(() => app.h("a", { onclick: "x" }, []));
  assert.throws(() => app.h("a", { ONCLICK: "x" }, []));
  assert.throws(() => app.h("div", { style: "x" }, []));
  assert.throws(() => app.h("div", { src: "x" }, []));
  assert.throws(() => app.h("div", { ["src" + "doc"]: "x" }, []));
  assert.throws(() => app.h("a", { href: "https://www.example.com/" }, []));
  assert.throws(() => app.h("div", { href: "https://web.archive.org/web/2005/https://www.example.com/" }, []));
  assert.throws(() => app.h("button", { formaction: "x" }, []));
  const ok = app.h("a", { href: "https://web.archive.org/web/2005/https://www.example.com/", rel: "noopener noreferrer" }, ["x"]);
  assert.strictEqual(ok.attributes.href, "https://web.archive.org/web/2005/https://www.example.com/");
});

check("dates the API would refuse are caught before any call", () => {
  // The same lists tests/test_companion.py checks against the server's own validation.
  const dates = fixture("dates");
  for (const good of dates.accepted) assert.ok(app.isDateForm(good), good);
  for (const bad of dates.refused) assert.ok(!app.isDateForm(bad), bad);
  assert.ok(!app.isDateForm(null) && !app.isDateForm(2004));
});

check("a handler's fault is reported, never thrown out of the handler", () => {
  const warned = [];
  const warn = console.warn;
  console.warn = (...args) => warned.push(args.join(" "));
  try {
    app.guarded(() => { throw new TypeError("boom"); })({});
    assert.deepStrictEqual(warned, ["pastsearch companion: TypeError"]);
  } finally {
    console.warn = warn;
  }
  let ran = false;
  app.guarded(() => { ran = true; })({});
  assert.ok(ran);
});

check("API_CALLS: five GET calls under /v1/", () => {
  assert.deepStrictEqual(Object.keys(app.API_CALLS), ["coverage", "search_past", "fetch", "history", "trails"]);
  for (const call of Object.values(app.API_CALLS)) {
    assert.strictEqual(call.method, "GET");
    assert.ok(call.path.startsWith("/v1/"));
  }
});

// ------------------------------------------------------------------ hostile content stays text

check("hostile content stays text", () => {
  const before = created.length;
  const data = hostile.search_past.data;
  const out = [...renderAnswer(hostile.search_past, false)];
  for (const hit of data.hits) {
    out.push(app.renderReader(hit, { fullText: true, stored: hostile.fetch.data }));
  }
  out.push(app.renderCoverage(hostile.search_past.coverage));
  const made = created.slice(before);
  assert.ok(made.length > 0);
  for (const el of made) {
    assert.ok(!["SCRIPT", "IMG", "SVG", "IFRAME"].includes(el.tagName), `created a <${el.tagName}>`);
    for (const name of Object.keys(el.attributes)) {
      assert.ok(!name.toLowerCase().startsWith("on"), `an attribute ${name}`);
      assert.notStrictEqual(name, "href", "an href was set from hostile data");
    }
  }
  const needles = [
    "<script>window.__ran = 1</script>",
    "<img src=x onerror=\"window.__ran = 1\">",
    "\"><svg onload=alert(1)>",
    "javascript:alert(1)",
  ];
  for (const root of out) {
    const seen = walk(root);
    for (const el of seen.elements) {
      for (const [name, value] of Object.entries(el.attributes)) {
        if (name === "aria-label" || name === "title") continue;
        for (const needle of needles) assert.ok(!value.includes(needle), `hostile text in the attribute ${name}`);
      }
    }
  }
  const allText = out.map((root) => textIn(root).join("\n")).join("\n");
  for (const needle of needles) assert.ok(allText.includes(needle), `hostile text was dropped instead of shown as text: ${needle}`);
});

check("no element anywhere has an event attribute", () => {
  for (const el of created) {
    for (const name of Object.keys(el.attributes)) assert.ok(!name.toLowerCase().startsWith("on"));
  }
});

console.log(`companion node check: ${checks} checks passed`);
