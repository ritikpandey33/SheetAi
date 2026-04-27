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

/**
 * Get cell data for sending context to GPT.
 * Reads from workbook.save() snapshot JSON — the ground truth for cell data.
 * Does NOT rely on getRange().getValue() which can be unreliable on loaded snapshots.
 */
export function getSheetContext(univer: Univer): {
  headers: string[];
  sample_rows: string[][];
} {
  try {
    const facade = getFacade(univer);
    const workbook = facade.getActiveWorkbook();
    if (!workbook) return { headers: [], sample_rows: [] };

    // Use save() — same source as autosave, guaranteed to have current state
    const snapshot = workbook.save();
    if (!snapshot) return { headers: [], sample_rows: [] };

    // Get active sheet id
    const activeSheet = workbook.getActiveSheet();
    const activeSheetId = activeSheet?.getSheetId?.() ?? snapshot.sheetOrder?.[0];
    if (!activeSheetId) return { headers: [], sample_rows: [] };

    const sheetData = snapshot.sheets?.[activeSheetId];
    if (!sheetData) return { headers: [], sample_rows: [] };

    const cellData = sheetData.cellData ?? {};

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

    // Find max column by scanning row 0 (header row) across 50 columns
    let lastHeaderCol = -1;
    for (let c = 0; c < 50; c++) {
      if (getCellValue(0, c) !== '') lastHeaderCol = c;
    }

    if (lastHeaderCol === -1) return { headers: [], sample_rows: [] };

    // Build headers array (includes empty strings for gap columns)
    const headers: string[] = [];
    for (let c = 0; c <= lastHeaderCol; c++) {
      headers.push(getCellValue(0, c));
    }

    // Build sample rows (rows 1-5, up to 5 rows)
    const sample_rows: string[][] = [];
    for (let r = 1; r <= 5; r++) {
      const rowData: string[] = [];
      for (let c = 0; c <= lastHeaderCol; c++) {
        rowData.push(getCellValue(r, c));
      }
      if (rowData.some((v) => v !== '')) {
        sample_rows.push(rowData);
      }
    }

    console.log('[univerAdapter] getSheetContext: headers =', headers);
    return { headers, sample_rows };
  } catch (e) {
    console.error('[univerAdapter] Failed to get sheet context:', e);
    return { headers: [], sample_rows: [] };
  }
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
    const snapCellData = snap?.sheets?.[activeSheetId]?.cellData ?? {};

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
        const { index, count } = params;
        sheet.insertRowAfter(index);
        // Insert additional rows if count > 1
        for (let i = 1; i < count; i++) {
          sheet.insertRowAfter(index + i);
        }
        return true;
      }

      case 'delete_row': {
        const { index, count } = params;
        sheet.deleteRows(index, count);
        return true;
      }

      case 'insert_column': {
        const { index, count } = params;
        sheet.insertColumnAfter(index);
        for (let i = 1; i < count; i++) {
          sheet.insertColumnAfter(index + i);
        }
        return true;
      }

      case 'delete_column': {
        const { index, count } = params;
        sheet.deleteColumns(index, count);
        return true;
      }

      case 'rename_header': {
        const { index, value } = params;
        sheet.getRange(0, index)?.setValue(value);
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
        const colIdx = findColumnIndex(getCellVal, column);
        if (colIdx === -1) {
          console.error(`[univerAdapter] Column '${column}' not found`);
          return false;
        }
        const lastRow = getLastDataRow(getCellVal, colIdx);
        let deletedCount = 0;
        for (let r = lastRow; r >= 1; r--) {
          if (matchesCondition(getCellVal(r, colIdx), operator, value)) {
            sheet.deleteRows(r, 1);
            deletedCount++;
          }
        }
        console.log(`[univerAdapter] delete_rows_where: deleted ${deletedCount} rows`);
        return true;
      }

      case 'set_cells_where': {
        const { column, operator, value, target_column, new_value } = params;
        const condColIdx = findColumnIndex(getCellVal, column);
        const targetColIdx = findColumnIndex(getCellVal, target_column);
        if (condColIdx === -1 || targetColIdx === -1) {
          console.error(`[univerAdapter] Column not found: cond='${column}' target='${target_column}'`);
          return false;
        }
        const lastRow2 = getLastDataRow(getCellVal, condColIdx);
        let updatedCount = 0;
        for (let r = 1; r <= lastRow2; r++) {
          if (matchesCondition(getCellVal(r, condColIdx), operator, value)) {
            sheet.getRange(r, targetColIdx)?.setValue(new_value);
            updatedCount++;
          }
        }
        console.log(`[univerAdapter] set_cells_where: updated ${updatedCount} cells`);
        return true;
      }

      case 'highlight_rows_where': {
        const { column, operator: op3, value: val3 } = params;
        const colIdx3 = findColumnIndex(getCellVal, column);
        if (colIdx3 === -1) return false;
        const lastRow3 = getLastDataRow(getCellVal, colIdx3);
        let highlightCount = 0;
        for (let r = 1; r <= lastRow3; r++) {
          if (matchesCondition(getCellVal(r, colIdx3), op3, val3)) {
            highlightCount++;
            try {
              const totalCols = getHeaderCount(getCellVal);
              for (let c = 0; c < totalCols; c++) {
                const range = sheet.getRange(r, c);
                if (range && typeof (range as any).setBackgroundColor === 'function') {
                  (range as any).setBackgroundColor(params.color || '#FFEB3B');
                }
              }
            } catch { /* formatting not supported yet */ }
          }
        }
        console.log(`[univerAdapter] highlight_rows_where: matched ${highlightCount} rows`);
        return true;
      }

      case 'clear_rows_where': {
        const { column, operator: op4, value: val4 } = params;
        const colIdx4 = findColumnIndex(getCellVal, column);
        if (colIdx4 === -1) return false;
        const lastRow4 = getLastDataRow(getCellVal, colIdx4);
        const totalCols4 = getHeaderCount(getCellVal);
        let clearedCount = 0;
        for (let r = 1; r <= lastRow4; r++) {
          if (matchesCondition(getCellVal(r, colIdx4), op4, val4)) {
            for (let c = 0; c < totalCols4; c++) {
              sheet.getRange(r, c)?.setValue('');
            }
            clearedCount++;
          }
        }
        console.log(`[univerAdapter] clear_rows_where: cleared ${clearedCount} rows`);
        return true;
      }

      case 'copy_rows_where': {
        // For now, log a warning — copy to another sheet requires creating sheets
        console.warn('[univerAdapter] copy_rows_where not yet implemented');
        return false;
      }

      case 'delete_columns_where': {
        const { header_names } = params;
        if (!Array.isArray(header_names) || header_names.length === 0) {
          console.error('[univerAdapter] delete_columns_where: header_names must be a non-empty array');
          return false;
        }
        const indicesToDelete: number[] = [];
        for (let c = 0; c < 50; c++) {
          const headerStr = getCellVal(0, c);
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
        console.log(`[univerAdapter] delete_columns_where: deleted ${sortedDesc.length} cols: ${header_names}`);
        return true;
      }

      case 'delete_empty_columns': {
        // Find all columns where row 0 (header) is empty — scan up to col 50
        const emptyColIndices: number[] = [];
        for (let c = 0; c < 50; c++) {
          const headerVal = getCellVal(0, c);
          if (headerVal === '') {
            emptyColIndices.push(c);
          } else {
            // Stop scanning once we hit the first non-empty col after a gap of 5+
            // Actually keep scanning — there may be gaps mid-sheet
          }
        }
        // Only delete up to the last header column (don't delete trailing blank space)
        let lastHeaderCol = -1;
        for (let c = 49; c >= 0; c--) {
          if (getCellVal(0, c) !== '') { lastHeaderCol = c; break; }
        }
        const toDelete = emptyColIndices.filter(c => c < lastHeaderCol);
        if (toDelete.length === 0) {
          console.log('[univerAdapter] delete_empty_columns: no empty columns found');
          return true;
        }
        // Delete right-to-left
        const sorted = [...toDelete].sort((a, b) => b - a);
        for (const colIdx of sorted) {
          sheet.deleteColumns(colIdx, 1);
        }
        console.log(`[univerAdapter] delete_empty_columns: deleted ${sorted.length} empty columns`);
        return true;
      }

      case 'sort_range':
      case 'remove_duplicates':
      case 'format_cells':
      case 'freeze_row':
      case 'merge_cells': {
        console.warn(`[univerAdapter] Action '${actionName}' not yet implemented`);
        return false;
      }

      case 'append_rows': {
        const { rows } = params;
        if (!Array.isArray(rows) || rows.length === 0) {
          console.warn('[univerAdapter] append_rows: no rows provided');
          return true;
        }

        // Find the first completely empty row (check col 0) starting after header row
        let nextRow = 1;
        while (getCellVal(nextRow, 0) !== '') {
          nextRow++;
          // Safety cap — stop at 100000 rows
          if (nextRow > 100000) break;
        }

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
 * Find column index by header name (case-insensitive).
 * Uses snapshot-based getCellVal to avoid Facade read issues.
 * Returns -1 if not found.
 */
function findColumnIndex(getCellVal: (row: number, col: number) => string, columnName: string): number {
  for (let c = 0; c < 50; c++) {
    const val = getCellVal(0, c);
    if (val.toLowerCase() === columnName.trim().toLowerCase()) {
      return c;
    }
  }
  return -1;
}

/**
 * Get the last row with data in the given column.
 * Uses snapshot-based getCellVal.
 */
function getLastDataRow(getCellVal: (row: number, col: number) => string, colIdx: number): number {
  let lastRow = 0;
  for (let r = 1; r < 10000; r++) {
    const val = getCellVal(r, colIdx);
    if (val === '') break;
    lastRow = r;
  }
  return lastRow;
}

/**
 * Count headers in row 0 — finds last non-empty column, ignores gaps.
 * Uses snapshot-based getCellVal.
 */
function getHeaderCount(getCellVal: (row: number, col: number) => string): number {
  let lastNonEmpty = 0;
  for (let c = 0; c < 50; c++) {
    if (getCellVal(0, c) !== '') {
      lastNonEmpty = c + 1;
    }
  }
  return lastNonEmpty;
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
