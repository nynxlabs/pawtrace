# Checkpoints: long runs that survive a stop

A panel whose run takes hours (a simulation stepped thousands of times, a training loop) loses
everything when the job is stopped, killed, or the machine restarts, unless it saves its state
on the way. `pawtrace.checkpoint` gives such a run a place on disk for that state, commits each
checkpoint atomically, keeps the newest few, resumes from the newest one by default, and records
in the run record where the run resumed. What goes into a checkpoint is the panel's business:
pawtrace never reads it.

pawtrace stays a tool, not a framework: the panel contract is still `fn(config, seed)`. A panel
that wants checkpoints asks for its store; a panel that doesn't is unaffected.

## The contract

```python
from pawtrace import checkpoint

def my_panel(config, seed):
    store = checkpoint.for_run(default_root="out/checkpoints")   # pawtrace run's store, else this one
    lane = store.lane(f"main-s{seed}", key={"config": config, "code": MODEL_VERSION})
    ck = lane.latest()                     # newest intact checkpoint with this key, or None
    if ck is None:
        state, start = fresh_state(seed), 0
    else:
        state, start = load(ck.path), ck.step + 1
        lane.resumed(ck)                   # the run record will say so
    for step in range(start, config["steps"]):
        state = advance(state)
        if lane.due(step):                 # every 10 min of wall time by default
            with lane.save(step) as folder:   # a staging folder, committed on a clean exit
                dump(state, folder)
    lane.finish()                          # complete: its checkpoints are deleted
    return result(state)
```

- **Store** (`Checkpoints(root, keep=3, every_s=600, every_steps=None, fresh=False)`): a folder
  of lanes plus `journal.jsonl`, one line per save / resume / finish / clear, written with
  `O_APPEND` so processes side by side can share a store.
- **Lane**: the checkpoints of one independent run, held by one process at a time (a file lock;
  a second opener gets `CheckpointError`, so a resume can't race a run that's still going).
  A panel that runs several long jobs, in one process or side by side, gives each its own lane.
- **Key**: what a checkpoint is only valid for (settings, seed, code version, simulator build).
  A lane never resumes a checkpoint made under another key: `latest()` raises `KeyMismatch`,
  and the run either starts over or the change is undone. Put everything the saved state
  depends on in the key.
- **Policy**: `due(step)` is true every `every_steps` steps and/or every `every_s` seconds of
  wall time since the last save or resume. `keep` (default 3) newest checkpoints stay; older
  ones are deleted after each commit.
- **`Checkpointable`**: a protocol for the stateful pieces of a run (a plant, a controller, a
  loop): `save_checkpoint(path) -> state` writes big arrays into `path` and returns small
  JSON-able state; `load_checkpoint(path, state)` puts a freshly built object back. Every RNG
  stream the piece draws from is part of its state (e.g. numpy's
  `Generator.bit_generator.state`, which is plain JSON).

## On disk

```text
<root>/journal.jsonl
<root>/run.json                      under `pawtrace run`: the code the checkpoints were made with
<root>/run.lock                      under `pawtrace run`: one run at a time
<root>/<lane>/0007-k1499/            a committed checkpoint: the panel's files + manifest.json
<root>/<lane>/.staging-k1999-...     a save in progress (deleted when the lane next opens, if its writer died)
<root>/<lane>/.lock
```

A save writes the panel's files into the staging folder, then pawtrace hashes every file
(sha256 and size into `manifest.json`, with the step, the key, the time it took and the
writer's session), `fsync`s the files and folders, and renames the folder into place. A stop at
any instant leaves either the whole checkpoint or none of it. Before resuming, `latest()` checks
every file against the manifest and skips a checkpoint that doesn't match (a disk error, a
hand edit), falling back to the one before.

Checkpoints are simulation state, not secrets: they live on disk next to the run's other
outputs, gitignored.

## `pawtrace run`

For each seed, `pawtrace run` points `checkpoint.for_run()` at
`runs/<paper>/<panel>/checkpoints/<config hash>-s<seed>/` (through `PAWTRACE_CHECKPOINTS`, so
child processes the panel starts see it too):

- **Resume by default.** Run the same command again after a stop and the panel continues from
  its newest checkpoint.
- `--fresh` deletes the saved checkpoints and starts over (the panel also sees
  `PAWTRACE_CHECKPOINTS_FRESH=1`, to drop its own partial outputs; a lane opened under it drops
  checkpoints from earlier sessions only, so one opened twice in the same run keeps its own).
- **One run at a time** per panel, config and seed: a second `pawtrace run` of the same one
  exits 2 while the first holds `run.lock`.
- **Same code only.** Saved checkpoints remember the code that saved them: the git state (commit
  and uncommitted diff) of the repos the panel's code is imported from (its `run.pythonpath`
  folders and the entry file's folder), and a hash of every source file in those folders, so
  code outside git and files git doesn't track or ignores count too. With other code,
  `pawtrace run` refuses to resume them (exit 2, naming the files) unless `--resume-stale`, and
  the record then says `stale_resume`. Checkpoints that don't say which source files saved them
  (from before this was recorded) are refused the same way: whether the code changed is unknown.
  So are a later seed's when the code was edited while the command was still on an earlier one.
  `run.json` keeps the code the checkpoints were first made with until they're deleted, so a run
  resumed with `--resume-stale` stays stale on later resumes too.
  Only source code is hashed (`.py`, `.c`, `.mod`, `.jl`, …), not data, configs, compiled
  libraries, hidden folders, environments or NEURON's compiled folders, and not packages installed elsewhere.
  A lane's key can add what else must match (the model's settings, a data file's hash).
- **The record says what happened.** A run that saved or resumed gets
  `"checkpoints": {"resumed": [{lane, id, step, made_at, made_by}], "saved": {lane: {count,
  bytes_last, save_s_max, commit_s_max, last}}, "finished": [...], "session", "dir"}` and
  `"resumed": true` when it continued from a checkpoint. `save_s` is the time from `begin` to
  `commit`, including whatever the panel did in between (a stepped model that saves at the end
  of its next step simulates that step there); `commit_s` is nearly all of pawtrace's own part:
  hashing and fsyncing the panel's files (the manifest write and rename after it aren't counted).
- Once the run is recorded, its checkpoints are deleted; `--keep-checkpoints` keeps them (it sets
  `PAWTRACE_CHECKPOINTS_KEEP=1`, so `lane.finish()` keeps its files too).

## Checking that resuming is exact: `pawtrace resume-check`

```bash
pawtrace resume-check <panel> [--config C] [--seed N] [--set k=v ...] \
    --kill-after-saves 2 --kill-delay-s 3 [--rtol R --atol A] [--timeout-s S] [--keep]
```

Three processes, each calling the panel as `pawtrace run` would:

1. **straight**: start to end, saving checkpoints as usual;
2. **killed**: from scratch in a second store, `SIGKILL`ed (its whole process group)
   `--kill-delay-s` after its `--kill-after-saves`-th checkpoint, so it dies part way between
   checkpoints, as a stopped job or a machine restart would leave it;
3. **resumed**: a new process on the killed run's store, which must resume from a checkpoint.

Every series of the straight and resumed results is compared: identical by default, or within
`--rtol` / `--atol` for a model that can't be bit-exact (say why in the panel). The report,
with the kill point, where it resumed and per-series differences, goes to
`runs/<paper>/<panel>/resume-checks/<stamp>-<id>-s<seed>/report.json`; exit 0 on a pass, 1 on a
difference or when nothing resumed.

A panel that writes outputs outside the checkpoint store must send each lineage to its own
folder, or the resumed run would find the straight run's results: `{scratch}` in a `--set`
value becomes a per-lineage folder (`--set run_dir={scratch}/runs`). Keep the run short for
this check (a few hundred steps) and the checkpoint interval small (`every_steps`) so it
finishes in minutes.

## What a panel has to get right

- **Save everything that changes**, and nothing that's rebuilt the same from settings and
  seed. Every RNG stream that draws during the run; loop counters; accumulated logs; any
  external process's state (a simulator's own save/restore, e.g. NEURON's `SaveState`).
- **Restore by rebuilding, then loading.** Build the objects exactly as a fresh run does, then
  load the saved state over them.
- **Checkpoint at a step boundary**, after the step's outputs are logged, so the checkpoint
  and the logs agree.
- **Prove it** with `pawtrace resume-check`, and re-run it when the model or its glue changes.
