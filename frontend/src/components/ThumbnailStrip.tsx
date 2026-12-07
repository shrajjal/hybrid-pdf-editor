import { useEffect, useMemo, useRef } from "react";
import { THUMB_BUFFER_PAGES, THUMB_WIDTH_PX } from "../pdf/constants";
import { requestScrollToPage } from "../pdf/navigation";
import { renderThumbnail } from "../pdf/thumbnails";
import { layoutRects, useVirtualPages } from "../pdf/useVirtualPages";
import { useEditorStore } from "../store/editorStore";
import type { PageNode } from "../types/workspace";
import { displaySizePt } from "../utils/coordinates";

const GAP = 8;
const PADDING = 8;
const LABEL_HEIGHT = 20;

export function ThumbnailStrip() {
  const pageOrder = useEditorStore((s) => s.pageOrder);
  const pages = useEditorStore((s) => s.pages);
  const currentPageId = useEditorStore((s) => s.view.currentPageId);
  const missingIds = useEditorStore((s) => s.missingSourceIds);
  const containerRef = useRef<HTMLDivElement>(null);

  const nodes = useMemo(
    () => pageOrder.map((id) => pages[id]).filter((node): node is PageNode => node !== undefined),
    [pageOrder, pages],
  );
  const layout = useMemo(
    () =>
      layoutRects(
        nodes.map((node) => {
          const size = displaySizePt(node);
          const imageHeight = (THUMB_WIDTH_PX * size.height) / Math.max(1, size.width);
          return { width: THUMB_WIDTH_PX, height: imageHeight + LABEL_HEIGHT };
        }),
        GAP,
        PADDING,
      ),
    [nodes],
  );
  const missing = useMemo(() => new Set(missingIds), [missingIds]);
  const { range } = useVirtualPages(containerRef, layout.items, THUMB_BUFFER_PAGES);

  // Keep the current page's thumbnail in view.
  const latest = useRef({ nodes, layout });
  latest.current = { nodes, layout };
  useEffect(() => {
    const el = containerRef.current;
    if (!el || !currentPageId) return;
    const index = latest.current.nodes.findIndex((node) => node.pageId === currentPageId);
    const item = latest.current.layout.items[index];
    if (!item) return;
    if (item.top < el.scrollTop || item.top + item.height > el.scrollTop + el.clientHeight) {
      el.scrollTo({ top: Math.max(0, item.top - PADDING) });
    }
  }, [currentPageId]);

  return (
    <nav ref={containerRef} className="thumbs" aria-label="Page thumbnails">
      <div className="thumbs-content" style={{ height: layout.totalHeight }}>
        {nodes.slice(range.renderFirst, range.renderLast + 1).map((node, offset) => {
          const index = range.renderFirst + offset;
          return (
            <Thumbnail
              key={node.pageId}
              node={node}
              pageNumber={index + 1}
              top={layout.items[index].top}
              height={layout.items[index].height}
              current={node.pageId === currentPageId}
              missing={missing.has(node.sourceId)}
            />
          );
        })}
      </div>
    </nav>
  );
}

interface ThumbnailProps {
  node: PageNode;
  pageNumber: number;
  top: number;
  height: number;
  current: boolean;
  missing: boolean;
}

function Thumbnail({ node, pageNumber, top, height, current, missing }: ThumbnailProps) {
  const canvasRef = useRef<HTMLCanvasElement>(null);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (missing || !canvas) return;
    const controller = new AbortController();
    const dpr = window.devicePixelRatio || 1;
    renderThumbnail(node, canvas, { maxWidthPx: THUMB_WIDTH_PX, dpr, signal: controller.signal }).catch(
      () => undefined, // aborted, or the page itself shows the error
    );
    return () => controller.abort();
    // The page content is identified by these fields. `node` itself changes on unrelated edits.
  }, [missing, node.sourceId, node.sourceIndex, node.rotation]);

  return (
    <button
      type="button"
      className={current ? "thumb thumb-current" : "thumb"}
      style={{ top, height }}
      aria-label={`Go to page ${pageNumber}`}
      aria-current={current ? "page" : undefined}
      onClick={() => requestScrollToPage(node.pageId)}
    >
      <span className="thumb-image" style={{ height: height - LABEL_HEIGHT }}>
        {missing ? <span className="thumb-missing">!</span> : <canvas ref={canvasRef} className="thumb-canvas" />}
      </span>
      <span className="thumb-label">{pageNumber}</span>
    </button>
  );
}
