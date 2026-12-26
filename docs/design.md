# pawtrace design notes (v0.1)

This file records how v0.1 implements the core and which defaults were picked.

## Shape

- **A tool, not a harness** (oct 19 2026). People and agents *use* pawtrace; it
  never drives them: no model calls, no agent loop, no sessions, no provider config.
  (Figure drafts go through a command the person sets; see [AI drafts](#ai-drafts-dec-26-2026).)
  Agent-friendliness = `--json` on every command, deterministic output (generated files
  carry no timestamps), clear errors, and validators that say exactly what's missing.

- **Pipeline, not framework.** pawtrace owns plain files and a CLI. The only contract
  with project code is the panel function `fn(config: dict, seed: int) -> PanelData`
  (or `{series: values}`), named in the panel YAML as `run.entry`.
- **Projects** have one `pawtrace.yaml` (profile + module toggles + paths) and a
  `papers/<paper>/` folder per paper: `spec.yaml`, `ledger.yaml`, `panels/<id>.yaml`.
- **Panel data** is named series: numeric x for curves/scatter, string labels for
  bars and table rows. References (digitizations) and run outputs share the same type,
  so gates don't care which side a series comes from.

## Gates as config

A panel's `metrics:` build named values with **ops** (window means, stats, percentiles
and fractions by real x, head/tail means, block means per episode/trial, resample at
another series' x or onto an even grid, smoothing, progress from a start level toward an
end level and the first x reaching a level, within-block std, Pearson r, half-drop
crossing, relative error, value at a label, stats across several metrics, a
precondition guard, arithmetic — elementwise on series too). `gates:` test them with
**checks** (equals, less_than, at_least, at_most, in_range, rel_close, ratio_in_band,
at_least_fraction, abs_diff_at_most, ordered, label_order). Names resolve
as `run.<series>`, `ref.<reference>`, or a metric name. `pawtrace gates` lists them all.

Semantics worth knowing:

- Every check fails on NaN. A metric that raises fails the gates that depend on it, with
  the error in the report; the report itself never crashes.
- `block_means(..., min_count=N)` marks incomplete blocks missing (NaN). `slice_mean`, `max_abs` and
  `window_fraction` propagate missing entries.
- Two series compared entry by entry (`pearson`, `rel_err`) must have the same length and the same x
  or labels in the same order; otherwise the gate fails with an error (`resample` them first).
- `pearson` drops trailing missing entries (a shorter run) while at least `min_overlap` (default half)
  of the entries are left, and is undefined with less, or with interior gaps (broken data).
  `pearson_curves` is undefined when the shared x range covers less than `min_overlap` of the shorter
  curve (or of `lo`..`hi`), or holds fewer than 4 samples of either.
- Paper-side metrics never depend on how long our run was.
- `required: false` gates are reported but don't count toward the panel verdict.
- `gates_hash` covers metric + gate definitions but not `why`/`history` notes — the
  preregistration module freezes it. It says nothing about what pawtrace makes of those
  definitions: the gate rules' version does.

### Gate rules

`GATE_RULES` (`src/pawtrace/gates/library.py`) is the version of what the ops and checks mean. Every
saved check, stage snapshot and preregistration records it. A result from another version, or from
before it was recorded, still counts, but `status`, `panels`, the apps, `seed-stats`, `lint`,
`prereg check` and `stage report` say so: the same gates on the same data can now give another verdict.
`pawtrace check` judges a run again by the rules of now; a frozen score keeps its own.

Version 2 (dec 2026) replaced version 1, which was never recorded, so "not recorded" means version 1:

| op or check | version 1 | version 2 | why |
| --- | --- | --- | --- |
| `pearson`, `rel_err` | compared the first entries both had, whatever their x or labels | an error when lengths, x or labels differ | entry 5 of one curve isn't entry 5 of another on a different grid |
| `pearson` | any 4 leading entries were enough | undefined when less than `min_overlap` (half) of the entries are there | a run that stopped early could match on a sliver |
| `pearson_curves` | any overlap in x was enough | undefined below `min_overlap` of the shorter curve or of `lo`..`hi`, or with fewer than 4 samples of either in it | same |
| `resample` | held the end value past the curve's ends | missing there | the held value was never measured; `on_grid` still holds it |
| `on_grid` | a grid that misses the curve altogether was flat at its end value | all missing | nothing was compared |
| `window_fraction` | a missing sample counted as outside the threshold | undefined with any missing sample | missing data could pass an "at most" gate |
| `at_least_fraction` | took any reference value | fails unless `ref` > 0 | 70% of zero, or of a negative drop, is met by doing nothing |
| `required:` left blank | the gate didn't count | the gate counts | only `required: false` says otherwise |

## Defaults for the open questions (oct 19 2026)

| question | v0.1 default | notes |
| --- | --- | --- |
| spec/ledger format | YAML, with a generated markdown view (`pawtrace spec render --write` → `SPEC.md`) | |
| gate tolerances | explicit per gate | `evaluate(..., tolerance_hook=fn)` is the hook for the digitization-error module |
| run records | one JSON per run under gitignored `runs/<paper>/<panel>/`, id `<commit12>-<confighash8>-s<seed>` (+`+d<diff8>` when dirty) | imported artifacts: `imp-<sha12>` of the file; re-checks append to `checks` |

## Lessons from earlier replications, as implemented

| lesson | v0.1 |
| --- | --- |
| details found months late (e.g. hidden-layer count) | intake lists every detail with its section; lint warns on stated items without a section; build playbook asks for spec tests from day 1 |
| code-use policy decided mid-project | `policy:` is required in `spec.yaml`; lint errors without it and when an adopted entry violates `authors_code.use` or cites an `off_limits` source |
| deviation adopted to pass gates, later dropped | lint errors on an adopted deviation without `tested_on` (fresh seeds/runs) |
| gates tightened after results | each gate has `why`, `added`, `history`; `gates_hash` recorded with every check |
| hand-coded per-paper gate files | shared op/check library; gates are config |
| no text-only baseline | panel lint warns without a `paper_only` config |
| stale README counts, `.bak` files | `pawtrace status` is generated; run records append, never copy |

## Paper rights and extraction (oct 25 2026)

We added paper rights at intake (core, lint-checked): each paper's `spec.yaml`
has a `rights:` block (license, copy, open version, access, access terms, rules,
permissions). The `extract` module (optional, group `intake`) pulls text, equations and
figures from the PDF into a self-ignoring `papers/<paper>/source/` folder and seeds
candidate items for review.

| question | default | why |
| --- | --- | --- |
| where paper content may go | nothing from the paper (PDF, full text, extracted text and equations, figure crops) is committed or published unless its license (CC BY, CC0, public domain) or a recorded permission allows it; short quotes with section citations in `spec.yaml` are fine | copyright; the spec has to stay publishable without the paper |
| rights in the core, extraction as a module | the `rights:` block is required and lint-checked for every paper; extraction is optional | every paper needs the rights question answered, even without extraction |
| PDF library | PDFium (pypdfium2, Apache-2.0 / BSD-3-Clause), not PyMuPDF | PyMuPDF is AGPL-3.0; pawtrace is Apache-2.0 |
| higher-quality extraction | a user-run `command` backend, not a bundled dependency or a built-in model client | marker is GPL-3.0 code with restricted model weights and MinerU is AGPL-3.0; pawtrace makes no model calls ("a tool, not a harness"), so it never imports them or holds model config, and needs no GPU or network |
| where extracted files go | `papers/<paper>/source/`, with its own `.gitignore` (`*`); `init` also ignores `papers/*/source/` | restricted content can't be committed by accident |
| status of extracted items | `candidate`, never auto-stated; `extracted:` records the extraction id, page and image | a person reviews each item before it counts as the paper's stated detail |
| AI tools | published papers read for research may go to AI tools subject to the access license's text-mining and AI terms and the tool's data-training terms; `never` when the access terms forbid AI tools in general (IEEE Xplore's do), since `local-only` doesn't satisfy them; manuscripts under review never | the access terms decide, not the project |

Guards: extraction refuses without a `rights:` block, refuses an `--out` folder that git
doesn't ignore when the paper may not be redistributed, and refuses a command backend
when `ai_tools: never` unless `--confirm-no-ai` is passed. Lint errors when restricted
content (anything under `papers/<paper>/source/`, or any PDF in the paper folder) is
tracked or not ignored by git.

## Seed stats, preregistration, panel claims, author questions (nov 5 2026)

Four modules that need no compute: they read run records, the panel YAML and the ledger.

| question | default | why |
| --- | --- | --- |
| seed-stats: which check counts | each record's latest stored check, only when its `gates_hash` is the panel's current one; nothing is re-run or re-checked | stale verdicts from older gates must not mix into a rate; `check --all` refreshes them, `--any-gates` opts in |
| seed-stats: which runs count | those whose settings are their config's now, as in a stage score (the frozen config's with `--final`); the rest are listed under `changed` with why | a `--set` run or one from before an edit is another config under the same name |
| seed-stats: one seed, several records | the newest record per seed counts, older ones are listed as superseded | a rerun must not count twice |
| seed-stats: grouping | per `config_name` (imports without one: `(imported)`; sensitivity records: `sensitivity: <label>`); warnings when a group mixes commits, config hashes or gate versions | `paper_only` and `adopted` rates are different claims |
| seed-stats: interval | Wilson score, 95% by default, pure Python (`statistics.NormalDist`) | behaves at k = 0 and k = n, unlike the normal approximation; no scipy |
| seed-stats: guidance | the half-width now, and seeds needed for `--target-halfwidth` at the observed rate | the module summary's "seed-count guidance", without a power analysis |
| preregistration: what's frozen | gate config + `gates_hash`, the run config + `config_hash`, the adopted deviations + their hash, reserved seeds, git commit; since dec 2026 also the resolved references (hashed), `run.seeds`, headline and default config | the design said "gates + deviation list"; the config and seeds are what the final runs use, so they're frozen too |
| preregistration: where | `papers/<paper>/prereg/<panel>.yaml`, written by the tool (a hash check catches hand edits), meant to be committed | a plain, diffable record next to the panel |
| preregistration: re-freezing | needs `--reason`; the old freeze moves to `history` | gate changes after the freeze stay on the record |
| preregistration: fresh seeds | `freeze` refuses seeds already in run records or a ledger `tested_on` (`--force` overrides and is recorded) | a final seed must not have been seen during development |
| preregistration: final runs | records with `source: run`, a reserved seed, first run after `frozen_at` (a rerun keeps its first date), with the frozen config hash | imports can't prove when they ran, so they only warn |
| preregistration: side configs | `freeze --side NAME=SEEDS` stores the settings, their hash and the seeds of each comparison the plan names; `check` accepts exactly those runs (matched on settings, not on the name) and lists them apart | plans often run another reading on the same seeds; with one config per freeze, each such run read as a spent seed, and real errors got lost among them |
| preregistration: side configs and the score | `replication.headline_runs`, which picks the runs for every score and view, leaves them out by name and by settings; a side config set as the scored config leaves the panel without a score, and `stage freeze` refuses. This holds with the module off, too, and after a new freeze that no longer names it; only freezing it as the main config makes it count | a comparison that could become the result after it's seen is what a preregistration is there to prevent |
| preregistration: side configs named later | `add-side` appends to `prereg/side/<panel>.yaml` with the time, a reason, the runs already there and a hash; the freeze is never rewritten. Late = the config had already run on those seeds, or on any seed since the freeze (by the records' dates, or noted when it was added): a warning, not an error, and it stays | rewriting the freeze would hide that it wasn't planned; an error would leave no honest way to clear a run that only the written plan named |
| preregistration: lint | with the module on, `pawtrace lint` includes `prereg check` | one command shows everything that's wrong |
| panel-claims: where | `paths.claims` if set; else `<git common dir>/pawtrace-claims/<project path>/`; else (outside git, or the repo ignores the project folder) `.pawtrace-claims/` | parallel agents usually work in separate worktrees of one repo; the common dir is the one place they all share, and claims (coordination state) stay out of commits. A repo that ignores the project doesn't version it and its other worktrees don't have it, so it isn't the project's repo (same rule for run provenance and `tree:` bounds) |
| `tree:` bounds | an entry is a folder or a list of folders (the first that's there and in bounds wins, so one config serves a project kept in its checkout's worktrees and linked in from elsewhere in the main one); a folder in the project's repo (or the repo around it, when the project is its own repo nested in another); also a folder in a git work tree whose top holds a symlink to the project (a code checkout that links in a project kept elsewhere, e.g. `.pawtrace` → a notes folder) | a typo or a borrowed config can't put a home folder in the app; a checkout that links to the project chose to belong with it |
| panel-claims: concurrency | publish with `os.link` from a complete temp file (atomic, fails if the claim exists); expired claims are broken under an `O_EXCL` `.break` guard | no half-written files, exactly one winner |
| panel-claims: liveness | an expiry time only (default 4h, `--ttl`, or `never`); the holder renews by claiming again | no process watching ("a tool, not a harness") |
| author-questions: statuses | `open`, `answered-by-us`, `asked`, `answered`; the old `sent` still reads as `asked` | the brief's four states; existing ledgers keep working |
| author-questions: core vs module | id / status / item checks run in every lint (the ledger is core); `why`, dates, answers and panel checks only with the module on | a broken ledger is always an error; the stricter template rules are opt-in |
| author-questions: output | send-ready markdown grouped by paper, then by panel; open questions by default; `--write` → `QUESTIONS.md` (generated, deterministic) | a template over the ledger, no generated prose; the content policy (e.g. parameters only) is the user's |
| author-questions: SPEC.md | its `## author questions` section uses the same per-question renderer with every status | one rendering, not two that drift |

Deferred: status-page columns for pass rates or claims (paper-tables and site-pages will
read these modules); a `claims prune`; per-question send logs beyond `asked` / `to`.

## Figure values need a person's eyes (dec 7 2026)

Agents may draft figure digitizations; a person signs each one off before gates rest on it.

| question | default | why |
| --- | --- | --- |
| where provenance lives | `source:` on each reference, and on gates whose thresholds were read off a figure | the YAML says where numbers came from; `source:` was already a gate meta key, so it's outside the gates hash and the check arguments |
| what counts as a person's check | only the tool's own record: `meta.digitization.by: human` or `meta.review.reviewed_by: human` with the review finished, from `pawtrace digitize` | the YAML records origin; the review of an agent's value comes from the file a person saved over the figure, never from a YAML flag. `by: human` in the YAML declares a person made the value (a reading typed in by them, another digitizer's export); only a person writes it, and the panel template leaves `source:` blank so nothing defaults to it |
| a review of a CSV reference | the review lands in `<name>.json` beside it; the queue keeps the item and names that file until the panel points at it | the panel still reads the unchecked numbers until then |
| edits after the check | `meta.digitization.series_sha256` at every save; a mismatch counts as unchecked | a hand edit after a person's review must not inherit it |
| agent drafts | `pawtrace digitize --agent` writes `by: agent` / `reviewed_by: agent` | the page can't tell who clicks; the flag keeps drafts honest |
| what needs review | values read off a plot's axes (curves, scatter, bars, box plots, histograms, heatmaps), traced or by eye | a reading off axes is where the errors come from; numbers printed in the text, tables or captions are checked against the paper at intake |
| printed numbers | `source: text | table | caption` (a label printed inside a figure counts as printed), nothing to review | intake already checks them against the paper |
| by-eye gate thresholds | `source: {from: figure, method: by-eye, by: agent}`, settled by `reference:` (that reference's review) or `digitization:` (a person's trace of the figure) | thresholds stay unchanged; the trace is there to compare them against |
| unmarked references, "by eye" in a gate's why | `unknown`: lint warns, freeze refuses | can't tell a typed number from a figure reading |
| runs | `pawtrace run` refuses (exit 2) unless the config is in `run.wiring_only`; wiring records say `verdict: not meaningful` and drop out of status, seed-stats and final runs | a run whose gates lean on an unchecked reading produces a verdict nobody should cite; a wiring check still has to work. The list lives in the panel YAML, not a CLI flag, so it shows in review and in git |
| config values | `run.sources: {key: source}`, checked only for configs that have the key | a parameter read off a figure is as unchecked as a threshold |
| enforcement | lint warns; `prereg freeze` refuses (no override); `ai_tools: never` + an agent-made value is a lint error, and `digitize --agent` refuses those papers | a warning while working, a hard stop at the point results get judged |

### AI drafts (dec 26 2026)

A model may trace a figure first so a person has less to click. The person still reviews every plot.

| question | default | why |
| --- | --- | --- |
| who calls the model | a command the person sets (`--draft-cmd`, `$PAWTRACE_DRAFT_CMD`): request in on stdin, answer out on stdout. None set: no drafting, and the page doesn't mention it | pawtrace stays a tool: no model calls, no provider, model or key in the package. Unsetting one variable switches it off |
| where the command may come from | the command line or the environment, never `pawtrace.yaml` or a panel | opening someone's project mustn't run their command, or send figures anywhere |
| a ready-made command | none in the repo, only the request and answer format (`digitize/draft.py`) | which model to use is each person's own choice, and the repo stays free of any provider's name and settings |
| which figures | only a known paper with `ai_tools: allowed`; `local-only` with a command declared local. Asked before the image is opened, and again at every request | unset already counts as `never` for lint and intake; sending can't be undone, so no paper and no spec count as `never` here too |
| what the model is told | built from an allow-list: tick values, scale, axis labels, series name, kind, description, bar labels | a reading nudged toward the gate would make the gate pass itself. A gate or an earlier reading has no way into the prompt |
| pixels or data values | pixels, for the ticks and the points | the person checks clicks on the figure, and can move an axis click without redoing the points |
| review state | the existing record: `by: agent` plus `meta.digitization.draft`, and `meta.review` when a person marks it. `pending` until then, whatever the YAML says | every place that refuses an unchecked value already refuses this one |
| a figure with drafted and hand-placed series | the whole file is a draft until reviewed; the label stays even if the draft is undone | one sign-off per file; erring towards one tick too many |
| finishing the review | one button that says what it does: *Looks good* while the trace is exactly the agent's, *Save, review done* once it isn't. Blocked while a flagged spot is unopened; hidden series are named | a separate tick is easy to forget, and "accepted as it was" and "corrected" are different facts about a trace, so the file records which |
| what counts as a change | points, axes and series compared with the agent's version, on the page and again on the server; not a count of edits | undo, or putting a point back, really is unchanged; a colour or the view isn't data |
| edits over several sessions | each point keeps its id from the agent's version (`meta.was`), which stays in `meta.history` | a trace corrected yesterday and opened today isn't "unchanged" |
| Ctrl+S | saves edits as an unreviewed trace, never finishes a review; nothing new, nothing written | people press it by habit; a sign-off has to be meant |
| an agent signing off | `--draft` never opens a page; an `--agent` session's tick is recorded as the agent's | as before, the tool can't see who clicks: an agent that opens the page as a person isn't stopped, only told not to |
| two drafts that agree | no such check | two runs have missed the same stretch of a curve in the same way: agreement says nothing |
| the checks | the figure's pixels only (tick marks; the line's colour under the trace), run on the server from the page's state | one set of code for the command, the page and the tests; numpy and Pillow, no new dependency |
| no flags | never worded as a pass; checks that couldn't run, and the share of a trace they couldn't see, are listed | the reviewer must not skip a plot because it's quiet |

## Checkpoints for long runs (dec 10 2026)

A stopped 13 h job that kept its state only in RAM had to start over; checkpoints became part
of pawtrace. Full contract: `checkpoints.md`.

| question | default | why |
| --- | --- | --- |
| who decides what's in a checkpoint | the panel (files in a staging folder; `Checkpointable` for its pieces) | pawtrace can't know a model's state; it owns the bookkeeping, never the content |
| how a panel finds its store | `checkpoint.for_run()`: `PAWTRACE_CHECKPOINTS` from `pawtrace run`, else the panel's own default folder | the contract stays `fn(config, seed)`; the environment reaches child processes too |
| where | `runs/<paper>/<panel>/checkpoints/<config hash>-s<seed>/<lane>/` | per run, beside its records, gitignored; not under the commit, so a resume survives an unrelated restart |
| atomic | staging folder, sha256 manifest, fsync, rename | a kill at any instant leaves a whole checkpoint or none; a corrupt one is skipped for the one before |
| how many | the newest 3 (`keep`) | a bad newest one still leaves a good one; disk stays bounded |
| how often | every 10 min of wall time (`every_s`), or every N steps | the work lost to a stop is bounded in time, whatever a step costs |
| validity | a lane `key` (settings, seed, code); a mismatch raises `KeyMismatch` | resuming under other code or settings would mix two runs in one result |
| resume across code changes | refused unless `--resume-stale`, then noted in the record; source files are hashed, so code git doesn't track counts | provenance stays honest: the record says the run spans two versions of the code |
| after the run | deleted (`--keep-checkpoints` keeps them); the record keeps ids, steps, sizes, times | checkpoints are a means; the record is the evidence |
| proof | `pawtrace resume-check`: straight vs SIGKILLed-and-resumed, identical by default | a resume that drifts is worse than none; the check is cheap on a short run |
| concurrency | one process per lane (file lock); journal lines with `O_APPEND` | parallel jobs share a store; a resume can't race a run that's still going |

## Replication stages and the clean-room lock (dec 9 2026)

Each replication goes paper-only → code → authors (since dec 23, paper-only → similar-work → code →
authors, below), scored separately; the gaps between the
scores are what a reproducibility study reports. An agent told to read a paper's code while its
paper-only work was still open cloned the code within two minutes, so the lock is a check in the
tool, not a rule in a doc.

| question | default | why |
| --- | --- | --- |
| name | "replication stages" (`pawtrace stage`, `replication.py`); the workflow's intake … audit keep "stages" in the TUI | the two cut across each other: a paper-only stage goes through the whole workflow |
| where the stage lives | `papers/<paper>/stages/current.yaml`, per branch; written by `stage start` / `stage open` (and `add-paper`) | a branch is one line of work; parallel paper-only and code branches each know their stage |
| freeze | a snapshot file with hashes of every item, entry, question core (id, question, why, items, panels) and panel (gates hash, config hashes), the content commit and the score; the tool commits only that file and tags the commit `pawtrace/<paper>/<stage>/<name>`; the record carries its own hash | the tag makes it findable from every branch and the hash makes a hand edit visible |
| what's immutable | everything in the snapshots the current stage builds on (`base:` and its bases), checked by lint and the guard; the stage still open can be snapshotted again (first pass, best effort) | later stages must leave the measurement alone; the open stage is still work in progress |
| later changes | new items and entries with `stage:`, `revises: [<entry>]` back to a frozen entry, `contradicts_paper: "<both sides>"`; new config names | the report can then say what each stage closed and where the code and paper disagree |
| gates across stages | never change once frozen (lint error) | scores compare only under the same gates |
| scores | required gates passed, summed over panels; each panel's latest run of its scored config in the stage, re-checked on the current gates; a panel with no run counts its gates as not passed; runs from before stages existed belong to the first stage of a branch | a constant denominator, and the same judge for every stage |
| run records | stamped `stage` / `stage_base` when recorded | a record knows what information produced it |
| which records a score reads | no wiring checks, no `role: sensitivity`; a run of the scored config, an import naming it (`import --config`), or an unnamed import while the panel has no named import | an extra import on the scored seed (a variant, a rerun, a sensitivity run) must not quietly become the headline; unnamed imports keep counting so frozen snapshots re-score the same |
| a run's settings | a run counts when its config, minus the keys that can't change a result (`workers`, `run.neutral_keys`), equals the panel's config of that name now; the others are listed under `skipped_runs`. An import only gets a warning | matching on the name let a `--set` run, or one from before an edit, replace the real result. Naming neutral keys in the panel keeps that choice in review; imports often can't say what they ran with |
| settings a record has and the config doesn't | left out like any other difference; the reason says to add them to the panel's config, and then the run counts. When the config is frozen, rerun instead | until dec 2026 a panel function that filled in defaults changed the record's config too, so such records exist. Accepting them would also accept `--set` of a key the config doesn't list, and runs from before a setting was deleted: the record looks the same. New records keep only what the function was given |
| what a snapshot was judged by | per panel `inputs`: a hash of each resolved reference, the seeds, headline, default config and neutral keys. A later stage can't change the references gates read, the seeds or the headline (lint error); another default config or an overlay-only reference warns; in the stage still open everything only warns | the same gates over another reference are other gates. Old snapshots say "not recorded": nothing is known to be wrong with them |
| a saved check's references | each check keeps the hashes of the references its gates read; a verdict against another one is marked (`references_changed`) in `status`, `panels` and the apps until `pawtrace check`, and left out of seed-stats | a corrected reference left the old PASS standing |
| a reference that isn't here | no file in this clone, or a `${var}` nobody set: a warning ("can't be read here, so nothing says whether it changed"), kept apart from "changed". It blocks no commit, nor the freeze of a paper for a panel that never ran (listed under `inputs: unreadable`); a panel with runs, or a carried result, still blocks the freeze. A file git once had is deleted, and that is a change | restricted references stay out of git, so other clones lack them; deleting a committed one must not lift the lock |
| seeds | `run.headline: first-seed` (default) scores `run.seeds[0]`; `mean` scores the mean over every listed seed (series averaged, gates on the mean; freeze refuses a partial set) and freezes the seed set (ids + a hash over their data, checked by lint), seeds passing alone and the spread | a paper number from many runs is a mean; one seed of sixteen read as the headline was a real bookkeeping error. A mean rather than a pass rate: pass rates are seed-stats' job |
| sensitivity readings | `role: sensitivity` + `label` on records; listed per label beside the headline, checked only on the gates of the series they hold (`skipped:` for the rest); a ledger entry adopting one names it (`sensitivity: [{panel, label}]`) | a check that varies something is evidence about the headline, not a competitor for it, and often covers one scenario of a panel |
| side analyses | `scored: false` on a panel without required gates (lint refuses it otherwise, and the score ignores it): judged and listed, not in the stage totals; the score says how many (`side_panels`) | a search or a diagnostic that rebuilds nothing in the paper shouldn't change "panels passed", and a failing required gate must not be able to leave the score |
| held panels | a panel `pawtrace run` refuses for an unchecked figure value, with no run record now, in this branch's git history or in a snapshot, is outside the totals; `held_panels` and `held_gates` are shown beside every score. Waiting doesn't block a freeze; a missing `source:` or an agent's reading on an `ai_tools: never` paper still does, and so does a score with every panel held. A reference with no `source:` doesn't hold a panel | counting gates nobody may run yet as failed made a finished stage look worse than it was (12/21 for 12/15). Holding only what never ran, and always showing the count, keeps a bad result from leaving the score. Any record ends it, wiring checks included: a panel that was tried has been seen |
| skipping / deferring | `stage open --reason` records `skipped:`; `stage start --stage code --reason` records `deferred:` | no code → paper-only then authors; a model that *is* the authors' code starts at code |
| exposure | `code open` (fetches into `$PAWTRACE_CODE_DIR`, outside the repo) or `code declare`; recorded in tracked `exposures.yaml` (append-only), the worktree's git dir, and `$PAWTRACE_STATE_DIR` per `$PAWTRACE_ACTOR` | tracked: every descendant branch carries it and history keeps it; the git-dir marker covers the time before a commit; the actor marker follows an agent across worktrees |
| what the lock refuses | in `paper-only` with any exposure: `run`, `import`, `check` (saving), `stage freeze`, `stage start`, lint (error), commits through `guard --install`; `code open` refuses in `paper-only` and for `off-limits` code | every way paper-only results get recorded or committed |
| what it can't see | code read without telling pawtrace; an agent with no `PAWTRACE_ACTOR` moving to a fresh worktree | a tool can only lock what it's told; the harness has to refuse direct clones |

## The similar-work stage (dec 23 2026)

Other people's papers and code often state what a paper leaves out. Looking them up during the
paper-only stage would blur what the paper alone gives; during the code stage, what the code adds. So
the search is a stage of its own between the two, sealed off from both.

| question | default | why |
| --- | --- | --- |
| name | `similar-work` | says what's read, not how good it is. "Related work" is a section of the paper itself, "literature" leaves out code, "hints" doesn't say from where |
| place | after paper-only, before code | it's what anyone could find without the authors' code; after the code, nobody can say what they'd have found |
| paper-only or similar work | what the paper itself points to for a value or method is paper-only (`cited-work`); anything found by searching is similar work | a reader of the paper would follow "as in [12]"; a search is new information |
| similar work or code | the paper's own code, or a copy, fork or port of it, is code: the stage refuses `source: authors-code`, and a hint linking `policy.authors_code.url` | the code stage has to stay "what the authors' code adds". A fork under another URL is for a person to spot |
| exposure | its own kind, per paper, in its own files (`similar-work-exposures.yaml`, a marker in the worktree's git dir, one per `PAWTRACE_ACTOR`) rather than a `kind:` in `exposures.yaml` | an older pawtrace, or a hook that finds one, reads every row of `exposures.yaml` as "read the authors' code"; a separate file can't be misread |
| what it locks | that paper's paper-only stage, the same refusals as the code lock | the two stages before the code are each measured without what comes after |
| the authors' code | locks the similar-work stage too, and `code open` refuses there; a late step on top of a code snapshot is the exception | otherwise the similar-work score could hold what the code gave |
| entries | every new entry has `hint: {link, license, relation}`, relation `same-model`, `related-group` or `our-inference`, and `revises` (`[]` allowed) when an earlier entry is on the same item; lint errors, so freeze refuses | the report can then say how strong each hint was; a missing field found a month later can't be filled honestly |
| no reading on record | an error once the stage has entries, and freeze refuses | entries without a recorded reading mean the lock doesn't know |
| panels it didn't rerun | keep the base snapshot's result, marked `carried`, while the gates and the scored config are unchanged; only in this stage. A snapshot frozen with `--config` or `--seed` hands them on | a search usually touches a panel or two, and scoring the rest 0 would read as a collapse. The other stages keep their rule, so no existing score moves |
| skipping | `stage open --stage code --reason`; a search that added nothing is a skip too, from the similar-work branch, and the next stage builds on what it built on | a stage that changed nothing isn't a result of its own |
| already past it, someone unspoiled | a blind pass: the normal stage from the paper-only tag, marked `blind` when a later stage is open or frozen on any branch, asked at the open and again at the freeze | the lock already judges the context (branch, worktree, actor), and a branch from the paper-only tag doesn't carry the later `exposures.yaml`; nothing had to be loosened |
| who may do a blind pass | needs `PAWTRACE_ACTOR`, and refuses one who opened or froze a later stage, or is listed in the readings its branch recorded | the claim is about a person or agent, so it needs a name, checked against the shared record and not only this machine's markers |
| what a blind branch shows | `stage report` is refused there, `stage status` and the app leave the later stages out; read them from another checkout | the report prints every branch's findings, and a score is a hint too |
| already past it, nobody unspoiled | a late step: `--late`, on the newest snapshot (every branch's tags count), shown as `late, on top of code` | its gain is measured on top of the code, so it mustn't sit where the paper's own gain goes |
| order in the report | a blind pass sits before code, a late step right after what it builds on | the row reads as "what was known by then" |
| existing projects | nothing to migrate: no new field in an old file, no warning that the stage is missing; opening code from paper-only now needs `--reason` | frozen hashes, tags and scores have to stay as they were |
| what it can't see | a brief that gives the answer away, a checkout with a later ledger in reach, a source nobody declared | a checklist in the playbook; no tool can check a conversation |

## Run resources (dec 20 2026)

A panel can say what one run needs from the machine, so a job runner can schedule it. pawtrace
documents, validates and prints the declaration; it never acts on it.

| question | default | why |
| --- | --- | --- |
| where it lives | `run.resources: {mem_bound, gpu, cpu_threads, ram_gb}` in the panel YAML, every key optional | the declaration is reviewed in git with the panel, like `run.wiring_only` |
| what pawtrace does with it | lint errors on unknown keys and bad values; `pawtrace resources [PANEL ...]` prints it (`--json` for a runner); no scheduling, no env changes, no limits on a run | pawtrace is a tool, not a harness: the runner decides, and pawtrace only says what the run needs |
| shapes | `mem_bound`: `true` → 1, `false` → 0, an int >= 0, or `"all"` (every share the runner has); `gpu`: `true`/`false` → 1/0 or an int >= 0; `cpu_threads`: int >= 1; `ram_gb`: number > 0. Bools are rejected for the counts | one number per share so a runner can add them up; a bool is not a thread count |
| undeclared | JSON `"resources": null` and `"declared": false`; text says `(not declared)` | nothing is known, so the runner picks its own default. A missing number must not read as zero |
| run records | resources are not stamped into run records and don't enter the config hash | they describe the machine, not the result; changing them doesn't change a verdict |

## The overview and tasks (dec 23 2026)

The overview answers two questions at a glance: how far is each replication, and who is each one
waiting on. It stores nothing of its own (`board.py`); tasks are plain files (`tasks.py`).

| question | default | why |
| --- | --- | --- |
| which branches | every local and fetched branch, every `pawtrace/` tag and every worktree | work lives on branches for weeks; a page that read one checkout called a finished replication "no run" and missed a paper altogether |
| what "frozen" means | a snapshot file held by a `pawtrace/<paper>/…` tag whose hash still matches | a snapshot whose tag was removed, or whose content was edited, isn't a freeze. A tag set by hand without a snapshot shows its score as not frozen; `stage freeze --unstamped-runs` can make it a real one |
| which snapshot counts when a stage has several | the furthest stage's newest, then what it builds on (`base`), back to the start; a stage outside that chain shows its newest | the scores in one row then belong to one line of work. Never the best score: that rewards trying often. The others are listed with it |
| which branch counts for unfrozen work | the checkout being shown if it has the paper in that stage; else the branch that has run the most of its panels, then the one changed last | "changed last" alone lets a side branch about one panel speak for the paper |
| the run a panel is shown by | the one its stage score reads (`pawtrace.shown`), everywhere; other runs are named with why they don't count, never as a verdict | two rules for one question gave two answers |
| old verdicts | the run each panel is shown by is judged again in memory; a different result is named, and becomes a computed task | a `gates_hash` alone can't tell: the reference files and pawtrace's own code change results too |
| a task's file | one per task, `papers/<paper>/tasks/<id>.yaml`, the id with a random end | two people adding tasks to one paper never touch the same file. One list per paper would conflict on nearly every merge |
| the same task on several branches | the highest `rev` wins; finished tasks stay as `status: done` | a deleted file would come back from any older branch. Two copies changed apart at the same `rev` are both shown until one is changed again |
| two changes at once on one machine | read, change one field and write under a lock shared by the clone's worktrees; the page sends the `rev` it showed and is refused when it moved on. Every change keeps what it replaced (`history`) | nobody's words disappear without a trace |
| who gets a task | a new one is open; people `take` open ones and `release` their own; nobody assigns one to someone else. Only its owner edits it or marks it done | work people chose gets done, and nobody finds their name on something they never agreed to |
| an owner who went quiet | the page shows how long a taken task sat untouched; after 14 days anyone may `release` it, and the history says who did. Taking your own again resets that | a task can't be held forever, and nobody takes it from someone who is still on it |
| how firm that is | a convention, not a lock: without accounts a name is what someone typed, and the files can be edited by hand. Git history and review show who changed what | a lock we can't enforce would only look safe |
| authors and running jobs | what a task waits on (`waits_on: authors` / `job`), never its owner | nobody can take the authors' part, and a job doesn't answer |
| agents | take tasks for the person they work for: that name as owner, the agent beside it (`--agent`) | a person answers for the work, and it stays visible that an agent wrote it |
| reaching an owner | a contact card per person, `people/<name>.yaml`: GitHub, Discord and https links, written by that person, all optional, with no field for an email or a phone number. The page also offers a ready message naming the task | opt-in, and one file each so two people never conflict. Cards are as public as the repo they're in |
| computed tasks | plots waiting for a person, traced plots to compare, unread candidates, gaps (not those a branch's ledger fills), out-of-date verdicts. Only who has one is stored | they go away when the records say so, so nobody has to tick them off |
| "maybe old" | a task whose paper's records were committed, or changed on disk, after the task was last changed or committed. Markdown notes don't count | a hint to look, not a verdict |
| up for grabs | open tasks nobody has, across papers: what blocks something first, then what people wrote, then computed ones. One that waits on another open task isn't in it | there's something to take without reading every row |
| done recently | the last 30 days: tasks finished or taken, freezes, figures a person traced or checked, with the name each file gives. What one person did on one paper with pauses under an hour is one line. A name git gives is shown as the contact card's when the login matches | from what the files already say; edits, commits and single runs would drown it |
| a score that moved | only from one freeze of a stage to the next: both scores were recorded then | an unfrozen score's past isn't stored. Showing it would take re-judging old records with the gates of their time, or writing each judged score down as it changes |
| tasks and claims | separate: a claim says "I'm on this panel right now", expires, and stays in the clone; a task says "this needs doing", lasts, and travels with the project. They share the lock folder and the default name, and the overview shows live claims beside the tasks | one file meaning both would expire work nobody had finished, or leave claims lying around |
| color | none: filled, half, striped and dashed; line styles and grey levels on overlays | it reads the same in print, on any theme and for color-blind readers. The digitize page keeps its colors: marks have to stand out from the figure under them, and series from each other |

### Several people

**Now.** Several pages on one server update from its change stream within a second or two, whichever
page, CLI call or branch made the change. Each `pawtrace serve` has one name (`by`), so everyone on that
server is "you" as that person; people normally run their own. Between machines, tasks travel by git
like everything else.

**The same page on versions.** git and its host stay the way work is shared; pawtrace only shows where a
copy stands (`versions.py`): its branch against the shared repo's main, each repo of the project by
itself, and the running pawtrace against the project's pin.

| question | default | why |
| --- | --- | --- |
| compared with | the remote whose address is `shared` in the project config, whatever it's called; without one: `upstream`, the remote the branch follows, `origin`, or the only one | a fork's own main says nothing about the project. When `shared` is set and no remote points there, it says so instead of comparing with the fork |
| fetching | only on "check now" or `pawtrace versions --fetch`; the page always says how old its answer is | a page that fetches by itself uses people's network and keys without asking |
| being behind | the exact command is shown, never run | merging is a decision about someone's work |
| what's shown loudly | main itself behind, a branch 20 or more commits behind, no shared history, no remote for the shared repo, an older or different pawtrace than pinned | a feature branch, commits of your own and uncommitted changes are how work normally looks |
| not shared yet | a task whose newest state, or a score whose records or freeze, isn't on any branch of the shared repo as last fetched | others can't see it, and may start the same thing |

**What the design allows later.** Names are only in `owner`, `by` and the history, so accounts can map
onto them. All changes go through one function (`tasks.change`) with a name and a `rev`, so a shared
server could take the name from a sign-in instead of its settings and check permissions there. The file
format would stay.

**What it doesn't.** No accounts, permissions or shared hosted server are built. `by` is what someone
typed, not proof; the server listens on loopback with one token, and whoever has it can do everything
that server can. Hosting it for several people needs sign-in, a permission check per project (rights
rules included: a paper's local-only files must not reach everyone), a commit per change under the
person's name, and a rule for pushing. That is a design of its own.

**Working from a fork (a sketch, not built).** Someone without write access can't put their `take` in
the shared repo: it stays in their copy, marked not shared, until a pull request with it is merged. Until
then two people can take the same task without knowing. Merging would then show both, too late. The one
place such contributors can all write to is the host's issue tracker, so a task could be tied to an issue:

- the task's `link` names the issue. The issue's assignee is who has it, and closing it marks the task
  done; the task file stays the description, and what the board shows offline.
- outside contributors can comment but not assign themselves, so a maintainer, or a small workflow
  answering a "take" comment, sets the assignee. First comment wins, in one place everyone sees.
- pawtrace would read issues only when asked, like a fetch, and keep what it read with its time. Writing
  to them stays with the host's own tools at first: pawtrace has no accounts or tokens today, and
  storing one is a decision for the rights and secrets rules.
- needed: a map from host logins to names (the contact cards' `github` field has it), a rule for when the
  file and the issue disagree (the issue wins on who and whether, the file on what), and tasks without
  an issue staying as they are. Computed tasks get an issue only when someone wants outside help on them.

## Running now (dec 23 2026)

People want to see what's being simulated or trained, theirs and each other's. pawtrace shows it (and may
later share it); a job runner is only one place it learns it from.

| question | default | why |
| --- | --- | --- |
| where it learns about runs | `pawtrace run` records itself; `pawtrace job -- <command>` does it for anything else; a job runner's JSON when this machine's user config names one | the first needs no setup and no runner. Another runner needs only a small command that prints the JSON (`jobs.py`) |
| what a record is | a small file in the machine's state folder, kept 48 h after the end. Not in git, not a run record, in no hash, id or verdict; no command line | showing a run must not change it |
| when recording fails | one line on stderr, and the run goes on | the run matters, the note about it doesn't |
| a job the runner no longer lists | one that was going reads "stopped, unknown result"; labelled ones are remembered across a restart | a power cut takes the job and the runner's note of it |
| a crash | a run is alive while its process is, known by pid, start time and boot. Gone without a word reads "stopped, unknown result" | nothing has to clean up, and nothing runs forever on paper |
| who may set the runner's command | the user config, never a project's file | opening someone's project must not run their command |
| whose jobs show | labelled with the project's name; started in its folder with no project label; or holding a recorded run of it. The rest is a number. Folders are used to match and go no further, nor does a runner's reason for waiting, which may name other work | other work on the machine is nobody's business here |
| one run seen twice | a run keeps the id of the runner's job it's in (`jobs_id:` names the variable) and of the `pawtrace job` around it. The outer one gives the state and times, the inner ones the paper, person and count | a sweep of 1000 runs is one line |
| a slow or missing runner | the last answer stands with its time and what went wrong; asked in the background with a time limit, and only while someone looks at the page | the page never waits, and never guesses |
| a job that ended | its task says "finished, check the results" or "failed" and stays open | a finished process isn't a finished piece of work |
| the "running" total | the runner's word when one is set, else recorded runs plus tasks marked `waits_on: job` | hand-kept marks go stale |

### Other people's machines (chosen, not built)

Each person's pawtrace posts a small status to the project's shared data repo, if they turn it on. The page
already takes several sources, each with its host and the time of its last answer, so theirs will be more of
the same. pawtrace merges its own records with the runner's and posts the result; the runner never talks to
the repo's host.

- **Where:** one ref per person and machine, `refs/pawtrace/status/<person>/<machine>`. It's outside
  `refs/heads`, so no branch list, clone, pull or merge sees it. Each post is a single commit without a parent, holding
  one file, and replaces the last with a forced push of that ref alone, on condition that it's still the one
  this machine posted (`--force-with-lease`). No history builds up, and main and everyone's checkout stay as they are.
- **What:** the same JSON as the local source, with only this project's jobs. Folders, the count of other jobs and
  reasons that name one are left out, as on the page. Names and labels are what people typed, and the setting says so.
- **On and off:** off by default. One setting in the user config, per project (`share_jobs: true`), since a project's
  file must not turn it on. One command, `pawtrace jobs --stop-sharing`, turns it off and deletes the ref. The host may
  keep an unreachable commit for a while, so "removed" means nobody finds it any more, not that it never was.
- **When it posts:** when something changed (started, ended, paused, failed), at most once a minute, with progress
  rounded to a tenth of the way; and every 15 minutes while anything runs, so a silent machine can be told from a quiet
  one. When the last run ends it posts once more and stops. The page calls a status old after 45 minutes, three
  missed posts, and shows it greyed with its time, never as running. After two days it's not shown.
- **Who posts:** `pawtrace serve`, or `pawtrace job` and `pawtrace run` themselves while they go. A failed push is
  tried again at the next post and never delays a run.
- **Reading:** a background fetch of `refs/pawtrace/status/*` and nothing else, every two minutes while the page is
  looked at. **This is an exception:** pawtrace fetches nothing in the background today, and code and data still
  won't be. It's its own setting (`watch_jobs: true`), off by default, apart from sharing one's own.
- **What it gives away:** when someone works and for how long, what they run and what fails, to everyone who can read
  the repo. In a public repo that's everyone, so sharing refuses there, and also when it can't tell. A person can
  allow it for one repo in the user config (`share_jobs: public`), after a warning that says this.
- **Forks:** a status is a push to the shared repo, so someone without write access can't post one. They can
  read. The issue sketch above has the same limit and the same way out.
- **Trust:** a status says what its writer says. Anyone who can push can write under any name; the host's log knows
  who did. It's read like any outside file: size limits, checked values, https links only, no markup.

**Later, instead:** one shared server that everyone's page connects to would show runs live, without commits or
polling, and could check who's who. It needs the accounts and hosting described under Several people, so the refs
come first; the JSON would be the same.

## Not built yet

13 of the 18 optional modules (extract, seed-stats, preregistration, panel-claims and
author-questions are built). Next in the build order: sensitivity, source log,
dependency graph; then paper tables + release bundle. Module dependencies in
`modules.py` (scaffolding → foundations, dependency-graph → foundations, paper-tables →
seed-stats) are a first proposal.
