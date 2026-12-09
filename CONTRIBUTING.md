# Contributing

Atlas is maintained as a single-operator project, but patches are welcome.

## Setup

```bash
pip install -r requirements.txt -r requirements-dev.txt
cd dashboard/web && npm install
```

## Before opening a PR

```bash
ruff check proxy dashboard atlas setup tests
mypy proxy dashboard/api atlas/bin setup
python -m pytest tests/ -q
cd dashboard/web && npm test && npm run build
```

All four must pass. Behaviour-preserving refactors should land as pure
moves with the full gate between them; bug fixes need a regression test.

## Conventions

- One version source: `proxy/config.py` `VERSION` (mirrored by npm).
- New endpoints need auth + CSRF + rate-limit wiring like their neighbours.
- Never log or echo secrets, request bodies, or key material.
- Keep the single-admin, single-process, loopback deployment model intact.
