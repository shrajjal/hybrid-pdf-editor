import type { PDFDocumentProxy } from "pdfjs-dist";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { bufferRegistry } from "../store/bufferRegistry";
import { clearHistory, emptyWorkspace, useEditorStore } from "../store/editorStore";
import type { PageMeta, PageMetaResult } from "../types/pdfWorker";
import { ClientError } from "./errors";
import { hasPdfHeader, openFile, restoreMissingBuffer, sha256Hex, type OpenFileDeps } from "./openFile";

const pdfBytes = (label: string): File =>
  new File([`%PDF-1.7\n% ${label}\n%%EOF`], `${label}.pdf`, { type: "application/pdf" });

function meta(pageCount = 3): PageMetaResult {
  const pages = Array.from(
    { length: pageCount },
    (_, index): PageMeta => ({
      index,
      width: 612,
      height: 792,
      cropBox: { x: 0, y: 0, width: 612, height: 792 },
      intrinsicRotation: index === 0 ? 90 : 0,
    }),
  );
  return { pageCount, pages };
}

function fakeDoc(): PDFDocumentProxy {
  return { numPages: 3, destroy: vi.fn(async () => undefined) } as unknown as PDFDocumentProxy;
}

function makeDeps(overrides: Partial<OpenFileDeps> = {}) {
  const deps = {
    extractPageMeta: vi.fn(async () => meta()),
    loadPdfjs: vi.fn(async () => fakeDoc()),
    adoptDocument: vi.fn(),
    releaseSource: vi.fn(),
    confirmReplace: vi.fn(() => true),
    persistBuffer: vi.fn(async () => undefined),
    saveWorkspace: vi.fn(async () => undefined),
    rememberLastWorkspace: vi.fn(),
    deleteWorkspaceData: vi.fn(async () => undefined),
    ...overrides,
  };
  return deps satisfies OpenFileDeps;
}

beforeEach(() => {
  bufferRegistry.clear();
  useEditorStore.getState().replaceWorkspace(emptyWorkspace());
  useEditorStore.getState().setMissingSourceIds([]);
});

describe("hasPdfHeader", () => {
  it("accepts %PDF- near the start and rejects other data", () => {
    expect(hasPdfHeader(new TextEncoder().encode("%PDF-1.4").buffer as ArrayBuffer)).toBe(true);
    expect(hasPdfHeader(new TextEncoder().encode("hello world").buffer as ArrayBuffer)).toBe(false);
  });
});

describe("openFile", () => {
  it("creates a workspace with one source and a PageNode per page", async () => {
    const deps = makeDeps();
    const file = pdfBytes("first");
    const opened = await openFile(file, deps);

    const s = useEditorStore.getState();
    expect(opened).toBe(true);
    expect(s.pageOrder).toHaveLength(3);
    expect(new Set(s.pageOrder).size).toBe(3); // new, distinct pageIds
    const [sourceId] = Object.keys(s.sources);
    expect(s.sources[sourceId as keyof typeof s.sources]).toMatchObject({
      name: "first.pdf",
      pageCount: 3,
      origin: "upload",
      sha256: await sha256Hex(await file.arrayBuffer()),
    });
    const first = s.pages[s.pageOrder[0]];
    expect(first).toMatchObject({ sourceIndex: 0, width: 612, height: 792, rotation: 90 });
    expect(s.pages[s.pageOrder[1]].rotation).toBe(0);
    expect(s.view.currentPageId).toBe(s.pageOrder[0]);
    expect(s.revision).toBe(0);
    expect(s.name).toBe("first.pdf");
  });

  it("registers the bytes in IndexedDB, the registry, and the pdf.js cache", async () => {
    const deps = makeDeps();
    await openFile(pdfBytes("first"), deps);
    const s = useEditorStore.getState();
    const [sourceId] = Object.keys(s.sources) as (keyof typeof s.sources)[];

    expect(bufferRegistry.has(sourceId)).toBe(true);
    expect(deps.persistBuffer).toHaveBeenCalledWith(s.id, sourceId, expect.any(ArrayBuffer));
    expect(deps.adoptDocument).toHaveBeenCalledWith(sourceId, expect.anything());
    expect(deps.saveWorkspace).toHaveBeenCalledTimes(1);
    expect(deps.rememberLastWorkspace).toHaveBeenCalledWith(s.id);
  });

  it("starts with an empty undo history", async () => {
    await openFile(pdfBytes("first"), makeDeps());
    expect(useEditorStore.temporal.getState().pastStates).toHaveLength(0);
    expect(useEditorStore.temporal.getState().futureStates).toHaveLength(0);
  });

  it("rejects an encrypted file before anything is stored", async () => {
    const doc = fakeDoc();
    const deps = makeDeps({
      extractPageMeta: vi.fn(async () => {
        throw new ClientError("PDF_ENCRYPTED_UNSUPPORTED");
      }),
      loadPdfjs: vi.fn(async () => doc),
    });
    await expect(openFile(pdfBytes("locked"), deps)).rejects.toMatchObject({
      code: "PDF_ENCRYPTED_UNSUPPORTED",
    });
    expect(deps.loadPdfjs).not.toHaveBeenCalled();
    expect(deps.persistBuffer).not.toHaveBeenCalled();
    expect(bufferRegistry.ids()).toHaveLength(0);
    expect(useEditorStore.getState().pageOrder).toHaveLength(0);
  });

  it("rejects a file that pdf.js reports as needing a password, before anything is stored", async () => {
    const deps = makeDeps({
      loadPdfjs: vi.fn(async () => {
        throw new ClientError("PDF_ENCRYPTED_UNSUPPORTED");
      }),
    });
    await expect(openFile(pdfBytes("locked"), deps)).rejects.toMatchObject({
      code: "PDF_ENCRYPTED_UNSUPPORTED",
    });
    expect(deps.persistBuffer).not.toHaveBeenCalled();
    expect(bufferRegistry.ids()).toHaveLength(0);
  });

  it("rejects a file that is not a PDF without calling the worker", async () => {
    const deps = makeDeps();
    const notPdf = new File(["just some text"], "notes.txt");
    await expect(openFile(notPdf, deps)).rejects.toMatchObject({ code: "PDF_PARSE_FAILED" });
    expect(deps.extractPageMeta).not.toHaveBeenCalled();
  });

  it("rejects a PDF with no pages", async () => {
    const deps = makeDeps({ extractPageMeta: vi.fn(async () => meta(0)) });
    await expect(openFile(pdfBytes("empty"), deps)).rejects.toMatchObject({ code: "PDF_PARSE_FAILED" });
    expect(deps.persistBuffer).not.toHaveBeenCalled();
  });

  it("does not ask for confirmation when nothing is open", async () => {
    const deps = makeDeps();
    await openFile(pdfBytes("first"), deps);
    expect(deps.confirmReplace).not.toHaveBeenCalled();
    expect(deps.deleteWorkspaceData).not.toHaveBeenCalled();
  });

  it("leaves the open document alone when the user declines to replace it", async () => {
    await openFile(pdfBytes("first"), makeDeps());
    const before = useEditorStore.getState();

    const doc = fakeDoc();
    const deps = makeDeps({ confirmReplace: vi.fn(() => false), loadPdfjs: vi.fn(async () => doc) });
    const opened = await openFile(pdfBytes("second"), deps);

    expect(opened).toBe(false);
    expect(deps.persistBuffer).not.toHaveBeenCalled();
    expect(useEditorStore.getState().id).toBe(before.id);
    expect(useEditorStore.getState().pageOrder).toBe(before.pageOrder);
    expect(doc.destroy).toHaveBeenCalled();
  });

  it("replaces the open document: new workspace id, old buffers and rows cleaned up", async () => {
    await openFile(pdfBytes("first"), makeDeps());
    const old = useEditorStore.getState();
    const oldSourceIds = Object.keys(old.sources);
    useEditorStore.getState().setView({ zoom: 1.5 });
    clearHistory();

    const deps = makeDeps();
    const opened = await openFile(pdfBytes("second"), deps);
    const next = useEditorStore.getState();

    expect(opened).toBe(true);
    expect(deps.confirmReplace).toHaveBeenCalledTimes(1);
    expect(next.id).not.toBe(old.id);
    expect(next.name).toBe("second.pdf");
    expect(Object.keys(next.sources)).not.toEqual(oldSourceIds);
    expect(bufferRegistry.ids()).toEqual(Object.keys(next.sources));
    expect(deps.releaseSource.mock.calls.map(([id]) => id)).toEqual(oldSourceIds);
    expect(deps.deleteWorkspaceData).toHaveBeenCalledWith(old.id);
    expect(next.view.zoom).toBe(1.5);
  });

  it("stops before changing any state when the browser storage is full", async () => {
    const doc = fakeDoc();
    const quota = Object.assign(new Error("full"), { name: "QuotaExceededError" });
    const deps = makeDeps({
      loadPdfjs: vi.fn(async () => doc),
      persistBuffer: vi.fn(async () => {
        throw quota;
      }),
    });
    await expect(openFile(pdfBytes("big"), deps)).rejects.toBe(quota);
    expect(bufferRegistry.ids()).toHaveLength(0);
    expect(useEditorStore.getState().pageOrder).toHaveLength(0);
    expect(doc.destroy).toHaveBeenCalled();
    expect(deps.adoptDocument).not.toHaveBeenCalled();
  });

  it("still opens the document if saving the workspace record fails (autosave retries)", async () => {
    const deps = makeDeps({
      saveWorkspace: vi.fn(async () => {
        throw new Error("write failed");
      }),
    });
    await expect(openFile(pdfBytes("first"), deps)).resolves.toBe(true);
    expect(useEditorStore.getState().pageOrder).toHaveLength(3);
  });
});

describe("restoreMissingBuffer", () => {
  it("restores a missing source when the file's SHA-256 matches", async () => {
    const file = pdfBytes("first");
    await openFile(file, makeDeps());
    const s = useEditorStore.getState();
    const [sourceId] = Object.keys(s.sources) as (keyof typeof s.sources)[];
    bufferRegistry.clear();
    useEditorStore.getState().setMissingSourceIds([sourceId]);

    const deps = { persistBuffer: vi.fn(async () => undefined) };
    await expect(restoreMissingBuffer(file, deps)).resolves.toBe(sourceId);

    expect(bufferRegistry.has(sourceId)).toBe(true);
    expect(deps.persistBuffer).toHaveBeenCalledWith(s.id, sourceId, expect.any(ArrayBuffer));
    expect(useEditorStore.getState().missingSourceIds).toEqual([]);
  });

  it("rejects a different file and changes nothing", async () => {
    await openFile(pdfBytes("first"), makeDeps());
    const s = useEditorStore.getState();
    const [sourceId] = Object.keys(s.sources) as (keyof typeof s.sources)[];
    bufferRegistry.clear();
    useEditorStore.getState().setMissingSourceIds([sourceId]);

    const deps = { persistBuffer: vi.fn(async () => undefined) };
    await expect(restoreMissingBuffer(pdfBytes("other"), deps)).rejects.toMatchObject({
      code: "SOURCE_MISMATCH",
    });
    expect(deps.persistBuffer).not.toHaveBeenCalled();
    expect(bufferRegistry.has(sourceId)).toBe(false);
    expect(useEditorStore.getState().missingSourceIds).toEqual([sourceId]);
  });

  it("rejects a file that is not a PDF", async () => {
    const deps = { persistBuffer: vi.fn(async () => undefined) };
    await expect(restoreMissingBuffer(new File(["nope"], "x.txt"), deps)).rejects.toMatchObject({
      code: "PDF_PARSE_FAILED",
    });
  });
});
