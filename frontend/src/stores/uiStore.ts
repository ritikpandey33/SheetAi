import { create } from 'zustand';

const NAV_KEY = 'sheetai.navCollapsed';

const readNavCollapsed = (): boolean => {
  try {
    return localStorage.getItem(NAV_KEY) === '1';
  } catch {
    return false;
  }
};

interface UiState {
  /**
   * Focus mode: the navigation and the top bar are hidden, leaving the sheet
   * and the chat.
   *
   * A spreadsheet is the thing people came to look at, and by default it gets
   * whatever is left after the frame and a chat panel have taken their share.
   * This gives the grid the window back.
   *
   * Deliberately NOT persisted. A page that loads with no navigation reads as
   * a broken app rather than a chosen mode — and the cost of re-entering it is
   * one click.
   */
  focusMode: boolean;
  setFocusMode: (on: boolean) => void;
  toggleFocusMode: () => void;

  /** The left navigation shrunk to an icon strip. Remembered per browser:
   *  unlike focus mode, a narrow nav is still a working app. */
  navCollapsed: boolean;
  toggleNavCollapsed: () => void;
}

export const useUiStore = create<UiState>((set) => ({
  focusMode: false,
  setFocusMode: (on) => set({ focusMode: on }),
  toggleFocusMode: () => set((s) => ({ focusMode: !s.focusMode })),

  navCollapsed: readNavCollapsed(),
  toggleNavCollapsed: () =>
    set((s) => {
      const next = !s.navCollapsed;
      try {
        localStorage.setItem(NAV_KEY, next ? '1' : '0');
      } catch {
        // Storage unavailable (private mode): the toggle still works this session.
      }
      return { navCollapsed: next };
    }),
}));
