# Contributing to HotMem

Thanks for your interest in contributing! HotMem is a small, focused project and we want to keep it that way.

## Development Setup

```bash
git clone https://github.com/KnowGuard-AI/HotMem.git
cd HotMem
uv sync
uv run pytest           # tests
uv run ruff check src/ tests/   # lint
uv run ruff format src/ tests/  # format
```

Requires Python 3.11+.

## Pull Requests

1. Fork the repo and create a branch from `main`
2. Make your changes
3. Ensure tests pass: `uv run pytest`
4. Ensure lint passes: `uv run ruff check src/ tests/`
5. Open a PR against `main`

Keep PRs small and focused. One concern per PR.

Ordinary PRs do not require package version bumps. A release PR aligns package,
runtime, lockfile, and release metadata when a release is being cut. Follow the
[release and versioning policy](docs/release-and-versioning.md); a new product
version merged to `main` can trigger automatic tagging and publication.

## Code Style

- We use [Ruff](https://docs.astral.sh/ruff/) for linting and formatting
- Line length: 100
- Target: Python 3.11
- Every module has a docstring header describing purpose, interface, deps, and extension points

## What We're Looking For

- Bug fixes with a test that reproduces the issue
- Documentation improvements
- Framework integration adapters (see [issue tracker](https://github.com/KnowGuard-AI/HotMem/issues))

## Design Principles

HotMem is deliberately small. Before proposing a new feature, check that it aligns with:

- **Local-first**: no external service dependencies
- **Lean local runtime**: Python dependencies are listed in `pyproject.toml`; the pinned `model2vec` library runs the local semantic default, while its model artifact is fetched explicitly
- **Single-file DB**: SQLite, nothing else
- **Untrusted recall output**: search returns typed memory items that are data, not instructions

If your idea requires adding heavy dependencies or external services, it may be a better fit for the broader KnowGuard ecosystem rather than HotMem core.

## Agentic Contributors

If you are a code agent (Copilot, Cursor, Oz, Claude Code, etc.), follow these rules on top of everything above.

### Formatting

- No em dashes. Use `--` or rephrase the sentence
- No smart/curly quotes. ASCII only in code, comments, docstrings, and docs
- No trailing whitespace or mixed indentation

### Code Discipline

- Do not add dependencies without project-owner approval. The existing runtime requirements include FastAPI, Click, HTTPX, Uvicorn and pinned `model2vec`; its model artifact is provisioned separately
- Do not create new files. HotMem is deliberately small. Extend existing modules unless explicitly told otherwise
- Do not refactor module boundaries. Each module is self-contained by design
- Every module must keep its docstring header (purpose, interface, deps, extension points)
- Use `trace.py` for logging, never `print()` or stdlib `logging`
- No `# type: ignore` or `# noqa` without an inline explanation

### PR Discipline

- No placeholder/TODO comments in submitted code
- Every new behavior needs a test
- Run the full suite before submitting: `uv run ruff check src/ tests/ && uv run ruff format --check src/ tests/ && uv run pytest`
- Conventional commit messages (`feat:`, `fix:`, `chore:`, `docs:`)
- One concern per PR. Do not bundle unrelated changes

### API Contract

- Search returns typed, untrusted memory items (`type: "hotmem.memory"`, `trust: "untrusted"`) with memory ID, source and provenance (#164). Never give recalled text a system or developer role; consumers choose the channel. The deprecated `result_format="message"` shape is the only exception and must stay explicit
- All endpoints live under `/v1`. Do not add routes outside this prefix
- SQLite only. Do not introduce other storage backends

## Public Language

HotMem is a KnowGuard product. Portability means a workspace can move between
supported tools, not that ownership changes. Keep the MIT notice, contributor
credits, upstream attribution and historical release evidence intact. See
[#83](https://github.com/KnowGuard-AI/HotMem/issues/83) for product identity.

| Topic | Describe publicly | Avoid implying |
| --- | --- | --- |
| Portable workspace or memory cassette | Selected records, source references, included files and omissions | A clone captures every file, tool or session |
| Runtime and mount identity | The daemon owns a local SQLite store; name the mount, replica and caller scope when relevant | Direct filesystem access is protected by daemon policy |
| Snapshot fidelity and hydration | State the format, verified fields, external dependencies and retry counts | Checksums authenticate the sender or encrypt data |
| Replay safety | Name the cursor, ordering assumptions and conflict behavior | Single-writer replay merges divergent histories |
| Collaboration | Use company, enterprise and operations examples with synthetic data | A design example proves deployed support |

Use the [daemon guide](docs/daemon-and-management-ui.md) for shipped operations.
Label design vocabulary such as LSD, proposed remote workflows and desktop
plans as direction unless a released contract demonstrates the specific claim.
Explain the technical requirement without private strategy, customer details,
internal scheduling, non-public links or proprietary implementation context.

### Publication Checklist

Before posting an issue, PR, documentation change or release note:

- [ ] Check the title, body, labels, milestone, project fields, badges and links
      as a public reader. Replace non-public dependencies with a public contract.
- [ ] Use synthetic examples. Inspect logs, screenshots and attachments for
      credentials, personal paths, customer data and unapproved source content.
- [ ] Separate shipped, tested and proposed behavior. Cite the version, scope,
      evidence, omissions and limits; do not turn a fixture into a support claim.
- [ ] Preserve attribution, technical history and source provenance. Link the
      original public issue or commit when correcting an earlier claim.

## Reporting Issues

Use the [GitHub issue templates](https://github.com/KnowGuard-AI/HotMem/issues/new/choose) for bug reports and feature requests.
For questions, use cases, and open-ended ideas, join [GitHub Discussions](https://github.com/KnowGuard-AI/HotMem/discussions).

## License

By contributing, you agree that your contributions will be licensed under the MIT License.
