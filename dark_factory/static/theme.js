"use strict";

// Run before stylesheets so the saved preference is applied before first paint.
(() => {
  const key = "dark-factory-theme";
  const system = window.matchMedia("(prefers-color-scheme: dark)");
  const valid = (value) => ["system", "light", "dark"].includes(value) ? value : "system";
  let preference = "system";
  try { preference = valid(localStorage.getItem(key)); } catch { /* Storage may be blocked. */ }

  const apply = () => {
    const root = document.documentElement;
    const theme = preference === "system" ? (system.matches ? "dark" : "light") : preference;
    if (root.dataset.theme !== theme) {
      root.dataset.theme = theme;
      document.dispatchEvent(new Event("dashboard-theme-change"));
    }
    const select = document.getElementById("theme");
    if (select) select.value = preference;
  };
  apply();
  system.addEventListener("change", apply);
  window.addEventListener("storage", (event) => {
    if (event.key === key || event.key === null) {
      preference = valid(event.newValue);
      apply();
    }
  });
  document.addEventListener("DOMContentLoaded", () => {
    const select = document.getElementById("theme");
    apply();
    select.addEventListener("change", () => {
      preference = valid(select.value);
      try { localStorage.setItem(key, preference); } catch { /* Keep the in-tab choice. */ }
      apply();
    });
  });
})();
