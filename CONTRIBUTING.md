# Contributing

Issues and pull requests are welcome, especially new systems of record, agent skills,
and deployment targets (Azure Container Apps, AKS, EKS, GKE).

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
ruff check src tests && ruff format --check src tests && mypy && pytest --cov
```

- Keep the invariants listed in `skills/agentic-integration-blueprint/SKILL.md`.
- New behavior needs end-to-end tests for success, business rejection, and technical failure.
- Commit messages follow [Conventional Commits](https://www.conventionalcommits.org/).
- If you used AI assistance for a non-trivial part of a contribution, say so in the pull request.
