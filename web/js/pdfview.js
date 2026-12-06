// PDF reader: pages shown as printed (PDF.js, bundled in web/vendor/pdfjs), with selectable text, links,
// contents, search and zoom.
//
// Safety (the PDF is untrusted):
//  - PDF.js runs in a sandboxed iframe (allow-scripts only: no same-origin, no forms, no pop-ups, no
//    navigation, no downloads) under a CSP with no network at all (connect-src/img-src only blob:/data:).
//    It can't reach AIRAG's API, storage or cookies; it only talks to this page through postMessage.
//  - Interactive PDF features are off: no form fields (inputs, check boxes, buttons are only drawn as printed),
//    no PDF JavaScript (the scripting sandbox isn't even bundled), no XFA forms, no actions. Only the drawing
//    (canvas) and text layers are used, never PDF.js's annotation/form layer.
//  - Links never open by themselves: a web link asks first; links to files, programs or other schemes are
//    ignored; links inside the document only move to the page.
//  - Every message from the frame is checked here (type, sizes, URL scheme) before anything happens.
import { $, h, icon, api, toast } from "./util.js";
import { t } from "./i18n.js";

const BASE = "/static/vendor/pdfjs/";
let code = null;                    // the PDF.js library and worker as text (fetched once)
const DATA_DIRS = { cMapUrl: "cmaps/", standardFontDataUrl: "standard_fonts/", wasmUrl: "wasm/" };

async function libs() {
  if (!code) {
    code = Promise.all(["pdf.min.mjs", "pdf.worker.min.mjs"].map(f => fetch(BASE + f).then(r => {
      if (!r.ok) throw new Error("PDF reader missing");
      return r.text();
    }))).then(([lib, worker]) => [lib,
      // a sandboxed frame can't start a module worker from a blob, but it can start a classic one: the worker
      // build only differs by its export line and import.meta.url (used to find its decoders, which we hand over)
      worker.replace(/export\s*\{\s*WorkerMessageHandler\s*\}\s*;?\s*$/, "").replace(/import\.meta\.url/g, "self.location.href")]);
  }
  return code;
}

const safeWebUrl = u => {
  try {
    const x = new URL(u);
    return ["http:", "https:", "mailto:"].includes(x.protocol) ? x.href : "";
  } catch { return ""; }
};

// ---------------------------------------------------------------- the frame's own page
// Everything below FRAME runs inside the sandbox. It's a plain string so the CSP meta comes first.
const FRAME = `<!doctype html><html><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline' blob: 'wasm-unsafe-eval'; worker-src blob:; style-src 'unsafe-inline'; img-src blob: data:; font-src blob: data:; connect-src blob: data:; form-action 'none'; base-uri 'none'">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
html,body{margin:0;height:100%;background:var(--bg,#e9e9ec);font:14px system-ui,sans-serif;color:#222}
body.dark{--bg:#2a2a2e;color:#ddd}
#pages{display:flex;flex-direction:column;align-items:center;gap:12px;padding:14px 8px 40vh;min-height:100%;box-sizing:border-box}
.pg{position:relative;background:#fff;box-shadow:0 1px 3px rgba(0,0,0,.25);flex:none}
.pg canvas{position:absolute;inset:0;width:100%;height:100%;display:block}
.pg .num{position:absolute;left:0;right:0;bottom:-18px;text-align:center;font-size:11px;color:#888}
.lnk{position:absolute;pointer-events:none;border-bottom:1.5px solid #1a5fd0;background:rgba(26,95,208,.08);border-radius:2px;z-index:2}
.textLayer{position:absolute;text-align:initial;inset:0;overflow:clip;opacity:1;line-height:1;letter-spacing:normal;word-spacing:normal;-webkit-text-size-adjust:none;text-size-adjust:none;forced-color-adjust:none;transform-origin:0 0;caret-color:CanvasText;z-index:1;--min-font-size:1;--text-scale-factor:calc(var(--total-scale-factor) * var(--min-font-size));--min-font-size-inv:calc(1 / var(--min-font-size))}
.textLayer :is(span,br){color:transparent;position:absolute;white-space:pre;cursor:text;transform-origin:0% 0%;user-select:text;-webkit-user-select:text}
.textLayer > :not(.markedContent),.textLayer .markedContent span:not(.markedContent){z-index:1;--font-height:0;font-size:calc(var(--text-scale-factor) * var(--font-height));--scale-x:1;--rotate:0deg;transform:rotate(var(--rotate)) scaleX(var(--scale-x)) scale(var(--min-font-size-inv))}
.textLayer .markedContent{display:contents}
.textLayer span[role=img]{user-select:none;cursor:default}
.textLayer ::selection{background:rgba(0,90,255,.3);color:transparent}
.textLayer br::selection{background:transparent}
.textLayer .endOfContent{display:block;position:absolute;inset:100% 0 0;z-index:0;cursor:default;user-select:none}
.textLayer.selecting .endOfContent{top:0}
.textLayer span.ocrw{position:absolute;transform-origin:0 0;line-height:1;white-space:pre;color:transparent;font-family:sans-serif}
.textLayer span.autolink{position:static;transform:none;font-size:inherit;color:transparent;border-bottom:1.5px solid #1a5fd0;background:rgba(26,95,208,.08);cursor:pointer}
body.invert .pg{background:#111}
body.invert .pg canvas{filter:invert(1) hue-rotate(180deg)}
::highlight(find){background:rgba(255,200,0,.55)}
::highlight(findcur){background:rgba(255,120,0,.75)}
.msg{padding:40px 20px;text-align:center;color:#888}
</style></head><body><div id="pages"></div><script type="module">
const $p = document.getElementById("pages");
const post = (m, tr) => parent.postMessage(m, "*", tr || []);
let lib, doc, scale = 1, fitMode = "width", pages = [], io, texts = {}, need = {}, nid = 0, find = null, lastSel = "";
const URL_RE = /\\b(?:https?:\\/\\/|www\\.)[^\\s<>"'()\\[\\]{}]+[^\\s<>"'()\\[\\]{}.,;:!?]/gi;

class Factory {
  constructor() {}
  fetch({ kind, filename }) {
    return new Promise((ok, fail) => { const id = ++nid; need[id] = { ok, fail }; post({ type: "need", id, kind, filename }); });
  }
}

addEventListener("message", async e => {
  if (e.source !== parent) return;
  const m = e.data || {};
  try {
    if (m.type === "init") await init(m);
    else if (m.type === "data") { const n = need[m.id]; delete need[m.id]; m.bytes ? n?.ok(new Uint8Array(m.bytes)) : n?.fail(new Error("missing")); }
    else if (m.type === "zoom") zoom(m.mode);
    else if (m.type === "goto") goto(m.page, m.top);
    else if (m.type === "find") doFind(m.q, m.dir);
    else if (m.type === "theme") document.body.classList.toggle("dark", !!m.dark);
    else if (m.type === "invert") document.body.classList.toggle("invert", !!m.on);
    else if (m.type === "ocrStart") ocrRun(m);
    else if (m.type === "ocrStop") { if (ocrJob) ocrJob.stop = true; }
    else if (m.type === "ocrSaved") { for (const [n, w] of Object.entries(m.pages || {})) ocrWords[n] = w; pages.forEach(p => { if (ocrWords[p.n] && p.rendered) addOcrLayer(p); }); }
    else if (m.type === "clearSel") getSelection()?.removeAllRanges();
    else if (m.type === "selectAll") selectAll();
  } catch (err) { post({ type: "error", message: String(err && err.message || err).slice(0, 300) }); }
});

async function init(m) {
  document.body.classList.toggle("dark", !!m.dark);
  document.body.classList.toggle("invert", !!m.invert);
  lib = await import(URL.createObjectURL(new Blob([m.lib], { type: "text/javascript" })));
  lib.GlobalWorkerOptions.workerPort = new Worker(URL.createObjectURL(new Blob([m.worker], { type: "text/javascript" })));
  const task = lib.getDocument({
    data: new Uint8Array(m.data), BinaryDataFactory: Factory, useWorkerFetch: false,
    cMapUrl: "cmaps/", cMapPacked: true, standardFontDataUrl: "standard_fonts/", wasmUrl: "wasm/",
    isEvalSupported: false, enableXfa: false, useSystemFonts: false, isOffscreenCanvasSupported: true, stopAtErrors: false,
    disableAutoFetch: true, disableStream: true, maxImageSize: 64 * 1024 * 1024, canvasMaxAreaInBytes: 64 * 1024 * 1024,
  });
  task.onPassword = (cb, reason) => post({ type: "password", retry: reason === 2 }) || (window.__pw = cb);
  doc = await task.promise;
  const first = await doc.getPage(1);
  const v1 = first.getViewport({ scale: 1 });
  scale = fitScale(v1);
  for (let i = 1; i <= doc.numPages; i++) {
    const d = document.createElement("div");
    d.className = "pg";
    d.dataset.n = i;
    pages.push({ n: i, div: d, w: v1.width, h: v1.height, page: i === 1 ? first : null, rendered: 0, task: null });
    $p.appendChild(d);
  }
  layout();
  io = new IntersectionObserver(onSee, { root: null, rootMargin: "150% 0px" });
  pages.forEach(p => io.observe(p.div));
  addEventListener("scroll", onScroll, { passive: true });
  addEventListener("resize", () => { if (fitMode) { scale = fitScale({ width: pages[0].w, height: pages[0].h }); relayout(); } });
  wireInput();
  post({ type: "ready", pages: doc.numPages, scale });
  scannedCheck();
  outline();
  if (m.page > 1) goto(m.page);
}
addEventListener("message", e => { if (e.source === parent && e.data?.type === "password" && window.__pw) window.__pw(String(e.data.value || "")); });

const fitScale = v => fitMode === "page"
  ? Math.min((innerWidth - 24) / v.width, (innerHeight - 28) / v.height)
  : Math.min(4, (Math.min(innerWidth, 1400) - 24) / v.width);

function layout() {
  for (const p of pages) {
    p.div.style.width = Math.floor(p.w * scale) + "px";
    p.div.style.height = Math.floor(p.h * scale) + "px";
  }
}

function relayout() {
  const keep = current();
  layout();
  for (const p of pages) if (p.rendered) { p.rendered = 0; p.div.replaceChildren(); }
  goto(keep.n, keep.frac, true);
  pages.forEach(p => { io.unobserve(p.div); io.observe(p.div); });
  post({ type: "scale", scale, fit: fitMode });
}

function zoom(mode) {
  if (!doc) return;
  if (mode === "width" || mode === "page") { fitMode = mode; scale = fitScale({ width: pages[0].w, height: pages[0].h }); }
  else { fitMode = ""; scale = Math.max(0.25, Math.min(5, mode === "in" ? scale * 1.2 : mode === "out" ? scale / 1.2 : Number(mode) || scale)); }
  relayout();
}

function current() {
  const mid = scrollY + 40;
  for (const p of pages) {
    const top = p.div.offsetTop, hgt = p.div.offsetHeight;
    if (top + hgt + 12 > mid) return { n: p.n, frac: Math.max(0, (mid - top) / hgt) };
  }
  return { n: pages.length, frac: 0 };
}

function goto(n, frac = 0, instant = true) {
  const p = pages[Math.max(1, Math.min(pages.length, Number(n) || 1)) - 1];
  if (!p) return;
  scrollTo({ top: p.div.offsetTop + (frac || 0) * p.div.offsetHeight - 40 + (frac ? 0 : 30), behavior: instant ? "instant" : "smooth" });
}

let lastPage = 0;
function onScroll() {
  const c = current().n;
  if (c !== lastPage) { lastPage = c; post({ type: "page", page: c }); }
}

function onSee(entries) {
  for (const e of entries) {
    const p = pages[+e.target.dataset.n - 1];
    if (e.isIntersecting) render(p);
  }
  // keep memory in check on long documents: drop pages far from view
  const c = current().n;
  for (const p of pages) if (p.rendered && Math.abs(p.n - c) > 8) { p.rendered = 0; p.div.replaceChildren(); }
}

async function render(p) {
  if (p.rendered === scale || p.busy) return;
  p.busy = true;
  try {
    if (!p.page) p.page = await doc.getPage(p.n);
    const v = p.page.getViewport({ scale });
    if (Math.abs(v.width / scale - p.w) > 0.5 || Math.abs(v.height / scale - p.h) > 0.5) {
      p.w = v.width / scale; p.h = v.height / scale;
      p.div.style.width = Math.floor(v.width) + "px"; p.div.style.height = Math.floor(v.height) + "px";
    }
    const ratio = Math.min(window.devicePixelRatio || 1, 2.5);
    let px = ratio;
    const maxArea = 16e6;                                  // phones run out of canvas memory on huge pages
    if (v.width * v.height * px * px > maxArea) px = Math.sqrt(maxArea / (v.width * v.height));
    const canvas = document.createElement("canvas");
    canvas.width = Math.floor(v.width * px); canvas.height = Math.floor(v.height * px);
    const tl = document.createElement("div");
    tl.className = "textLayer";
    const num = document.createElement("div");
    num.className = "num"; num.textContent = p.n;
    p.div.replaceChildren(canvas, tl, num);
    p.div.style.setProperty("--total-scale-factor", String(scale));
    p.div.style.setProperty("--scale-round-x", "1px"); p.div.style.setProperty("--scale-round-y", "1px");
    // drawing only: annotations are drawn as printed, forms and widgets are never interactive
    p.task = p.page.render({ canvasContext: canvas.getContext("2d"), canvas, viewport: v,
      transform: px !== 1 ? [px, 0, 0, px, 0, 0] : null, annotationMode: lib.AnnotationMode.ENABLE });
    await p.task.promise;
    const tc = await p.page.getTextContent();
    texts[p.n] = tc.items.map(i => i.str).join(" ");
    const layer = new lib.TextLayer({ textContentSource: tc, container: tl, viewport: v });
    await layer.render();
    tl.style.width = Math.floor(v.width) + "px"; tl.style.height = Math.floor(v.height) + "px";
    if (!tc.items.some(i => i.str.trim()) && ocrWords[p.n]) addOcrLayer(p, v, tl);
    await links(p, v, tl);
    p.rendered = scale;
    if (find && find.q) markFind(p);
  } catch (err) {
    if (!/cancel/i.test(String(err && err.name))) post({ type: "error", message: "Page " + p.n + ": " + String(err && err.message || err).slice(0, 200) });
  } finally { p.busy = false; }
}

// Links: from the PDF's link annotations (web links and jumps inside the document), plus web addresses written
// in the text. Drawn as a blue underline; handled on tap/click/long-press below (the boxes don't catch the
// pointer, so text can still be selected across them).
async function links(p, v, tl) {
  p.links = [];
  const anns = await p.page.getAnnotations({ intent: "display" });
  for (const a of anns) {
    if (a.subtype !== "Link") continue;
    let target = null;
    if (a.url && /^(https?:|mailto:)/i.test(a.url)) target = { url: a.url };
    else if (a.dest) {
      try {
        const dest = typeof a.dest === "string" ? await doc.getDestination(a.dest) : a.dest;
        if (dest && dest[0]) target = { page: (await doc.getPageIndex(dest[0])) + 1 };
      } catch { /* broken destination */ }
    }
    if (!target) continue;                                   // files, programs, actions: never followed
    const [x1, y1] = v.convertToViewportPoint(a.rect[0], a.rect[1]), [x2, y2] = v.convertToViewportPoint(a.rect[2], a.rect[3]);
    const r = { x: Math.min(x1, x2), y: Math.min(y1, y2), w: Math.abs(x2 - x1), h: Math.abs(y2 - y1), ...target };
    const box = document.createElement("div");
    box.className = "lnk";
    Object.assign(box.style, { left: r.x + "px", top: r.y + "px", width: r.w + "px", height: r.h + "px" });
    p.div.appendChild(box);
    p.links.push(r);
  }
  // addresses in the text (www.example.org, https://...) that aren't already links
  for (const span of tl.querySelectorAll("span")) {
    const s = span.textContent;
    if (!s || s.length < 6 || !/(https?:\\/\\/|www\\.)/i.test(s)) continue;
    URL_RE.lastIndex = 0;
    const m = URL_RE.exec(s);
    if (!m) continue;
    const url = m[0].startsWith("http") ? m[0] : "https://" + m[0];
    // underline just the address: wrap it in its own inline span inside the text layer's span
    const node = span.firstChild;
    if (!node || node.nodeType !== 3) continue;
    const range = document.createRange();
    range.setStart(node, m.index); range.setEnd(node, m.index + m[0].length);
    const rc = range.getBoundingClientRect(), pr = p.div.getBoundingClientRect();
    if (p.links.some(l => l.url && Math.abs(l.y - (rc.top - pr.top)) < 6 && l.x <= rc.left - pr.left + 4 && l.x + l.w >= rc.right - pr.left - 4)) continue;
    const a = document.createElement("span");
    a.className = "autolink";
    a.dataset.url = url;
    range.surroundContents(a);
  }
}

// ---------------------------------------------------------------- tap, click, long-press and selection
function linkAt(x, y) {
  const el = document.elementFromPoint(x, y);
  const auto = el && el.closest && el.closest(".autolink");
  if (auto) return { url: auto.dataset.url, el: auto };
  const div = el && el.closest && el.closest(".pg");
  if (!div) return null;
  const p = pages[+div.dataset.n - 1];
  const r = div.getBoundingClientRect();
  const lx = x - r.left, ly = y - r.top;
  const l = (p.links || []).find(l => lx >= l.x - 2 && lx <= l.x + l.w + 2 && ly >= l.y - 2 && ly <= l.y + l.h + 2);
  return l ? { ...l, div } : null;
}

// the exact text under a link box: character by character, so a link inside a longer line selects only itself
function linkRange(div, l) {
  const r = div.getBoundingClientRect();
  const box = { left: r.left + l.x - 2, right: r.left + l.x + l.w + 2, top: r.top + l.y - 2, bottom: r.top + l.y + l.h + 2 };
  let first = null, last = null;
  for (const span of div.querySelectorAll(".textLayer span")) {
    const b = span.getBoundingClientRect();
    if (b.right < box.left || b.left > box.right || b.bottom < box.top || b.top > box.bottom) continue;
    const walker = document.createTreeWalker(span, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      const rg = document.createRange();
      for (let i = 0; i < node.data.length; i++) {
        rg.setStart(node, i); rg.setEnd(node, i + 1);
        const c = rg.getBoundingClientRect();
        const cx = c.left + c.width / 2, cy = c.top + c.height / 2;
        if (cx >= box.left && cx <= box.right && cy >= box.top && cy <= box.bottom && node.data[i].trim()) {
          if (!first) first = [node, i];
          last = [node, i + 1];
        }
      }
    }
  }
  if (!first) return null;
  const range = document.createRange();
  range.setStart(first[0], first[1]); range.setEnd(last[0], last[1]);
  return range;
}

function selectLink(hit) {
  let range;
  if (hit.el) { range = document.createRange(); range.selectNodeContents(hit.el); }
  else range = linkRange(hit.div, hit);
  if (!range) return false;
  const sel = getSelection(); sel.removeAllRanges(); sel.addRange(range);
  sendSel(hit);
  return true;
}

function inSelection(x, y) {
  const sel = getSelection();
  if (!sel || sel.isCollapsed) return false;
  for (let i = 0; i < sel.rangeCount; i++)
    for (const r of sel.getRangeAt(i).getClientRects()) if (x >= r.left - 2 && x <= r.right + 2 && y >= r.top - 2 && y <= r.bottom + 2) return true;
  return false;
}

function sendSel(hit) {
  const sel = getSelection();
  const text = sel ? sel.toString().replace(/\\s+/g, " ").trim().slice(0, 20000) : "";
  if (!text) { if (lastSel) { lastSel = ""; post({ type: "selection", text: "" }); } return; }
  const r = sel.getRangeAt(0).getBoundingClientRect();
  // is the selection just a link's text? then the menu offers "Open link"
  let link = hit && (hit.url || hit.page) ? hit : null;
  if (!link) {
    const a = linkAt(r.left + Math.min(4, r.width / 2), r.top + r.height / 2), b = linkAt(r.right - Math.min(4, r.width / 2), r.top + r.height / 2);
    if (a && b && (a.url ? a.url === b.url : a.page === b.page) && r.height < 60) link = a;
    else { URL_RE.lastIndex = 0; const m = URL_RE.exec(text); if (m && m[0].length >= text.length - 2) link = { url: m[0].startsWith("http") ? m[0] : "https://" + m[0] }; }
  }
  lastSel = text;
  const pgEl = sel.getRangeAt(0).startContainer.parentElement?.closest(".pg");
  post({ type: "selection", page: pgEl ? +pgEl.dataset.n : 0, text, rect: { left: r.left, top: r.top, right: r.right, bottom: r.bottom, width: r.width, height: r.height },
         link: link ? (link.url ? { url: link.url } : { page: link.page }) : null });
}

function wireInput() {
  let down = null, hold = 0, held = false;
  addEventListener("pointerdown", e => {
    if (e.button > 0) return;
    held = false;
    down = { x: e.clientX, y: e.clientY, t: Date.now(), inSel: inSelection(e.clientX, e.clientY) };
    const hit = down.inSel ? null : linkAt(e.clientX, e.clientY);
    clearTimeout(hold);
    if (hit) hold = setTimeout(() => { held = selectLink(hit); }, 480);   // press and hold a link: select all of it
    post({ type: "pointer" });
  });
  // tapping inside the selected text keeps it (and shows its menu) instead of starting a new selection
  addEventListener("mousedown", e => { if (inSelection(e.clientX, e.clientY)) e.preventDefault(); });
  addEventListener("pointermove", e => { if (down && Math.hypot(e.clientX - down.x, e.clientY - down.y) > 8) clearTimeout(hold); });
  addEventListener("pointerup", e => {
    clearTimeout(hold);
    const d = down; down = null;
    if (!d || held) { if (held) e.preventDefault(); return; }
    const moved = Math.hypot(e.clientX - d.x, e.clientY - d.y) > 8, quick = Date.now() - d.t < 450;
    if (moved || !quick) return;
    if (d.inSel) { sendSel(); return; }                           // tapping the selected text: its menu
    const sel = getSelection();
    if (sel && !sel.isCollapsed) return;
    const hit = linkAt(e.clientX, e.clientY);
    if (!hit) return;
    if (hit.page) goto(hit.page, 0, false);                       // inside the document: just go there
    else post({ type: "link", url: hit.url });                    // web link: AIRAG asks first
  });
  addEventListener("contextmenu", e => { if (held || linkAt(e.clientX, e.clientY)) e.preventDefault(); });
  let selT = 0;
  document.addEventListener("selectionchange", () => { clearTimeout(selT); selT = setTimeout(() => { if (!held) sendSel(); }, 200); });
  // pinch to zoom (touch) and Ctrl + wheel
  let pinch = null;
  addEventListener("touchstart", e => { if (e.touches.length === 2) pinch = { d: dist(e), s: scale }; }, { passive: true });
  addEventListener("touchmove", e => {
    if (!pinch || e.touches.length !== 2) return;
    e.preventDefault();
    const f = dist(e) / pinch.d;
    $p.style.transformOrigin = "50% " + (scrollY + innerHeight / 2) + "px";
    $p.style.transform = "scale(" + Math.max(0.3, Math.min(4, f)) + ")";
    pinch.f = f;
  }, { passive: false });
  addEventListener("touchend", () => {
    if (!pinch) return;
    $p.style.transform = ""; const f = pinch.f || 1; pinch = null;
    if (Math.abs(f - 1) > 0.05) zoom(String(scale * f));
  });
  addEventListener("wheel", e => { if (e.ctrlKey) { e.preventDefault(); zoom(e.deltaY < 0 ? "in" : "out"); } }, { passive: false });
  addEventListener("keydown", e => {
    if ((e.ctrlKey || e.metaKey) && e.key === "f") { e.preventDefault(); post({ type: "findKey" }); }
    else if ((e.ctrlKey || e.metaKey) && (e.key === "+" || e.key === "=")) { e.preventDefault(); zoom("in"); }
    else if ((e.ctrlKey || e.metaKey) && e.key === "-") { e.preventDefault(); zoom("out"); }
  });
}
const dist = e => Math.hypot(e.touches[0].clientX - e.touches[1].clientX, e.touches[0].clientY - e.touches[1].clientY);

function selectAll() {
  const c = pages[current().n - 1];
  const tl = c && c.div.querySelector(".textLayer");
  if (!tl) return;
  const r = document.createRange(); r.selectNodeContents(tl);
  const s = getSelection(); s.removeAllRanges(); s.addRange(r);
}

// ---------------------------------------------------------------- contents and search
async function outline() {
  let items = [];
  try {
    const walk = async (list, depth) => {
      for (const o of list || []) {
        if (items.length >= 400) return;
        let page = 0;
        try {
          const dest = typeof o.dest === "string" ? await doc.getDestination(o.dest) : o.dest;
          if (dest && dest[0]) page = (await doc.getPageIndex(dest[0])) + 1;
        } catch { /* no target */ }
        items.push({ title: String(o.title || "").slice(0, 200), page, depth: Math.min(depth, 6) });
        await walk(o.items, depth + 1);
      }
    };
    await walk(await doc.getOutline(), 0);
  } catch { items = []; }
  post({ type: "outline", items });
}

async function textOf(n) {
  if (texts[n] == null) {
    const pg = pages[n - 1].page || (pages[n - 1].page = await doc.getPage(n));
    texts[n] = (await pg.getTextContent()).items.map(i => i.str).join(" ");
  }
  return texts[n];
}

async function doFind(q, dir) {
  q = String(q || "").trim().toLowerCase();
  if (!q) { find = null; CSS.highlights?.clear(); post({ type: "found", count: 0, index: 0 }); return; }
  if (!find || find.q !== q) {
    find = { q, hits: [], i: -1 };
    for (let n = 1; n <= pages.length; n++) {
      const s = (await textOf(n)).toLowerCase();
      let k = s.indexOf(q);
      while (k >= 0 && find.hits.length < 5000) { find.hits.push(n); k = s.indexOf(q, k + q.length); }
      if (find.q !== q) return;                      // a newer search started
    }
  }
  if (!find.hits.length) { post({ type: "found", count: 0, index: 0 }); return; }
  find.i = (find.i + (dir === "prev" ? -1 : 1) + find.hits.length) % find.hits.length;
  const n = find.hits[find.i];
  goto(n, 0, true);
  post({ type: "found", count: find.hits.length, index: find.i + 1 });
  setTimeout(() => pages.forEach(p => p.rendered && markFind(p)), 250);
}

function markFind(p) {
  if (!window.Highlight || !find) return;
  const all = CSS.highlights.get("find") || new Highlight();
  const cur = new Highlight();
  const nth = find.hits.slice(0, find.i).filter(n => n === p.n).length;
  let seen = 0;
  for (const span of p.div.querySelectorAll(".textLayer span")) {
    const node = span.firstChild;
    if (!node || node.nodeType !== 3) continue;
    const s = node.data.toLowerCase();
    let k = s.indexOf(find.q);
    while (k >= 0) {
      const r = document.createRange(); r.setStart(node, k); r.setEnd(node, k + find.q.length);
      (find.hits[find.i] === p.n && seen === nth ? cur : all).add(r);
      seen++;
      k = s.indexOf(find.q, k + find.q.length);
    }
  }
  CSS.highlights.set("find", all);
  if (cur.size) { CSS.highlights.set("findcur", cur); const r = [...cur][0].getBoundingClientRect(); if (r.top < 60 || r.bottom > innerHeight - 40) scrollBy({ top: r.top - innerHeight / 3 }); }
}
// ---------------------------------------------------------------- reading scanned pages (OCR, on this device)
// Tesseract runs in a worker inside this sandbox. Its engine and the language data come from AIRAG (no
// network): the worker gets them through a small prelude that answers its fetches from memory.
const ocrWords = {};          // page -> [[text, x, y, w, h], ...] in PDF units (scale 1)
let ocrJob = null, ocrTess = null;

async function scannedCheck() {
  let empty = 0;
  const look = Math.min(pages.length, 6);
  for (let n = 1; n <= look; n++) if ((await textOf(n)).replace(/\\s+/g, "").length < 20) empty++;
  if (empty) post({ type: "scanned", sample: look, empty });
}

async function ocrEngine(m) {
  if (ocrTess) return ocrTess;
  await new Promise((ok, fail) => {
    const sc = document.createElement("script");
    sc.src = URL.createObjectURL(new Blob([m.main], { type: "text/javascript" }));
    sc.onload = ok; sc.onerror = () => fail(new Error("OCR engine didn't load"));
    document.head.appendChild(sc);
  });
  const prelude = "self.__LANGS={};addEventListener('message',function(e){if(e.data&&e.data.__langs){self.__LANGS=e.data.__langs;e.stopImmediatePropagation();}});" +
    "self.fetch=async function(u){var n=String(u).split('/').pop();if(self.__LANGS[n])return new Response(self.__LANGS[n]);throw new TypeError('no network');};" +
    "var __imp=self.importScripts;self.importScripts=function(){var a=[].slice.call(arguments);if(a.every(function(x){return /tesseract-core/.test(String(x));}))return;return __imp.apply(self,a);};\\n";
  const workerUrl = URL.createObjectURL(new Blob([prelude, m.core, "\\n", m.worker], { type: "text/javascript" }));
  const Real = window.Worker;
  window.Worker = function (url, opts) { const w = new Real(url, opts); w.postMessage({ __langs: m.langs }); return w; };
  try {
    ocrTess = await Tesseract.createWorker(m.codes, 1, { workerPath: workerUrl, workerBlobURL: false, corePath: "https://airag.invalid/core/tesseract-core-simd-lstm.wasm.js",
      langPath: "https://airag.invalid/lang", gzip: true, cacheMethod: "none", logger: () => {} });
  } finally { window.Worker = Real; }
  return ocrTess;
}

async function ocrRun(m) {
  if (ocrJob) return;
  ocrJob = { stop: false };
  try {
    const todo = [];
    for (let n = 1; n <= pages.length; n++) if ((await textOf(n)).replace(/\\s+/g, "").length < 20 && !ocrWords[n]) todo.push(n);
    post({ type: "ocrProgress", done: 0, total: todo.length });
    if (!todo.length) { post({ type: "ocrDone", count: 0 }); return; }
    const eng = await ocrEngine(m);
    let done = 0;
    for (const n of todo) {
      if (ocrJob.stop) break;
      const p = pages[n - 1];
      const pg = p.page || (p.page = await doc.getPage(n));
      const k = 2.2;                                     // about 160 dpi: good for text, light on memory
      const v = pg.getViewport({ scale: k });
      const c = document.createElement("canvas");
      c.width = Math.floor(v.width); c.height = Math.floor(v.height);
      await pg.render({ canvasContext: c.getContext("2d"), canvas: c, viewport: v }).promise;
      const r = await eng.recognize(c, {}, { text: true, blocks: true });
      const words = [];
      for (const b of r.data.blocks || []) for (const para of b.paragraphs || []) for (const line of para.lines || [])
        for (const w of line.words || []) if (w.text && w.text.trim() && (w.confidence ?? 100) > 30)
          words.push([w.text, +(w.bbox.x0 / k).toFixed(1), +(w.bbox.y0 / k).toFixed(1), +((w.bbox.x1 - w.bbox.x0) / k).toFixed(1), +((w.bbox.y1 - w.bbox.y0) / k).toFixed(1)]);
      c.width = c.height = 0;
      ocrWords[n] = words;
      texts[n] = (r.data.text || "").trim();
      if (p.rendered) addOcrLayer(p);
      done++;
      post({ type: "ocrPage", n, text: texts[n].slice(0, 200000), words: words.slice(0, 20000) });
      post({ type: "ocrProgress", done, total: todo.length });
    }
    post({ type: "ocrDone", count: done, stopped: ocrJob.stop });
  } catch (err) {
    post({ type: "ocrError", message: String(err && err.message || err).slice(0, 300) });
  } finally { ocrJob = null; }
}

// recognized words as an invisible, selectable text layer over the page (like the PDF's own text)
function addOcrLayer(p, v, tl) {
  tl = tl || p.div.querySelector(".textLayer");
  if (!tl || tl.dataset.ocr) return;
  tl.dataset.ocr = "1";
  const frag = document.createDocumentFragment();
  for (const [text, x, y, w, h] of ocrWords[p.n] || []) {
    const sp = document.createElement("span");
    sp.className = "ocrw";
    sp.textContent = text + " ";
    sp.style.cssText = "left:" + x * scale + "px;top:" + y * scale + "px;font-size:" + Math.max(4, h * scale * 0.92) + "px;--w:" + w * scale + "px";
    frag.appendChild(sp);
  }
  tl.appendChild(frag);
  for (const sp of tl.querySelectorAll(".ocrw")) {
    const want = parseFloat(sp.style.getPropertyValue("--w")), have = sp.getBoundingClientRect().width || 1;
    sp.style.transform = "scaleX(" + Math.min(4, Math.max(0.2, want / have)) + ")";
  }
}
post({ type: "boot" });
</script></body></html>`;

// ---------------------------------------------------------------- the reader in the article view
const night = () => { try { return localStorage.getItem("airag.pdfNight") === "1"; } catch { return false; } };
const S = { frame: null, page: 1, pages: 0, outline: [], R: null, onSel: null };

// the last page read in each PDF (the 100 most recent; a few bytes each, in this browser only)
const POS = "airag.pdfPos";
const lastPage = id => { try { return +(JSON.parse(localStorage.getItem(POS) || "{}")[id]) || 1; } catch { return 1; } };
let posTimer = 0;
function rememberPage(id, page) {
  clearTimeout(posTimer);
  posTimer = setTimeout(() => {
    try {
      const all = JSON.parse(localStorage.getItem(POS) || "{}");
      delete all[id];
      if (page > 1) all[id] = page;
      const keys = Object.keys(all);
      keys.slice(0, Math.max(0, keys.length - 100)).forEach(k => delete all[k]);
      localStorage.setItem(POS, JSON.stringify(all));
    } catch { /* storage off or full */ }
  }, 800);
}

export function pdfHtml() {
  return `<div class="pdf-reader" id="pdfReader">
    <div class="pdf-bar" role="toolbar" aria-label="${h(t("pdf.toolbar"))}">
      <div class="seg pdf-view"><button type="button" class="on" data-pdf="pages">${h(t("pdf.pages"))}</button><button type="button" data-pdf="text">${h(t("pdf.text"))}</button></div>
      <span class="pdf-pg"><input id="pdfPage" type="number" min="1" value="1" aria-label="${h(t("pdf.page"))}"> <span id="pdfOf">/ …</span></span>
      <span class="grow"></span>
      <button type="button" class="icon-btn sm" data-pdf="contents" title="${h(t("pdf.contents"))}" aria-label="${h(t("pdf.contents"))}" hidden>${icon("list")}</button>
      <button type="button" class="icon-btn sm" data-pdf="find" title="${h(t("pdf.find"))}" aria-label="${h(t("pdf.find"))}">${icon("search")}</button>
      <button type="button" class="icon-btn sm" data-pdf="out" title="${h(t("pdf.zoomOut"))}" aria-label="${h(t("pdf.zoomOut"))}">−</button>
      <button type="button" class="btn sm ghost pdf-zoom" data-pdf="fit" title="${h(t("pdf.fitTip"))}"><span id="pdfZoom">100%</span></button>
      <button type="button" class="icon-btn sm" data-pdf="in" title="${h(t("pdf.zoomIn"))}" aria-label="${h(t("pdf.zoomIn"))}">+</button>
      <button type="button" class="icon-btn sm pdf-night" data-pdf="night" title="${h(t("pdf.night"))}" aria-label="${h(t("pdf.night"))}" aria-pressed="${night()}">${icon("moon")}</button>
      <button type="button" class="icon-btn sm" data-pdf="full" title="${h(t("pdf.full"))}" aria-label="${h(t("pdf.full"))}">${icon("expand")}</button>
    </div>
    <form class="pdf-find" id="pdfFind" hidden><input class="input" id="pdfFindQ" placeholder="${h(t("pdf.findPh"))}" autocomplete="off">
      <span class="muted" id="pdfFindN"></span>
      <button type="button" class="icon-btn sm" data-pdf="prev" aria-label="${h(t("pdf.prev"))}">${icon("chevUp")}</button>
      <button type="submit" class="icon-btn sm" aria-label="${h(t("pdf.next"))}">${icon("chevDown")}</button>
      <button type="button" class="icon-btn sm" data-pdf="findx" aria-label="${h(t("common.close"))}">${icon("x")}</button></form>
    <div class="pdf-stage"><iframe id="pdfFrame" title="${h(t("pdf.frame"))}" sandbox="allow-scripts" referrerpolicy="no-referrer"></iframe>
      <div class="pdf-ocr" id="pdfOcr" hidden><span id="pdfOcrMsg"></span><span class="grow"></span>
        <button type="button" class="btn sm primary" data-pdf="ocr">${icon("sparkle")}<span id="pdfOcrBtn">${h(t("pdf.ocrStart"))}</span></button></div>
      <p class="pdf-loading" id="pdfLoading"><span class="spinner sm"></span>${h(t("pdf.loading"))}</p></div>
  </div>`;
}

/** Mounts the reader for a record opened from a PDF. onSelection(text, rect, link) shows AIRAG's selection menu. */
export async function mountPdf(R, { onSelection, onPointer, onTextChanged } = {}) {
  const box = $("#pdfReader");
  if (!box) return;
  S.R = R; S.onSel = onSelection; S.page = 1; S.outline = []; S.onText = onTextChanged; S.ocr = { pages: {}, running: false };
  const frame = $("#pdfFrame");
  S.frame = frame;
  let bytes;
  try {
    const [res, [lib, worker]] = await Promise.all([fetch(`/api/history/${encodeURIComponent(R.id)}/pdf`, { headers: { "X-AIRAG": "1" } }), libs()]);
    if (!res.ok) throw new Error(t("pdf.missing"));
    bytes = await res.arrayBuffer();
    // one listener at a time: the previous PDF's listener (and the file it holds) goes when another PDF opens
    if (S.listener) window.removeEventListener("message", S.listener);
    S.listener = e => onMessage(e, { lib, worker, bytes, onPointer });
    window.addEventListener("message", S.listener);
    frame.srcdoc = FRAME;
  } catch (e) {
    $("#pdfLoading").textContent = e.message || t("pdf.missing");
    showText(true);
    return;
  }
  box.addEventListener("click", onBar);
  $("#aBody")?.addEventListener("click", e => { const m = e.target.closest(".pg-mark"); if (m) showPdfPage(+m.dataset.page); });
  $("#pdfPage").addEventListener("change", e => send({ type: "goto", page: +e.target.value }));
  $("#pdfFind").onsubmit = e => { e.preventDefault(); send({ type: "find", q: $("#pdfFindQ").value, dir: "next" }); };
  document.addEventListener("keydown", e => { if (e.key === "Escape" && document.body.classList.contains("pdf-full")) toggleFull(false); });
}

const send = (m, tr) => S.frame?.contentWindow?.postMessage(m, "*", tr || []);

async function onMessage(e, ctx) {
  if (!S.frame || e.source !== S.frame.contentWindow) return;      // only our own frame
  const m = e.data || {};
  if (typeof m.type !== "string") return;
  if (m.type === "boot") {
    const buf = ctx.bytes.slice(0);
    send({ type: "init", lib: ctx.lib, worker: ctx.worker, data: buf, page: lastPage(S.R.id), invert: night(), dark: document.documentElement.dataset.theme === "dark" || matchMedia("(prefers-color-scheme: dark)").matches && document.documentElement.dataset.theme !== "light" }, [buf]);
  } else if (m.type === "need") {
    const dir = DATA_DIRS[m.kind], name = String(m.filename || "");
    let bytes = null;
    if (dir && /^[\w.-]{1,80}$/.test(name)) {
      const r = await fetch(BASE + dir + name).catch(() => null);
      if (r?.ok) bytes = await r.arrayBuffer();
    }
    send({ type: "data", id: m.id, bytes }, bytes ? [bytes] : []);
  } else if (m.type === "ready") {
    S.pages = Math.min(100000, Math.max(0, m.pages | 0));
    $("#pdfOf").textContent = "/ " + S.pages;
    $("#pdfPage").max = S.pages;
    $("#pdfLoading").hidden = true;
    setZoom(m.scale);
  } else if (m.type === "page") {
    S.page = m.page | 0;
    rememberPage(S.R.id, S.page);
    if (document.activeElement !== $("#pdfPage")) $("#pdfPage").value = S.page;
  } else if (m.type === "scale") setZoom(m.scale);
  else if (m.type === "outline") {
    S.outline = Array.isArray(m.items) ? m.items.slice(0, 400) : [];
    const b = $("[data-pdf=contents]");
    if (b) b.hidden = !S.outline.length;
  } else if (m.type === "found") {
    $("#pdfFindN").textContent = m.count ? t("pdf.foundN", { i: m.index | 0, n: m.count | 0 }) : t("pdf.notFound");
  } else if (m.type === "findKey") openFind();
  else if (m.type === "link") { const u = safeWebUrl(String(m.url || "").slice(0, 2000)); if (u) confirmLink(u); }
  else if (m.type === "selection") {
    const text = String(m.text || "").slice(0, 20000);
    const fr = S.frame.getBoundingClientRect();
    const r = m.rect || {};
    const rect = text ? new DOMRect(fr.left + (+r.left || 0), fr.top + (+r.top || 0), +r.width || 0, +r.height || 0) : null;
    let link = null;
    if (m.link?.url) { const u = safeWebUrl(String(m.link.url).slice(0, 2000)); if (u) link = { url: u }; }
    else if (m.link?.page) link = { page: m.link.page | 0 };
    S.onSel?.(text, rect, link, Math.max(0, m.page | 0));
  } else if (m.type === "pointer") ctx.onPointer?.();
  else if (m.type === "scanned") {                     // pages without a text layer: offer to read them here
    const saved = await fetch(`/api/history/${encodeURIComponent(S.R.id)}/ocr`).then(r => r.ok ? r.json() : null).catch(() => null);
    if (saved?.pages && Object.keys(saved.pages).length) send({ type: "ocrSaved", pages: saved.pages });
    else { $("#pdfOcr").hidden = false; $("#pdfOcrMsg").textContent = t("pdf.ocrOffer"); }
  } else if (m.type === "ocrProgress") {
    $("#pdfOcrMsg").textContent = t("pdf.ocrProgress", { d: m.done | 0, n: m.total | 0 });
  } else if (m.type === "ocrPage") {
    const n = m.n | 0;
    if (n > 0 && n <= S.pages) S.ocr.pages[n] = { text: String(m.text || "").slice(0, 200000), words: Array.isArray(m.words) ? m.words.slice(0, 20000) : [] };
  } else if (m.type === "ocrDone" || m.type === "ocrError") {
    S.ocr.running = false;
    $("#pdfOcrBtn").textContent = t("pdf.ocrStart");
    if (m.type === "ocrError") { $("#pdfOcrMsg").textContent = t("pdf.ocrFailed", { msg: String(m.message || "") }); return; }
    const n = Object.keys(S.ocr.pages).length;
    if (!n) { $("#pdfOcr").hidden = true; return; }
    try {
      const r = await api(`/api/history/${encodeURIComponent(S.R.id)}/ocr`, { method: "POST", body: { pages: S.ocr.pages } });
      $("#pdfOcrMsg").textContent = t(m.stopped ? "pdf.ocrStopped" : "pdf.ocrDone", { n });
      if (!m.stopped) setTimeout(() => { $("#pdfOcr").hidden = true; }, 6000);
      S.onText?.(r.article);
    } catch (e) { $("#pdfOcrMsg").textContent = t("pdf.ocrFailed", { msg: e.message }); }
  }
  else if (m.type === "password") askPassword(m.retry);
  else if (m.type === "error") { console.warn("PDF:", String(m.message || "").slice(0, 300)); if (!S.pages) { $("#pdfLoading").textContent = t("pdf.cantShow"); showText(true); } }
}

function setZoom(s) { const z = $("#pdfZoom"); if (z) z.textContent = Math.round((+s || 1) * 100) + "%"; }

function onBar(e) {
  const b = e.target.closest("[data-pdf]");
  if (!b) return;
  const k = b.dataset.pdf;
  if (k === "pages" || k === "text") showText(k === "text");
  else if (k === "in" || k === "out") send({ type: "zoom", mode: k });
  else if (k === "fit") { S.fit = S.fit === "width" ? "page" : "width"; send({ type: "zoom", mode: S.fit }); }
  else if (k === "find") openFind();
  else if (k === "findx") { $("#pdfFind").hidden = true; send({ type: "find", q: "" }); }
  else if (k === "prev") send({ type: "find", q: $("#pdfFindQ").value, dir: "prev" });
  else if (k === "contents") contents();
  else if (k === "full") toggleFull();
  else if (k === "ocr") ocrToggle();
  else if (k === "night") {                           // dark pages: the drawn pages inverted (an option, off by default)
    const on = !night();
    try { localStorage.setItem("airag.pdfNight", on ? "1" : ""); } catch { /* storage off */ }
    b.setAttribute("aria-pressed", String(on));
    send({ type: "invert", on });
  }
}

// text recognition runs in the frame, on this device: nothing is sent anywhere
async function ocrToggle() {
  if (S.ocr.running) { send({ type: "ocrStop" }); $("#pdfOcrMsg").textContent = t("pdf.ocrStopping"); return; }
  S.ocr.running = true;
  $("#pdfOcrBtn").textContent = t("pdf.ocrStop");
  $("#pdfOcrMsg").textContent = t("pdf.ocrLoading");
  try {
    const B = "/static/vendor/tesseract/";
    const get = (f, bin) => fetch(B + f).then(r => { if (!r.ok) throw new Error(f); return bin ? r.arrayBuffer() : r.text(); });
    const [main, worker, core, eng, nor] = await Promise.all([get("tesseract.min.js"), get("worker.min.js"), get("tesseract-core-simd-lstm.wasm.js"),
      get("eng.traineddata.gz", true), get("nor.traineddata.gz", true)]);
    send({ type: "ocrStart", main, worker, core, codes: ["eng", "nor"], langs: { "eng.traineddata.gz": eng, "nor.traineddata.gz": nor } });
  } catch (e) {
    S.ocr.running = false;
    $("#pdfOcrBtn").textContent = t("pdf.ocrStart");
    $("#pdfOcrMsg").textContent = t("pdf.ocrFailed", { msg: e.message });
  }
}

function openFind() { $("#pdfFind").hidden = false; $("#pdfFindQ").focus(); $("#pdfFindQ").select(); }

function toggleFull(on = !document.body.classList.contains("pdf-full")) {
  document.body.classList.toggle("pdf-full", on);
  const b = $("[data-pdf=full]");
  if (b) { b.innerHTML = icon(on ? "collapse" : "expand"); b.title = t(on ? "pdf.exitFull" : "pdf.full"); }
}

export function showText(text) {
  const box = $("#pdfReader");
  if (!box) return;
  box.classList.toggle("as-text", text);
  $$q("[data-pdf=pages],[data-pdf=text]").forEach(b => b.classList.toggle("on", (b.dataset.pdf === "text") === text));
  const body = $("#aBody");
  if (body) body.hidden = !text;
}
const $$q = s => [...document.querySelectorAll(s)];

function contents() {
  const d = dialogEl("pdfToc");
  d.innerHTML = `<form method="dialog"><div class="dlg-head"><h2>${h(t("pdf.contents"))}</h2><button class="icon-btn" value="close" aria-label="${h(t("common.close"))}">${icon("x")}</button></div>
    <div class="dlg-body plain"><div class="pdf-toc">${S.outline.map((o, i) => `<button type="button" data-i="${i}" style="--d:${o.depth}" ${o.page ? "" : "disabled"}><span>${h(o.title)}</span><small>${o.page || ""}</small></button>`).join("")}</div></div></form>`;
  d.querySelectorAll("[data-i]").forEach(b => (b.onclick = () => { d.close(); send({ type: "goto", page: S.outline[+b.dataset.i].page }); }));
  d.showModal();
}

function dialogEl(id) {
  let d = document.getElementById(id);
  if (!d) { d = Object.assign(document.createElement("dialog"), { id, className: "dlg nt-dlg" }); document.body.appendChild(d); }
  return d;
}

/** "Open this link?" with the full address shown; opens in the browser only when you press Open. */
export function confirmLink(url) {
  const d = dialogEl("pdfLinkDlg");
  let host = "";
  try { host = new URL(url).host || url; } catch { host = url; }
  d.innerHTML = `<form method="dialog"><div class="dlg-head"><h2>${h(t("pdf.openLinkQ", { host }))}</h2><button class="icon-btn" value="close" aria-label="${h(t("common.close"))}">${icon("x")}</button></div>
    <div class="dlg-body plain"><p class="muted">${h(t("pdf.linkFromPdf"))}</p><p class="pdf-url">${h(url)}</p></div>
    <div class="dlg-foot"><button type="button" class="btn ghost" data-copy>${icon("copy")}${h(t("pdf.copyLink"))}</button><span class="grow"></span>
      <button class="btn ghost" value="close">${h(t("common.cancel"))}</button><button type="button" class="btn primary" data-go>${icon("ext")}${h(t("pdf.open"))}</button></div></form>`;
  d.querySelector("[data-copy]").onclick = () => { navigator.clipboard?.writeText(url).then(() => toast(t("pdf.linkCopied"))); d.close(); };
  d.querySelector("[data-go]").onclick = () => {
    d.close();
    const a = Object.assign(document.createElement("a"), { href: url, target: "_blank", rel: "noopener noreferrer" });
    document.body.appendChild(a); a.click(); a.remove();
  };
  d.showModal();
}

/** For the selection menu's "Open link" button. */
export function openPdfLink(link) {
  if (!link) return;
  if (link.page) send({ type: "goto", page: link.page });
  else if (link.url) confirmLink(link.url);
}
export const clearPdfSelection = () => send({ type: "clearSel" });

/** Show page n in the reader (from a "(p. 12)" in an answer, or a page mark in the Text view). */
export function showPdfPage(n) {
  if (!$("#pdfReader") || !(n > 0)) return;
  showText(false);
  $("#pdfReader").scrollIntoView({ block: "start", behavior: "smooth" });
  send({ type: "goto", page: n });
}

function askPassword(retry) {
  const d = dialogEl("pdfPw");
  d.innerHTML = `<form method="dialog"><div class="dlg-head"><h2>${h(t("pdf.password"))}</h2></div>
    <div class="dlg-body plain"><p class="muted">${h(t(retry ? "pdf.passwordWrong" : "pdf.passwordAsk"))}</p><input type="password" class="input" id="pdfPwIn" autocomplete="off"></div>
    <div class="dlg-foot"><span class="grow"></span><button class="btn ghost" value="close">${h(t("common.cancel"))}</button><button class="btn primary" value="ok">${h(t("pdf.open"))}</button></div></form>`;
  d.querySelector("form").onsubmit = e => {
    if (e.submitter?.value === "ok") send({ type: "password", value: $("#pdfPwIn").value });
    else { $("#pdfLoading").textContent = t("pdf.cantShow"); showText(true); }
  };
  d.showModal();
  setTimeout(() => $("#pdfPwIn")?.focus(), 30);
}
