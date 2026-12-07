/** The shared PDF worker and the per-source setup around it. */
import { bufferRegistry } from "../store/bufferRegistry";
import type { SourceId } from "../types/ids";
import { dropPdfDocument } from "./documentCache";
import { ClientError } from "./errors";
import { PdfWorkerClient, type WorkerLike } from "./PdfWorkerClient";

let client: PdfWorkerClient | null = null;
const loaded = new Map<SourceId, Promise<void>>();

export function getWorkerClient(): PdfWorkerClient {
  client ??= new PdfWorkerClient(
    () =>
      new Worker(new URL("../workers/pdf.worker.ts", import.meta.url), {
        type: "module",
      }) as unknown as WorkerLike,
  );
  return client;
}

/** Sends a copy of the source's bytes to the worker once. Later calls reuse that copy. */
export function ensureWorkerSource(sourceId: SourceId): Promise<void> {
  const existing = loaded.get(sourceId);
  if (existing) return existing;
  const buffer = bufferRegistry.get(sourceId);
  if (!buffer) return Promise.reject(new ClientError("SOURCE_NOT_LOADED"));
  const copy = buffer.slice(0);
  const promise = getWorkerClient()
    .call("LOAD_SOURCE", { sourceId, buffer: copy }, { transfer: [copy] })
    .then(() => undefined);
  loaded.set(sourceId, promise);
  promise.catch(() => {
    if (loaded.get(sourceId) === promise) loaded.delete(sourceId);
  });
  return promise;
}

/** Frees a source everywhere except the registry and IndexedDB (callers handle those). */
export function releaseSource(sourceId: SourceId): void {
  dropPdfDocument(sourceId);
  if (loaded.delete(sourceId)) {
    getWorkerClient()
      .call("DROP_SOURCE", { sourceId })
      .catch(() => undefined);
  }
}
