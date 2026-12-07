import { beforeEach, describe, expect, it } from "vitest";
import { aid, containsArrayBuffer, pid, S1, textAnnotation, workspace } from "../test/fixtures";
import type { AnnotationItem } from "../types/annotations";
import type { PendingJob } from "../types/workspace";
import { bufferRegistry } from "./bufferRegistry";
import { clearHistory, HISTORY_LIMIT, redo, undo, useEditorStore, workspaceSnapshot } from "./editorStore";

const state = () => useEditorStore.getState();
const history = () => useEditorStore.temporal.getState();
const order = () => state().pageOrder.map(String);

const pendingJob: PendingJob = {
  jobId: "job-1",
  taskType: "compress",
  submittedAt: 1,
  baseRevision: 7,
  pageIds: [pid("p1")],
  redactionBoxIds: [],
};

beforeEach(() => {
  state().replaceWorkspace(workspace());
  state().setPersistence({ autosave: true, error: null });
  bufferRegistry.clear();
});

describe("replaceWorkspace", () => {
  it("loads the workspace without a revision bump and with empty history", () => {
    state().replaceWorkspace(workspace({ revision: 3 }));
    expect(state().revision).toBe(3);
    expect(history().pastStates).toHaveLength(0);
    expect(state().view.currentPageId).toBe("p1");
    expect(state().jobLock).toBe(false);
  });

  it("restores jobLock from a pending job", () => {
    state().replaceWorkspace(workspace({ pendingJob }));
    expect(state().jobLock).toBe(true);
    expect(state().pendingJob).toEqual(pendingJob);
  });

  it("workspaceSnapshot holds only serializable workspace fields", () => {
    const snap = workspaceSnapshot(state());
    expect(Object.keys(snap).sort()).toEqual(
      [
        "annotations",
        "id",
        "name",
        "pageOrder",
        "pages",
        "pendingJob",
        "preJobSnapshot",
        "revision",
        "schemaVersion",
        "sources",
      ].sort(),
    );
    expect(() => structuredClone(snap)).not.toThrow();
  });
});

describe("movePages (toIndex counts positions after the moved pages are removed)", () => {
  it("moves one page to the front", () => {
    state().movePages([pid("p3")], 0);
    expect(order()).toEqual(["p3", "p1", "p2", "p4"]);
  });

  it("moves to the end with toIndex = remaining length, and clamps larger values", () => {
    state().movePages([pid("p1")], 3);
    expect(order()).toEqual(["p2", "p3", "p4", "p1"]);
    state().movePages([pid("p2")], 99);
    expect(order()).toEqual(["p3", "p4", "p1", "p2"]);
  });

  it("keeps the document order of the moved pages, whatever order the ids are given in", () => {
    state().movePages([pid("p4"), pid("p2")], 0);
    expect(order()).toEqual(["p2", "p4", "p1", "p3"]);
  });

  it("a move that changes nothing, or names unknown pages, adds no history", () => {
    state().movePages([pid("p1")], 0);
    state().movePages([pid("nope")], 2);
    expect(history().pastStates).toHaveLength(0);
    expect(state().revision).toBe(7);
  });

  it("undo and redo restore the order", () => {
    const before = state().pageOrder;
    state().movePages([pid("p3")], 0);
    undo();
    expect(state().pageOrder).toBe(before); // same reference: structural sharing
    redo();
    expect(order()).toEqual(["p3", "p1", "p2", "p4"]);
  });
});

describe("rotatePages", () => {
  it("rotates by the delta and normalizes", () => {
    state().rotatePages([pid("p1")], 90);
    state().rotatePages([pid("p2")], -90);
    state().rotatePages([pid("p3")], 180);
    state().rotatePages([pid("p3")], 180);
    expect(state().pages[pid("p1")].rotation).toBe(90);
    expect(state().pages[pid("p2")].rotation).toBe(270);
    expect(state().pages[pid("p3")].rotation).toBe(0);
  });

  it("is one undo step for several pages and never mutates the old objects", () => {
    const before = state().pages;
    const oldP1 = before[pid("p1")];
    state().rotatePages([pid("p1"), pid("p2"), pid("p1"), pid("missing")], 90);
    expect(history().pastStates).toHaveLength(1);
    expect(oldP1.rotation).toBe(0);
    expect(state().pages[pid("p1")].rotation).toBe(90); // duplicate id rotated once
    expect(state().pages[pid("p3")]).toBe(before[pid("p3")]); // untouched pages keep identity
    undo();
    expect(state().pages).toBe(before);
  });

  it("unknown pages only: no change", () => {
    const before = state().pages;
    state().rotatePages([pid("missing")], 90);
    expect(state().pages).toBe(before);
    expect(history().pastStates).toHaveLength(0);
  });
});

describe("deletePages", () => {
  it("removes the page and its annotations in one undo step", () => {
    state().deletePages([pid("p2")]);
    expect(order()).toEqual(["p1", "p3", "p4"]);
    expect(pid("p2") in state().pages).toBe(false);
    expect(Object.keys(state().annotations)).toEqual(["a3"]);
    expect(history().pastStates).toHaveLength(1);

    undo();
    expect(order()).toEqual(["p1", "p2", "p3", "p4"]);
    expect(Object.keys(state().annotations).sort()).toEqual(["a1", "a2", "a3"]);
  });

  it("moves the current page to the next survivor and drops deleted selections", () => {
    state().setView({ currentPageId: pid("p2"), selectedIds: [aid("a1"), aid("a3")] });
    state().deletePages([pid("p2"), pid("p3")]);
    expect(state().view.currentPageId).toBe("p4");
    expect(state().view.selectedIds).toEqual(["a3"]);
  });

  it("falls back to the previous page, then to null", () => {
    state().setView({ currentPageId: pid("p4") });
    state().deletePages([pid("p4")]);
    expect(state().view.currentPageId).toBe("p3");
    state().deletePages([pid("p1"), pid("p2"), pid("p3")]);
    expect(state().view.currentPageId).toBeNull();
    expect(state().pageOrder).toEqual([]);
  });

  it("keeps the annotations object when the deleted page had none", () => {
    const before = state().annotations;
    state().deletePages([pid("p1")]);
    expect(state().annotations).toBe(before);
  });
});

describe("annotations", () => {
  it("adds an annotation to an existing page only, and never overwrites an id", () => {
    state().addAnnotation(textAnnotation("a9", "p1"));
    expect(state().annotations[aid("a9")]).toBeDefined();
    state().addAnnotation(textAnnotation("a10", "no-such-page"));
    expect(aid("a10") in state().annotations).toBe(false);
    const existing = state().annotations[aid("a1")];
    state().addAnnotation({ ...textAnnotation("a1", "p1") });
    expect(state().annotations[aid("a1")]).toBe(existing);
  });

  it("updates fields but never id, type, pageId, or createdAt", () => {
    state().updateAnnotation(aid("a1"), {
      text: "Edited",
      x: 10,
      id: aid("zzz"),
      pageId: pid("p4"),
      createdAt: 99,
    });
    const typeChange: Partial<AnnotationItem> = { type: "highlight" };
    state().updateAnnotation(aid("a1"), typeChange);
    const a1 = state().annotations[aid("a1")];
    expect(a1.type).toBe("text");
    expect(a1.id).toBe("a1");
    expect(a1.pageId).toBe("p2");
    expect(a1.type === "text" && a1.text).toBe("Edited");
    expect(a1.type === "text" && a1.x).toBe(10);
  });

  it("an update that changes nothing adds no history", () => {
    state().updateAnnotation(aid("a1"), { text: "Hello" });
    state().updateAnnotation(aid("missing"), { text: "x" });
    expect(history().pastStates).toHaveLength(0);
  });

  it("removes annotations and their selection, as one undo step", () => {
    state().setView({ selectedIds: [aid("a1"), aid("a2")] });
    state().removeAnnotations([aid("a1"), aid("a3"), aid("missing")]);
    expect(Object.keys(state().annotations)).toEqual(["a2"]);
    expect(state().view.selectedIds).toEqual(["a2"]);
    undo();
    expect(Object.keys(state().annotations).sort()).toEqual(["a1", "a2", "a3"]);
  });
});

describe("revision", () => {
  it("increments on edits and on undo/redo, not on view or status changes", () => {
    expect(state().revision).toBe(7);
    state().movePages([pid("p3")], 0);
    expect(state().revision).toBe(8);
    state().setView({ zoom: 2, tool: "text" });
    state().setPersistence({ error: "x" });
    expect(state().revision).toBe(8);
    undo();
    expect(state().revision).toBe(9);
    redo();
    expect(state().revision).toBe(10);
    expect(history().pastStates).toHaveLength(1); // revision bumps created no entries
  });
});

describe("history", () => {
  it(`keeps at most ${HISTORY_LIMIT} steps`, () => {
    for (let i = 0; i < HISTORY_LIMIT + 20; i++) state().rotatePages([pid("p1")], 90);
    expect(history().pastStates).toHaveLength(HISTORY_LIMIT);
  });

  it("clearHistory empties undo and redo", () => {
    state().movePages([pid("p3")], 0);
    undo();
    clearHistory();
    expect(history().pastStates).toHaveLength(0);
    expect(history().futureStates).toHaveLength(0);
  });

  it("exit check: no ArrayBuffer in any snapshot after page and annotation edits", () => {
    bufferRegistry.put(S1, new ArrayBuffer(1024));
    state().movePages([pid("p4")], 0);
    state().rotatePages([pid("p1")], 90);
    state().deletePages([pid("p2")]);
    undo();
    state().addAnnotation(textAnnotation("a9", "p1"));
    state().updateAnnotation(aid("a9"), { text: "x" });
    state().removeAnnotations([aid("a9")]);
    undo();
    expect(history().pastStates.length).toBeGreaterThan(0);
    expect(history().futureStates.length).toBeGreaterThan(0);
    expect(containsArrayBuffer(history().pastStates)).toBe(false);
    expect(containsArrayBuffer(history().futureStates)).toBe(false);
    expect(containsArrayBuffer(workspaceSnapshot(state()))).toBe(false);
  });
});

describe("jobLock", () => {
  it("blocks every edit and undo/redo", () => {
    state().movePages([pid("p3")], 0); // one history entry before the lock
    const before = workspaceSnapshot(state());
    useEditorStore.setState({ jobLock: true });

    state().movePages([pid("p1")], 3);
    state().rotatePages([pid("p1")], 90);
    state().deletePages([pid("p1")]);
    state().addAnnotation(textAnnotation("a9", "p1"));
    state().updateAnnotation(aid("a1"), { text: "x" });
    state().removeAnnotations([aid("a1")]);
    undo();
    redo();

    expect(workspaceSnapshot(state())).toEqual(before);
    expect(history().pastStates).toHaveLength(1);
  });
});
