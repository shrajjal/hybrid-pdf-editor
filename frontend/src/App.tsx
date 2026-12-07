import { useCallback, useRef, useState, type ChangeEvent, type DragEvent } from "react";
import "./viewer.css";
import { Banners } from "./components/Banners";
import { ThumbnailStrip } from "./components/ThumbnailStrip";
import { Toolbar } from "./components/Toolbar";
import { Viewer } from "./components/Viewer";
import { userMessage } from "./pdf/errors";
import { restoreMissingBuffer } from "./pdf/openFile";
import { useEditorStore } from "./store/editorStore";

export default function App() {
  const hasPages = useEditorStore((s) => s.pageOrder.length > 0);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const openInput = useRef<HTMLInputElement>(null);
  const reopenInput = useRef<HTMLInputElement>(null);

  const open = useCallback(async (file: File) => {
    setNotice(null);
    setBusy(true);
    try {
      await useEditorStore.getState().openFile(file);
    } catch (error) {
      setNotice(userMessage(error));
    } finally {
      setBusy(false);
    }
  }, []);

  const reopen = useCallback(async (file: File) => {
    setNotice(null);
    try {
      await restoreMissingBuffer(file);
    } catch (error) {
      setNotice(userMessage(error));
    }
  }, []);

  const pick =
    (handler: (file: File) => Promise<void>) =>
    (event: ChangeEvent<HTMLInputElement>): void => {
      const file = event.target.files?.[0];
      event.target.value = ""; // lets the same file be chosen again
      if (file) void handler(file);
    };

  const onDrop = (event: DragEvent<HTMLDivElement>): void => {
    event.preventDefault();
    if (useEditorStore.getState().jobLock) return;
    const file = event.dataTransfer.files[0];
    if (file) void open(file);
  };

  return (
    <div className="app" onDragOver={(event) => event.preventDefault()} onDrop={onDrop}>
      <input
        ref={openInput}
        type="file"
        accept="application/pdf,.pdf"
        hidden
        onChange={pick(open)}
        data-testid="open-input"
      />
      <input
        ref={reopenInput}
        type="file"
        accept="application/pdf,.pdf"
        hidden
        onChange={pick(reopen)}
        data-testid="reopen-input"
      />

      <Toolbar busy={busy} onOpenClick={() => openInput.current?.click()} />
      <Banners
        notice={notice}
        onDismissNotice={() => setNotice(null)}
        onReopen={() => reopenInput.current?.click()}
      />

      {hasPages ? (
        <div className="workspace">
          <ThumbnailStrip />
          <Viewer onReopen={() => reopenInput.current?.click()} />
        </div>
      ) : (
        <div className="empty-state">
          <p>Open a PDF or drop one anywhere in this window.</p>
          <button
            type="button"
            className="tool-button"
            disabled={busy}
            onClick={() => openInput.current?.click()}
          >
            Open PDF
          </button>
        </div>
      )}
    </div>
  );
}
