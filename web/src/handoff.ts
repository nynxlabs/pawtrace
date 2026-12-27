// Tabs moving between the desktop app's windows. A tab's view loads afresh in the other window, so
// whatever it holds that isn't saved has to be handed over first: a trace's page keeps its clicks on the
// server (digitize.html `pawtraceTrace`), a form with edits says it must be saved. Also the names of the
// open digitize sessions, for their tabs' titles.

import { hasUnsavedEdits, type Tab, tabTitle } from "densk-core";
import { useEffect } from "react";
import { get } from "./api";
import { TRACE } from "./traces";

/** What a mounted view with state of its own offers. `hold` resolves to why it can't move, or null. */
type Holder = { unsaved: () => boolean; hold: () => Promise<string | null>; release: () => void };
type Sessions = { sessions: { id: string; name: string; unsaved: boolean; key?: string }[] };
const holders = new Map<string, Set<Holder>>(); // by tab path
const holdersOf = (tabs: readonly Tab[]) => tabs.flatMap((t) => [...(holders.get(t.path ?? "") ?? [])]);

/** Registers the view at `path` while it's mounted (null: nothing to hand over right now). */
export function useHolder(path: string, holder: Holder | null): void {
  useEffect(() => {
    if (!holder) return;
    const set = holders.get(path) ?? new Set();
    holders.set(path, set.add(holder));
    return () => {
      set.delete(holder);
      if (!set.size) holders.delete(path);
    };
  }, [path, holder]);
}

/** The Workbench's `holdTabs`. */
export async function holdTabs(tabs: readonly Tab[]): Promise<{ problem?: string; release: () => void }> {
  const all = holdersOf(tabs);
  const release = () => all.forEach((h) => h.release());
  const problems = await Promise.all(all.map((h) => h.hold().catch((err: Error) => `Not moved: ${err.message}`)));
  const problem = problems.find((p) => p !== null);
  return problem ? { problem, release } : { release };
}

/** Titles of the tabs holding something that isn't in a file. A trace's tab that hasn't been looked at in
 *  this window has no page yet: the server knows whether its session has unsaved clicks. */
export async function unsavedIn(tabs: readonly Tab[]): Promise<string[]> {
  const traces = tabs.some((t) => t.path?.startsWith(TRACE)) ? await get<Sessions>("/api/digitize/sessions").catch(() => null) : null;
  const drafts = new Set(traces?.sessions.filter((s) => s.unsaved).map((s) => TRACE + s.id));
  const unsaved = (t: Tab) => hasUnsavedEdits(t.path) || (holders.has(t.path ?? "") ? holdersOf([t]).some((h) => h.unsaved()) : drafts.has(t.path ?? ""));
  return [...new Set(tabs.filter(unsaved).map((t) => tabTitle(t.path)))];
}

// -- digitize sessions' names ("Biswas 2024 · Fig. 6") --------------------------------------------------

let names: ReadonlyMap<string, string> = new Map();
const keys = new Map<string, string>();
const asked = new Set<string>();
const listeners = new Set<() => void>();
let timer = 0;

/** A session's name once known; asks the server for it the first time (the tab says "Digitize" until then). */
export function sessionTitle(id: string): string | undefined {
  if (!names.has(id) && !asked.has(id)) {
    asked.add(id);
    window.clearTimeout(timer);
    timer = window.setTimeout(load, 0); // one request for a strip full of them
  }
  return names.get(id);
}

/** Fetches the names, before the first render too (main.tsx), so tabs restored at a reload don't change theirs. */
export async function loadSessionNames(): Promise<void> {
  const { sessions } = await get<Sessions>("/api/digitize/sessions");
  for (const s of sessions) if (s.key) keys.set(s.id, s.key);
  names = new Map([...names, ...sessions.map((s) => [s.id, s.name] as const)]);
}

async function load(): Promise<void> {
  try {
    await loadSessionNames();
    for (const l of listeners) l();
  } catch {
    timer = window.setTimeout(load, 5000); // the server is away: ask again
  }
}

/** What stays the same when the session's trace is opened again after a server restart (absent on an older server). */
export const sessionKey = (id: string): string | undefined => keys.get(id);

export const sessionTitles = () => names;
export const subscribeSessionTitles = (listener: () => void) => {
  listeners.add(listener);
  return () => listeners.delete(listener);
};
