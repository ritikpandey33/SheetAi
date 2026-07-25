/**
 * univerAdapter.ts — Protection layer around Univer APIs.
 * Uses the FUniver Facade API for reliable programmatic access.
 * No component ever touches Univer directly. All Univer calls go through here.
 */
import { FUniver } from '@univerjs/core/facade';
import type { Univer } from '@univerjs/core';

let facadeInstance: ReturnType<typeof FUniver.newAPI> | null = null;

/**
 * Get or create the FUniver facade for the given Univer instance.
 */
export function getFacade(univer: Univer) {
  if (!facadeInstance) {
    facadeInstance = FUniver.newAPI(univer);
  }
  return facadeInstance;
}

/**
 * Reset the facade instance (call when Univer is disposed).
 */
export function resetFacade() {
  facadeInstance = null;
}

/**
 * Subscribe to sheet DATA mutations (manual typing, toolbar formatting,
 * AI-driven edits, undo/redo — anything that changes cell content or style).
 * This is the hook that makes MANUAL edits autosave — previously only
 * AI actions triggered a save and typed edits were lost on refresh.
 * Returns a disposer; call it when the Univer instance is torn down.
 */
export function onSheetMutation(univer: Univer, callback: () => void): () => void {
  try {
    const facade = getFacade(univer);
    const disposable = (facade as any).onCommandExecuted?.((command: any) => {
      // Only sheet data/style mutations — ignore selection/render/UI operations
      if (typeof command?.id === 'string' && command.id.startsWith('sheet.mutation.')) {
        callback();
      }
    });
    if (!disposable) {
      console.warn('[univerAdapter] onCommandExecuted unavailable — manual-edit autosave disabled');
      return () => {};
    }
    return () => {
      try { disposable.dispose?.(); } catch { /* already disposed */ }
    };
  } catch (e) {
    console.error('[univerAdapter] Failed to attach mutation listener:', e);
    return () => {};
  }
}

// Helper: convert column letter to 0-based index (A=0, B=1, ..., Z=25, AA=26)
function colLetterToIndex(col: string): number {
  let result = 0;
  for (let i = 0; i < col.length; i++) {
    result = result * 26 + (col.charCodeAt(i) - 64);
  }
  return result - 1;
}

// Helper: parse cell reference like "A1" to { row, col }
function parseCellRef(ref: string): { row: number; col: number } {
  const match = ref.match(/^([A-Z]+)(\d+)$/i);
  if (!match) throw new Error(`Invalid cell reference: ${ref}`);
  return {
    col: colLetterToIndex(match[1].toUpperCase()),
    row: parseInt(match[2], 10) - 1,
  };
}

// Helper: parse range like "A1:C3"
function parseRange(range: string) {
  const [start, end] = range.split(':');
  const s = parseCellRef(start);
  const e = end ? parseCellRef(end) : s;
  return {
    startRow: s.row,
    startCol: s.col,
    endRow: e.row,
    endCol: e.col,
  };
}

/**
 * Get a workbook snapshot for saving to DB.
 */
export function getWorkbookSnapshot(univer: Univer): any {
  try {
    const facade = getFacade(univer);
    const workbook = facade.getActiveWorkbook();
    if (!workbook) return null;
    return workbook.save();
  } catch (e) {
    console.error('[univerAdapter] Failed to get snapshot:', e);
    return null;
  }
}

export interface SheetAIContext {
  headers: string[];
  sample_rows: string[][];
  // True extent of the data — the sample is only a format/type hint. The
  // backend's read_range/aggregate tools handle actual data questions.
  total_rows: number;
  total_cols: number;
  sheet_name: string;
  // 1-based sheet row where the column headers live. Usually 1, but real
  // exports sometimes carry junk above the header (e.g. a lone revision
  // tag in A1) — assuming row 1 breaks both reads and actions.
  header_row: number;
  // Ambient data-quality perception: columns whose values are inconsistently
  // typed (real numbers mixed with text, or numbers stored as text). The AI
  // is told to inspect these before sorting/filtering on them.
  mixed_type_columns: string[];
}

const EMPTY_CONTEXT: SheetAIContext = {
  headers: [],
  sample_rows: [],
  total_rows: 0,
  total_cols: 0,
  sheet_name: '',
  header_row: 1,
  mixed_type_columns: [],
};

const NUMERIC_TEXT_RE = /^-?(?:0|[1-9]\d*)(?:\.\d+)?$/;

/**
 * Locate the header row: the EARLIEST of the first 5 rows that is "dense
 * enough" — count ≥ max(2, 50% of the densest early row). Rules:
 *  - Data rows below the header can never win: selection is first-qualifying,
 *    and the header qualifies before anything under it is considered.
 *  - A 1-cell row (like a lone "1.24" revision tag) can only be the header
 *    if the whole table is single-column.
 *  - Normal sheets (row 1 is the header) keep row 1 — the heuristic only
 *    activates when row 1 is degenerate.
 * Mirrored in backend app/ai/sheet_tools.py::detect_header_row — keep in sync.
 */
export function detectHeaderRow(cellData: Record<string, any>): number {
  const counts: number[] = [];
  for (let r = 0; r < 5; r++) {
    const row = cellData[String(r)];
    let n = 0;
    if (row) {
      for (const k of Object.keys(row)) {
        const cell = row[k];
        const v = cell?.v ?? cell?.f;
        if (v !== null && v !== undefined && String(v).trim() !== '') n++;
      }
    }
    counts.push(n);
  }
  const maxCount = Math.max(...counts);
  if (maxCount <= 0) return 0;
  if (maxCount === 1) {
    const first = counts.findIndex((c) => c === 1);
    return first === -1 ? 0 : first;
  }
  const threshold = Math.max(2, Math.ceil(maxCount * 0.5));
  const idx = counts.findIndex((c) => c >= threshold);
  return idx === -1 ? 0 : idx;
}

/**
 * Get cell data for sending context to GPT.
 * Reads from workbook.save() snapshot JSON — the ground truth for cell data.
 * Does NOT rely on getRange().getValue() which can be unreliable on loaded snapshots.
 */
export function getSheetContext(univer: Univer): SheetAIContext {
  try {
    const facade = getFacade(univer);
    const workbook = facade.getActiveWorkbook();
    if (!workbook) return { ...EMPTY_CONTEXT };

    // Use save() — same source as autosave, guaranteed to have current state
    const snapshot = workbook.save();
    if (!snapshot) return { ...EMPTY_CONTEXT };

    // Get active sheet id
    const activeSheet = workbook.getActiveSheet();
    const activeSheetId = activeSheet?.getSheetId?.() ?? snapshot.sheetOrder?.[0];
    if (!activeSheetId) return { ...EMPTY_CONTEXT };

    const sheetData = snapshot.sheets?.[activeSheetId];
    if (!sheetData) return { ...EMPTY_CONTEXT };
    const sheetName = String(sheetData.name ?? activeSheet?.getSheetName?.() ?? '');

    // Snapshot JSON keys rows/cols as strings; type accordingly
    const cellData: Record<string, any> = sheetData.cellData ?? {};

    // Helper to get cell value from snapshot
    const getCellValue = (row: number, col: number): string => {
      const rowData = cellData[String(row)];
      if (!rowData) return '';
      const cell = rowData[String(col)];
      if (!cell) return '';
      // Univer cell: { v: rawValue, f: formula, ... }
      const val = cell.v ?? cell.f ?? '';
      return val !== null && val !== undefined ? String(val).trim() : '';
    };

    // Detect the header row — NOT assumed to be row 1 (real exports carry
    // junk rows above the header; that assumption broke reads AND actions)
    const headerRowIdx = detectHeaderRow(cellData);

    // Find max column by scanning the DETECTED header row
    const headerRowData = cellData[String(headerRowIdx)] ?? {};
    let scanCols = 0;
    for (const ck of Object.keys(headerRowData)) {
      const c = parseInt(ck, 10);
      if (!isNaN(c) && c + 1 > scanCols) scanCols = c + 1;
    }
    let lastHeaderCol = -1;
    for (let c = 0; c < scanCols; c++) {
      if (getCellValue(headerRowIdx, c) !== '') lastHeaderCol = c;
    }

    // True data extent — total_rows = rows BELOW the header row
    const { maxRow, maxCol } = getDataExtent(cellData);
    const total_rows = Math.max(maxRow - headerRowIdx, 0);
    const total_cols = maxCol + 1;
    const header_row = headerRowIdx + 1; // 1-based for the prompt

    if (lastHeaderCol === -1) {
      return { ...EMPTY_CONTEXT, total_rows, total_cols, sheet_name: sheetName, header_row };
    }

    // Build headers array (includes empty strings for gap columns)
    const headers: string[] = [];
    for (let c = 0; c <= lastHeaderCol; c++) {
      headers.push(getCellValue(headerRowIdx, c));
    }

    // Sample rows: first 5 rows BELOW the header — FORMAT/TYPE hint only
    const sample_rows: string[][] = [];
    for (let r = headerRowIdx + 1; r <= headerRowIdx + 5; r++) {
      const rowData: string[] = [];
      for (let c = 0; c <= lastHeaderCol; c++) {
        rowData.push(getCellValue(r, c));
      }
      if (rowData.some((v) => v !== '')) {
        sample_rows.push(rowData);
      }
    }

    // Per-column type tally (same pass cost as the extent walk): flag columns
    // that mix real numbers with text, or store numbers as text — the exact
    // shape that silently breaks sorting and filtering.
    const numTyped = new Array(lastHeaderCol + 1).fill(0);
    const strNumeric = new Array(lastHeaderCol + 1).fill(0);
    const strOther = new Array(lastHeaderCol + 1).fill(0);
    for (const rk of Object.keys(cellData)) {
      const r = parseInt(rk, 10);
      if (isNaN(r) || r <= headerRowIdx) continue;
      const row = cellData[rk];
      for (const ck of Object.keys(row)) {
        const c = parseInt(ck, 10);
        if (isNaN(c) || c > lastHeaderCol) continue;
        const v = row[ck]?.v;
        if (v === null || v === undefined || String(v).trim() === '') continue;
        if (typeof v === 'number') numTyped[c]++;
        else if (NUMERIC_TEXT_RE.test(String(v).trim())) strNumeric[c]++;
        else strOther[c]++;
      }
    }
    const mixed_type_columns: string[] = [];
    for (let c = 0; c <= lastHeaderCol; c++) {
      const mixedTypes = numTyped[c] > 0 && strNumeric[c] + strOther[c] > 0;
      const numbersAsText = numTyped[c] === 0 && strNumeric[c] > 0 && strNumeric[c] >= strOther[c];
      if ((mixedTypes || numbersAsText) && headers[c]) mixed_type_columns.push(headers[c]);
    }

    console.log('[univerAdapter] getSheetContext:', { headers, total_rows, header_row, mixed_type_columns, sheet_name: sheetName });
    return { headers, sample_rows, total_rows, total_cols, sheet_name: sheetName, header_row, mixed_type_columns };
  } catch (e) {
    console.error('[univerAdapter] Failed to get sheet context:', e);
    return { ...EMPTY_CONTEXT };
  }
}

// ── Per-action outcome detail ────────────────────────────────────────────
// Actions run synchronously one at a time, so a module-level slot is safe.
// The executor consumes this right after each executeAction call and the
// detail ends up on the chip, in the chat, and in the model's history —
// "✓ remove_duplicates" alone is not an honest report; "0 duplicates found"
// is.
let lastActionDetail: string | null = null;
const setDetail = (msg: string) => { lastActionDetail = msg; };
export function consumeLastActionDetail(): string | null {
  const d = lastActionDetail;
  lastActionDetail = null;
  return d;
}

/** Group sorted row indices into contiguous runs, e.g. [2,3,4,9,10] →
 *  [{start:2,count:3},{start:9,count:2}]. Bulk operations act per RUN so a
 *  112-row delete is a handful of engine commands (and native-undo steps),
 *  not 112 — per-cell/per-row loops froze the tab and shredded Ctrl+Z. */
function groupContiguous(rows: number[]): { start: number; count: number }[] {
  const runs: { start: number; count: number }[] = [];
  for (const r of rows) {
    const last = runs[runs.length - 1];
    if (last && r === last.start + last.count) last.count++;
    else runs.push({ start: r, count: 1 });
  }
  return runs;
}

/**
 * Execute a single action on the Univer instance via Facade API.
 */
export function executeAction(
  univer: Univer,
  actionName: string,
  params: Record<string, any>
): boolean {
  try {
    const facade = getFacade(univer);
    const workbook = facade.getActiveWorkbook();
    if (!workbook) {
      console.error('[univerAdapter] No active workbook');
      return false;
    }
    const sheet = workbook.getActiveSheet();
    if (!sheet) {
      console.error('[univerAdapter] No active sheet');
      return false;
    }

    // ── Snapshot reader — reliable for both loaded and live cells ────────
    // getRange().getValue() is unreliable for snapshot-loaded data.
    // workbook.save() is the canonical source of truth.
    const snap = workbook.save();
    const activeSheetId = sheet.getSheetId?.() ?? snap?.sheetOrder?.[0] ?? '';
    // Snapshot JSON keys rows/cols as strings; type accordingly
    const snapCellData: Record<string, any> = snap?.sheets?.[activeSheetId]?.cellData ?? {};

    /**
     * Read a cell value from the snapshot. Works for ALL cells regardless of origin.
     */
    const getCellVal = (row: number, col: number): string => {
      const rowData = snapCellData[String(row)];
      if (!rowData) return '';
      const cell = rowData[String(col)];
      if (!cell) return '';
      const val = cell.v ?? cell.f ?? '';
      return val !== null && val !== undefined ? String(val).trim() : '';
    };

    // True data extent — exact bounds for every bulk operation below
    const { maxRow, maxCol } = getDataExtent(snapCellData);

    // Header row (NOT assumed to be row 0) + first data row. Every bulk
    // operation below must respect these or it will match/sort/mutate the
    // header and any junk rows above it.
    const headerRowIdx = detectHeaderRow(snapCellData);
    const dataStart = headerRowIdx + 1;

    switch (actionName) {
      case 'set_cell': {
        const { cell, value } = params;
        const ref = parseCellRef(cell);
        sheet.getRange(ref.row, ref.col)?.setValue(value);
        return true;
      }

      case 'set_range': {
        const { range: rangeStr, values } = params;
        const r = parseRange(rangeStr);
        sheet.getRange(r.startRow, r.startCol, r.endRow - r.startRow + 1, r.endCol - r.startCol + 1)
          ?.setValues(values);
        return true;
      }

      case 'insert_row': {
        // index = 0-based position where the new row(s) APPEAR; the row
        // currently at that index shifts down. (insertRowAfter placed the
        // row one slot too low — an AI plan like "insert a row at the top"
        // then wrote its content over the header. insertRowBefore is exact.)
        const { index, count } = params;
        sheet.insertRowsBefore
          ? sheet.insertRowsBefore(index, count || 1)
          : Array.from({ length: count || 1 }).forEach(() => sheet.insertRowBefore(index));
        return true;
      }

      case 'delete_row': {
        const { index, count } = params;
        sheet.deleteRows(index, count);
        return true;
      }

      case 'insert_column': {
        // Same exact-position semantics as insert_row (see above)
        const { index, count } = params;
        sheet.insertColumnsBefore
          ? sheet.insertColumnsBefore(index, count || 1)
          : Array.from({ length: count || 1 }).forEach(() => sheet.insertColumnBefore(index));
        return true;
      }

      case 'delete_column': {
        const { index, count } = params;
        sheet.deleteColumns(index, count);
        return true;
      }

      case 'rename_header': {
        const { index, value } = params;
        sheet.getRange(headerRowIdx, index)?.setValue(value);
        return true;
      }

      case 'apply_formula': {
        const { cell, formula } = params;
        const ref = parseCellRef(cell);
        sheet.getRange(ref.row, ref.col)?.setValue({ f: formula });
        return true;
      }

      case 'clear_range': {
        const { range: rangeStr } = params;
        const r = parseRange(rangeStr);
        const rows = r.endRow - r.startRow + 1;
        const cols = r.endCol - r.startCol + 1;
        const emptyValues = Array(rows).fill(null).map(() => Array(cols).fill(''));
        sheet.getRange(r.startRow, r.startCol, rows, cols)?.setValues(emptyValues);
        return true;
      }

      case 'rename_sheet': {
        const { name } = params;
        sheet.setName(name);
        return true;
      }

      case 'create_sheet': {
        const { name, headers } = params;
        // insertSheet() creates the tab AND activates it automatically
        const newSheet = workbook.insertSheet(name);
        if (!newSheet) {
          console.error('[univerAdapter] create_sheet: workbook.insertSheet() returned null');
          return false;
        }
        // Write headers to row 0 if provided
        if (Array.isArray(headers) && headers.length > 0) {
          headers.forEach((header: string, idx: number) => {
            newSheet.getRange(0, idx)?.setValue(header);
          });
        }
        return true;
      }

      // ── Tier 2: Bulk conditional operations ───────────────────────
      // These iterate ALL rows locally — GPT only names the intent.

      case 'delete_rows_where': {
        const { column, operator, value } = params;
        const colIdx = findColumnIndex(getCellVal, maxCol, column, headerRowIdx);
        if (colIdx === -1) {
          console.error(`[univerAdapter] Column '${column}' not found`);
          return false;
        }
        // Collect matches over the FULL extent, then delete CONTIGUOUS RUNS
        // bottom-up — one deleteRows command per run instead of per row.
        const matched: number[] = [];
        for (let r = dataStart; r <= maxRow; r++) {
          if (matchesCondition(getCellVal(r, colIdx), operator, value)) matched.push(r);
        }
        const runs = groupContiguous(matched);
        for (let i = runs.length - 1; i >= 0; i--) {
          sheet.deleteRows(runs[i].start, runs[i].count);
        }
        setDetail(`${matched.length} row(s) deleted`);
        console.log(`[univerAdapter] delete_rows_where: deleted ${matched.length} rows in ${runs.length} range(s)`);
        return true;
      }

      case 'set_cells_where': {
        const { column, operator, value, target_column, new_value } = params;
        const condColIdx = findColumnIndex(getCellVal, maxCol, column, headerRowIdx);
        const targetColIdx = findColumnIndex(getCellVal, maxCol, target_column, headerRowIdx);
        if (condColIdx === -1 || targetColIdx === -1) {
          console.error(`[univerAdapter] Column not found: cond='${column}' target='${target_column}'`);
          return false;
        }
        const matchedRows: number[] = [];
        for (let r = dataStart; r <= maxRow; r++) {
          if (matchesCondition(getCellVal(r, condColIdx), operator, value)) matchedRows.push(r);
        }
        // One setValues per contiguous run — never touches unmatched cells
        for (const run of groupContiguous(matchedRows)) {
          sheet.getRange(run.start, targetColIdx, run.count, 1)
            ?.setValues(Array.from({ length: run.count }, () => [new_value]));
        }
        setDetail(`${matchedRows.length} cell(s) updated`);
        console.log(`[univerAdapter] set_cells_where: updated ${matchedRows.length} cells`);
        return true;
      }

      case 'highlight_rows_where': {
        const { column, operator: op3, value: val3 } = params;
        const colIdx3 = findColumnIndex(getCellVal, maxCol, column, headerRowIdx);
        if (colIdx3 === -1) return false;
        // Honesty guard: if this Univer build's facade can't set backgrounds,
        // FAIL the action instead of "succeeding" without any visible change.
        const probeRange = sheet.getRange(0, 0);
        if (!probeRange || typeof (probeRange as any).setBackgroundColor !== 'function') {
          console.warn('[univerAdapter] highlight_rows_where: setBackgroundColor not available in this Univer facade');
          return false;
        }
        const hlRows: number[] = [];
        for (let r = dataStart; r <= maxRow; r++) {
          if (matchesCondition(getCellVal(r, colIdx3), op3, val3)) hlRows.push(r);
        }
        // One full-width rectangle per contiguous run (was per-CELL — a
        // 500-row × 20-col highlight used to be 10,000 commands)
        for (const run of groupContiguous(hlRows)) {
          try {
            (sheet.getRange(run.start, 0, run.count, maxCol + 1) as any)
              ?.setBackgroundColor(params.color || '#FFEB3B');
          } catch { /* per-run failure — keep going */ }
        }
        setDetail(`${hlRows.length} row(s) highlighted`);
        console.log(`[univerAdapter] highlight_rows_where: matched ${hlRows.length} rows`);
        return true;
      }

      case 'clear_rows_where': {
        const { column, operator: op4, value: val4 } = params;
        const colIdx4 = findColumnIndex(getCellVal, maxCol, column, headerRowIdx);
        if (colIdx4 === -1) return false;
        const clearRows: number[] = [];
        for (let r = dataStart; r <= maxRow; r++) {
          if (matchesCondition(getCellVal(r, colIdx4), op4, val4)) clearRows.push(r);
        }
        // One empty-grid setValues per contiguous run (was per-cell)
        for (const run of groupContiguous(clearRows)) {
          sheet.getRange(run.start, 0, run.count, maxCol + 1)?.setValues(
            Array.from({ length: run.count }, () => Array(maxCol + 1).fill(''))
          );
        }
        setDetail(`${clearRows.length} row(s) cleared`);
        console.log(`[univerAdapter] clear_rows_where: cleared ${clearRows.length} rows`);
        return true;
      }

      case 'delete_columns_where': {
        const { header_names } = params;
        if (!Array.isArray(header_names) || header_names.length === 0) {
          console.error('[univerAdapter] delete_columns_where: header_names must be a non-empty array');
          return false;
        }
        const indicesToDelete: number[] = [];
        for (let c = 0; c <= maxCol; c++) {
          const headerStr = getCellVal(headerRowIdx, c);
          if (headerStr === '') continue;
          if (header_names.some((name: string) => name.trim().toLowerCase() === headerStr.toLowerCase())) {
            indicesToDelete.push(c);
          }
        }
        if (indicesToDelete.length === 0) {
          console.warn(`[univerAdapter] delete_columns_where: no columns matched: ${header_names}`);
          return false;
        }
        const sortedDesc = [...indicesToDelete].sort((a, b) => b - a);
        for (const colIdx of sortedDesc) {
          sheet.deleteColumns(colIdx, 1);
        }
        setDetail(`${sortedDesc.length} column(s) deleted`);
        console.log(`[univerAdapter] delete_columns_where: deleted ${sortedDesc.length} cols: ${header_names}`);
        return true;
      }

      case 'delete_empty_columns': {
        // A column is "empty" if its header cell (row 0) is blank; only
        // columns left of the last named header are candidates.
        const emptyColIndices: number[] = [];
        let lastHeaderCol = -1;
        for (let c = 0; c <= maxCol; c++) {
          if (getCellVal(headerRowIdx, c) === '') emptyColIndices.push(c);
          else lastHeaderCol = c;
        }
        const toDelete = emptyColIndices.filter(c => c < lastHeaderCol);
        if (toDelete.length === 0) {
          setDetail('no headerless columns found — nothing deleted');
          console.log('[univerAdapter] delete_empty_columns: no empty columns found');
          return true;
        }
        // Delete right-to-left
        const sorted = [...toDelete].sort((a, b) => b - a);
        for (const colIdx of sorted) {
          sheet.deleteColumns(colIdx, 1);
        }
        setDetail(`${sorted.length} headerless column(s) deleted`);
        console.log(`[univerAdapter] delete_empty_columns: deleted ${sorted.length} empty columns`);
        return true;
      }

      // ── Re-enabled as real facade mappings (Univer 0.21 + sort plugin) ──

      case 'sort_range': {
        // Sort the data region (rows below the header) by a named column.
        const { column, order } = params;
        const colIdx = findColumnIndex(getCellVal, maxCol, column, headerRowIdx);
        if (colIdx === -1) {
          console.error(`[univerAdapter] sort_range: column '${column}' not found`);
          return false;
        }
        if (maxRow < dataStart) {
          console.warn('[univerAdapter] sort_range: no data rows to sort');
          return true;
        }
        const dataRange = sheet.getRange(dataStart, 0, maxRow - headerRowIdx, maxCol + 1);
        if (!dataRange || typeof (dataRange as any).sort !== 'function') {
          console.error('[univerAdapter] sort_range: FRange.sort unavailable (sort plugin missing?)');
          return false;
        }
        // Legacy sheets can store numbers as STRINGS, which sort as text
        // (93, 88, 7, 68…). Coerce the sort column in ONE batched setValues —
        // per-cell writes at this point once meant ~6,000 sequential command
        // dispatches on a real sheet, freezing the tab for minutes AND the
        // cells still compared as text. A single range write sets value and
        // type together. Conservative pattern: leading-zero IDs stay text.
        let coerced = 0;
        let untaggedNumbers = 0;
        const colValues: (string | number | boolean)[][] = [];
        for (let r = dataStart; r <= maxRow; r++) {
          const rawCell = snapCellData[String(r)]?.[String(colIdx)];
          const v = rawCell?.v ?? rawCell?.f ?? '';
          if (typeof v === 'string') {
            const s = v.trim();
            if (s !== '' && /^-?(?:0|[1-9]\d*)(?:\.\d+)?$/.test(s) && String(Number(s)) === s) {
              colValues.push([Number(s)]);
              coerced++;
              continue;
            }
          } else if (typeof v === 'number' && rawCell?.t == null) {
            // Numeric value but no type tag — Univer's sort would stringify
            // it. Rewriting through setValues assigns the proper tag.
            untaggedNumbers++;
          }
          colValues.push([v]);
        }
        if (coerced > 0 || untaggedNumbers > 0) {
          sheet.getRange(dataStart, colIdx, colValues.length, 1)?.setValues(colValues);
        }
        // FRange.sort column index is relative to the range's first column (0 here)
        (dataRange as any).sort({ column: colIdx, ascending: order !== 'desc' });
        setDetail(`${maxRow - headerRowIdx} row(s) sorted by ${column} ${order === 'desc' ? 'descending' : 'ascending'}`);
        console.log(`[univerAdapter] sort_range: sorted by '${column}' ${order === 'desc' ? 'desc' : 'asc'} (${coerced} cells coerced in one batch)`);
        return true;
      }

      case 'remove_duplicates': {
        // No facade function exists for this — composed from the snapshot:
        // key rows by the selected columns (all columns when unspecified),
        // keep the first occurrence, delete the rest bottom-up.
        const { columns } = params;
        let keyCols: number[];
        if (Array.isArray(columns) && columns.length > 0) {
          keyCols = columns.map((name: string) => findColumnIndex(getCellVal, maxCol, name, headerRowIdx));
          if (keyCols.some((c) => c === -1)) {
            console.error(`[univerAdapter] remove_duplicates: column not found in ${columns}`);
            return false;
          }
        } else {
          keyCols = Array.from({ length: maxCol + 1 }, (_, c) => c);
        }
        const seen = new Set<string>();
        const dupRows: number[] = [];
        for (let r = dataStart; r <= maxRow; r++) {
          const vals = keyCols.map((c) => getCellVal(r, c).toLowerCase());
          if (vals.every((v) => v === '')) continue; // ignore fully-empty rows
          const key = vals.join(''); // separator that can't appear in cell text
          if (seen.has(key)) dupRows.push(r);
          else seen.add(key);
        }
        const dupRuns = groupContiguous(dupRows);
        for (let i = dupRuns.length - 1; i >= 0; i--) {
          sheet.deleteRows(dupRuns[i].start, dupRuns[i].count);
        }
        setDetail(
          dupRows.length === 0
            ? 'no duplicate rows found — nothing removed'
            : `${dupRows.length} duplicate row(s) removed`
        );
        console.log(`[univerAdapter] remove_duplicates: removed ${dupRows.length} duplicate rows`);
        return true;
      }

      case 'format_cells': {
        const { range: rangeStr } = params;
        if (!rangeStr) {
          console.error('[univerAdapter] format_cells: range is required');
          return false;
        }
        const r = parseRange(rangeStr);
        const fr: any = sheet.getRange(
          r.startRow, r.startCol, r.endRow - r.startRow + 1, r.endCol - r.startCol + 1
        );
        if (!fr) return false;
        if (params.bold !== undefined) fr.setFontWeight(params.bold ? 'bold' : 'normal');
        if (params.italic !== undefined) fr.setFontStyle(params.italic ? 'italic' : 'normal');
        if (params.underline !== undefined) fr.setFontLine(params.underline ? 'underline' : 'none');
        if (params.font_color) fr.setFontColor(params.font_color);
        if (params.background_color) fr.setBackground(params.background_color);
        if (params.font_size) fr.setFontSize(Number(params.font_size));
        console.log(`[univerAdapter] format_cells: styled ${rangeStr}`);
        return true;
      }

      case 'freeze_row': {
        // count = how many top rows to freeze; 0 = unfreeze
        const count = Number(params.count ?? 1);
        const ws: any = sheet;
        if (count <= 0) {
          if (typeof ws.cancelFreeze === 'function') ws.cancelFreeze();
          else ws.setFrozenRows(0);
        } else {
          ws.setFrozenRows(count);
        }
        console.log(`[univerAdapter] freeze_row: frozen top ${count} row(s)`);
        return true;
      }

      case 'merge_cells': {
        const { range: rangeStr, direction } = params;
        const r = parseRange(rangeStr);
        const fr: any = sheet.getRange(
          r.startRow, r.startCol, r.endRow - r.startRow + 1, r.endCol - r.startCol + 1
        );
        if (!fr) return false;
        if (direction === 'across') fr.mergeAcross();
        else if (direction === 'vertical') fr.mergeVertically();
        else fr.merge();
        console.log(`[univerAdapter] merge_cells: merged ${rangeStr}${direction ? ` (${direction})` : ''}`);
        return true;
      }

      case 'append_rows': {
        const { rows } = params;
        if (!Array.isArray(rows) || rows.length === 0) {
          console.warn('[univerAdapter] append_rows: no rows provided');
          return true;
        }

        // Append after the last row containing ANY data (not just column A —
        // the old column-A scan could overwrite rows that were blank in A but
        // populated elsewhere). Minimum row 1 so headers are never overwritten.
        const nextRow = Math.max(maxRow + 1, dataStart);

        // Write all rows in a single bulk setValues call
        const numRows = rows.length;
        const numCols = Math.max(...rows.map((r: any[]) => r.length));
        // Pad all rows to same width so setValues doesn't complain
        const paddedRows = rows.map((r: any[]) => {
          const padded = [...r];
          while (padded.length < numCols) padded.push('');
          return padded;
        });

        sheet.getRange(nextRow, 0, numRows, numCols)?.setValues(paddedRows);
        setDetail(`${numRows} row(s) added starting at sheet row ${nextRow + 1}`);
        console.log(`[univerAdapter] append_rows: wrote ${numRows} rows starting at row ${nextRow}`);
        return true;
      }

      default:
        console.warn(`[univerAdapter] Unknown action: ${actionName}`);
        return false;
    }
  } catch (e) {
    console.error(`[univerAdapter] Action '${actionName}' failed:`, e);
    return false;
  }
}

// ── Tier 2 Helpers ──────────────────────────────────────────────────────

/**
 * Compute the true data extent of a sheet from its snapshot cellData.
 * The snapshot enumerates every populated cell, so this is exact — no
 * scanning loops, no arbitrary 50-column / 10,000-row caps, and crucially
 * no "stop at the first blank cell" behavior (which used to silently
 * exclude every row below a gap from bulk operations).
 * Returns { maxRow: -1, maxCol: -1 } for a completely empty sheet.
 */
function getDataExtent(cellData: Record<string, any>): { maxRow: number; maxCol: number } {
  let maxRow = -1;
  let maxCol = -1;
  for (const rowKey of Object.keys(cellData)) {
    const r = parseInt(rowKey, 10);
    if (isNaN(r)) continue;
    const row = cellData[rowKey];
    if (!row) continue;
    let rowHasData = false;
    for (const colKey of Object.keys(row)) {
      const cell = row[colKey];
      const v = cell?.v ?? cell?.f;
      if (v !== null && v !== undefined && String(v).trim() !== '') {
        rowHasData = true;
        const c = parseInt(colKey, 10);
        if (!isNaN(c) && c > maxCol) maxCol = c;
      }
    }
    if (rowHasData && r > maxRow) maxRow = r;
  }
  return { maxRow, maxCol };
}

/**
 * Find column index by header name (case-insensitive).
 * Uses snapshot-based getCellVal to avoid Facade read issues.
 * Returns -1 if not found.
 */
function findColumnIndex(
  getCellVal: (row: number, col: number) => string,
  maxCol: number,
  columnName: string,
  headerRow: number
): number {
  for (let c = 0; c <= maxCol; c++) {
    const val = getCellVal(headerRow, c);
    if (val.toLowerCase() === columnName.trim().toLowerCase()) {
      return c;
    }
  }
  return -1;
}

/**
 * Check if a cell value matches a condition.
 */
function matchesCondition(cellValue: any, operator: string, targetValue: any): boolean {
  const strCell = cellValue !== undefined && cellValue !== null ? String(cellValue).trim() : '';
  const strTarget = String(targetValue).trim();

  switch (operator) {
    case 'equals':
      return strCell.toLowerCase() === strTarget.toLowerCase();
    case 'not_equals':
      return strCell.toLowerCase() !== strTarget.toLowerCase();
    case 'contains':
      return strCell.toLowerCase().includes(strTarget.toLowerCase());
    case 'greater_than': {
      const numCell = parseFloat(strCell.replace(/[,$]/g, ''));
      const numTarget = parseFloat(strTarget);
      return !isNaN(numCell) && !isNaN(numTarget) && numCell > numTarget;
    }
    case 'less_than': {
      const numCell = parseFloat(strCell.replace(/[,$]/g, ''));
      const numTarget = parseFloat(strTarget);
      return !isNaN(numCell) && !isNaN(numTarget) && numCell < numTarget;
    }
    case 'is_empty':
      return strCell === '';
    case 'is_not_empty':
      return strCell !== '';
    default:
      // Default to equals
      return strCell.toLowerCase() === strTarget.toLowerCase();
  }
}
