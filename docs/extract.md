# Extracting a paper's text, equations and figures

The `extract` module (group `intake`; on in `standard` and `strict`) pulls a paper's
text, equations and figures out of its PDF, so they don't have to be retyped.

```bash
uv run pawtrace extract run smith2024 path/to/paper.pdf
uv run pawtrace extract show smith2024
uv run pawtrace extract seed smith2024 --kind equation --dry-run
```

- **output:** `papers/<paper>/source/` holds the PDF, `manifest.json` (backend, hashes,
  the rights snapshot, counts, warnings), `text.md`, `sections.json`, `equations.json`,
  `figures.json`, the equation and figure images, and `candidates.yaml`. The folder has
  its own `.gitignore` (`*`), and `pawtrace init` ignores `papers/*/source/` too.
- **seed:** adds candidate items to `spec.yaml` with `status: candidate` and a pointer to
  the extraction. Nothing is `stated` until a person reviews it. Lint warns on unreviewed
  candidates and on candidates seeded from an older extraction.
- **backends:**
  - `pdfium` (default): offline and CPU-only, using pypdfium2 (`uv sync --extra extract`).
    It reads text in reading order, drops running heads, finds numbered display
    equations (text and a PNG crop), and splits figures into panels by letter. It's a
    heuristic: scanned PDFs, unnumbered equations and unusual layouts need the other backend.
  - `command`: runs a PDF-to-markdown converter you installed (marker, MinerU, docling, or
    a script around a local OCR model). You set it as an argv list in `pawtrace.yaml`
    under `extract.command`, with `{pdf}` and `{out}`. `extract.formula_command` (with
    `{image}`) can fill in LaTeX for equation images from any backend. pawtrace never
    calls a model itself and needs no GPU or network.
- **rights:** extraction refuses without a `rights:` block. Extracted content stays local
  unless the paper's license or a recorded permission allows it.
