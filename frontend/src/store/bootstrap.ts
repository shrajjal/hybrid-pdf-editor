import { useEditorStore } from "./editorStore";
import { restoreLastWorkspace } from "./loadWorkspace";
import { startAutosave, type AutosaveHandle } from "./persistence";

export const RESTORE_FAILED_MESSAGE = "The last workspace could not be restored from browser storage.";

/**
 * Restore the last workspace, then start autosave (in that order, so the restore itself is not
 * saved again). A failed restore starts an empty workspace and records a message for the M7 banner.
 */
export async function bootstrapWorkspace(): Promise<AutosaveHandle> {
  try {
    const restored = await restoreLastWorkspace();
    useEditorStore.getState().setMissingSourceIds(restored.missingBufferIds);
  } catch {
    useEditorStore.getState().setPersistence({ error: RESTORE_FAILED_MESSAGE });
  }
  const autosave = startAutosave();
  globalThis.addEventListener?.("pagehide", () => void autosave.flush());
  return autosave;
}
