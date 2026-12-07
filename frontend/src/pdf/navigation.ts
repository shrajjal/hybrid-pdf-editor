/**
 * A small event channel from the toolbar and thumbnails to the viewer, which owns the scroll
 * container. Keeps scroll commands out of the undoable store.
 */
import type { PageId } from "../types/ids";

export type NavigationEvent = { type: "page"; pageId: PageId } | { type: "fit-width" };

type Listener = (event: NavigationEvent) => void;

const listeners = new Set<Listener>();

export function subscribeNavigation(listener: Listener): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

function emit(event: NavigationEvent): void {
  for (const listener of [...listeners]) listener(event);
}

export const requestScrollToPage = (pageId: PageId): void => emit({ type: "page", pageId });
export const requestFitWidth = (): void => emit({ type: "fit-width" });
