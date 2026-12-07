import { describe, expect, it, vi } from "vitest";
import type { SourceId } from "../types/ids";
import type { WorkerRequest, WorkerResponse } from "../types/pdfWorker";
import { ClientError } from "./errors";
import { PdfWorkerClient, type WorkerLike } from "./PdfWorkerClient";

class FakeWorker implements WorkerLike {
  posted: { message: WorkerRequest; transfer?: Transferable[] }[] = [];
  terminated = false;
  onmessage: ((event: MessageEvent<WorkerResponse>) => void) | null = null;
  onerror: ((event: ErrorEvent) => void) | null = null;

  postMessage(message: unknown, transfer?: Transferable[]): void {
    this.posted.push({ message: message as WorkerRequest, transfer });
  }
  terminate(): void {
    this.terminated = true;
  }
  reply(response: WorkerResponse): void {
    this.onmessage?.({ data: response } as MessageEvent<WorkerResponse>);
  }
  crash(): void {
    this.onerror?.({} as ErrorEvent);
  }
}

const sourceId = "source-1" as SourceId;

function setup() {
  const workers: FakeWorker[] = [];
  const create = vi.fn(() => {
    const worker = new FakeWorker();
    workers.push(worker);
    return worker;
  });
  return { client: new PdfWorkerClient(create), workers, create };
}

describe("PdfWorkerClient", () => {
  it("creates the worker lazily, on the first call", () => {
    const { client, create } = setup();
    expect(create).not.toHaveBeenCalled();
    void client.call("DROP_SOURCE", { sourceId });
    expect(create).toHaveBeenCalledTimes(1);
  });

  it("posts { type, id, payload } and resolves with the matching _OK payload", async () => {
    const { client, workers } = setup();
    const result = client.call("DROP_SOURCE", { sourceId });
    expect(workers[0].posted[0].message).toEqual({ type: "DROP_SOURCE", id: 1, payload: { sourceId } });
    workers[0].reply({ type: "DROP_SOURCE_OK", id: 1, payload: { sourceId } });
    await expect(result).resolves.toEqual({ sourceId });
  });

  it("matches replies to requests by id, in any order", async () => {
    const { client, workers } = setup();
    const first = client.call("DROP_SOURCE", { sourceId });
    const second = client.call("CANCEL", { targetId: 99 });
    workers[0].reply({ type: "CANCEL_OK", id: 2, payload: { targetId: 99 } });
    workers[0].reply({ type: "DROP_SOURCE_OK", id: 1, payload: { sourceId } });
    await expect(second).resolves.toEqual({ targetId: 99 });
    await expect(first).resolves.toEqual({ sourceId });
  });

  it("rejects with a ClientError carrying the worker's error code", async () => {
    const { client, workers } = setup();
    const result = client.call("EXTRACT_PAGE_META", { buffer: new ArrayBuffer(8) });
    workers[0].reply({
      type: "ERROR",
      id: 1,
      error: { code: "PDF_ENCRYPTED_UNSUPPORTED", message: "encrypted" },
    });
    await expect(result).rejects.toMatchObject({ name: "ClientError", code: "PDF_ENCRYPTED_UNSUPPORTED" });
  });

  it("passes the transfer list to postMessage", () => {
    const { client, workers } = setup();
    const buffer = new ArrayBuffer(8);
    void client.call("LOAD_SOURCE", { sourceId, buffer }, { transfer: [buffer] });
    expect(workers[0].posted[0].transfer).toEqual([buffer]);
  });

  it("rejects an already aborted call without starting the worker", async () => {
    const { client, create } = setup();
    const controller = new AbortController();
    controller.abort();
    await expect(client.call("DROP_SOURCE", { sourceId }, { signal: controller.signal })).rejects.toMatchObject({
      code: "CANCELLED",
    });
    expect(create).not.toHaveBeenCalled();
  });

  it("aborting rejects with CANCELLED, tells the worker to drop it, and ignores a late reply", async () => {
    const { client, workers } = setup();
    const controller = new AbortController();
    const result = client.call("DROP_SOURCE", { sourceId }, { signal: controller.signal });
    controller.abort();
    await expect(result).rejects.toMatchObject({ code: "CANCELLED" });

    const cancel = workers[0].posted[1].message;
    expect(cancel.type).toBe("CANCEL");
    expect(cancel.payload).toEqual({ targetId: 1 });
    expect(() => workers[0].reply({ type: "DROP_SOURCE_OK", id: 1, payload: { sourceId } })).not.toThrow();
  });

  it("a worker crash rejects every pending call and the next call starts a new worker", async () => {
    const { client, workers, create } = setup();
    const a = client.call("DROP_SOURCE", { sourceId });
    const b = client.call("DROP_SOURCE", { sourceId });
    workers[0].crash();
    await expect(a).rejects.toBeInstanceOf(ClientError);
    await expect(b).rejects.toMatchObject({ code: "RENDER_FAILED" });
    expect(workers[0].terminated).toBe(true);

    const next = client.call("DROP_SOURCE", { sourceId });
    expect(create).toHaveBeenCalledTimes(2);
    workers[1].reply({ type: "DROP_SOURCE_OK", id: 3, payload: { sourceId } });
    await expect(next).resolves.toEqual({ sourceId });
  });

  it("rejects when the worker cannot be created", async () => {
    const client = new PdfWorkerClient(() => {
      throw new Error("no worker support");
    });
    await expect(client.call("DROP_SOURCE", { sourceId })).rejects.toMatchObject({ code: "RENDER_FAILED" });
  });

  it("dispose terminates the worker and rejects pending calls", async () => {
    const { client, workers } = setup();
    const pending = client.call("DROP_SOURCE", { sourceId });
    client.dispose();
    await expect(pending).rejects.toMatchObject({ code: "CANCELLED" });
    expect(workers[0].terminated).toBe(true);
  });
});
