import fc from "fast-check";
import { describe, expect, it } from "vitest";
import {
  displaySizePt,
  flatPtToPx,
  flatPxToPt,
  imageOriginForPdfLib,
  normalizeRotation,
  pointToPdfLib,
  ptToPx,
  ptToRotated,
  pxToPt,
  rectPtToPx,
  rectPxToPt,
  rectToPdfLib,
  roundPt,
  rotatedToPt,
  screenAngle,
  textBaselineToPdfLib,
  type PageGeometry,
  type Rotation,
} from "./coordinates";

const ROTATIONS: Rotation[] = [0, 90, 180, 270];
const LETTER = (rotation: Rotation): PageGeometry => ({ width: 612, height: 792, rotation });
const ZERO_CROP = { x: 0, y: 0, width: 612, height: 792 };

const rotationArb = fc.constantFrom<Rotation>(...ROTATIONS);
const geometryArb = fc.record({
  width: fc.double({ min: 1, max: 5000, noNaN: true }),
  height: fc.double({ min: 1, max: 5000, noNaN: true }),
  rotation: rotationArb,
});
const zoomArb = fc.double({ min: 0.1, max: 8, noNaN: true });
const unitArb = fc.double({ min: 0, max: 1, noNaN: true });

describe("round trips (property tests)", () => {
  it("pxToPt(ptToPx(p)) == p for every rotation and zoom", () => {
    fc.assert(
      fc.property(geometryArb, zoomArb, unitArb, unitArb, (g, zoom, fx, fy) => {
        const p = { x: fx * g.width, y: fy * g.height };
        const back = pxToPt(ptToPx(p, g, zoom), g, zoom);
        expect(back.x).toBeCloseTo(p.x, 6);
        expect(back.y).toBeCloseTo(p.y, 6);
      }),
    );
  });

  it("rotatedToPt(ptToRotated(p)) == p, and rotated points stay inside the displayed page", () => {
    fc.assert(
      fc.property(geometryArb, unitArb, unitArb, (g, fx, fy) => {
        const p = { x: fx * g.width, y: fy * g.height };
        const r = ptToRotated(p, g);
        const shown = displaySizePt(g);
        expect(r.x).toBeGreaterThanOrEqual(-1e-9);
        expect(r.y).toBeGreaterThanOrEqual(-1e-9);
        expect(r.x).toBeLessThanOrEqual(shown.width + 1e-9);
        expect(r.y).toBeLessThanOrEqual(shown.height + 1e-9);
        const back = rotatedToPt(r, g);
        expect(back.x).toBeCloseTo(p.x, 9);
        expect(back.y).toBeCloseTo(p.y, 9);
      }),
    );
  });

  it("rectPxToPt(rectPtToPx(r)) == r", () => {
    fc.assert(
      fc.property(geometryArb, zoomArb, unitArb, unitArb, unitArb, unitArb, (g, zoom, fx, fy, fw, fh) => {
        const r = {
          x: fx * g.width,
          y: fy * g.height,
          w: fw * g.width * (1 - fx),
          h: fh * g.height * (1 - fy),
        };
        const px = rectPtToPx(r, g, zoom);
        expect(px.w).toBeGreaterThanOrEqual(0);
        expect(px.h).toBeGreaterThanOrEqual(0);
        const back = rectPxToPt(px, g, zoom);
        expect(back.x).toBeCloseTo(r.x, 6);
        expect(back.y).toBeCloseTo(r.y, 6);
        expect(back.w).toBeCloseTo(r.w, 6);
        expect(back.h).toBeCloseTo(r.h, 6);
      }),
    );
  });

  it("flat polylines round trip", () => {
    const g = LETTER(90);
    const flat = [0, 0, 100, 50, 612, 792];
    const back = flatPxToPt(flatPtToPx(flat, g, 1.5), g, 1.5);
    back.forEach((v, i) => expect(v).toBeCloseTo(flat[i], 9));
  });
});

describe("Section 13.2 worked check: Letter page, stored point (100, 50)", () => {
  const cases: [Rotation, [number, number], [number, number]][] = [
    [0, [100, 50], [150, 75]],
    [90, [742, 100], [1113, 150]],
    [180, [512, 742], [768, 1113]],
    [270, [50, 512], [75, 768]],
  ];
  it.each(cases)("rotation %i", (rotation, rotated, px) => {
    const g = LETTER(rotation);
    expect(ptToRotated({ x: 100, y: 50 }, g)).toEqual({ x: rotated[0], y: rotated[1] });
    expect(ptToPx({ x: 100, y: 50 }, g, 1.5)).toEqual({ x: px[0], y: px[1] });
    expect(pxToPt({ x: px[0], y: px[1] }, g, 1.5)).toEqual({ x: 100, y: 50 });
  });

  it("displayed size swaps for 90 and 270", () => {
    expect(displaySizePt(LETTER(0))).toEqual({ width: 612, height: 792 });
    expect(displaySizePt(LETTER(90))).toEqual({ width: 792, height: 612 });
    expect(displaySizePt(LETTER(180))).toEqual({ width: 612, height: 792 });
    expect(displaySizePt(LETTER(270))).toEqual({ width: 792, height: 612 });
  });
});

describe("Section 13.4 pdf-lib conversions", () => {
  it("worked check: rect (72, 100, 200, 14) on a zero-offset Letter page", () => {
    expect(rectToPdfLib({ x: 72, y: 100, w: 200, h: 14 }, ZERO_CROP)).toEqual({
      x: 72,
      y: 678,
      width: 200,
      height: 14,
    });
  });

  it("applies the CropBox offset", () => {
    const crop = { x: 10, y: 20, width: 612, height: 792 };
    expect(pointToPdfLib({ x: 0, y: 0 }, crop)).toEqual({ x: 10, y: 812 });
    expect(rectToPdfLib({ x: 0, y: 0, w: 10, h: 10 }, crop)).toEqual({
      x: 10,
      y: 802,
      width: 10,
      height: 10,
    });
  });

  it("text baseline is the box top minus the ascent", () => {
    expect(textBaselineToPdfLib({ x: 72, y: 100, w: 200, h: 14 }, 9, ZERO_CROP)).toEqual({ x: 72, y: 683 });
  });

  it("image origin: unrotated is the bottom-left corner, 180 degrees is the top-right corner", () => {
    const r = { x: 72, y: 100, w: 200, h: 50 };
    const box = rectToPdfLib(r, ZERO_CROP);
    const o0 = imageOriginForPdfLib(r, 0, ZERO_CROP);
    expect(o0.x).toBeCloseTo(box.x, 9);
    expect(o0.y).toBeCloseTo(box.y, 9);
    const o180 = imageOriginForPdfLib(r, 180, ZERO_CROP);
    expect(o180.x).toBeCloseTo(box.x + box.width, 9);
    expect(o180.y).toBeCloseTo(box.y + box.height, 9);
  });
});

describe("helpers", () => {
  it("normalizeRotation", () => {
    expect(normalizeRotation(0)).toBe(0);
    expect(normalizeRotation(-90)).toBe(270);
    expect(normalizeRotation(450)).toBe(90);
    expect(normalizeRotation(-540)).toBe(180);
    expect(normalizeRotation(89)).toBe(90);
  });

  it("screenAngle adds the page rotation", () => {
    expect(screenAngle(30, LETTER(90))).toBe(120);
    expect(screenAngle(300, LETTER(90))).toBe(30);
  });

  it("roundPt keeps three decimals", () => {
    expect(roundPt(1.23456)).toBe(1.235);
    expect(roundPt(-0.0004)).toBeCloseTo(0, 9);
  });
});
