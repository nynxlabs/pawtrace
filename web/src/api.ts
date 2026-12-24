// pawtrace's JSON API (docs/api.md) for the panels. Same origin; the session token rides in the
// HttpOnly cookie a `?t=` page load sets, or in a header the desktop app adds, so no code here sees it.

import { host } from "densk-core";
import { createContext, useCallback, useContext, useEffect, useState, useSyncExternalStore } from "react";

// -- which project: a page's project comes from its tab path (pawtrace:@<slug>/…), handed down in
// ProjectCtx; "" = the server's first project, at the unprefixed routes. A server with several
// projects serves each one's views under /p/<slug>/ (docs/api.md § Several projects).

export const ProjectCtx = createContext<string>("");
/** The route prefix for a project's views ("" for the server's first). */
export const projectBase = (slug: string) => (slug ? `/p/${encodeURIComponent(slug)}` : "");

export class ApiError extends Error {
  constructor(message: string, readonly status: number) {
    super(message);
  }
}

export async function get<T>(path: string): Promise<T> {
  const res = await fetch(path, { cache: "no-store" });
  const body = await res.json().catch(() => null);
  if (!res.ok) throw new ApiError((body && body.error) || (res.status === 403 ? "not signed in to this pawtrace server" : `HTTP ${res.status}`), res.status);
  return body as T;
}

export async function post<T>(path: string, body: unknown): Promise<T> {
  const res = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  const out = await res.json().catch(() => null);
  if (!res.ok) throw new ApiError((out && out.error) || `HTTP ${res.status}`, res.status);
  return out as T;
}

// -- live refresh: any file change on the server bumps the revision; panels refetch ------------------

let revision = 0;
const revisionListeners = new Set<() => void>();
let subscribed = false;
function subscribeRevision(listener: () => void) {
  if (!subscribed) {
    subscribed = true;
    host().subscribe(() => {
      revision++;
      for (const l of revisionListeners) l();
    });
  }
  revisionListeners.add(listener);
  return () => revisionListeners.delete(listener);
}
export const useRevision = () => useSyncExternalStore(subscribeRevision, () => revision);

/** GET `path` from this page's project (null = nothing yet); refetched when the files change. */
export function useApi<T>(path: string | null): { data: T | null; error: string | null; reload: () => void } {
  const rev = useRevision();
  const base = projectBase(useContext(ProjectCtx));
  const url = path === null ? null : base + path;
  const [state, setState] = useState<{ data: T | null; error: string | null }>({ data: null, error: null });
  const [nonce, setNonce] = useState(0);
  useEffect(() => {
    if (!url) return;
    let live = true;
    get<T>(url).then(
      (data) => live && setState({ data, error: null }),
      (err: Error) => live && setState((s) => ({ data: s.data, error: err.message })),
    );
    return () => {
      live = false;
    };
  }, [url, rev, nonce]);
  return { ...state, reload: () => setNonce((n) => n + 1) };
}

/** POST to this page's project. */
export function usePost() {
  const base = projectBase(useContext(ProjectCtx));
  return useCallback(<T,>(path: string, body: unknown) => post<T>(base + path, body), [base]);
}

// -- the checkout being shown (by branch label, so it survives a server restart) ---------------------

export type Checkout = { id: string; label: string; branch: string | null; path: string };
/** A project the server serves (its views are under /p/<slug>/). */
export type ProjectRef = { name: string; slug: string };
/** One top folder of a workspace, in the server's order: a project (`slug` for its views) or a notes-only folder. `tree` is its top tree path. */
export type Entry = { kind: "project" | "folder"; name: string; title?: string; slug: string | null; tree: string };
export type Meta = {
  version: string;
  project: string;
  /** What headings call it (`title:` in pawtrace.yaml, else its name). */
  title?: string;
  /** This project's slug and prefix ("" for the server's first), every project, and the workspace's entries (older servers: absent). */
  slug?: string;
  base?: string;
  projects?: ProjectRef[];
  entries?: Entry[];
  checkouts: Checkout[];
  notes: { id: number; label: string; path: string }[];
  spaces: { id: string; kind: string; label: string; writable: boolean; tree: string }[];
  can_edit: boolean;
  by: string | null;
};

const metas = new Map<string, Promise<Meta>>();
/** A project's meta ("" = the server's first), fetched once. */
export function meta(slug = ""): Promise<Meta> {
  let m = metas.get(slug);
  if (!m) {
    m = get<Meta>(`${projectBase(slug)}/api/meta`);
    m.catch(() => metas.delete(slug));
    metas.set(slug, m);
  }
  return m;
}
/** Whether the server shows several projects or folders side by side. */
export const isWorkspace = (m: Meta | null | undefined) => (m?.entries?.length ?? 0) > 1;

// The checkout shown, per project, by branch label (so it survives a server restart). The server's
// first project keeps the key it always had.
const checkoutKey = (m: Meta) => (m.base ? `pawtrace.checkout.${m.slug}` : "pawtrace.checkout");
const coListeners = new Set<() => void>();
let coRev = 0;
export function setCheckout(m: Meta, label: string) {
  localStorage.setItem(checkoutKey(m), label);
  coRev++;
  for (const l of coListeners) l();
}
const subscribeCo = (l: () => void) => {
  coListeners.add(l);
  return () => coListeners.delete(l);
};
/** The checkout id to ask the API for ("0" until the meta has loaded). */
export function useCheckout(m: Meta | null): { id: string; label: string } {
  useSyncExternalStore(subscribeCo, () => coRev);
  return checkoutOf(m);
}
function checkoutOf(m: Meta | null): { id: string; label: string } {
  const label = m ? (localStorage.getItem(checkoutKey(m)) ?? "") : "";
  const hit = m?.checkouts.find((c) => c.label === label) ?? m?.checkouts[0];
  return { id: hit?.id ?? "0", label: hit?.label ?? "" };
}
/** This page's project's meta. */
export function useMeta(): Meta | null {
  const slug = useContext(ProjectCtx);
  const [m, setM] = useState<{ slug: string; m: Meta } | null>(null);
  useEffect(() => {
    let live = true;
    void meta(slug).then((x) => live && setM({ slug, m: x }), () => live && setM(null));
    return () => {
      live = false;
    };
  }, [slug]);
  return m && m.slug === slug ? m.m : null;
}
export function currentCheckoutId(m: Meta): string {
  return checkoutOf(m).id;
}
