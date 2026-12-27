import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { configurePlatform, configureStorage, setButtons, setHost, startShell, startTheme, type DesktopBridge } from "densk-core";
import { App, pawtraceHost } from "./App";
import { applyButtons } from "./buttons";
import type { LinkTab } from "./tablinks";
import { loadSessionNames } from "./handoff";
import { loadNames } from "./names";
import { lastSidebarWidth } from "./sidebarWidth";
import "densk-core/styles.css";
import "./pawtrace.css";

declare global {
  interface Window {
    /** The desktop app's preload (desktop/preload.js): title-bar mode and window facts. */
    pawtraceDesktop?: DesktopBridge & { mode?: string; version?: string; tabsChanged?: (tabs: LinkTab[], closed: LinkTab[]) => void };
    /** What the desktop app calls in this window (App.tsx): its tabs, tabs from another window, and
     *  handing its own over before it closes. */
    pawtraceWindow?: {
      tabs: () => string[];
      openTabs: (paths: string[], activate: boolean) => boolean;
      unsaved: () => Promise<string[]>;
      handOff: () => Promise<{ paths: string[]; unsaved: string[]; problem: string | null }>;
      release: () => void;
      has: (path: string) => boolean;
      /** Brings an open tab to the front of this window; false when it isn't here (it's never opened). */
      select: (path: string) => boolean;
      /** The path of the tab in front, or null. */
      active: () => string | null;
      toast: (text: string) => void;
    };
  }
}

// pawtrace serve speaks densk-core's file API; pawtrace's own pages sit in the tree beside the files.
setHost(pawtraceHost());
configureStorage({ prefix: "pawtrace" });
// Public users click: a sidebar button and a markdown bottom bar with read/edit (densk-core buttons.ts).
setButtons(true);
configurePlatform({ desktop: window.pawtraceDesktop });
startShell();
startTheme();
lastSidebarWidth();
// The user config's choice for the two buttons, which pawtrace serve writes on <html>.
applyButtons({ sidebar_button: document.documentElement.dataset.ptSidebarButton, new_tab_button: document.documentElement.dataset.ptNewTabButton });

// data-pt-device is pawtrace's name for this device's class; densk-core keeps its own
// data-nynx-device current (on resize too), so ours follows it.
const root = document.documentElement;
const syncDevice = () => {
  const device = root.dataset.nynxDevice;
  if (device && root.dataset.ptDevice !== device) root.dataset.ptDevice = device;
};
syncDevice();
new MutationObserver(syncDevice).observe(root, { attributes: true, attributeFilter: ["data-nynx-device"] });

const render = () =>
  createRoot(document.getElementById("root")!).render(
    <StrictMode>
      <App />
    </StrictMode>,
  );
// Names first, so no tab shows a raw path for a moment; a server that's slow or away doesn't hold the page up.
void Promise.race([Promise.allSettled([loadNames(), loadSessionNames()]), new Promise((done) => setTimeout(done, 1000))]).then(render);
