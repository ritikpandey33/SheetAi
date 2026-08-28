import { useCallback, useEffect, useRef, useState } from 'react';

export type ChatMode = 'normal' | 'full' | 'hidden';

const MIN_WIDTH = 272;   // the original fixed width; below this the composer crowds
const MAX_FRACTION = 0.7; // never leave less than ~30% of the window for the grid
const STORE_KEY = 'sheetai.chat.layout';

interface Stored {
  width: number;
  mode: ChatMode;
}

const load = (): Stored => {
  try {
    const raw = localStorage.getItem(STORE_KEY);
    if (raw) {
      const v = JSON.parse(raw);
      if (typeof v?.width === 'number' && typeof v?.mode === 'string') {
        // Never restore 'hidden': a panel that comes back invisible reads as a
        // broken app, and the reopen affordance is easy to miss.
        return { width: v.width, mode: v.mode === 'full' ? 'full' : 'normal' };
      }
    }
  } catch {
    /* private mode, cleared storage — fall through to the default */
  }
  return { width: 340, mode: 'normal' };
};

/**
 * Owns how much room the chat gets: draggable width, fullscreen, hidden.
 *
 * This lives outside ChatPanel deliberately. The panel is a conversation; how
 * wide it is, is a property of the *page* — and keeping the two separate means
 * dragging the divider never re-renders the message thread.
 *
 * ChatPanel is kept MOUNTED when hidden or fullscreen. Unmounting it would drop
 * in-flight streams, the draft in the composer, and the scroll position — so
 * "hide" is a layout state, never a teardown.
 */
export const useChatLayout = () => {
  const initial = useRef(load());
  const [width, setWidth] = useState(initial.current.width);
  const [mode, setMode] = useState<ChatMode>(initial.current.mode);

  useEffect(() => {
    try {
      localStorage.setItem(STORE_KEY, JSON.stringify({ width, mode }));
    } catch {
      /* not worth surfacing — the layout just won't be remembered */
    }
  }, [width, mode]);

  const clamp = useCallback(
    (w: number) => Math.max(MIN_WIDTH, Math.min(w, Math.round(window.innerWidth * MAX_FRACTION))),
    []
  );

  // A window that shrank below the stored width would push the grid off screen.
  useEffect(() => {
    const onResize = () => setWidth((w) => clamp(w));
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, [clamp]);

  return {
    width,
    mode,
    setMode,
    setWidth: useCallback((w: number) => setWidth(clamp(w)), [clamp]),
    toggleFullscreen: useCallback(
      () => setMode((m) => (m === 'full' ? 'normal' : 'full')),
      []
    ),
    hide: useCallback(() => setMode('hidden'), []),
    show: useCallback(() => setMode('normal'), []),
  };
};

interface HandleProps {
  width: number;
  onWidth: (w: number) => void;
}

/** The drag divider between grid and chat. */
export const ChatResizeHandle = ({ width, onWidth }: HandleProps) => {
  const [dragging, setDragging] = useState(false);

  useEffect(() => {
    if (!dragging) return;
    // Width is measured from the RIGHT edge of the window, because the panel is
    // right-docked — using the handle's own offset would drift as it moves.
    const onMove = (e: MouseEvent) => onWidth(window.innerWidth - e.clientX);
    const onUp = () => setDragging(false);
    // Suppressed globally: without this, dragging over the grid selects cells
    // and the cursor flickers between col-resize and text.
    const prevCursor = document.body.style.cursor;
    const prevSelect = document.body.style.userSelect;
    document.body.style.cursor = 'col-resize';
    document.body.style.userSelect = 'none';
    window.addEventListener('mousemove', onMove);
    window.addEventListener('mouseup', onUp);
    return () => {
      window.removeEventListener('mousemove', onMove);
      window.removeEventListener('mouseup', onUp);
      document.body.style.cursor = prevCursor;
      document.body.style.userSelect = prevSelect;
    };
  }, [dragging, onWidth]);

  return (
    <div
      role="separator"
      aria-orientation="vertical"
      aria-label="Resize chat panel"
      tabIndex={0}
      onMouseDown={() => setDragging(true)}
      onDoubleClick={() => onWidth(MIN_WIDTH)}
      // Keyboard resizing, because a mouse-only control is unreachable for
      // anyone who can't drag precisely.
      onKeyDown={(e) => {
        if (e.key === 'ArrowLeft') onWidth(width + 24);
        if (e.key === 'ArrowRight') onWidth(width - 24);
      }}
      title="Drag to resize · double-click to reset"
      className={`w-1 shrink-0 cursor-col-resize transition-colors ${
        dragging ? 'bg-accent-green' : 'bg-transparent hover:bg-accent-green/40'
      }`}
    />
  );
};

/** The button that brings a hidden panel back. */
export const ChatReopenButton = ({ onClick }: { onClick: () => void }) => (
  <button
    onClick={onClick}
    title="Show AI assistant (Ctrl+/)"
    className="absolute bottom-5 right-5 z-30 flex items-center gap-1.5 bg-text-primary text-white text-[12px] font-medium pl-3 pr-3.5 py-2 rounded-full shadow-lg hover:opacity-90"
  >
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
      <path d="M21 11.5a8.38 8.38 0 0 1-.9 3.8 8.5 8.5 0 0 1-7.6 4.7 8.38 8.38 0 0 1-3.8-.9L3 21l1.9-5.7a8.38 8.38 0 0 1-.9-3.8 8.5 8.5 0 0 1 4.7-7.6 8.38 8.38 0 0 1 3.8-.9h.5a8.48 8.48 0 0 1 8 8v.5z" />
    </svg>
    Ask AI
  </button>
);
