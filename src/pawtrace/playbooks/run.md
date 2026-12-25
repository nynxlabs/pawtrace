# Stage 5 — run: panel contract → run records

**Goal:** recorded runs, each tied to the commit, the exact config and the seed.

## Commands

- `pawtrace run <panel> [--config adopted|paper_only] [--seed N ...] [--set k=v]` — calls
  the panel function, writes `runs/<paper>/<panel>/<commit12>-<cfghash8>-s<seed>.json`
  (`+d<diff8>` when the tree is dirty), then checks gates.
- **Runs wait for checked figure values.** `pawtrace run` refuses (exit 2, naming each
  value) while the panel's gates, references or config values rest on a figure value no
  person has checked, or a reference has no `source:`. `pawtrace review` lists them with the
  command that opens each over its figure; text-sourced values pass. A wiring check (does the
  plumbing work at all?) can still run: list its config under `run.wiring_only: [smoke]`. Its
  record says `wiring_only: true` and `verdict: not meaningful`, and status, seed-stats and
  final runs leave it out. Don't put a real config there to get around the check.
- **Long runs checkpoint.** A panel that runs for hours saves its state through
  `pawtrace.checkpoint` (a store per run, a lane per independent job, atomic commits, the
  newest 3 kept). Run the same `pawtrace run` again after a stop and it resumes from the newest
  checkpoint; `--fresh` starts over; checkpoints saved with other code (or that don't say
  which code) are refused unless `--resume-stale`. The record lists what was saved and where the run resumed (`checkpoints`,
  `resumed: true`). `pawtrace resume-check <panel> --kill-after-saves N --kill-delay-s S`
  runs the panel straight, then killed and resumed, and compares the results (identical by
  default). Details: `docs/checkpoints.md` in the pawtrace repo.
- `pawtrace import <panel> <artifact.json ...>` — record artifacts produced elsewhere
  (e.g. by an existing training script) through the panel's `import:` mapping; keyed by
  the file's content hash.
- `pawtrace runs <panel>` — list records with their latest verdict.

## Rules

- Commit before runs you'll cite: a dirty-tree run id says so, but the diff itself isn't
  stored.
- Seeds: lock a default seed for one-seed gates; paper panels are usually one
  realization, so don't tune to one seed's wiggles.
- Record, don't overwrite: re-checking appends to the record's `checks` list. No `.bak`
  copies.
- Heavy runs go through the machine's queue (e.g. a batch queue or a low-priority job slice) with a timeout.
- A run longer than you'd want to repeat after a stop checkpoints (every ~10 min of wall time),
  and passes `pawtrace resume-check` on a short version before the long run starts.
