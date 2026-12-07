# Hybrid PDF Editor: High-Level Design

Status: Draft v1
Scope: architecture, API contract, error handling, and cross-service data flow. Detailed class design and UI mockups are out of scope.

## 1. Goals and Non-Goals

### Goals
- Interactive editing (view, reorder, rotate, delete, merge, annotate) with no network round-trip.
- Heavy, CPU-bound operations (OCR, compression, true redaction, HTML-to-PDF) run on the server through an asynchronous job pipeline.
- The browser holds the working copy of the document. The server is stateless between jobs and keeps artifacts for at most 60 minutes.

### Non-Goals (v1)
- User accounts, multi-user collaboration, and server-side document storage.
- Editing existing PDF text content in place.
- Form-field authoring and digital signatures (cryptographic). Image signatures are visual only.

### Assumptions
- No user authentication in v1 (single-user, local-first personal project). Job IDs are cryptographically random UUIDv4 values (`uuid.uuid4()`, backed by `os.urandom`), so job URLs are unguessable and act as the capability token for status and result access. Add an auth layer before any shared or public deployment (Section 9).
- A single shared bind mount (`./storage:/app/storage`) is mounted by both the API and the worker. This limits v1 to one host. This is an accepted v1 constraint (Section 12).
- Password-protected PDFs are rejected, not handled. Both client and server return `PDF_ENCRYPTED_UNSUPPORTED` (Section 8.2).
- Every storage path in this document is relative to `STORAGE_DIR=/app/storage` inside the containers.

## 2. Monorepo Layout

```
hybrid-pdf-editor/
├── docker-compose.yml
├── design.md
├── frontend/                  # React + TypeScript + Vite SPA
│   ├── src/
│   │   ├── types/             # DocumentWorkspace, PageNode, AnnotationItem, worker protocol
│   │   ├── utils/
│   │   │   └── coordinates.ts # px <-> pt transforms, pdf-lib Y-flip (Section 13)
│   │   ├── store/             # Zustand + Zundo store, buffer registry, IndexedDB persistence
│   │   ├── pdf/               # pdfjs-dist loader, page renderer, virtual viewport
│   │   ├── annotations/       # Konva overlay and tools
│   │   ├── jobs/              # job client: submit, poll, download, cancel
│   │   └── workers/
│   │       └── pdf.worker.ts  # pdf-lib export/merge, thumbnails, page metadata
│   └── vite.config.ts
├── storage/                   # bind-mounted job volume (git-ignored)
└── backend/                   # Python 3.12
    ├── app/
    │   ├── main.py            # FastAPI app factory, middleware, exception handlers
    │   ├── config.py          # Settings (pydantic-settings)
    │   ├── schemas.py         # Pydantic v2 models (Section 15)
    │   ├── errors.py          # AppError hierarchy and exception handlers
    │   ├── middleware.py      # X-Request-ID, request-size limit, Cache-Control: no-store (ASGI)
    │   ├── logging_config.py  # JSON log formatter with an allow-list of fields
    │   ├── storage.py         # only module that touches STORAGE_DIR
    │   ├── pdf_checks.py      # check_pdf_openable (encryption / corruption), shared by gateway and worker
    │   ├── jobs_store.py      # Redis job-state access
    │   ├── queue.py           # thin ARQ wrapper: enqueue, abort, queue depth
    │   ├── api/deps.py        # FastAPI dependencies, rate limit, backpressure
    │   ├── api/health.py      # /healthz, /readyz
    │   ├── api/jobs.py        # /api/v1/jobs routes
    │   ├── services/          # BasePdfService + Ocr/Compress/Redact/HtmlToPdf services
    │   ├── tasks/             # subprocess entrypoints: python -m app.tasks.<name> <job_dir>
    │   ├── worker.py          # ARQ WorkerSettings, run_job, cleanup cron
    │   └── cleanup.py         # TTL purge logic
    ├── pyproject.toml
    └── Dockerfile             # python:3.12-slim + tesseract, ghostscript, pango, harfbuzz
```

## 3. System Architecture

```mermaid
flowchart LR
    subgraph Browser["Browser (zero-latency path)"]
        UI["React SPA"]
        PJS["pdfjs-dist<br/>render + virtual scroll"]
        PL["pdf-lib<br/>reorder / rotate / delete / merge"]
        KV["Konva overlay<br/>text / highlight / ink / signature"]
        IDB[("IndexedDB<br/>PDF ArrayBuffer + annotation JSON")]
        JC["Job client<br/>submit / poll / download"]
        UI --> PJS
        UI --> PL
        UI --> KV
        UI <--> IDB
        UI --> JC
    end

    subgraph Server["Server (heavy-processing path)"]
        GW["FastAPI gateway<br/>validate, store input, enqueue"]
        R[("Redis<br/>ARQ queue + job state")]
        W["ARQ worker<br/>supervisor"]
        SUB["Isolated subprocess<br/>ocrmypdf / PyMuPDF / pikepdf / WeasyPrint"]
        FS[("Shared ephemeral disk<br/>/app/storage/jobs/{job_id}/")]
        CRON["Cleanup cron<br/>purge &gt; 60 min"]
        GW -- "write input" --> FS
        GW -- "enqueue + status" --> R
        R -- "dequeue" --> W
        W -- "spawn, 120 s timeout" --> SUB
        SUB <-- "read input / write output" --> FS
        W -- "update status" --> R
        CRON --> FS
        CRON --> R
    end

    JC -- "POST /api/v1/jobs/{task_type}" --> GW
    JC -- "GET status (poll)" --> GW
    JC -- "GET result" --> GW
```

### Ownership split

| Concern | Client | Server |
|---|---|---|
| Parse and render PDF | `pdfjs-dist` | |
| Page reorder, rotate, delete, merge | `pdf-lib` | |
| Annotations (text, highlight, ink, image signature) | Konva overlay | |
| Persist working copy | IndexedDB | |
| OCR (searchable text layer) | | `ocrmypdf` (Tesseract + Ghostscript) |
| Compression | | `PyMuPDF` + `pikepdf` |
| True redaction | | `PyMuPDF` |
| HTML/CSS to vector PDF | | `WeasyPrint` |

Rule of thumb: anything that finishes interactively in the browser stays there. Anything needing native binaries, more than a few seconds of CPU, or irreversible content removal goes to the server.

## 4. Client Design

### 4.1 Rendering (pdfjs-dist)
- Parse in a pdf.js worker. Never block the main thread.
- Virtualized viewport: only pages intersecting the viewport plus a buffer of ±2 pages hold a rendered canvas. Other pages render as fixed-size placeholders sized from page dimensions, so the scrollbar stays stable.
- Render at `devicePixelRatio × zoom`. Cancel in-flight `RenderTask`s when a page leaves the buffer. Release canvases and call `page.cleanup()` on eviction.
- Thumbnail strip uses the same virtualization with a small-scale render queue.

### 4.2 Page manipulation (pdf-lib)
- Operations: reorder, rotate (±90°, stored in the page `/Rotate`), delete, and merge (copy pages from another loaded PDF with `copyPages`).
- Edits are **virtual**. Reorder, rotate, delete, and merge only change the `PageNode` list in the store (Section 14). The PDF binaries are not rewritten on each edit. `pdf-lib` materializes the result in `pdf.worker.ts` when the user downloads the file or submits a server job (`EXPORT_PDF`). This keeps undo/redo cheap and keeps `ArrayBuffer`s out of undo snapshots.
- pdf.js renders each `PageNode` from its source buffer, using the node's `rotation`, so the viewer never reloads after an edit.
- Annotations follow their pages through stable `pageId`s (Section 14).
- Encrypted PDFs are rejected at load time with `PDF_ENCRYPTED_UNSUPPORTED`, with no password prompt in v1 (Section 14.5). The server repeats the check on upload.

### 4.3 Annotation overlay (Konva.js)
- One Konva `Stage` per visible page, stacked above the pdf.js canvas. Stages are created and destroyed together with the page virtualization.
- Tools: text box, highlight (rect, multiply blend), freehand ink (polyline with smoothing), image signature (PNG/JPEG, `Konva.Image`).
- **Coordinate model.** All stored coordinates use a single canonical space:
  - Unit: PDF points (1 pt = 1/72 inch), i.e. 72 DPI.
  - Origin: top-left of the page.
  - Y axis: pointing down.
  - Reference frame: the page's **unrotated** CropBox (the page as stored, before applying `/Rotate`).
  - Zoom and device pixels never appear in stored data.
- Transform pipeline (per page): stored point (pt, unrotated, top-left) → rotate by `PageNode.rotation` → multiply by `zoom` → screen pixels. The inverse is applied to pointer input. Both directions, with exact formulas, live in `frontend/src/utils/coordinates.ts` (Section 13).
- Rationale for top-left origin: it matches PyMuPDF's page space, so redaction rectangles need only the page rotation matrix on the server. The PDF-native bottom-left origin appears only when annotations are flattened with `pdf-lib` (Section 13.4).

### 4.4 Annotation and workspace data model
The authoritative TypeScript types (`DocumentWorkspace`, `PageNode`, `AnnotationItem`) are defined in Section 14.1. In short:
- Every annotation belongs to a stable `pageId`, never to a page index.
- `pageId` is assigned when a page enters the workspace and survives reorder, rotate, delete-undo, and replacement of the source PDF by a server job. Merging assigns new `pageId`s to the incoming pages.
- Deleting a page deletes its annotations in the same store transaction, so one undo step restores both.

### 4.5 Persistence (IndexedDB)
Database `pdf-editor`:

| Store | Key | Value |
|---|---|---|
| `workspaces` | `id` | Serialized `DocumentWorkspace` (pages, annotations, source metadata, `pendingJob`) |
| `buffers` | `[workspaceId, sourceId]` | PDF `ArrayBuffer` of one source document |
| `assets` | `assetId` | Signature image `Blob` |

- Writes are debounced (500 ms) for annotation edits and immediate for buffer replacement.
- Buffers are keyed by `sourceId`. A source is deleted when no `PageNode` references it and it is not the retained pre-job source (Section 14.3).
- Request `navigator.storage.persist()` on first save. Handle `QuotaExceededError` by showing a message and disabling autosave, not by dropping data silently.
- On load, if `pendingJob` exists, the client resumes polling it (Section 7.4).
- **Redaction exception:** after a successful redact job, the client deletes every pre-redaction source buffer from memory and IndexedDB and calls `clearHistory()` (Section 14.3). Keeping the pre-redaction PDF would defeat the purpose of redaction.

### 4.6 Job client
- `submitJob(taskType, blob, options)` builds the multipart request and stores `pendingJob` before the response is awaited (fall back on failure).
- Polling: start at 1 s, multiply by 1.5 up to 5 s, plus ±20% jitter. Stop on terminal state, on `AbortSignal`, or after a client-side ceiling of 5 minutes (server timeouts should have fired well before that).
- On `completed`: download the result, validate the `%PDF-` header, register it as a new source, remap `PageNode`s onto it, and reconcile annotations (Sections 7.3 and 14.3).
- The UI blocks conflicting local edits while a job is in flight (a read-only banner with a cancel button). This prevents the replaced buffer from silently discarding edits made after upload.

## 5. Backend Design

### 5.1 Components
- **FastAPI gateway:** validates requests, streams uploads to disk, enqueues ARQ jobs, serves status and results. The only PDF parsing it does is a metadata-only encryption and openability check on upload (Section 6.1, step 4).
- **ARQ worker:** one process pulls jobs from Redis. A `BasePdfService` subclass (Section 15.3) launches the actual task in a child process with `asyncio.create_subprocess_exec`, enforces the timeout, and reports status.
- **Redis:** ARQ queue plus job-state hashes (`job:{job_id}`).
- **Shared volume:** `/app/storage/jobs/{job_id}/`.

### 5.2 Job directory

```
/app/storage/jobs/{job_id}/
├── input.pdf        # (input.html for html-to-pdf)
├── options.json     # validated task options
├── output.pdf       # written to output.pdf.tmp then atomically renamed
└── meta.json        # created_at, task_type, sizes (for cleanup/debug; no content)
```

### 5.3 Task implementations

| `task_type` | Library | Behavior |
|---|---|---|
| `ocr` | `ocrmypdf` | `--skip-text` by default (`force` option available), languages from options, `--output-type pdf`, optional `--deskew`. Output is the original with an invisible text layer. |
| `compress` | `PyMuPDF`, `pikepdf` | Presets `low`, `medium`, `high`. Downsample images above a target DPI (PyMuPDF `Pixmap` resample + JPEG re-encode, skipping images with soft masks unless the preset allows), then `pikepdf` object-stream and stream recompression, drop unused objects, linearize optional. If the result is not smaller, return the original bytes and set `result.note = "no_gain"`. |
| `redact` | `PyMuPDF` | For each region: `page.add_redact_annot(rect)` then `page.apply_redactions(images=PDF_REDACT_IMAGE_PIXELS, graphics=PDF_REDACT_LINE_ART_IF_TOUCHED, text=PDF_REDACT_TEXT_REMOVE)`. Save with `garbage=4, deflate=True, clean=True`, then scrub metadata and XMP. Rectangles arrive in the canonical space (Section 13) and are mapped with `rect * page.rotation_matrix`. Optional fill color. |
| `html-to-pdf` | `WeasyPrint` | Renders HTML/CSS to a vector PDF with page size and margins from options. A custom `url_fetcher` denies all network and `file://` access except bundled fonts and `data:` URIs (SSRF and local-file-read prevention). Content with `<script>` is not executed (WeasyPrint does not run JS). |

Redaction must remove content, not paint over it. The task verifies success by re-extracting text inside each region with `page.get_text("text", clip=rect)` and failing the job (`REDACTION_VERIFY_FAILED`) if anything remains.

### 5.4 Execution isolation and timeout
- ARQ's job-level `job_timeout` is set to 130 s as a backstop. The authoritative limit is the 120 s subprocess timeout.
- The service starts the task with `asyncio.create_subprocess_exec(..., start_new_session=True)` (own process group, so `pgid == pid`), with:
  - `RLIMIT_AS` (memory, default 2 GiB) and `RLIMIT_CPU` applied through `preexec_fn`.
  - A scrubbed environment (no Redis URL or other secrets).
  - Working directory set to the job directory.
  - Network access removed at the container level for the worker (`HTML-to-PDF` fonts are bundled).
- On timeout the service calls `os.killpg(pgid, SIGTERM)`, waits 5 s, then `os.killpg(pgid, SIGKILL)`. This also reaps Ghostscript and Tesseract children. The job ends as `failed` with `TIMEOUT`.
- Task code runs in the child as `python -m app.tasks.<name> <job_dir>`. It reads `options.json`, writes `output.pdf.tmp`, then renames it. The child exits `0` on success. Non-zero exit codes map to error codes, and the child writes a one-line machine-readable `error.json`.
- Worker concurrency: `max_jobs = number of CPU cores / 2` (OCR is multi-threaded itself). Tune per deployment.

### 5.5 Job state machine

```mermaid
stateDiagram-v2
    [*] --> queued: POST accepted
    queued --> processing: worker picks up
    processing --> completed: output.pdf written
    processing --> failed: error / timeout / killed
    queued --> cancelled: DELETE
    processing --> cancelled: DELETE (kills process group)
    completed --> expired: TTL purge
    failed --> expired: TTL purge
    cancelled --> expired: TTL purge
    expired --> [*]
```

Redis hash `job:{job_id}`:

| Field | Description |
|---|---|
| `status` | `queued`, `processing`, `completed`, `failed`, `cancelled`, `expired` |
| `task_type` | `ocr`, `compress`, `redact`, `html-to-pdf` |
| `created_at`, `started_at`, `finished_at` | ISO 8601 UTC |
| `error_code`, `error_message` | set when `failed` |
| `input_bytes`, `output_bytes` | sizes |
| `note` | optional, for example `no_gain` |

Key TTL is `JOB_TTL_MINUTES + 5` (65 minutes by default), refreshed on each state change, so Redis never outlives the file artifacts by much. An absent key with no directory returns `404 JOB_NOT_FOUND`. An absent key with an existing directory is treated as expired, and the cleanup cron removes the directory.

### 5.6 TTL cleanup
- ARQ `cron` task `purge_expired_jobs` runs every 5 minutes.
- It scans `/app/storage/jobs/*`, and for each directory whose `meta.json.created_at` (fall back to directory mtime) is older than 60 minutes, and whose job is not in `processing` state (a processing job cannot exceed about 130 s, so this only matters across crashes), it deletes the directory with `shutil.rmtree` and sets Redis status to `expired`.
- Directories are deleted by renaming to `/app/storage/trash/{job_id}` first, then removing. This makes a concurrent download either see the full directory or a 404, not a partial one.
- Orphan handling: directories with no `meta.json` older than 60 minutes (crash between mkdir and write) are removed using directory mtime.
- Also run the purge once at worker startup to recover from downtime.
- Metrics: `jobs_purged_total`, `purge_duration_seconds`, `storage_bytes_used`.

## 6. API Contract

Base path `/api/v1`. All JSON responses use `application/json`. All errors use the envelope in Section 8.1. Every response carries `X-Request-ID`.

### 6.1 `POST /api/v1/jobs/{task_type}`
Create a job.

- Path parameter `task_type`: `ocr` | `compress` | `redact` | `html-to-pdf`.
- Content-Type: `multipart/form-data`.

| Part | Type | Required | Notes |
|---|---|---|---|
| `file` | binary | yes | `application/pdf` for all tasks except `html-to-pdf`, which takes `text/html` (UTF-8). Stored as `input.pdf` (or `input.html`). |
| `options` | `application/json` string | yes (may be `{}`) | Schema depends on `task_type`. |

Option schemas:

```jsonc
// ocr
{ "languages": ["eng", "deu"], "mode": "skip_text" /* skip_text | force */, "deskew": true, "optimize": 1 }

// compress
{ "preset": "medium" /* low | medium | high */, "target_dpi": 150, "jpeg_quality": 70 }

// redact  (coordinates: PDF points, 72 DPI, top-left origin, unrotated page space)
{
  "regions": [
    { "page": 0, "x": 72.0, "y": 100.5, "w": 200.0, "h": 14.0 }   // page is a 0-based index in the uploaded file
  ],
  "fill_color": "#000000"
}

// html-to-pdf
{ "page_size": "A4", "margin_mm": 15, "base_font": "Inter", "landscape": false }
```

Success: `202 Accepted`

```json
{ "job_id": "7b1f3f0e-9a5e-4a6d-8f2b-0a6c2d9a41e7", "status": "queued" }
```
Headers: `Location: /api/v1/jobs/{job_id}`, `Retry-After: 1`.

Validation (in order, fail fast, no job created). Cheap checks run before the upload is copied into the job directory; checks that need the file contents run after.
1. Request size: an ASGI middleware rejects `Content-Length` above `MAX_UPLOAD_MB + 1 MB` with `413 FILE_TOO_LARGE` before the body is read, and counts bytes for requests without a length (Section 15.5).
2. `task_type` known, else `404 UNKNOWN_TASK_TYPE`.
3. `options` parses and passes the Pydantic schema, else `422 INVALID_OPTIONS` with field-level `details`.
4. Redact regions: finite numbers, `w > 0`, `h > 0`, at most 5,000 regions (part of the schema in step 3). Page indexes against the real page count are validated by the worker (`PAGE_OUT_OF_RANGE`).
5. Per-IP rate limit, else `429 RATE_LIMITED` with `Retry-After`. Fixed one-minute window in Redis keyed by the socket peer address (`request.client.host`). `X-Forwarded-For` is not trusted in v1.
6. Queue depth below `MAX_QUEUE_DEPTH`, else `503 QUEUE_FULL` with `Retry-After`.
7. Free disk at or above `MIN_FREE_DISK_MB` (default 1024), else `503 QUEUE_FULL` with the message "storage full" and `Retry-After`.
8. Copy the upload to `input.pdf.tmp` (or `input.html.tmp`) with a running byte count against `MAX_UPLOAD_MB` (`413 FILE_TOO_LARGE`), then rename.
9. Magic bytes `%PDF-` within the first 1024 bytes (PDF tasks), else `415 INVALID_FILE_TYPE`. For `html-to-pdf`, the input must decode as UTF-8, else `415 INVALID_FILE_TYPE`.
10. PDF tasks only: encryption check. A thread-pool call opens the file with PyMuPDF (`check_pdf_openable` in `pdf_checks.py`) and rejects it with `422 PDF_ENCRYPTED_UNSUPPORTED` if `doc.is_encrypted` or `doc.needs_pass` is true. If PyMuPDF cannot open the file at all, return `422 PDF_CORRUPT`. This is the only place the gateway parses a PDF. It reads the trailer and page tree only, runs under the container memory limit, and the worker repeats the check before processing. PyMuPDF runs in-process in the gateway here, which is an accepted v1 risk for a single-user deployment (Section 9).

The job directory is deleted on any rejection in steps 8 to 10.

Behavior: generate `job_id = uuid4()`, create the directory, stream `file` to `input.pdf.tmp` and rename, write `options.json` and `meta.json`, set Redis state `queued`, enqueue to ARQ with `_job_id=job_id`, and return. If enqueue fails, delete the directory and return `503 ENQUEUE_FAILED`.

### 6.2 `GET /api/v1/jobs/{job_id}`
Poll status.

`200 OK`:
```json
{
  "job_id": "7b1f3f0e-9a5e-4a6d-8f2b-0a6c2d9a41e7",
  "task_type": "ocr",
  "status": "processing",
  "created_at": "2026-12-04T10:15:00Z",
  "started_at": "2026-12-04T10:15:02Z",
  "finished_at": null,
  "expires_at": "2026-12-04T11:15:00Z",
  "result_url": null,
  "error": null
}
```
When `completed`: `result_url = "/api/v1/jobs/{job_id}/result"` and `output_bytes` set (and `note` when applicable). When `failed`: `error = { "code": "TIMEOUT", "message": "...", "retryable": false }`.
Errors: `400 INVALID_JOB_ID` (not a UUID), `404 JOB_NOT_FOUND`, `410 JOB_EXPIRED`.

### 6.3 `GET /api/v1/jobs/{job_id}/result`
Download output.

- `200 OK`, `Content-Type: application/pdf`, `Content-Disposition: attachment; filename="result.pdf"`, `Content-Length`, served with `FileResponse` (streamed, supports `Range`).
- Errors: `404 JOB_NOT_FOUND`, `409 JOB_NOT_READY` (status `queued` or `processing`, with `Retry-After`), `409 JOB_FAILED` (with the stored error), `410 JOB_EXPIRED`.
- The result stays downloadable until TTL. There is no delete-on-read, so interrupted downloads can be retried.

### 6.4 `DELETE /api/v1/jobs/{job_id}`
Cancel a job and/or delete its artifacts early. This is an addition to the required contract and it lets the client remove sensitive documents immediately (especially after redaction).

- `queued`: remove from the queue (ARQ abort), mark `cancelled`, delete the directory.
- `processing`: set a cancel flag in Redis. The supervisor sees it within 1 s, kills the process group, and marks `cancelled`.
- terminal states: delete the directory and mark `expired`.
- `204 No Content`. Idempotent. `400 INVALID_JOB_ID` for malformed IDs (same as `GET`), `404 JOB_NOT_FOUND` for never-seen IDs (no Redis key and no directory).

### 6.5 `GET /healthz` and `GET /readyz`
- `/healthz`: process is up.
- `/readyz`: Redis reachable, `/app/storage` writable, free disk above threshold. Used by Docker healthchecks.

### 6.6 Conventions
- IDs are UUIDv4 and validated by regex before touching the filesystem (blocks path traversal).
- Timestamps are UTC ISO 8601.
- API is versioned in the path. Breaking changes require `/api/v2`.
- CORS: allow only the configured frontend origin. In dev, Vite proxies `/api` to the gateway, so CORS is not exercised.

## 7. Cross-Service Data Flow

### 7.1 Happy path (any heavy task)

```mermaid
sequenceDiagram
    autonumber
    participant UI as Browser UI
    participant IDB as IndexedDB
    participant GW as FastAPI gateway
    participant FS as /app/storage/jobs
    participant R as Redis (ARQ)
    participant W as ARQ worker
    participant P as Task subprocess

    UI->>UI: Export current buffer (pdf-lib save)
    UI->>IDB: Save pendingJob intent
    UI->>GW: POST /api/v1/jobs/{task_type} (file + options)
    GW->>GW: Validate size, magic bytes, options
    GW->>FS: Stream input.pdf, write options.json, meta.json
    GW->>R: HSET job:{id} status=queued; enqueue(_job_id=id)
    GW-->>UI: 202 {job_id, status: queued}
    UI->>IDB: Save pendingJob.jobId
    loop poll with backoff
        UI->>GW: GET /api/v1/jobs/{id}
        GW->>R: HGETALL job:{id}
        GW-->>UI: 200 {status}
    end
    R->>W: Dequeue job
    W->>R: status=processing
    W->>P: spawn (new process group, 120 s timeout)
    P->>FS: read input.pdf, options.json
    P->>FS: write output.pdf.tmp, rename to output.pdf
    P-->>W: exit 0
    W->>R: status=completed, output_bytes
    UI->>GW: GET /api/v1/jobs/{id}  (status=completed)
    GW-->>UI: 200 {result_url}
    UI->>GW: GET /api/v1/jobs/{id}/result
    GW->>FS: stream output.pdf
    GW-->>UI: 200 application/pdf
    UI->>UI: Validate %PDF-, register new source, remap pages, reconcile annotations
    UI->>IDB: Write new buffer revision, clear pendingJob
    UI->>GW: DELETE /api/v1/jobs/{id} (optional early cleanup)
```

### 7.2 Timeout and failure path

```mermaid
sequenceDiagram
    participant UI as Browser UI
    participant GW as FastAPI gateway
    participant W as ARQ worker
    participant P as Task subprocess
    participant R as Redis

    W->>P: spawn (timeout 120 s)
    Note over P: runs long
    W->>W: 120 s elapsed
    W->>P: SIGTERM to process group
    W->>P: SIGKILL after 5 s grace
    W->>R: status=failed, error=TIMEOUT
    UI->>GW: GET /api/v1/jobs/{id}
    GW-->>UI: 200 {status: failed, error: {code: TIMEOUT}}
    UI->>UI: Keep current buffer unchanged, show error, lift read-only lock
```

On any failure the client's working buffer and annotations are untouched.

### 7.3 Annotation reconciliation after buffer replacement

| Task | Page count/order | Annotation handling |
|---|---|---|
| `ocr` | unchanged | Keep all annotations as is. |
| `compress` | unchanged | Keep all annotations as is. |
| `redact` | unchanged | Remove every `redaction_box` annotation that was submitted. Remove any other annotation whose bounding box lies entirely inside a redacted region (it would otherwise visually reintroduce redacted content). Call `clearHistory()` and delete all pre-redaction source buffers (Section 14.3). |
| `html-to-pdf` | new document | Creates a new workspace tab (or is inserted/merged by user choice). The existing workspace is not replaced. |

The client verifies `pageCount(result) === pageCount(upload)` for `ocr`, `compress`, and `redact`. A mismatch aborts the swap with `RESULT_MISMATCH` and keeps the current buffer.

### 7.4 Resume and recovery
- Tab closed or reloaded mid-job: on startup the client reads `pendingJob` from IndexedDB and calls `GET /jobs/{id}`. `completed` leads to download and swap. `failed`, `404`, or `410` clears `pendingJob` and informs the user. `queued`/`processing` resumes polling.
- If the workspace changed after submission (the stored `pendingJob.baseVersion` differs from the current `workspace.version`, for example edits in another tab), the result is offered as "open as new document" instead of replacing the pages.
- Worker crash mid-job: ARQ retries are **disabled** for these jobs (`max_tries=1`) because the task is not guaranteed idempotent with respect to disk state, and the user can resubmit. While a task runs, the service refreshes the Redis key `job:{id}:hb` every 10 s with a 30 s TTL. The status endpoint marks a `processing` job `failed` with `WORKER_LOST` when that key is missing and `started_at` is more than 30 s old.
- Redis restarts: queue state is lost unless persistence is enabled. Compose enables AOF (`--appendonly yes`). Orphan directories are cleaned by TTL.

## 8. Error-Handling Strategy

### 8.1 Error envelope

```json
{
  "error": {
    "code": "INVALID_OPTIONS",
    "message": "options.regions[0].w must be greater than 0",
    "retryable": false,
    "request_id": "c3f1…",
    "details": [{ "loc": ["regions", 0, "w"], "msg": "must be > 0" }]
  }
}
```

`message` is human-readable and safe to display. It never includes file paths, stack traces, or document content.

### 8.2 Error catalogue

| Code | HTTP / where | Retryable | Cause and client action |
|---|---|---|---|
| `UNKNOWN_TASK_TYPE` | 404 | no | Bug in client. |
| `INVALID_JOB_ID` | 400 | no | Malformed ID. |
| `FILE_TOO_LARGE` | 413 | no | Show limit. Suggest compressing locally or splitting. |
| `INVALID_FILE_TYPE` | 415 | no | Not a PDF/HTML. |
| `INVALID_OPTIONS` | 422 | no | Show field errors. |
| `RATE_LIMITED` | 429 | yes | Honor `Retry-After`. |
| `QUEUE_FULL`, `ENQUEUE_FAILED` | 503 | yes | Retry with backoff (max 3). |
| `JOB_NOT_FOUND` | 404 | no | Clear `pendingJob`. |
| `JOB_EXPIRED` | 410 | no | Tell user to resubmit. |
| `JOB_NOT_READY` | 409 | yes | Keep polling. |
| `JOB_FAILED`, `JOB_CANCELLED` | 409 | no | Read the stored error (none for cancelled jobs). |
| `PDF_CORRUPT` | job `failed` | no | PyMuPDF/pikepdf could not open the file. Offer "repair" attempt in a later version. |
| `PDF_ENCRYPTED_UNSUPPORTED` | 422 on upload (also raised client-side, and by the worker as a job failure if it ever sees one) | no | Password-protected or encrypted PDF. v1 has no password flow. Tell the user to remove the password and retry. |
| `PAGE_OUT_OF_RANGE` | job `failed` | no | Redact region references a missing page. |
| `OCR_NO_LANGUAGE` | job `failed` | no | Requested Tesseract language not installed. |
| `REDACTION_VERIFY_FAILED` | job `failed` | no | Text remained inside a region after apply. Result is discarded, never delivered. |
| `TIMEOUT` | job `failed` | no (suggest smaller input/preset) | 120 s limit hit. |
| `OUT_OF_MEMORY` | job `failed` | no | Subprocess hit `RLIMIT_AS`. |
| `WORKER_LOST` | job `failed` | yes | Worker died. User may resubmit. |
| `TASK_ERROR` | job `failed` | no | Unclassified failure. Details are logged server-side only. |
| `INTERNAL_ERROR` | 500 | maybe | Unhandled exception in gateway. |
| `RESULT_MISMATCH` | client-side | no | Page count differs. Result discarded. |

### 8.3 Principles
1. **Fail closed, keep the user's data.** The client buffer is replaced only after a fully downloaded and validated result. Any failure leaves the current buffer intact.
2. **Validate at the trust boundary.** The gateway validates everything it can cheaply (size, type, options). The worker validates what needs a parse (page ranges, encryption).
3. **Two layers of errors.** HTTP errors describe a failed request. Job errors (`status: failed` + `error`) describe a failed execution. The client handles both through one `ApiError` type.
4. **Deterministic mapping.** The subprocess writes `error.json` with a code from the catalogue. The supervisor maps exit signals (`SIGKILL` from OOM, timeout flag) to `OUT_OF_MEMORY` and `TIMEOUT`. Anything else becomes `TASK_ERROR`.
5. **No sensitive data in logs.** Log `job_id`, `task_type`, sizes, durations, and error codes. Never log document content, file names, or redaction coordinates.
6. **Atomic writes** (`.tmp` + rename) for input, output, and state, so partial files are never read.
7. **Retries.** The client retries only `retryable` errors, at most 3 times with exponential backoff and jitter. The server does not auto-retry jobs.
8. **Client UX.** Non-blocking toast for transient errors, inline banner for job failures with the stable error code for support, and a "Cancel" action while a job is running.

### 8.4 Observability
- Structured JSON logs with `request_id` and `job_id`.
- Prometheus metrics: `jobs_submitted_total{task}`, `jobs_completed_total{task,status}`, `job_duration_seconds{task}`, `queue_depth`, `job_timeouts_total`, `storage_bytes_used`.
- Alert on queue depth, timeout rate, and disk usage above 80%.

## 9. Security Considerations
- **Capability URLs:** job IDs are `uuid.uuid4()` values (122 random bits from `os.urandom`). They are validated by regex and never derived from user input, so job URLs are unguessable. v1 has no user authentication (single-user, local-first). Add auth (OIDC/API key) and bind jobs to a principal before any shared or public deployment.
- **Gateway PDF parsing:** the upload-time encryption check opens the PDF with PyMuPDF inside the API process. It is limited to a thread-pool call that reads the trailer and page tree, under the API container's memory limit. If the gateway is ever exposed publicly, move this check into the sandboxed subprocess.
- **Untrusted PDFs:** parsers (MuPDF, Ghostscript, qpdf, Tesseract) have a history of memory-safety bugs. The mitigations are subprocess isolation, resource limits, a non-root container user, a read-only root filesystem with a writable `/app/storage` and `/tmp`, dropped capabilities, and no outbound network from the worker.
- **Ghostscript:** keep `-dSAFER` (the ocrmypdf default).
- **WeasyPrint input:** custom `url_fetcher` (Section 5.3). HTML is treated as untrusted, size-capped, and never rendered in the browser from the server response.
- **Path safety:** all file paths are built from a validated UUID plus constants. User-provided file names are never used on disk.
- **Upload limits:** streaming size cap, request timeout, and queue depth limits to prevent disk exhaustion. A disk-free check rejects new jobs with `503` below the threshold.
- **Redaction guarantees:** content removal plus verification (5.3), metadata scrub, and client-side deletion of pre-redaction buffers (4.5). The UI warns that only the server-redacted copy is safe to share.
- **Transport:** TLS terminated at the reverse proxy in production. `Cache-Control: no-store` on status and result responses.
- **Data retention:** artifacts live at most 60 minutes, and the client can delete them sooner with `DELETE`.

## 10. Deployment

### 10.1 Dockerfile and `docker-compose.yml`
The exact `backend/Dockerfile` and `docker-compose.yml` are specified in Section 16. Compose runs four services: `redis`, `backend-api`, `backend-worker`, and `frontend`. The job volume is the host bind mount `./storage:/app/storage`.

### 10.2 Configuration (environment variables)

| Variable | Default | Purpose |
|---|---|---|
| `REDIS_URL` | `redis://redis:6379/0` | ARQ + job state |
| `STORAGE_DIR` | `/app/storage` | Shared job volume (bind mount `./storage:/app/storage`) |
| `MAX_UPLOAD_MB` | `100` | Upload cap |
| `JOB_TIMEOUT_SECONDS` | `120` | Subprocess timeout |
| `JOB_TTL_MINUTES` | `60` | Artifact lifetime |
| `CLEANUP_INTERVAL_MINUTES` | `5` | Purge cron period |
| `WORKER_MAX_JOBS` | `2` | Concurrent tasks per worker |
| `WORKER_MEMORY_LIMIT_MB` | `2048` | `RLIMIT_AS` per task |
| `WORKER_OCR_MEMORY_LIMIT_MB` | `4096` | `RLIMIT_AS` for OCR tasks (Ghostscript and Tesseract reserve more address space) |
| `MAX_QUEUE_DEPTH` | `50` | Backpressure |
| `MIN_FREE_DISK_MB` | `1024` | New jobs are rejected with `503 QUEUE_FULL` ("storage full") below this free space; also checked by `/readyz` |
| `RATE_LIMIT_PER_MINUTE` | `20` | Per-IP submissions |
| `CORS_ORIGINS` | `http://localhost:5173` | Allowed origins |

### 10.3 Scaling path
- **Workers:** scale `worker` replicas horizontally. Replace the shared Docker volume with a network filesystem or object storage (S3 with a 60-minute lifecycle rule) once API and workers run on different hosts. The storage helper in `core/` is the only module that touches `/app/storage`, which keeps this swap local.
- **Frontend:** static build served by a CDN or Nginx in production. Only the Vite dev server runs in Compose.

## 11. Testing Strategy (summary)
- Client: unit tests for the coordinate transforms (round-trip across rotation and zoom), `pageId` tracking across reorder/delete/merge, and the job client's polling/backoff. Playwright end-to-end tests for edit and submit flows with the API mocked.
- Backend: unit tests for option validation and error mapping. Integration tests run the real task subprocesses on fixture PDFs: scanned page for OCR, image-heavy file for compression, a PDF with known text for redaction (assert the text is absent from `get_text()` and from the raw bytes), and sample HTML templates.
- Resilience: timeout test with a task that sleeps (assert the process group is gone), TTL purge test with backdated `meta.json`, and a worker-kill test (assert `WORKER_LOST`).
- Contract: generate the OpenAPI schema from FastAPI and generate TypeScript client types from it in CI, so the two sides cannot drift.

## 12. Decisions and Open Questions

### Resolved
| # | Question | Decision |
|---|---|---|
| 1 | Storage | Single-host shared Docker bind mount `./storage:/app/storage` is acceptable for v1. |
| 2 | Auth | None at launch (single-user, local-first). Job IDs are cryptographically random UUIDv4 values so job URLs are unguessable. |
| 3 | Password-protected PDFs | Rejected on upload with `PDF_ENCRYPTED_UNSUPPORTED`, both client-side (pdf-lib and pdfjs-dist) and server-side (PyMuPDF in FastAPI). No password prompt in v1. |
| 4 | Max PDF size and timeout | Defaults accepted: 100 MB maximum upload (`MAX_UPLOAD_MB`) and a 120 s subprocess timeout (`JOB_TIMEOUT_SECONDS`). The UI shows a soft, dismissible warning when a document has more than 250 pages (`PAGE_COUNT_WARNING_THRESHOLD = 250`). The warning does not block any action. |
| 5 | `html-to-pdf` result placement | Defaults accepted: the generated PDF opens in a fresh workspace and the current workspace is left untouched. |

### Still open
None.

---

# Part II: Low-Level Design

Part II specifies implementation-level contracts. Where it differs from Part I, Part II wins, and Part I has been updated to match.

## 13. Coordinate Transformation Math (`frontend/src/utils/coordinates.ts`)

### 13.1 Spaces and conventions

| Space | Unit | Origin / axes | Used for |
|---|---|---|---|
| **Stored points** `(pt_x, pt_y)` | PDF point (1/72 in) | Top-left of the page's **unrotated** CropBox, +x right, +y down. Same as PyMuPDF page space at `/Rotate = 0`. | Annotation state, job payloads |
| **Rotated points** | PDF point | Top-left of the page as displayed (after `PageNode.rotation`), +x right, +y down | Intermediate step. Equals PyMuPDF `page.rect` space. |
| **Screen pixels** `(px_x, px_y)` | CSS pixel | Top-left of the page's on-screen box, `rotated points × zoom` | Pointer events, Konva stage |
| **pdf-lib user space** | PDF point | Bottom-left of the MediaBox, +y up, unrotated | Flattening annotations with `pdf-lib` |

Definitions: for a page, `W` and `H` are the unrotated CropBox width and height in points. `rotation ∈ {0, 90, 180, 270}` is the clockwise display rotation (the effective `/Rotate` value). `zoom` is CSS pixels per point (`zoom = 1` is 72 CSS px per inch). `devicePixelRatio` is applied only to canvas backing-store size, never in this module.

### 13.2 Forward and inverse formulas

Stored point `(x, y)` to rotated point `(u, v)`:

| `rotation` | `u` | `v` | Inverse: `x` | Inverse: `y` |
|---|---|---|---|---|
| 0 | `x` | `y` | `u` | `v` |
| 90 | `H − y` | `x` | `v` | `H − u` |
| 180 | `W − x` | `H − y` | `W − u` | `H − v` |
| 270 | `y` | `W − x` | `W − v` | `u` |

Then `px = u × zoom`, `py = v × zoom`. The inverse is `u = px / zoom`, `v = py / zoom`, followed by the inverse column above.

Displayed size in points: `(W, H)` for rotation 0 or 180, `(H, W)` for 90 or 270.

Worked check for a US Letter page (`W = 612`, `H = 792`) and stored point `(100, 50)`:

| `rotation` | rotated `(u, v)` | at `zoom = 1.5` `(px, py)` |
|---|---|---|
| 0 | (100, 50) | (150, 75) |
| 90 | (742, 100) | (1113, 150) |
| 180 | (512, 742) | (768, 1113) |
| 270 | (50, 512) | (75, 768) |

### 13.3 Implementation

```ts
// frontend/src/utils/coordinates.ts
export type Rotation = 0 | 90 | 180 | 270;

export interface Point { x: number; y: number }
export interface Rect { x: number; y: number; w: number; h: number }

/** Unrotated CropBox size in points plus the page's effective clockwise rotation. */
export interface PageGeometry {
  width: number;   // W
  height: number;  // H
  rotation: Rotation;
}

/** CropBox as reported by pdf-lib `page.getCropBox()` (bottom-left origin, user space). */
export interface PdfLibCropBox { x: number; y: number; width: number; height: number }

export function normalizeRotation(deg: number): Rotation {
  return ((((Math.round(deg / 90) * 90) % 360) + 360) % 360) as Rotation;
}

export function displaySizePt(g: PageGeometry): { width: number; height: number } {
  return g.rotation === 90 || g.rotation === 270
    ? { width: g.height, height: g.width }
    : { width: g.width, height: g.height };
}

/** Stored (unrotated, top-left) points -> rotated points. */
export function ptToRotated(p: Point, g: PageGeometry): Point {
  const { width: W, height: H } = g;
  switch (g.rotation) {
    case 0:   return { x: p.x,     y: p.y };
    case 90:  return { x: H - p.y, y: p.x };
    case 180: return { x: W - p.x, y: H - p.y };
    case 270: return { x: p.y,     y: W - p.x };
  }
}

/** Rotated points -> stored (unrotated, top-left) points. */
export function rotatedToPt(p: Point, g: PageGeometry): Point {
  const { width: W, height: H } = g;
  switch (g.rotation) {
    case 0:   return { x: p.x,     y: p.y };
    case 90:  return { x: p.y,     y: H - p.x };
    case 180: return { x: W - p.x, y: H - p.y };
    case 270: return { x: W - p.y, y: p.x };
  }
}

/** Stored points -> screen pixels (relative to the page box's top-left). */
export function ptToPx(p: Point, g: PageGeometry, zoom: number): Point {
  const r = ptToRotated(p, g);
  return { x: r.x * zoom, y: r.y * zoom };
}

/** Screen pixels (relative to the page box's top-left) -> stored points. */
export function pxToPt(px: Point, g: PageGeometry, zoom: number): Point {
  return rotatedToPt({ x: px.x / zoom, y: px.y / zoom }, g);
}

/** Axis-aligned rectangles stay axis-aligned under 90-degree rotations: map two corners and normalize. */
function mapRect(r: Rect, f: (p: Point) => Point): Rect {
  const a = f({ x: r.x, y: r.y });
  const b = f({ x: r.x + r.w, y: r.y + r.h });
  return { x: Math.min(a.x, b.x), y: Math.min(a.y, b.y), w: Math.abs(b.x - a.x), h: Math.abs(b.y - a.y) };
}

export const rectPtToPx = (r: Rect, g: PageGeometry, zoom: number): Rect =>
  mapRect(r, (p) => ptToPx(p, g, zoom));

export const rectPxToPt = (r: Rect, g: PageGeometry, zoom: number): Rect =>
  mapRect(r, (p) => pxToPt(p, g, zoom));

/** Flat [x0, y0, x1, y1, ...] polyline, used by freehand annotations. */
export function flatPtToPx(flat: readonly number[], g: PageGeometry, zoom: number): number[] {
  const out = new Array<number>(flat.length);
  for (let i = 0; i < flat.length; i += 2) {
    const q = ptToPx({ x: flat[i], y: flat[i + 1] }, g, zoom);
    out[i] = q.x; out[i + 1] = q.y;
  }
  return out;
}

export function flatPxToPt(flat: readonly number[], g: PageGeometry, zoom: number): number[] {
  const out = new Array<number>(flat.length);
  for (let i = 0; i < flat.length; i += 2) {
    const q = pxToPt({ x: flat[i], y: flat[i + 1] }, g, zoom);
    out[i] = q.x; out[i + 1] = q.y;
  }
  return out;
}

/** An annotation's own clockwise angle (about its center) as drawn on screen. */
export const screenAngle = (annotationAngle: number, g: PageGeometry): number =>
  (annotationAngle + g.rotation) % 360;

/** Round stored values to 0.001 pt to keep JSON small and diffs stable. */
export const roundPt = (v: number): number => Math.round(v * 1000) / 1000;
```

Usage rules:
- The Konva `Stage` size is `displaySizePt(g) × zoom`. Shapes are positioned with the `*PtToPx` helpers. Pointer positions are converted with `pxToPt` before touching the store.
- Hit-test and drag math run in screen pixels. The store is updated once, at drag end, with `roundPt`-ed stored points.
- Zoom changes only recompute pixels. Stored points never change.
- Image signatures carry their own clockwise `rotation` about the rectangle's center. On screen the node rotation is `screenAngle(rotation, g)`, with the Konva node `offset` set to its center.

### 13.4 Y-axis flip for `pdf-lib` export

`pdf-lib` draws in PDF user space: origin at the lower-left of the page's MediaBox, +y up, and always in the unrotated frame (it ignores `/Rotate`). Stored points use a top-left origin in the unrotated CropBox, so exporting needs no rotation step, only a Y flip and a CropBox offset.

For a stored point `(x, y)` and CropBox `(cx, cy, cw, ch)` from `page.getCropBox()`:

```
x_pdf = cx + x
y_pdf = cy + ch − y
```

For a stored rectangle `(x, y, w, h)`, `pdf-lib` expects the bottom-left corner of the rectangle:

```
x_pdf = cx + x
y_pdf = cy + ch − (y + h)       // bottom edge, not the top edge
width = w,  height = h
```

```ts
// frontend/src/utils/coordinates.ts (continued)
export function pointToPdfLib(p: Point, crop: PdfLibCropBox): Point {
  return { x: crop.x + p.x, y: crop.y + crop.height - p.y };
}

/** Returns the bottom-left origin and size that pdf-lib's drawRectangle/drawImage expect. */
export function rectToPdfLib(r: Rect, crop: PdfLibCropBox): { x: number; y: number; width: number; height: number } {
  return { x: crop.x + r.x, y: crop.y + crop.height - (r.y + r.h), width: r.w, height: r.h };
}

/** First-line baseline for drawText: top of the box minus the ascent-only line height. */
export function textBaselineToPdfLib(box: Rect, ascentHeightAtSize: number, crop: PdfLibCropBox): Point {
  // ascentHeightAtSize = font.heightAtSize(fontSize, { descender: false })
  return { x: crop.x + box.x, y: crop.y + crop.height - box.y - ascentHeightAtSize };
}

/**
 * pdf-lib rotates an image counter-clockwise about its bottom-left corner, but annotations rotate
 * clockwise about their center. Returns the bottom-left corner to pass to drawImage together with
 * `rotate: degrees(-annotationRotation)`.
 */
export function imageOriginForPdfLib(r: Rect, annotationRotationCw: number, crop: PdfLibCropBox): Point {
  const box = rectToPdfLib(r, crop);
  const cx = box.x + box.width / 2;
  const cy = box.y + box.height / 2;
  const phi = (-annotationRotationCw * Math.PI) / 180;       // CCW angle in a y-up frame
  const dx = -box.width / 2, dy = -box.height / 2;           // bottom-left relative to center
  return { x: cx + dx * Math.cos(phi) - dy * Math.sin(phi), y: cy + dx * Math.sin(phi) + dy * Math.cos(phi) };
}
```

Worked check, zero-offset Letter page (`cx = cy = 0`, `ch = 792`), rectangle `(72, 100, 200, 14)`: top edge at `y = 100` maps to `792 − 100 = 692`, bottom edge at `y = 114` maps to `678`, so `drawRectangle({ x: 72, y: 678, width: 200, height: 14 })`.

Flattening rules used by `EXPORT_PDF` in `download` mode:

| Annotation | `pdf-lib` call |
|---|---|
| `text` | `drawText(text, { x, y: baseline, size, font, color, maxWidth: w, lineHeight })` using `textBaselineToPdfLib` |
| `highlight` | one `drawRectangle({ ...rectToPdfLib(rect), color, opacity, blendMode: BlendMode.Multiply })` per rect |
| `freehand` | `drawSvgPath("M x0 y0 L x1 y1 …", { x: cx, y: cy + ch, borderColor, borderWidth, borderLineCap: LineCapStyle.Round, borderOpacity })`. `drawSvgPath` takes a y-down path anchored at `(x, y)`, so the path uses stored points directly. |
| `image_signature` | `embedPng`/`embedJpg`, then `drawImage(img, { ...size, x, y: imageOriginForPdfLib(...), rotate: degrees(-rotation) })` |
| `redaction_box` | Never flattened. Only the server `redact` job removes content. |

The flatten step is the only place that depends on the bottom-left convention. Verify it by exporting a page at each rotation and comparing the rendered output against the on-screen overlay.

## 14. Frontend Types, State, and Worker Protocol

### 14.1 Types (`frontend/src/types/`)

```ts
// types/ids.ts
export type PageId = string & { readonly __brand: "PageId" };
export type SourceId = string & { readonly __brand: "SourceId" };
export type AnnotationId = string & { readonly __brand: "AnnotationId" };
export type AssetId = string & { readonly __brand: "AssetId" };
```

```ts
// types/workspace.ts
import type { Rotation } from "../utils/coordinates";
import type { AnnotationId, PageId, SourceId } from "./ids";
import type { AnnotationItem } from "./annotations";

/** One loaded PDF binary. The bytes live in the buffer registry and IndexedDB, never in the store. */
export interface SourceMeta {
  sourceId: SourceId;
  name: string;
  byteLength: number;
  pageCount: number;
  sha256: string;
  origin: "upload" | "merge" | "job_result";
  createdAt: number;
}

/** One page in the document. Identity is `pageId`, which never changes. */
export interface PageNode {
  pageId: PageId;
  sourceId: SourceId;
  sourceIndex: number;                // 0-based page index inside the source PDF
  width: number;                      // unrotated CropBox width, points
  height: number;                     // unrotated CropBox height, points
  cropBox: { x: number; y: number; width: number; height: number };  // pdf-lib user space
  rotation: Rotation;                 // effective /Rotate value, absolute (not a delta)
}

export type JobTaskType = "ocr" | "compress" | "redact" | "html-to-pdf";

export interface PendingJob {
  jobId: string;
  taskType: JobTaskType;
  submittedAt: number;
  baseRevision: number;               // DocumentWorkspace.revision at submit time
  pageIds: PageId[];                  // page order at submit time
  redactionBoxIds: AnnotationId[];    // boxes included in a redact job
}

/** Lets the user revert one ocr/compress job. Never kept for redact. */
export interface PreJobSnapshot {
  taskType: Exclude<JobTaskType, "redact" | "html-to-pdf">;
  pages: Record<PageId, PageNode>;
  pageOrder: PageId[];
}

/** The serializable workspace (persisted to IndexedDB `workspaces`). */
export interface DocumentWorkspace {
  id: string;
  schemaVersion: 1;
  name: string;
  revision: number;                   // increments on every change to pages/pageOrder/annotations, undo included
  sources: Record<SourceId, SourceMeta>;
  pages: Record<PageId, PageNode>;
  pageOrder: PageId[];
  annotations: Record<AnnotationId, AnnotationItem>;
  pendingJob: PendingJob | null;
  preJobSnapshot: PreJobSnapshot | null;
}
```

```ts
// types/annotations.ts
import type { AnnotationId, AssetId, PageId } from "./ids";

/** All geometry is in stored points: 72 DPI, top-left origin, unrotated page space. */
interface AnnotationBase {
  id: AnnotationId;
  pageId: PageId;
  z: number;
  createdAt: number;
}

export interface TextAnnotation extends AnnotationBase {
  type: "text";
  x: number; y: number; w: number; h: number;
  text: string;
  fontFamily: "helvetica" | "times" | "courier" | "noto_sans";  // noto_sans is embedded for non-WinAnsi text
  fontSize: number;                    // points
  color: string;                       // "#rrggbb"
  align: "left" | "center" | "right";
}

export interface HighlightAnnotation extends AnnotationBase {
  type: "highlight";
  rects: { x: number; y: number; w: number; h: number }[];
  color: string;
  opacity: number;                     // 0..1
}

export interface FreehandAnnotation extends AnnotationBase {
  type: "freehand";
  points: number[];                    // [x0, y0, x1, y1, ...]
  strokeWidth: number;                 // points
  color: string;
  opacity: number;
}

export interface ImageSignatureAnnotation extends AnnotationBase {
  type: "image_signature";
  x: number; y: number; w: number; h: number;
  rotation: number;                    // clockwise degrees about the rectangle center
  assetId: AssetId;                    // Blob in IndexedDB `assets`
}

/** A pending redaction region. It has no effect on the PDF until a `redact` job succeeds. */
export interface RedactionBoxAnnotation extends AnnotationBase {
  type: "redaction_box";
  x: number; y: number; w: number; h: number;
}

export type AnnotationItem =
  | TextAnnotation
  | HighlightAnnotation
  | FreehandAnnotation
  | ImageSignatureAnnotation
  | RedactionBoxAnnotation;
```

### 14.2 Zustand + Zundo store (`frontend/src/store/editorStore.ts`)

Design rules:
1. Undo history tracks exactly three fields: `pages`, `pageOrder`, `annotations`. Each is an immutable value, so a snapshot is three references with structural sharing. No `ArrayBuffer` is ever in the store.
2. PDF bytes live in a module-level registry (`store/bufferRegistry.ts`, a `Map<SourceId, ArrayBuffer>`) mirrored to IndexedDB. The store holds only `SourceMeta`.
3. `sources` is append-only while history exists, so redo of a merge always finds its buffer. Unreferenced sources are garbage-collected when `clearHistory()` runs and at load time.
4. Page edits are virtual (Section 4.2). Undo of reorder, rotate, delete, and merge only swaps references.
5. Drag, resize, and freehand drawing keep their in-progress state in the Konva node or a local ref. The store is written once, on pointer-up or blur, so one gesture is one undo step.

```ts
// store/editorStore.ts
import { create } from "zustand";
import { temporal } from "zundo";
import type { AnnotationId, PageId } from "../types/ids";
import type { AnnotationItem } from "../types/annotations";
import type { DocumentWorkspace, PendingJob } from "../types/workspace";

type Tracked = Pick<DocumentWorkspace, "pages" | "pageOrder" | "annotations">;

export interface EditorState extends DocumentWorkspace {
  view: {
    zoom: number;
    currentPageId: PageId | null;
    tool: "select" | "text" | "highlight" | "freehand" | "image_signature" | "redaction_box";
    selectedIds: AnnotationId[];
  };
  jobLock: boolean;                        // true while a job is in flight; blocks edits

  // Documents and pages
  openFile(file: File): Promise<void>;     // validates (14.5), registers source, creates PageNodes
  mergeFile(file: File, atIndex?: number): Promise<void>;
  movePages(pageIds: PageId[], toIndex: number): void;
  rotatePages(pageIds: PageId[], delta: 90 | -90 | 180): void;
  deletePages(pageIds: PageId[]): void;    // also removes their annotations, one undo step

  // Annotations
  addAnnotation(a: AnnotationItem): void;
  updateAnnotation(id: AnnotationId, patch: Partial<AnnotationItem>): void;
  removeAnnotations(ids: AnnotationId[]): void;

  // Jobs (14.3)
  beginJob(job: PendingJob): void;
  applyJobResult(args: ApplyJobResultArgs): void;
  revertLastJob(): void;
  clearPendingJob(): void;
}

export const useEditorStore = create<EditorState>()(
  temporal(
    (set, get) => ({
      /* initial state and actions */
    }),
    {
      limit: 100,
      partialize: (s): Tracked => ({ pages: s.pages, pageOrder: s.pageOrder, annotations: s.annotations }),
      // Reference equality: a state change that touches none of the three tracked fields
      // (zoom, selection, jobLock, revision, ...) does not create a history entry.
      equality: (past, current) =>
        past.pages === current.pages &&
        past.pageOrder === current.pageOrder &&
        past.annotations === current.annotations,
    },
  ),
);

/** Wipes undo and redo stacks. */
export const clearHistory = (): void => useEditorStore.temporal.getState().clear();

// revision is untracked, so bumping it does not create a history entry (equality above stays true).
useEditorStore.subscribe((s, prev) => {
  if (s.pages !== prev.pages || s.pageOrder !== prev.pageOrder || s.annotations !== prev.annotations) {
    useEditorStore.setState({ revision: s.revision + 1 });
  }
});
```

Undo and redo call `useEditorStore.temporal.getState().undo()` / `.redo()`. The UI disables them while `jobLock` is true.

Persistence (`store/persistence.ts`): subscribe to the store, debounce 500 ms, serialize the `DocumentWorkspace` fields to the `workspaces` object store. Buffers are written to `buffers` when a source is registered, not on every save.

### 14.3 Applying a job result and clearing history

`applyJobResult` runs after the client downloaded and validated the result PDF (Section 4.6):

```ts
interface ApplyJobResultArgs {
  taskType: "ocr" | "compress" | "redact";
  buffer: ArrayBuffer;           // downloaded output.pdf
  meta: PageMetaResult;          // from the worker's EXTRACT_PAGE_META
}
```

Steps, all inside one `set` call unless noted:
1. **Validate.** `meta.pages.length === pageOrder.length`, and each page's unrotated size matches its `PageNode` within 1 pt. Otherwise throw `RESULT_MISMATCH` and leave everything untouched.
2. **Register the new source** (`origin: "job_result"`) in the registry, IndexedDB, and `sources`.
3. **Remap pages.** For each `pageId` at index `i` in `pageOrder`, set `sourceId` to the new source and `sourceIndex = i`. `pageId`, `rotation`, `width`, and `height` do not change, so every annotation stays attached. The submitted PDF already contained the effective rotation, so the result renders identically.
4. **Task-specific work:**
   - `ocr`, `compress`: set `preJobSnapshot` to the pre-job `pages` and `pageOrder`. The previous source buffers are kept so the user can call `revertLastJob()` once. A later job overwrites this snapshot and drops the buffers it no longer needs.
   - `redact`: remove the annotations listed in `pendingJob.redactionBoxIds`, and remove every other annotation on the same page whose bounding box lies entirely inside a submitted region. Set `preJobSnapshot = null`. Delete **every** other source from the registry, from IndexedDB `buffers`, and from `sources`.
5. Set `pendingJob = null`, `jobLock = false`.
6. **Call `clearHistory()`** immediately after the `set`. This runs for every task type, because undo snapshots would otherwise reference removed pages or sources. For `redact` it is a security requirement: a surviving undo snapshot would let the user restore, and re-export, unredacted content.

`revertLastJob()` restores `pages` and `pageOrder` from `preJobSnapshot`, deletes the job-result source, clears `preJobSnapshot`, and calls `clearHistory()`.

### 14.4 `pdf.worker.ts` message protocol (`frontend/src/types/pdfWorker.ts`)

The worker holds its own copy of each source buffer and its parsed `pdf-lib` document. The main thread transfers a copy once (`LOAD_SOURCE`) and afterwards refers to sources by id, so exports do not resend large buffers.

```ts
// types/pdfWorker.ts
import type { Rotation } from "../utils/coordinates";
import type { AssetId, SourceId } from "./ids";
import type { AnnotationItem } from "./annotations";
import type { PageNode } from "./workspace";

export type ClientErrorCode =
  | "PDF_ENCRYPTED_UNSUPPORTED"
  | "PDF_PARSE_FAILED"
  | "SOURCE_NOT_LOADED"
  | "EXPORT_FAILED"
  | "RENDER_FAILED"
  | "CANCELLED";

export interface PageMeta {
  index: number;
  width: number;                 // unrotated CropBox width, pt
  height: number;                // unrotated CropBox height, pt
  cropBox: { x: number; y: number; width: number; height: number };
  intrinsicRotation: Rotation;   // the source file's own /Rotate
}

export interface PageMetaResult { pageCount: number; pages: PageMeta[] }

export interface WorkerPayloads {
  /** Cache a source in the worker. `buffer` is a copy, transferred. */
  LOAD_SOURCE:       { req: { sourceId: SourceId; buffer: ArrayBuffer }; res: { sourceId: SourceId } };
  DROP_SOURCE:       { req: { sourceId: SourceId }; res: { sourceId: SourceId } };

  /** Parse a buffer with pdf-lib and report page geometry. Rejects encrypted files. */
  EXTRACT_PAGE_META: { req: { buffer: ArrayBuffer }; res: PageMetaResult };

  /**
   * Build a PDF from `pages` (in order) with each page's absolute `rotation`.
   * mode "job": no annotations, bytes go to the server.
   * mode "download": flattens annotations (Section 13.4), skips redaction_box.
   */
  EXPORT_PDF: {
    req: {
      mode: "job" | "download";
      pages: PageNode[];
      annotations?: AnnotationItem[];
      assets?: Record<AssetId, { mime: "image/png" | "image/jpeg"; bytes: ArrayBuffer }>;
    };
    res: { bytes: ArrayBuffer };      // transferred
  };

  /** Render one page to a bitmap for the thumbnail strip. */
  RENDER_THUMBNAIL: {
    req: { sourceId: SourceId; sourceIndex: number; rotation: Rotation; maxWidthPx: number; dpr: number };
    res: { bitmap: ImageBitmap };     // transferred
  };

  /** Abort a pending request by id (best effort for EXPORT_PDF, immediate for queued renders). */
  CANCEL: { req: { targetId: number }; res: { targetId: number } };
}

export type WorkerRequest = {
  [K in keyof WorkerPayloads]: { type: K; id: number; payload: WorkerPayloads[K]["req"] };
}[keyof WorkerPayloads];

export type WorkerSuccess = {
  [K in keyof WorkerPayloads]: { type: `${K}_OK`; id: number; payload: WorkerPayloads[K]["res"] };
}[keyof WorkerPayloads];

export interface WorkerFailure {
  type: "ERROR";
  id: number;
  error: { code: ClientErrorCode; message: string };
}

export type WorkerResponse = WorkerSuccess | WorkerFailure;
```

Behavior:
- Requests carry a monotonically increasing `id`. A thin `PdfWorkerClient` on the main thread maps `id` to a promise and exposes `call<K>(type, payload, transfer?)`.
- `EXPORT_PDF`: group consecutive pages by `sourceId`, `PDFDocument.copyPages(source, indices)`, `addPage`, `setRotation(degrees(node.rotation))`. In `download` mode, flatten annotations afterwards. Save with `useObjectStreams: true`. Document-level structures (outlines, named destinations, AcroForm) are not carried over by `copyPages`. This is an accepted v1 limitation, and the UI states it when the user merges or exports.
- `RENDER_THUMBNAIL`: `pdfjs-dist` inside the worker, drawing to an `OffscreenCanvas`. If `OffscreenCanvas` 2D is unavailable, the main-thread renderer is used instead.
- Errors are never thrown across the boundary. Every failure becomes a `WorkerFailure`.

### 14.5 Encrypted PDF rejection (client)
Applied in `openFile` and `mergeFile` before anything is registered:
1. `EXTRACT_PAGE_META` loads the buffer with `PDFDocument.load(bytes)` (without `ignoreEncryption`). `EncryptedPDFError` becomes `PDF_ENCRYPTED_UNSUPPORTED`. This also catches files with only an owner password, which pdf.js opens without a prompt.
2. pdf.js loading catches `PasswordException` (`err.name === "PasswordException"`) and maps it to the same code.
3. The UI shows: "This PDF is password-protected. Remove the password and open it again."

The server applies the same rule on upload, using `is_encrypted or needs_pass` (Section 6.1, step 4), so both layers agree on owner-password-only files.

## 15. Backend Models and Service Signatures (`backend/app/`)

### 15.1 `schemas.py` (Pydantic v2)

```python
"""Request options, job status, and the unified error envelope."""
from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

# ---------------------------------------------------------------- enums


class TaskType(StrEnum):
    OCR = "ocr"
    COMPRESS = "compress"
    REDACT = "redact"
    HTML_TO_PDF = "html-to-pdf"


class JobStatus(StrEnum):
    QUEUED = "queued"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


class ErrorCode(StrEnum):
    UNKNOWN_TASK_TYPE = "UNKNOWN_TASK_TYPE"
    INVALID_JOB_ID = "INVALID_JOB_ID"
    FILE_TOO_LARGE = "FILE_TOO_LARGE"
    INVALID_FILE_TYPE = "INVALID_FILE_TYPE"
    INVALID_OPTIONS = "INVALID_OPTIONS"
    PDF_ENCRYPTED_UNSUPPORTED = "PDF_ENCRYPTED_UNSUPPORTED"
    PDF_CORRUPT = "PDF_CORRUPT"
    RATE_LIMITED = "RATE_LIMITED"
    QUEUE_FULL = "QUEUE_FULL"
    ENQUEUE_FAILED = "ENQUEUE_FAILED"
    JOB_NOT_FOUND = "JOB_NOT_FOUND"
    JOB_EXPIRED = "JOB_EXPIRED"
    JOB_NOT_READY = "JOB_NOT_READY"
    JOB_FAILED = "JOB_FAILED"
    JOB_CANCELLED = "JOB_CANCELLED"
    PAGE_OUT_OF_RANGE = "PAGE_OUT_OF_RANGE"
    OCR_NO_LANGUAGE = "OCR_NO_LANGUAGE"
    REDACTION_VERIFY_FAILED = "REDACTION_VERIFY_FAILED"
    TIMEOUT = "TIMEOUT"
    OUT_OF_MEMORY = "OUT_OF_MEMORY"
    WORKER_LOST = "WORKER_LOST"
    TASK_ERROR = "TASK_ERROR"
    INTERNAL_ERROR = "INTERNAL_ERROR"


# ---------------------------------------------------------------- shared types

HexColor = Annotated[str, StringConstraints(pattern=r"^#[0-9a-fA-F]{6}$")]
TesseractLang = Annotated[str, StringConstraints(pattern=r"^[a-z]{3}(_[a-z]{2,8})?$")]
FontFamilyName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9 \-]{1,64}$")]
NonNegativePt = Annotated[float, Field(ge=0, allow_inf_nan=False)]
PositivePt = Annotated[float, Field(gt=0, allow_inf_nan=False)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# ---------------------------------------------------------------- per-task options


class OcrOptions(StrictModel):
    languages: list[TesseractLang] = Field(default_factory=lambda: ["eng"], min_length=1, max_length=5)
    mode: Literal["skip_text", "force"] = "skip_text"
    deskew: bool = True
    optimize: Literal[0, 1, 2, 3] = 1


class CompressOptions(StrictModel):
    preset: Literal["low", "medium", "high"] = "medium"
    target_dpi: int | None = Field(default=None, ge=72, le=600)       # overrides the preset
    jpeg_quality: int | None = Field(default=None, ge=20, le=95)      # overrides the preset


class RedactRegion(StrictModel):
    """Canonical space: PDF points, 72 DPI, top-left origin, unrotated page."""

    page: int = Field(ge=0)               # 0-based index in the uploaded file
    x: NonNegativePt
    y: NonNegativePt
    w: PositivePt
    h: PositivePt


class RedactOptions(StrictModel):
    regions: list[RedactRegion] = Field(min_length=1, max_length=5000)
    fill_color: HexColor = "#000000"


class HtmlToPdfOptions(StrictModel):
    page_size: Literal["A3", "A4", "A5", "Letter", "Legal"] = "A4"
    margin_mm: float = Field(default=15.0, ge=0, le=50, allow_inf_nan=False)
    landscape: bool = False
    base_font: FontFamilyName | None = None     # must be an installed system font


OPTIONS_MODEL: dict[TaskType, type[StrictModel]] = {
    TaskType.OCR: OcrOptions,
    TaskType.COMPRESS: CompressOptions,
    TaskType.REDACT: RedactOptions,
    TaskType.HTML_TO_PDF: HtmlToPdfOptions,
}

# ---------------------------------------------------------------- error envelope


class ErrorDetail(BaseModel):
    loc: list[str | int] = Field(default_factory=list)
    msg: str


class ErrorBody(BaseModel):
    code: ErrorCode
    message: str                       # safe to display: no paths, traces, or document content
    retryable: bool = False
    request_id: str | None = None
    details: list[ErrorDetail] | None = None


class ErrorEnvelope(BaseModel):
    error: ErrorBody


# ---------------------------------------------------------------- job responses


class JobCreatedResponse(BaseModel):
    job_id: str
    status: Literal[JobStatus.QUEUED] = JobStatus.QUEUED


class JobError(BaseModel):
    code: ErrorCode
    message: str
    retryable: bool = False


class JobStatusResponse(BaseModel):
    job_id: str
    task_type: TaskType
    status: JobStatus
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    expires_at: datetime
    result_url: str | None = None      # set only when status == completed
    output_bytes: int | None = None
    note: str | None = None            # e.g. "no_gain" for compress
    error: JobError | None = None      # set only when status == failed
```

### 15.2 `errors.py`

```python
class AppError(Exception):
    """Raised anywhere in the gateway. Handlers convert it to the ErrorEnvelope."""

    def __init__(self, code: ErrorCode, http_status: int, message: str, *,
                 retryable: bool = False, details: list[ErrorDetail] | None = None,
                 headers: dict[str, str] | None = None) -> None: ...


def install_exception_handlers(app: FastAPI) -> None:
    """Registers handlers for AppError, RequestValidationError (-> 422 INVALID_OPTIONS),
    StarletteHTTPException, and a catch-all that logs the traceback and returns 500 INTERNAL_ERROR."""
```

### 15.3 Services (`backend/app/services/`)

A service owns one task type: it knows its options model, the child entrypoint, and its limits. The CPU-bound work itself runs in the child process (`app/tasks/<name>.py`), never in the worker event loop.

```python
# services/base.py
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import resource
import signal
import sys
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import ClassVar

from app.config import Settings
from app.schemas import ErrorCode, StrictModel, TaskType

KILL_GRACE_SECONDS = 5.0
HEARTBEAT_INTERVAL_SECONDS = 10.0
CANCEL_POLL_SECONDS = 1.0


@dataclass(frozen=True, slots=True)
class ServiceResult:
    output_path: Path
    output_bytes: int
    note: str | None = None


class ServiceError(Exception):
    def __init__(self, code: ErrorCode, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.code, self.message, self.retryable = code, message, retryable


class JobCancelled(Exception):
    """The user cancelled the job and the process group was killed."""


class _Outcome(Enum):
    EXITED = "exited"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"


class BasePdfService(ABC):
    task_type: ClassVar[TaskType]
    options_model: ClassVar[type[StrictModel]]
    entrypoint: ClassVar[str]                       # e.g. "app.tasks.ocr"
    input_filename: ClassVar[str] = "input.pdf"
    memory_limit_mb: ClassVar[int | None] = None    # None -> settings.worker_memory_limit_mb

    def __init__(
        self,
        settings: Settings,
        is_cancelled: Callable[[], Awaitable[bool]],
        heartbeat: Callable[[], Awaitable[None]],
    ) -> None:
        self._settings = settings
        self._is_cancelled = is_cancelled
        self._heartbeat = heartbeat

    # ------------------------------------------------------------ public API

    async def run(self, job_dir: Path) -> ServiceResult:
        """Template method. Raises ServiceError or JobCancelled; never returns a failed result."""
        options = self.options_model.model_validate_json((job_dir / "options.json").read_bytes())
        await self.precheck(job_dir, options)
        returncode, outcome = await self._execute(job_dir)
        return self._finalize(job_dir, returncode, outcome)

    # ------------------------------------------------------------ extension points

    async def precheck(self, job_dir: Path, options: StrictModel) -> None:
        """Cheap validation before spawning a process (e.g. OCR language availability)."""

    def result_note(self, job_dir: Path) -> str | None:
        """Reads the optional `note` from the child's `result.json` (e.g. "no_gain")."""
        result_file = job_dir / "result.json"
        if not result_file.is_file():
            return None
        try:
            return json.loads(result_file.read_text()).get("note")
        except ValueError:
            return None

    # ------------------------------------------------------------ subprocess supervision

    def _child_env(self, job_dir: Path) -> dict[str, str]:
        """Scrubbed environment: no REDIS_URL or other secrets."""
        return {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": str(job_dir),
            "TMPDIR": str(job_dir / "tmp"),
            "LANG": "C.UTF-8",
            "PYTHONPATH": os.environ.get("PYTHONPATH", ""),
            "PYTHONUNBUFFERED": "1",
            "OMP_THREAD_LIMIT": "1",
            **({"TESSDATA_PREFIX": os.environ["TESSDATA_PREFIX"]} if "TESSDATA_PREFIX" in os.environ else {}),
        }

    def _apply_rlimits(self) -> None:
        """Runs in the child between fork and exec."""
        mem = (self.memory_limit_mb or self._settings.worker_memory_limit_mb) * 1024 * 1024
        cpu = self._settings.job_timeout_seconds * (os.cpu_count() or 1)
        resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 5))
        resource.setrlimit(resource.RLIMIT_NOFILE, (256, 256))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

    async def _execute(self, job_dir: Path) -> tuple[int, _Outcome]:
        (job_dir / "tmp").mkdir(exist_ok=True)
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", self.entrypoint, str(job_dir),
            cwd=job_dir,
            env=self._child_env(job_dir),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,            # new process group; pgid == proc.pid
            preexec_fn=self._apply_rlimits,
        )
        pgid = proc.pid
        cancelled = asyncio.Event()
        watcher = asyncio.create_task(self._watch(proc, pgid, cancelled))
        outcome = _Outcome.EXITED
        try:
            await asyncio.wait_for(proc.wait(), timeout=self._settings.job_timeout_seconds)
        except TimeoutError:
            outcome = _Outcome.TIMED_OUT
            await self._kill_group(proc, pgid)
        except asyncio.CancelledError:          # ARQ abort or worker shutdown
            await self._kill_group(proc, pgid)
            raise
        finally:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher
        if cancelled.is_set():
            outcome = _Outcome.CANCELLED
        return proc.returncode if proc.returncode is not None else -signal.SIGKILL, outcome

    async def _watch(self, proc: asyncio.subprocess.Process, pgid: int, cancelled: asyncio.Event) -> None:
        """Refreshes the heartbeat and polls the Redis cancel flag while the child runs."""
        elapsed = 0.0
        while proc.returncode is None:
            await asyncio.sleep(CANCEL_POLL_SECONDS)
            elapsed += CANCEL_POLL_SECONDS
            if await self._is_cancelled():
                cancelled.set()
                await self._kill_group(proc, pgid)
                return
            if elapsed >= HEARTBEAT_INTERVAL_SECONDS:
                elapsed = 0.0
                await self._heartbeat()

    async def _kill_group(self, proc: asyncio.subprocess.Process, pgid: int) -> None:
        """SIGTERM the whole group, wait 5 s, then SIGKILL the group (reaps Ghostscript/Tesseract children)."""
        with contextlib.suppress(ProcessLookupError):
            os.killpg(pgid, signal.SIGTERM)
        try:
            await asyncio.wait_for(proc.wait(), timeout=KILL_GRACE_SECONDS)
        except TimeoutError:
            pass
        with contextlib.suppress(ProcessLookupError):
            os.killpg(pgid, signal.SIGKILL)     # also kills orphaned grandchildren
        await proc.wait()

    # ------------------------------------------------------------ result mapping

    def _finalize(self, job_dir: Path, returncode: int, outcome: _Outcome) -> ServiceResult:
        if outcome is _Outcome.TIMED_OUT:
            raise ServiceError(ErrorCode.TIMEOUT,
                               f"Processing exceeded {self._settings.job_timeout_seconds} seconds.")
        if outcome is _Outcome.CANCELLED:
            raise JobCancelled
        output = job_dir / "output.pdf"
        if returncode == 0 and output.is_file():
            with output.open("rb") as fh:
                if not fh.read(5).startswith(b"%PDF-"):
                    raise ServiceError(ErrorCode.TASK_ERROR, "The task produced an invalid PDF.")
            return ServiceResult(output, output.stat().st_size, self.result_note(job_dir))
        raise self._error_from_child(job_dir, returncode)

    def _error_from_child(self, job_dir: Path, returncode: int) -> ServiceError:
        error_file = job_dir / "error.json"
        if error_file.is_file():
            try:
                data = json.loads(error_file.read_text())
                return ServiceError(ErrorCode(data["code"]), str(data["message"])[:300])
            except (ValueError, KeyError):
                pass
        if returncode == -signal.SIGKILL:          # kernel/cgroup OOM killer
            return ServiceError(ErrorCode.OUT_OF_MEMORY, "The document needs more memory than is available.")
        return ServiceError(ErrorCode.TASK_ERROR, "The task failed unexpectedly.")
```

Child contract (`python -m app.tasks.<name> <job_dir>`):
- Reads `options.json` and the input file. Writes `output.pdf.tmp`, then renames it to `output.pdf` only after all checks pass.
- On a handled failure writes `error.json` (`{"code": "<ErrorCode>", "message": "..."}`) and exits `1`. A `MemoryError` becomes `OUT_OF_MEMORY`. An unhandled exception becomes `TASK_ERROR` with a generic message, and `error.json` also carries the exception class name in `detail`, which the worker logs. Tracebacks and document content are never written.
- Optionally writes `result.json` (`{"note": "no_gain"}`), which `result_note` reads.
- Every PDF task first runs `if doc.is_encrypted or doc.needs_pass` and fails with `PDF_ENCRYPTED_UNSUPPORTED`.

Concrete services:

```python
# services/ocr.py
class OcrService(BasePdfService):
    task_type = TaskType.OCR
    options_model = OcrOptions
    entrypoint = "app.tasks.ocr"
    memory_limit_mb = 4096                           # settings.worker_ocr_memory_limit_mb

    async def precheck(self, job_dir: Path, options: OcrOptions) -> None:
        """Raises ServiceError(OCR_NO_LANGUAGE) if any language is missing from `tesseract --list-langs`
        (list is read once at worker startup and cached)."""

# services/compress.py
class CompressService(BasePdfService):
    task_type = TaskType.COMPRESS
    options_model = CompressOptions
    entrypoint = "app.tasks.compress"

    PRESETS: ClassVar[dict[str, tuple[int, int]]] = {   # (target_dpi, jpeg_quality)
        "low": (200, 85), "medium": (150, 70), "high": (100, 50),
    }

    # result_note() returns "no_gain" when the child kept the original bytes (via result.json).

# services/redact.py
class RedactService(BasePdfService):
    task_type = TaskType.REDACT
    options_model = RedactOptions
    entrypoint = "app.tasks.redact"

# services/html_to_pdf.py
class HtmlToPdfService(BasePdfService):
    task_type = TaskType.HTML_TO_PDF
    options_model = HtmlToPdfOptions
    entrypoint = "app.tasks.html_to_pdf"
    input_filename = "input.html"

# services/__init__.py
SERVICES: dict[TaskType, type[BasePdfService]] = {
    TaskType.OCR: OcrService,
    TaskType.COMPRESS: CompressService,
    TaskType.REDACT: RedactService,
    TaskType.HTML_TO_PDF: HtmlToPdfService,
}
```

Child task logic (in `app/tasks/`):

| Module | Core calls |
|---|---|
| `ocr.py` | `ocrmypdf.ocr(input, output_tmp, language=options.languages, skip_text=(mode == "skip_text"), force_ocr=(mode == "force"), deskew=options.deskew, optimize=options.optimize, output_type="pdf", jobs=2, progress_bar=False)`. Maps `EncryptedPdfError` to `PDF_ENCRYPTED_UNSUPPORTED`, `InputFileError` to `PDF_CORRUPT`, `MissingDependencyError` to `OCR_NO_LANGUAGE` when the message names a language pack. |
| `compress.py` | PyMuPDF pass: for each image xref above `target_dpi` (effective DPI computed from the placement matrix), downsample the `Pixmap` and re-encode as JPEG at `jpeg_quality`, skipping images with an SMask unless the preset is `high`. `doc.save(tmp, garbage=4, deflate=True, clean=True)`. Then pikepdf: `pdf.save(output_tmp, object_stream_mode=ObjectStreamMode.generate, compress_streams=True, recompress_flate=True)`. If `output_bytes >= input_bytes`, copy the input to `output.pdf` and write `result.json` with `"no_gain"`. |
| `redact.py` | See below. |
| `html_to_pdf.py` | `HTML(filename=input.html, url_fetcher=deny_fetcher).write_pdf(output_tmp, stylesheets=[CSS(string="@page { size: <page_size> <orientation>; margin: <margin_mm>mm }"), <base_font rule>])`. `deny_fetcher(url)` returns `weasyprint.default_url_fetcher(url)` only for `data:` URLs and raises `ValueError` for everything else (`http`, `https`, `file`, `ftp`). Input size is capped at 5 MB. |

Redaction child (`tasks/redact.py`), in order:
1. `doc = pymupdf.open(input)`. Reject encrypted files. Reject any `region.page >= len(doc)` with `PAGE_OUT_OF_RANGE`.
2. Group regions by page. For each page: `rect = pymupdf.Rect(x, y, x + w, y + h) * page.rotation_matrix`, then `rect &= page.rect` (clip). Regions that become empty after clipping are skipped. `page.add_redact_annot(rect, fill=rgb(fill_color))` for each, then `page.apply_redactions(images=PDF_REDACT_IMAGE_PIXELS, graphics=PDF_REDACT_LINE_ART_IF_TOUCHED, text=PDF_REDACT_TEXT_REMOVE)`.
3. `doc.set_metadata({})`, `doc.del_xml_metadata()`, then `doc.save(output_tmp, garbage=4, deflate=True, clean=True)`.
4. **Verify on the saved file:** reopen `output_tmp`, and for every region `page.get_text("text", clip=rect).strip()` must be empty. Otherwise write `REDACTION_VERIFY_FAILED`, delete `output_tmp`, and exit `1`.
5. Rename `output_tmp` to `output.pdf`.

### 15.4 Worker (`worker.py`) and job state (`jobs_store.py`)

```python
# worker.py
async def run_job(ctx: dict, job_id: str, task_type: str) -> None:
    """
    1. compare-and-set status queued -> processing (Lua script). If the job is no longer
       `queued` (cancelled while waiting), return without doing work.
    2. service = SERVICES[TaskType(task_type)](settings, is_cancelled=..., heartbeat=...)
    3. result = await service.run(job_dir)
    4. status -> completed (output_bytes, note, finished_at)
    except ServiceError  -> status failed with error code and message
    except JobCancelled  -> status cancelled, delete job directory
    except Exception     -> log traceback (no document data), status failed TASK_ERROR
    Every path ends in a terminal state and refreshes the Redis key TTL.
    """


class WorkerSettings:
    functions = [run_job]
    cron_jobs = [cron(purge_expired_jobs, minute=set(range(0, 60, 5)), run_at_startup=True)]
    redis_settings = RedisSettings.from_dsn(settings.redis_url)
    max_jobs = settings.worker_max_jobs
    job_timeout = settings.job_timeout_seconds + 10     # backstop only; the service enforces the real limit
    max_tries = 1                                       # no automatic retries
    keep_result = 0
    allow_abort_jobs = True
    health_check_interval = 30
```

`jobs_store.py` Redis layout:

| Key | Type | TTL | Content |
|---|---|---|---|
| `job:{id}` | hash | `JOB_TTL_MINUTES + 5` (65 min by default), refreshed on each state change | fields listed in Section 5.5 |
| `ratelimit:{ip}:{epoch_minute}` | string (counter) | 60 s | per-IP submission count for the current minute (Section 6.1, step 5) |
| `job:{id}:cancel` | string | 10 min | set by `DELETE`, polled by the service every 1 s |
| `job:{id}:hb` | string | 30 s | refreshed every 10 s while processing (Section 7.4) |

`DELETE /jobs/{id}` on a `queued` job uses the same compare-and-set so a worker that picks the job up concurrently either wins (job runs, cancel flag then kills it) or loses (job is skipped).

### 15.5 Gateway route signatures (`api/jobs.py`)

```python
router = APIRouter(prefix="/api/v1")

@router.post("/jobs/{task_type}", status_code=202, response_model=JobCreatedResponse)
async def create_job(
    task_type: str,                                   # str, not TaskType, so unknown values return 404 UNKNOWN_TASK_TYPE
    request: Request,
    file: Annotated[UploadFile, File()],
    options: Annotated[str, Form()] = "{}",
) -> JobCreatedResponse: ...

@router.get("/jobs/{job_id}", response_model=JobStatusResponse)
async def get_job(job_id: str) -> JobStatusResponse: ...

@router.get("/jobs/{job_id}/result", response_class=FileResponse)
async def get_result(job_id: str) -> FileResponse: ...

@router.delete("/jobs/{job_id}", status_code=204)
async def delete_job(job_id: str) -> Response: ...
```

Implementation notes:
- An ASGI middleware rejects requests whose `Content-Length` exceeds `MAX_UPLOAD_MB + 1 MB` with `413` before the body is read, and counts bytes while streaming for requests without a length.
- With this signature, Starlette parses the multipart body into a spooled temporary file before the handler runs, so the size middleware is the first real gate. The handler then runs the cheap checks (task type, options, rate limit, queue depth, free disk) before touching the job directory (Section 6.1).
- The file is copied from the `UploadFile` to `input.pdf.tmp` in 1 MiB chunks, with a running byte count against `MAX_UPLOAD_MB`.
- The encryption check (Section 6.1, step 4) runs with `await run_in_threadpool(check_pdf_openable, path)`, where `check_pdf_openable` raises `AppError(PDF_ENCRYPTED_UNSUPPORTED, 422, ...)` or `AppError(PDF_CORRUPT, 422, ...)`.
- `job_id` parameters are validated with `uuid.UUID(job_id, version=4)` and re-serialized with `str(...)` before use in a path.

## 16. Container Build and Orchestration

### 16.1 `backend/Dockerfile`
One image serves both the API and the worker. The command is set per service in Compose.

```dockerfile
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app

# tesseract-ocr, ghostscript: ocrmypdf
# libpango-1.0-0, libpangoft2-1.0-0, libharfbuzz0b: WeasyPrint text layout
# fonts-liberation, fonts-dejavu-core: fonts available to WeasyPrint (no network font fetching)
# curl: container healthcheck
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        tesseract-ocr \
        tesseract-ocr-eng \
        ghostscript \
        libpango-1.0-0 \
        libpangoft2-1.0-0 \
        libharfbuzz0b \
        fonts-liberation \
        fonts-dejavu-core \
        curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml requirements.lock ./
RUN pip install -r requirements.lock
COPY app ./app
RUN pip install -e . --no-deps

# Non-root user. UID 1000 matches the common host user so the ./storage bind mount is writable.
RUN useradd --create-home --uid 1000 app \
    && mkdir -p /app/storage \
    && chown -R app:app /app/storage
USER app

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
```

`backend/pyproject.toml` dependencies: `fastapi`, `uvicorn[standard]`, `python-multipart`, `pydantic>=2`, `pydantic-settings`, `arq`, `redis`, `ocrmypdf`, `pymupdf`, `pikepdf`, `weasyprint`. Exact versions are pinned in `backend/requirements.lock`, generated with `uv pip compile pyproject.toml -o requirements.lock`. The Dockerfile installs the lock file first, then the package with `--no-deps`. Additional Tesseract languages are installed by adding `tesseract-ocr-<lang>` packages to the `apt-get` line.

### 16.2 `frontend/Dockerfile`

```dockerfile
FROM node:22-alpine
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci
COPY . .
EXPOSE 5173
CMD ["npm", "run", "dev", "--", "--host", "0.0.0.0"]
```

### 16.3 `docker-compose.yml`

```yaml
name: hybrid-pdf-editor

services:
  redis:
    image: redis:7-alpine
    command: ["redis-server", "--appendonly", "yes"]
    volumes:
      - redis-data:/data
    networks: [internal]
    healthcheck:
      test: ["CMD", "redis-cli", "ping"]
      interval: 5s
      timeout: 3s
      retries: 10

  backend-api:
    build: ./backend
    command: ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--reload"]
    environment: &backend-env
      REDIS_URL: redis://redis:6379/0
      STORAGE_DIR: /app/storage
      MAX_UPLOAD_MB: "100"
      JOB_TIMEOUT_SECONDS: "120"
      JOB_TTL_MINUTES: "60"
      CLEANUP_INTERVAL_MINUTES: "5"
      WORKER_MAX_JOBS: "2"
      WORKER_MEMORY_LIMIT_MB: "2048"
      WORKER_OCR_MEMORY_LIMIT_MB: "4096"
      MAX_QUEUE_DEPTH: "50"
      RATE_LIMIT_PER_MINUTE: "20"
      CORS_ORIGINS: http://localhost:5173
    volumes:
      - ./backend/app:/app/app
      - ./storage:/app/storage
    ports:
      - "8000:8000"
    networks: [internal, edge]
    depends_on:
      redis:
        condition: service_healthy
    healthcheck:
      test: ["CMD", "curl", "-fsS", "http://localhost:8000/readyz"]
      interval: 10s
      timeout: 3s
      retries: 5

  backend-worker:
    build: ./backend
    command: ["arq", "app.worker.WorkerSettings"]
    environment: *backend-env
    volumes:
      - ./backend/app:/app/app
      - ./storage:/app/storage
    networks: [internal]            # internal-only network: no outbound internet, which also blocks SSRF from WeasyPrint
    depends_on:
      redis:
        condition: service_healthy
    healthcheck:
      test: ["CMD", "arq", "--check", "app.worker.WorkerSettings"]
      interval: 30s
      timeout: 5s
      retries: 3
    stop_grace_period: 15s

  frontend:
    build: ./frontend
    environment:
      VITE_API_PROXY_TARGET: http://backend-api:8000
    volumes:
      - ./frontend:/app
      - /app/node_modules
    ports:
      - "5173:5173"
    networks: [edge]
    depends_on:
      backend-api:
        condition: service_healthy

networks:
  internal:
    internal: true                  # redis, backend-api, backend-worker; no route to the internet
  edge: {}                          # published ports and the Vite dev server

volumes:
  redis-data:
```

Notes:
- `./storage` is created by the developer (`mkdir -p storage`) and git-ignored. Its host owner must match container UID 1000.
- `backend-api` joins both networks so it can reach Redis and be reached from the host. The worker is only on `internal`, so processing code has no outbound network.
- Only application source is bind-mounted for hot reload. `pyproject.toml` changes require `docker compose build`.
- In production, replace the `frontend` service with a static build served by Nginx or a CDN, and remove `--reload`.
