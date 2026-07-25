/**
 * BenchPage — THROWAWAY measurement harness (safe to delete).
 *
 * Answers one question: can the app's real Univer setup hold and operate on
 * large sheets? Generates N rows in memory (no import, no network, no DB),
 * renders them through the SAME SpreadsheetShell + facade the product uses,
 * and times createUnit / workbook.save() / facade sort / facade bulk-edit,
 * plus JS heap.
 *
 * Usage: /bench?rows=100000   (auto-runs; also has buttons)
 */
import { useEffect, useRef, useState, useCallback } from 'react';
import type { Univer } from '@univerjs/core';
import { SpreadsheetShell } from '../components/spreadsheet/SpreadsheetShell';
import { getWorkbookSnapshot, executeAction } from '../services/univerAdapter';

const HEADERS = [
  'Region', 'Country', 'Item Type', 'Sales Channel', 'Order Priority',
  'Order Date', 'Order ID', 'Ship Date', 'Units Sold', 'Unit Price',
  'Unit Cost', 'Total Revenue', 'Total Cost', 'Total Profit',
];
const REGIONS = ['Sub-Saharan Africa', 'Europe', 'Middle East and North Africa', 'Asia', 'North America'];
const COUNTRIES = ['South Africa', 'Morocco', 'Papua New Guinea', 'Slovakia', 'Sri Lanka'];
const ITEMS = ['Fruits', 'Clothes', 'Meat', 'Beverages', 'Office Supplies', 'Cosmetics', 'Household'];

type Row = Record<string, { v: string | number; t: number }>;

function buildSnapshot(nRows: number) {
  const cellData: Record<string, Row> = {};
  // header row
  cellData['0'] = {};
  HEADERS.forEach((h, c) => { cellData['0'][String(c)] = { v: h, t: 1 }; });
  for (let i = 1; i <= nRows; i++) {
    const u = 1000 + (i % 9000);
    const up = 9.33 + (i % 600);
    const uc = 6.92 + (i % 400);
    const row: Row = {
      '0': { v: REGIONS[i % REGIONS.length], t: 1 },
      '1': { v: COUNTRIES[i % COUNTRIES.length], t: 1 },
      '2': { v: ITEMS[i % ITEMS.length], t: 1 },
      '3': { v: i % 2 ? 'Online' : 'Offline', t: 1 },
      '4': { v: ['H', 'M', 'L', 'C'][i % 4], t: 1 },
      '5': { v: `${1 + (i % 12)}/${1 + (i % 28)}/201${i % 10}`, t: 1 },
      '6': { v: 100000000 + i, t: 2 },
      '7': { v: `${1 + (i % 12)}/${1 + (i % 28)}/201${i % 10}`, t: 1 },
      '8': { v: u, t: 2 },
      '9': { v: Math.round(up * 100) / 100, t: 2 },
      '10': { v: Math.round(uc * 100) / 100, t: 2 },
      '11': { v: Math.round(u * up * 100) / 100, t: 2 },
      '12': { v: Math.round(u * uc * 100) / 100, t: 2 },
      '13': { v: Math.round(u * (up - uc) * 100) / 100, t: 2 },
    };
    cellData[String(i)] = row;
  }
  return {
    id: 'bench-wb',
    name: 'bench',
    sheetOrder: ['bench-sheet'],
    sheets: {
      'bench-sheet': {
        id: 'bench-sheet',
        name: 'Sheet1',
        cellData,
        rowCount: nRows + 50,
        columnCount: 20,
      },
    },
  };
}

const mb = (n: number) => (n / 1024 / 1024).toFixed(0);
const heap = () => (performance as any).memory?.usedJSHeapSize ?? 0;

export default function BenchPage() {
  const [rows, setRows] = useState<number>(() => {
    const q = new URLSearchParams(window.location.search).get('rows');
    return q ? parseInt(q, 10) : 0;
  });
  const [sheetData, setSheetData] = useState<any>(null);
  const [log, setLog] = useState<string[]>([]);
  const [building, setBuilding] = useState(false);
  const univerRef = useRef<Univer | null>(null);
  const genT0 = useRef(0);
  const measuredRef = useRef(false);

  const push = useCallback((line: string) => {
    // Console line is what claude-in-chrome / DevTools reads.
    console.log('BENCH ' + line);
    setLog((l) => [...l, line]);
  }, []);

  const run = useCallback((n: number) => {
    measuredRef.current = false;
    setLog([]);
    setBuilding(true);
    push(`=== ${n.toLocaleString()} rows × ${HEADERS.length} cols ===`);
    // defer so the "building" paint lands
    setTimeout(() => {
      const t0 = performance.now();
      const snap = buildSnapshot(n);
      push(`buildSnapshot:        ${(performance.now() - t0).toFixed(0)} ms   (JS gen, not Univer)`);
      genT0.current = performance.now();
      setBuilding(false);
      setSheetData(snap);
    }, 50);
  }, [push]);

  // Auto-run from ?rows=
  useEffect(() => {
    if (rows > 0 && !sheetData && !building) run(rows);
    // eslint-disable-line react-hooks/exhaustive-deps
  }, [rows]); // eslint-disable-line react-hooks/exhaustive-deps

  const onReady = useCallback((u: Univer) => {
    univerRef.current = u;
  }, []);

  // After the workbook data is set, POLL until the workbook is actually
  // populated (createUnit is async for large sheets — a fixed timer races it),
  // then measure. The wait itself is the true load time.
  useEffect(() => {
    if (!sheetData || measuredRef.current) return;
    measuredRef.current = true;
    const heapBefore = heap();
    const expectedRows = Object.keys(sheetData.sheets['bench-sheet'].cellData).length;

    const waitStart = performance.now();
    const poll = () => {
      const u = univerRef.current;
      const snap = u ? getWorkbookSnapshot(u) : null;
      const loadedRows = snap?.sheets?.['bench-sheet']?.cellData
        ? Object.keys(snap.sheets['bench-sheet'].cellData).length
        : 0;
      const waited = performance.now() - waitStart;
      // Ready when the model holds (nearly) all rows, or bail after 30s.
      if (loadedRows >= expectedRows * 0.99 || waited > 30000) {
        measure(u, heapBefore, waited, loadedRows, expectedRows);
      } else {
        setTimeout(poll, 100);
      }
    };
    // give createUnit a tick to start
    requestAnimationFrame(() => requestAnimationFrame(poll));

    function measure(u: any, heapBefore: number, waited: number, loadedRows: number, expectedRows: number) {
      if (!u) { push('ERROR: no univer instance'); return; }
      push(`createUnit+populate:  ${waited.toFixed(0)} ms   (data set → model holds ${loadedRows.toLocaleString()}/${expectedRows.toLocaleString()} rows)`);
      push(`heap after load:      ${mb(heap())} MB   (was ${mb(heapBefore)} MB before)`);

      // 1) workbook.save() — the hidden per-action cost (facade bulk ops call this every time)
      let s0 = performance.now();
      const saved = getWorkbookSnapshot(u);
      const saveMs = performance.now() - s0;
      const bytes = saved ? JSON.stringify(saved).length : 0;
      push(`workbook.save():      ${saveMs.toFixed(0)} ms   → ${mb(bytes)} MB JSON  (paid on EVERY bulk action)`);

      // 2) facade sort by a numeric column (the AI sort_range path)
      s0 = performance.now();
      const okSort = executeAction(u, 'sort_range', { column: 'Total Revenue', order: 'desc' });
      push(`sort_range (facade):  ${(performance.now() - s0).toFixed(0)} ms   ${okSort ? '' : '(FAILED)'}`);

      // 3) facade bulk edit (the AI set_cells_where path) — CONTIGUOUS match:
      // the last ~1000 rows via Order ID > threshold. One batched setValues =
      // best case. (Worst case — scattered matches, one command per row — was
      // measured at 6k = 21s and extrapolates to minutes at 100k. These two
      // bracket the real-world range.)
      s0 = performance.now();
      const okSet = executeAction(u, 'set_cells_where', {
        column: 'Order ID', operator: 'greater_than', value: 100000000 + expectedRows - 1000,
        target_column: 'Order Priority', new_value: 'X',
      });
      push(`set_cells_where:      ${(performance.now() - s0).toFixed(0)} ms   ${okSet ? '' : '(FAILED)'}  (best case: ~1000 contiguous)`);

      push(`heap after ops:       ${mb(heap())} MB`);
      push('=== done ===');
      (window as any).__benchDone = true;
    }
  }, [sheetData, push]);

  return (
    <div style={{ display: 'flex', flexDirection: 'column', height: '100vh', fontFamily: 'monospace' }}>
      <div style={{ padding: 8, borderBottom: '1px solid #ccc', background: '#fafafa' }}>
        <strong>Univer scale bench</strong>{' '}
        {[6000, 25000, 50000, 100000].map((n) => (
          <button key={n} onClick={() => { setSheetData(null); measuredRef.current = false; setRows(n); run(n); }}
            style={{ margin: '0 4px', padding: '2px 8px' }}>
            {n.toLocaleString()}
          </button>
        ))}
        {building && <span> building…</span>}
        <pre style={{ margin: '8px 0 0', whiteSpace: 'pre-wrap', fontSize: 12, lineHeight: 1.5 }}>
          {log.join('\n')}
        </pre>
      </div>
      <div style={{ flex: 1, minHeight: 0 }}>
        {sheetData && <SpreadsheetShell sheetData={sheetData} onUniverReady={onReady} />}
      </div>
    </div>
  );
}
