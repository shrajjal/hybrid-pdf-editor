# Implementation Tasks

Source of truth: [`design.md`](./design.md). Section numbers below refer to it.

How to use this list:
- Work milestones in order. Within a milestone, work top to bottom unless noted.
- Backend (M1–M5) and frontend (M6–M11) can run in parallel after M0. M12 needs both.
- A milestone is done when every item is checked and its **Exit check** passes.
- Check items off by changing `[ ]` to `[x]`.

---

## M0. Repository scaffolding

- [x] 0.1 Create the monorepo layout from Section 2: `frontend/`, `backend/`, `storage/`, `docker-compose.yml`.
- [x] 0.2 Add `.gitignore` (`storage/*`, `node_modules/`, `__pycache__/`, `.venv/`, `dist/`) and `storage/.gitkeep`.
- [x] 0.3 Scaffold `frontend/` with Vite + React + TypeScript (`strict: true`). Add dependencies: `pdfjs-dist`, `pdf-lib`, `@pdf-lib/fontkit`, `konva`, `react-konva`, `zustand`, `zundo`, `idb`.
- [x] 0.4 Scaffold `backend/pyproject.toml` (Python 3.12) with the dependency list from Section 16.1. Generate a lock file with exact versions (`backend/requirements.lock`, via `uv pip compile`).
- [x] 0.5 Configure linting and formatting: oxlint (the Vite template default) + Prettier for the frontend, Ruff + mypy for the backend.
- [x] 0.6 Add a root `README.md` with the one-command start (`docker compose up --build`) and the `mkdir -p storage` prerequisite.

**Exit check:** `npm run build` succeeds in `frontend/`, and `pip install -e .` succeeds in `backend/`. *(Passed.)*

---

## M1. Backend foundation

- [x] 1.1 `app/config.py`: `Settings` (pydantic-settings) covering every variable in Section 10.2, including `WORKER_OCR_MEMORY_LIMIT_MB`.
- [x] 1.2 `app/schemas.py`: copy the models from Section 15.1 (`TaskType`, `JobStatus`, `ErrorCode`, the four options models, `ErrorEnvelope`, `JobCreatedResponse`, `JobStatusResponse`).
- [x] 1.3 `app/errors.py`: `AppError` and `install_exception_handlers` (Section 15.2). Map validation errors to `422 INVALID_OPTIONS` and unhandled exceptions to `500 INTERNAL_ERROR`. Attach `request_id` to every error.
- [x] 1.4 `app/main.py`: app factory, `X-Request-ID` middleware, CORS from `CORS_ORIGINS`, `Cache-Control: no-store` on job routes, structured JSON logging (never log document content or redaction coordinates).
- [x] 1.5 `app/storage.py`: the only module that touches `STORAGE_DIR`. Functions: `job_dir(job_id)` (validates UUIDv4 and returns a path under `jobs/`), atomic write helpers (`.tmp` then rename), `write_meta`, `trash_and_delete`, `disk_free_bytes`.
- [x] 1.6 `app/jobs_store.py`: Redis access for `job:{id}`, `job:{id}:cancel`, `job:{id}:hb` (Section 15.4). Include the Lua compare-and-set `queued -> processing` and `queued -> cancelled`. Set the 65-minute TTL on every state change.
- [x] 1.7 `GET /healthz` and `GET /readyz` (Redis ping, `STORAGE_DIR` writable, free disk above threshold).

**Exit check:** the API starts, `/healthz` and `/readyz` return 200 against a local Redis, and an invalid request returns the Section 8.1 envelope.

---

## M2. Job API (gateway)

- [x] 2.1 Request-size middleware: reject `Content-Length` over `MAX_UPLOAD_MB + 1 MB` with `413 FILE_TOO_LARGE`, and count streamed bytes when no length is sent (Section 15.5).
- [x] 2.2 `POST /api/v1/jobs/{task_type}`: parse `task_type` as a string and return `404 UNKNOWN_TASK_TYPE` for unknown values. Parse `options` JSON and validate with `OPTIONS_MODEL[task_type]`.
- [x] 2.3 Stream `file` to `input.pdf.tmp` (or `input.html.tmp` for `html-to-pdf`) in 1 MiB chunks with a size cap, then rename. Check the `%PDF-` magic bytes (`415 INVALID_FILE_TYPE`).
- [x] 2.4 Encryption and openability check (Section 6.1, step 4): `check_pdf_openable` with `fitz`/`pymupdf` in `run_in_threadpool`. Raise `422 PDF_ENCRYPTED_UNSUPPORTED` when `is_encrypted or needs_pass`, and `422 PDF_CORRUPT` when the file cannot be opened. Delete the job directory on rejection.
- [x] 2.5 Backpressure: `503 QUEUE_FULL` with `Retry-After` above `MAX_QUEUE_DEPTH`. Per-IP rate limit returning `429 RATE_LIMITED`. Free-disk check returning `503`.
- [x] 2.6 Create the job: `uuid.uuid4()`, write `options.json` and `meta.json`, set Redis state `queued`, enqueue to ARQ with `_job_id=job_id`. Roll back (delete the directory) and return `503 ENQUEUE_FAILED` if enqueue fails. Return `202` with `Location` and `Retry-After` headers.
- [x] 2.7 `GET /api/v1/jobs/{job_id}`: validate UUIDv4 (`400 INVALID_JOB_ID`), return `JobStatusResponse`, return `404 JOB_NOT_FOUND` or `410 JOB_EXPIRED`. Apply the `WORKER_LOST` rule (Section 7.4: `processing`, heartbeat key missing, `started_at` older than 30 s).
- [x] 2.8 `GET /api/v1/jobs/{job_id}/result`: `FileResponse` with `Content-Disposition`, `Range` support, and the `409 JOB_NOT_READY`, `409 JOB_FAILED`, `409 JOB_CANCELLED`, `410 JOB_EXPIRED` cases.
- [x] 2.9 `DELETE /api/v1/jobs/{job_id}`: queued (compare-and-set to `cancelled`, ARQ abort, delete files), processing (set cancel flag), terminal (delete files, mark `expired`). Idempotent, returns `204`.

**Exit check:** with a stubbed worker, a submitted job moves through `queued`, the status and result routes return the documented codes, and an encrypted PDF is rejected with `PDF_ENCRYPTED_UNSUPPORTED`.

---

## M3. Worker, subprocess supervision, and cleanup

- [x] 3.1 `app/services/base.py`: `BasePdfService`, `ServiceResult`, `ServiceError`, `JobCancelled` as in Section 15.3.
- [x] 3.2 Subprocess launch with `asyncio.create_subprocess_exec(..., start_new_session=True)`, scrubbed environment, rlimits (`RLIMIT_AS`, `RLIMIT_CPU`, `RLIMIT_NOFILE`, `RLIMIT_CORE`). *Decision: the limits are applied at child startup in `app/tasks/_common.py` (POSIX only), not through `preexec_fn`, which is unsafe in a threaded parent. Windows local dev uses `CREATE_NEW_PROCESS_GROUP` and skips rlimits.*
- [x] 3.3 Timeout handling: wall-clock timeout of `JOB_TIMEOUT_SECONDS`, then `_kill_group` (`os.killpg` SIGTERM, 5 s grace, SIGKILL; Windows: `taskkill /T`, then `/T /F`). Map to `TIMEOUT`. SIGXCPU also maps to `TIMEOUT`.
- [x] 3.4 `_watch` loop: 1 s cancel polling, 10 s heartbeat refresh (`job:{id}:hb`, 30 s TTL), plus one refresh at spawn. On cancel the main path kills the group and raises `JobCancelled`. Redis errors while polling are logged and polling continues.
- [x] 3.5 Result mapping: validate `output.pdf` exists and starts with `%PDF-`. Map `error.json` codes, `SIGKILL` to `OUT_OF_MEMORY`, everything else to `TASK_ERROR`.
- [x] 3.6 `app/services/__init__.py`: `SERVICES` registry (empty until M4). *Decision: no placeholder entrypoints under `app/tasks/`; the pipeline is tested with the test-only child `tests/child_tasks.py`.*
- [x] 3.7 `app/worker.py`: `run_job` (Section 15.4) and `WorkerSettings` (`max_tries=1`, `allow_abort_jobs=True`, `job_timeout = JOB_TIMEOUT_SECONDS + 10`).
- [x] 3.8 `app/cleanup.py` and the cron `purge_expired_jobs` (in `app/worker.py`) every 5 minutes, also at startup (Section 5.6): skip `processing` jobs (atomic `JobsStore.try_expire`), rename to `trash/` before `rmtree`, remove orphan directories using mtime, set Redis `expired`. Counts are logged; metrics wait for 3.9.
- [ ] 3.9 Metrics endpoint with the counters in Section 8.4 (`jobs_submitted_total`, `jobs_completed_total`, `job_duration_seconds`, `queue_depth`, `job_timeouts_total`, `storage_bytes_used`, `jobs_purged_total`). *Deferred to the observability/Docker milestone.*

**Exit check:** using a placeholder task that sleeps, a job past 120 s ends as `failed/TIMEOUT` and `ps` shows no surviving child or grandchild processes. A cancel request kills the process group within about 1 s. Backdated job directories are removed by the cron. *Covered locally by `tests/test_service_base.py` (short timeout, psutil process checks) and `tests/test_cleanup.py`. The POSIX-only signal tests and the full 120 s check against `ps` still need a Linux/Docker run.*

---

## M4. Task implementations

Each task is independent. Suggested order is by dependency weight, lightest first.

- [x] 4.1 `app/tasks/html_to_pdf.py` and `HtmlToPdfService`: WeasyPrint render with `@page` size and margin from options, `base_font` rule, 5 MB input cap, and the `deny_fetcher` that only allows `data:` URLs (Section 15.3). *Decision: WeasyPrint 70 requires a `URLFetcher` subclass, not a plain function, so the fetcher subclasses it and calls `check_url_allowed` before anything is opened. HTML is rendered from a string with no `base_url`, and the generated PDF is capped at 100 MB.*
- [x] 4.2 `app/tasks/redact.py` and `RedactService`: the five steps in Section 15.3 (rotation matrix mapping, clip to page, `apply_redactions`, metadata scrub, verification on the saved file). Fail with `PAGE_OUT_OF_RANGE` and `REDACTION_VERIFY_FAILED` as specified. *Also: `RedactService.postcheck` fails with `TASK_ERROR` and deletes `output.pdf` if the output carries `/Encrypt`. Regions that are empty after clipping are skipped silently. Decision: instead of `rect * page.rotation_matrix`, each page is set to `/Rotate 0` while redacting and verifying, then restored. At rotation 0 the canonical, annotation, and text-extraction spaces are identical, so the mapping can't disagree with PyMuPDF's conventions (the matrix version left text on rotated pages).*
- [x] 4.3 `app/tasks/compress.py` and `CompressService`: presets table, image downsampling and JPEG re-encode, pikepdf stream optimization, `no_gain` fallback with `result.json`.
- [x] 4.4 `app/tasks/ocr.py` and `OcrService`: `ocrmypdf.ocr(...)` call, exception mapping, language precheck cached at startup. *Decision: the `tesseract --list-langs` result is cached per worker process on first use (`lru_cache`), not read eagerly at startup. `OcrService.memory_limit_mb()` returns `WORKER_OCR_MEMORY_LIMIT_MB`.*
- [x] 4.5 Every task rejects encrypted input with `PDF_ENCRYPTED_UNSUPPORTED` and writes `error.json` for handled failures (child contract, Section 15.3). *Shared helpers `check_not_encrypted` and `open_input_pdf` in `app/tasks/_common.py`. Owner-password-only files are rejected too, matching the gateway.*
- [x] 4.6 Create fixture PDFs under `backend/tests/fixtures/`: a scanned page, an image-heavy file, a text PDF with known strings (and a rotated variant), an encrypted PDF, a corrupt file, and sample HTML including one that references `http://` and `file://` URLs. *Decision: fixtures are generated in code by `backend/tests/pdfs.py` (text PDF with known strings at all four rotations, image-heavy PDF with and without a soft mask, encrypted, owner-password-only, corrupt, sample and hostile HTML) instead of committed binaries under `tests/fixtures/`. They are small, deterministic, and readable in the test that uses them. The scanned-page fixture (`make_scanned_pdf`, an image-only page of known words) was added in M5.*
- [x] 4.7 Integration checks per Section 11: redacted text is absent from `get_text()` and from the raw output bytes (including on a rotated page), compressed output is smaller, OCR output has searchable text, the HTML fixture renders without any network or file fetch. *Redaction and compression run for real (PyMuPDF, pikepdf) on Windows. OCR is tested against a fake `ocrmypdf` module. The real WeasyPrint render test skips itself when the native libraries are missing. The real OCR searchable-text test (`test_real_ocr_adds_searchable_text`) and the real WeasyPrint render skip without the native tools and run in `docker compose run --rm backend-test` (M5).*

**Exit check:** each of the four tasks produces a valid `output.pdf` from its fixture through the real worker, and the failure fixtures return the documented error codes. *Covered locally by `tests/test_task_redact.py`, `tests/test_task_compress.py`, `tests/test_task_html_to_pdf.py`, `tests/test_task_ocr.py`, and `tests/test_services.py`. Redact and compress also run through the real `BasePdfService` subprocess. OCR and HTML-to-PDF through the real worker need the Docker image (M5).*

---

## M5. Containers and orchestration

- [ ] 5.1 `backend/Dockerfile` exactly as in Section 16.1 (`python:3.12-slim`, `tesseract-ocr`, `ghostscript`, `libpango-1.0-0`, `libharfbuzz0b`, plus the listed support packages). Non-root user with UID 1000. *Written (M5), not yet built. Decisions: base pinned to `python:3.12-slim-bookworm`; `pngquant` added (OCR `optimize` 2 and 3); build args `TESSERACT_LANGS` (default `eng`), `APP_UID`/`APP_GID` (default 1000); stages `base`, `dev` (test tools + `tests/`), `runtime` (default, last). `backend/.dockerignore` keeps the Windows `.venv` out of the build context.*
- [ ] 5.2 `frontend/Dockerfile` (Section 16.2) and Vite proxy configuration: `/api` to `VITE_API_PROXY_TARGET`. *Dockerfile unchanged from M0; `frontend/.dockerignore` added. Not yet built.*
- [ ] 5.3 `docker-compose.yml` as in Section 16.3: services `redis`, `backend-api`, `backend-worker`, `frontend`, the `internal` and `edge` networks, and the `./storage:/app/storage` bind mount. *Written (M5), not yet run. Additions: shared env block with `${VAR:-default}` overrides from `.env` (`.env.example`), `MIN_FREE_DISK_MB`, `WATCHFILES_FORCE_POLLING` for `--reload` on Windows bind mounts, explicit `runtime` target, `cap_drop: [ALL]` + `no-new-privileges` (redis keeps `CHOWN`/`SETUID`/`SETGID` for its entrypoint; `read_only` + tmpfs deferred to 12.1), and a `backend-test` service (profile `test`, `network_mode: none`).*
- [ ] 5.4 Verify the worker has no outbound network: from inside `backend-worker`, an HTTP request to an external host must fail. *Command in README "M5 verification".*
- [ ] 5.5 Verify healthchecks (`/readyz`, `redis-cli ping`, `arq --check`) and that `docker compose up --build` brings all four services up from a clean checkout. *Command in README "M5 verification". Also run `docker compose run --rm backend-test`: it covers the POSIX-only M3 tests and the real OCR (scanned fixture, deskew, `pngquant`) and WeasyPrint M4 tests.*

**Exit check:** a `curl` upload to `http://localhost:8000/api/v1/jobs/compress` returns `202`, and the status route reaches `completed` with the output visible under `./storage/jobs/{job_id}/`.

---

## M6. Frontend foundation: types, coordinates, store

- [x] 6.1 `src/types/`: `ids.ts`, `workspace.ts`, `annotations.ts`, `pdfWorker.ts` exactly as in Section 14.
- [x] 6.2 `src/utils/coordinates.ts`: implement Section 13.3 and 13.4 (rotation transforms, rect and polyline helpers, `screenAngle`, `roundPt`, and the pdf-lib flip helpers).
- [x] 6.3 Property tests for the coordinate module (the design's Section 11 requirement): round-trip `pxToPt(ptToPx(p)) == p` for all four rotations and several zooms, rect round-trip, and the worked values in Section 13.2 and 13.4. *`src/utils/coordinates.test.ts` with `fast-check`. Test tooling added: `vitest`, `fast-check`, `fake-indexeddb` (dev dependencies), `npm run test`.*
- [x] 6.4 `src/store/bufferRegistry.ts`: `Map<SourceId, ArrayBuffer>` with `put`, `get`, `drop`, `dropAllExcept`.
- [x] 6.5 `src/store/editorStore.ts`: Zustand + Zundo with `partialize` limited to `pages`, `pageOrder`, `annotations`, reference `equality`, `limit: 100`, and the `revision` bump subscriber (Section 14.2). Export `clearHistory()`. *Decisions: only the 6.6 actions exist now (`openFile`/`mergeFile` in M7/M8, job actions in M10). Added `replaceWorkspace` (load without a revision bump, history cleared, `jobLock` from `pendingJob`), `setView`, `setPersistence`, and `undo()`/`redo()` helpers that do nothing while `jobLock` is true. Every edit is a no-op while `jobLock` is true.*
- [x] 6.6 Store actions: `movePages`, `rotatePages`, `deletePages` (removes the pages' annotations in the same update), `addAnnotation`, `updateAnnotation`, `removeAnnotations`. Each returns new immutable objects so Zundo's equality check works. *`movePages(ids, toIndex)`: `toIndex` is the insertion index after the moved pages are removed; moved pages keep their document order. Edits that change nothing create no history entry. `updateAnnotation` never changes `id`, `type`, `pageId`, or `createdAt`.*
- [x] 6.7 `src/store/persistence.ts`: IndexedDB database `pdf-editor` with stores `workspaces`, `buffers`, `assets` (Section 4.5). Debounced (500 ms) workspace saves, immediate buffer writes, `navigator.storage.persist()`, and `QuotaExceededError` handling that disables autosave and shows a message. *Decisions: the last workspace id is kept in `localStorage` (`pdf-editor:lastWorkspaceId`), so the three-store layout is unchanged. The quota message is recorded in `persistence.error` in the store; the banner that shows it is rendered in M7.*
- [x] 6.8 Load flow: restore the last workspace and its buffers on startup, garbage-collect unreferenced sources, and resume any `pendingJob` (Section 7.4). *`src/store/loadWorkspace.ts` + `src/store/bootstrap.ts` (called from `main.tsx`: restore, then start autosave). Sources referenced by pages or by `preJobSnapshot` are kept; others are removed from `sources`, IndexedDB, and the registry. A `pendingJob` restores `jobLock = true`; polling it is wired in M10. Missing buffers are reported for M7 to show.*

**Exit check:** unit tests for coordinates pass. In a scratch test, undo and redo of `movePages`, `rotatePages`, and `deletePages` restore state without any `ArrayBuffer` appearing in a Zundo snapshot. *Covered by `src/utils/coordinates.test.ts` and `src/store/editorStore.test.ts` ("exit check" case), plus `bufferRegistry`, `persistence`, and `loadWorkspace` tests.*

---

## M7. PDF loading and viewer

- [ ] 7.1 `src/workers/pdf.worker.ts` skeleton and `PdfWorkerClient` (typed `call<K>`, id-to-promise map, transfer support). Implement `LOAD_SOURCE`, `DROP_SOURCE`, `EXTRACT_PAGE_META`, and `CANCEL`.
- [ ] 7.2 `EXTRACT_PAGE_META` with pdf-lib: page count, unrotated CropBox size, CropBox origin, intrinsic `/Rotate`. Map `EncryptedPDFError` to `PDF_ENCRYPTED_UNSUPPORTED`.
- [ ] 7.3 `openFile(file)`: read the file, compute SHA-256, run `EXTRACT_PAGE_META`, also catch pdf.js `PasswordException`, register the source in the registry, IndexedDB, and store, then create `PageNode`s with new `pageId`s (Section 14.5). Show the "password-protected" message for rejected files.
- [ ] 7.4 pdf.js integration: load each source with `pdfjs-dist` and its worker, render a `PageNode` using `sourceIndex` and the node's absolute `rotation`.
- [ ] 7.5 Virtualized viewport (Section 4.1): placeholder sizing from `PageNode` geometry, ±2 page render buffer, `devicePixelRatio × zoom` canvas backing store, `RenderTask` cancellation, canvas and `page.cleanup()` release on eviction.
- [ ] 7.6 Zoom and page navigation controls. Track `currentPageId` from scroll position.
- [ ] 7.7 Thumbnail strip using `RENDER_THUMBNAIL` (OffscreenCanvas in the worker, main-thread fallback).
- [ ] 7.8 Soft warning when a document exceeds 250 pages (`PAGE_COUNT_WARNING_THRESHOLD`): dismissible banner, no blocked actions. Applies on open and on merge.

**Exit check:** a 200-page PDF scrolls smoothly with a bounded number of live canvases, and an encrypted PDF is rejected before anything is stored.

---

## M8. Page operations

- [ ] 8.1 UI for reorder (drag in the thumbnail strip), rotate left and right, and delete, wired to the store actions. Support multi-select.
- [ ] 8.2 `mergeFile(file, atIndex)`: same validation as `openFile`, new source, new `pageId`s, pages inserted at the chosen index.
- [ ] 8.3 `EXPORT_PDF` in `pdf.worker.ts`: group consecutive pages by source, `copyPages`, `setRotation(degrees(node.rotation))`, save with object streams. Implement `mode: "job"` (no annotations).
- [ ] 8.4 Undo and redo UI (buttons plus keyboard shortcuts) bound to `useEditorStore.temporal`.
- [ ] 8.5 A notice that merging or exporting drops outlines, named destinations, and form fields (Section 14.4).

**Exit check:** reorder, rotate, delete, and merge update the viewer immediately with no PDF reload. Exporting then reopening the result in another viewer shows the same page order and rotation.

---

## M9. Annotation overlay

- [ ] 9.1 Per-page Konva `Stage` mounted and unmounted with the viewport virtualization. Stage size is `displaySizePt × zoom`.
- [ ] 9.2 Rendering of every `AnnotationItem` type through the coordinate helpers, at all four rotations.
- [ ] 9.3 Text box tool: create, edit (commit on blur), move, resize. Commit one store update per gesture.
- [ ] 9.4 Highlight tool (multiply blend, one rectangle per drag), including multiple rects per annotation.
- [ ] 9.5 Freehand tool: collect points in a local ref, apply smoothing, commit once on pointer-up with `roundPt`.
- [ ] 9.6 Image signature tool: upload PNG or JPEG, store the Blob in the `assets` store, place, move, resize, and rotate about the center.
- [ ] 9.7 Redaction box tool: draw boxes that render as a distinct "pending redaction" style. They are annotations only until a `redact` job succeeds.
- [ ] 9.8 Selection, delete key, z-order, and inspector controls (color, font size, stroke width, opacity).
- [ ] 9.9 Verify the overlay stays aligned after reorder, rotate, delete-and-undo, and zoom.

**Exit check:** annotations drawn at rotation 0 stay on the same visual location when the page is rotated, and stored JSON contains only unrotated top-left points (inspect IndexedDB).

---

## M10. Job client and server integration

- [ ] 10.1 `src/jobs/apiClient.ts`: typed fetch wrapper, a single `ApiError` type with `code`, `message`, `retryable`, `requestId`. Generate TypeScript types from the FastAPI OpenAPI schema (Section 11, contract tests).
- [ ] 10.2 `submitJob`: export the current document with `EXPORT_PDF` (`mode: "job"`), build the multipart request (`file` + `options`), save `pendingJob` (with `baseRevision`, `pageIds`, `redactionBoxIds`) to IndexedDB, set `jobLock`.
- [ ] 10.3 Polling: 1 s start, ×1.5 backoff to 5 s, ±20% jitter, `AbortSignal` support, 5-minute client ceiling.
- [ ] 10.4 Result handling: download, validate the `%PDF-` header, run `EXTRACT_PAGE_META`, call `applyJobResult` (Section 14.3). Issue `DELETE /jobs/{id}` after a successful download.
- [ ] 10.5 Implement `applyJobResult`: validation (`RESULT_MISMATCH`), source registration, page remapping, and the task-specific branches. For `redact`: remove submitted boxes and enclosed annotations, drop all other sources from memory and IndexedDB, set `preJobSnapshot = null`. For `ocr` and `compress`: keep `preJobSnapshot`. Call `clearHistory()` for every task.
- [ ] 10.6 `revertLastJob()` for `ocr` and `compress`.
- [ ] 10.7 UI: toolbar actions for OCR (language picker), Compress (preset), Redact (apply pending boxes), HTML to PDF (HTML editor or file picker, result opens as a new workspace). Progress banner with a Cancel button that calls `DELETE`.
- [ ] 10.8 Error UX per Section 8.3: toast for transient errors, banner for job failures with the stable error code. Retry only `retryable` errors, at most 3 times with backoff.
- [ ] 10.9 Resume after reload (Section 7.4): completed jobs download and apply, failed or expired jobs clear `pendingJob`, and a changed `revision` offers "open as new document".

**Exit check:** each task type round-trips through the running stack. After a redact job, the pre-redaction bytes are absent from the registry and IndexedDB, and undo does nothing.

---

## M11. Export and flattening

- [ ] 11.1 `EXPORT_PDF` `mode: "download"`: flatten annotations using the table in Section 13.4. Skip `redaction_box`.
- [ ] 11.2 Text flattening with `textBaselineToPdfLib`, standard fonts for `helvetica`, `times`, `courier`, and an embedded Noto Sans (via `@pdf-lib/fontkit`) for `noto_sans`.
- [ ] 11.3 Highlight (multiply blend), freehand (`drawSvgPath` anchored at the top-left of the CropBox), and image signature (`imageOriginForPdfLib`, `rotate: degrees(-rotation)`).
- [ ] 11.4 Download button that triggers a Blob download of the flattened PDF.
- [ ] 11.5 Visual verification: export pages at rotations 0, 90, 180, and 270, with a non-zero CropBox offset, and compare against the on-screen overlay.

**Exit check:** the downloaded PDF shows every annotation in the same place as the editor, in at least two other PDF viewers.

---

## M12. Hardening and acceptance

- [ ] 12.1 Security review against Section 9: container non-root, read-only root filesystem where possible, dropped capabilities, worker without network, path handling, WeasyPrint fetcher.
- [ ] 12.2 Resilience tests from Section 11: timeout leaves no processes, TTL purge with backdated `meta.json`, killing the worker mid-job yields `WORKER_LOST`, Redis restart behavior with AOF.
- [ ] 12.3 End-to-end Playwright flows with the API mocked: open, edit, annotate, submit job, resume after reload.
- [ ] 12.4 Performance pass: large PDF (500 pages) scroll, memory use of the viewer, IndexedDB write sizes.
- [ ] 12.5 Final documentation: README setup, environment variable reference, and a short operations note on the 60-minute artifact retention.

**Exit check:** all milestone exit checks pass on a clean checkout with `docker compose up --build`.
