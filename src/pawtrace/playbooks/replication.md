# Replication stages — paper-only → similar-work → code → authors

**Goal:** measure how far the paper alone gets a replication, then what similar work by others adds,
then the authors' code, then what only the authors could answer. Each stage is frozen and scored on
the same gates, so the gaps between the scores are the finding:
`paper-only 12/20 → similar-work 14/20 → code 16/20 → authors 19/20`.

These run across the workflow stages (intake … audit): the paper-only stage goes through all of
them once, and later stages go back through gaps, build, run and check with more information.

| stage | who | what they have |
| --- | --- | --- |
| `paper-only` | someone who has **never** seen the authors' code, or similar work looked up for this paper | the paper and its open supplement |
| `similar-work` | someone who has **never** seen the authors' code | + papers and public code by others that fill the same gaps |
| `code` | anyone | + the authors' published code, where its license and your project's rules allow |
| `authors` | anyone | + the authors' answers, asked only for what the earlier stages couldn't settle |

A paper may skip a stage with a reason (nothing to look up; no code published) or defer one (the paper's
model *is* the authors' code by design: start at `code`; a never-read person does the paper-only
stage later, in its own paper folder).

## The paper-only stage

1. `pawtrace add-paper <paper>` starts it in `paper-only` (`papers/<paper>/stages/current.yaml`).
   An older paper: `pawtrace stage start <paper>`.
2. Install the commit guard once per repo: `pawtrace guard --install`.
3. Work through the workflow: intake, gaps, build, run, check. Never open the authors' code,
   its README, a mirror or a summary of it, and don't go looking for similar work yet. What the
   paper itself sends you to for a value or a method ("as in [12]") is part of the paper
   (`source: cited-work`, see the foundations playbook); searching for anything else that might
   fill a gap is the next stage. Runs are stamped `stage: paper-only`. A ledger entry
   with `source: authors-code` is a lint error here; a paper that already rests on the code
   starts at `code` instead (`pawtrace stage start <paper> --stage code --reason …`).
4. Freeze when you've done what the paper allows: commit everything, then
   `pawtrace stage freeze <paper> --name first-pass`. That commits the snapshot
   (`stages/paper-only--first-pass.yaml`: a hash of every item, entry, question and gate, the
   commit, the score) and tags the commit `pawtrace/<paper>/paper-only/first-pass`.
   It ends with the push command. Push when the results may leave this machine, and check the remote:
   it may be public.
5. You can keep going in the same stage and freeze again (`--name best-effort`); each snapshot
   stays as it was.

## The similar-work stage

One short search for papers and public code by others that state what this paper leaves out.

1. Start a new branch from the paper-only snapshot's tag, then
   `pawtrace stage open <paper> --stage similar-work`. Commit `current.yaml`.
2. `pawtrace similar-work open <paper>` **before you read anything**: it records that this context
   has seen similar work for this paper, which locks it out of the paper's paper-only stage (and
   nothing else: other papers stay open, and it doesn't count as reading the authors' code). Add
   each source with `pawtrace similar-work declare <paper> --source <link>`.
3. **List the questions first**, from the open gaps, the conventions you guessed and the failing gates
   (`pawtrace spec show <paper>`). Search for those, not for the topic.
4. **Where to look**, nearest first: the papers this one cites for its model or methods; the
   authors' other papers and theses; papers that cite this one and rebuild its model; related groups'
   papers; their public code. Stop at the first source that settles a question.
5. **What doesn't belong here.** The paper's own code, and any copy, fork or port of it, is the code
   stage. If you land on one, close it; if you read some, `pawtrace code declare` it and let someone
   else finish this stage. The spec's `off_limits` still holds.
6. **Licenses.** Note each source's license before you use it. Take facts (values, units, equations,
   conventions) and cite them; copy text, figures or code only where the license allows it. With no
   license, facts only (`license: none seen`). Follow the source's AI-tool terms like the paper's.
7. **Write it down.** Every new ledger entry in this stage carries its hint and what it changes:

   ```yaml
   - id: sim.tau
     item: par.tau
     stage: similar-work
     type: gap-fill
     source: similar-work
     value: 12
     hint: {link: "https://example.org/paper", license: CC-BY-4.0, relation: same-model, where: "Eq. 3"}
     revises: [gap.tau]        # the earlier entries on the item; [] if it changes none of them
     reason: "a later paper by another group restates the same model with tau = 12 ms"
     status: adopted
   ```

   `relation` is `same-model` (the source says it about this model), `related-group` (another group
   does it that way) or `our-inference` (we worked it out from the source). `hint` can be a list.
   A hint that needs a test goes `proposed` → `testing`, like any other entry, with the rule for
   adopting it written before the run; one that failed stays as `rejected`.
8. **When to stop.** One round: when every question has an answer or two or three honest tries behind
   it. Don't widen the search because a gate still fails; what's left goes to the code, then
   the authors. Write down what you looked for and didn't find (`--note`).
9. Give a hint you test its own config name, rerun the panels it touches, check, and freeze like any
   stage: `pawtrace stage freeze <paper> --name sweep`. A panel you didn't rerun keeps the result of
   the snapshot below, marked as carried, as long as its gates and scored config didn't change. The
   stage is scored on the same config as that snapshot; to score a new one, name it (`--config`). If
   you changed model code under a config that kept its name, rerun every panel that uses it: pawtrace
   can't see that.

**Nothing to look up, or nothing found?** Say so when you open the next stage:
`pawtrace stage open <paper> --stage code --reason "searched for tau and the noise level: nothing"`.
It's recorded as skipped, and the code stage builds on the paper-only snapshot. That works from the
similar-work branch too, as long as it added nothing.

### Already past it

A frozen code stage doesn't make similar work impossible; it means there are two ways to do it, and
every score says which one it was:

| | who | from | says |
| --- | --- | --- | --- |
| **blind pass**: `similar-work (blind, from paper-only)` | a fresh context that has seen nothing later | the paper-only snapshot | what similar work adds to the paper |
| **late step**: `similar-work (late, on top of code)` | anyone | the newest snapshot | what similar work still adds after the code |

*Blind pass:* a fresh worktree on a new branch from the paper-only snapshot's tag (the one the code
stage built on, so the scores compare), `PAWTRACE_ACTOR` set to an id of its own, then
`pawtrace stage open <paper> --stage similar-work --reason "<what this context has seen of the later
stages>"`. pawtrace judges who does it, not what the project holds: it refuses an actor who read for,
opened or froze a later stage, and a worktree the code was read in. On the branch `stage report` stays
shut, and `stage status` and the app leave the later scores out. It can't check the rest, so whoever sets it up does:

- [ ] The brief names no finding, value or suspicion from a later stage, and not which gap to look at
      first. If someone who knows the answer picks what to try, it isn't blind.
- [ ] The checkout is that snapshot. No newer ledger, notes, results or backlog in reach, and nobody
      opens other branches, later tags, `git log --all` or another worktree.
- [ ] `stage open` is the first pawtrace command in the new worktree. Until then `stage status` and
      `stage report` still show the later stages.
- [ ] The later stages' readings name who read (`actor`). One recorded without a name can't be checked:
      make sure yourself it wasn't this agent.
- [ ] No other source of later results: shared notes, the app's pages for a newer checkout, chat history.
- [ ] It starts by saying what it has seen (`--reason`). Anything beyond the snapshot: make it a late step.

*Late step:* on a branch from the newest snapshot, `pawtrace stage open <paper> --stage similar-work
--late --reason "<why now>"`. The frozen stages stay exactly as they were.

## The code stage

1. Start a new branch **from the snapshot's tag**, not from a branch that kept going:
   `git switch -c <paper>-code pawtrace/<paper>/similar-work/sweep`.
2. `pawtrace stage open <paper> --stage code` (builds on the newest snapshot of the stage before;
   `--base` picks another). From paper-only, `--reason` says why similar work is skipped. Commit
   `current.yaml`.
3. `pawtrace code open <paper>` fetches the authors' code (`policy.authors_code.url`) into
   pawtrace's code folder outside the repo and records the exposure. It refuses while the branch
   is in `paper-only` or `similar-work`, and when the policy says `off-limits`. Read code any other way and you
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
  the same seed (a variant, a rerun) can take its place. A run counts only with the settings its
  config holds now: after editing a config, run it again (the score lists what it left out and why).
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
then what each stage changed: gaps closed, entries added (by source), what they revise, where each
hint came from, panels that moved, and every place the source disagrees with the paper. `pawtrace stage status` lists
the snapshots and whether this context is locked.

## The clean-room lock

Opening or declaring the code records an exposure in `stages/exposures.yaml` (commit it with the
code-stage work), in the worktree's git folder, and for `$PAWTRACE_ACTOR` when it's set. While a
branch is in `paper-only`, any of those makes pawtrace refuse to record runs or checks, to freeze,
to lint clean, and (with the guard) to commit that paper's files. Deleting the record doesn't lift
it: git history keeps it. A branch that read the code stays locked; the clean work continues from
a commit before the exposure, by someone who hasn't read it.

Reading similar work is recorded the same way in files of its own
(`stages/similar-work-exposures.yaml`), so neither kind is mistaken for the other:

| this context has read | `paper-only` | `similar-work` | `code`, `authors` | other papers |
| --- | --- | --- | --- | --- |
| similar work for the paper | locked | open | open | open |
| the authors' code | locked | locked (a late step on a code snapshot is open) | open | open |

The lock can't see code or similar work read some other way (a browser, a web fetch, a clone by hand) until it's
declared, or an agent that moves to a fresh worktree without `$PAWTRACE_ACTOR`. Have your harness
set `PAWTRACE_ACTOR` to the agent's id, and refuse direct clones of the authors' URLs.

Don't merge a paper-only branch into a code branch, or the other way round: the stages meet in the
report, through their tags.

## Done when

Each stage you could do has a frozen snapshot, `pawtrace stage report <paper>` shows them side by
side, and every contradiction between the paper and the code is an entry with `contradicts_paper`.
