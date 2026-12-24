// The app's two optional buttons (sidebar, new tab): their modes live in the user config (Settings page),
// so they outlast a page session that's thrown away. A choice this browser saved before that still wins here.

import { setNewTabButtonDefault, setNewTabButtonMode, setSidebarButtonDefault, setSidebarButtonMode } from "densk-core";

export type ButtonMode = "auto" | "always" | "never";
export type ButtonKey = "sidebar_button" | "new_tab_button";
const CORE: Record<ButtonKey, { local: string; use: (mode: ButtonMode) => void; own: (mode: ButtonMode) => void }> = {
  sidebar_button: { local: "pawtrace.sidebarButton", use: setSidebarButtonDefault, own: setSidebarButtonMode },
  new_tab_button: { local: "pawtrace.newTabButton", use: setNewTabButtonDefault, own: setNewTabButtonMode },
};
const KEYS = Object.keys(CORE) as ButtonKey[];
const modeOf = (v: unknown): ButtonMode => (v === "always" || v === "never" ? v : "auto");

/** The user config's modes, applied at once. */
export function applyButtons(values: { [K in ButtonKey]?: unknown }): void {
  for (const k of KEYS) CORE[k].use(modeOf(values[k]));
}

/** This browser's own older choice for a button, if it has one. */
export function ownMode(key: ButtonKey): ButtonMode | null {
  try {
    const mode = modeOf(localStorage.getItem(CORE[key].local));
    return mode === "auto" ? null : mode;
  } catch {
    return null;
  }
}

/** Forget this browser's own choice, so the user config's counts here too. */
export const dropOwnMode = (key: ButtonKey): void => CORE[key].own("auto");
