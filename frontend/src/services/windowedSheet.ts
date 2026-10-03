/**
 * windowedSheet.ts — the client half of the windowed renderer.
 *
 * Univer declares the FULL row count (so the scrollbar is real for all 100k
 * rows) but only ever holds a ~2k-row band of cellData. This module keeps that
 * band in sync with the viewport by pulling ranges from
 * `GET /api/sheets/{id}/rows`.
 *
 * The write strategy is what makes it feel instant (proven in the /bench-windowed
 * spike): rewriting the whole 2k band per swap cost ~1.3s even with data already
 * in hand, because Univer's setValues dominates. So:
 *
 *   SYNCHRONOUS  — write only the ~50 rows about to be visible.
 *   BACKGROUND   — fill the rest of the band and evict what left, in chunks
 *                  that yield to the browser.
 *
 * Rows are addressed by `__rowid`, which the server assigns at ingest and never
 * renumbers — so a row keeps its identity across sorts, filters and re-reads.
 */
import type { Univer } from '@univerjs/core';
import { getFacade, parseRange, groupContiguous, matchesCondition } from './univerAdapter';
import api from './api';

export type SheetRow = (string | number | null)[];

export interface WindowPayload {
  columns: string[];
  rows: SheetRow[];
  rowids: number[];
  start: number;
  count: number;
  total_rows: number;
}

const VISIBLE = 50;    // rows written synchronously — what the eye needs now
const BUFFER = 2000;   // rows kept resident around the viewport
const CHUNK = 400;     // background fill chunk (rows per tick)
const EDIT_DEBOUNCE = 700;  // ms of quiet before manual edits are flushed

/** One manual cell edit, addressed by the row's stable `__rowid`. */
export interface CellEdit {
  rowid: number;
  column: string;   // display header, resolved server-side via _find_col
  value: string;
}

/** A manual edit the controller could not turn into a delta, and why. */
export interface RejectedEdit {
  row: number;      // Univer row index
  col: number;
  reason: string;
}

/** A presentation rule stored on the sheet and re-applied on every paint. */
export interface FormatRule {
  action: string;
  params: Record<string, any>;
}

export interface EditCapture {
  /** Data-cell edits, ready to POST as `set_cells_by_rowid`. */
  edits: CellEdit[];
  /** Header-row edits, each a `rename_header` action. */
  headerEdits: Array<{ index: number; value: string }>;
  /** Edits that could not be mapped — surfaced, never silently dropped. */
  rejected: RejectedEdit[];
}

export async function fetchRows(
  sheetId: string,
  start: number,
  count: number
): Promise<WindowPayload> {
  const { data } = await api.get(`/api/sheets/${sheetId}/rows`, {
    params: { start, count },
  });
  return data as WindowPayload;
}

/**
 * Univer snapshot with the full row count DECLARED but only the header plus a
 * first window POPULATED. Declaring rowCount is what sizes the scrollbar;
 * populating cellData is what costs time — keeping them separate is the whole
 * trick.
 */
/**
 * The cell TYPE TAG for a value from the base file.
 *
 * Every paint path must use this. Univer infers a type when `t` is missing —
 * it read the string "2.0" as the number 2 — so an untagged repaint silently
 * disagreed with the tagged initial load: the same column rendered left-aligned
 * on load and right-aligned after any refresh, and a write that genuinely
 * changed "2" to "2.0" looked identical to its own undo.
 *
 * The base file is all-VARCHAR, so values arrive as strings and are tagged as
 * text. Typing is a READ-TIME interpretation (the `sheet` view), never a
 * property of what is stored. See the "explicit cell type tags" scar.
 */
function cellTag(v: unknown): 1 | 2 {
  return typeof v === 'number' ? 2 : 1;
}


export function buildBaseSnapshot(
  name: string,
  columns: string[],
  totalRows: number,
  first: WindowPayload
): any {
  const sheetId = 'base-sheet';
  const cellData: Record<string, any> = {};

  cellData['0'] = {};
  columns.forEach((h, c) => {
    cellData['0'][String(c)] = { v: h, t: 1 };
  });

  // Key by DISPLAY POSITION, not __rowid: after deletes, __rowid has gaps, so
  // the first window's rows are ordinals 0..N and must land at Univer rows
  // 1..N+1 (row 0 is the header) — contiguous, no gaps.
  first.rows.forEach((row, i) => {
    const o: Record<string, any> = {};
    row.forEach((v, c) => {
      if (v === null || v === '') return;
      o[String(c)] = { v, t: cellTag(v) };
    });
    cellData[String(i + 1)] = o;
  });

  return {
    id: `base-wb-${sheetId}`,
    name,
    sheetOrder: [sheetId],
    sheets: {
      [sheetId]: {
        id: sheetId,
        name: name || 'Sheet1',
        cellData,
        rowCount: totalRows + 1,          // ← scrollbar spans the whole sheet
        columnCount: Math.max(columns.length + 3, 26),
      },
    },
  };
}

/**
 * Keeps the loaded band aligned with the viewport. One per mounted sheet.
 */
export class WindowedSheetController {
  private univer: Univer;
  private sheetId: string;
  private totalRows: number;
  private colCount: number;
  /** Current display headers, index-aligned with grid columns. */
  private columns: string[];
  /** Contiguous band currently written into cellData: [start, end) */
  private loaded: { start: number; end: number };
  /**
   * Univer row index → that row's `__rowid`. This is the whole point of keeping
   * the rowids the window endpoint already returns: a manual edit lands at a
   * DISPLAY position, but a delta must name a stable row identity. Without this
   * map an edit is unaddressable.
   */
  private rowidAt = new Map<number, number>();
  private disposer: (() => void) | null = null;
  private editDisposer: (() => void) | null = null;
  /** Set by attachEditCapture — forces the edit debounce open. */
  private forceFlush: (() => Promise<void>) | null = null;
  /** Presentation rules, re-applied to every band this paints. */
  private formatRules: FormatRule[] = [];
  private fillTimer: ReturnType<typeof setTimeout> | null = null;
  private clearQueue: Array<[number, number]> = [];
  private busy = false;
  private disposed = false;
  // Last viewport top row, so an in-place refresh reloads around where the user is.
  private lastTopRow = 1;
  /**
   * Depth counter for OUR OWN writes. Every setValues below emits the same
   * `sheet.mutation.set-range-values` a user keystroke does — including the
   * eviction pass, which blanks ~2000 rows. Persisting those as edits would
   * wipe the dataset on scroll, so controller writes are muted at the source.
   */
  private muted = 0;
  /** Manual edits queued or in flight — drives the unsaved-changes guard. */
  private pendingEdits = 0;

  constructor(
    univer: Univer,
    sheetId: string,
    totalRows: number,
    colCount: number,
    columns: string[],
    initial: { start: number; end: number; rowids: number[] }
  ) {
    this.univer = univer;
    this.sheetId = sheetId;
    this.totalRows = totalRows;
    this.colCount = colCount;
    this.columns = [...columns];
    this.loaded = { start: initial.start, end: initial.end };
    // Seed from the first window, which the initial snapshot already painted.
    initial.rowids.forEach((id, i) => this.rowidAt.set(initial.start + i, id));
  }

  /**
   * Run a grid write with the edit listener muted. Univer can emit the mutation
   * after setValues returns, so the mute is released on the next macrotask
   * rather than immediately — erring toward dropping a keystroke that raced a
   * background fill, never toward persisting a repaint as a user edit.
   */
  private mute<T>(fn: () => T): T {
    this.muted++;
    try {
      return fn();
    } finally {
      setTimeout(() => { this.muted = Math.max(0, this.muted - 1); }, 0);
    }
  }

  private sheet() {
    return getFacade(this.univer).getActiveWorkbook()?.getActiveSheet();
  }

  private writeRows(startRow: number, rows: SheetRow[], rowids?: number[]) {
    if (!rows.length) return;
    // Tagged, exactly like the initial snapshot. Passing bare strings here let
    // Univer re-infer the type on every refresh — see cellTag().
    const values = rows.map((r) => {
      const out: any[] = new Array(this.colCount).fill(null).map(() => ({ v: '', t: 1 }));
      r.forEach((v, i) => {
        if (i < this.colCount) {
          const val = v === null ? '' : v;
          out[i] = { v: val, t: cellTag(val) };
        }
      });
      return out;
    });
    this.mute(() =>
      this.sheet()?.getRange(startRow, 0, values.length, this.colCount)?.setValues(values as any)
    );
    // Keep identity in step with the paint: these rows are now addressable.
    rowids?.forEach((id, i) => this.rowidAt.set(startRow + i, id));
    // Formatting is derived, not stored per cell — so it is re-applied every
    // time a band is painted. Without this a highlight vanishes on scroll.
    //
    // `rows` is passed through rather than read back: we just wrote these
    // values, so calling getValue() per row would be 400 round-trips into
    // Univer to learn what we already know.
    this.applyFormats(startRow, rows);
  }

  private clearRows(a: number, b: number) {
    if (b <= a) return;
    // Tagged like every other paint path — an untagged cell is one Univer
    // gets to reinterpret later.
    const empty = Array.from({ length: b - a }, () =>
      new Array(this.colCount).fill(null).map(() => ({ v: '', t: 1 })));
    this.mute(() =>
      this.sheet()?.getRange(a, 0, b - a, this.colCount)?.setValues(empty as any)
    );
    // An evicted row is no longer on screen and no longer addressable — drop it
    // so a stale mapping can never send an edit against the wrong row.
    for (let r = a; r < b; r++) this.rowidAt.delete(r);
  }

  /**
   * Clear [a, b) EXCEPT any part of it that is currently painted.
   *
   * The clear queue is drained in the background, so by the time an entry is
   * processed the viewport may have been repainted into the middle of it —
   * which is exactly what `refresh()` does. Clearing blindly would blank rows
   * that were just correctly drawn and leave a hole nothing refills.
   */
  private clearOutsideLoaded(a: number, b: number) {
    if (b <= a) return;
    const { start, end } = this.loaded;
    if (end <= start || b <= start || a >= end) {
      this.clearRows(a, b);   // no overlap with what's on screen
      return;
    }
    if (a < start) this.clearRows(a, start);
    if (b > end) this.clearRows(end, b);
  }

  /** Rewrite the header row (row 0), blanking any trailing cells so a dropped
   *  column's old header disappears. */
  private writeHeader(cols: string[]) {
    const width = Math.max(cols.length, this.colCount);
    // Headers are ALWAYS text, even when they look numeric — a column called
    // "2024" must not right-align as a number.
    const rowVals: any[] = new Array(width).fill(null).map(() => ({ v: '', t: 1 }));
    cols.forEach((h, i) => { rowVals[i] = { v: h, t: 1 }; });
    this.mute(() =>
      this.sheet()?.getRange(0, 0, 1, width)?.setValues([rowVals] as any)
    );
    this.columns = [...cols];
    this.applyHeaderFormats(rowVals, width);
  }

  /**
   * `format_cells` rules that cover row 1 (the header). The header is not
   * part of any painted band — bands start at row 2 — so applyFormats never
   * reaches it, and "make the header blue" was stored, reported as applied,
   * and never shown (2026-10-03). Highlight rules are deliberately NOT applied
   * here: they test data values, and a header like "Region" is not one.
   */
  private applyHeaderFormats(rowVals: any[], width: number) {
    const sheet = this.sheet();
    if (!sheet) return;
    const rules = this.formatRules.filter(
      (r) => r.action === 'format_cells' && parseRange(String(r.params?.range ?? '')).startRow === 0
    );
    if (!rules.length) return;
    this.mute(() => {
      for (const rule of rules) {
        try {
          const r = parseRange(String(rule.params?.range ?? ''));
          const rng: any = sheet.getRange(0, r.startCol, 1, r.endCol - r.startCol + 1);
          const p = rule.params ?? {};
          if (p.bold !== undefined) rng?.setFontWeight?.(p.bold ? 'bold' : 'normal');
          if (p.italic !== undefined) rng?.setFontStyle?.(p.italic ? 'italic' : 'normal');
          if (p.background_color) rng?.setBackgroundColor?.(p.background_color);
          if (p.font_color) rng?.setFontColor?.(p.font_color);
          if (p.font_size) rng?.setFontSize?.(Number(p.font_size));
        } catch { /* one bad rule must not stop the rest */ }
      }
      // Styling drops the cell's `t` tag (see retag); headers must stay text.
      sheet.getRange(0, 0, 1, width)?.setValues([rowVals] as any);
    });
  }

  /**
   * Refresh the grid IN PLACE after an edit — never remounts Univer. Writes the
   * ~50 visible rows (and updated header) synchronously; the old band is cleared
   * and the buffer refilled in the background. Handles column drops/renames
   * (header + width change) and row count changes (delete/append).
   */
  async refresh(): Promise<void> {
    if (this.disposed) return;
    // Cheap probe: current columns + total (reflects the just-applied delta).
    let meta: WindowPayload;
    try {
      meta = await fetchRows(this.sheetId, 0, 1);
    } catch (e) {
      console.error('[windowedSheet] refresh probe failed:', e);
      return;
    }
    if (this.disposed) return;

    this.writeHeader(meta.columns);
    this.totalRows = meta.total_rows;
    this.colCount = Math.max(meta.columns.length + 3, 26);

    // Queue the previously-loaded band for background clearing, forget it, and
    // repaint the visible slice now — so a simple edit feels instant.
    this.clearQueue.push([this.loaded.start, this.loaded.end]);
    this.loaded = { start: 0, end: 0 };
    // Every position→rowid mapping is now suspect: a delete shifts every row
    // below it up. Rebuild from the repaint rather than trusting stale entries.
    this.rowidAt.clear();
    await this.ensureVisible(this.lastTopRow);
  }

  /** Move the viewport (used for programmatic jumps, not user scrolling). */
  scrollTo(topRow: number) {
    try {
      (getFacade(this.univer) as any).executeCommand('sheet.command.scroll-view', {
        sheetViewStartRow: topRow,
        sheetViewStartColumn: 0,
        offsetX: 0,
        offsetY: 0,
      });
    } catch {
      /* scroll is best-effort; the data is already correct */
    }
  }

  /**
   * Guarantee the band around `topRow` is on screen. Fetches only what is
   * missing, writes the visible slice first, then fills the buffer behind it.
   */
  async ensureVisible(topRow: number): Promise<void> {
    if (this.disposed || this.busy) return;
    const vs = Math.max(1, topRow - 5);
    const ve = Math.min(this.totalRows + 1, topRow + VISIBLE);
    if (ve <= vs) return;

    const { start, end } = this.loaded;
    const inside = vs >= start && ve <= end;
    if (inside) return; // already painted — nothing to do

    this.busy = true;
    try {
      if (vs >= end || ve <= start) {
        // Disjoint (a jump / scrollbar slam): fetch just the visible slice and
        // paint it now. The old band is queued for background clearing rather
        // than cleared here, so the user waits on ~50 rows, not ~2000.
        const w = await fetchRows(this.sheetId, vs - 1, ve - vs);
        if (this.disposed) return;
        this.clearQueue.push([start, end]);
        this.writeRows(vs, w.rows, w.rowids);
        this.loaded = { start: vs, end: vs + w.rows.length };
      } else {
        // Overlapping (ordinary scroll): fetch only the newly exposed edge.
        if (vs < start) {
          const w = await fetchRows(this.sheetId, vs - 1, start - vs);
          if (this.disposed) return;
          this.writeRows(vs, w.rows, w.rowids);
          this.loaded.start = vs;
        }
        if (ve > end) {
          const w = await fetchRows(this.sheetId, end - 1, ve - end);
          if (this.disposed) return;
          this.writeRows(end, w.rows, w.rowids);
          this.loaded.end = end + w.rows.length;
        }
      }
    } catch (e) {
      console.error('[windowedSheet] window fetch failed:', e);
    } finally {
      this.busy = false;
    }

    this.scheduleFill(topRow);
  }

  /** Extend the resident band toward BUFFER around `center`, and evict beyond it. */
  private scheduleFill(center: number) {
    if (this.fillTimer) clearTimeout(this.fillTimer);
    const targetStart = Math.max(1, center - Math.floor(BUFFER / 2));
    const targetEnd = Math.min(this.totalRows + 1, center + Math.floor(BUFFER / 2));

    const step = async () => {
      if (this.disposed || this.busy) return;

      if (this.clearQueue.length) {
        const [a, b] = this.clearQueue.shift()!;
        this.clearOutsideLoaded(a, b);
        this.fillTimer = setTimeout(step, 0);
        return;
      }
      if (this.loaded.end < targetEnd) {
        const to = Math.min(targetEnd, this.loaded.end + CHUNK);
        try {
          const w = await fetchRows(this.sheetId, this.loaded.end - 1, to - this.loaded.end);
          if (this.disposed) return;
          this.writeRows(this.loaded.end, w.rows, w.rowids);
          this.loaded.end += w.rows.length;
        } catch { /* buffer fill is best-effort */ }
        this.fillTimer = setTimeout(step, 0);
        return;
      }
      if (this.loaded.start > targetStart) {
        const from = Math.max(targetStart, this.loaded.start - CHUNK);
        try {
          const w = await fetchRows(this.sheetId, from - 1, this.loaded.start - from);
          if (this.disposed) return;
          this.writeRows(from, w.rows, w.rowids);
          this.loaded.start = from;
        } catch { /* buffer fill is best-effort */ }
        this.fillTimer = setTimeout(step, 0);
        return;
      }
      // Evict anything outside the target band so memory stays O(BUFFER).
      if (this.loaded.start < targetStart) {
        this.clearRows(this.loaded.start, targetStart);
        this.loaded.start = targetStart;
      }
      if (this.loaded.end > targetEnd) {
        this.clearRows(targetEnd, this.loaded.end);
        this.loaded.end = targetEnd;
      }
      this.fillTimer = null;
    };

    this.fillTimer = setTimeout(step, 0);
  }

  /** Follow the viewport. Univer emits scroll as a command carrying the top row. */
  attach() {
    const facade: any = getFacade(this.univer);
    let debounce: ReturnType<typeof setTimeout> | null = null;

    const disposable = facade.onCommandExecuted?.((command: any) => {
      const id: string = command?.id ?? '';
      if (!/scroll/i.test(id)) return;
      const p = command?.params ?? {};
      const topRow: number | undefined = p.sheetViewStartRow ?? p.startRow ?? p.row;
      if (typeof topRow !== 'number') return;
      this.lastTopRow = Math.max(1, topRow);
      if (debounce) clearTimeout(debounce);
      debounce = setTimeout(() => this.ensureVisible(topRow), 40);
    });

    this.disposer = () => {
      if (debounce) clearTimeout(debounce);
      try { disposable?.dispose?.(); } catch { /* already disposed */ }
    };
  }

  /**
   * Capture MANUAL cell edits (typing, paste, fill-drag) and hand them to
   * `onFlush` as deltas-in-waiting. Edits are coalesced per cell and debounced,
   * so holding a key or pasting a block produces one write, not one per cell.
   *
   * `onFlush` should persist them and resolve true on success; on false the
   * batch is re-queued so a failed save is never the last word.
   */
  attachEditCapture(onFlush: (capture: EditCapture) => Promise<boolean>) {
    const facade: any = getFacade(this.univer);
    // Keyed "row:col" so repeated edits to one cell collapse to the last value.
    let pending = new Map<string, { row: number; col: number; value: string }>();
    let timer: ReturnType<typeof setTimeout> | null = null;

    const flush = async () => {
      timer = null;
      if (!pending.size || this.disposed) return;
      const batch = pending;
      pending = new Map();
      this.pendingEdits = batch.size;  // in flight — still unsaved

      const edits: CellEdit[] = [];
      const headerEdits: Array<{ index: number; value: string }> = [];
      const rejected: RejectedEdit[] = [];

      for (const { row, col, value } of batch.values()) {
        if (row === 0) {
          headerEdits.push({ index: col, value });
          continue;
        }
        const rowid = this.rowidAt.get(row);
        if (rowid === undefined) {
          // Below the last data row, or in a band evicted before the flush.
          rejected.push({ row, col, reason: 'row is not part of the dataset' });
          continue;
        }
        const column = this.columns[col];
        if (column === undefined) {
          rejected.push({ row, col, reason: 'no column at this position' });
          continue;
        }
        edits.push({ rowid, column, value });
      }

      const ok = await onFlush({ edits, headerEdits, rejected });
      if (!ok) {
        // Re-queue ahead of anything typed since, so newer edits still win.
        for (const [k, v] of batch) if (!pending.has(k)) pending.set(k, v);
        if (!timer) timer = setTimeout(flush, EDIT_DEBOUNCE * 4);
      }
      this.pendingEdits = pending.size;
    };

    // Chat must read CURRENT data, so a send has to be able to force the
    // debounce open rather than racing it.
    this.forceFlush = async () => {
      if (timer) { clearTimeout(timer); timer = null; }
      await flush();
    };

    const disposable = facade.onCommandExecuted?.((command: any) => {
      if (command?.id !== 'sheet.mutation.set-range-values') return;
      if (this.muted > 0) return;  // our own repaint, not a user edit
      const cellValue = command?.params?.cellValue;
      if (!cellValue || typeof cellValue !== 'object') return;

      for (const rowKey of Object.keys(cellValue)) {
        const row = Number(rowKey);
        const cols = cellValue[rowKey];
        if (!cols || typeof cols !== 'object') continue;
        for (const colKey of Object.keys(cols)) {
          const col = Number(colKey);
          const cell = cols[colKey];
          // null/undefined means the cell was cleared → empty string, not a skip.
          const raw = cell == null ? '' : cell.v;
          pending.set(`${row}:${col}`, {
            row,
            col,
            value: raw == null ? '' : String(raw),
          });
        }
      }

      this.pendingEdits = pending.size;
      if (timer) clearTimeout(timer);
      timer = setTimeout(flush, EDIT_DEBOUNCE);
    });

    if (!disposable) {
      console.warn('[windowedSheet] onCommandExecuted unavailable — manual edits will NOT persist');
      return;
    }
    this.editDisposer = () => {
      if (timer) clearTimeout(timer);
      try { disposable.dispose?.(); } catch { /* already disposed */ }
    };
  }

  /**
   * Replace the sheet's formatting rules and repaint what is on screen.
   *
   * Rules, not cells. The grid only ever holds a ~50 row band, so a stored
   * per-cell format would be wrong for every row not currently painted, and
   * would disappear the moment the band moved. A rule is re-evaluated against
   * whatever rows are on screen — which is also why a highlight can cover a
   * 100k-row sheet for a few bytes of storage.
   */
  setFormatRules(rules: FormatRule[]) {
    const had = this.formatRules.length;
    this.formatRules = Array.isArray(rules) ? rules : [];
    this.applyStaticFormats();
    // Repaint so the change shows now rather than on the next scroll. Done by
    // refetching rather than styling in place: this method has no row values in
    // hand, and repainting routes through writeRows, which applies the rules on
    // exactly the same code path a scroll does. One path, so the two cannot
    // drift apart.
    if (this.formatRules.length || had) void this.refresh();
  }

  /** Sheet-level rules (frozen panes, merges) — applied once, not per band. */
  private applyStaticFormats() {
    const sheet = this.sheet();
    if (!sheet) return;
    for (const rule of this.formatRules) {
      try {
        if (rule.action === 'freeze_row') {
          const n = Number(rule.params?.count ?? 1);
          // +1: row 0 is the header, so "freeze 1 row" means header + 1.
          (sheet as any).setFrozenRows?.(n > 0 ? n : 0);
        } else if (rule.action === 'merge_cells') {
          const r = parseRange(String(rule.params?.range ?? ''));
          (sheet.getRange(r.startRow, r.startCol,
            r.endRow - r.startRow + 1, r.endCol - r.startCol + 1) as any)?.merge?.();
        }
      } catch { /* a rule that cannot apply must not break the paint */ }
    }
  }

  /**
   * Apply the row-dependent rules to a freshly painted band.
   *
   * Called from writeRows: every repaint re-derives the formatting, which is
   * what makes it survive scrolling. Highlights are evaluated against the
   * values just painted — no extra query.
   */
  private applyFormats(startRow: number, rows: SheetRow[]) {
    if (!this.formatRules.length || !rows.length) return;
    const sheet = this.sheet();
    if (!sheet) return;
    const endRow = startRow + rows.length - 1;

    // MUTED, like every other controller write. Styling emits its own mutation,
    // and an unmuted one would be captured by attachEditCapture as a user edit
    // — the controller would then try to persist a highlight as cell DATA. Same
    // reason the eviction pass is muted: our writes must never look like typing.
    this.mute(() => {
    for (const rule of this.formatRules) {
      try {
        if (rule.action === 'highlight_rows_where') {
          const { column, operator, value, color } = rule.params ?? {};
          const col = this.columns.findIndex(
            (c) => c.toLowerCase() === String(column).toLowerCase()
          );
          if (col === -1) continue;
          // Evaluated against the values just painted — no read-back.
          const hits: number[] = [];
          rows.forEach((row, i) => {
            if (matchesCondition(row[col], String(operator), value)) {
              hits.push(startRow + i);
            }
          });
          // One rectangle per contiguous run, not one per cell: a 500-row
          // highlight is a handful of commands instead of thousands.
          //
          // setBackgroundColor replaces the cell's STYLE, which discards the
          // `t` type tag written moments earlier — highlighted rows then
          // right-align while their neighbours do not, and per the type-tag
          // scar an untagged cell also breaks Univer's sort comparator. So the
          // tag is re-applied to the same run straight after.
          for (const run of groupContiguous(hits)) {
            const rng: any = sheet.getRange(run.start, 0, run.count, this.colCount);
            rng?.setBackgroundColor?.(color || '#FFEB3B');
            this.retag(run.start, run.count, rows, startRow);
          }
        } else if (rule.action === 'format_cells') {
          const r = parseRange(String(rule.params?.range ?? ''));
          // Only the part of the rule that overlaps what was just painted.
          const from = Math.max(r.startRow, startRow);
          const to = Math.min(r.endRow, endRow);
          if (to < from) continue;
          const rng: any = sheet.getRange(
            from, r.startCol, to - from + 1, r.endCol - r.startCol + 1
          );
          const p = rule.params ?? {};
          if (p.bold !== undefined) rng?.setFontWeight?.(p.bold ? 'bold' : 'normal');
          if (p.italic !== undefined) rng?.setFontStyle?.(p.italic ? 'italic' : 'normal');
          if (p.background_color) rng?.setBackgroundColor?.(p.background_color);
          if (p.font_color) rng?.setFontColor?.(p.font_color);
          if (p.font_size) rng?.setFontSize?.(Number(p.font_size));
        }
      } catch { /* one bad rule must not stop the rest, or the paint */ }
    }
    });
  }

  /**
   * Re-write the type tags for a run of rows after a style change.
   *
   * Styling a range in Univer replaces the cell object's style and takes the
   * `t` tag with it. Every value here is text (the base file is all-VARCHAR),
   * so an untagged cell gets re-inferred as a number: it right-aligns, and the
   * sort comparator stops treating it as a string. Cheap to put back — we
   * already hold the values.
   */
  private retag(runStart: number, runCount: number, rows: SheetRow[], bandStart: number) {
    const values = [];
    for (let i = 0; i < runCount; i++) {
      const row = rows[runStart - bandStart + i] ?? [];
      const out: any[] = new Array(this.colCount).fill(null).map(() => ({ v: '', t: 1 }));
      row.forEach((v, c) => {
        if (c < this.colCount) {
          const val = v === null ? '' : v;
          out[c] = { v: val, t: cellTag(val) };
        }
      });
      values.push(out);
    }
    this.sheet()?.getRange(runStart, 0, runCount, this.colCount)?.setValues(values as any);
  }

  /** True if edits are queued or in flight — used to warn before navigating away. */
  hasPendingEdits(): boolean {
    return this.pendingEdits > 0;
  }

  /**
   * Write any debounced manual edits NOW and wait for them.
   *
   * Called before a chat message is sent: run_sql reads the server's committed
   * state, so an edit still sitting in the 700 ms debounce would be invisible
   * to the AI and it would answer from stale data.
   */
  async flushPendingEdits(): Promise<void> {
    await this.forceFlush?.();
  }

  dispose() {
    this.disposed = true;
    if (this.fillTimer) clearTimeout(this.fillTimer);
    this.disposer?.();
    this.disposer = null;
    this.editDisposer?.();
    this.editDisposer = null;
  }
}
