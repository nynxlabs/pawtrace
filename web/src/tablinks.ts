// This window's open tabs for the desktop app's tab links (desktop/tablinks.js), told on every change:
// opened, closed, moved in or out, or a title that arrived. Nothing in a browser.

import { type Tab, tabTitle } from "densk-core";
import { useEffect, useRef } from "react";
import { sessionKey, sessionTitle } from "./handoff";
import { TRACE } from "./traces";

export type LinkTab = { path: string; title: string; key?: string };

/** Null for a tab there's nothing to link to: a blank one, or a trace whose session the server doesn't know. */
function linkTab(path: string | null | undefined): LinkTab | null {
  if (!path) return null;
  if (!path.startsWith(TRACE)) return { path, title: tabTitle(path) };
  const id = path.slice(TRACE.length);
  const title = sessionTitle(id);
  return title === undefined ? null : { path, title, key: sessionKey(id) };
}

export function useTabReports(tabs: readonly Tab[]): void {
  const told = useRef<{ id: string; tab: LinkTab }[]>([]);
  const now = tabs.flatMap((t) => {
    const tab = linkTab(t.path);
    return tab ? [{ id: t.id, tab }] : [];
  });
  const ids = tabs.map((t) => t.id);
  useEffect(() => {
    const report = window.pawtraceDesktop?.tabsChanged;
    if (!report) return;
    // a tab that went to another page is still open: only its link target isn't
    const closed = told.current.filter((t) => !ids.includes(t.id) && !now.some((n) => n.tab.path === t.tab.path));
    told.current = now;
    report(now.map((n) => n.tab), closed.map((c) => c.tab));
  }, [JSON.stringify([ids, now])]); // eslint-disable-line react-hooks/exhaustive-deps
}
