// The app's top bar, shared by every page: the mark, the sections, and the session's state
// (with the game, OBS and detector lights on the other pages, so they stay in view while
// reviewing). Pages link /theme.css themselves; this adds it if one does not.
(() => {
  const head = document.head;
  if (!document.querySelector('link[href="/theme.css"]')) {
    const sheet = document.createElement("link");
    sheet.rel = "stylesheet";
    sheet.href = "/theme.css";
    head.prepend(sheet);
  }
  if (!document.querySelector("link[rel=icon]")) {
    const icon = document.createElement("link");
    icon.rel = "icon";
    icon.type = "image/svg+xml";
    icon.href = "/logo.svg";
    head.appendChild(icon);
  }
  const style = document.createElement("style");
  style.textContent = `
    .fc-nav { background: var(--bar, #0E1116); border-bottom: 1px solid var(--line-soft, #1E232C);
              font: 15px/1.2 var(--font, "Segoe UI", system-ui, sans-serif); }
    .fc-nav .in { max-width: 1360px; margin: 0 auto; padding: 12px 32px; display: flex;
                  flex-wrap: wrap; align-items: center; gap: 10px 24px; }
    .fc-nav .brand { display: flex; align-items: center; gap: 12px; color: var(--text, #E8EAEE);
                     font: 700 17px var(--font-display, "Segoe UI", sans-serif); letter-spacing: .01em; }
    .fc-nav .brand:hover { color: var(--text, #E8EAEE); }
    .fc-nav .brand img { width: 32px; height: 32px; display: block; }
    .fc-nav .tabs { display: flex; flex-wrap: wrap; gap: 4px; }
    .fc-nav .tabs a { padding: 10px 16px; border-radius: 10px; color: var(--dim, #A3ACBA); font-weight: 500; }
    .fc-nav .tabs a:hover { color: var(--text, #E8EAEE); background: var(--raised, #1B1F27); }
    .fc-nav .tabs a.on { color: var(--text, #E8EAEE); background: var(--raised, #1B1F27); }
    .fc-nav .right { margin-left: auto; display: flex; align-items: center; gap: 16px; }
    .fc-nav .lights { display: flex; gap: 14px; }
    .fc-nav .light { display: flex; align-items: center; gap: 6px; color: var(--mute, #8E97A6); font-size: 13px; }
    .fc-nav .light:hover { color: var(--text, #E8EAEE); }
    .fc-nav .light i, .fc-nav .state i { width: 8px; height: 8px; border-radius: 50%; background: var(--off, #6F7887); }
    .fc-nav .ok i { background: var(--ok, #3DD68C); }
    .fc-nav .warn i { background: var(--warn, #FFB86B); }
    .fc-nav .error i { background: var(--error, #FF7A7A); }
    .fc-nav .info i { background: var(--info, #5AA9FF); }
    .fc-nav .state { display: flex; align-items: center; gap: 10px; padding: 8px 14px; max-width: 380px;
                     border: 1px solid #262B35; border-radius: 999px; font-size: 13px; color: var(--text-2, #C7CDD6); }
    .fc-nav .state span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .fc-nav .state:hover { color: var(--text, #E8EAEE); border-color: var(--line-strong, #2E3440); }`;
  head.appendChild(style);

  const here = location.pathname;
  const esc = (s) => String(s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const tab = (href, label, on) => `<a href="${href}"${on ? ' class="on" aria-current="page"' : ""}>${label}</a>`;
  const nav = document.createElement("nav");
  nav.className = "fc-nav";
  nav.innerHTML = `<div class="in">
    <a class="brand" href="/"><img src="/logo.svg" alt="">Finals Clipper</a>
    <div class="tabs">` +
    tab("/", "Обзор", here === "/") +
    tab("/clips", "Клипы", here === "/clips") +
    tab("/records", "Записи", here === "/records" || here === "/rec") +
    tab("/settings", "Настройки", here === "/settings") +
    tab("/about", "О программе", here === "/about") +
    `</div><div class="right"><span class="lights"></span></div></div>`;
  document.body.prepend(nav);
  // Recordings are a developer's tool: their tab shows in developer mode (or on their pages).
  const onRecords = here === "/records" || here === "/rec";
  const recordsTab = nav.querySelector('.tabs a[href="/records"]');
  recordsTab.hidden = !onRecords;

  // The session's state reads as one pill; a level of "ok" while it only waits shows blue.
  const SHOWN = { game: "Игра", obs: "OBS", detector: "Детектор" }; // obs: its card's title (OBS or Запись)
  const right = nav.querySelector(".right");
  async function poll() {
    try {
      const res = await fetch("/api/status", { cache: "no-store" });
      if (res.status === 404) { recordsTab.hidden = false; return; } // no status part: the library
      const data = await res.json();
      recordsTab.hidden = !(data.developer || onRecords);
      const session = data.checks.find((c) => c.key === "session");
      if (here !== "/") {
        nav.querySelector(".lights").innerHTML = data.checks
          .filter((c) => c.key in SHOWN)
          .map((c) => `<a class="light ${c.level}" href="/" title="${esc(c.summary)}"><i></i>${c.key === "obs" ? esc(c.title) : SHOWN[c.key]}</a>`)
          .join("");
      }
      let pill = right.querySelector(".state");
      if (!pill) {
        pill = document.createElement("a");
        pill.className = "state";
        pill.href = "/";
        right.appendChild(pill);
      }
      if (session) {
        const busy = /матч идёт|пишет|буфер/i.test(session.summary);
        const level = session.level === "ok" ? (busy ? "error" : "info") : session.level;
        pill.className = `state ${level}`;
        pill.title = session.summary;
        pill.innerHTML = `<i></i><span>${esc(session.summary)}</span>`;
      }
    } catch (e) { /* the app was stopped; try again later */ }
    setTimeout(poll, 4000);
  }
  poll();
})();
