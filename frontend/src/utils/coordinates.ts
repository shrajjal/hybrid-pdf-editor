// frontend/src/utils/coordinates.ts
export type Rotation = 0 | 90 | 180 | 270;

export interface Point {
  x: number;
  y: number;
}
export interface Rect {
  x: number;
  y: number;
  w: number;
  h: number;
}

/** Unrotated CropBox size in points plus the page's effective clockwise rotation. */
export interface PageGeometry {
  width: number; // W
  height: number; // H
  rotation: Rotation;
}

/** CropBox as reported by pdf-lib `page.getCropBox()` (bottom-left origin, user space). */
export interface PdfLibCropBox {
  x: number;
  y: number;
  width: number;
  height: number;
}

export function normalizeRotation(deg: number): Rotation {
  return ((((Math.round(deg / 90) * 90) % 360) + 360) % 360) as Rotation;
}

export function displaySizePt(g: PageGeometry): { width: number; height: number } {
  return g.rotation === 90 || g.rotation === 270
    ? { width: g.height, height: g.width }
    : { width: g.width, height: g.height };
}

/** Stored (unrotated, top-left) points -> rotated points. */
export function ptToRotated(p: Point, g: PageGeometry): Point {
  const { width: W, height: H } = g;
  switch (g.rotation) {
    case 0:
      return { x: p.x, y: p.y };
    case 90:
      return { x: H - p.y, y: p.x };
    case 180:
      return { x: W - p.x, y: H - p.y };
    case 270:
      return { x: p.y, y: W - p.x };
  }
}

/** Rotated points -> stored (unrotated, top-left) points. */
export function rotatedToPt(p: Point, g: PageGeometry): Point {
  const { width: W, height: H } = g;
  switch (g.rotation) {
    case 0:
      return { x: p.x, y: p.y };
    case 90:
      return { x: p.y, y: H - p.x };
    case 180:
      return { x: W - p.x, y: H - p.y };
    case 270:
      return { x: W - p.y, y: p.x };
  }
}

/** Stored points -> screen pixels (relative to the page box's top-left). */
export function ptToPx(p: Point, g: PageGeometry, zoom: number): Point {
  const r = ptToRotated(p, g);
  return { x: r.x * zoom, y: r.y * zoom };
}

/** Screen pixels (relative to the page box's top-left) -> stored points. */
export function pxToPt(px: Point, g: PageGeometry, zoom: number): Point {
  return rotatedToPt({ x: px.x / zoom, y: px.y / zoom }, g);
}

/** Axis-aligned rectangles stay axis-aligned under 90-degree rotations: map two corners and normalize. */
function mapRect(r: Rect, f: (p: Point) => Point): Rect {
  const a = f({ x: r.x, y: r.y });
  const b = f({ x: r.x + r.w, y: r.y + r.h });
  return { x: Math.min(a.x, b.x), y: Math.min(a.y, b.y), w: Math.abs(b.x - a.x), h: Math.abs(b.y - a.y) };
}

export const rectPtToPx = (r: Rect, g: PageGeometry, zoom: number): Rect =>
  mapRect(r, (p) => ptToPx(p, g, zoom));

export const rectPxToPt = (r: Rect, g: PageGeometry, zoom: number): Rect =>
  mapRect(r, (p) => pxToPt(p, g, zoom));

/** Flat [x0, y0, x1, y1, ...] polyline, used by freehand annotations. */
export function flatPtToPx(flat: readonly number[], g: PageGeometry, zoom: number): number[] {
  const out = new Array<number>(flat.length);
  for (let i = 0; i < flat.length; i += 2) {
    const q = ptToPx({ x: flat[i], y: flat[i + 1] }, g, zoom);
    out[i] = q.x;
    out[i + 1] = q.y;
  }
  return out;
}

export function flatPxToPt(flat: readonly number[], g: PageGeometry, zoom: number): number[] {
  const out = new Array<number>(flat.length);
  for (let i = 0; i < flat.length; i += 2) {
    const q = pxToPt({ x: flat[i], y: flat[i + 1] }, g, zoom);
    out[i] = q.x;
    out[i + 1] = q.y;
  }
  return out;
}

/** An annotation's own clockwise angle (about its center) as drawn on screen. */
export const screenAngle = (annotationAngle: number, g: PageGeometry): number =>
  (annotationAngle + g.rotation) % 360;

/** Round stored values to 0.001 pt to keep JSON small and diffs stable. */
export const roundPt = (v: number): number => Math.round(v * 1000) / 1000;

// frontend/src/utils/coordinates.ts (continued)
export function pointToPdfLib(p: Point, crop: PdfLibCropBox): Point {
  return { x: crop.x + p.x, y: crop.y + crop.height - p.y };
}

/** Returns the bottom-left origin and size that pdf-lib's drawRectangle/drawImage expect. */
export function rectToPdfLib(
  r: Rect,
  crop: PdfLibCropBox,
): { x: number; y: number; width: number; height: number } {
  return { x: crop.x + r.x, y: crop.y + crop.height - (r.y + r.h), width: r.w, height: r.h };
}

/** First-line baseline for drawText: top of the box minus the ascent-only line height. */
export function textBaselineToPdfLib(box: Rect, ascentHeightAtSize: number, crop: PdfLibCropBox): Point {
  // ascentHeightAtSize = font.heightAtSize(fontSize, { descender: false })
  return { x: crop.x + box.x, y: crop.y + crop.height - box.y - ascentHeightAtSize };
}

/**
 * pdf-lib rotates an image counter-clockwise about its bottom-left corner, but annotations rotate
 * clockwise about their center. Returns the bottom-left corner to pass to drawImage together with
 * `rotate: degrees(-annotationRotation)`.
 */
export function imageOriginForPdfLib(r: Rect, annotationRotationCw: number, crop: PdfLibCropBox): Point {
  const box = rectToPdfLib(r, crop);
  const cx = box.x + box.width / 2;
  const cy = box.y + box.height / 2;
  const phi = (-annotationRotationCw * Math.PI) / 180; // CCW angle in a y-up frame
  const dx = -box.width / 2,
    dy = -box.height / 2; // bottom-left relative to center
  return { x: cx + dx * Math.cos(phi) - dy * Math.sin(phi), y: cy + dx * Math.sin(phi) + dy * Math.cos(phi) };
}
