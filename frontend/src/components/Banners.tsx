import { useState } from "react";
import { PAGE_COUNT_WARNING_THRESHOLD } from "../pdf/constants";
import { useEditorStore } from "../store/editorStore";
import { CloseIcon } from "./icons";

interface BannersProps {
  /** Result of the last open or restore attempt that failed. */
  notice: string | null;
  onDismissNotice(): void;
  onReopen(): void;
}

export function Banners({ notice, onDismissNotice, onReopen }: BannersProps) {
  const workspaceId = useEditorStore((s) => s.id);
  const pageCount = useEditorStore((s) => s.pageOrder.length);
  const missingCount = useEditorStore((s) => s.missingSourceIds.length);
  const persistenceError = useEditorStore((s) => s.persistence.error);
  const setPersistence = useEditorStore((s) => s.setPersistence);
  // The page-count warning is dismissed per workspace.
  const [dismissedFor, setDismissedFor] = useState<string | null>(null);

  const showPageWarning = pageCount > PAGE_COUNT_WARNING_THRESHOLD && dismissedFor !== workspaceId;

  return (
    <div className="banners">
      {notice && (
        <div className="banner banner-error" role="alert">
          <span>{notice}</span>
          <DismissButton onClick={onDismissNotice} />
        </div>
      )}
      {persistenceError && (
        <div className="banner banner-error" role="alert">
          <span>{persistenceError}</span>
          <DismissButton onClick={() => setPersistence({ error: null })} />
        </div>
      )}
      {missingCount > 0 && (
        <div className="banner banner-warning" role="status">
          <span>
            {missingCount === 1
              ? "A source PDF was not found in browser storage, so some pages cannot be shown."
              : `${missingCount} source PDFs were not found in browser storage, so some pages cannot be shown.`}
          </span>
          <button type="button" className="banner-action" onClick={onReopen}>
            Re-open PDF
          </button>
        </div>
      )}
      {showPageWarning && (
        <div className="banner banner-warning" role="status">
          <span>
            This document has {pageCount} pages. Large documents can be slow, but nothing is blocked.
          </span>
          <DismissButton onClick={() => setDismissedFor(workspaceId)} />
        </div>
      )}
    </div>
  );
}

function DismissButton({ onClick }: { onClick(): void }) {
  return (
    <button type="button" className="banner-dismiss" aria-label="Dismiss" onClick={onClick}>
      <CloseIcon size={14} />
    </button>
  );
}
