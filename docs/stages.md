# Replication stages and the clean-room lock

A replication goes through stages, each scored on the same gates, and the gaps between the
scores are the finding: how far the paper alone gets you, what similar work by others adds, what the
authors' code adds, what only the authors could answer.

```
paper-only   built from the paper by someone who has never seen the authors' code
similar-work + what papers and public code by others say about the same gaps (never the paper's own code)
code         + the authors' published code (where its license and your rules allow)
authors      + the authors' answers, only for what the earlier stages couldn't settle
```

```bash
pawtrace add-paper smith2024                       # starts in paper-only (stages/current.yaml)
pawtrace guard --install                           # pre-commit guard for the lock and frozen files
# … intake, gaps, build, run, check: runs are stamped stage: paper-only
pawtrace stage freeze smith2024 --name first-pass  # commits stages/paper-only--first-pass.yaml, tags pawtrace/smith2024/paper-only/first-pass
git switch -c smith2024-similar pawtrace/smith2024/paper-only/first-pass
pawtrace stage open smith2024 --stage similar-work # nothing to look up? skip it: --stage code --reason "..."
pawtrace similar-work open smith2024               # before reading: locks you out of its paper-only stage
# … new ledger entries (stage: similar-work, hint: {link, license, relation}, revises: [...])
pawtrace stage freeze smith2024 --name sweep
git switch -c smith2024-code pawtrace/smith2024/similar-work/sweep
pawtrace stage open smith2024 --stage code         # builds on the similar-work snapshot
pawtrace code open smith2024                       # fetches the code outside the repo, records the exposure
# … new ledger entries (stage: code, revises: [...], contradicts_paper: "...") and new configs
pawtrace stage freeze smith2024 --name final
pawtrace stage report smith2024                    # paper-only/first-pass 12/20 → similar-work/sweep 14/20 → code/final 16/20, and what each changed
```

Importing runs made elsewhere (no `import:` mapping, or a `*.panel.json` file: PanelData JSON
whose `meta.seed` / `meta.config` / `meta.commit` fill the record; `--seed` overrides):

```bash
pawtrace import smith2024/fig2 runs/seed*.panel.json --config adopted                  # the headline's records
pawtrace import smith2024/fig2 low/seed*.panel.json --role sensitivity --label "low drive"  # beside it
```

`import` warns when a record lacks an output the panel declares (`outputs:`), when it names no
config, and when an adopted ledger entry's sensitivity reading still has no record. One file is
one record: importing it again under another config, role or label is refused.

- **Frozen is immutable.** A snapshot holds a hash of every spec item, ledger entry, author
  question (what was asked; answers can come later), panel gate config and run config, the
  commit and its score; its tag is on the commit that adds it. Once a later stage builds on it,
  `pawtrace lint` errors on any change to what it froze. Later stages add items and entries
  (`stage: code`) that point back with `revises:` and record disagreements with
  `contradicts_paper:`; new run configs get new names; the gates, the references they read, the seeds
  and `run.headline` never change between stages (snapshots from before pawtrace recorded references
  and seeds show as "not recorded").
  Snapshots of the stage that's still open can follow each other (a first pass, a best effort).
- **Similar work** is one short search, and every entry it adds says where the hint came from
  (`hint:` with the link, its license, and whether the source says it about the `same-model`, a
  `related-group` does it that way, or it's `our-inference`) and what it `revises`. A copy or port of the
  paper's own code is still `code`. A paper whose code stage is already frozen can still get it, two
  ways that every score tells apart: a **blind pass** from the paper-only snapshot by a context that has
  seen nothing later (`similar-work (blind, from paper-only)`), or a **late step** on the newest
  snapshot (`stage open --stage similar-work --late`, `similar-work (late, on top of code)`). Neither
  changes what was frozen. A panel the search didn't touch keeps the result below it, marked as carried.
- **Scores** are the required gates passed, summed over the paper's panels (a panel with no run
  in a stage still counts its gates), judged by re-checking the stage's latest run of each
  panel's default config on its first listed seed against the current gates (`freeze --config`
  / `--seed` pick others; `--unstamped-runs` counts runs from before stages existed, for a
  backfill). `stage report` reads every branch's snapshots through their tags. An import counts
  for the config it names (`import --config`); imports that name none (from before `--config`)
  count as they always did until the panel has a named import, then stop counting. A run counts only
  with the settings its config holds now: one made with `--set`, or before the config was edited, is
  left out and listed with why. If the only difference is keys your panel's code filled in itself, write them
  into the config and the run counts. Keys that can't change a result don't matter: `workers`, and what the
  panel lists in `run.neutral_keys: [threads, cache_dir]`. Imports whose settings differ or aren't in the
  file still count, with a warning. A panel that can't be read stays in the total and blocks a freeze.
- **Every view shows the run the score reads.** `status`, `panels`, `check`, `overlay` and the app pick
  the same run (or mean) as the stage score, not the newest one. A panel with only other runs (another
  config, seed or stage, changed settings) has no verdict; its newest run is named with why it isn't
  the score. Wiring checks and sensitivity readings are never picked. A saved verdict is marked until
  `pawtrace check` runs again when its gates were edited since, a reference they read changed, or
  pawtrace's own gate rules did (docs/design.md § Gate rules); a reference whose file isn't in this
  clone is named, not called changed.
- **A mean over seeds.** When the paper's numbers rest on several runs, list them all and say how
  they combine: `run.seeds: "0-15"` with `run.headline: mean` scores the mean over every listed
  seed (one record per seed; `freeze` refuses while any is missing), each series averaged and the
  gates judged on the mean. The snapshot records the seed set (seeds, record ids, a hash over
  their data, which lint checks against the records), how many seeds pass on their own, and the
  spread: mean, sd, min and max of every scalar metric and of every series up to 64 points.
  `--seed` still freezes one seed. Lint warns when a panel's seeds disagree with the ledger entry
  that says how many repeats there are (`run.seeds_from: <entry>`, else an adopted entry on one of
  the panel's items named like `*.repeats` / `*.seeds`), and when several seeds are listed without
  `run.headline`.
- **Side analyses** (a search, a diagnostic) are panels with `scored: false`: judged and listed in the
  report, not in the stage totals. Only a panel without required gates can be one.
- **Held panels** wait for a person: `pawtrace run` refuses a panel whose gates, references or settings rest
  on a figure value nobody has checked (`pawtrace review`). Until the check, a panel like that which never ran
  is outside the stage totals, and the score says so: `12/15 (2 panels held, 6 gates)`. It doesn't block a
  freeze, unless every scored panel is held or something else is wrong with its values. Once it has any run record (a wiring check too), or its values are checked, it counts like
  every other panel. Snapshots frozen before this keep the score they recorded.
- **Sensitivity readings** sit beside the headline, never in it:
  `pawtrace import <panel> files… --role sensitivity --label "input at half strength"`. Status, the
  app, seed-stats' config groups and stage scores skip them; `stage report` lists each label per
  snapshot, checked on the gates of the series it holds (a record of one scenario of a
  three-scenario panel is checked on that scenario's gates; the rest show as not checked), as a
  mean over its seeds when the panel's headline is a mean. A ledger entry that adopts a
  sensitivity check names it (`sensitivity: [{panel, label}]`), and `import` and `lint` warn
  while no record carries that label.
- **The lock.** `pawtrace code open` (or `pawtrace code declare` for code read some other way)
  records an exposure in `stages/exposures.yaml`, in the worktree's git folder, and for
  `$PAWTRACE_ACTOR` in pawtrace's state folder. While a branch is in `paper-only`, any of those
  makes `run`, `import`, `check`, `stage freeze` and `lint` refuse that paper, and the guard
  refuses commits to its files; deleting the record or `current.yaml` doesn't lift it (git
  history keeps it). `code open` refuses in `paper-only` and `similar-work`, and when the policy says `off-limits`,
  and a paper-only stage can't hold `source: authors-code` entries. Reading similar work
  (`pawtrace similar-work open` / `declare`) is a second kind of exposure with its own record
  (`stages/similar-work-exposures.yaml`): it locks that paper's paper-only stage and nothing else.
  The code locks the similar-work stage too. The hook lives in the hooks
  folder every worktree shares; it finds pawtrace through `$PAWTRACE_PYTHON`, the interpreter it
  was installed from, or `PATH`.
- **What it can't see:** code or similar work read without telling it until someone declares it, and an agent
  that moves to a fresh worktree without `$PAWTRACE_ACTOR` set. A harness closes that gap by
  setting `PAWTRACE_ACTOR` and refusing direct clones of the authors' URLs.

`pawtrace playbook replication` has the whole workflow.
