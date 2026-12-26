# Stage 6 — check: digitize, gate, overlay

**Goal:** every panel has digitized paper references, gates written as config from the
digitization **before results exist**, and verdicts on recorded runs.

## Digitize

1. Start from the extracted panel image when there is one: `pawtrace extract show
   <paper>` lists `papers/<paper>/source/figures/fig-<N><panel>.png` (per panel) and
   `fig-<N>.png` (whole figure), cropped from the PDF at `extract.dpi` (default 200;
   rerun `pawtrace extract run <paper> --dpi 400` for finer reading). Check the crop
   against the PDF — panel splitting is heuristic — and calibrate the axes on the crop,
   not on a screenshot. The crops stay local (`source/` is gitignored); the
   digitization is your own measurement and is committed with the panel.
2. Digitize the paper panel: `pawtrace digitize` (a local page, no model calls), or
   WebPlotDigitizer, Engauge, or a color-mask seed refined by hand. Record which image you
   digitized in the reference's `digitized_from` (the extraction id from
   `source/manifest.json` and the file name; a rerun at another `--dpi` gives a new id).
   Store it in a format pawtrace reads: `curves-json` (thin schema: `n` + full `xy`),
   `wpd-json`, `wpd-csv`, `engauge-csv`, or `table-csv` for bars/tables.
3. Add it under the panel's `references:` (`path`, `format`, `series`,
   `bin_near_duplicates: true` for hand-digitized curves with double passes). Mark
   `status: needs_redo` if the digitization is known to be off — lint and overlays
   flag it.
4. **Say where every reference's numbers came from** with `source:` — `source: text`,
   `table` or `caption` for numbers printed in the paper (including a value printed as a label
   inside a figure; no review needed), or, for values read off a plot's axes (curves, scatter,
   bars, box plots, histograms, heatmaps; traced or by eye),
   `source: {from: figure, figure: "Fig. 3B", method: digitize | by-eye, by: human | agent}`.
   A curves-json file saved by `pawtrace digitize` records this itself.
5. **Agents may draft a figure digitization; a person signs it off.** An agent's draft
   (`pawtrace digitize --agent`, or numbers read by eye, `method: by-eye, by: agent`)
   counts only after a person opens it over the figure with `pawtrace digitize --review
   <panel> <reference>` and finishes the review there (*Looks good*, or *Save, review done* after
   corrections). `pawtrace review` lists everything
   waiting, with that command; lint warns on each, and `prereg freeze` refuses to freeze
   gates that rest on one. Numbers edited after the person's save count as unchecked again.
   `pawtrace import` and `stage freeze` refuse too, and so does `pawtrace run`, except configs listed under `run.wiring_only`.
   `pawtrace digitize --draft` asks a model for the trace, when the person has set a draft command; it is
   an agent's draft like any other, and the page shows the person where to look first.
   Agents never finish a review themselves, and never write `by: human` (that says a
   person made the numbers). Reviewing a CSV reference writes `<name>.json` beside it: point
   the reference at that file (`path:`, `format: curves-json`, no `options:`), or it stays in
   the queue.
6. **Papers whose `rules.ai_tools` is `never` stay human-only:** a person digitizes their
   figures, agents don't open the figures or draft digitizations (`pawtrace digitize
   --agent` refuses them, and lint errors on agent-made values).
7. Never read levels off a PNG for a gate; gates read the digitization. If a gate's
   threshold was read off a figure anyway (an agent's by-eye reading before a
   digitization exists), record it on the gate: `source: {from: figure, figure: "Fig. 2C",
   method: by-eye, by: agent}`, plus `reference: <name>` (or `paper/panel:name`) when the
   reading comes from a reference's figure values, so that reference's review settles the
   gate too, or `digitization: <file>` for the file a person traces the figure into. Lint
   warns on a gate whose `why` says "by eye" and has no `source:`.

## Gate

1. Write `metrics:` from ops (`pawtrace gates` lists them): window means by real x,
   block (episode/trial) means, ratios, correlations, `value_at` a label for bars.
2. Write `gates:` with checks and **explicit tolerances**, each with a `why` naming the
   paper claim it tests. Prefer shape, ordering and ratios over absolute levels when
   units or seeds move levels.
3. Gates go in before the results they judge. Any later change (tolerance, window,
   new gate) gets a `history` entry with date and reason.
4. `pawtrace check <panel>` (the run the score reads), `--run <id>`, or `--all` for per-gate pass
   counts across runs/seeds. `--json` for agents.

## Overlay

`pawtrace overlay <panel>` draws the run with the digitized references on the same axes
and writes the next versioned PNG (`replication_vN.png`) — never overwrite an image.

## Done when

Gates evaluated on the adopted and paper-only configs; overlay written; every reference has
a `source:`; `pawtrace review` shows nothing waiting, or a person has the list; `pawtrace
status --write` regenerated.
