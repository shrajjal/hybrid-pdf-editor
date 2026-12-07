import "fake-indexeddb/auto";
import { IDBFactory } from "fake-indexeddb";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { memoryStorage, pageNode, pid, S1, sid, sourceMeta, workspace } from "../test/fixtures";
import type { PendingJob } from "../types/workspace";
import { bufferRegistry } from "./bufferRegistry";
import { emptyWorkspace, useEditorStore } from "./editorStore";
import { referencedSourceIds, restoreLastWorkspace } from "./loadWorkspace";
import {
  closeEditorDb,
  getLastWorkspaceId,
  listBufferSourceIds,
  loadWorkspaceRecord,
  putBuffer,
  rememberLastWorkspace,
  saveWorkspace,
} from "./persistence";

const S2 = sid("unreferenced");
const S3 = sid("pre-job-only");
const STRAY = sid("stray");
const state = () => useEditorStore.getState();

beforeEach(async () => {
  await closeEditorDb();
  vi.stubGlobal("indexedDB", new IDBFactory());
  vi.stubGlobal("localStorage", memoryStorage());
  state().replaceWorkspace(emptyWorkspace());
  bufferRegistry.clear();
});

afterEach(async () => {
  await closeEditorDb();
  vi.unstubAllGlobals();
});

/** S1 used by pages, S3 only by the pre-job snapshot, S2 by nothing; plus a buffer with no meta. */
async function seed(pendingJob: PendingJob | null = null) {
  const ws = workspace({
    sources: { [S1]: sourceMeta(S1), [S2]: sourceMeta(S2), [S3]: sourceMeta(S3) },
    preJobSnapshot: {
      taskType: "compress",
      pages: { [pid("old")]: pageNode("old", 0, S3) },
      pageOrder: [pid("old")],
    },
    pendingJob,
  });
  await saveWorkspace(ws);
  for (const id of [S1, S2, S3, STRAY]) await putBuffer(ws.id, id, new ArrayBuffer(8));
  rememberLastWorkspace(ws.id);
  return ws;
}

describe("restoreLastWorkspace", () => {
  it("returns empty when there is no last workspace", async () => {
    expect(await restoreLastWorkspace()).toEqual({
      status: "empty",
      droppedSourceIds: [],
      missingBufferIds: [],
    });
  });

  it("forgets a last-workspace id whose record is gone", async () => {
    rememberLastWorkspace("gone");
    expect((await restoreLastWorkspace()).status).toBe("empty");
    expect(getLastWorkspaceId()).toBeNull();
  });

  it("restores the workspace and garbage-collects unreferenced sources", async () => {
    const ws = await seed();
    const result = await restoreLastWorkspace();

    expect(result).toEqual({ status: "restored", droppedSourceIds: [S2], missingBufferIds: [] });
    expect(Object.keys(state().sources).sort()).toEqual([S1, S3].sort());
    expect(bufferRegistry.ids().sort()).toEqual([S1, S3].sort());
    expect((await listBufferSourceIds(ws.id)).sort()).toEqual([S1, S3].sort());
    expect(Object.keys((await loadWorkspaceRecord(ws.id))!.sources).sort()).toEqual([S1, S3].sort());

    expect(state().pageOrder).toEqual(ws.pageOrder);
    expect(state().revision).toBe(ws.revision); // loading never bumps the revision
    expect(useEditorStore.temporal.getState().pastStates).toHaveLength(0);
    expect(state().jobLock).toBe(false);
  });

  it("restores jobLock for an unfinished job", async () => {
    const job: PendingJob = {
      jobId: "job-1",
      taskType: "ocr",
      submittedAt: 1,
      baseRevision: 7,
      pageIds: [pid("p1")],
      redactionBoxIds: [],
    };
    await seed(job);
    await restoreLastWorkspace();
    expect(state().pendingJob).toEqual(job);
    expect(state().jobLock).toBe(true);
  });

  it("reports referenced sources whose bytes are missing", async () => {
    const ws = workspace();
    await saveWorkspace(ws);
    rememberLastWorkspace(ws.id);
    const result = await restoreLastWorkspace();
    expect(result.missingBufferIds).toEqual([S1]);
    expect(bufferRegistry.has(S1)).toBe(false);
  });

  it("drops registry buffers that the restored workspace does not use", async () => {
    bufferRegistry.put(sid("leftover"), new ArrayBuffer(1));
    await seed();
    await restoreLastWorkspace();
    expect(bufferRegistry.has(sid("leftover"))).toBe(false);
  });
});

describe("referencedSourceIds", () => {
  it("includes page sources and pre-job snapshot sources", () => {
    const ws = workspace({
      preJobSnapshot: {
        taskType: "ocr",
        pages: { [pid("old")]: pageNode("old", 0, S3) },
        pageOrder: [pid("old")],
      },
    });
    expect([...referencedSourceIds(ws)].sort()).toEqual([S1, S3].sort());
  });
});
