/** Soft warning above this many pages (design Section 12, decision 4). Never blocks an action. */
export const PAGE_COUNT_WARNING_THRESHOLD = 250;

export const ZOOM_MIN = 0.25;
export const ZOOM_MAX = 4;
export const ZOOM_DEFAULT = 1;
export const ZOOM_STEPS: readonly number[] = [0.25, 0.33, 0.5, 0.67, 0.75, 1, 1.25, 1.5, 2, 3, 4];

/** Pages rendered above and below the visible ones (design Section 4.1). */
export const RENDER_BUFFER_PAGES = 2;
export const THUMB_BUFFER_PAGES = 4;
export const THUMB_WIDTH_PX = 120;

/** Upper bound for one canvas backing store. Larger requests are scaled down. */
export const MAX_CANVAS_PIXELS = 16_777_216;

export function clampZoom(zoom: number): number {
  return Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, zoom));
}

/** The next preset above (direction 1) or below (direction -1) `current`. */
export function nextZoom(current: number, direction: 1 | -1): number {
  const eps = 1e-6;
  if (direction === 1) return ZOOM_STEPS.find((step) => step > current + eps) ?? ZOOM_MAX;
  return ZOOM_STEPS.findLast((step) => step < current - eps) ?? ZOOM_MIN;
}
