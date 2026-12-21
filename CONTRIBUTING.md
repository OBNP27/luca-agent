# Contributing

## Workflow

1. Open an issue that states the user problem (templates in `.github/ISSUE_TEMPLATE`).
2. Branch from `main`: `feat/<short-name>`, `fix/<short-name>` or `chore/<short-name>`.
3. Keep commits small; write the subject in the imperative ("Add chase cadence").
4. Open a pull request; the template asks what changed, why, and how it was tested.
5. CI (`.github/workflows/ci.yml`) must pass: lint plus unit tests.
6. Squash-merge into `main`. `main` deploys automatically (Railway).

## Local checks

```bash
pip install -r requirements.txt -r requirements-dev.txt
ruff check src scripts tests
pytest
```

## Rules that keep the agent safe

- One file per external boundary: Claude in `agent.py`, WhatsApp in `whatsapp.py`, Postgres in `db.py`.
- Claude decides, code executes: never tell the user something succeeded before the tool did.
- Logs carry pseudonymous IDs only, never message content or names.
- Secrets live in `.env` (git-ignored); see `.env.example`.
