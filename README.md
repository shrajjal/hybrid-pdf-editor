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

Prerequisite: Docker Desktop (Windows/macOS) or Docker Engine with the Compose plugin (Linux).

```bat
mkdir storage
rem Optional: copy .env.example .env   (then edit limits, TESSERACT_LANGS, APP_UID/APP_GID)
docker compose up --build
```

On Linux the `storage` folder must be writable by UID 1000 (or set `APP_UID`/`APP_GID` in `.env`).

- Frontend: http://localhost:5173
- API: http://localhost:8000 (`/healthz`, `/readyz`)

Services: `redis` (AOF on), `backend-api`, `backend-worker`, `frontend`. The worker is only on an internal network, so it has no outbound internet access. The backend containers run as a non-root user with all Linux capabilities dropped and `no-new-privileges`.

Extra OCR languages: set `TESSERACT_LANGS=eng deu fra` in `.env`, then `docker compose build`.

### Backend tests in Linux

Runs the full suite, including the POSIX-only process tests and the real OCR and WeasyPrint tests that skip on Windows. The container has no network and uses the current `backend/app` and `backend/tests` sources.

```bat
docker compose run --rm backend-test
```

### M5 verification

```bat
rem 5.5: all services healthy (the worker turns healthy after about 30-40 s)
docker compose ps

rem 5.4: the worker has no outbound network. This must FAIL with a network error.
docker compose exec backend-worker python -c "import urllib.request; urllib.request.urlopen('https://example.com', timeout=5)"

rem Exit check: submit a compress job (any PDF), poll it, then look in storage\jobs\<job_id>\
curl -i -F "file=@sample.pdf;type=application/pdf" -F "options={}" http://localhost:8000/api/v1/jobs/compress
curl http://localhost:8000/api/v1/jobs/<job_id>
```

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

OCR and HTML-to-PDF also need system packages: `tesseract-ocr`, `ghostscript`, `pngquant`, `libpango-1.0-0`, `libpangoft2-1.0-0`, `libharfbuzz0b` (see `backend/Dockerfile`). A Redis instance is needed for the worker.

Regenerate the backend lock file after changing dependencies:

```bash
cd backend && uv pip compile pyproject.toml -o requirements.lock
```
