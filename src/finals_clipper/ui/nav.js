// The app's top bar, shared by every page: sections, and on the recording pages the
// state lights (game, OBS, detector) so they stay in view while reviewing.
(() => {
  const style = document.createElement("style");
  style.textContent = `
    .fc-nav { display: flex; align-items: center; gap: 4px; padding: 0 16px; height: 42px;
              background: #0c0e11; border-bottom: 1px solid #262a32;
              font: 14px/1 "Segoe UI", system-ui, sans-serif; }
    .fc-nav .brand { display: flex; align-items: center; gap: 8px; font-weight: 700;
                     margin-right: 14px; color: #e6e8ec; letter-spacing: .01em; }
    .fc-nav .brand img { width: 24px; height: 24px; }
    .fc-nav > a { color: #8b93a1; text-decoration: none; padding: 13px 12px 11px;
                  border-bottom: 2px solid transparent; }
    .fc-nav > a:hover { color: #e6e8ec; }
    .fc-nav > a.on { color: #e6e8ec; border-bottom-color: #4ea1ff; }
    .fc-nav .lights { margin-left: auto; display: flex; gap: 14px; }
    .fc-nav .light { display: flex; align-items: center; gap: 6px; color: #8b93a1;
                     text-decoration: none; font-size: 13px; }
    .fc-nav .light:hover { color: #e6e8ec; }
    .fc-nav .light i { width: 8px; height: 8px; border-radius: 50%; background: #5c6370; }
    .fc-nav .light.ok i { background: #3ecf6e; }
    .fc-nav .light.warn i { background: #f0b429; }
    .fc-nav .light.error i { background: #ef4e4e; }`;
  document.head.appendChild(style);

  const here = location.pathname;
  const esc = (s) => String(s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const tab = (href, label, on) => `<a href="${href}"${on ? ' class="on"' : ""}>${label}</a>`;
  const nav = document.createElement("nav");
  nav.className = "fc-nav";
  if (!document.querySelector("link[rel=icon]")) {
    const icon = document.createElement("link");
    icon.rel = "icon";
    icon.type = "image/svg+xml";
    icon.href = "/logo.svg";
    document.head.appendChild(icon);
  }
  nav.innerHTML = `<span class="brand"><img src="/logo.svg" alt="">Finals Clipper</span>` +
    tab("/", "Состояние", here === "/") +
    tab("/records", "Записи", here === "/records" || here === "/rec") +
    tab("/clips", "Клипы", here === "/clips") +
    tab("/settings", "Настройки", here === "/settings") +
    `<span class="lights"></span>`;
  document.body.prepend(nav);
  if (here === "/") return; // the status page shows all of it already

  const SHOWN = { game: "Игра", obs: "OBS", detector: "Детектор" };
  async function poll() {
    try {
      const res = await fetch("/api/status", { cache: "no-store" });
      if (res.status === 404) return; // this server has no status part
      const data = await res.json();
      nav.querySelector(".lights").innerHTML = data.checks
        .filter((c) => c.key in SHOWN)
        .map((c) => `<a class="light ${c.level}" href="/" title="${esc(c.summary)}"><i></i>${SHOWN[c.key]}</a>`)
        .join("");
    } catch (e) { /* the app was stopped; try again later */ }
    setTimeout(poll, 4000);
  }
  poll();
})();
