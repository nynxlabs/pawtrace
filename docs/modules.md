# Seed stats, preregistration, panel claims, author questions

These four are optional modules. The fifth one built so far, `extract`, has [its own page](extract.md).

Turn each on with `pawtrace modules enable <name>`. All four read and write plain files
and never run anything themselves.

```bash
uv run pawtrace seed-stats smith2024/fig2 --target-halfwidth 0.1   # pass rates across seeds
uv run pawtrace prereg freeze smith2024/fig2 --seeds 100-119      # before the final runs
uv run pawtrace prereg freeze smith2024/fig3 --seeds 100-119 --side alt_x=100-102   # …and a comparison the plan names
uv run pawtrace run smith2024/fig2 --seed 100 --seed 101           # the final runs: name each reserved seed (100 … 119)
uv run pawtrace prereg check                                      # also part of `pawtrace lint`
uv run pawtrace seed-stats smith2024/fig2 --final                 # the final runs' pass rate
uv run pawtrace claim smith2024/fig2 --by agent-a --task "tune the window gate" --ttl 2h
uv run pawtrace claims
uv run pawtrace release smith2024/fig2 --by agent-a
uv run pawtrace questions --write                                 # QUESTIONS.md, send-ready
```

- **seed-stats:** per panel and config, from the run records' latest checks: each seed's
  verdict (the newest record per seed), the pass rate k/n with a Wilson interval, per-gate
  pass rates, and n / mean / std / min / median / max of every scalar metric. Records last
  checked with other gates than the panel has now are left out (`--any-gates` keeps them);
  `--target-halfwidth` says how many seeds would narrow the interval that far; `--final`
  counts only preregistered final runs. A run whose settings aren't its config's now (made with
  `--set`, or before an edit) is left out and named, as in a stage score.
- **preregistration:** `prereg freeze` writes `papers/<paper>/prereg/<panel>.yaml` (commit
  it): the gate config and its `gates_hash`, the run config, the adopted deviations, and a
  set of fresh seeds reserved for the final runs. It refuses seeds already used in run
  records or in a ledger entry's `tested_on`. Freezing again needs `--reason`, and the old
  freeze stays in `history`. The reserved seeds aren't in `run.seeds`, so `pawtrace run` and the stage
  score don't touch them: run them with `run <panel> --seed N` (repeatable), once each, then read them with
  `seed-stats <panel> --final`, which counts only reserved seeds first run after the freeze with the frozen
  config. The config block in the file must match its hash, and only keys that were neutral at the freeze
  may differ. `prereg freeze` refuses while a gate rests on a figure value no
  person has checked ([figure-review.md](figure-review.md)). `prereg check` errors when the gates, a
  reference they read, `run.headline`, the config or the deviations changed after the freeze, a reserved
  seed was used before it, or a final run was checked with other gates; it warns on runs outside the
  reserved seeds and on reserved seeds run twice, on one record or two.
  - **Side configs** are the comparison runs a plan names beside the final ones, e.g. another reading of an
    unclear value. `--side NAME=SEEDS` (repeatable; the name alone takes the reserved seeds) freezes the
    config's settings with its own seeds, which may be reserved ones, so both can start from the same
    seeds. `prereg check` accepts those runs and lists them apart. Any other config on a reserved seed, or
    a side config on a reserved seed it wasn't named for, is still an error.
  - **They never count towards the score.** `--final`, stage scores and every verdict view leave them out, even when
    one is made the panel's default config or asked for by name; `stage freeze` refuses then. To score
    one, freeze again with it as `--config`.
  - **After the freeze,** `prereg add-side <panel> --side NAME=SEEDS --reason "…"` names one more. It goes in
    `prereg/side/<panel>.yaml` (commit it) and the freeze isn't touched, so this also works on freezes from before
    side configs. It never reads as planned: `check` shows it as added after the freeze, or, when it had already run
    since the freeze (on any seed), as added late, with a warning that stays. A seed used before the freeze stays an error.
- **panel-claims:** one lock file per panel, `{panel, by, task, claimed_at, expires_at}`.
  A second live claim is refused (exit 1); your own claim renews; claims expire (default
  4h) and the next claimer takes over. Files live in the git common dir
  (`.git/pawtrace-claims/`), so every worktree of the repo sees the same claims; outside
  git, or in a repo that ignores the project folder, they go in `.pawtrace-claims/`; set
  `paths.claims` to put them elsewhere. Writes are atomic (`os.link`), so two claimers
  can't both win.
- **author-questions:** questions live in each paper's `ledger.yaml` under `questions:`
  (`question`, `why`, `items`, `panels`, `evidence`, `status: open | answered-by-us | asked
  | answered`, `asked`, `to`, `answer`, `answer_source`). `pawtrace questions` renders them
  grouped by paper and panel as markdown you can paste into an email (default: the open
  ones; `--all`, `--status`). It's a template: what to ask is up to you. The
  `## author questions` section of `SPEC.md` uses the same renderer.
