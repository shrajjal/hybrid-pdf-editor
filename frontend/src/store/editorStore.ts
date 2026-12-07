/**
 * Editor state (design Section 14.2): Zustand + Zundo.
 *
 * - Undo history tracks exactly `pages`, `pageOrder`, and `annotations`, compared by reference,
 *   so view, selection, jobLock, persistence status, and revision changes never create entries.
 * - Every action returns new objects (never mutates), so a snapshot is three references.
 * - Edits are no-ops while `jobLock` is true (a server job is in flight).
 * - `revision` increments on every change to the tracked fields, undo and redo included, but not
 *   when a stored workspace is loaded with `replaceWorkspace`.
 *
 * M6 scope: page and annotation actions only. openFile/mergeFile arrive in M7/M8, job actions in M10.
 */
import { create } from "zustand";
import { temporal } from "zundo";
import type { AnnotationItem } from "../types/annotations";
import type { AnnotationId, PageId, SourceId } from "../types/ids";
import type { DocumentWorkspace, PageNode } from "../types/workspace";
import { normalizeRotation } from "../utils/coordinates";
import { newWorkspaceId } from "./ids";

export type Tool = "select" | "text" | "highlight" | "freehand" | "image_signature" | "redaction_box";

export interface ViewState {
  zoom: number;
  currentPageId: PageId | null;
  tool: Tool;
  selectedIds: AnnotationId[];
}

/** Autosave status. The banner that shows `error` is rendered in M7. */
export interface PersistenceStatus {
  autosave: boolean;
  error: string | null;
}

type Tracked = Pick<DocumentWorkspace, "pages" | "pageOrder" | "annotations">;

export const HISTORY_LIMIT = 100;

/** Fields an annotation update may never change. */
const IMMUTABLE_ANNOTATION_KEYS: ReadonlySet<string> = new Set(["id", "type", "pageId", "createdAt"]);

export interface EditorState extends DocumentWorkspace {
  view: ViewState;
  jobLock: boolean;
  persistence: PersistenceStatus;
  /** Sources whose bytes were not found in IndexedDB. Pages of these sources show a placeholder. */
  missingSourceIds: SourceId[];

  /**
   * Opens a PDF as a new workspace (design 14.5). Resolves false if the user declined to replace
   * the open document. Rejects with a ClientError for encrypted or unreadable files.
   */
  openFile(file: File): Promise<boolean>;

  /** Moves the pages to `toIndex`, counted after they are removed. They keep their document order. */
  movePages(pageIds: readonly PageId[], toIndex: number): void;
  rotatePages(pageIds: readonly PageId[], delta: 90 | -90 | 180): void;
  /** Also removes the pages' annotations, in the same undo step. */
  deletePages(pageIds: readonly PageId[]): void;

  addAnnotation(annotation: AnnotationItem): void;
  updateAnnotation(id: AnnotationId, patch: Partial<AnnotationItem>): void;
  removeAnnotations(ids: readonly AnnotationId[]): void;

  setView(patch: Partial<ViewState>): void;
  setPersistence(patch: Partial<PersistenceStatus>): void;
  setMissingSourceIds(ids: SourceId[]): void;
  /** Loads a stored workspace: no revision bump, jobLock follows pendingJob, history cleared. */
  replaceWorkspace(workspace: DocumentWorkspace): void;
}

export function emptyWorkspace(): DocumentWorkspace {
  return {
    id: newWorkspaceId(),
    schemaVersion: 1,
    name: "Untitled",
    revision: 0,
    sources: {},
    pages: {},
    pageOrder: [],
    annotations: {},
    pendingJob: null,
    preJobSnapshot: null,
  };
}

/** The serializable workspace fields only: no actions, view, or status (safe for IndexedDB). */
export function workspaceSnapshot(s: DocumentWorkspace): DocumentWorkspace {
  const {
    id,
    schemaVersion,
    name,
    revision,
    sources,
    pages,
    pageOrder,
    annotations,
    pendingJob,
    preJobSnapshot,
  } = s;
  return {
    id,
    schemaVersion,
    name,
    revision,
    sources,
    pages,
    pageOrder,
    annotations,
    pendingJob,
    preJobSnapshot,
  };
}

const initialView = (pageOrder: readonly PageId[]): ViewState => ({
  zoom: 1,
  currentPageId: pageOrder[0] ?? null,
  tool: "select",
  selectedIds: [],
});

function clampIndex(index: number, length: number): number {
  const i = Math.trunc(index) || 0; // NaN -> 0
  return Math.min(Math.max(i, 0), length);
}

function sameList<T>(a: readonly T[], b: readonly T[]): boolean {
  return a.length === b.length && a.every((v, i) => v === b[i]);
}

/** Returns `all` unchanged (same reference) when nothing matches, so no history entry is made. */
function omitAnnotations(
  all: Record<AnnotationId, AnnotationItem>,
  drop: (a: AnnotationItem) => boolean,
): Record<AnnotationId, AnnotationItem> {
  let out: Record<AnnotationId, AnnotationItem> | null = null;
  for (const a of Object.values(all)) {
    if (drop(a)) {
      out ??= { ...all };
      delete out[a.id];
    }
  }
  return out ?? all;
}

/** The page to show after `current` is deleted: the next survivor, else the previous, else null. */
function nextSurvivor(order: readonly PageId[], current: PageId, doomed: ReadonlySet<PageId>): PageId | null {
  const at = order.indexOf(current);
  for (let i = at + 1; i < order.length; i++) if (!doomed.has(order[i])) return order[i];
  for (let i = at - 1; i >= 0; i--) if (!doomed.has(order[i])) return order[i];
  return null;
}

// Set while replaceWorkspace runs, so loading a workspace does not bump its revision.
let loadingWorkspace = false;

export const useEditorStore = create<EditorState>()(
  temporal(
    (set, get) => ({
      ...emptyWorkspace(),
      view: initialView([]),
      jobLock: false,
      persistence: { autosave: true, error: null },
      missingSourceIds: [],

      // Loaded on demand: pdf/openFile imports this store, so a static import would be circular.
      async openFile(file) {
        const { openFile } = await import("../pdf/openFile");
        return openFile(file);
      },

      movePages(pageIds, toIndex) {
        const s = get();
        if (s.jobLock) return;
        const moving = new Set(pageIds);
        const moved = s.pageOrder.filter((id) => moving.has(id));
        if (moved.length === 0) return;
        const rest = s.pageOrder.filter((id) => !moving.has(id));
        const at = clampIndex(toIndex, rest.length);
        const pageOrder = [...rest.slice(0, at), ...moved, ...rest.slice(at)];
        if (sameList(pageOrder, s.pageOrder)) return;
        set({ pageOrder });
      },

      rotatePages(pageIds, delta) {
        const s = get();
        if (s.jobLock) return;
        let pages: Record<PageId, PageNode> | null = null;
        for (const id of new Set(pageIds)) {
          const page = s.pages[id];
          if (!page) continue;
          pages ??= { ...s.pages };
          pages[id] = { ...page, rotation: normalizeRotation(page.rotation + delta) };
        }
        if (pages) set({ pages });
      },

      deletePages(pageIds) {
        const s = get();
        if (s.jobLock) return;
        const doomed = new Set(pageIds.filter((id) => id in s.pages));
        if (doomed.size === 0) return;
        const pages = { ...s.pages };
        for (const id of doomed) delete pages[id];
        const pageOrder = s.pageOrder.filter((id) => !doomed.has(id));
        const annotations = omitAnnotations(s.annotations, (a) => doomed.has(a.pageId));
        const current = s.view.currentPageId;
        const currentPageId =
          current && doomed.has(current) ? nextSurvivor(s.pageOrder, current, doomed) : current;
        const selectedIds = s.view.selectedIds.filter((id) => id in annotations);
        set({ pages, pageOrder, annotations, view: { ...s.view, currentPageId, selectedIds } });
      },

      addAnnotation(annotation) {
        const s = get();
        if (s.jobLock || !(annotation.pageId in s.pages) || annotation.id in s.annotations) return;
        set({ annotations: { ...s.annotations, [annotation.id]: annotation } });
      },

      updateAnnotation(id, patch) {
        const s = get();
        if (s.jobLock) return;
        const current = s.annotations[id];
        if (!current) return;
        const before = current as unknown as Record<string, unknown>;
        const changes: Record<string, unknown> = {};
        for (const [key, value] of Object.entries(patch)) {
          if (IMMUTABLE_ANNOTATION_KEYS.has(key) || value === undefined || before[key] === value) continue;
          changes[key] = value;
        }
        if (Object.keys(changes).length === 0) return; // nothing changed: no history entry
        const updated = { ...current, ...changes } as AnnotationItem;
        set({ annotations: { ...s.annotations, [id]: updated } });
      },

      removeAnnotations(ids) {
        const s = get();
        if (s.jobLock) return;
        const remove = new Set(ids);
        const annotations = omitAnnotations(s.annotations, (a) => remove.has(a.id));
        if (annotations === s.annotations) return;
        const selectedIds = s.view.selectedIds.filter((id) => !remove.has(id));
        set({ annotations, view: { ...s.view, selectedIds } });
      },

      setView(patch) {
        set((s) => ({ view: { ...s.view, ...patch } }));
      },

      setPersistence(patch) {
        set((s) => ({ persistence: { ...s.persistence, ...patch } }));
      },

      setMissingSourceIds(ids) {
        set({ missingSourceIds: ids });
      },

      replaceWorkspace(workspace) {
        loadingWorkspace = true;
        try {
          set({
            ...workspaceSnapshot(workspace),
            view: initialView(workspace.pageOrder),
            jobLock: workspace.pendingJob !== null,
          });
        } finally {
          loadingWorkspace = false;
        }
        clearHistory();
      },
    }),
    {
      limit: HISTORY_LIMIT,
      partialize: (s): Tracked => ({ pages: s.pages, pageOrder: s.pageOrder, annotations: s.annotations }),
      // Reference equality: a change that touches none of the three tracked fields does not
      // create a history entry.
      equality: (past, current) =>
        past.pages === current.pages &&
        past.pageOrder === current.pageOrder &&
        past.annotations === current.annotations,
    },
  ),
);

/** Wipes the undo and redo stacks. */
export function clearHistory(): void {
  useEditorStore.temporal.getState().clear();
}

/** Undo one step. Does nothing while a job is in flight. */
export function undo(): void {
  if (!useEditorStore.getState().jobLock) useEditorStore.temporal.getState().undo();
}

/** Redo one step. Does nothing while a job is in flight. */
export function redo(): void {
  if (!useEditorStore.getState().jobLock) useEditorStore.temporal.getState().redo();
}

// revision is untracked, so bumping it creates no history entry (the equality check stays true).
useEditorStore.subscribe((s, prev) => {
  if (loadingWorkspace) return;
  if (s.pages !== prev.pages || s.pageOrder !== prev.pageOrder || s.annotations !== prev.annotations) {
    useEditorStore.setState({ revision: s.revision + 1 });
  }
});
