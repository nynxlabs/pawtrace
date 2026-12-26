# Figure values need a person's eyes

Numbers read off a plot (a position on its axes: curves, scatter, bars, box plots, histograms,
heatmaps), traced with a tool or read by eye, are easy to get slightly wrong, and a gate built on a wrong number
passes or fails for the wrong reason. So every value a gate compares against says where it
came from, and a figure value an agent made counts only after a person has checked it over
the figure. Agents may draft digitizations; a person signs them off.

```yaml
references:
  rates:   {path: …/rates.json, format: json-table, series: v, source: text}   # typed from the text: nothing to review
  curve:   {path: …/fig3.json, format: curves-json, series: paper,
            source: {from: figure, figure: "Fig. 3", method: by-eye, by: agent}}
gates:
  near_fig4b:                       # a threshold read off a figure, not a reference
    check: in_range
    value: peak_ratio
    lo: 0.5
    hi: 1.5
    why: "Fig. 4B: about 0.9 by eye …"
    source: {from: figure, figure: "Fig. 4B", method: by-eye, by: agent}
```

- **`source:`** on a reference, or on a gate whose thresholds were read off a figure: `text`,
  `table` or `caption` for numbers printed in the paper (a label printed inside a figure counts
  too; nothing to review), or `{from: figure, figure, method: digitize | by-eye, by: human |
  agent}` for values read off a plot's axes. Gates may add
  `reference: <name>` (or `paper/panel:name`) when the reading comes from a reference's
  figure values — that reference's review settles the gate too — or `digitization: <file>`
  for the curves-json file a person traces the figure into (default
  `papers/<paper>/digitization/<figure>.json`; a person's trace there counts too), and `read: N`
  for the number a by-eye reading gave (the guided check's suggestions start from it).
  `source:` isn't part of the gates hash.
- **the file wins:** a curves-json file saved by `pawtrace digitize` records who made it and
  whether a person reviewed it (`meta.review.reviewed_by: human`, with the review finished).
  A file whose numbers changed after that save counts as unchecked again.
- **states:** `text`, `human` (a person made it: a `pawtrace digitize` file of theirs, or
  `by: human` in the YAML, which only a person writes), `reviewed` (an agent made it, a person
  checked it), `pending`, `unknown` (a reference with no `source:`, or a gate whose `why`
  says "by eye" with no `source:`).
- **`pawtrace review`** lists every pending value, numbered, with the exact `pawtrace digitize`
  command that opens it over its figure (`--review <panel> <reference>` for a reference; a guided
  `--figure` check for a gate's thresholds), the gates that read it, and the `ai_tools: never`
  note; `--start N` opens entry N's guided check. It also lists figures a person has traced whose
  gates have no compare decision for that trace yet. `--by NAME` and `--open-cmd CMD` are copied into the commands, `--all` lists the
  settled values too, `--write` writes `REVIEW.md` (`paths.review`), and `--json` is the
  same list for scripts. The web UI's Figures page shows the same queue (`/api/review`).
- **runs, imports and stage freezes wait too:** `pawtrace run`, `import` and `stage freeze` refuse (exit 2, naming each value and pointing at
  `pawtrace review`) while the panel's gates, references, or config values rest on a pending
  or unknown value. Config values read off a figure go in `run.sources: {key: source}` and
  count only for configs that have the key. A wiring check still runs: configs listed in
  `run.wiring_only` record `wiring_only: true` and `verdict: not meaningful`, and status,
  seed-stats and final runs leave them out.
- **lint** warns on every pending or unknown value (and names the gates that read it);
  agent-made values on a paper whose `ai_tools` rule is `never` are errors.
  **`prereg freeze`** refuses while any gate rests on a pending or unknown value; `--force`
  doesn't override it.
