// types/pdfWorker.ts
import type { Rotation } from "../utils/coordinates";
import type { AssetId, SourceId } from "./ids";
import type { AnnotationItem } from "./annotations";
import type { PageNode } from "./workspace";

export type ClientErrorCode =
  | "PDF_ENCRYPTED_UNSUPPORTED"
  | "PDF_PARSE_FAILED"
  | "SOURCE_NOT_LOADED"
  | "EXPORT_FAILED"
  | "RENDER_FAILED"
  | "CANCELLED";

export interface PageMeta {
  index: number;
  width: number; // unrotated CropBox width, pt
  height: number; // unrotated CropBox height, pt
  cropBox: { x: number; y: number; width: number; height: number };
  intrinsicRotation: Rotation; // the source file's own /Rotate
}

export interface PageMetaResult {
  pageCount: number;
  pages: PageMeta[];
}

export interface WorkerPayloads {
  /** Cache a source in the worker. `buffer` is a copy, transferred. */
  LOAD_SOURCE: { req: { sourceId: SourceId; buffer: ArrayBuffer }; res: { sourceId: SourceId } };
  DROP_SOURCE: { req: { sourceId: SourceId }; res: { sourceId: SourceId } };

  /** Parse a buffer with pdf-lib and report page geometry. Rejects encrypted files. */
  EXTRACT_PAGE_META: { req: { buffer: ArrayBuffer }; res: PageMetaResult };

  /**
   * Build a PDF from `pages` (in order) with each page's absolute `rotation`.
   * mode "job": no annotations, bytes go to the server.
   * mode "download": flattens annotations (Section 13.4), skips redaction_box.
   */
  EXPORT_PDF: {
    req: {
      mode: "job" | "download";
      pages: PageNode[];
      annotations?: AnnotationItem[];
      assets?: Record<AssetId, { mime: "image/png" | "image/jpeg"; bytes: ArrayBuffer }>;
    };
    res: { bytes: ArrayBuffer }; // transferred
  };

  /** Render one page to a bitmap for the thumbnail strip. */
  RENDER_THUMBNAIL: {
    req: { sourceId: SourceId; sourceIndex: number; rotation: Rotation; maxWidthPx: number; dpr: number };
    res: { bitmap: ImageBitmap }; // transferred
  };

  /** Abort a pending request by id (best effort for EXPORT_PDF, immediate for queued renders). */
  CANCEL: { req: { targetId: number }; res: { targetId: number } };
}

export type WorkerRequest = {
  [K in keyof WorkerPayloads]: { type: K; id: number; payload: WorkerPayloads[K]["req"] };
}[keyof WorkerPayloads];

export type WorkerSuccess = {
  [K in keyof WorkerPayloads]: { type: `${K}_OK`; id: number; payload: WorkerPayloads[K]["res"] };
}[keyof WorkerPayloads];

export interface WorkerFailure {
  type: "ERROR";
  id: number;
  error: { code: ClientErrorCode; message: string };
}

export type WorkerResponse = WorkerSuccess | WorkerFailure;
