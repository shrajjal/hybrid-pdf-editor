/**
 * IndexedDB persistence (design Sections 4.5 and 14.2).
 *
 * Database `pdf-editor`, version 1:
 *   workspaces  key: id (in-line)               value: DocumentWorkspace
 *   buffers     key: [workspaceId, sourceId]    value: ArrayBuffer (one source PDF)
 *   assets      key: assetId                    value: Blob (signature images, used from M9)
 *
 * Workspace saves are debounced (500 ms). Buffer writes are immediate. A QuotaExceededError turns
 * autosave off and records a message in the store; nothing is dropped silently.
 * The last open workspace id lives in localStorage (`pdf-editor:lastWorkspaceId`).
 */
import { openDB, type DBSchema, type IDBPDatabase } from "idb";
import type { SourceId } from "../types/ids";
import type { DocumentWorkspace } from "../types/workspace";
import { useEditorStore, workspaceSnapshot } from "./editorStore";

export const DB_NAME = "pdf-editor";
export const DB_VERSION = 1;
export const AUTOSAVE_DELAY_MS = 500;
export const LAST_WORKSPACE_KEY = "pdf-editor:lastWorkspaceId";

export const QUOTA_MESSAGE =
  "Browser storage is full, so autosave is off. Your open document is still here; free up space or export it.";
export const SAVE_FAILED_MESSAGE = "The workspace could not be saved to browser storage.";

interface PdfEditorDb extends DBSchema {
  workspaces: { key: string; value: DocumentWorkspace };
  buffers: { key: [string, string]; value: ArrayBuffer };
  assets: { key: string; value: Blob };
}

// ---------------------------------------------------------------- database

let dbPromise: Promise<IDBPDatabase<PdfEditorDb>> | null = null;

export function openEditorDb(): Promise<IDBPDatabase<PdfEditorDb>> {
  dbPromise ??= openDB<PdfEditorDb>(DB_NAME, DB_VERSION, {
    upgrade(db) {
      db.createObjectStore("workspaces", { keyPath: "id" });
      db.createObjectStore("buffers");
      db.createObjectStore("assets");
    },
  }).catch((err: unknown) => {
    dbPromise = null; // let the next call retry
    throw err;
  });
  return dbPromise;
}

/** Closes the connection and forgets it (tests, or before deleting the database). */
export async function closeEditorDb(): Promise<void> {
  const pending = dbPromise;
  dbPromise = null;
  if (pending) (await pending).close();
}

export function isQuotaExceeded(err: unknown): boolean {
  return (
    typeof err === "object" &&
    err !== null &&
    "name" in err &&
    (err as { name: unknown }).name === "QuotaExceededError"
  );
}

// ---------------------------------------------------------------- workspaces

export async function saveWorkspace(workspace: DocumentWorkspace): Promise<void> {
  const db = await openEditorDb();
  await db.put("workspaces", workspaceSnapshot(workspace));
}

export async function loadWorkspaceRecord(id: string): Promise<DocumentWorkspace | undefined> {
  const db = await openEditorDb();
  return db.get("workspaces", id);
}

// ---------------------------------------------------------------- buffers

/** All buffer keys of one workspace: [workspaceId, ""] .. [workspaceId, []] (arrays sort after strings). */
const workspaceBufferRange = (workspaceId: string): IDBKeyRange =>
  IDBKeyRange.bound([workspaceId], [workspaceId, []]);

export async function putBuffer(workspaceId: string, sourceId: SourceId, bytes: ArrayBuffer): Promise<void> {
  const db = await openEditorDb();
  await db.put("buffers", bytes, [workspaceId, sourceId]);
}

export async function getBuffer(workspaceId: string, sourceId: SourceId): Promise<ArrayBuffer | undefined> {
  const db = await openEditorDb();
  return db.get("buffers", [workspaceId, sourceId]);
}

export async function listBufferSourceIds(workspaceId: string): Promise<SourceId[]> {
  const db = await openEditorDb();
  const keys = await db.getAllKeys("buffers", workspaceBufferRange(workspaceId));
  return keys.map(([, sourceId]) => sourceId as SourceId);
}

export async function deleteBuffers(workspaceId: string, sourceIds: readonly SourceId[]): Promise<void> {
  if (sourceIds.length === 0) return;
  const db = await openEditorDb();
  const tx = db.transaction("buffers", "readwrite");
  await Promise.all([...sourceIds.map((id) => tx.store.delete([workspaceId, id])), tx.done]);
}

/** Removes a workspace record and all of its buffers (used when a new document replaces it). */
export async function deleteWorkspaceData(workspaceId: string): Promise<void> {
  const db = await openEditorDb();
  const tx = db.transaction(["workspaces", "buffers"], "readwrite");
  await Promise.all([
    tx.objectStore("workspaces").delete(workspaceId),
    tx.objectStore("buffers").delete(workspaceBufferRange(workspaceId)),
    tx.done,
  ]);
}

/**
 * Immediate buffer write for a newly registered source (used by openFile/mergeFile from M7).
 * On a quota error, autosave is turned off and the error is rethrown so the caller can stop.
 */
export async function persistBuffer(
  workspaceId: string,
  sourceId: SourceId,
  bytes: ArrayBuffer,
): Promise<void> {
  try {
    await putBuffer(workspaceId, sourceId, bytes);
  } catch (err) {
    recordSaveError(err);
    throw err;
  }
}

// ---------------------------------------------------------------- last workspace (localStorage)

function localStore(): Storage | null {
  try {
    return globalThis.localStorage ?? null;
  } catch {
    return null; // e.g. storage disabled by browser settings
  }
}

export function getLastWorkspaceId(): string | null {
  try {
    return localStore()?.getItem(LAST_WORKSPACE_KEY) ?? null;
  } catch {
    return null;
  }
}

export function rememberLastWorkspace(id: string): void {
  try {
    localStore()?.setItem(LAST_WORKSPACE_KEY, id);
  } catch {
    // Not fatal: the workspace is saved, it just won't reopen automatically.
  }
}

export function forgetLastWorkspace(): void {
  try {
    localStore()?.removeItem(LAST_WORKSPACE_KEY);
  } catch {
    // ignore
  }
}

// ---------------------------------------------------------------- persistent storage

let persistRequested = false;

/** Asks the browser not to evict our data (`navigator.storage.persist()`), once per session. */
export async function requestPersistentStorage(): Promise<boolean> {
  if (persistRequested) return false;
  persistRequested = true;
  const storage = globalThis.navigator?.storage;
  if (!storage || typeof storage.persist !== "function") return false;
  try {
    return await storage.persist();
  } catch {
    return false;
  }
}

// ---------------------------------------------------------------- autosave

function recordSaveError(err: unknown): void {
  const { setPersistence } = useEditorStore.getState();
  if (isQuotaExceeded(err)) setPersistence({ autosave: false, error: QUOTA_MESSAGE });
  else setPersistence({ error: SAVE_FAILED_MESSAGE });
}

function workspaceChanged(a: DocumentWorkspace, b: DocumentWorkspace): boolean {
  return (
    a.id !== b.id ||
    a.name !== b.name ||
    a.revision !== b.revision ||
    a.sources !== b.sources ||
    a.pages !== b.pages ||
    a.pageOrder !== b.pageOrder ||
    a.annotations !== b.annotations ||
    a.pendingJob !== b.pendingJob ||
    a.preJobSnapshot !== b.preJobSnapshot
  );
}

export interface AutosaveHandle {
  /** Stops listening and cancels a scheduled save. */
  stop(): void;
  /** Runs a scheduled save now (e.g. on `pagehide`) and resolves when the latest save settles. */
  flush(): Promise<void>;
}

export interface AutosaveOptions {
  delayMs?: number;
  /** Injected in tests; defaults to saveWorkspace. */
  save?: (workspace: DocumentWorkspace) => Promise<void>;
}

export function startAutosave(options: AutosaveOptions = {}): AutosaveHandle {
  const delayMs = options.delayMs ?? AUTOSAVE_DELAY_MS;
  const save = options.save ?? saveWorkspace;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let stopped = false;
  let last: Promise<void> = Promise.resolve();

  const run = (): Promise<void> => {
    timer = null;
    const state = useEditorStore.getState();
    if (stopped || !state.persistence.autosave) return last;
    const snapshot = workspaceSnapshot(state);
    last = last
      .then(() => save(snapshot))
      .then(
        () => {
          rememberLastWorkspace(snapshot.id);
          void requestPersistentStorage();
          if (useEditorStore.getState().persistence.error === SAVE_FAILED_MESSAGE) {
            useEditorStore.getState().setPersistence({ error: null });
          }
        },
        (err: unknown) => recordSaveError(err),
      );
    return last;
  };

  const unsubscribe = useEditorStore.subscribe((s, prev) => {
    if (stopped || !s.persistence.autosave || !workspaceChanged(s, prev)) return;
    if (timer !== null) clearTimeout(timer);
    timer = setTimeout(() => void run(), delayMs);
  });

  return {
    stop() {
      stopped = true;
      unsubscribe();
      if (timer !== null) clearTimeout(timer);
      timer = null;
    },
    flush() {
      if (timer === null) return last;
      clearTimeout(timer);
      return run();
    },
  };
}
