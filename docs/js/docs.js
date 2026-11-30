(() => {
  const root = document.documentElement;
  const theme = document.querySelector(".theme-toggle");
  const menu = document.querySelector(".menu-toggle");
  const navigation = document.getElementById("primary-nav");
  const system = window.matchMedia("(prefers-color-scheme: dark)");
  const colorMeta = document.querySelector('meta[name="theme-color"]');
  const key = "workbench-pages-theme";
  let preference;

  try {
    const saved = localStorage.getItem(key);
    if (saved === "light" || saved === "dark") preference = saved;
  } catch {
    // The theme stays available when persistent storage is disabled.
  }

  function applyTheme() {
    const selected = preference ?? (system.matches ? "dark" : "light");
    root.dataset.theme = selected;
    theme.setAttribute("aria-pressed", String(selected === "dark"));
    colorMeta.content = selected === "dark" ? "#101221" : "#f8f8f4";
  }

  theme.addEventListener("click", () => {
    preference = root.dataset.theme === "dark" ? "light" : "dark";
    try {
      localStorage.setItem(key, preference);
    } catch {
      // Continue using the preference for this page.
    }
    applyTheme();
  });
  system.addEventListener("change", applyTheme);
  applyTheme();

  function setMenu(open) {
    menu.setAttribute("aria-expanded", String(open));
    navigation.classList.toggle("is-open", open);
  }

  menu.addEventListener("click", () => setMenu(menu.getAttribute("aria-expanded") !== "true"));
  navigation.addEventListener("click", (event) => {
    if (event.target.closest("a")) setMenu(false);
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && menu.getAttribute("aria-expanded") === "true") {
      setMenu(false);
      menu.focus();
    }
  });
  theme.hidden = false;
  menu.hidden = false;
  root.classList.add("enhanced");
})();
