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
- No authentication in v1. The unguessable `job_id` (UUIDv4) acts as the capability token for status and result access. If the service is exposed beyond a trusted network, put an auth layer in front (see Section 9).
- A single shared volume (`/storage`) is mounted by both the API and the worker. This limits v1 to one host (or a shared network volume).

## 2. Monorepo Layout

```
hybrid-pdf-editor/
├── docker-compose.yml
├── design.md
├── frontend/                  # React + TypeScript + Vite SPA
│   ├── src/
│   │   ├── pdf/               # pdfjs-dist loader, page renderer, virtual viewport
│   │   ├── edit/              # pdf-lib operations (reorder, rotate, delete, merge)
│   │   ├── annotations/       # Konva overlay, tools, coordinate transforms
│   │   ├── store/             # workspace state, IndexedDB persistence
│   │   ├── jobs/              # job client: submit, poll, download, cancel
│   │   └── workers/           # Web Workers (pdf-lib ops, hashing)
│   └── vite.config.ts
└── backend/                   # Python 3.12
    ├── app/
    │   ├── main.py            # FastAPI app factory, middleware, exception handlers
    │   ├── api/v1/jobs.py     # job routes
    │   ├── core/              # settings, logging, error model, storage helpers
    │   ├── schemas/           # Pydantic request/response/option models
    │   └── worker/
    │       ├── settings.py    # ARQ WorkerSettings, cron jobs
    │       ├── runner.py      # subprocess supervisor (timeout, process-group kill)
    │       ├── cleanup.py     # TTL purge cron
    │       └── tasks/         # ocr.py, compress.py, redact.py, html_to_pdf.py
    ├── pyproject.toml
    └── Dockerfile             # Tesseract, Ghostscript, qpdf, Pango (WeasyPrint) installed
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
        FS[("Shared ephemeral disk<br/>/storage/jobs/{job_id}/")]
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
- Each operation produces a new `Uint8Array`. It runs in a Web Worker so large documents do not stall the UI.
- After each operation the viewer reloads the document in pdf.js and the annotation layer applies a **page-identity map** (see 4.4) so annotations follow their pages.
- Encrypted PDFs: pdf-lib cannot edit them. The UI prompts for a password (pdf.js can open it). If the user chooses to continue editing, the backend decrypt task or a "remove password" job is required, which is deferred to a later version. v1 shows a clear "unsupported" message.

### 4.3 Annotation overlay (Konva.js)
- One Konva `Stage` per visible page, stacked above the pdf.js canvas. Stages are created and destroyed together with the page virtualization.
- Tools: text box, highlight (rect, multiply blend), freehand ink (polyline with smoothing), image signature (PNG/JPEG, `Konva.Image`).
- **Coordinate model.** All stored coordinates use a single canonical space:
  - Unit: PDF points (1 pt = 1/72 inch), i.e. 72 DPI.
  - Origin: top-left of the page.
  - Y axis: pointing down.
  - Reference frame: the page's **unrotated** CropBox (the page as stored, before applying `/Rotate`).
  - Zoom and device pixels never appear in stored data.
- Transform pipeline (per page):

```
stored point (pt, unrotated, top-left)
   → apply page.rotation          (0/90/180/270)
   → multiply by (zoom × dpr / 1) (pt → CSS/device pixels at 72 DPI base)
   → Konva stage coordinates
```
  Inverse is applied on pointer input. Both directions live in one module (`annotations/coords.ts`) and are covered by property tests (round-trip at every rotation and zoom).
- Rationale for top-left origin: it matches PyMuPDF's page space, so redaction rectangles need only a rotation transform on the server. The PDF-native bottom-left origin is only used if annotations are ever flattened with pdf-lib, and that conversion is `y_pdf = pageHeight - y`.

### 4.4 Annotation data model (stored in IndexedDB)

```ts
type Pt = number; // PDF points, 72 DPI

interface AnnotationBase {
  id: string;            // uuid
  pageId: string;        // stable page identity, NOT the page index
  createdAt: number;
  z: number;
}

type Annotation =
  | (AnnotationBase & { type: "text";      x: Pt; y: Pt; w: Pt; h: Pt; text: string; fontSize: Pt; color: string; fontFamily: string })
  | (AnnotationBase & { type: "highlight"; rects: { x: Pt; y: Pt; w: Pt; h: Pt }[]; color: string; opacity: number })
  | (AnnotationBase & { type: "ink";       points: Pt[]; strokeWidth: Pt; color: string })  // [x0,y0,x1,y1,...]
  | (AnnotationBase & { type: "image";     x: Pt; y: Pt; w: Pt; h: Pt; rotation: number; assetId: string });

interface Workspace {
  id: string;
  schemaVersion: number;
  pdfRevision: number;                   // increments on every buffer replacement
  pages: { pageId: string; sourceIndex: number }[];   // current order
  annotations: Annotation[];
  pendingJob?: { jobId: string; taskType: string; submittedAt: number };
}
```

`pageId` is assigned when a page enters the workspace and survives reorder, rotate, and merge. Deleting a page deletes its annotations (after an undo window). Merging assigns new `pageId`s to the incoming pages.

### 4.5 Persistence (IndexedDB)
Database `pdf-editor`:

| Store | Key | Value |
|---|---|---|
| `workspaces` | `id` | `Workspace` metadata + annotation JSON |
| `buffers` | `[workspaceId, pdfRevision]` | PDF `ArrayBuffer` |
| `assets` | `assetId` | Signature image `Blob` |

- Writes are debounced (500 ms) for annotation edits and immediate for buffer replacement.
- Keep only the current and previous buffer revision (for one-step undo of a server job). All older revisions are deleted.
- Request `navigator.storage.persist()` on first save. Handle `QuotaExceededError` by showing a message and disabling autosave, not by dropping data silently.
- On load, if `pendingJob` exists, the client resumes polling it (Section 7.4).
- **Redaction exception:** after a successful redact job, the client deletes the previous buffer revision and clears undo history. Keeping the pre-redaction PDF would defeat the purpose of redaction.

### 4.6 Job client
- `submitJob(taskType, blob, options)` builds the multipart request and stores `pendingJob` before the response is awaited (fall back on failure).
- Polling: start at 1 s, multiply by 1.5 up to 5 s, plus ±20% jitter. Stop on terminal state, on `AbortSignal`, or after a client-side ceiling of 5 minutes (server timeouts should have fired well before that).
- On `completed`: download the result, validate the `%PDF-` header, write the new buffer revision, bump `pdfRevision`, reload in pdf.js, and reconcile annotations (Section 7.3).
- The UI blocks conflicting local edits while a job is in flight (a read-only banner with a cancel button). This prevents the replaced buffer from silently discarding edits made after upload.

## 5. Backend Design

### 5.1 Components
- **FastAPI gateway:** validates requests, streams uploads to disk, enqueues ARQ jobs, serves status and results. Does no PDF processing.
- **ARQ worker:** one process pulls jobs from Redis. A supervisor function launches the actual task in a child process, enforces the timeout, and reports status.
- **Redis:** ARQ queue plus job-state hashes (`job:{job_id}`).
- **Shared volume:** `/storage/jobs/{job_id}/`.

### 5.2 Job directory

```
/storage/jobs/{job_id}/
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
| `redact` | `PyMuPDF` | For each region: `page.add_redact_annot(rect)` then `page.apply_redactions(images=PDF_REDACT_IMAGE_PIXELS, graphics=PDF_REDACT_LINE_ART_IF_TOUCHED, text=PDF_REDACT_TEXT_REMOVE)`. Save with `garbage=4, deflate=True, clean=True`, then scrub metadata and XMP. Rectangles arrive in the canonical space (Section 4.3) and are mapped with `rect * page.rotation_matrix`. Optional fill color. |
| `html-to-pdf` | `WeasyPrint` | Renders HTML/CSS to a vector PDF with page size and margins from options. A custom `url_fetcher` denies all network and `file://` access except bundled fonts and `data:` URIs (SSRF and local-file-read prevention). Content with `<script>` is not executed (WeasyPrint does not run JS). |

Redaction must remove content, not paint over it. The task verifies success by re-extracting text inside each region with `page.get_text("text", clip=rect)` and failing the job (`REDACTION_VERIFY_FAILED`) if anything remains.

### 5.4 Execution isolation and timeout
- ARQ's job-level `job_timeout` is set to 130 s as a backstop. The authoritative limit is the 120 s subprocess timeout.
- The supervisor starts the task with `subprocess.Popen([...], start_new_session=True)` (own process group), with:
  - `RLIMIT_AS` (memory, default 2 GiB) and `RLIMIT_CPU` via `preexec_fn`/`prlimit`.
  - A scrubbed environment (no Redis URL or other secrets).
  - Working directory set to the job directory.
  - Network access removed at the container level for the worker (`HTML-to-PDF` fonts are bundled).
- On timeout the supervisor sends `SIGTERM` to the process group, waits 5 s, then `SIGKILL`. This also reaps Ghostscript and Tesseract children. The job ends as `failed` with `TIMEOUT`.
- Task code runs in the child as `python -m app.worker.tasks.<name> <job_dir>`. It reads `options.json`, writes `output.pdf.tmp`, then renames it. The child exits `0` on success. Non-zero exit codes map to error codes, and the child writes a one-line machine-readable `error.json`.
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

Key TTL is 65 minutes, refreshed on each state change, so Redis never outlives the file artifacts by much. An absent key with no directory returns `404 JOB_NOT_FOUND`. An absent key with an existing directory is treated as expired, and the cleanup cron removes the directory.

### 5.6 TTL cleanup
- ARQ `cron` task `purge_expired_jobs` runs every 5 minutes.
- It scans `/storage/jobs/*`, and for each directory whose `meta.json.created_at` (fall back to directory mtime) is older than 60 minutes, and whose job is not in `processing` state (a processing job cannot exceed about 130 s, so this only matters across crashes), it deletes the directory with `shutil.rmtree` and sets Redis status to `expired`.
- Directories are deleted by renaming to `/storage/trash/{job_id}` first, then removing. This makes a concurrent download either see the full directory or a 404, not a partial one.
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

Validation (in order, fail fast, no job created):
1. `task_type` known, else `404 UNKNOWN_TASK_TYPE`.
2. Size ≤ `MAX_UPLOAD_MB` (default 100), enforced while streaming, else `413 FILE_TOO_LARGE`.
3. Magic bytes `%PDF-` within the first 1024 bytes (PDF tasks), else `415 INVALID_FILE_TYPE`.
4. `options` parses and passes the Pydantic schema, else `422 INVALID_OPTIONS` with field-level `details`.
5. Redact regions: finite numbers, `w > 0`, `h > 0`, at most 5,000 regions. Page indexes against the real page count are validated by the worker (`PAGE_OUT_OF_RANGE`), because the gateway does not parse the PDF.
6. Queue depth below `MAX_QUEUE_DEPTH`, else `503 QUEUE_FULL` with `Retry-After`.
7. Per-IP rate limit, else `429 RATE_LIMITED`.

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
- `204 No Content`. Idempotent. `404` only for malformed or never-seen IDs.

### 6.5 `GET /healthz` and `GET /readyz`
- `/healthz`: process is up.
- `/readyz`: Redis reachable, `/storage` writable, free disk above threshold. Used by Docker healthchecks.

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
    participant FS as /storage/jobs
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
    UI->>UI: Validate %PDF-, swap buffer, pdfRevision++, reconcile annotations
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
| `redact` | unchanged | Keep annotations. Remove any annotation whose bounding box lies entirely inside a redacted region (it would otherwise visually reintroduce redacted content). Clear undo history and prior buffer revision. |
| `html-to-pdf` | new document | Creates a new workspace tab (or is inserted/merged by user choice). The existing workspace is not replaced. |

The client verifies `pageCount(result) === pageCount(upload)` for `ocr`, `compress`, and `redact`. A mismatch aborts the swap with `RESULT_MISMATCH` and keeps the current buffer.

### 7.4 Resume and recovery
- Tab closed or reloaded mid-job: on startup the client reads `pendingJob` from IndexedDB and calls `GET /jobs/{id}`. `completed` leads to download and swap. `failed`, `404`, or `410` clears `pendingJob` and informs the user. `queued`/`processing` resumes polling.
- If the buffer revision changed after submission (edits happened despite the lock, for example in another tab), the result is offered as "open as new document" instead of replacing the buffer.
- Worker crash mid-job: ARQ retries are **disabled** for these jobs (`max_tries=1`) because the task is not guaranteed idempotent with respect to disk state, and the user can resubmit. A stale `processing` job (no heartbeat for 150 s) is marked `failed` with `WORKER_LOST` by the status endpoint (it checks `started_at` plus a worker heartbeat key).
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
| `JOB_FAILED` | 409 | no | Read the stored error. |
| `PDF_CORRUPT` | job `failed` | no | PyMuPDF/pikepdf could not open the file. Offer "repair" attempt in a later version. |
| `PDF_ENCRYPTED` | job `failed` | no | Password-protected input. |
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
- **Capability URLs:** UUIDv4 job IDs (122 bits of randomness). Add auth (OIDC/API key) and bind jobs to a principal before any public deployment.
- **Untrusted PDFs:** parsers (MuPDF, Ghostscript, qpdf, Tesseract) have a history of memory-safety bugs. The mitigations are subprocess isolation, resource limits, a non-root container user, a read-only root filesystem with a writable `/storage` and `/tmp`, dropped capabilities, and no outbound network from the worker.
- **Ghostscript:** keep `-dSAFER` (the ocrmypdf default).
- **WeasyPrint input:** custom `url_fetcher` (Section 5.3). HTML is treated as untrusted, size-capped, and never rendered in the browser from the server response.
- **Path safety:** all file paths are built from a validated UUID plus constants. User-provided file names are never used on disk.
- **Upload limits:** streaming size cap, request timeout, and queue depth limits to prevent disk exhaustion. A disk-free check rejects new jobs with `503` below the threshold.
- **Redaction guarantees:** content removal plus verification (5.3), metadata scrub, and client-side deletion of pre-redaction buffers (4.5). The UI warns that only the server-redacted copy is safe to share.
- **Transport:** TLS terminated at the reverse proxy in production. `Cache-Control: no-store` on status and result responses.
- **Data retention:** artifacts live at most 60 minutes, and the client can delete them sooner with `DELETE`.

## 10. Deployment

### 10.1 `docker-compose.yml` (outline)

```yaml
services:
  frontend:
    build: ./frontend
    command: npm run dev -- --host 0.0.0.0
    ports: ["5173:5173"]
    volumes: ["./frontend:/app", "/app/node_modules"]
    environment:
      VITE_API_PROXY_TARGET: http://api:8000
    depends_on: [api]

  api:
    build: ./backend
    command: uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
    ports: ["8000:8000"]
    environment: &backend-env
      REDIS_URL: redis://redis:6379/0
      STORAGE_DIR: /storage
      MAX_UPLOAD_MB: "100"
      JOB_TIMEOUT_SECONDS: "120"
      JOB_TTL_MINUTES: "60"
      CORS_ORIGINS: http://localhost:5173
    volumes: ["./backend:/srv/backend", "job-storage:/storage"]
    depends_on:
      redis: { condition: service_healthy }
    healthcheck:
      test: ["CMD", "curl", "-fsS", "http://localhost:8000/readyz"]

  worker:
    build: ./backend
    command: arq app.worker.settings.WorkerSettings
    environment: *backend-env
    volumes: ["./backend:/srv/backend", "job-storage:/storage"]
    depends_on:
      redis: { condition: service_healthy }
    # production: network_mode none is not possible with Redis; use an egress-deny network policy instead.

  redis:
    image: redis:7-alpine
    command: ["redis-server", "--appendonly", "yes"]
    volumes: ["redis-data:/data"]
    healthcheck:
      test: ["CMD", "redis-cli", "ping"]

volumes:
  job-storage:
  redis-data:
```

### 10.2 Configuration (environment variables)

| Variable | Default | Purpose |
|---|---|---|
| `REDIS_URL` | `redis://redis:6379/0` | ARQ + job state |
| `STORAGE_DIR` | `/storage` | Shared job volume |
| `MAX_UPLOAD_MB` | `100` | Upload cap |
| `JOB_TIMEOUT_SECONDS` | `120` | Subprocess timeout |
| `JOB_TTL_MINUTES` | `60` | Artifact lifetime |
| `CLEANUP_INTERVAL_MINUTES` | `5` | Purge cron period |
| `WORKER_MAX_JOBS` | `2` | Concurrent tasks per worker |
| `WORKER_MEMORY_LIMIT_MB` | `2048` | `RLIMIT_AS` per task |
| `MAX_QUEUE_DEPTH` | `50` | Backpressure |
| `RATE_LIMIT_PER_MINUTE` | `20` | Per-IP submissions |
| `CORS_ORIGINS` | `http://localhost:5173` | Allowed origins |

### 10.3 Scaling path
- **Workers:** scale `worker` replicas horizontally. Replace the shared Docker volume with a network filesystem or object storage (S3 with a 60-minute lifecycle rule) once API and workers run on different hosts. The storage helper in `core/` is the only module that touches `/storage`, which keeps this swap local.
- **Frontend:** static build served by a CDN or Nginx in production. Only the Vite dev server runs in Compose.

## 11. Testing Strategy (summary)
- Client: unit tests for the coordinate transforms (round-trip across rotation and zoom), `pageId` tracking across reorder/delete/merge, and the job client's polling/backoff. Playwright end-to-end tests for edit and submit flows with the API mocked.
- Backend: unit tests for option validation and error mapping. Integration tests run the real task subprocesses on fixture PDFs: scanned page for OCR, image-heavy file for compression, a PDF with known text for redaction (assert the text is absent from `get_text()` and from the raw bytes), and sample HTML templates.
- Resilience: timeout test with a task that sleeps (assert the process group is gone), TTL purge test with backdated `meta.json`, and a worker-kill test (assert `WORKER_LOST`).
- Contract: generate the OpenAPI schema from FastAPI and generate TypeScript client types from it in CI, so the two sides cannot drift.

## 12. Open Questions
1. Is single-host deployment (shared volume) acceptable for v1, or is object storage needed from day one?
2. Is authentication required at launch? This affects rate limiting and job ownership.
3. Maximum expected PDF size and page count? This sets memory limits and whether the 120 s timeout is sufficient for OCR on large scans.
4. Should `html-to-pdf` results open in a new tab or be insertable into the current document? The design defaults to a new workspace.
5. Handling of password-protected PDFs: reject (current), or add a decrypt step?
