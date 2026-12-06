(() => {
  const THEME_KEY = "tb_theme";
  const urlTheme = new URLSearchParams(window.location.search).get("theme");
  let storedTheme = null;
  try {
    storedTheme = localStorage.getItem(THEME_KEY);
  } catch {}
  const savedTheme = urlTheme === "light" || urlTheme === "dark" ? urlTheme : storedTheme;
  const initialTheme = savedTheme === "light" || savedTheme === "dark" ? savedTheme : "dark";
  document.documentElement.dataset.theme = initialTheme;

  const isMemberCookie = /(?:^|;\s*)tb_role=member(?:;|$)/.test(document.cookie);
  if (isMemberCookie) {
    document.documentElement.classList.add("role-member");
  }

  const nav = document.querySelector(".workspace-nav");
  if (!nav) return;

  const utils = document.createElement("div");
  utils.className = "nav-utilities";

  const envChip = document.createElement("span");
  envChip.className = "nav-env-chip";
  envChip.hidden = true;
  utils.appendChild(envChip);

  const utcClock = document.createElement("time");
  utcClock.className = "nav-clock";
  utcClock.title = "系统协调世界时 (UTC)";
  const tickClock = () => {
    const now = new Date();
    utcClock.dateTime = now.toISOString();
    utcClock.textContent = now.toISOString().slice(11, 19) + " UTC";
  };
  tickClock();
  setInterval(tickClock, 1000);
  utils.appendChild(utcClock);

  const themeBtn = document.createElement("button");
  themeBtn.type = "button";
  themeBtn.className = "theme-toggle";
  const syncThemeLabel = () => {
    const isLight = document.documentElement.dataset.theme === "light";
    themeBtn.textContent = isLight ? "☾ 暗夜" : "☀ 日间";
    themeBtn.setAttribute("aria-label", isLight ? "切换到暗色黑曜石主题" : "切换到日间冷白主题");
  };
  syncThemeLabel();
  themeBtn.addEventListener("click", () => {
    const next = document.documentElement.dataset.theme === "light" ? "dark" : "light";
    document.documentElement.dataset.theme = next;
    try {
      localStorage.setItem(THEME_KEY, next);
    } catch {}
    syncThemeLabel();
    window.dispatchEvent(new CustomEvent("tb:themechange", { detail: { theme: next } }));
  });
  utils.appendChild(themeBtn);
  nav.appendChild(utils);

  const modeLabels = {
    live: "BINANCE LIVE",
    demo: "BINANCE DEMO",
    quotes: "BINANCE FEED",
    off: "BINANCE IDLE",
  };

  fetch("/api/auth/status", { cache: "no-store" })
    .then((res) => (res.ok ? res.json() : null))
    .then((data) => {
      if (!data) return;
      if (data.execution_mode) {
        envChip.dataset.mode = data.execution_mode;
        envChip.textContent = modeLabels[data.execution_mode] || data.execution_mode.toUpperCase();
        envChip.hidden = false;
      }

      if (data.can_view_account === false) {
        document.documentElement.classList.add("role-member");
        for (const selector of ['a[href="/account"]', 'a[href="/wechat"]', 'a[href="/static/auto-trade.html"]']) {
          const link = nav.querySelector(selector);
          if (link) link.remove();
        }
      } else {
        document.documentElement.classList.remove("role-member");
      }

      if (!data.enabled || !data.authenticated) return;
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "nav-logout";
      btn.textContent = data.user ? `退出 · ${data.user}` : "退出";
      btn.title = data.user ? `退出登录 (${data.user})` : "退出登录";
      btn.addEventListener("click", async () => {
        btn.disabled = true;
        try {
          await fetch("/api/auth/logout", { method: "POST" });
        } finally {
          window.location.replace("/login");
        }
      });
      utils.appendChild(btn);
    })
    .catch(() => {});
})();
