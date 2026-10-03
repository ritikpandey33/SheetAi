import { create } from 'zustand';

const NAV_KEY = 'sheetai.navCollapsed';
const NAV_HIDDEN_KEY = 'sheetai.navHidden';

const readFlag = (key: string): boolean => {
  try {
    return localStorage.getItem(key) === '1';
  } catch {
    return false;
  }
};

const writeFlag = (key: string, on: boolean) => {
  try {
    localStorage.setItem(key, on ? '1' : '0');
  } catch {
    // Storage unavailable (private mode): the toggle still works this session.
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

  /** The left navigation hidden completely, from the top bar's panel button. */
  navHidden: boolean;
  toggleNavHidden: () => void;

  /**
   * Sheet only: the grid, its toolbar and the assistant — no frame, no sheet
   * header, no findings bar. One step further than focus mode, for when the
   * data itself needs every pixel. Not persisted, for the same reason as
   * focus mode.
   */
  sheetOnly: boolean;
  setSheetOnly: (on: boolean) => void;
}

export const useUiStore = create<UiState>((set) => ({
  focusMode: false,
  setFocusMode: (on) => set({ focusMode: on }),
  toggleFocusMode: () => set((s) => ({ focusMode: !s.focusMode })),

  navCollapsed: readFlag(NAV_KEY),
  toggleNavCollapsed: () =>
    set((s) => {
      writeFlag(NAV_KEY, !s.navCollapsed);
      return { navCollapsed: !s.navCollapsed };
    }),

  navHidden: readFlag(NAV_HIDDEN_KEY),
  toggleNavHidden: () =>
    set((s) => {
      writeFlag(NAV_HIDDEN_KEY, !s.navHidden);
      return { navHidden: !s.navHidden };
    }),

  sheetOnly: false,
  setSheetOnly: (on) => set({ sheetOnly: on }),
}));
