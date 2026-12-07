import { useEffect, useLayoutEffect, useMemo, useRef } from "react";
import { clampZoom, RENDER_BUFFER_PAGES } from "../pdf/constants";
import { subscribeNavigation } from "../pdf/navigation";
import { layoutRects, pageIndexAt, useVirtualPages } from "../pdf/useVirtualPages";
import { useEditorStore } from "../store/editorStore";
import type { PageNode } from "../types/workspace";
import { displaySizePt } from "../utils/coordinates";
import { PageView } from "./PageView";

const PAGE_GAP = 12;
const PAGE_PADDING = 16;
/** After a programmatic scroll, scroll events do not change the current page for this long. */
const SCROLL_SETTLE_MS = 300;

export function Viewer({ onReopen }: { onReopen(): void }) {
  const pageOrder = useEditorStore((s) => s.pageOrder);
  const pages = useEditorStore((s) => s.pages);
  const zoom = useEditorStore((s) => s.view.zoom);
  const currentPageId = useEditorStore((s) => s.view.currentPageId);
  const missingIds = useEditorStore((s) => s.missingSourceIds);
  const setView = useEditorStore((s) => s.setView);

  const containerRef = useRef<HTMLDivElement>(null);
  const suppressUntil = useRef(0);

  const nodes = useMemo(
    () => pageOrder.map((id) => pages[id]).filter((node): node is PageNode => node !== undefined),
    [pageOrder, pages],
  );
  const layout = useMemo(
    () =>
      layoutRects(
        nodes.map((node) => {
          const size = displaySizePt(node);
          return { width: size.width * zoom, height: size.height * zoom };
        }),
        PAGE_GAP,
        PAGE_PADDING,
      ),
    [nodes, zoom],
  );
  const missing = useMemo(() => new Set(missingIds), [missingIds]);
  const { scrollTop, height, range } = useVirtualPages(containerRef, layout.items, RENDER_BUFFER_PAGES);

  // Latest values for the navigation listener, which is subscribed once.
  const latest = useRef({ nodes, layout, zoom });
  latest.current = { nodes, layout, zoom };

  useEffect(
    () =>
      subscribeNavigation((event) => {
        const el = containerRef.current;
        if (!el) return;
        const { nodes: currentNodes, layout: currentLayout, zoom: currentZoom } = latest.current;
        if (event.type === "page") {
          const index = currentNodes.findIndex((node) => node.pageId === event.pageId);
          if (index < 0) return;
          suppressUntil.current = performance.now() + SCROLL_SETTLE_MS;
          el.scrollTo({ top: Math.max(0, currentLayout.items[index].top - PAGE_PADDING / 2) });
          setView({ currentPageId: event.pageId });
        } else if (currentLayout.maxWidth > 0) {
          const widestPt = currentLayout.maxWidth / currentZoom;
          const fit = (el.clientWidth - 2 * PAGE_PADDING) / widestPt;
          setView({ zoom: clampZoom(Math.floor(fit * 100) / 100) });
        }
      }),
    [setView],
  );

  // Keep the same part of the document in view when the zoom changes.
  const previousZoom = useRef(zoom);
  useLayoutEffect(() => {
    const el = containerRef.current;
    if (el && previousZoom.current !== zoom) el.scrollTop = (el.scrollTop * zoom) / previousZoom.current;
    previousZoom.current = zoom;
  }, [zoom]);

  // The current page follows the scroll position.
  useEffect(() => {
    if (performance.now() < suppressUntil.current) return;
    const probe = scrollTop + Math.min(height * 0.3, 160);
    const id = nodes[pageIndexAt(layout.items, probe)]?.pageId;
    if (id && id !== currentPageId) setView({ currentPageId: id });
  }, [scrollTop, height, layout, nodes, currentPageId, setView]);

  const dpr = typeof window === "undefined" ? 1 : window.devicePixelRatio || 1;

  return (
    <div ref={containerRef} className="viewer" role="region" aria-label="Document pages" tabIndex={0}>
      <div
        className="viewer-content"
        style={{ height: layout.totalHeight, minWidth: layout.maxWidth + 2 * PAGE_PADDING }}
      >
        {nodes.slice(range.renderFirst, range.renderLast + 1).map((node, offset) => {
          const index = range.renderFirst + offset;
          const item = layout.items[index];
          return (
            <PageView
              key={node.pageId}
              node={node}
              pageNumber={index + 1}
              top={item.top}
              width={item.width}
              height={item.height}
              zoom={zoom}
              dpr={dpr}
              missing={missing.has(node.sourceId)}
              onReopen={onReopen}
            />
          );
        })}
      </div>
    </div>
  );
}
