/** Test-only builders. Imported by *.test.ts files, never by app code. */
import type { AnnotationItem } from "../types/annotations";
import type { AnnotationId, PageId, SourceId } from "../types/ids";
import type { DocumentWorkspace, PageNode, SourceMeta } from "../types/workspace";
import type { Rotation } from "../utils/coordinates";

export const pid = (id: string): PageId => id as PageId;
export const aid = (id: string): AnnotationId => id as AnnotationId;
export const sid = (id: string): SourceId => id as SourceId;

export const S1 = sid("source-1");

export function sourceMeta(sourceId: SourceId, pageCount = 4): SourceMeta {
  return {
    sourceId,
    name: `${sourceId}.pdf`,
    byteLength: 1000,
    pageCount,
    sha256: "0".repeat(64),
    origin: "upload",
    createdAt: 1,
  };
}

export function pageNode(
  id: string,
  sourceIndex: number,
  sourceId: SourceId = S1,
  rotation: Rotation = 0,
): PageNode {
  return {
    pageId: pid(id),
    sourceId,
    sourceIndex,
    width: 612,
    height: 792,
    cropBox: { x: 0, y: 0, width: 612, height: 792 },
    rotation,
  };
}

export function textAnnotation(id: string, pageId: string): AnnotationItem {
  return {
    id: aid(id),
    pageId: pid(pageId),
    z: 1,
    createdAt: 1,
    type: "text",
    x: 72,
    y: 100,
    w: 200,
    h: 14,
    text: "Hello",
    fontFamily: "helvetica",
    fontSize: 12,
    color: "#000000",
    align: "left",
  };
}

export function redactionBox(id: string, pageId: string): AnnotationItem {
  return {
    id: aid(id),
    pageId: pid(pageId),
    z: 2,
    createdAt: 1,
    type: "redaction_box",
    x: 10,
    y: 10,
    w: 50,
    h: 20,
  };
}

/** One source, pages p1..p4 in order, annotations a1 + a2 on p2 and a3 on p4. */
export function workspace(overrides: Partial<DocumentWorkspace> = {}): DocumentWorkspace {
  const pages = [pageNode("p1", 0), pageNode("p2", 1), pageNode("p3", 2), pageNode("p4", 3)];
  const annotations = [textAnnotation("a1", "p2"), redactionBox("a2", "p2"), textAnnotation("a3", "p4")];
  return {
    id: "workspace-1",
    schemaVersion: 1,
    name: "Fixture",
    revision: 7,
    sources: { [S1]: sourceMeta(S1) },
    pages: Object.fromEntries(pages.map((p) => [p.pageId, p])) as Record<PageId, PageNode>,
    pageOrder: pages.map((p) => p.pageId),
    annotations: Object.fromEntries(annotations.map((a) => [a.id, a])) as Record<
      AnnotationId,
      AnnotationItem
    >,
    pendingJob: null,
    preJobSnapshot: null,
    ...overrides,
  };
}

/** A Map-backed Storage, for `vi.stubGlobal("localStorage", memoryStorage())` under Node. */
export function memoryStorage(): Storage {
  const data = new Map<string, string>();
  return {
    get length() {
      return data.size;
    },
    clear: () => data.clear(),
    getItem: (key) => data.get(key) ?? null,
    key: (index) => [...data.keys()][index] ?? null,
    removeItem: (key) => {
      data.delete(key);
    },
    setItem: (key, value) => {
      data.set(key, String(value));
    },
  };
}

/** True if any ArrayBuffer or typed array is reachable from `value`. */
export function containsArrayBuffer(value: unknown, seen: Set<unknown> = new Set()): boolean {
  if (value instanceof ArrayBuffer || ArrayBuffer.isView(value)) return true;
  if (value === null || typeof value !== "object" || seen.has(value)) return false;
  seen.add(value);
  return Object.values(value).some((v) => containsArrayBuffer(v, seen));
}
