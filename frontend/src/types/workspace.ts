// types/workspace.ts
import type { Rotation } from "../utils/coordinates";
import type { AnnotationId, PageId, SourceId } from "./ids";
import type { AnnotationItem } from "./annotations";

/** One loaded PDF binary. The bytes live in the buffer registry and IndexedDB, never in the store. */
export interface SourceMeta {
  sourceId: SourceId;
  name: string;
  byteLength: number;
  pageCount: number;
  sha256: string;
  origin: "upload" | "merge" | "job_result";
  createdAt: number;
}

/** One page in the document. Identity is `pageId`, which never changes. */
export interface PageNode {
  pageId: PageId;
  sourceId: SourceId;
  sourceIndex: number; // 0-based page index inside the source PDF
  width: number; // unrotated CropBox width, points
  height: number; // unrotated CropBox height, points
  cropBox: { x: number; y: number; width: number; height: number }; // pdf-lib user space
  rotation: Rotation; // effective /Rotate value, absolute (not a delta)
}

export type JobTaskType = "ocr" | "compress" | "redact" | "html-to-pdf";

export interface PendingJob {
  jobId: string;
  taskType: JobTaskType;
  submittedAt: number;
  baseRevision: number; // DocumentWorkspace.revision at submit time
  pageIds: PageId[]; // page order at submit time
  redactionBoxIds: AnnotationId[]; // boxes included in a redact job
}

/** Lets the user revert one ocr/compress job. Never kept for redact. */
export interface PreJobSnapshot {
  taskType: Exclude<JobTaskType, "redact" | "html-to-pdf">;
  pages: Record<PageId, PageNode>;
  pageOrder: PageId[];
}

/** The serializable workspace (persisted to IndexedDB `workspaces`). */
export interface DocumentWorkspace {
  id: string;
  schemaVersion: 1;
  name: string;
  revision: number; // increments on every change to pages/pageOrder/annotations, undo included
  sources: Record<SourceId, SourceMeta>;
  pages: Record<PageId, PageNode>;
  pageOrder: PageId[];
  annotations: Record<AnnotationId, AnnotationItem>;
  pendingJob: PendingJob | null;
  preJobSnapshot: PreJobSnapshot | null;
}
