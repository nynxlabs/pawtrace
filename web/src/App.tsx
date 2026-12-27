// pawtrace on densk-core: the workbench (tabs, panes, sidebar, viewers and editors) over pawtrace
// serve's files, plus pawtrace's own pages as tabs with `pawtrace:` paths:
//
//   pawtrace:overview                 every paper: stages, items, gaps, questions, gates, rights
//   pawtrace:paper/<id>               one paper: stages, rights, spec, ledger, questions, panels
//   pawtrace:panel/<paper>/<panel>    one panel: gates, our overlay, the paper's figure
//   pawtrace:reviews                  intake and review forms with their marks (open one to mark it)
//   pawtrace:figures                  references and how each was made; figure images; digitize
//   pawtrace:digitize?<prefill>       the digitize form, prefilled (mode, panel, reference, image)
//   pawtrace:digitize/<session>       a digitize session
//   pawtrace:settings                 this machine's settings (the user config, ui.yaml)
//   pawtrace:@<slug>/<page>           a page of one project in a workspace (overview, reviews, paper/…,
//                                     panel/…, digitize?…); without @<slug>, the server's first project's.
//                                     pawtrace:figures shows every project's (each under its name)
//
// Everything else is a file in the tree and opens in the core's viewers and editors: review forms
// are markdown, so marking one is editing it (saved with the core's conflict check).

import {
  createHttpHost,
  flushAllSaves,
  hasUnsavedEdits,
  host,
  setTabTitles,
  setTitlePaths,
  Workbench,
  type Host,
  type TabViewArgs,
  type TreeNode,
  type WorkbenchContext,
} from "densk-core";
import { useEffect, useRef, useSyncExternalStore } from "react";
import { flushSync } from "react-dom";
import { holdTabs, sessionTitles, subscribeSessionTitles, unsavedIn } from "./handoff";
import { currentCheckoutId, get, isWorkspace, meta, projectBase } from "./api";
import { applyButtons } from "./buttons";
import { pageTitlePath, shortName } from "./names";
import { PawtracePage, pagePath, pageTitle } from "./pages";
import { rememberSidebarWidth } from "./sidebarWidth";
import { useTabReports } from "./tablinks";
import { loadAhead } from "./traces";

export const SCHEME = "pawtrace:";

/** The HTTP host, with pawtrace's pages placed in the tree.
 *
 * One project: the "pawtrace" folder holds pawtrace's own pages (Settings) and docs (README, docs/,
 * playbooks/, as the server lists them; the server's settings.yaml stays out of the tree and opens
 * from the Settings page), and the project's folder starts with the project's pages (Overview,
 * Reviews, Figures) with each paper's page first inside that paper's folder. A paper whose folder
 * isn't in the tree (another checkout, no tree: map) gets its page at the end of the project's folder.
 *
 * A workspace (several projects, or notes-only folders, side by side): every top folder in the
 * server's order, all open. Each project's folder starts with its own Overview and Reviews
 * (`pawtrace:@<slug>/…` pages) and its papers' pages; the "pawtrace" folder holds Settings and one
 * Figures page with every project's queue and digitize form. */
export function pawtraceHost(): Host {
  const http = createHttpHost();
  type Paper = { id: string; folder: string | null };
  const papersOf = async (slug: string): Promise<Paper[]> => {
    try {
      const m = await meta(slug);
      return (await get<{ papers: Paper[] }>(`${projectBase(slug)}/api/home?co=${encodeURIComponent(currentCheckoutId(m))}`)).papers;
    } catch {
      return []; // the server isn't reachable yet: the pages still open and say so
    }
  };
  const settingsPage: TreeNode = { name: "Settings", path: `${SCHEME}settings` };
  const figuresPage: TreeNode = { name: "Figures and digitize", path: `${SCHEME}figures` };
  const projectPages = (slug: string, figures: boolean): TreeNode[] => [
    { name: "Overview", path: pagePath(slug, "overview") },
    { name: "Reviews and intakes", path: pagePath(slug, "reviews") },
    ...(figures ? [{ name: "Figures and digitize", path: pagePath(slug, "figures") }] : []),
  ];
  /** `node` with each paper's page put first in its folder; `placed` collects the papers placed. */
  const place = (slug: string, node: TreeNode, byFolder: Map<string, Paper>, placed: Set<string>): TreeNode => {
    if (!node.dir) return node;
    const hit = byFolder.get(node.path);
    const dir = node.dir.map((n) => place(slug, n, byFolder, placed));
    if (hit) placed.add(hit.id);
    return { ...node, dir: hit ? [{ name: "Paper page", path: pagePath(slug, `paper/${hit.id}`) }, ...dir] : dir };
  };
  /** A project's folder, open: its pages, its files with each paper's page placed, then the papers not placed. */
  const projectFolder = (slug: string, node: TreeNode | undefined, papers: Paper[], figures: boolean): TreeNode => {
    const byFolder = new Map(papers.filter((p) => p.folder).map((p) => [p.folder!, p]));
    const placed = new Set<string>();
    const dir = (node?.dir ?? []).map((n) => place(slug, n, byFolder, placed));
    const loose = papers.filter((p) => !placed.has(p.id)).map((p) => ({ name: p.id, path: pagePath(slug, `paper/${p.id}`) }));
    return { name: shortName(slug, node?.name ?? "project"), path: node?.path ?? `${SCHEME}project`, open: true, dir: [...projectPages(slug, figures), ...dir, ...loose] };
  };
  const notSettings = (n: TreeNode) => n.path !== "pawtrace/settings.yaml";
  const build = async (): Promise<TreeNode[]> => {
    const root = await meta().catch(() => null);
    if (!root || !isWorkspace(root)) {
      const [ps, served] = await Promise.all([papersOf(""), http.tree()]);
      const docs = (served.find((n) => n.path === "pawtrace")?.dir ?? []).filter(notSettings);
      const mine: TreeNode = { name: "pawtrace", path: `${SCHEME}pages`, open: true, dir: [settingsPage, ...docs] };
      const [project, ...others] = served.filter((n) => n.path !== "pawtrace");
      return [mine, projectFolder("", project, ps, true), ...others];
    }
    const projects = (root.entries ?? []).filter((e) => e.kind === "project" && e.slug);
    const [served, ...papers] = await Promise.all([http.tree(), ...projects.map((e) => papersOf(e.slug!))]);
    const nodes = (served as TreeNode[]).map((n): TreeNode => {
      if (n.path === "pawtrace") return { ...n, open: true, dir: [settingsPage, figuresPage, ...(n.dir ?? []).filter(notSettings)] };
      const i = projects.findIndex((e) => e.tree === n.path);
      return i >= 0 ? projectFolder(projects[i]!.slug!, n, papers[i] as Paper[], false) : { ...n, open: true };
    });
    if (!nodes.some((n) => n.path === "pawtrace")) nodes.unshift({ name: "pawtrace", path: `${SCHEME}pages`, open: true, dir: [settingsPage, figuresPage] });
    return nodes;
  };
  let last: TreeNode[] | null = null; // the tree the sidebar shows, so find doesn't rebuild it per keystroke
  return {
    ...http,
    tree: async () => (last = await build()),
    find: async (query, signal) => {
      const q = query.toLowerCase().split(/\s+/).filter(Boolean);
      const mine = pagesIn(last ?? (await build())).filter((p) => q.every((w) => p.toLowerCase().includes(w) || pageTitle(p).toLowerCase().includes(w)));
      const files = (await http.find?.(query, signal)) ?? [];
      return [...mine, ...files];
    },
  };
}

setTitlePaths((path) => (path.startsWith(SCHEME) ? pageTitlePath(path) : undefined));
setTabTitles((path) => (path.startsWith(SCHEME) ? pageTitle(path) : undefined));

const pagesIn = (nodes: TreeNode[]): string[] => nodes.flatMap((n) => (n.dir ? pagesIn(n.dir) : n.path.startsWith(SCHEME) ? [n.path] : []));

/** pawtrace's pages; everything else falls through to the core's viewers. */
function usePawtraceTab({ path, onOpen }: TabViewArgs) {
  if (!path || !path.startsWith(SCHEME)) return undefined;
  return <PawtracePage path={path} onOpen={onOpen} />;
}

/** First run: open the overview. Keys from an embedded digitize page reach the tab keys. */
function usePawtrace(context: WorkbenchContext) {
  const opened = useRef(false);
  const ctx = useRef(context);
  ctx.current = context;
  useEffect(() => {
    if (opened.current || !context.tree) return;
    opened.current = true;
    if (window.pawtraceDesktop?.windowId) return; // a second window starts with the tabs it was opened for
    if (context.everyTab.every((t) => !t.path)) {
      // the first project's overview, as the sidebar names it (pawtrace:@<slug>/overview in a workspace)
      const first = pagesIn(context.tree).find((p) => p.endsWith("overview"));
      context.open(first ?? `${SCHEME}overview`);
    }
  }, [context.tree, context.everyTab, context]);
  // The open traces' pages load ahead, nearest to the tab on screen first.
  const paths = context.everyTab.map((t) => t.path ?? "");
  const shown = context.tabs.find((t) => t.id === context.active)?.path;
  useEffect(() => loadAhead(paths, shown), [paths.join("\n"), shown]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(rememberSidebarWidth, []);
  useTabReports(context.everyTab);
  // The two button settings follow the user config, whichever window or editor changed it.
  useEffect(
    () =>
      host().subscribe((change) => {
        if (!change.all && !change.paths.includes("pawtrace/settings.yaml")) return;
        void get<{ values: Parameters<typeof applyButtons>[0] }>("/api/settings").then((s) => applyButtons(s.values), () => {});
      }),
    [],
  );
  // What the desktop app asks of this window (desktop/windows.js), and nothing in a browser.
  useEffect(() => {
    if (!window.pawtraceDesktop) return;
    let release = () => {};
    const tabs = () => ctx.current.everyTab.filter((t) => t.path);
    window.pawtraceWindow = {
      tabs: () => tabs().map((t) => t.path!),
      openTabs: (paths, activate) => {
        flushSync(() => ctx.current.addTabs(paths, activate));
        return true;
      },
      unsaved: async () => {
        await flushAllSaves();
        return unsavedIn(tabs());
      },
      handOff: async () => {
        await flushAllSaves();
        const held = await holdTabs(tabs());
        release = held.release;
        const edits = tabs().some((t) => hasUnsavedEdits(t.path)) ? "it has edits that aren't saved" : null; // a conflict, or a failed save
        return { paths: tabs().map((t) => t.path!), unsaved: await unsavedIn(tabs()), problem: held.problem ?? edits };
      },
      release: () => release(),
      has: (path) => tabs().some((t) => t.path === path),
      select: (path) => {
        const tab = tabs().find((t) => t.path === path);
        if (tab) flushSync(() => ctx.current.focusTab(tab.id));
        return !!tab;
      },
      active: () => ctx.current.tabs.find((t) => t.id === ctx.current.active)?.path ?? null,
      toast: (text) => ctx.current.showToast(text),
    };
    return () => {
      delete window.pawtraceWindow;
    };
  }, []);
  useEffect(() => {
    // digitize.html (same origin, in a frame) forwards Ctrl+K/Q/R/digits/Tab/[ ]/PageUp/Down and Ctrl's release
    const onMessage = (event: MessageEvent) => {
      if (event.origin !== location.origin || !event.data || event.data.type !== "pawtrace-key") return;
      const d = event.data as { kind: string; key: string; code: string; ctrl: boolean; shift: boolean };
      if (d.kind !== "keydown" && d.kind !== "keyup") return;
      window.dispatchEvent(new KeyboardEvent(d.kind, { key: d.key, code: d.code, ctrlKey: d.ctrl, shiftKey: d.shift, bubbles: true, cancelable: true }));
    };
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, []);
}

export function App() {
  useSyncExternalStore(subscribeSessionTitles, sessionTitles); // the tab strip is drawn again when a session's name arrives
  return (
    <Workbench
      labels={{ untitled: "pawtrace", pick: "Pick a page or a file from the sidebar.", loading: "Loading the project…" }}
      useTabView={usePawtraceTab}
      useExtension={usePawtrace}
      holdTabs={holdTabs}
    />
  );
}
