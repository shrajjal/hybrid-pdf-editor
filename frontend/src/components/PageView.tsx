import { useEffect, useRef, useState } from "react";
import { getPdfDocument } from "../pdf/documentCache";
import { userMessage } from "../pdf/errors";
import { renderPage, type RenderHandle } from "../pdf/PageRenderer";
import type { PageNode } from "../types/workspace";

interface PageViewProps {
  node: PageNode;
  pageNumber: number;
  top: number;
  /** Displayed size in CSS pixels (rotation and zoom applied). */
  width: number;
  height: number;
  zoom: number;
  dpr: number;
  /** True when the page's source bytes are not available. */
  missing: boolean;
  onReopen(): void;
}

/** One page. Mounted only while it is inside the render window, so unmounting is eviction. */
export function PageView({
  node,
  pageNumber,
  top,
  width,
  height,
  zoom,
  dpr,
  missing,
  onReopen,
}: PageViewProps) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const [failure, setFailure] = useState<{ key: string; message: string } | null>(null);
  const renderKey = `${node.sourceId}:${node.sourceIndex}:${node.rotation}:${zoom}:${dpr}`;

  useEffect(() => {
    const canvas = canvasRef.current;
    if (missing || !canvas) return;
    let live = true;
    const state: { handle: RenderHandle | null } = { handle: null };

    getPdfDocument(node.sourceId)
      .then((doc) => {
        if (!live) return undefined;
        state.handle = renderPage(doc, node.sourceIndex + 1, canvas, {
          rotation: node.rotation,
          zoom,
          dpr,
        });
        return state.handle.done;
      })
      .catch((error: unknown) => {
        if (live) setFailure({ key: renderKey, message: userMessage(error) });
      });

    return () => {
      live = false;
      state.handle?.dispose();
    };
  }, [missing, node.sourceId, node.sourceIndex, node.rotation, zoom, dpr, renderKey]);

  return (
    <div
      className="page"
      style={{ top, width, height }}
      data-page-number={pageNumber}
      aria-label={`Page ${pageNumber}`}
    >
      {missing ? (
        <div className="page-message" role="alert">
          <p>Source file missing.</p>
          <button type="button" className="banner-action" onClick={onReopen}>
            Re-open PDF
          </button>
        </div>
      ) : (
        <canvas ref={canvasRef} className="page-canvas" />
      )}
      {!missing && failure?.key === renderKey && (
        <div className="page-message" role="alert">
          <p>{failure.message}</p>
        </div>
      )}
    </div>
  );
}
