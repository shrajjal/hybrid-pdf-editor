/**
 * PDF bytes for each source (design Section 14.2, rule 2). Module-level and outside the Zustand
 * store, so no ArrayBuffer ever appears in state or in an undo snapshot. Mirrored to IndexedDB
 * `buffers` by store/persistence.ts.
 */
import type { SourceId } from "../types/ids";

const buffers = new Map<SourceId, ArrayBuffer>();

export const bufferRegistry = {
  put(sourceId: SourceId, bytes: ArrayBuffer): void {
    buffers.set(sourceId, bytes);
  },

  get(sourceId: SourceId): ArrayBuffer | undefined {
    return buffers.get(sourceId);
  },

  has(sourceId: SourceId): boolean {
    return buffers.has(sourceId);
  },

  /** Returns true if a buffer was removed. */
  drop(sourceId: SourceId): boolean {
    return buffers.delete(sourceId);
  },

  /** Removes every buffer whose id is not in `keep`. Returns the removed ids. */
  dropAllExcept(keep: Iterable<SourceId>): SourceId[] {
    const keepSet = new Set(keep);
    const dropped: SourceId[] = [];
    for (const id of buffers.keys()) {
      if (!keepSet.has(id)) dropped.push(id);
    }
    for (const id of dropped) buffers.delete(id);
    return dropped;
  },

  ids(): SourceId[] {
    return [...buffers.keys()];
  },

  /** Test helper: empties the registry. */
  clear(): void {
    buffers.clear();
  },
};
