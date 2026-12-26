// The sidebar is as wide as its widest row (densk-core sidebarFit.ts puts `--sidebar-fit` on .app), but the rows
// arrive after the first paint. Starting at the width it last had keeps everything beside it in place.

const KEY = "pawtrace.sidebarFit";

/** Before the first render: the last fit, on <html>, until .app has its own. */
export function lastSidebarWidth(): void {
  const width = localStorage.getItem(KEY);
  if (width && /^\d+(\.\d+)?px$/.test(width)) document.documentElement.style.setProperty("--sidebar-fit", width);
}

export function rememberSidebarWidth(): (() => void) | void {
  const app = document.querySelector<HTMLElement>(".app");
  if (!app) return;
  const keep = () => {
    const width = app.style.getPropertyValue("--sidebar-fit");
    if (width) localStorage.setItem(KEY, width);
  };
  keep();
  const seen = new MutationObserver(keep);
  seen.observe(app, { attributes: true, attributeFilter: ["style"] });
  return () => seen.disconnect();
}
