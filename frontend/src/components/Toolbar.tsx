import { useState } from "react";
import { nextZoom, ZOOM_MAX, ZOOM_MIN } from "../pdf/constants";
import { requestFitWidth, requestScrollToPage } from "../pdf/navigation";
import { useEditorStore } from "../store/editorStore";
import {
  ChevronDownIcon,
  ChevronUpIcon,
  FitWidthIcon,
  OpenIcon,
  ZoomInIcon,
  ZoomOutIcon,
} from "./icons";

interface ToolbarProps {
  onOpenClick(): void;
  busy: boolean;
}

export function Toolbar({ onOpenClick, busy }: ToolbarProps) {
  const zoom = useEditorStore((s) => s.view.zoom);
  const currentPageId = useEditorStore((s) => s.view.currentPageId);
  const pageOrder = useEditorStore((s) => s.pageOrder);
  const jobLock = useEditorStore((s) => s.jobLock);
  const setView = useEditorStore((s) => s.setView);
  const [draft, setDraft] = useState<string | null>(null);

  const total = pageOrder.length;
  const hasPages = total > 0;
  const index = currentPageId ? pageOrder.indexOf(currentPageId) : -1;

  const goTo = (target: number): void => {
    if (!hasPages) return;
    const id = pageOrder[Math.min(Math.max(target, 0), total - 1)];
    if (id) requestScrollToPage(id);
  };

  const commitDraft = (): void => {
    const value = Number.parseInt(draft ?? "", 10);
    if (Number.isFinite(value)) goTo(value - 1);
    setDraft(null);
  };

  return (
    <div className="toolbar" role="toolbar" aria-label="Viewer controls">
      <button type="button" className="tool-button" onClick={onOpenClick} disabled={busy || jobLock}>
        <OpenIcon />
        <span>{busy ? "Opening…" : "Open PDF"}</span>
      </button>

      <span className="tool-separator" aria-hidden="true" />

      <button
        type="button"
        className="tool-button"
        aria-label="Zoom out"
        title="Zoom out"
        disabled={!hasPages || zoom <= ZOOM_MIN}
        onClick={() => setView({ zoom: nextZoom(zoom, -1) })}
      >
        <ZoomOutIcon />
      </button>
      <span className="zoom-label" aria-live="polite">
        {Math.round(zoom * 100)}%
      </span>
      <button
        type="button"
        className="tool-button"
        aria-label="Zoom in"
        title="Zoom in"
        disabled={!hasPages || zoom >= ZOOM_MAX}
        onClick={() => setView({ zoom: nextZoom(zoom, 1) })}
      >
        <ZoomInIcon />
      </button>
      <button
        type="button"
        className="tool-button"
        title="Fit width"
        disabled={!hasPages}
        onClick={requestFitWidth}
      >
        <FitWidthIcon />
        <span>Fit width</span>
      </button>

      <span className="tool-separator" aria-hidden="true" />

      <button
        type="button"
        className="tool-button"
        aria-label="Previous page"
        title="Previous page"
        disabled={!hasPages || index <= 0}
        onClick={() => goTo(index - 1)}
      >
        <ChevronUpIcon />
      </button>
      <label className="page-box">
        <span className="visually-hidden">Page number</span>
        <input
          type="text"
          inputMode="numeric"
          value={draft ?? (hasPages ? String(index + 1) : "")}
          disabled={!hasPages}
          onChange={(e) => setDraft(e.target.value)}
          onFocus={(e) => e.target.select()}
          onBlur={commitDraft}
          onKeyDown={(e) => {
            if (e.key === "Enter") e.currentTarget.blur();
            if (e.key === "Escape") setDraft(null);
          }}
        />
        <span>/ {total}</span>
      </label>
      <button
        type="button"
        className="tool-button"
        aria-label="Next page"
        title="Next page"
        disabled={!hasPages || index >= total - 1}
        onClick={() => goTo(index + 1)}
      >
        <ChevronDownIcon />
      </button>
    </div>
  );
}
