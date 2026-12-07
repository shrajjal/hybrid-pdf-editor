/**
 * PDF worker (design Section 14.4). Handles page metadata (pdf-lib), source caching, and thumbnail
 * rendering (pdfjs-dist in fake-worker mode, drawing to an OffscreenCanvas). EXPORT_PDF arrives in M8.
 *
 * Errors never cross the boundary as exceptions: every failure becomes an `ERROR` reply.
 */
import { EncryptedPDFError, PDFDocument } from "pdf-lib";
import { getDocument, type PDFDocumentProxy, type RenderTask } from "pdfjs-dist";
import * as pdfjsWorker from "pdfjs-dist/build/pdf.worker.min.mjs";
import { ClientError } from "../pdf/errors";
import type { SourceId } from "../types/ids";
import type {
  ClientErrorCode,
  PageMeta,
  WorkerFailure,
  WorkerPayloads,
  WorkerRequest,
} from "../types/pdfWorker";
import { normalizeRotation } from "../utils/coordinates";

// Makes pdf.js run its parser on this thread instead of spawning a nested worker.
(globalThis as unknown as { pdfjsWorker: unknown }).pdfjsWorker = pdfjsWorker;

interface WorkerScope {
  onmessage: ((event: MessageEvent<WorkerRequest>) => void) | null;
  postMessage(message: unknown, transfer?: Transferable[]): void;
}
const scope = self as unknown as WorkerScope;

// ---------------------------------------------------------------- pdf.js helpers

interface CanvasAndContext {
  canvas: OffscreenCanvas | null;
  context: OffscreenCanvasRenderingContext2D | null;
}

/** pdf.js needs a canvas factory that does not touch `document`, which a worker does not have. */
class OffscreenCanvasFactory {
  create(width: number, height: number): CanvasAndContext {
    const canvas = new OffscreenCanvas(Math.max(1, width), Math.max(1, height));
    return { canvas, context: canvas.getContext("2d") };
  }
  reset(target: CanvasAndContext, width: number, height: number): void {
    if (!target.canvas) return;
    target.canvas.width = Math.max(1, width);
    target.canvas.height = Math.max(1, height);
  }
  destroy(target: CanvasAndContext): void {
    if (target.canvas) {
      target.canvas.width = 0;
      target.canvas.height = 0;
    }
    target.canvas = null;
    target.context = null;
  }
}

const sources = new Map<SourceId, ArrayBuffer>();
const documents = new Map<SourceId, Promise<PDFDocumentProxy>>();

function loadDocument(sourceId: SourceId): Promise<PDFDocumentProxy> {
  const cached = documents.get(sourceId);
  if (cached) return cached;
  const buffer = sources.get(sourceId);
  if (!buffer) return Promise.reject(new ClientError("SOURCE_NOT_LOADED"));
  const params = { data: new Uint8Array(buffer.slice(0)), CanvasFactory: OffscreenCanvasFactory };
  const promise = getDocument(params as unknown as Parameters<typeof getDocument>[0]).promise;
  documents.set(sourceId, promise);
  promise.catch(() => documents.delete(sourceId));
  return promise;
}

function dropSource(sourceId: SourceId): void {
  sources.delete(sourceId);
  const doc = documents.get(sourceId);
  documents.delete(sourceId);
  void doc?.then((d) => d.destroy()).catch(() => undefined);
}

// ---------------------------------------------------------------- in-flight tracking

const inflight = new Set<number>();
const cancelled = new Set<number>();
const activeRenders = new Map<number, RenderTask>();

function throwIfCancelled(id: number): void {
  if (cancelled.has(id)) throw new ClientError("CANCELLED");
}

// ---------------------------------------------------------------- handlers

type Handlers = {
  [K in keyof WorkerPayloads]: (
    payload: WorkerPayloads[K]["req"],
    id: number,
  ) => Promise<WorkerPayloads[K]["res"]>;
};

const handlers: Handlers = {
  LOAD_SOURCE({ sourceId, buffer }) {
    dropSource(sourceId);
    sources.set(sourceId, buffer);
    return Promise.resolve({ sourceId });
  },

  DROP_SOURCE({ sourceId }) {
    dropSource(sourceId);
    return Promise.resolve({ sourceId });
  },

  async EXTRACT_PAGE_META({ buffer }) {
    let doc: PDFDocument;
    try {
      doc = await PDFDocument.load(new Uint8Array(buffer));
    } catch (error) {
      if (error instanceof EncryptedPDFError) throw new ClientError("PDF_ENCRYPTED_UNSUPPORTED");
      throw new ClientError("PDF_PARSE_FAILED");
    }
    const pages: PageMeta[] = doc.getPages().map((page, index) => {
      const box = page.getCropBox();
      return {
        index,
        width: box.width,
        height: box.height,
        cropBox: { x: box.x, y: box.y, width: box.width, height: box.height },
        intrinsicRotation: normalizeRotation(page.getRotation().angle),
      };
    });
    return { pageCount: pages.length, pages };
  },

  EXPORT_PDF() {
    return Promise.reject(new ClientError("EXPORT_FAILED", "Export is not available yet."));
  },

  async RENDER_THUMBNAIL({ sourceId, sourceIndex, rotation, maxWidthPx, dpr }, id) {
    const doc = await loadDocument(sourceId);
    throwIfCancelled(id);
    const page = await doc.getPage(sourceIndex + 1);
    try {
      throwIfCancelled(id);
      const base = page.getViewport({ scale: 1, rotation });
      const targetWidth = Math.max(1, Math.ceil(maxWidthPx * dpr));
      const viewport = page.getViewport({ scale: targetWidth / base.width, rotation });
      const canvas = new OffscreenCanvas(targetWidth, Math.max(1, Math.round(viewport.height)));
      const context = canvas.getContext("2d");
      if (!context) throw new ClientError("RENDER_FAILED");

      const task = page.render({
        canvasContext: context as unknown as CanvasRenderingContext2D,
        canvas: canvas as unknown as HTMLCanvasElement,
        viewport,
      });
      activeRenders.set(id, task);
      try {
        await task.promise;
      } catch (error) {
        if (error instanceof Error && error.name === "RenderingCancelledException") {
          throw new ClientError("CANCELLED");
        }
        throw error;
      } finally {
        activeRenders.delete(id);
      }
      throwIfCancelled(id);
      return { bitmap: canvas.transferToImageBitmap() };
    } finally {
      page.cleanup();
    }
  },

  CANCEL({ targetId }) {
    if (inflight.has(targetId)) {
      cancelled.add(targetId);
      activeRenders.get(targetId)?.cancel();
    }
    return Promise.resolve({ targetId });
  },
};

// ---------------------------------------------------------------- dispatch

function toFailure(id: number, error: unknown): WorkerFailure {
  let code: ClientErrorCode = "RENDER_FAILED";
  let message = "The PDF worker could not complete the request.";
  if (error instanceof ClientError) {
    message = error.message;
    if (error.code !== "SOURCE_MISMATCH") code = error.code;
  } else if (error instanceof Error && error.name === "PasswordException") {
    code = "PDF_ENCRYPTED_UNSUPPORTED";
  }
  return { type: "ERROR", id, error: { code, message } };
}

async function handle(request: WorkerRequest): Promise<void> {
  const { id, type } = request;
  inflight.add(id);
  try {
    const handler = handlers[type] as (payload: unknown, id: number) => Promise<unknown>;
    const result = await handler(request.payload, id);
    const transfer: Transferable[] = [];
    if (type === "RENDER_THUMBNAIL") transfer.push((result as { bitmap: ImageBitmap }).bitmap);
    scope.postMessage({ type: `${type}_OK`, id, payload: result }, transfer);
  } catch (error) {
    scope.postMessage(toFailure(id, error));
  } finally {
    inflight.delete(id);
    cancelled.delete(id);
  }
}

scope.onmessage = (event) => {
  void handle(event.data);
};
