import "fake-indexeddb/auto";
import { IDBFactory } from "fake-indexeddb";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { memoryStorage, pid, S1, sid, workspace } from "../test/fixtures";
import type { DocumentWorkspace } from "../types/workspace";
import { useEditorStore } from "./editorStore";
import {
  AUTOSAVE_DELAY_MS,
  closeEditorDb,
  deleteBuffers,
  getBuffer,
  getLastWorkspaceId,
  isQuotaExceeded,
  LAST_WORKSPACE_KEY,
  listBufferSourceIds,
  loadWorkspaceRecord,
  openEditorDb,
  persistBuffer,
  putBuffer,
  QUOTA_MESSAGE,
  SAVE_FAILED_MESSAGE,
  saveWorkspace,
  startAutosave,
  type AutosaveHandle,
} from "./persistence";

const state = () => useEditorStore.getState();
const quotaError = () => new DOMException("The quota has been exceeded.", "QuotaExceededError");

let handle: AutosaveHandle | null = null;

beforeEach(async () => {
  await closeEditorDb();
  vi.stubGlobal("indexedDB", new IDBFactory()); // a fresh, empty database per test
  vi.stubGlobal("localStorage", memoryStorage());
  state().replaceWorkspace(workspace());
  state().setPersistence({ autosave: true, error: null });
});

afterEach(async () => {
  handle?.stop();
  handle = null;
  vi.useRealTimers();
  await closeEditorDb();
  vi.unstubAllGlobals();
});

describe("database", () => {
  it("has the three stores from design Section 4.5", async () => {
    const db = await openEditorDb();
    expect(db.name).toBe("pdf-editor");
    for (const name of ["workspaces", "buffers", "assets"] as const) {
      expect(db.objectStoreNames.contains(name)).toBe(true);
    }
    expect(db.objectStoreNames.length).toBe(3);
  });

  it("saves and loads a workspace (only serializable fields)", async () => {
    await saveWorkspace(state());
    const loaded = await loadWorkspaceRecord("workspace-1");
    expect(loaded).toEqual(workspace());
    expect(loaded && "view" in loaded).toBe(false);
  });

  it("stores buffers under [workspaceId, sourceId] and lists them per workspace", async () => {
    const bytes = new Uint8Array([1, 2, 3]).buffer;
    await putBuffer("w1", S1, bytes);
    await putBuffer("w1", sid("s2"), new ArrayBuffer(1));
    await putBuffer("w2", S1, new ArrayBuffer(1));
    expect(new Uint8Array((await getBuffer("w1", S1))!)).toEqual(new Uint8Array([1, 2, 3]));
    expect((await listBufferSourceIds("w1")).sort()).toEqual([S1, "s2"].sort());
    await deleteBuffers("w1", [S1]);
    expect(await listBufferSourceIds("w1")).toEqual(["s2"]);
    expect(await listBufferSourceIds("w2")).toEqual([S1]);
  });

  it("recognizes quota errors", () => {
    expect(isQuotaExceeded(quotaError())).toBe(true);
    expect(isQuotaExceeded(new Error("other"))).toBe(false);
    expect(isQuotaExceeded(null)).toBe(false);
  });
});

describe("autosave", () => {
  it("debounces a burst of edits into one save of the latest workspace", async () => {
    vi.useFakeTimers();
    const save = vi.fn<(ws: DocumentWorkspace) => Promise<void>>(() => Promise.resolve());
    handle = startAutosave({ save });

    state().movePages([pid("p3")], 0);
    await vi.advanceTimersByTimeAsync(AUTOSAVE_DELAY_MS - 100);
    state().rotatePages([pid("p1")], 90);
    await vi.advanceTimersByTimeAsync(AUTOSAVE_DELAY_MS - 1);
    expect(save).not.toHaveBeenCalled();

    await vi.advanceTimersByTimeAsync(1);
    expect(save).toHaveBeenCalledTimes(1);
    const saved = save.mock.calls[0][0];
    expect(saved.revision).toBe(state().revision);
    expect(saved.pageOrder.map(String)).toEqual(["p3", "p1", "p2", "p4"]);
    expect("view" in saved).toBe(false);
  });

  it("ignores view-only changes", async () => {
    vi.useFakeTimers();
    const save = vi.fn<(ws: DocumentWorkspace) => Promise<void>>(() => Promise.resolve());
    handle = startAutosave({ save });
    state().setView({ zoom: 2 });
    await vi.advanceTimersByTimeAsync(AUTOSAVE_DELAY_MS * 2);
    expect(save).not.toHaveBeenCalled();
  });

  it("writes to IndexedDB and remembers the last workspace id", async () => {
    handle = startAutosave({ delayMs: 10_000 });
    state().movePages([pid("p3")], 0);
    await handle.flush(); // run the scheduled save now
    expect((await loadWorkspaceRecord("workspace-1"))?.revision).toBe(8);
    expect(getLastWorkspaceId()).toBe("workspace-1");
    expect(localStorage.getItem(LAST_WORKSPACE_KEY)).toBe("workspace-1");
  });

  it("a quota error turns autosave off and records the message", async () => {
    vi.useFakeTimers();
    const save = vi.fn<(ws: DocumentWorkspace) => Promise<void>>(() => Promise.reject(quotaError()));
    handle = startAutosave({ save });

    state().movePages([pid("p3")], 0);
    await vi.advanceTimersByTimeAsync(AUTOSAVE_DELAY_MS);
    expect(state().persistence).toEqual({ autosave: false, error: QUOTA_MESSAGE });

    state().movePages([pid("p1")], 0); // the document still works in memory...
    await vi.advanceTimersByTimeAsync(AUTOSAVE_DELAY_MS * 2);
    expect(save).toHaveBeenCalledTimes(1); // ...but nothing more is written
  });

  it("other errors are recorded and cleared by the next successful save", async () => {
    vi.useFakeTimers();
    const save = vi
      .fn<(ws: DocumentWorkspace) => Promise<void>>()
      .mockRejectedValueOnce(new Error("disk"))
      .mockResolvedValue(undefined);
    handle = startAutosave({ save });

    state().movePages([pid("p3")], 0);
    await vi.advanceTimersByTimeAsync(AUTOSAVE_DELAY_MS);
    expect(state().persistence).toEqual({ autosave: true, error: SAVE_FAILED_MESSAGE });

    state().movePages([pid("p1")], 0);
    await vi.advanceTimersByTimeAsync(AUTOSAVE_DELAY_MS);
    expect(state().persistence).toEqual({ autosave: true, error: null });
  });

  it("stop cancels a scheduled save", async () => {
    vi.useFakeTimers();
    const save = vi.fn<(ws: DocumentWorkspace) => Promise<void>>(() => Promise.resolve());
    handle = startAutosave({ save });
    state().movePages([pid("p3")], 0);
    handle.stop();
    await vi.advanceTimersByTimeAsync(AUTOSAVE_DELAY_MS * 2);
    expect(save).not.toHaveBeenCalled();
  });
});

describe("persistBuffer", () => {
  it("writes immediately", async () => {
    await persistBuffer("workspace-1", S1, new ArrayBuffer(4));
    expect((await getBuffer("workspace-1", S1))?.byteLength).toBe(4);
  });
});
