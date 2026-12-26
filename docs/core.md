# The core: files and commands

pawtrace keeps everything in plain files: YAML and markdown you can read and edit, plus one JSON file per
run. This page lists each piece, where it lives, and the commands.

## The pieces

| piece | files | what it does |
| --- | --- | --- |
| spec + ledger | `papers/<paper>/spec.yaml`, `ledger.yaml` | every detail the paper states (with its section) or leaves out; the code-use policy; how each gap was filled, with source and reason; deviations proposed → tested → adopted |
| panel contract | `papers/<paper>/panels/<panel>.yaml` | names your function `fn(config, seed) -> data`, with a `paper_only` and an `adopted` config |
| run records | `runs/<paper>/<panel>/<id>.json` (gitignored) | one JSON per run, keyed by commit + config hash + seed |
| checkpoints | `pawtrace.checkpoint`, `pawtrace resume-check` | a long run saves its state as it goes and `pawtrace run` resumes it after a stop; the record says where it resumed; `resume-check` proves a killed-and-resumed run matches an unbroken one ([docs/checkpoints.md](checkpoints.md)) |
| gates | `metrics:` + `gates:` in the panel YAML | a shared library of ops and checks; each panel's gates are config with explicit tolerances and a `why` |
| digitization formats | `references:` in the panel YAML | `curves-json`, `wpd-json`, `wpd-csv`, `engauge-csv`, `table-csv` and `json-table` (bars/tables) |
| digitizer | `pawtrace digitize` | trace a figure by hand in a local web page, or check and fix an existing digitization (`--review`), optionally from an AI draft (`--draft`); saves curves-json with provenance |
| review queue | `pawtrace review`, `source:` on references and gates | every figure value an agent made waits for a person's check; lint warns, `prereg freeze` refuses until then |
| overlays | `pawtrace overlay` | the run and the digitized paper on the same axes, versioned PNGs |
| overview | `pawtrace overview`, `pawtrace task list` | every paper's scores by stage and open tasks, from every branch |
| status | `pawtrace status --write` | a generated status page — never hand-edited |
| playbooks | `pawtrace playbook <stage>` | step-by-step instructions per stage that a person or an agent can follow alone |
| paper rights | `rights:` in `papers/<paper>/spec.yaml` | the paper's license, access terms, and what the project may do with its content; lint errors without it and when the rules don't allow what the project does |
| replication stages | `papers/<paper>/stages/`, `pawtrace stage`, `pawtrace code`, `pawtrace guard` | paper-only → similar-work → code → authors: each stage frozen (committed + tagged) and scored on the same gates, later stages add entries that point back instead of editing; a clean-room lock refuses paper-only writes from a context that has read the authors' code |

Optional modules (extract, sensitivity, preregistration, source log, dependency graph,
seed stats, paper tables, …) are listed by `pawtrace modules` and turned on in
`pawtrace.yaml`; profiles `minimal`, `standard`, `strict` are presets. Built so far:
the core plus extract, seed-stats, preregistration, panel-claims and author-questions;
the rest are registered so configs can already name them.

More on each optional module: [extract.md](extract.md) and [modules.md](modules.md).

## What a run needs from the machine

A panel can say what one run needs from the machine: `run.resources: {mem_bound, gpu, cpu_threads,
ram_gb}`, all optional. `mem_bound` is `true`, an int or `"all"` for a run limited by memory
bandwidth rather than CPU; `gpu` is GPU shares; `cpu_threads` is the threads the run keeps busy;
`ram_gb` is the peak RAM in GB. Lint rejects other keys and bad values. pawtrace only validates
and prints them: `pawtrace resources [PANEL ...]` (globs work) lists each panel's declaration, and
a job runner reads `--json` to schedule runs. A panel that declares none has nothing known; the
runner picks its own default.

## Commands

Every command prints readable text, or JSON with `--json`. Exit codes: 0 ok / gates
pass, 1 gates fail or lint errors, 2 bad input. `pawtrace <command> --help` has the options.

```text
init | add-paper | modules | lint | spec | extract | panels | resources | run | job | jobs |
resume-check | import | check | runs | overlay | digitize | review | status | seed-stats |
prereg | overview | versions | task | people | claim | release | claims | stage | code |
similar-work | guard | questions | playbook | gates | tui | serve | open
```
