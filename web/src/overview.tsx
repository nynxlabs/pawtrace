// The overview: every paper's scores by stage and its open tasks, one row each (/api/overview,
// src/pawtrace/board.py). Made to stay open in a narrow tile, for several people at once: the server
// says whose task is "you", and every file change redraws it. No color: filled, half, striped and
// dashed carry the meaning.

import { Fragment, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { get, ProjectCtx, projectBase, useApi, usePost } from "./api";
import { lastPart } from "./names";
import { CheckoutPicker, PageLink, Problem, usePagePath, useProject, type OpenFile } from "./pages";

type Score = { passed: number; required: number; run: number; panels: number; held?: { panels: number; gates: number } };
type Cell = {
  kind: "frozen" | "tagged" | "live" | "word";
  label?: string;
  score?: Score | null;
  word?: string;
  marked?: boolean;
  branch?: string;
  tag?: string;
  at?: string | null;
  shared?: boolean | null;
  others?: { label: string; score: Score | null; at: string | null }[];
} | null;
type Who = "you" | "other" | "open" | "later" | "job" | "authors";
type Task = {
  id: string;
  paper: string;
  text: string;
  detail?: string | null;
  owner: string | null;
  who: Who;
  quiet?: boolean;
  shared?: boolean;
  link?: string | null;
  agent?: string | null;
  history?: { by: string; agent?: string; was: Record<string, unknown> }[];
  blocks?: string | null;
  waits_on?: string | null;
  status: "open" | "done";
  by: string | null;
  at: string | null;
  updated: string | null;
  rev: number;
  auto?: string;
  list?: string[];
  broken?: boolean;
  branch?: string;
  maybe_old?: { at: string; commit: string | null; subject: string };
  also?: { branch: string; owner: string | null; text: string | null; status: string }[];
};
type BoardPaper = {
  id: string;
  title: string;
  name: string;
  cite: string | null;
  role: string | null;
  confirmed: boolean;
  with: string[];
  branch: string | null;
  blind: boolean;
  cells: Record<string, Cell>;
  tasks: Task[];
  verdicts: { panel: string; saved: [number, number]; now: [number, number]; changed: boolean; why: string }[];
  claims: { panel: string; by: string; task: string }[];
  problems: string[];
};
type Person = { name: string; github: string | null; github_url: string | null; discord: string | null; discord_url: string | null; links: { label: string; url: string }[] };
type Done = { verb: "finished" | "took" | "froze" | "traced" | "checked"; what: string; score?: Score; was?: Score };
type Board = {
  title: string;
  by: string | null;
  stages: string[];
  me: string | null;
  can_write: boolean;
  papers: Record<string, BoardPaper>;
  people: Person[];
  recent?: { at: string; paper: string; who: string | null; agent: string | null; done: Done[] }[];
  groups: { id: string; name: string; paper: string | null; papers: string[] }[];
  folded: { role: string; papers: string[] }[];
  problems: string[];
};

type JobState = "running" | "paused" | "queued" | "failed" | "done" | "stopped";
type Job = {
  id: string;
  name: string;
  state: JobState;
  paper: string | null;
  task: string | null;
  by: string | null;
  agent: string | null;
  started_at: string | null;
  ended_at: string | null;
  active_s: number | null;
  position: number | null;
  reason: string | null;
  progress: { done: number; total: number } | null;
  runs: ({ total: number } & Partial<Record<JobState, number>>) | null;
};
/** One place that says what runs: this machine today, others' later. `at`: when its job runner last answered. */
type JobSource = { here: boolean; host: string; runner: boolean; pending: boolean; known: boolean; problem: string | null; at: string | null; others: number | null; jobs: Job[] };

type Standing = {
  name: string;
  state: "current" | "ahead" | "behind" | "diverged" | "unrelated" | "no-remote" | "no-shared" | "not-fetched" | "missing";
  clear: boolean;
  shared: string | null;
  branch?: string | null;
  head?: string | null;
  changes?: number;
  remote?: string | null;
  base?: string | null;
  ahead?: number | null;
  behind?: number | null;
  fetched_at?: string | null;
  command?: string | null;
};
type VersionsView = { repos: Standing[]; pawtrace: { pinned: string; installed: string; state: string; clear: boolean } | null; errors?: string[] };

const SHORT: Record<string, string> = { "paper-only": "paper", "similar-work": "similar" };
const TOTALS: [Who, string][] = [
  ["you", "yours"],
  ["other", "other people’s"],
  ["open", "up for grabs"],
  ["job", "running"],
  ["authors", "wait on authors"],
];

function ago(iso: string | null | undefined): string {
  const t = iso ? Date.parse(iso) : NaN;
  if (Number.isNaN(t)) return "";
  const m = Math.max(0, Math.floor((Date.now() - t) / 60000));
  return m < 1 ? "now" : m < 60 ? `${m} min` : m < 48 * 60 ? `${Math.floor(m / 60)} h` : `${Math.floor(m / 1440)} d`;
}
const when = (iso: string | null | undefined) => (iso ? new Date(iso).toLocaleString([], { dateStyle: "medium", timeStyle: "short" }) : "");
const frac = (s: Score | null | undefined) => (s ? `${s.passed}/${s.required}${heldNote(s)}` : "no score");
/** Gates of the panels outside the score, waiting for a person's check of their figure values. */
const heldNote = (s: Score) => (s.held ? ` +${s.held.gates} held` : "");
const open = (p: BoardPaper) => p.tasks.filter((t) => t.status === "open");

/** Who wrote it: the person, and the agent that did it for them. */
const writer = (t: Task) => (t.agent ? `${t.agent} for ${t.by}` : t.by);

/** The agent that took it for its owner, if one did. */
const takenBy = (t: Task) => (t.owner ? t.history?.filter((h) => "owner" in h.was).at(-1)?.agent : undefined);

const AUTO = ["plots", "compare", "gaps", "candidates", "recheck"];
const RECENT = 6;
const RUNS = 4;
const GRABS = 4; // lines before "+N more"

/** Redraws once a minute, so ages stay right on a page nobody touches. */
function useMinute() {
  const [, tick] = useState(0);
  useEffect(() => {
    const id = setInterval(() => tick((n) => n + 1), 60000);
    return () => clearInterval(id);
  }, []);
}

function cellTip(stage: string, c: Cell): string {
  if (!c) return `${stage}: not started`;
  if (c.kind === "word") return `${stage}: ${c.word}, no score${c.marked ? " (the project’s own word)" : ""}`;
  const s = c.score;
  const what = s ? `${s.passed} of ${s.required} required checks passed${s.run < s.panels ? `, ${s.run} of ${s.panels} panels run` : ""}${s.held ? `, ${s.held.panels} more held for a plot check (${s.held.gates} checks, not in the score)` : ""}` : "nothing run";
  const state =
    c.kind === "frozen" ? `frozen ${when(c.at)}` : c.kind === "tagged" ? `not frozen: ${c.tag} was tagged by hand, with no snapshot` : `not frozen, on ${c.branch}, judged now`;
  const rest = c.others?.length ? ` · also frozen: ${c.others.map((o) => `${o.label} ${frac(o.score)}`).join(", ")}` : "";
  return `${c.label}: ${what} · ${state}${rest}${c.shared === false ? " · only in this copy, not shared yet" : ""}`;
}

function CellBox({ stage, c }: { stage: string; c: Cell }) {
  const s = c?.score;
  const part = s && s.run ? s.passed / s.required : 0;
  const cls = !c ? "pb-none" : c.kind === "word" ? "pb-word" : [c.kind === "frozen" ? "" : "pb-loose", part === 1 ? "pb-full" : "", c.shared === false ? "pb-mine" : ""].join(" ");
  const cell = (
    <span className={`pb-cell ${cls}`} style={{ "--p": `${100 * part}%` } as React.CSSProperties} data-tip={cellTip(stage, c)}>
      {!c ? "" : c.kind === "word" ? c.word : s?.run ? `${s.passed}/${s.required}` : "no run"}
    </span>
  );
  if (!s?.held) return cell;
  return (
    <span className="pb-stack">
      {cell}
      <span className="pb-held">{heldNote(s).trim()}</span>
    </span>
  );
}

const sameName = (a: string, b: string) => a.trim().split(/\s+/).join(" ").toLowerCase() === b.trim().split(/\s+/).join(" ").toLowerCase();

const JOB_WORD: Record<JobState, string> = { running: "running", paused: "paused", queued: "queued", failed: "failed", done: "finished", stopped: "stopped" };
const going = (j: Job) => j.state === "running" || j.state === "paused";
const tidy = (n: number) => String(Math.round(n * 10) / 10);
const lasted = (s: number | null) => (s === null ? "" : s < 5400 ? `${Math.floor(s / 60)} min` : s < 172800 ? `${Math.floor(s / 3600)} h` : `${Math.floor(s / 86400)} d`);

/** What each source last said, asked again every few seconds while the page is looked at. Null: a server
 *  without it, or not asked yet. */
function useJobs(co: string | null): JobSource[] | null {
  const base = projectBase(useContext(ProjectCtx));
  const [sources, setSources] = useState<JobSource[] | null>(null);
  useEffect(() => {
    if (co === null) return;
    let live = true;
    let timer = 0;
    const ask = async () => {
      let next = 5000;
      if (!document.hidden) {
        const v = await get<{ sources: JobSource[] }>(`${base}/api/jobs?co=${co}`).catch(() => null);
        if (!live) return;
        if (v) setSources(v.sources);
        if (v?.sources.some((s) => s.pending)) next = 700;
      }
      timer = window.setTimeout(ask, next);
    };
    void ask();
    return () => {
      live = false;
      window.clearTimeout(timer);
    };
  }, [base, co]);
  return sources;
}

const over = (j: Job) => !going(j) && j.state !== "queued"; // a crashed one has no end time

/** A task's own job: one still going before an ended one, then the newest. */
const jobOf = (jobs: Job[], t: Task): Job | undefined =>
  jobs
    .filter((j) => j.task === `${t.paper}/${t.id}`)
    .sort((x, y) => Number(over(x)) - Number(over(y)) || (y.started_at ?? "").localeCompare(x.started_at ?? ""))[0];

/** What a task's job came to. A job that ended doesn't finish its task: someone has to look. */
const jobNews = (j: Job) => (j.state === "done" ? "finished, check the results" : j.state === "stopped" ? `stopped${j.reason ? `, ${j.reason}` : ""}` : JOB_WORD[j.state]);

const JobTag = ({ state }: { state: JobState }) => <span className={`pb-tag pb-is-${state}`}>{JOB_WORD[state]}</span>;

const Tag = ({ t }: { t: Pick<Task, "who" | "owner"> }) => (
  <span className={`pb-tag pb-${t.who}`}>{t.who === "you" ? "you" : t.who === "open" ? "open" : t.who === "job" ? "running" : t.who === "authors" ? "authors" : t.who === "later" ? "later" : t.owner}</span>
);

export function Overview({ onOpen }: { onOpen: OpenFile }) {
  const { m, co } = useProject();
  const slug = useContext(ProjectCtx);
  const res = useApi<Board>(m ? `/api/overview?co=${co}` : null);
  const key = `pawtrace.overview.group.${slug}`;
  const [byWho, setByWho] = useState(() => localStorage.getItem(key) === "who");
  const [filter, setFilter] = useState<Who | null>(null);
  const [shown, setShown] = useState<string | null>(null); // the row opened, as `<section>/<paper>`
  useMinute();
  const page = usePagePath();
  const [jump, setJump] = useState(0); // a click elsewhere on the page that opened a row: bring it into view
  useEffect(() => {
    if (!jump) return;
    document.querySelector(".pb-shown")?.scrollIntoView({ block: "nearest" });
  }, [jump]);
  const sources = useJobs(m ? co : null);
  const jobs = useMemo(() => (sources ?? []).flatMap((s) => s.jobs), [sources]);
  const b = res.data;
  if (!b) return res.error ? <Problem error={res.error} /> : <p className="pt-muted">Reading the project…</p>;

  const group = (who: boolean) => {
    localStorage.setItem(key, who ? "who" : "");
    setByWho(who);
  };
  const rows = b.groups.flatMap((g) => [...(g.paper ? [g.paper] : []), ...g.papers]).map((id) => b.papers[id]!);
  const every = Object.values(b.papers).flatMap(open);
  // with a job runner set, what runs is what it says; without one, tasks someone marked as running count too
  const runner = (sources ?? []).filter((s) => s.runner);
  const active = jobs.filter(going);
  const byHand = every.filter((t) => t.who === "job" && !jobOf(jobs, t));
  const count = (w: Who) => (w === "job" ? active.length + (runner.length ? 0 : byHand.length) : every.filter((t) => t.who === w).length);
  const unsure = runner.some((s) => !s.known && !s.pending);
  const rowIdOf = (paper: string) => Object.values(b.papers).find((p) => p.id === paper || p.with.includes(paper))?.id;
  const jobsOf = (id: string) => jobs.filter((j) => j.paper && rowIdOf(j.paper) === id);
  // a filter whose last task was just finished lets go by itself
  const only = filter && count(filter) ? filter : null;

  const row = (p: BoardPaper, section: string, pick: (t: Task) => boolean, kid?: "kid" | "last") => {
    const id = `${section}/${p.id}`;
    return <Row key={id} b={b} jobs={jobsOf(p.id)} p={p} pick={pick} kid={kid} shown={shown === id} toggle={() => setShown(shown === id ? null : id)} onOpen={onOpen} co={co} reload={res.reload} />;
  };
  /** Opens a paper's row, wherever the page shows it now, and brings it into view. */
  const reveal = (id: string, section: string | null) => {
    if (!rows.some((p) => p.id === id)) return onOpen(page(`paper/${id}`), true); // listed on one line: it has no row
    if (byWho && !section) group(false); // no task to look under: the row in its plain place
    const under = byWho && section ? section : "";
    if (only && (under ? only !== section : !open(b.papers[id]!).some((t) => t.who === only))) setFilter(null);
    setShown(`${under}/${id}`);
    setJump((n) => n + 1);
  };
  const wanted = (t: Task) => !only || t.who === only;

  let body: ReactNode;
  if (byWho) {
    const people = [...new Set(every.filter((t) => t.who === "other").map((t) => t.owner!))].sort((x, y) => x.localeCompare(y));
    const sections: { id: string; title: string; pick: (t: Task) => boolean; who: Who }[] = [
      { id: "you", title: "yours", who: "you", pick: (t) => t.who === "you" },
      ...people.map((n) => ({ id: `@${n}`, title: n, who: "other" as Who, pick: (t: Task) => t.who === "other" && t.owner === n })),
      { id: "open", title: "up for grabs", who: "open", pick: (t) => t.who === "open" },
      { id: "later", title: "waiting on another task", who: "later", pick: (t) => t.who === "later" },
      { id: "job", title: "running", who: "job", pick: (t) => t.who === "job" },
      { id: "authors", title: "waiting on authors", who: "authors", pick: (t) => t.who === "authors" },
    ];
    const all = Object.values(b.papers);
    body = sections
      .filter((s) => !only || s.who === only)
      .map((s) => ({ ...s, papers: all.filter((p) => open(p).some(s.pick)) }))
      .filter((s) => s.papers.length)
      .map((s) => (
        <Fragment key={s.id}>
          <h2 className="pb-group">
            {s.title} · {all.flatMap(open).filter(s.pick).length}
          </h2>
          {s.papers.map((p) => row(p, s.id, s.pick))}
        </Fragment>
      ));
  } else {
    const has = (id: string) => !only || open(b.papers[id]!).some(wanted) || (only === "job" && jobsOf(id).some(going));
    body = b.groups.map((g) => {
      const kids = g.papers.filter(has);
      const head = g.paper && has(g.paper) ? b.papers[g.paper]! : null;
      if (!head && !kids.length) return null;
      return (
        <Fragment key={g.id}>
          {head ? (
            <>
              <div className="pb-gap" />
              {row(head, "", wanted)}
            </>
          ) : (
            g.name && (
              <h2 className="pb-group">
                {g.name}
                {!g.paper && b.by && ` · ${b.by}, no paper of its own here`}
              </h2>
            )
          )}
          {kids.map((id, i) => row(b.papers[id]!, "", wanted, g.name ? (i === kids.length - 1 ? "last" : "kid") : undefined))}
        </Fragment>
      );
    });
  }

  return (
    <div className="pb">
      <header className="pb-head">
        <h1>
          {lastPart(b.title)}
          {b.title.endsWith("/") && "/"}
        </h1>
        <span className="pt-muted">
          {rows.length} {rows.length === 1 ? "replication" : "replications"}
        </span>
        <span className="pt-grow" />
        <CheckoutPicker m={m} />
      </header>
      <Problem error={res.error} />
      <Versions co={co} />
      {every.length > 0 && (
        <div className="pb-totals">
          {TOTALS.filter(([w]) => count(w) || (w === "job" && unsure)).map(([w, label]) => (
            <button key={w} className={only === w ? "pb-on" : ""} aria-pressed={only === w} onClick={() => setFilter(only === w ? null : w)}>
              <b data-tip={w === "job" && unsure ? "The job runner isn’t answering; see running now" : undefined}>{w === "job" && unsure ? "?" : count(w)}</b>
              <span>{w === "other" && !b.me ? "assigned" : label}</span>
            </button>
          ))}
        </div>
      )}
      <Grabs b={b} tasks={every.filter((t) => t.who === "open")} reveal={(id) => reveal(id, "open")} co={co} reload={res.reload} />
      <div className="pb-cols">
        <span>
          <h2>where things stand</h2>
          group by
          <button className={byWho ? "" : "pb-on"} aria-pressed={!byWho} onClick={() => group(false)}>
            {b.by ?? "paper"}
          </button>
          <button className={byWho ? "pb-on" : ""} aria-pressed={byWho} onClick={() => group(true)}>
            who it waits on
          </button>
        </span>
        {b.stages.map((s) => (
          <span key={s} data-tip={s}>
            {SHORT[s] ?? s}
          </span>
        ))}
      </div>
      {body}
      {b.folded.map((f) => (
        <p key={f.role} className="pb-fold">
          {f.papers.length} {f.role}
          {f.papers.length === 1 ? "" : "s"}:{" "}
          {f.papers.map((id, i) => (
            <Fragment key={id}>
              {i > 0 && ", "}
              <PageLink to={`paper/${id}`} onOpen={onOpen}>
                {b.papers[id]!.name}
              </PageLink>
              {open(b.papers[id]!).length > 0 && ` (${open(b.papers[id]!).length} open)`}
            </Fragment>
          ))}
        </p>
      ))}
      {b.problems.map((x) => (
        <p key={x} className="pt-muted">
          {x}
        </p>
      ))}
      <div className="pb-legend">
        <span>
          <i className="pb-cell" style={{ "--p": "60%" } as React.CSSProperties} /> checks passed, frozen
        </span>
        <span>
          <i className="pb-cell pb-full" /> all passed
        </span>
        <span>
          <i className="pb-cell pb-loose" style={{ "--p": "60%" } as React.CSSProperties} /> not frozen
        </span>
        <span>
          <i className="pb-cell pb-word" /> under way, no score
        </span>
        <span>
          <i className="pb-cell pb-none" /> not started
        </span>
      </div>
      <Running sources={sources ?? []} tasks={Object.values(b.papers).flatMap((p) => p.tasks)} nameOf={(paper) => b.papers[rowIdOf(paper) ?? ""]?.name ?? paper} rowIdOf={rowIdOf} reveal={(id) => reveal(id, null)} />
      <Recent b={b} reveal={(id) => reveal(id, null)} />
    </div>
  );
}

/** Open tasks nobody has, across papers, each with its take button: what holds something up first, then
 *  what people wrote, then what the records say. A few lines, the rest on request. */
function Grabs({ b, tasks, reveal, co, reload }: { b: Board; tasks: Task[]; reveal: (paper: string) => void; co: string; reload: () => void }) {
  const [all, setAll] = useState(false);
  const { act, busy, error } = useTaskAction(co, reload);
  if (!tasks.length) return null;
  const rank = (t: Task) => (t.blocks ? 0 : t.auto ? 2 + AUTO.indexOf(t.auto) : 1);
  const list = [...tasks].sort((x, y) => rank(x) - rank(y));
  const few = list.length > GRABS + 1 && !all ? list.slice(0, GRABS) : list;
  const rowOf = (paper: string) => Object.values(b.papers).find((p) => p.id === paper || p.with.includes(paper))!;
  return (
    <section>
      <h2 className="pb-part">up for grabs</h2>
      {few.map((t) => {
        const p = rowOf(t.paper);
        return (
          <div key={`${t.paper}/${t.id}`} className="pb-short">
            <button className="pb-open-row" onClick={() => reveal(p.id)}>
              <b>{p.name}</b>
              <span>
                {t.text}
                {t.blocks && <span className="pb-dim"> · blocks {p.tasks.find((x) => x.id === t.blocks)?.text ?? t.blocks}</span>}
              </span>
            </button>
            {b.can_write && b.me && !t.broken && (
              <button className="pt-button" disabled={busy} aria-label={`take: ${p.name}, ${t.text}`} onClick={() => act({ action: "take", paper: t.paper, id: t.id, rev: t.rev })}>
                take
              </button>
            )}
          </div>
        );
      })}
      {list.length > GRABS + 1 && (
        <button className="pb-plain pb-rest" aria-expanded={all} onClick={() => setAll(!all)}>
          {all ? "show fewer" : `+${list.length - GRABS} more`}
        </button>
      )}
      <Problem error={error} />
    </section>
  );
}

/** What one line of "done recently" says: each thing by itself, or how many when there were several. */
function doneText(done: Done[]): string {
  const verbs = [...new Set(done.map((d) => d.verb))];
  const several = { finished: "tasks", took: "tasks", froze: "snapshots", traced: "figures", checked: "figures" };
  return verbs
    .map((verb) => {
      const these = done.filter((d) => d.verb === verb);
      const d = these[0]!; // the newest
      if (these.length > 1 && verb !== "froze") return `${verb} ${these.length} ${several[verb]}`;
      const score = d.score ? `, ${d.score.run ? frac(d.score) : "nothing run"}` : "";
      return `${verb} ${these.length > 1 ? `${these.length} ${several[verb]}, last ` : ""}${d.what}${score}${d.was ? `, from ${d.was.run ? frac(d.was) : "nothing run"}` : ""}`;
    })
    .join("; ");
}

/** What runs, waits or went wrong for this project, source by source. A finished job shows only while its task
 *  is open, and an ended one not at all once the same thing runs again. */
function Running({ sources, tasks, nameOf, rowIdOf, reveal }: { sources: JobSource[]; tasks: Task[]; nameOf: (paper: string) => string; rowIdOf: (paper: string) => string | undefined; reveal: (paper: string) => void }) {
  const [all, setAll] = useState(false);
  const openTask = (j: Job) => tasks.some((t) => t.status === "open" && `${t.paper}/${t.id}` === j.task);
  const order: JobState[] = ["running", "paused", "queued", "failed", "stopped", "done"];
  const rows = sources
    .flatMap((s) => s.jobs.map((j) => ({ s, j })))
    .filter(({ j }, _i, every) => {
      if (going(j) || j.state === "queued") return true;
      const again = every.some(({ j: x }) => x !== j && (j.task ? x.task === j.task : x.paper === j.paper && x.name === j.name) && (x.started_at ?? x.ended_at ?? "~") > (j.started_at ?? ""));
      return !again && (openTask(j) || (!j.task && (j.state === "failed" || (j.state === "stopped" && !!j.reason))));
    })
    .sort((x, y) => order.indexOf(x.j.state) - order.indexOf(y.j.state) || (x.j.position ?? 0) - (y.j.position ?? 0) || (x.j.started_at ?? "").localeCompare(y.j.started_at ?? ""));
  const lost = sources.filter((s) => s.runner && !s.known && !s.pending);
  if (!rows.length && !lost.length) return null;
  const several = sources.length > 1;
  const others = sources.filter((s) => s.others);
  return (
    <section>
      <h2 className="pb-part">running now</h2>
      {(all || rows.length <= RUNS + 1 ? rows : rows.slice(0, RUNS)).map(({ s, j }) => {
        const row = j.paper ? rowIdOf(j.paper) : undefined;
        const facts = [
          j.runs && `${j.runs.total} runs${j.runs.failed ? `, ${j.runs.failed} failed` : ""}`,
          j.progress && `${tidy(j.progress.done)}/${tidy(j.progress.total)}`,
          j.state === "queued" ? j.position !== null && `#${j.position} in line` : lasted(j.active_s),
          j.state === "done" && "check the results",
          j.reason,
          several && s.host,
        ].filter(Boolean);
        return (
          <div key={`${s.host}/${j.id}`} className="pb-short">
            <JobTag state={j.state} />
            <button className="pb-open-row" disabled={!row} onClick={() => row && reveal(row)}>
              {j.paper && <b>{nameOf(j.paper)}</b>}
              <span>
                {j.name}
                {facts.length > 0 && <span className="pb-dim"> · {facts.join(" · ")}</span>}
              </span>
              {j.progress && (
                <i className="pb-progress">
                  <i style={{ width: `${Math.min(100, (100 * j.progress.done) / j.progress.total)}%` }} />
                </i>
              )}
            </button>
            <span className="pb-by">{j.agent && j.by ? `${j.agent.length > 20 ? "an agent" : j.agent} for ${j.by}` : (j.by ?? j.agent)}</span>
          </div>
        );
      })}
      {rows.length > RUNS + 1 && (
        <button className="pb-plain pb-rest" aria-expanded={all} onClick={() => setAll(!all)}>
          {all ? "show fewer" : `+${rows.length - RUNS} more`}
        </button>
      )}
      {lost.map((s) => (
        <p key={s.host} className="pb-fold">
          {several ? `${s.host}: ` : ""}what the job runner has going is not known: {s.problem}
          {s.at ? ` (last answer ${ago(s.at) === "now" ? "just now" : `${ago(s.at)} ago`})` : ""}
        </p>
      ))}
      {others.map((s) => (
        <p key={s.host} className="pb-fold">
          {s.others} other job{s.others === 1 ? "" : "s"} on {s.here ? "this machine" : s.host}
        </p>
      ))}
    </section>
  );
}

function Recent({ b, reveal }: { b: Board; reveal: (paper: string) => void }) {
  const [all, setAll] = useState(false);
  const list = b.recent ?? [];
  if (!list.length) return null;
  // the short list is for what got done: a line that only says someone took a task comes in when there's room
  const took = (r: (typeof list)[number]) => r.done.every((d) => d.verb === "took");
  const first = new Set([...list.filter((r) => !took(r)), ...list.filter(took)].slice(0, RECENT));
  return (
    <section className="pb-recent">
      <h2 className="pb-part">done recently</h2>
      {(all || list.length <= RECENT + 1 ? list : list.filter((r) => first.has(r))).map((r) => (
        <div key={`${r.at}${r.paper}${r.who}${r.agent}`} className="pb-short">
          <span className="pb-when" data-tip={when(r.at)}>
            {ago(r.at)}
          </span>
          <button className="pb-open-row" onClick={() => reveal(r.paper)} data-tip={r.done.length > 1 ? r.done.map((d) => doneText([d])).join(" · ") : undefined}>
            <b>{b.papers[r.paper]?.name ?? r.paper}</b>
            <span>{doneText(r.done)}</span>
          </button>
          <span className="pb-by" data-tip={r.agent && r.agent.length > 20 ? r.agent : undefined}>
            {/* an agent's own id can be long and says little */}
            {r.agent ? `${r.agent.length > 20 ? "an agent" : r.agent}${r.who ? ` for ${r.who}` : ""}` : r.who}
          </span>
        </div>
      ))}
      {list.length > RECENT + 1 && (
        <button className="pb-plain pb-rest" aria-expanded={all} onClick={() => setAll(!all)}>
          {all ? "show fewer" : `show ${list.length - RECENT} more`}
        </button>
      )}
    </section>
  );
}

function standing(r: Standing): string {
  if (r.state === "missing") return "not on this machine";
  const on = r.branch ?? `no branch (${r.head})`;
  const n = {
    current: `up to date with ${r.base}`,
    ahead: `${r.ahead} ahead of ${r.base}`,
    behind: `${r.behind} behind ${r.base}`,
    diverged: `${r.behind} behind ${r.base}, ${r.ahead} ahead`,
    unrelated: `not based on ${r.base} at all`,
    "no-remote": "no remote to compare with",
    "no-shared": `no remote points at ${r.shared}`,
    "not-fetched": `${r.remote} was never fetched`,
  }[r.state];
  return `${on}, ${n}${r.changes ? `, ${r.changes} uncommitted change${r.changes === 1 ? "" : "s"}` : ""}`;
}

/** Which version this copy is on: one quiet line, or a boxed one with the command to run when it's worth
 *  acting on. As last fetched; only "check now" fetches. */
function Versions({ co }: { co: string }) {
  const res = useApi<VersionsView>(`/api/versions?co=${co}`);
  const post = usePost();
  const [busy, setBusy] = useState(false);
  const [errors, setErrors] = useState<string[]>([]);
  const reload = res.reload;
  useEffect(() => {
    // the code repo isn't watched for changes, so look again now and then
    const id = setInterval(reload, 60000);
    return () => clearInterval(id);
  }, []);
  const v = res.data;
  if (!v) return null;
  const check = async () => {
    setBusy(true);
    try {
      setErrors((await post<VersionsView>("/api/versions/fetch", { co })).errors ?? []);
    } catch (e) {
      setErrors([(e as Error).message]);
    }
    setBusy(false);
    reload();
  };
  const pin = v.pawtrace;
  const loud = v.repos.filter((r) => r.clear);
  const calm = v.repos.filter((r) => !r.clear);
  const times = v.repos.map((r) => r.fetched_at).filter((t): t is string => !!t).sort();
  const many = v.repos.length > 1;
  const pinText = pin && (pin.state === "same" ? "pawtrace as pinned" : pin.state === "newer" ? `pawtrace newer than the pinned ${pin.pinned}` : `pawtrace ${pin.installed}, the project pins ${pin.pinned}`);
  return (
    <div className="pb-versions">
      {(loud.length > 0 || pin?.clear) && (
        <div className="pb-loud">
          {loud.map((r) => (
            <div key={r.name}>
              <b>
                {many && `${r.name}: `}
                {standing(r)}
              </b>
              {r.command && (
                <div className="pb-command">
                  <code>{r.command}</code>
                  <Copy text={r.command} label="copy" />
                </div>
              )}
            </div>
          ))}
          {pin?.clear && <b>{pinText}</b>}
        </div>
      )}
      <div className="pb-calm">
        {calm.map((r) => (
          <span key={r.name} data-tip={r.command ? `to catch up: ${r.command}` : undefined}>
            {many && `${r.name}: `}
            {standing(r)}
          </span>
        ))}
        {pinText && !pin.clear && <span>{pinText}</span>}
        {v.repos.some((r) => r.remote) && (
          <span>
            {times.length ? `fetched ${ago(times[0])}${ago(times[0]) === "now" ? "" : " ago"}` : "never fetched here"}{" "}
            <button className="pb-plain" disabled={busy} data-tip="Fetches the shared repos; changes none of your branches or files" onClick={check}>
              {busy ? "checking…" : "check now"}
            </button>
          </span>
        )}
      </div>
      {errors.map((e) => (
        <Problem key={e} error={e} />
      ))}
    </div>
  );
}

function Row({ b, jobs, p, pick, kid, shown, toggle, ...rest }: { b: Board; jobs: Job[]; p: BoardPaper; pick: (t: Task) => boolean; kid?: "kid" | "last"; shown: boolean; toggle: () => void; onOpen: OpenFile; co: string; reload: () => void }) {
  const mine = open(p).filter(pick);
  const t = mine.find((x) => x.who === "you") ?? mine[0];
  const more = mine.length - 1;
  const job = t && jobOf(jobs, t);
  const now = jobs.filter(going).length;
  return (
    <div className={`pb-item ${kid ? "pb-kid" : ""} ${kid === "last" ? "pb-last" : ""} ${shown ? "pb-shown" : ""}`}>
      <button className="pb-row" aria-expanded={shown} onClick={toggle}>
        <span className="pb-name">
          <b>{p.name}</b>
          {p.cite || p.role || p.title ? <span className="pb-dim"> · {p.cite ?? p.role ?? p.title}</span> : null}
          {!p.confirmed && <span className="pb-unsure">{b.by ?? "grouping"} not confirmed</span>}
          {now > 0 && <span className="pb-now">{now > 1 ? `${now} running` : "running"}</span>}
        </span>
        {b.stages.map((s) => (
          <CellBox key={s} stage={s} c={p.cells[s] ?? null} />
        ))}
        {(t || p.claims.length > 0) && (
          <span className="pb-task">
            {t && (t.who === "job" && job ? <JobTag state={job.state} /> : <Tag t={t} />)}
            <span className="pb-text">
              {t?.text}
              {t?.detail && <span className="pb-dim"> · {t.detail}</span>}
              {job && (t.who !== "job" || !going(job)) && <span className="pb-dim"> · {jobNews(job)}</span>}
              {p.claims.length > 0 && <span className="pb-dim">{t ? " · " : ""}{[...new Set(p.claims.map((c) => c.by))].join(", ")} working on it now</span>}
            </span>
            {t?.shared === false && <span className="pb-old" data-tip="Only in this copy: commit and push it so others see it">not shared</span>}
            {t?.maybe_old && <span className="pb-old" data-tip={`The paper’s records changed after this was written: ${t.maybe_old.subject}`}>maybe old</span>}
            {t?.updated && <span className="pb-age" data-tip={`${writer(t)}, ${when(t.updated)}`}>{t.quiet ? `untouched ${ago(t.updated)}` : ago(t.updated)}</span>}
            {more > 0 && <span className="pb-more">+{more}</span>}
          </span>
        )}
      </button>
      {shown && <Details b={b} jobs={jobs} p={p} {...rest} />}
    </div>
  );
}

/** Changes a task on the server, then reads the overview again; `error` says why one was refused. */
function useTaskAction(co: string, reload: () => void) {
  const post = usePost();
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const act = async (body: { action: string; paper: string } & Record<string, unknown>) => {
    setBusy(true);
    try {
      await post("/api/task", { co, ...body });
      setError(null);
      return true;
    } catch (e) {
      setError((e as Error).message);
      return false;
    } finally {
      setBusy(false);
      reload();
    }
  };
  return { act, busy, error };
}

/** What the viewer may do to an open task: take an open one, put back or finish their own, finish one that
 *  waits on a job or the authors, release one its owner left untouched for long (tasks.py says no otherwise). */
function actions(t: Task): string[] {
  const finish = t.auto ? [] : ["done"];
  if (t.who === "you") return ["release", ...finish];
  if (t.who === "open" || t.who === "later") return ["take", ...finish];
  if (t.who === "other") return t.quiet ? ["release"] : [];
  return finish;
}

function Details({ b, jobs, p, onOpen, co, reload }: { b: Board; jobs: Job[]; p: BoardPaper; onOpen: OpenFile; co: string; reload: () => void }) {
  const { act, busy, error } = useTaskAction(co, reload);
  const can = b.can_write && !!b.me;
  const [card, setCard] = useState<string | null>(null); // the task whose owner's card is open
  const done = p.tasks.filter((t) => t.status === "done");
  const text = (id: string) => p.tasks.find((t) => t.id === id)?.text ?? id;
  return (
    <div className="pb-details">
      {open(p).map((t) => (
        <div key={`${t.paper}/${t.id}`} className="pb-line">
          {t.owner ? (
            <button className="pb-owner" aria-expanded={card === t.id} data-tip={`Reach ${t.owner}`} onClick={() => setCard(card === t.id ? null : t.id)}>
              <Tag t={t} />
            </button>
          ) : (
            <Tag t={t} />
          )}
          <div className="pb-text">
            {t.text}
            {t.detail && <span className="pb-dim"> · {t.detail}</span>}
            <div className="pb-dim pt-small">
              {[
                t.auto ? "from the paper’s records" : t.by && `${writer(t)}, ${ago(t.at)}${ago(t.at) === "now" ? "" : " ago"}`,
                t.blocks && `blocks ${text(t.blocks)}`,
                jobOf(jobs, t) && `its job: ${jobNews(jobOf(jobs, t)!)}`,
                t.shared === false && "not shared yet: only in this copy",
                takenBy(t) && `taken by ${takenBy(t)} for ${t.owner}`,
                t.quiet && `untouched for ${ago(t.updated)}, so anyone may release it`,
                t.waits_on && t.who !== "authors" && t.who !== "job" && `after: ${text(t.waits_on)}`,
                t.maybe_old && `maybe old: records changed ${ago(t.maybe_old.at)} ago (${t.maybe_old.subject})`,
                t.branch && t.also?.length && `changed apart on ${t.also.map((a) => a.branch).join(", ")}: ${t.also.map((a) => a.text ?? a.owner ?? "open").join(" / ")}`,
              ]
                .filter(Boolean)
                .join(" · ")}
              {t.link && (
                <>
                  {" · "}
                  <a className="pt-link" href={t.link} target="_blank" rel="noreferrer">
                    {t.link.replace(/^https:\/\//, "")}
                  </a>
                </>
              )}
            </div>
            {t.list && t.list.length > 0 && (
              <details className="pb-dim pt-small">
                <summary>which</summary>
                {t.list.map((x) => (
                  <div key={x}>{x}</div>
                ))}
              </details>
            )}
          </div>
          {can && !t.broken && (
            <span className="pb-acts">
              {actions(t).map((action) => (
                <button key={action} className="pt-button" disabled={busy} onClick={() => act({ action, paper: t.paper, id: t.id, rev: t.rev })}>
                  {action}
                </button>
              ))}
            </span>
          )}
          {card === t.id && t.owner && <Card b={b} p={p} t={t} />}
        </div>
      ))}
      <Problem error={error} />
      {can ? (
        <AddTask busy={busy} add={(t) => act({ action: "add", paper: p.id, text: t })} />
      ) : (
        b.can_write && <p className="pt-muted pt-small">Set your name in Settings to take, finish or add tasks.</p>
      )}
      {done.length > 0 && (
        <details className="pb-dim pt-small">
          <summary>{done.length} done</summary>
          {done.map((t) => (
            <div key={t.id}>
              {t.text} · {t.owner ?? "nobody"}, {ago(t.updated)} ago{" "}
              {can && (
                <button className="pb-plain" disabled={busy} onClick={() => act({ action: "reopen", paper: t.paper, id: t.id, rev: t.rev })}>
                  reopen
                </button>
              )}
            </div>
          ))}
        </details>
      )}
      <div className="pb-dim pt-small pb-facts">
        {b.stages.filter((s) => p.cells[s]).map((s) => <div key={s}>{cellTip(s, p.cells[s]!)}</div>)}
        {p.verdicts.map((v) => (
          <div key={v.panel}>
            {v.panel}: saved verdict {v.saved.join("/")} is out of date, {v.changed ? `the same run now gives ${v.now.join("/")}` : "same result now"} ({v.why})
          </div>
        ))}
        {p.claims.map((c) => (
          <div key={c.panel}>
            {c.by} is on {c.panel} now{c.task ? `: ${c.task}` : ""}
          </div>
        ))}
        {p.blind && <div>this checkout is in a blind pass: later stages and other branches’ tasks are left out</div>}
        {p.problems.map((x) => <div key={x}>{x}</div>)}
        {p.branch ? <div>only on branch {p.branch}</div> : [p.id, ...p.with].map((id) => <div key={id}><PageLink to={`paper/${id}`} onOpen={onOpen}>open {id}’s page</PageLink></div>)}
      </div>
    </div>
  );
}

/** How to reach a task's owner: what they chose to list, and a message to paste. */
function Card({ b, p, t }: { b: Board; p: BoardPaper; t: Task }) {
  const c = b.people.find((x) => sameName(x.name, t.owner!));
  const about = [p.name, p.cite].filter(Boolean).join(" · ");
  const message = `Hi ${t.owner}, about “${t.text}” (${about}, ${lastPart(b.title)}):${t.link ? ` ${t.link}` : ""}`;
  const link = (url: string, text: string) => (
    <a className="pt-link" href={url} target="_blank" rel="noreferrer">
      {text}
    </a>
  );
  return (
    <div className="pb-card">
      <b>{t.owner}</b>
      {c?.github && c.github_url && <span>GitHub {link(c.github_url, c.github)}</span>}
      {(c?.discord || c?.discord_url) && (
        <span>
          Discord {c.discord_url ? link(c.discord_url, c.discord ?? "profile") : c.discord} {c.discord && <Copy text={c.discord} label="copy name" />}
        </span>
      )}
      {c?.links.map((l) => <span key={l.url}>{link(l.url, l.label)}</span>)}
      {!c && <span className="pb-dim">no contact card</span>}
      <Copy text={message} label="copy a message" />
    </div>
  );
}

function Copy({ text, label }: { text: string; label: string }) {
  const [said, setSaid] = useState("");
  return (
    <button
      className="pt-button"
      data-tip={text}
      onClick={() => {
        void navigator.clipboard.writeText(text).then(() => setSaid("copied"), () => setSaid("couldn’t copy")).then(() => setTimeout(() => setSaid(""), 1500));
      }}
    >
      {said || label}
    </button>
  );
}

function AddTask({ add, busy }: { add: (text: string) => Promise<boolean>; busy: boolean }) {
  const [text, setText] = useState("");
  return (
    <form
      className="pb-add"
      onSubmit={(e) => {
        e.preventDefault();
        if (text.trim()) void add(text).then((ok) => ok && setText(""));
      }}
    >
      <input className="pt-input" value={text} maxLength={200} placeholder="add a task" aria-label="add a task" onChange={(e) => setText(e.target.value)} />
      <button className="pt-button" disabled={busy || !text.trim()}>
        add
      </button>
    </form>
  );
}
