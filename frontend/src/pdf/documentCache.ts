/**
 * One pdf.js document per source on the main thread, loaded lazily from the buffer registry.
 * pdf.js takes ownership of the bytes it is given, so every load gets a copy.
 */
import { getDocument, type PDFDocumentProxy } from "pdfjs-dist";
import { bufferRegistry } from "../store/bufferRegistry";
import type { SourceId } from "../types/ids";
import { ClientError } from "./errors";
import { setupPdfjs } from "./pdfjsSetup";

const documents = new Map<SourceId, Promise<PDFDocumentProxy>>();

/** Parses `data` with pdf.js. A password prompt maps to PDF_ENCRYPTED_UNSUPPORTED (design 14.5). */
export async function loadPdfjsDocument(data: ArrayBuffer): Promise<PDFDocumentProxy> {
  setupPdfjs();
  try {
    return await getDocument({ data: new Uint8Array(data) }).promise;
  } catch (error) {
    if (error instanceof Error && error.name === "PasswordException") {
      throw new ClientError("PDF_ENCRYPTED_UNSUPPORTED");
    }
    throw new ClientError("PDF_PARSE_FAILED");
  }
}

/** Registers an already loaded document (openFile validates the file with pdf.js and keeps it). */
export function adoptDocument(sourceId: SourceId, doc: PDFDocumentProxy): void {
  documents.set(sourceId, Promise.resolve(doc));
}

export function getPdfDocument(sourceId: SourceId): Promise<PDFDocumentProxy> {
  const cached = documents.get(sourceId);
  if (cached) return cached;
  const buffer = bufferRegistry.get(sourceId);
  if (!buffer) return Promise.reject(new ClientError("SOURCE_NOT_LOADED"));
  const promise = loadPdfjsDocument(buffer.slice(0));
  documents.set(sourceId, promise);
  promise.catch(() => {
    if (documents.get(sourceId) === promise) documents.delete(sourceId);
  });
  return promise;
}

export function dropPdfDocument(sourceId: SourceId): void {
  const pending = documents.get(sourceId);
  documents.delete(sourceId);
  void pending?.then((doc) => doc.destroy()).catch(() => undefined);
}
