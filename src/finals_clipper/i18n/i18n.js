// Translates the page into window.FC_LANG with the dictionary window.FC_I18N (Russian →
// that language; the server puts both in front of this file). Every text and tooltip that
// is in the dictionary is swapped, also those a page adds later (a MutationObserver), and
// the browser's own dialogs. A key with {name} placeholders matches any text there; a value
// "one|many" picks by the first placeholder ("1": the first). Pages call window.t(text)
// for strings they build without the DOM. Russian: nothing to do.
(() => {
  "use strict";
  const dict = window.FC_I18N || {};
  const lang = window.FC_LANG || "ru";
  document.documentElement.lang = lang;
  if (lang === "ru" || !Object.keys(dict).length) { window.t = (s) => s; return; }

  const CYR = /[\u0400-\u04ff]/;
  const PH = /\{(\w+)\}/g;
  const NUMBER = "(-?\\d+(?:[.,]\\d+)?)";  // what {n} matches: "{n} клипов" means a count
  const PATH = /[A-Za-z]:[\\/]|\\/;  // a path inside a message stays as it is
  const esc = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  // A text the page's HTML wraps over lines is one line in the dictionary.
  const oneLine = (s) => s.replace(/\s*\n\s*/g, " ");
  const exact = new Map();
  const patterns = [];
  for (const [key, value] of Object.entries(dict)) {
    const names = [...key.matchAll(PH)].map((m) => m[1]);
    if (!names.length) { exact.set(key, value); continue; }
    let src = "", at = 0;
    for (const m of key.matchAll(PH)) {
      src += esc(key.slice(at, m.index)) + (m[1] === "n" ? NUMBER : "(.+?)");
      at = m.index + m[0].length;
    }
    src += esc(key.slice(at));
    patterns.push({ re: new RegExp("^" + src + "$", "s"), names, value, len: src.length });
  }
  patterns.sort((a, b) => b.len - a.len);

  function fill(value, groups, names, depth) {
    if (value.includes("|")) {
      const [one, many] = value.split("|");
      value = (groups[names[0]] || "").trim() === "1" ? one : many;
    }
    return value.replace(PH, (m, name) => {
      if (!(name in groups)) return m;
      return PATH.test(groups[name]) ? groups[name] : tr(groups[name], depth + 1);
    });
  }
  function tr(text, depth = 0) {
    if (typeof text !== "string" || depth > 3 || !CYR.test(text)) return text;
    const s = text.trim();
    const known = exact.get(s) ?? exact.get(oneLine(s));
    if (known !== undefined) return text.replace(s, () => known);
    for (const p of patterns) {
      const m = p.re.exec(s);
      if (m) {
        const groups = {};
        p.names.forEach((n, i) => (groups[n] = m[i + 1]));
        return text.replace(s, fill(p.value, groups, p.names, depth));
      }
    }
    for (const sep of ["; ", ", ", ": "]) {  // a list, or "what: why", of known parts
      if (s.includes(sep)) {
        const parts = s.split(sep), done = parts.map((x) => tr(x, depth + 1));
        if (done.some((x, i) => x !== parts[i])) return text.replace(s, done.join(sep));
      }
    }
    return text;
  }
  window.t = tr;

  const SKIP = new Set(["SCRIPT", "STYLE", "TEXTAREA", "CODE", "PRE"]);
  const ATTRS = ["title", "placeholder", "aria-label", "data-menu"];
  function skipped(el) { return !el || SKIP.has(el.tagName) || el.closest("[translate=no]"); }
  function text(node) {
    if (skipped(node.parentElement)) return;
    const done = tr(node.data);
    if (done !== node.data) node.data = done;
  }
  function attrs(el) {
    for (const a of ATTRS) {
      const v = el.getAttribute(a);
      if (v && CYR.test(v)) { const done = tr(v); if (done !== v) el.setAttribute(a, done); }
    }
    if (el.tagName === "INPUT" && (el.type === "button" || el.type === "submit") && CYR.test(el.value))
      el.value = tr(el.value);
  }
  function walk(root) {
    if (root.nodeType === Node.TEXT_NODE) { text(root); return; }
    if (root.nodeType !== Node.ELEMENT_NODE || skipped(root)) return;
    attrs(root);
    const it = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT);
    for (let n = it.nextNode(); n; n = it.nextNode()) {
      if (n.nodeType === Node.TEXT_NODE) text(n); else if (!skipped(n)) attrs(n);
    }
  }
  new MutationObserver((records) => {
    for (const r of records) {
      if (r.type === "characterData") text(r.target);
      else if (r.type === "attributes") { if (!skipped(r.target)) attrs(r.target); }
      else for (const n of r.addedNodes) walk(n);
    }
  }).observe(document.documentElement, {
    childList: true, subtree: true, characterData: true, attributes: true, attributeFilter: ATTRS,
  });
  if (document.title) document.title = tr(document.title);
  walk(document.documentElement);
  document.addEventListener("DOMContentLoaded", () => {
    document.title = tr(document.title);
    walk(document.body);
  });
  for (const name of ["alert", "confirm", "prompt"]) {
    const own = window[name].bind(window);
    window[name] = (message, ...rest) => own(tr(String(message ?? "")), ...rest);
  }
})();
