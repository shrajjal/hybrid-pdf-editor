# Hybrid PDF Editor

A browser PDF editor. Viewing, page edits, and annotations run in the browser. OCR, compression, true redaction, and HTML-to-PDF run on a FastAPI + ARQ backend.

Design: [`design.md`](./design.md). Work plan: [`tasks.md`](./tasks.md).

## Layout

| Path | Purpose |
|---|---|
| `frontend/` | React + TypeScript + Vite SPA |
| `backend/` | Python 3.12, FastAPI gateway, ARQ worker |
| `storage/` | Job volume, bind-mounted to `/app/storage` (git-ignored) |
| `docker-compose.yml` | `redis`, `backend-api`, `backend-worker`, `frontend` |

## Run with Docker

```bash
mkdir -p storage          # must be writable by UID 1000 (the container user)
docker compose up --build
```

- Frontend: http://localhost:5173
- API: http://localhost:8000 (`/healthz`)

The worker runs on an internal-only network and has no outbound internet access.

## Run without Docker

Frontend (Node 22):

```bash
cd frontend
npm install
npm run dev          # http://localhost:5173, proxies /api to VITE_API_PROXY_TARGET (default http://localhost:8000)
npm run build        # type-check + production build
npm run lint
npm run format:check
```

Backend (Python 3.12):

```bash
cd backend
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.lock && pip install -e ".[dev]" --no-deps   # or: pip install -e ".[dev]"
uvicorn app.main:app --reload
ruff check . && ruff format --check . && mypy
```

OCR and HTML-to-PDF also need system packages: `tesseract-ocr`, `ghostscript`, `libpango-1.0-0`, `libpangoft2-1.0-0`, `libharfbuzz0b` (see `backend/Dockerfile`). A Redis instance is needed for the worker.

Regenerate the backend lock file after changing dependencies:

```bash
cd backend && uv pip compile pyproject.toml -o requirements.lock
```
