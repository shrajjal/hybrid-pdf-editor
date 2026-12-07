import fc from "fast-check";
import { describe, expect, it } from "vitest";
import { clampZoom, nextZoom, ZOOM_MAX, ZOOM_MIN } from "./constants";
import { layoutRects, pageIndexAt, visibleRange } from "./useVirtualPages";

const letter = { width: 612, height: 792 };
const pages = (n: number) => Array.from({ length: n }, () => letter);

describe("layoutRects", () => {
  it("stacks boxes with a gap and padding", () => {
    const layout = layoutRects(pages(3), 10, 20);
    expect(layout.items.map((i) => i.top)).toEqual([20, 822, 1624]);
    expect(layout.totalHeight).toBe(20 + 3 * 792 + 2 * 10 + 20);
    expect(layout.maxWidth).toBe(612);
  });

  it("is empty for no pages", () => {
    expect(layoutRects([], 10, 20)).toEqual({ items: [], totalHeight: 0, maxWidth: 0 });
  });

  it("uses the widest page for maxWidth", () => {
    const layout = layoutRects([{ width: 100, height: 10 }, { width: 300, height: 10 }], 0, 0);
    expect(layout.maxWidth).toBe(300);
  });
});

describe("visibleRange", () => {
  const { items } = layoutRects(pages(200), 12, 16);

  it("covers the first pages plus the buffer at the top", () => {
    const range = visibleRange(items, 0, 900, 2);
    expect(range.firstVisible).toBe(0);
    expect(range.lastVisible).toBe(1);
    expect(range.renderFirst).toBe(0);
    expect(range.renderLast).toBe(3);
  });

  it("covers the last pages and stops at the end", () => {
    const last = items[199];
    const range = visibleRange(items, last.top, 900, 2);
    expect(range.firstVisible).toBe(199);
    expect(range.renderLast).toBe(199);
    expect(range.renderFirst).toBe(197);
  });

  it("handles an empty document", () => {
    expect(visibleRange([], 0, 900, 2)).toEqual({
      firstVisible: 0,
      lastVisible: -1,
      renderFirst: 0,
      renderLast: -1,
    });
  });

  it("keeps the rendered window small in a 200-page document (bounded canvases)", () => {
    const total = items[199].top + items[199].height;
    fc.assert(
      fc.property(fc.integer({ min: 0, max: total }), fc.integer({ min: 300, max: 1400 }), (scroll, height) => {
        const range = visibleRange(items, scroll, height, 2);
        const rendered = range.renderLast - range.renderFirst + 1;
        // A 1400 px viewport shows at most 3 pages of 792 px, plus 2 pages of buffer on each side.
        expect(rendered).toBeLessThanOrEqual(7);
        expect(range.renderFirst).toBeGreaterThanOrEqual(0);
        expect(range.renderLast).toBeLessThanOrEqual(199);
      }),
    );
  });

  it("always includes every page that intersects the viewport", () => {
    fc.assert(
      fc.property(fc.integer({ min: 0, max: 160_000 }), fc.integer({ min: 100, max: 2000 }), (scroll, height) => {
        const range = visibleRange(items, scroll, height, 2);
        items.forEach((item, index) => {
          const intersects = item.top < scroll + height && item.top + item.height > scroll;
          if (intersects) {
            expect(index).toBeGreaterThanOrEqual(range.renderFirst);
            expect(index).toBeLessThanOrEqual(range.renderLast);
          }
        });
      }),
    );
  });
});

describe("pageIndexAt", () => {
  const { items } = layoutRects(pages(3), 12, 16);

  it("finds the page containing a position", () => {
    expect(pageIndexAt(items, 16)).toBe(0);
    expect(pageIndexAt(items, 16 + 792 + 12 + 5)).toBe(1);
  });

  it("resolves a gap to the next page", () => {
    expect(pageIndexAt(items, 16 + 792 + 3)).toBe(1);
  });

  it("clamps past the end and returns -1 when empty", () => {
    expect(pageIndexAt(items, 1_000_000)).toBe(2);
    expect(pageIndexAt([], 10)).toBe(-1);
  });
});

describe("zoom helpers", () => {
  it("steps through presets and stops at the limits", () => {
    expect(nextZoom(1, 1)).toBe(1.25);
    expect(nextZoom(1, -1)).toBe(0.75);
    expect(nextZoom(ZOOM_MAX, 1)).toBe(ZOOM_MAX);
    expect(nextZoom(ZOOM_MIN, -1)).toBe(ZOOM_MIN);
  });

  it("moves to the next preset from a fit-width value", () => {
    expect(nextZoom(0.87, 1)).toBe(1);
    expect(nextZoom(0.87, -1)).toBe(0.75);
  });

  it("clamps to 25%-400%", () => {
    expect(clampZoom(0.1)).toBe(ZOOM_MIN);
    expect(clampZoom(9)).toBe(ZOOM_MAX);
    expect(clampZoom(1.3)).toBe(1.3);
  });
});
