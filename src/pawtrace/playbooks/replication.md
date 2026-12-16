# Replication stages — paper-only → code → authors

**Goal:** measure how far the paper alone gets a replication, then what the authors' code adds,
then what only the authors could answer. Each stage is frozen and scored on the same gates, so
the gaps between the scores are the finding: `paper-only 13/31 → code 22/31 → authors 27/31`.

These run across the workflow stages (intake … audit): the paper-only stage goes through all of
them once, and later stages go back through gaps, build, run and check with more information.

| stage | who | what they have |
| --- | --- | --- |
| `paper-only` | someone who has **never** seen the authors' code | the paper and its open supplement |
| `code` | anyone | + the authors' published code, where its license and your project's rules allow |
| `authors` | anyone | + the authors' answers, asked only for what the earlier stages couldn't settle |

A paper may skip a stage (no code published: paper-only → authors) or defer one (the paper's
model *is* the authors' code by design: start at `code`; a never-read person does the paper-only
stage later, in its own paper folder).

## The paper-only stage

1. `pawtrace add-paper <paper>` starts it in `paper-only` (`papers/<paper>/stages/current.yaml`).
   An older paper: `pawtrace stage start <paper>`.
2. Install the commit guard once per repo: `pawtrace guard --install`.
3. Work through the workflow: intake, gaps, build, run, check. Never open the authors' code,
   its README, a mirror or a summary of it. Runs are stamped `stage: paper-only`. A ledger entry
   with `source: authors-code` is a lint error here; a paper that already rests on the code
   starts at `code` instead (`pawtrace stage start <paper> --stage code --reason …`).
4. Freeze when you've done what the paper allows: commit everything, then
   `pawtrace stage freeze <paper> --name first-pass`. That commits the snapshot
   (`stages/paper-only--first-pass.yaml`: a hash of every item, entry, question and gate, the
   commit, the score) and tags the commit `pawtrace/<paper>/paper-only/first-pass`.
5. You can keep going in the same stage and freeze again (`--name best-effort`); each snapshot
   stays as it was.

## The code stage

1. Start a new branch **from the snapshot's tag**, not from a branch that kept going:
   `git switch -c <paper>-code pawtrace/<paper>/paper-only/first-pass`.
2. `pawtrace stage open <paper> --stage code` (builds on the newest paper-only snapshot; `--base`
   picks another). Commit `current.yaml`.
3. `pawtrace code open <paper>` fetches the authors' code (`policy.authors_code.url`) into
   pawtrace's code folder outside the repo and records the exposure. It refuses while the branch
   is in `paper-only`, and when the policy says `off-limits`. Read code any other way and you
   must say so: `pawtrace code declare <paper> --source <url>`.
4. Ask the code before the authors. For every gap it closes, **add** a ledger entry
   (`stage: code`, `source: authors-code`); never edit a frozen one. Point back with
   `revises: [<old entry id>]`. Where the code disagrees with the paper, say both sides:
   `contradicts_paper: "paper: tau = 10 ms (Table 1); code: tau = 12 ms (model.py)"`.
5. New run configs get new names (`from_code:`); frozen configs and every panel's gates stay as
   they were, so the scores compare. `pawtrace lint` refuses changes to frozen content.
6. Run, check, and freeze: `pawtrace stage freeze <paper> --name final`. A score is each panel's
   default config on its first listed seed; `--config` / `--seed` pick others, so one stage can
   have two snapshots (e.g. `--name informed --config code_informed`, then `--name as-run
   --config code_as_run`: gap-fills from the code, then also the code's departures from the paper).

## What a score stands on

- **Seeds.** Before any freeze, check the panel's `run.seeds` against the ledger's repeats entry
  (lint warns when they differ). When the paper's numbers rest on several runs, list every seed
  you ran and set `run.headline: mean`: the score is then the mean over those seeds, and the
  snapshot keeps the seed set, the spread and how many seeds pass alone. Don't freeze a one-seed
  headline when you ran sixteen; and a mean needs every listed seed recorded (freeze refuses).
- **Which config.** Import the headline's records with `--config <name>`, so no other import on
  the same seed (a variant, a rerun) can take its place.
- **Sensitivity checks.** A reading that varies something to see if the result holds (another
  drive level, another error form) is not the headline: import it with `--role sensitivity
  --label "<what it varies>"`. It may hold part of the panel (one scenario); it's checked only on
  the gates of the series it holds and listed beside the headline in `stage report`. The ledger
  entry that adopts it says so: `sensitivity: [{panel: <panel>, label: "<label>"}]`.

## The authors stage

Same as the code stage, from the code snapshot: `pawtrace stage open <paper> --stage authors`,
then answer the ledger questions (`status: answered`, `answer`, `answer_source`), add entries with
`stage: authors` and `source: author`, run, check, freeze.

## Reading the result

`pawtrace stage report <paper>` (`--write` for `papers/<paper>/STAGES.md`) shows every snapshot —
this branch's and every other branch's, through their tags — side by side with the live state,
then what each stage changed: gaps closed, entries added (by source), what they revise, panels
that moved, and every place the source disagrees with the paper. `pawtrace stage status` lists
the snapshots and whether this context is locked.

## The clean-room lock

Opening or declaring the code records an exposure in `stages/exposures.yaml` (commit it with the
code-stage work), in the worktree's git folder, and for `$PAWTRACE_ACTOR` when it's set. While a
branch is in `paper-only`, any of those makes pawtrace refuse to record runs or checks, to freeze,
to lint clean, and (with the guard) to commit that paper's files. Deleting the record doesn't lift
it: git history keeps it. A branch that read the code stays locked; the clean work continues from
a commit before the exposure, by someone who hasn't read it.

The lock can't see code read some other way (a browser, a web fetch, a clone by hand) until it's
declared, or an agent that moves to a fresh worktree without `$PAWTRACE_ACTOR`. Have your harness
set `PAWTRACE_ACTOR` to the agent's id, and refuse direct clones of the authors' URLs.

Don't merge a paper-only branch into a code branch, or the other way round: the stages meet in the
report, through their tags.

## Done when

Each stage you could do has a frozen snapshot, `pawtrace stage report <paper>` shows them side by
side, and every contradiction between the paper and the code is an entry with `contradicts_paper`.
