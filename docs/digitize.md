# Digitizing figures by hand

`pawtrace digitize` is a small figure digitizer for people. It serves one page on
loopback (`127.0.0.1`, a random port, a session token in the URL) and writes curves-json,
which panels read as a reference like any other format. Everything stays local: pawtrace makes no
model calls and no uploads, and the image itself is never written into the output. The one way a figure
can leave the machine is a draft command you set yourself ([below](#ai-drafts-optional)).

```bash
uv run pawtrace digitize figs/fig3.png --out papers/smith2024/digitization/fig3.json
uv run pawtrace digitize paper.pdf --page 4 --crop 60,80,300,260 --out fig3.json   # PDF page + crop (points, top-left)
uv run pawtrace digitize --review smith2024/fig3 paper        # check and fix a panel reference over its figure
uv run pawtrace digitize --panel smith2024/fig3 --figure "Fig. 3B"   # guided check of the gates read off Fig. 3B
```

- **calibrate:** click two x ticks and two y ticks and type their values; each axis is
  linear or log. The four points define the axes, so rotated and skewed plots work too.
- **trace:** named series, each a `curve`, `scatter` or `bars` series (bars need a label
  per point; list them once and clicks take them in order). Error bars per point. Drag to
  move, Delete to remove, Ctrl+Z / Ctrl+Shift+Z, Ctrl+S to save. Pinch or Ctrl+wheel
  zooms, two-finger scroll or drag pans, a loupe shows the pixels under the cursor.
- **layout:** the menu sits beside the figure, on the window's side of the screen, or in a
  short bar under it. Auto picks whichever shows the figure larger; Auto / Side / Bar at the
  bottom right sets it by hand. Switching never touches your points or typed values.
- **colours:** each series is drawn in the colour of the line it's traced on, read from the
  pixels under its points, and saved as `color_rgba`. A colour you pick by hand wins. The series
  you're tracing has solid points, the others hollow ones.
- **hiding series:** **Hide others** (H) draws only the series you're tracing, and clicks and
  drags can't grab the rest; the eye beside a name hides just that one. It's display only:
  hidden series still save and count in the preview, and the status line says how many are
  hidden, with **Show all**.
- **colour snap (off by default):** moves a click to the nearest pixel of a picked colour.
  It's plain pixel matching, and the saved file records when it was used. For papers whose
  `rights.rules.ai_tools` is `never`, the command prints a note.
- **provenance** in `meta.digitization`: `tool: pawtrace digitize`, `method: manual`,
  `by: human` (plus `--by NAME`), date, the calibration, the image's file name and
  sha256, the snap settings, and `series_sha256` (a hash of the numbers as saved, so a
  later hand edit shows). Each series keeps its clicked pixels in `meta.px`. An agent
  drafting a digitization passes `--agent`: the file then says `by: agent`, a review saved
  that way says `reviewed_by: agent`, and neither counts as a person's check (refused for
  papers whose `ai_tools` rule is `never`).
- **review:** `--review <panel> <reference>` reads the reference file (any format), places
  its points on the figure once the axes are calibrated, and shows the original points
  under the edited ones. Points you don't move keep their exact values. The page shows the
  residual live (points moved, added and removed, max |dy|, RMS); saving records
  `meta.review` (`reviewed_by: human` once you finish the review: *Looks good* or *Save, review done* on an [agent's trace](#ai-drafts-optional), else the *mark reviewed* tick; the date, the
  original's path, format, sha256 and git commit, the residual). A curves-json reference is
  rewritten in place with the previous version in `meta.history`; other formats are saved
  next to it as `<name>.json`, and the command prints the `path:`/`format:` change for
  the panel. `--options '{...}'` replaces the reference's reader options for the review
  (e.g. a table-csv `err:` mapping), and `--out` writes the result somewhere else. A later review of the same image starts from the saved calibration.
- **one file, two pages:** a save never replaces work the page hasn't seen. When the file changed
  since this session opened or saved it, the save is refused and this page's version goes beside
  it as `<name>.conflict-1.json`, so both are kept.
- **the figure:** pass the image, or set `figure: {image, page, crop, dpi}` on the panel or
  on one reference (`${var}` paths work, so restricted figures can stay outside the repo), or
  describe each figure under `figures:` ([below](#describing-a-figure-for-the-guided-check)).
- **guided checks:** `--figure LABEL` (or **Start** on the web UI's Figures page, or `pawtrace
  review --start N`) opens the figure the panel's gates were read from with a step list: find the
  figure (the page opens zoomed on it, the rest dimmed), click the two x ticks and two y ticks it
  names (their values filled in), trace each series it names (with where the gates read it,
  e.g. "24–27 Hz, 128–132 Hz"), save. The tool moves on to tracing once the axes are set. Then the
  **compare** step lists every gate read off that figure: the agent's by-eye reading, the same
  value computed from the person's trace (and whether the gate passes on it), the threshold now
  and a suggested one. **Use these thresholds** writes them into the panel YAML (only that gate's
  lines; comments stay) with `source: {method: digitize, by: human, digitization: …}` and a
  `history:` entry; **Keep as is** records the decision and links the trace. Nothing changes
  without the click; agents' sessions (`--agent`) can't decide, and a preregistered panel refuses
  a threshold change. Running it again carries on with the saved trace.
- **opening the page elsewhere:** `--browser` opens it here; `--open-cmd 'CMD {url}'` runs
  any opener (`{url}`, `{port}`), e.g. a script that forwards the port over ssh to another
  machine's loopback and opens it there. The URL is printed only to a terminal: under
  systemd or a pipe we print the port without the token (`--url-file PATH` writes the full
  URL to a 0600 file), and `--open-cmd` also gets it in `$PAWTRACE_URL`.

### AI drafts (optional)

An AI model can go first: it places the four axis clicks and the points of the named series, and a
person checks every plot before it counts. This is off until you set a **draft command**; pawtrace
installs and works the same without one.

**Using it sends the figure to the model's provider**, unless your command runs a model on your own machine.
Only the part of the image the figure's `view` shows goes out, with the tick values to find and what to trace.

```bash
export PAWTRACE_DRAFT_CMD="python3 /path/to/your_draft_command.py"   # or --draft-cmd; unset it to switch drafting off
uv run pawtrace digitize --panel smith2024/fig3 --figure "Fig. 3B" --draft  # drafts, saves, says where to look, stops
uv run pawtrace digitize --panel smith2024/fig3 --figure "Fig. 3B"          # a person opens it, checks it, clicks Looks good
uv run pawtrace digitize fig.png --paper smith2024 --out fig3.json --draft \
    --x-ticks 0,100 --y-ticks 0,1 --trace paper='the blue line'            # a figure no panel describes (negative ticks: --y-ticks=-80,40)
```

- **on the page:** with a command set, the AI draft box drafts whatever is still empty. It says what it
  will send first. You can go on tracing meanwhile; your clicks and points stay as they are.
- **the command** is any program that reads one JSON request on stdin and prints one JSON answer
  (`src/pawtrace/digitize/draft.py` has the format). pawtrace holds no provider, model or key. It takes the
  command from your command line or environment, never from a project's files.
  pawtrace doesn't ship one: you write it for the model you use. Drafting and the checks need the `extract` extra (Pillow).
- **which papers:** `rights.rules.ai_tools` decides, before the image is opened. `never`, a missing rule,
  no spec, no known paper and a paper under review are all refused: trace those by hand. `local-only`
  needs `--draft-local` (or `PAWTRACE_DRAFT_LOCAL=1`), which says the command's model runs on this machine.
  A figure that belongs to another paper keeps that paper's rule.
- **what the model is told:** the two ticks to find on each axis, the axis labels, and each series' name and
  description. Never a gate, a threshold, an expected value or an earlier reading. Keep those out of
  the descriptions you write, too.
- **it stays a draft** on the page and in the file (`meta.digitization.draft`: model, effort, date, tokens,
  series; `by: agent`) until a person finishes the review (below). Until then its state is
  `pending`: `run`, `import`, `stage freeze` and `prereg freeze` refuse gates that rest on it, and
  the compare step won't open. An `--agent` session can't sign it off. The label stays in the file after the review.
- **finishing the review** is one button, for an AI draft and for an agent's trace opened with `--review`:
  - **Looks good** while nothing differs from what the agent left: saves it and marks it reviewed.
  - **Save, review done** once a point, an axis or a series differs: saves your corrections and marks them
    reviewed. **Save for later** keeps them without finishing. Undo back to the agent's trace and *Looks good*
    returns. The view, a pen colour and hidden series aren't changes, and neither is sliding a reference's bar
    sideways onto its place (a CSV has no x position for it).
  - Neither works while a flagged spot hasn't been opened, and series you've hidden are named beside the button.
  - **Ctrl+S never finishes a review.** It keeps your edits as an unreviewed trace, and does nothing when there's
    nothing new to save.
  - The file says which it was, in `meta.review`: `outcome` (`accepted-unchanged` or `corrected`), `changes` (points
    `moved`, `added`, `removed`, `axes_moved`, and series added, removed or renamed, all against the agent's own version, also
    when you corrected it over several sessions), `began_as` (`ai-draft` or `agent-trace`), `spots` (flagged, opened)
    and `hidden`. The server compares the points itself and refuses *Looks good* from an `--agent` session.
  - Your own trace keeps a plain **Save**; a reference that doesn't say who made it keeps the *mark reviewed* tick.
- **it never replaces work:** a draft is refused when the output file exists (`--force` doesn't change
  that), fills only empty series and unplaced axis clicks, and is dropped if you save a trace of your own while
  it's on its way. To start over by hand, open the figure with `--force`.
- **where to look first:** two checks of the figure's own pixels, no model involved, put numbered boxes on the
  page and list them. *Ticks*: an axis click that isn't on a printed tick mark. *Line*: stretches where the
  trace has no line under it, and stretches of the line the trace doesn't follow. They run again as you edit.
  A printed error bar isn't a missed stretch when it's clearly one: a vertical stroke through a point you placed, about as
  long above it as below, with a crossbar at each end. The page
  says how many it left out. Bars without crossbars (they look like real spikes), one-sided and uneven bars, and a bar on a marker you skipped, are still flagged.
- **what the checks can't see:** they don't read numbers, so a click on the wrong tick passes. They skip
  scatter and bars, and parts of a trace that run on an axis or behind another line. A legend box in the line's
  colour, or an area drawn as separate stripes, can raise a false alarm. The page says which checks
  couldn't run and why. **No flags doesn't mean the draft is right**: check every point.

## Describing a figure for the guided check

```yaml
figures:
  "Fig. 2H":                                  # the label the gates' source.figure uses
    image: papers/x/figures/fig2.webp         # default: the panel's figure: (page/crop/dpi for PDFs too)
    view: [1640, 1640, 2500, 2478]            # image pixels the page opens on; nothing is cut
    x: {ticks: [0, 150], label: "Frequency (Hz)"}   # the two ticks to click (scale: log too)
    y: {ticks: [0, 7.0e-8], label: "V^2/Hz"}
    series:                                   # what to trace, named as the run series it stands in for
      psd_pd: "DBS Off, the grey line"
      psd_dbs: {trace: "DBS On, the black line", kind: curve}
    metrics:                                  # where the figure plots something else than the run
      dbs_beta_ratio: {op: value_at, of: trace.beta_130hz, x: 2.5}
      run.r2abs_RR: {op: fold_abs, of: trace.r2_RR}   # bind a run series to a computed one
```

A traced series stands in for the run series of the same name, so the panel's own metrics compute
each gate's value from the trace; `metrics:` overrides a metric (or binds a `run.<series>`) where
the figure shows something else. Without `series:` the step list asks for the run series the
gates read, described by the panel's `outputs:`. A gate whose thresholds sit around a by-eye
reading records the number: `source: {…, read: 6.8e-8}` (in the gate value's units). The compare
step then suggests thresholds with the same margin around the traced value (scaled when the
reading, the trace and the thresholds are all positive, shifted otherwise); without `read` it
shows the traced value and the verdict but suggests nothing.
