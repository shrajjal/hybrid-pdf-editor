/**
 * Draws one pdf.js page onto a canvas (design Section 4.1): backing store at `devicePixelRatio ×
 * zoom`, the node's absolute rotation, a cancelable RenderTask, and cleanup on eviction.
 * The canvas is sized in CSS by its container; only the backing store is set here.
 */
import type { PDFDocumentProxy, PDFPageProxy, RenderTask } from "pdfjs-dist";
import type { Rotation } from "../utils/coordinates";
import { MAX_CANVAS_PIXELS } from "./constants";
import { ClientError } from "./errors";

export interface RenderOptions {
  rotation: Rotation;
  /** CSS pixels per point. */
  zoom: number;
  dpr: number;
}

export interface RenderHandle {
  /** Resolves when the page is drawn. Resolves quietly if the render was canceled. */
  done: Promise<void>;
  /** Cancels a running render, frees the canvas backing store, and releases the page. */
  dispose(): void;
}

/** Backing-store scale, reduced so one canvas never exceeds MAX_CANVAS_PIXELS. */
export function effectiveScale(baseWidth: number, baseHeight: number, zoom: number, dpr: number): number {
  const scale = zoom * dpr;
  const pixels = baseWidth * baseHeight * scale * scale;
  return pixels > MAX_CANVAS_PIXELS ? scale * Math.sqrt(MAX_CANVAS_PIXELS / pixels) : scale;
}

export function renderPage(
  doc: PDFDocumentProxy,
  pageNumber: number,
  canvas: HTMLCanvasElement,
  options: RenderOptions,
): RenderHandle {
  const state: { disposed: boolean; page: PDFPageProxy | null; task: RenderTask | null } = {
    disposed: false,
    page: null,
    task: null,
  };

  const done = (async () => {
    const page = await doc.getPage(pageNumber);
    state.page = page;
    if (state.disposed) return;

    // `rotation` replaces the page's own /Rotate, so it must be the node's absolute value.
    const base = page.getViewport({ scale: 1, rotation: options.rotation });
    const scale = effectiveScale(base.width, base.height, options.zoom, options.dpr);
    const viewport = page.getViewport({ scale, rotation: options.rotation });
    canvas.width = Math.max(1, Math.floor(viewport.width));
    canvas.height = Math.max(1, Math.floor(viewport.height));

    const context = canvas.getContext("2d");
    if (!context) throw new ClientError("RENDER_FAILED");
    const task = page.render({ canvasContext: context, canvas, viewport });
    state.task = task;
    try {
      await task.promise;
    } catch (error) {
      if (error instanceof Error && error.name === "RenderingCancelledException") return;
      throw error;
    }
  })();

  return {
    done,
    dispose() {
      state.disposed = true;
      state.task?.cancel();
      state.page?.cleanup();
      canvas.width = 0;
      canvas.height = 0;
    },
  };
}
