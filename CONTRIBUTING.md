# Contributing

Issues and pull requests are welcome in Chinese or English (中文或英文皆可).

## Before you start

- **Bugs**: include steps to reproduce, sample anonymized CSV rows (never attach real customer or bank data), expected vs. actual behavior, and `uv run clearbook --help` / Python version.
- **Features**: open an issue first to align on scope. Architectural changes to matching rules, money handling, or approval guardrails require an ADR under `docs/decisions/`.
- **Security**: do not open a public issue for vulnerabilities; see [SECURITY.md](SECURITY.md).

## Development

```bash
uv sync --group dev
uv run pytest -v
uv run clearbook eval
```

- Never use `float` for monetary values; all amounts must flow through `parse_money_to_minor` and integer minor units.
- Keep zero false-positive safety (`FP == 0` on benchmark collisions): when multiple candidates match equally, isolate them as `ambiguous_match` rather than guessing.
- Commit messages follow [Conventional Commits](https://www.conventionalcommits.org/) (`feat(engine): ...`, `fix(adapters): ...`, `docs: ...`).

By contributing, you agree that your contributions are licensed under the [MIT License](LICENSE).
