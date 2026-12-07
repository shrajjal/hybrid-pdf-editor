/**
 * Startup load flow (tasks 6.8, design Sections 4.5 and 7.4).
 *
 * 1. Read the last workspace id from localStorage and load the workspace from IndexedDB.
 * 2. Garbage-collect sources that no page and no preJobSnapshot references: from `sources`, from
 *    IndexedDB `buffers` (including stray buffers with no SourceMeta), and from the registry.
 * 3. Load the remaining buffers into the registry.
 * 4. Put the workspace in the store (no revision bump, empty history). A `pendingJob` restores
 *    `jobLock = true`; polling it is wired in M10.
 */
import type { SourceId } from "../types/ids";
import type { DocumentWorkspace, SourceMeta } from "../types/workspace";
import { bufferRegistry } from "./bufferRegistry";
import { useEditorStore } from "./editorStore";
import {
  deleteBuffers,
  forgetLastWorkspace,
  getBuffer,
  getLastWorkspaceId,
  listBufferSourceIds,
  loadWorkspaceRecord,
  saveWorkspace,
} from "./persistence";

export interface RestoreResult {
  status: "restored" | "empty";
  /** SourceMeta entries removed because nothing referenced them. */
  droppedSourceIds: SourceId[];
  /** Referenced sources whose bytes were not in IndexedDB. M7 tells the user. */
  missingBufferIds: SourceId[];
}

const emptyResult = (): RestoreResult => ({ status: "empty", droppedSourceIds: [], missingBufferIds: [] });

/** Sources that must be kept: used by a page, or by the retained pre-job snapshot (revertLastJob). */
export function referencedSourceIds(workspace: DocumentWorkspace): Set<SourceId> {
  const ids = new Set<SourceId>();
  for (const page of Object.values(workspace.pages)) ids.add(page.sourceId);
  if (workspace.preJobSnapshot) {
    for (const page of Object.values(workspace.preJobSnapshot.pages)) ids.add(page.sourceId);
  }
  return ids;
}

export async function restoreLastWorkspace(): Promise<RestoreResult> {
  const id = getLastWorkspaceId();
  if (!id) return emptyResult();

  const stored = await loadWorkspaceRecord(id);
  if (!stored || stored.schemaVersion !== 1) {
    forgetLastWorkspace();
    return emptyResult();
  }

  const keep = referencedSourceIds(stored);
  const sources: Record<SourceId, SourceMeta> = {};
  const droppedSourceIds: SourceId[] = [];
  for (const meta of Object.values(stored.sources)) {
    if (keep.has(meta.sourceId)) sources[meta.sourceId] = meta;
    else droppedSourceIds.push(meta.sourceId);
  }

  const strayBuffers = (await listBufferSourceIds(id)).filter((sourceId) => !keep.has(sourceId));
  await deleteBuffers(id, strayBuffers);

  const missingBufferIds: SourceId[] = [];
  for (const sourceId of keep) {
    const bytes = await getBuffer(id, sourceId);
    if (bytes) bufferRegistry.put(sourceId, bytes);
    else missingBufferIds.push(sourceId);
  }
  bufferRegistry.dropAllExcept(keep);

  const workspace: DocumentWorkspace = droppedSourceIds.length > 0 ? { ...stored, sources } : stored;
  useEditorStore.getState().replaceWorkspace(workspace);
  if (droppedSourceIds.length > 0) await saveWorkspace(workspace);

  return { status: "restored", droppedSourceIds, missingBufferIds };
}
