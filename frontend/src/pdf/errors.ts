import type { ClientErrorCode } from "../types/pdfWorker";

/** Worker error codes plus the codes only the main thread raises. */
export type AppErrorCode = ClientErrorCode | "SOURCE_MISMATCH";

const MESSAGES: Record<AppErrorCode, string> = {
  PDF_ENCRYPTED_UNSUPPORTED: "This PDF is password-protected. Remove the password and open it again.",
  PDF_PARSE_FAILED: "This file could not be read as a PDF.",
  SOURCE_NOT_LOADED: "The PDF data for this page is missing. Re-open the file to restore it.",
  EXPORT_FAILED: "The PDF could not be exported.",
  RENDER_FAILED: "This page could not be drawn.",
  CANCELLED: "The operation was cancelled.",
  SOURCE_MISMATCH: "That file is not the PDF this document was built from.",
};

export class ClientError extends Error {
  readonly code: AppErrorCode;

  constructor(code: AppErrorCode, message: string = MESSAGES[code]) {
    super(message);
    this.name = "ClientError";
    this.code = code;
  }
}

export function isClientError(error: unknown, code?: AppErrorCode): error is ClientError {
  return error instanceof ClientError && (code === undefined || error.code === code);
}

/** Text that is safe to show to the user. Never includes stack traces or file contents. */
export function userMessage(error: unknown): string {
  if (error instanceof ClientError) return MESSAGES[error.code];
  if (typeof error === "object" && error !== null && "name" in error) {
    if ((error as { name: unknown }).name === "QuotaExceededError") {
      return "There is not enough browser storage to keep this file. Free up space and try again.";
    }
  }
  return "Something went wrong while handling this file.";
}
