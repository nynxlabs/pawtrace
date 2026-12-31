# How scores are counted

A score like `12/20` means 12 of the 20 required gates passed, added up over a paper's panels. A gate is
one pass or fail check of a run against the paper's figure.

Everything that shows a panel's result reads the same run: `status`, `panels`, `check`, `overlay`, the app and
the [replication stages](stages.md). This page says which runs count, and why one might not.

## Which run counts

For each panel, the score uses the latest run in the current stage that has the panel's **default config**
and its **first listed seed**, checked again against the current gates. To score another one, use
`stage freeze --config` or `--seed`.

A panel with no run in a stage still counts its gates in the total. In a similar-work stage, a panel the
search didn't touch keeps the result from the stage below, marked as carried.

**Why a run might not count:**

- **It has another config, seed or stage.** If those are the only runs, the panel has no verdict. Its newest
  run is named, with why it isn't the score.
- **Its settings changed.** Runs made with `--set`, or before you edited the config, are left out and
  listed with the reason. Run it again.
- **Your code filled in extra settings by itself.** If that's the only difference, write those settings
  into the config, and the run counts.
- **It's a wiring check or a sensitivity reading.** Those are never the score.

Settings that can't change a result don't matter: `workers`, and anything the panel lists in
`run.neutral_keys: [threads, cache_dir]`.

**When a saved verdict is out of date,** it's marked until you run `pawtrace check` again. That happens
when the gates were edited, a reference they read changed, or pawtrace's own
[gate rules](design.md#gate-rules) did. If a reference's file isn't in your clone, it's named as missing,
not as changed.

A panel that can't be read stays in the total, and blocks a freeze.

## Averaging over seeds

When the paper's numbers rest on several runs, list all your seeds and score their mean:

```yaml
run:
  seeds: "0-15"
  headline: mean
```

Each series is averaged over the seeds, and the gates are checked on that average. You need one run per
seed, and `stage freeze` refuses while any is missing. To freeze a single seed anyway, use `--seed`.

The snapshot also keeps:

- which seeds and runs went in, with a hash of their data that `lint` checks
- how many seeds pass by themselves
- the spread (mean, sd, min and max) of every single-number metric, and of every series up to 64 points

`lint` warns when you list several seeds without `run.headline`. It also warns when your seeds disagree
with the ledger entry that says how many repeats there are. That entry is the one named in
`run.seeds_from: <entry>`, or else an adopted entry on one of the panel's items with a name like
`*.repeats` or `*.seeds`.

## Panels waiting for a person

Some panels rest on a number read off a plot that [nobody has checked yet](figure-review.md).
`pawtrace run` refuses those until someone does.

If such a panel has never run, it's **held**: left out of the total, and the score says so, like
`12/15 (2 panels held, 6 gates)`. Held panels don't block a freeze, unless every scored panel is held or
something else is wrong with their values.

Once the panel has any run, even a wiring check, or its values are checked, it counts like the others.
Snapshots frozen before this rule keep the score they recorded.

## Results beside the score

**Side analyses**, like a search or a diagnostic, are panels with `scored: false`. They're checked and
listed in the report, but not added to the total. Only a panel without required gates can be one.

**Sensitivity readings** vary something to see if the result holds, like a weaker input. Import them with a
label:

```bash
pawtrace import smith2024/fig2 low/seed*.panel.json --role sensitivity --label "low drive"
```

- `stage report` lists each label for each snapshot. Status, the app, seed-stats' config groups and stage
  scores skip them.
- A reading may cover only part of a panel, say one scenario of three. It's checked on the gates for that
  part, and the rest show as not checked.
- If the panel's score is a mean over seeds, the reading is averaged too.
- A ledger entry that adopts a sensitivity check names it with `sensitivity: [{panel, label}]`. `import` and
  `lint` warn while no run has that label.

## Importing runs made elsewhere

Ran it on another machine, or with your own scripts? Import the results:

```bash
pawtrace import smith2024/fig2 runs/seed*.panel.json --config adopted
```

A `*.panel.json` file holds the panel's data. Its `meta.seed`, `meta.config` and `meta.commit` fill in the run
record, and `--seed` overrides the seed. A panel with no `import:` mapping reads its files the same way.

- **Name the config** with `--config`, and the import counts for it. Older imports that name none
  count until the panel has one that does.
- **Settings are compared here too.** If they differ from the config, or the file doesn't list them, the
  import still counts, with a warning.
- **One file is one record.** Importing it again under another config, role or label is refused.
- **`import` warns** when a file lacks an output the panel declares (`outputs:`), when no config is named, and
  when an adopted ledger entry's sensitivity reading still has no run.

## Runs from before stages

Runs made before pawtrace had stages count in a paper's first stage. In a later stage they don't, unless you
freeze with `stage freeze --unstamped-runs`; the snapshot then records that it did.
