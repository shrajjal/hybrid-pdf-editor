/**
 * Main-thread client for pdf.worker.ts (design Section 14.4).
 *
 * `call()` posts `{ type, id, payload }` and resolves with the matching `<type>_OK` payload.
 * An `ERROR` reply rejects with a ClientError. Aborting a call rejects it with CANCELLED and tells
 * the worker to drop the request. If the worker crashes, every pending call is rejected and the
 * next call starts a fresh worker.
 */
import type { WorkerPayloads, WorkerRequest, WorkerResponse } from "../types/pdfWorker";
import { ClientError } from "./errors";

/** The part of `Worker` this client uses, so tests can pass a fake. */
export interface WorkerLike {
  postMessage(message: unknown, transfer?: Transferable[]): void;
  terminate(): void;
  onmessage: ((event: MessageEvent<WorkerResponse>) => void) | null;
  onerror: ((event: ErrorEvent) => void) | null;
}

export interface CallOptions {
  /** Buffers to transfer (not copy) to the worker. */
  transfer?: Transferable[];
  signal?: AbortSignal;
}

interface Pending {
  resolve(value: unknown): void;
  reject(error: unknown): void;
}

export class PdfWorkerClient {
  #create: () => WorkerLike;
  #worker: WorkerLike | null = null;
  #nextId = 1;
  #pending = new Map<number, Pending>();

  constructor(create: () => WorkerLike) {
    this.#create = create;
  }

  call<K extends keyof WorkerPayloads>(
    type: K,
    payload: WorkerPayloads[K]["req"],
    options: CallOptions = {},
  ): Promise<WorkerPayloads[K]["res"]> {
    const { signal, transfer } = options;
    if (signal?.aborted) return Promise.reject(new ClientError("CANCELLED"));

    let worker: WorkerLike;
    try {
      worker = this.#ensureWorker();
    } catch {
      return Promise.reject(new ClientError("RENDER_FAILED", "The PDF worker could not be started."));
    }

    const id = this.#nextId++;
    return new Promise<WorkerPayloads[K]["res"]>((resolve, reject) => {
      const onAbort = (): void => {
        if (!this.#pending.delete(id)) return;
        this.#send(worker, "CANCEL", { targetId: id });
        reject(new ClientError("CANCELLED"));
      };
      const finish = (): void => signal?.removeEventListener("abort", onAbort);

      this.#pending.set(id, {
        resolve: (value) => {
          finish();
          resolve(value as WorkerPayloads[K]["res"]);
        },
        reject: (error) => {
          finish();
          reject(error);
        },
      });
      signal?.addEventListener("abort", onAbort, { once: true });

      try {
        const request = { type, id, payload } as WorkerRequest;
        worker.postMessage(request, transfer ?? []);
      } catch (error) {
        this.#pending.delete(id);
        finish();
        reject(error instanceof ClientError ? error : new ClientError("RENDER_FAILED"));
      }
    });
  }

  /** Stops the worker and rejects anything still pending. */
  dispose(): void {
    const worker = this.#worker;
    this.#worker = null;
    worker?.terminate();
    this.#failAll(new ClientError("CANCELLED"));
  }

  #send<K extends keyof WorkerPayloads>(worker: WorkerLike, type: K, payload: WorkerPayloads[K]["req"]): void {
    try {
      worker.postMessage({ type, id: this.#nextId++, payload } as WorkerRequest);
    } catch {
      // Best effort: the request being cancelled is already rejected locally.
    }
  }

  #ensureWorker(): WorkerLike {
    if (this.#worker) return this.#worker;
    const worker = this.#create();
    worker.onmessage = (event) => this.#onMessage(event.data);
    worker.onerror = () => {
      if (this.#worker === worker) this.#worker = null;
      worker.terminate();
      this.#failAll(new ClientError("RENDER_FAILED", "The PDF worker stopped unexpectedly."));
    };
    this.#worker = worker;
    return worker;
  }

  #onMessage(message: WorkerResponse): void {
    const pending = this.#pending.get(message.id);
    if (!pending) return; // cancelled or unknown: ignore late replies
    this.#pending.delete(message.id);
    if (message.type === "ERROR") {
      pending.reject(new ClientError(message.error.code, message.error.message));
    } else {
      pending.resolve(message.payload);
    }
  }

  #failAll(error: ClientError): void {
    const all = [...this.#pending.values()];
    this.#pending.clear();
    for (const pending of all) pending.reject(error);
  }
}
