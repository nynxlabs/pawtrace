# Overview and tasks

`pawtrace overview` (and the app's Overview page) shows every paper on any branch or tag: its score in
each replication stage, frozen or not, and what still needs doing. `~` marks a score nobody froze.

```bash
uv run pawtrace overview                                        # --json for a script
uv run pawtrace task add base2016 "ask for the dataset" --blocks "the freeze"   # starts open
uv run pawtrace task list --mine                                # or --owner NAME, --paper ID, --unassigned, --all
uv run pawtrace task take base2016/plots                        # a computed task: plots, compare, candidates, gaps, recheck
uv run pawtrace task release base2016/plots                     # put it back
uv run pawtrace task done base2016/ask-for
```

Each task is one small file, `papers/<paper>/tasks/<id>.yaml`, so two people adding some at once merge
cleanly. Plots waiting for a person, unread candidates, gaps and out-of-date verdicts are worked out
from the records: they show up and go away by themselves. People take open tasks; nobody hands one to
someone else. An agent takes one for the person it works for (`--by "Ada Smith" --agent helper`). Your name is `by` in the user config, or
`$PAWTRACE_CLAIMANT`.

"Running now" on the overview, and `pawtrace jobs`, show what's going for the project on this machine.
`pawtrace run` shows by itself; put `pawtrace job` in front of anything else. It passes the command's input,
output, signals and exit code through, and its record is a small local file that changes no result.

```bash
uv run pawtrace job --paper base2016 --task ask-for --name "parameter sweep" -- ./sweep.sh 1000
```

The command can write its progress, like `412/1000`, to the file named in `$PAWTRACE_PROGRESS`. With a job
runner, name what prints its jobs as JSON (the format is in `src/pawtrace/jobs.py`) in this machine's
`ui.yaml`; a project's own config can't set it:

```yaml
jobs: [myrunner, status, --json]   # or a file's path
jobs_id: MYRUNNER_JOB              # the variable its jobs find their own id in, so a run isn't shown twice
jobs_progress: MYRUNNER_PROGRESS   # and the one for its jobs' progress file: a run's progress then shows there too
```

A task owner's name opens their contact card: `people/<name>.yaml`, which each person writes for
themselves, or not at all. Every field is optional. **Whoever can read the repo can read the cards, so in
a public repo they're public.**

```bash
uv run pawtrace people set --github adasmith --discord ada_s --link "Site=https://example.org"
uv run pawtrace people                                          # everyone's
```

`pawtrace versions` says where your copy stands against the project's shared main, and whether this is the
pawtrace the project pins; the overview shows the same under its title. Both use what was last fetched.
`--fetch` (or "check now" on the page) fetches first, and never pulls, merges or switches anything: when
you're behind, it prints the command for you to run. Tasks and scores that exist only in your copy are
marked as not shared yet. If the project is several repos, or people work from forks, name the shared ones:

```yaml
repos:
  - {name: data, path: ., shared: https://github.com/lab/project-data}
  - {name: code, path: [../repo, ..], shared: https://github.com/lab/project}   # a list: the first that's there
```

Headings and grouping are the project's own, in `pawtrace.yaml`:

```yaml
title: my-lab/my-project/       # what headings show; name stays the one in addresses
overview:
  by: apparatus                 # what papers run on, in your field's word
  fold: [ingredient]            # roles listed on one line instead of rows
  papers:                       # in the order shown
    base2016: {name: Base 2016, role: apparatus}
    method2024: {name: Fast method, cite: Method 2024, role: method, runs_on: base2016}
    other2025: {name: Other method, runs_on: base2016, confirmed: false}   # our reading, not the paper's words
```

Which snapshot and which branch count: [docs/design.md](design.md) § The overview and tasks.
