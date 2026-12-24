// What projects are called on screen. A project's display title (`title:` in pawtrace.yaml) may carry who
// it belongs to, "team/project/": the title row shows all of it, everything else the last part. A project
// without one keeps its name. Display only: tab paths and addresses always use the slug.

import { isWorkspace, meta } from "./api";
import { sessionTitle } from "./handoff";
import { splitPage } from "./pages";

type Named = { name: string; title?: string };
let first: Named | null = null;
let bySlug: ReadonlyMap<string, Named> = new Map();
let workspace = false;

/** Fetches the names, before the first render (main.tsx). */
export async function loadNames(): Promise<void> {
  const m = await meta();
  first = { name: m.project, title: m.title };
  bySlug = new Map((m.entries ?? []).flatMap((e) => (e.kind === "project" && e.slug ? [[e.slug, e] as const] : [])));
  workspace = isWorkspace(m);
}

const bare = (title: string) => title.replace(/\/+$/, "");
/** The last part of a display title: "team/project/" → "project". */
export const lastPart = (title: string) => bare(title).split("/").pop()!;

/** A project's whole title when it names an owner too ("" = the server's first), else null. */
function owned(slug: string): string | null {
  const p = slug ? bySlug.get(slug) : first;
  return p?.title && p.title !== p.name && bare(p.title).includes("/") ? bare(p.title) : null;
}

/** What to call a project outside the title row: the last part of its title, else `other`. */
export function shortName(slug: string, other: string): string {
  const title = owned(slug);
  return title ? lastPart(title) : other;
}

/** The title row's text for one of pawtrace's pages: "team/project/overview". Pages of a workspace that
 *  belong to no project go under pawtrace. Undefined: the path as it is. */
export function pageTitlePath(path: string): string | undefined {
  const { slug, route } = splitPage(path);
  const [kind, id] = route.split("/");
  const shared = workspace && !slug && ["settings", "figures", "digitize", "pages"].includes(kind ?? "");
  const top = shared ? ([...bySlug.keys()].some(owned) ? "pawtrace" : null) : owned(slug);
  if (!top) return undefined;
  return `${top}/${kind === "digitize" && id ? `digitize/${sessionTitle(id) ?? id}` : route}`;
}
