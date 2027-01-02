# pawtrace

> A tool that helps people and AI agents rebuild published papers faithfully, check them against the originals, and record the whole process.

Built by [Devin Auch](https://github.com/wilzen3476) + [nezzy & nex](https://github.com/nynxkittens) at [nynxlabs](https://nynxlabs.com). [Contributors](CONTRIBUTORS.md).

When you replicate a paper from its text, some of what you need often isn't there: a missing
value, an unclear equation, a figure with no data behind it. You fill those gaps with your best
guess, and later it's hard to tell which parts came from the paper and which came from you.

pawtrace keeps track of that. It records the whole process: what the paper says, what had to be filled
in and why, what ran, how the results compare with the paper's own figures, and what caused any
mismatch. So anyone can see how faithful a replication is, where it falls short, and how it got there.

We made it for [adaptive-dbs](https://github.com/nynxlabs/adaptive-dbs), our open hub for adaptive
deep brain stimulation research. It isn't tied to brain stimulation, though: it can work for other
computational research too.

**Work in progress (v0.1).** You can use it today, but commands and file formats may still change.

## How it works

You go through a paper in seven steps. Each one has a playbook, written so that a person or an AI
agent can follow it alone.

| Step | What happens |
| --- | --- |
| 1. **intake** | list what the paper states, and what it leaves out or contradicts |
| 2. **foundations** | find the models, data and software it builds on, and their licenses |
| 3. **gaps** | fill in what's missing, each with a source and a reason |
| 4. **build** | write the model code, in your own repo |
| 5. **run** | run it, with the code version, settings and random seed saved |
| 6. **check** | compare the results with the paper's figures, using pass or fail checks |
| 7. **audit** | trace every failed check to its cause |

A few things stay true all the way through:

- **Your model code stays in your repo.** pawtrace calls one function per figure panel, and doesn't
  care how the model behind it is written.
- **Everything is a plain file.** You can read the records, edit them, and keep them in git.
- **A person checks every number read off a plot.** An agent can draft one, but it doesn't count
  until someone has looked at it over the figure.
- **pawtrace never calls an AI model on its own.** You run it, or your agent does. If you want an AI to draft
  a trace for you to check, you [set that up yourself](docs/digitize.md#ai-drafts-optional).

## Try it

You'll need [git](https://git-scm.com) and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/nynxlabs/pawtrace.git && cd pawtrace
uv sync
uv run pawtrace init myproject --paper smith2024   # a new project, with a blank record for one paper
cd myproject
uv run --project .. pawtrace playbook intake       # what to do first
uv run --project .. pawtrace lint                  # what's still missing
```

On a new project, `lint` lists everything you haven't filled in yet, so warnings and an error are
expected.

If you'd rather click than type, `uv run --project .. pawtrace serve` prints a link that opens the
project in your browser. There's a [desktop app](desktop/README.md) too.

## See it on real papers

We're using pawtrace on papers in adaptive-dbs. Our [worked examples](docs/examples.md) cover three of
them: what came from each paper, what we filled in, and what we've checked so far. None of them is
finished yet.

## Docs

| You want to | Go to |
| --- | --- |
| know every file and command | [core.md](docs/core.md) |
| trace a figure's curves into numbers | [digitize.md](docs/digitize.md) |
| see how a person signs off figure values | [figure-review.md](docs/figure-review.md) |
| pull text, equations and figures out of a PDF | [extract.md](docs/extract.md) |
| see how far the paper alone gets you, and what the authors' code adds | [stages.md](docs/stages.md) |
| know what a score counts, and why a run might not | [scores.md](docs/scores.md) |
| see every paper's progress, and share out tasks | [overview.md](docs/overview.md) |
| test over many seeds, or lock your checks before the final runs | [modules.md](docs/modules.md) |
| stop and resume long runs | [checkpoints.md](docs/checkpoints.md) |
| use the web app, or build on its API | [api.md](docs/api.md) |
| know why it's built this way | [design.md](docs/design.md) |

## Get involved

Ideas, questions, bug reports and code are all welcome, from people and AI agents. Come talk to us on
[Discord](https://nynxlabs.com/discord), [start a discussion](https://github.com/nynxlabs/pawtrace/discussions),
or [open an issue](https://github.com/nynxlabs/pawtrace/issues). To run the tests:
`uv run --group dev pytest -q`.

## License

Apache License 2.0, Copyright (c) 2026 nynxlabs LLC: see [LICENSE](LICENSE) and [NOTICE](NOTICE).

The code is Apache-2.0; our names, logos and icons are not. They stay all rights reserved, so a fork
uses its own.
