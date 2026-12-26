// Open traces load ahead: the pages of the digitize tabs nearest to the one on screen are loaded out of
// sight, one at a time while the window is idle, so a tab's first click shows a finished page. The frame
// itself moves into the tab (`moveBefore` keeps it running); a browser without that loads it on the click.
// A page not looked at yet takes no input and holds nothing the server doesn't have, so it can be dropped.

export const TRACE = "pawtrace:digitize/";
/** Pages kept ready ahead, about 30 MB each. The ones already looked at stay in their tabs, as any tab does. */
const AHEAD = 6;

const ready = new Map<string, HTMLIFrameElement>(); // by session id: loaded ahead, not looked at yet
const shown = new Map<string, number>(); // the ones in a tab (how many times)
let wanted: string[] = [];
let running = false;
let shelf: HTMLElement | null = null;

const canMove = "moveBefore" in Element.prototype;
type Movable = HTMLElement & { moveBefore: (node: Node, child: Node | null) => void };

function newFrame(id: string): HTMLIFrameElement {
  const frame = document.createElement("iframe");
  frame.className = "pt-frame";
  frame.title = "digitize";
  frame.src = `/dz/${encodeURIComponent(id)}/`;
  return frame;
}

/** Puts the page of session `id` into its tab: the one loaded ahead, or a new one. */
export function showTrace(id: string, tab: HTMLElement): { frame: HTMLIFrameElement; close: () => void } {
  const early = ready.get(id);
  ready.delete(id);
  const frame = early ?? newFrame(id);
  if (early) {
    (tab as Movable).moveBefore(early, null);
    early.inert = false;
  } else tab.append(frame);
  shown.set(id, (shown.get(id) ?? 0) + 1);
  return {
    frame,
    close: () => {
      frame.remove();
      const left = shown.get(id)! - 1;
      if (left) shown.set(id, left);
      else shown.delete(id);
    },
  };
}

/** The tabs in this window's order, and the one on screen. */
export function loadAhead(paths: readonly (string | null | undefined)[], active: string | null | undefined): void {
  if (!canMove) return;
  const at = Math.max(0, paths.indexOf(active));
  const near = paths.map((path, i) => ({ path, far: Math.abs(i - at) })).sort((a, b) => a.far - b.far);
  wanted = [...new Set(near.flatMap(({ path }) => (path?.startsWith(TRACE) ? [path.slice(TRACE.length)] : [])))].filter((id) => !shown.has(id)).slice(0, AHEAD);
  for (const [id, frame] of ready) {
    if (wanted.includes(id)) continue; // else its tab closed, or nearer ones take its place
    frame.remove();
    ready.delete(id);
  }
  if (!running) void run();
}

const idle = () => new Promise<void>((done) => ("requestIdleCallback" in window ? requestIdleCallback(() => done(), { timeout: 2000 }) : setTimeout(done, 300)));

async function run(): Promise<void> {
  running = true;
  for (;;) {
    await idle();
    const id = wanted.find((i) => !ready.has(i) && !shown.has(i));
    if (!id) break;
    shelf ??= document.body.appendChild(Object.assign(document.createElement("div"), { className: "pt-shelf", ariaHidden: "true" }));
    // the size it will have, so nothing in it changes when it's shown
    const { width, height } = document.querySelector(".tab-pane:not([hidden])")?.getBoundingClientRect() ?? { width: innerWidth, height: innerHeight };
    shelf.style.width = `${width}px`;
    shelf.style.height = `${height}px`;
    const frame = newFrame(id);
    frame.inert = true;
    ready.set(id, frame);
    const loaded = new Promise<void>((done) => {
      frame.addEventListener("load", () => done(), { once: true });
      setTimeout(done, 5000); // a slow one doesn't hold up the others, nor does one dropped meanwhile
    });
    shelf.append(frame);
    await loaded;
  }
  running = false;
}
