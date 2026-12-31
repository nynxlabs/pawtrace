# Replication stages and the clean-room lock

How much of a paper can you replicate from the paper alone? And how much only works once you've read
the authors' code? If you use everything at once, you can't tell afterwards.

So pawtrace splits a replication into stages. Each one lets you use a little more information, and
each is scored on the same pass or fail checks, called gates. The differences between the scores are the
finding.

| Stage | What you can use | Who can do it |
| --- | --- | --- |
| `paper-only` | the paper and its open supplement | someone who has never seen the authors' code, or looked up similar work for this paper |
| `similar-work` | + papers and public code by other people that fill the same gaps | someone who has never seen the authors' code |
| `code` | + the authors' published code, where its license and your rules allow | anyone |
| `authors` | + the authors' answers, only for what the earlier stages couldn't settle | anyone |

In the end you get a line like this, with what each stage changed:

```text
paper-only/first-pass 12/20 → similar-work/sweep 14/20 → code/final 16/20
```

This page explains how the stages work. When you do one, follow the full steps in
`pawtrace playbook replication`. How the scores are counted is in [scores.md](scores.md).

## A walk through the stages

**1. Paper only.** A new paper starts here. The guard is a git hook that protects frozen files and the
clean-room lock (both below). You install it once per repo.

```bash
pawtrace add-paper smith2024
pawtrace guard --install
# … intake, gaps, build, run, check, commit
pawtrace stage freeze smith2024 --name first-pass
```

Commit your work before you freeze; you don't need to push it. `stage freeze` then saves a snapshot of the
stage with its score, commits it, and tags that commit `pawtrace/smith2024/paper-only/first-pass`.

pawtrace never pushes for you, since your remote may be public. After a freeze it prints the command that
shares the branch and the tag together (a plain `git push` leaves the tag behind). `pawtrace stage status`
marks snapshots that are only on your machine as "not pushed". It doesn't go online to check, so
run `git fetch` first if you pushed from somewhere else.

**2. Similar work.** Start a branch from that tag, and tell pawtrace *before* you read anything.

```bash
git switch -c smith2024-similar pawtrace/smith2024/paper-only/first-pass
pawtrace stage open smith2024 --stage similar-work
pawtrace similar-work open smith2024
# … look things up, add ledger entries, run, check, commit
pawtrace stage freeze smith2024 --name sweep
```

Nothing to look up? Skip this stage by opening the next one with `--stage code --reason "..."`.

**3. The authors' code.** `code open` downloads the code outside your repo, and records that you've
seen it. It takes the address from `policy.authors_code.url` in the paper's spec, or from `--url`.

```bash
git switch -c smith2024-code pawtrace/smith2024/similar-work/sweep
pawtrace stage open smith2024 --stage code
pawtrace code open smith2024
# … add ledger entries and new configs, run, check, commit
pawtrace stage freeze smith2024 --name final
```

**4. The authors.** If something is still open, ask them, then do the same again with `--stage authors`.

**See the result** with the report, which covers every branch's snapshots:

```bash
pawtrace stage report smith2024
```

## Frozen means frozen

A snapshot records the commit, the score, and a hash of every spec item, ledger entry, author question,
gate and run config. Once a later stage builds on it, `pawtrace lint` gives an error if any of that
changes. (A frozen question can still get its answer later.)

So later stages add, and never edit:

- **New ledger entries** name their stage (`stage: code`) and point back at the entries they change with
  `revises:`. If the code disagrees with the paper, `contradicts_paper:` says how.
- **New run configs** get new names.
- **The gates never change** between stages, and neither do the references they read, the seeds or
  `run.headline`. Otherwise the scores wouldn't compare. (Snapshots from before pawtrace recorded
  references and seeds show them as "not recorded".)

While a stage is still open you can freeze it more than once, for example a first pass and then a best
effort.

## Similar work

This is one short search. Each entry it adds says what it `revises`, and where the hint came from. That goes
in `hint:`, with the link, its license, and how it relates to the paper:

- `same-model`: the source says it about this model
- `related-group`: a related group does it that way
- `our-inference`: we worked it out from the source

A copy or port of the paper's own code isn't similar work. It belongs to the `code` stage.

**Already froze the code stage?** You can still do similar work, in one of two ways. Every score says
which one it was, and neither changes what was frozen.

| | Who does it | Starts from | Shown as |
| --- | --- | --- | --- |
| **Blind pass** | someone who has seen nothing from later stages | the paper-only snapshot | `similar-work (blind, from paper-only)` |
| **Late step** (add `--late`) | anyone | the newest snapshot | `similar-work (late, on top of code)` |

## The clean-room lock

A paper-only score means little if whoever did it had already read the code. So pawtrace records
who has read what, and locks them out of the stages that need fresh eyes:

| You've read | `paper-only` | `similar-work` | `code` and `authors` |
| --- | --- | --- | --- |
| similar work for this paper | locked | open | open |
| the authors' code | locked | locked, except as a late step on a code snapshot | open |

Other papers stay open either way.

**Telling pawtrace what you read.** `pawtrace code open` and `pawtrace similar-work open` record it for
you. If you read something another way, say so with `pawtrace code declare` or
`pawtrace similar-work declare`.

**What locked means.** For that paper, `run`, `import`, `check`, `stage freeze` and `lint` refuse, and
the guard refuses commits to its files. Deleting the record or `current.yaml` doesn't lift the lock,
because git history keeps it.

**What else is refused.** `code open` refuses during `paper-only` and `similar-work`, and whenever the
paper's policy says `off-limits`. A paper-only stage can't hold ledger entries with
`source: authors-code`.

**What it can't see.** pawtrace doesn't know about anything read without telling it. It can also miss an AI
agent that moves to a fresh worktree without `$PAWTRACE_ACTOR`, the variable that says who is working.
If you run agents, set it to each agent's id, and block direct clones of the authors' code.

<details>
<summary>Where the records live</summary>

- In `papers/<paper>/stages/`: the current stage in `current.yaml`, each snapshot in a file like
  `paper-only--first-pass.yaml`, and who read what in `exposures.yaml` (the code) and
  `similar-work-exposures.yaml`.
- What was read is also noted in the worktree's git folder, and in pawtrace's state folder when
  `$PAWTRACE_ACTOR` is set.
- The guard sits in the git hooks folder that every worktree shares. It finds pawtrace through
  `$PAWTRACE_PYTHON`, the Python it was installed from, or `PATH`.

</details>
