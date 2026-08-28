import { create } from 'zustand';

interface UiState {
  /**
   * Focus mode: the projects sidebar and the top nav are hidden, leaving the
   * sheet and the chat.
   *
   * A spreadsheet is the thing people came to look at, and by default it gets
   * whatever is left after a 48px nav bar, a projects panel and a chat panel
   * have taken their share. This gives the grid the window back.
   *
   * Deliberately NOT persisted. Every other layout preference here is, but a
   * page that loads with no navigation reads as a broken app rather than a
   * chosen mode — and the cost of re-entering it is one click.
   */
  focusMode: boolean;
  setFocusMode: (on: boolean) => void;
  toggleFocusMode: () => void;
}

export const useUiStore = create<UiState>((set) => ({
  focusMode: false,
  setFocusMode: (on) => set({ focusMode: on }),
  toggleFocusMode: () => set((s) => ({ focusMode: !s.focusMode })),
}));
