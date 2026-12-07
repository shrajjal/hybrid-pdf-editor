/**
 * Opening a PDF (tasks 7.2 and 7.3, design Section 14.5).
 *
 * Validation runs first and stores nothing: header check, SHA-256, pdf-lib page metadata (rejects
 * encrypted files), then a pdf.js load (rejects password prompts). Only after that are the bytes
 * written to IndexedDB, the registry, and the store, in that order.
 */
import type { PDFDocumentProxy } from "pdfjs-dist";
import { bufferRegistry } from "../store/bufferRegistry";
import { emptyWorkspace, useEditorStore } from "../store/editorStore";
import { newPageId, newSourceId, newWorkspaceId } from "../store/ids";
import {
  deleteWorkspaceData,
  persistBuffer,
  rememberLastWorkspace,
  saveWorkspace,
} from "../store/persistence";
import type { PageId, SourceId } from "../types/ids";
import type { PageMetaResult } from "../types/pdfWorker";
import type { DocumentWorkspace, PageNode, SourceMeta } from "../types/workspace";
import { ClientError } from "./errors";

export interface OpenFileDeps {
  /** Parses with pdf-lib in the worker. Takes ownership of `buffer`. */
  extractPageMeta(buffer: ArrayBuffer): Promise<PageMetaResult>;
  /** Parses with pdf.js. Takes ownership of `buffer`. */
  loadPdfjs(buffer: ArrayBuffer): Promise<PDFDocumentProxy>;
  adoptDocument(sourceId: SourceId, doc: PDFDocumentProxy): void;
  releaseSource(sourceId: SourceId): void;
  confirmReplace(): boolean;
  persistBuffer(workspaceId: string, sourceId: SourceId, bytes: ArrayBuffer): Promise<void>;
  saveWorkspace(workspace: DocumentWorkspace): Promise<void>;
  rememberLastWorkspace(id: string): void;
  deleteWorkspaceData(workspaceId: string): Promise<void>;
}

// pdf.js and the worker are imported on demand, so this module loads without a browser.
export const defaultDeps: OpenFileDeps = {
  async extractPageMeta(buffer) {
    const { getWorkerClient } = await import("./runtime");
    return getWorkerClient().call("EXTRACT_PAGE_META", { buffer }, { transfer: [buffer] });
  },
  async loadPdfjs(buffer) {
    const { loadPdfjsDocument } = await import("./documentCache");
    return loadPdfjsDocument(buffer);
  },
  adoptDocument(sourceId, doc) {
    void import("./documentCache").then((m) => m.adoptDocument(sourceId, doc));
  },
  releaseSource(sourceId) {
    void import("./runtime").then((m) => m.releaseSource(sourceId));
  },
  confirmReplace: () =>
    globalThis.confirm("Replace the open document? Edits that were not exported will be lost."),
  persistBuffer,
  saveWorkspace,
  rememberLastWorkspace,
  deleteWorkspaceData,
};

export async function sha256Hex(buffer: ArrayBuffer): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", buffer);
  return [...new Uint8Array(digest)].map((byte) => byte.toString(16).padStart(2, "0")).join("");
}

/** PDF files start with `%PDF-` within the first 1024 bytes (same rule as the server). */
export function hasPdfHeader(buffer: ArrayBuffer): boolean {
  const head = new Uint8Array(buffer, 0, Math.min(1024, buffer.byteLength));
  return new TextDecoder("latin1").decode(head).includes("%PDF-");
}

export interface InspectedPdf {
  buffer: ArrayBuffer;
  sha256: string;
  meta: PageMetaResult;
  doc: PDFDocumentProxy;
}

/** Validates a file without storing anything. The caller owns (and must destroy) `doc`. */
export async function inspectPdf(
  file: File,
  deps: Pick<OpenFileDeps, "extractPageMeta" | "loadPdfjs">,
): Promise<InspectedPdf> {
  const buffer = await file.arrayBuffer();
  if (!hasPdfHeader(buffer)) throw new ClientError("PDF_PARSE_FAILED");
  const sha256 = await sha256Hex(buffer);
  const meta = await deps.extractPageMeta(buffer.slice(0));
  if (meta.pageCount === 0 || meta.pages.length === 0) throw new ClientError("PDF_PARSE_FAILED");
  const doc = await deps.loadPdfjs(buffer.slice(0));
  return { buffer, sha256, meta, doc };
}

export function createPageNodes(sourceId: SourceId, meta: PageMetaResult): PageNode[] {
  return meta.pages.map((page) => ({
    pageId: newPageId(),
    sourceId,
    sourceIndex: page.index,
    width: page.width,
    height: page.height,
    cropBox: page.cropBox,
    rotation: page.intrinsicRotation,
  }));
}

/**
 * Opens `file` as a new workspace, replacing the current one. Returns false when the user declines
 * the replacement. Rejects with a ClientError (nothing stored) for encrypted or unreadable files.
 */
export async function openFile(file: File, deps: OpenFileDeps = defaultDeps): Promise<boolean> {
  const { buffer, sha256, meta, doc } = await inspectPdf(file, deps);

  const previous = useEditorStore.getState();
  if (previous.pageOrder.length > 0 && !deps.confirmReplace()) {
    void doc.destroy();
    return false;
  }

  const workspaceId = newWorkspaceId();
  const sourceId = newSourceId();
  const source: SourceMeta = {
    sourceId,
    name: file.name,
    byteLength: buffer.byteLength,
    pageCount: meta.pageCount,
    sha256,
    origin: "upload",
    createdAt: Date.now(),
  };
  const nodes = createPageNodes(sourceId, meta);
  const sources: Record<SourceId, SourceMeta> = {};
  sources[sourceId] = source;
  const pages: Record<PageId, PageNode> = {};
  for (const node of nodes) pages[node.pageId] = node;
  const workspace: DocumentWorkspace = {
    ...emptyWorkspace(),
    id: workspaceId,
    name: file.name,
    sources,
    pages,
    pageOrder: nodes.map((node) => node.pageId),
  };

  // IndexedDB first: a quota error aborts before any in-memory state changes.
  try {
    await deps.persistBuffer(workspaceId, sourceId, buffer);
  } catch (error) {
    void doc.destroy();
    throw error;
  }

  const previousWorkspaceId = previous.id;
  const previousSourceIds = Object.keys(previous.sources) as SourceId[];
  const zoom = previous.view.zoom;

  bufferRegistry.dropAllExcept([]);
  bufferRegistry.put(sourceId, buffer);
  const store = useEditorStore.getState();
  store.replaceWorkspace(workspace);
  store.setView({ zoom });
  store.setMissingSourceIds([]);
  deps.adoptDocument(sourceId, doc);
  for (const id of previousSourceIds) deps.releaseSource(id);

  try {
    await deps.saveWorkspace(workspace);
    deps.rememberLastWorkspace(workspaceId);
    if (previousSourceIds.length > 0) await deps.deleteWorkspaceData(previousWorkspaceId);
  } catch {
    // Autosave retries the save and reports a quota error. The old data stays until then.
  }
  return true;
}

/**
 * Restores the bytes of a source that is missing from browser storage. The chosen file must have
 * the same SHA-256 as one of the missing sources. Returns the restored source id.
 */
export async function restoreMissingBuffer(
  file: File,
  deps: Pick<OpenFileDeps, "persistBuffer"> = defaultDeps,
): Promise<SourceId> {
  const buffer = await file.arrayBuffer();
  if (!hasPdfHeader(buffer)) throw new ClientError("PDF_PARSE_FAILED");
  const sha256 = await sha256Hex(buffer);

  const state = useEditorStore.getState();
  const sourceId = state.missingSourceIds.find((id) => state.sources[id]?.sha256 === sha256);
  if (!sourceId) throw new ClientError("SOURCE_MISMATCH");

  await deps.persistBuffer(state.id, sourceId, buffer);
  bufferRegistry.put(sourceId, buffer);
  const remaining = useEditorStore.getState().missingSourceIds.filter((id) => id !== sourceId);
  useEditorStore.getState().setMissingSourceIds(remaining);
  return sourceId;
}
