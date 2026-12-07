/**
 * Virtualized viewport math (design Section 4.1). The layout and range functions are pure so they
 * can be unit tested. `useViewport` reads scroll position and size from a scroll container.
 */
import { useEffect, useMemo, useState, type RefObject } from "react";

export interface Size {
  width: number;
  height: number;
}

export interface LayoutItem {
  top: number;
  width: number;
  height: number;
}

export interface Layout {
  items: LayoutItem[];
  totalHeight: number;
  maxWidth: number;
}

/** Stacks boxes vertically with `gap` between them and `padding` above the first and below the last. */
export function layoutRects(sizes: readonly Size[], gap: number, padding: number): Layout {
  const items: LayoutItem[] = [];
  let y = padding;
  let maxWidth = 0;
  for (const size of sizes) {
    items.push({ top: y, width: size.width, height: size.height });
    y += size.height + gap;
    maxWidth = Math.max(maxWidth, size.width);
  }
  return { items, totalHeight: sizes.length > 0 ? y - gap + padding : 0, maxWidth };
}

/** Smallest index in [0, n] for which `pred` is true. `pred` must be false then true (monotone). */
function lowerBound(n: number, pred: (index: number) => boolean): number {
  let lo = 0;
  let hi = n;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if (pred(mid)) hi = mid;
    else lo = mid + 1;
  }
  return lo;
}

export interface VisibleRange {
  firstVisible: number;
  lastVisible: number;
  /** First and last index that should hold a rendered canvas (visible pages plus the buffer). */
  renderFirst: number;
  renderLast: number;
}

export function visibleRange(
  items: readonly LayoutItem[],
  scrollTop: number,
  viewportHeight: number,
  buffer: number,
): VisibleRange {
  const n = items.length;
  if (n === 0) return { firstVisible: 0, lastVisible: -1, renderFirst: 0, renderLast: -1 };
  const bottomEdge = scrollTop + viewportHeight;
  const firstVisible = Math.min(
    n - 1,
    lowerBound(n, (i) => items[i].top + items[i].height > scrollTop),
  );
  const lastVisible = Math.max(
    firstVisible,
    lowerBound(n, (i) => items[i].top >= bottomEdge) - 1,
  );
  return {
    firstVisible,
    lastVisible,
    renderFirst: Math.max(0, firstVisible - buffer),
    renderLast: Math.min(n - 1, lastVisible + buffer),
  };
}

/** Index of the page at vertical position `y` (a gap resolves to the next page). -1 when empty. */
export function pageIndexAt(items: readonly LayoutItem[], y: number): number {
  const n = items.length;
  if (n === 0) return -1;
  return Math.min(
    n - 1,
    lowerBound(n, (i) => items[i].top + items[i].height > y),
  );
}

export interface ViewportState {
  scrollTop: number;
  height: number;
}

/** Tracks a scroll container's scrollTop and visible height (updates at most once per frame). */
export function useViewport(ref: RefObject<HTMLElement | null>): ViewportState {
  const [state, setState] = useState<ViewportState>({ scrollTop: 0, height: 0 });

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    let frame = 0;
    const read = (): void => {
      frame = 0;
      setState((prev) =>
        prev.scrollTop === el.scrollTop && prev.height === el.clientHeight
          ? prev
          : { scrollTop: el.scrollTop, height: el.clientHeight },
      );
    };
    const schedule = (): void => {
      if (frame === 0) frame = requestAnimationFrame(read);
    };
    read();
    el.addEventListener("scroll", schedule, { passive: true });
    const observer = new ResizeObserver(schedule);
    observer.observe(el);
    return () => {
      el.removeEventListener("scroll", schedule);
      observer.disconnect();
      if (frame !== 0) cancelAnimationFrame(frame);
    };
  }, [ref]);

  return state;
}

/** Viewport tracking plus the range of pages that should hold canvases. */
export function useVirtualPages(
  ref: RefObject<HTMLElement | null>,
  items: readonly LayoutItem[],
  buffer: number,
): ViewportState & { range: VisibleRange } {
  const viewport = useViewport(ref);
  const range = useMemo(
    () => visibleRange(items, viewport.scrollTop, viewport.height, buffer),
    [items, viewport.scrollTop, viewport.height, buffer],
  );
  return { ...viewport, range };
}
