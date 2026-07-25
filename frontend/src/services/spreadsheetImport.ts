/**
 * spreadsheetImport.ts — client-side XLSX/XLS/CSV → Univer snapshot.
 *
 * The browser does the parsing (SheetJS), so imports are instant and the
 * server only stores the result — no parsing infra, no per-import cost,
 * scales with the number of users' machines, not our servers.
 *
 * Output shape matches the PDF importer's snapshot exactly:
 *   { id, name, sheetOrder: [...], sheets: { <id>: { id, name, cellData, rowCount, columnCount } } }
 *
 * v1 scope (deliberate): VALUES only — formulas are imported as their last
 * computed value. Dates become "YYYY-MM-DD" strings (number/date formats
 * aren't supported in the sheet yet). Numbers stay real numbers, so sorting
 * and aggregates behave correctly from day one.
 */
import * as XLSX from 'xlsx';

// Whole-snapshot autosave makes huge sheets pathological — refuse with an
// honest error instead of degrading mysteriously. Server enforces the same cap.
export const MAX_IMPORT_CELLS = 10_000_000;

export class SpreadsheetImportError extends Error {}

const pad = (n: number) => String(n).padStart(2, '0');

const cellValue = (v: unknown): string | number | boolean | null => {
  if (v === null || v === undefined) return null;
  if (typeof v === 'number') return Number.isFinite(v) ? v : null;
  if (typeof v === 'boolean') return v;
  if (v instanceof Date) {
    if (isNaN(v.getTime())) return null;
    // Excel serial dates arrive with float drift (e.g. 23:59:59.998 of the
    // previous day). Round to the nearest minute before formatting so a
    // date-only cell comes out as the intended date, not the day before.
    const d = new Date(Math.round(v.getTime() / 60_000) * 60_000);
    const datePart = `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
    const hasTime = d.getHours() || d.getMinutes();
    return hasTime ? `${datePart} ${pad(d.getHours())}:${pad(d.getMinutes())}` : datePart;
  }
  const s = String(v).trim();
  if (s === '') return null;
  // Numbers stored as TEXT are endemic in real exports (one test file had
  // 5,747 of 5,888 Qty cells as strings) and silently break sorting,
  // filtering and formulas. Coerce conservatively — leading-zero IDs
  // ("007"), separators and currency stay text. Mirrors the PDF importer's
  // _coerce_cell_value in backend sheet_builder.py.
  if (/^-?(?:0|[1-9]\d*)(?:\.\d+)?$/.test(s)) {
    const num = Number(s);
    if (Number.isFinite(num) && String(num) === s) return num;
  }
  return s;
};

export interface ImportResult {
  snapshot: any;
  sheetCount: number;
  cellCount: number;
}

export async function parseSpreadsheetFile(file: File): Promise<ImportResult> {
  const buffer = await file.arrayBuffer();
  let workbook: XLSX.WorkBook;
  try {
    // cellDates gives us Date objects instead of Excel serial numbers
    workbook = XLSX.read(buffer, { type: 'array', cellDates: true });
  } catch {
    throw new SpreadsheetImportError(
      'Could not read this file. Make sure it is a valid Excel or CSV file.'
    );
  }

  // NEVER trust the file's declared dimension record. Some exporters write a
  // stale range (a real-world file declared A1:Q48 while cells reached row
  // 90) and SheetJS honors it — silently discarding every row beyond it.
  // The actual populated cells are ALWAYS the source of truth: recompute the
  // bounding box for every sheet unconditionally, anchored at A1 so absolute
  // positions are preserved.
  for (const name of workbook.SheetNames) {
    const ws = workbook.Sheets[name];
    if (!ws) continue;
    let maxR = -1;
    let maxC = -1;
    for (const key of Object.keys(ws)) {
      if (key.startsWith('!')) continue;
      const addr = XLSX.utils.decode_cell(key);
      if (addr.r > maxR) maxR = addr.r;
      if (addr.c > maxC) maxC = addr.c;
    }
    if (maxR < 0) continue; // empty sheet
    const realRef = XLSX.utils.encode_range({ s: { r: 0, c: 0 }, e: { r: maxR, c: maxC } });
    if (ws['!ref'] !== realRef) {
      console.warn(
        `[spreadsheetImport] "${name}": declared range ${ws['!ref']} != actual ${realRef} — using actual`
      );
    }
    ws['!ref'] = realRef;
  }

  const snapshot: any = {
    id: `workbook-${crypto.randomUUID().slice(0, 8)}`,
    name: file.name.replace(/\.[^.]+$/, ''),
    sheetOrder: [] as string[],
    sheets: {} as Record<string, any>,
  };

  let cellCount = 0;
  for (const sheetName of workbook.SheetNames) {
    const ws = workbook.Sheets[sheetName];
    if (!ws) continue;
    // header:1 → array-of-arrays with typed values; defval null keeps gaps
    const rows: unknown[][] = XLSX.utils.sheet_to_json(ws, {
      header: 1,
      raw: true,
      defval: null,
    });

    const cellData: Record<string, Record<string, any>> = {};
    let maxCol = 0;
    let hasData = false;
    for (let r = 0; r < rows.length; r++) {
      const row = rows[r];
      if (!Array.isArray(row)) continue;
      for (let c = 0; c < row.length; c++) {
        const v = cellValue(row[c]);
        if (v === null) continue;
        // The explicit type tag matters: Univer's sort comparator STRINGIFIES
        // any cell whose `t` is missing, so untagged numbers sort as text
        // (9 > 144). CellValueType: 1=string, 2=number, 3=boolean.
        const t = typeof v === 'number' ? 2 : typeof v === 'boolean' ? 3 : 1;
        (cellData[String(r)] ??= {})[String(c)] = { v, t };
        cellCount++;
        hasData = true;
        if (c > maxCol) maxCol = c;
        if (cellCount > MAX_IMPORT_CELLS) {
          throw new SpreadsheetImportError(
            `This spreadsheet is too large (over ${MAX_IMPORT_CELLS.toLocaleString()} cells). ` +
              'Split it into smaller files and import those instead.'
          );
        }
      }
    }
    if (!hasData) continue; // skip empty tabs

    const sheetId = `sheet-${crypto.randomUUID().slice(0, 8)}`;
    snapshot.sheets[sheetId] = {
      id: sheetId,
      name: sheetName || `Sheet ${snapshot.sheetOrder.length + 1}`,
      cellData,
      rowCount: Math.max(rows.length + 50, 100),
      columnCount: Math.max(maxCol + 6, 26),
    };
    snapshot.sheetOrder.push(sheetId);
  }

  if (snapshot.sheetOrder.length === 0) {
    throw new SpreadsheetImportError('This file has no data to import.');
  }

  return { snapshot, sheetCount: snapshot.sheetOrder.length, cellCount };
}

export const SPREADSHEET_EXTENSIONS = ['.xlsx', '.xls', '.csv'];

export function isSpreadsheetFile(filename: string): boolean {
  const lower = filename.toLowerCase();
  return SPREADSHEET_EXTENSIONS.some((ext) => lower.endsWith(ext));
}

export function spreadsheetFileType(filename: string): 'xlsx' | 'xls' | 'csv' {
  const lower = filename.toLowerCase();
  if (lower.endsWith('.xls')) return 'xls';
  if (lower.endsWith('.csv')) return 'csv';
  return 'xlsx';
}
