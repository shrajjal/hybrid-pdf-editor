/**
 * Thumbnail rendering (task 7.7). The worker draws to an OffscreenCanvas and sends back an
 * ImageBitmap. Without OffscreenCanvas, or if the worker fails, the main-thread renderer is used.
 * At most two thumbnails render at a time, and aborting a request drops it from the queue.
 */
import type { PageNode } from "../types/workspace";
import { displaySizePt } from "../utils/coordinates";
import { isClientError } from "./errors";
import { getPdfDocument } from "./documentCache";
import { renderPage } from "./PageRenderer";
import { ensureWorkerSource, getWorkerClient } from "./runtime";

const MAX_CONCURRENT = 2;

interface Waiter {
  resolve(): void;
  reject(error: unknown): void;
}

let running = 0;
const waiting: Waiter[] = [];

const abortError = (): DOMException => new DOMException("Aborted", "AbortError");

function acquire(signal: AbortSignal): Promise<void> {
  if (signal.aborted) return Promise.reject(abortError());
  if (running < MAX_CONCURRENT) {
    running++;
    return Promise.resolve();
  }
  return new Promise<void>((resolve, reject) => {
    const onAbort = (): void => {
      const index = waiting.indexOf(waiter);
      if (index >= 0) waiting.splice(index, 1);
      reject(abortError());
    };
    const waiter: Waiter = {
      resolve: () => {
        signal.removeEventListener("abort", onAbort);
        resolve();
      },
      reject,
    };
    waiting.push(waiter);
    signal.addEventListener("abort", onAbort, { once: true });
  });
}

function release(): void {
  const next = waiting.shift();
  if (next) next.resolve(); // the slot passes straight to the next waiter
  else running--;
}

let offscreenSupported: boolean | null = null;

function workerThumbnailsSupported(): boolean {
  offscreenSupported ??=
    typeof Worker !== "undefined" &&
    typeof OffscreenCanvas !== "undefined" &&
    typeof createImageBitmap === "function" &&
    new OffscreenCanvas(1, 1).getContext("2d") !== null;
  return offscreenSupported;
}

export interface ThumbnailOptions {
  maxWidthPx: number;
  dpr: number;
  signal: AbortSignal;
}

async function drawFromWorker(node: PageNode, canvas: HTMLCanvasElement, options: ThumbnailOptions) {
  const { maxWidthPx, dpr, signal } = options;
  await ensureWorkerSource(node.sourceId);
  const { bitmap } = await getWorkerClient().call(
    "RENDER_THUMBNAIL",
    { sourceId: node.sourceId, sourceIndex: node.sourceIndex, rotation: node.rotation, maxWidthPx, dpr },
    { signal },
  );
  const context = canvas.getContext("2d");
  if (signal.aborted || !context) {
    bitmap.close();
    return;
  }
  canvas.width = bitmap.width;
  canvas.height = bitmap.height;
  context.drawImage(bitmap, 0, 0);
  bitmap.close();
}

async function drawOnMainThread(node: PageNode, canvas: HTMLCanvasElement, options: ThumbnailOptions) {
  const { maxWidthPx, dpr, signal } = options;
  const doc = await getPdfDocument(node.sourceId);
  if (signal.aborted) return;
  const zoom = maxWidthPx / displaySizePt(node).width;
  const handle = renderPage(doc, node.sourceIndex + 1, canvas, { rotation: node.rotation, zoom, dpr });
  signal.addEventListener("abort", () => handle.dispose(), { once: true });
  await handle.done;
}

/** Draws a thumbnail of `node` into `canvas`. Rejects (with AbortError or CANCELLED) when aborted. */
export async function renderThumbnail(
  node: PageNode,
  canvas: HTMLCanvasElement,
  options: ThumbnailOptions,
): Promise<void> {
  await acquire(options.signal);
  try {
    if (options.signal.aborted) return;
    if (workerThumbnailsSupported()) {
      try {
        await drawFromWorker(node, canvas, options);
        return;
      } catch (error) {
        if (options.signal.aborted || isClientError(error, "CANCELLED")) return;
        // Any other worker failure falls through to the main-thread renderer.
      }
    }
    await drawOnMainThread(node, canvas, options);
  } finally {
    release();
  }
}
