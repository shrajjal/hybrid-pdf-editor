// types/annotations.ts
import type { AnnotationId, AssetId, PageId } from "./ids";

/** All geometry is in stored points: 72 DPI, top-left origin, unrotated page space. */
interface AnnotationBase {
  id: AnnotationId;
  pageId: PageId;
  z: number;
  createdAt: number;
}

export interface TextAnnotation extends AnnotationBase {
  type: "text";
  x: number;
  y: number;
  w: number;
  h: number;
  text: string;
  fontFamily: "helvetica" | "times" | "courier" | "noto_sans"; // noto_sans is embedded for non-WinAnsi text
  fontSize: number; // points
  color: string; // "#rrggbb"
  align: "left" | "center" | "right";
}

export interface HighlightAnnotation extends AnnotationBase {
  type: "highlight";
  rects: { x: number; y: number; w: number; h: number }[];
  color: string;
  opacity: number; // 0..1
}

export interface FreehandAnnotation extends AnnotationBase {
  type: "freehand";
  points: number[]; // [x0, y0, x1, y1, ...]
  strokeWidth: number; // points
  color: string;
  opacity: number;
}

export interface ImageSignatureAnnotation extends AnnotationBase {
  type: "image_signature";
  x: number;
  y: number;
  w: number;
  h: number;
  rotation: number; // clockwise degrees about the rectangle center
  assetId: AssetId; // Blob in IndexedDB `assets`
}

/** A pending redaction region. It has no effect on the PDF until a `redact` job succeeds. */
export interface RedactionBoxAnnotation extends AnnotationBase {
  type: "redaction_box";
  x: number;
  y: number;
  w: number;
  h: number;
}

export type AnnotationItem =
  | TextAnnotation
  | HighlightAnnotation
  | FreehandAnnotation
  | ImageSignatureAnnotation
  | RedactionBoxAnnotation;
