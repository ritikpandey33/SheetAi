/**
 * WindowedBenchPage — P-R spike (THROWAWAY, safe to delete).
 *
 * Proves windowed Univer rendering over a 100k-row sheet: declare the FULL
 * rowCount (so the native scrollbar spans everything) but only ever populate a
 * sparse ~2k-row window of cellData, swapping it as the viewport moves.
 *
 * v2 of the spike — VISIBLE-FIRST incremental writes.
 * v1 rewrote the whole 2k-row window on every swap (clear 2k + write 2k), which
 * cost ~1.3s even with instant in-memory data — Univer's setValues, not network.
 * v2 splits the work:
 *   - SYNCHRONOUS: write ONLY the ~50 rows about to be visible → this is the
 *     latency the user actually feels. Measured + logged as "VISIBLE write".
 *   - BACKGROUND (chunked, yields to the browser): clear the old window, fill
 *     the rest of the ~2k band around the target, evict anything out of range.
 * So a jump/scroll paints instantly and the buffer fills behind it.
 *
 * The manual jump buttons simulate a scrollbar SLAM; wheel/scrollbar scrolling
 * is auto-followed via the discovered scroll command.
 */
import { useEffect, useRef, useState, useCallback } from 'react';
import type { Univer } from '@univerjs/core';
import { SpreadsheetShell } from '../components/spreadsheet/SpreadsheetShell';
import { getFacade, resetFacade, getWorkbookSnapshot } from '../services/univerAdapter';

const HEADERS = [
  'Region', 'Country', 'Item Type', 'Sales Channel', 'Order Priority',
  'Order Date', 'Order ID', 'Ship Date', 'Units Sold', 'Unit Price',
  'Unit Cost', 'Total Revenue', 'Total Cost', 'Total Profit',
];
const REGIONS = ['Sub-Saharan Africa', 'Europe', 'Middle East and North Africa', 'Asia', 'North America'];
const COUNTRIES = ['South Africa', 'Morocco', 'Papua New Guinea', 'Slovakia', 'Sri Lanka'];
const ITEMS = ['Fruits', 'Clothes', 'Meat', 'Beverages', 'Office Supplies', 'Cosmetics', 'Household'];

const COLS = HEADERS.length;
const SHEET_ID = 'wbench-sheet';

const TOTAL = 100_000;   // declared rowCount → scrollbar spans this many
const WINDOW = 2_000;    // full band we keep buffered around the viewport
const VISIBLE = 50;      // rows written SYNCHRONOUSLY (what the eye needs now)
const CHUNK = 200;       // background fill chunk size (rows per tick)

// makeRow(i) is deterministic → a re-fetch of a row is identical.
function makeRow(i: number): (string | number)[] {
  const u = 1000 + (i % 9000);
  const up = Math.round((9.33 + (i % 600)) * 100) / 100;
  const uc = Math.round((6.92 + (i % 400)) * 100) / 100;
  const date = `${1 + (i % 12)}/${1 + (i % 28)}/201${i % 10}`;
  return [
    REGIONS[i % REGIONS.length], COUNTRIES[i % COUNTRIES.length], ITEMS[i % ITEMS.length],
    i % 2 ? 'Online' : 'Offline', ['H', 'M', 'L', 'C'][i % 4], date,
    100_000_000 + i, date, u, up, uc,
    Math.round(u * up * 100) / 100, Math.round(u * uc * 100) / 100,
    Math.round(u * (up - uc) * 100) / 100,
  ];
}

const cell = (v: string | number) => ({ v, t: typeof v === 'number' ? 2 : 1 });

/** Snapshot with FULL rowCount but only header + [1..window] populated. */
function buildWindowedSnapshot(windowRows: number) {
  const cellData: Record<string, any> = {};
  cellData['0'] = {};
  HEADERS.forEach((h, c) => { cellData['0'][String(c)] = cell(h); });
  for (let i = 1; i <= windowRows; i++) {
    const row = makeRow(i);
    const o: any = {};
    row.forEach((v, c) => { o[String(c)] = cell(v); });
    cellData[String(i)] = o;
  }
  return {
    id: 'wbench-wb', name: 'wbench', sheetOrder: [SHEET_ID],
    sheets: {
      [SHEET_ID]: { id: SHEET_ID, name: 'Sheet1', cellData, rowCount: TOTAL + 1, columnCount: COLS + 3 },
    },
  };
}

const mb = (n: number) => (n / 1024 / 1024).toFixed(0);
const heap = () => (performance as any).memory?.usedJSHeapSize ?? 0;

export default function WindowedBenchPage() {
  const [sheetData, setSheetData] = useState<any>(null);
  const [log, setLog] = useState<string[]>([]);
  const [windowLabel, setWindowLabel] = useState('rows 1–' + WINDOW);
  const univerRef = useRef<Univer | null>(null);
  const measuredRef = useRef(false);
  // Contiguous absolute row range currently populated in cellData: [start, end)
  const loadedRef = useRef<{ start: number; end: number }>({ start: 1, end: WINDOW + 1 });
  // Background work state
  const fillTimerRef = useRef<any>(null);
  const clearQueueRef = useRef<Array<[number, number]>>([]);

  const push = useCallback((line: string) => {
    console.log('WBENCH ' + line);
    setLog((l) => [...l, line]);
  }, []);

  const run = useCallback(() => {
    resetFacade();
    measuredRef.current = false;
    loadedRef.current = { start: 1, end: WINDOW + 1 };
    clearQueueRef.current = [];
    if (fillTimerRef.current) { clearTimeout(fillTimerRef.current); fillTimerRef.current = null; }
    setLog([]);
    push(`=== WINDOWED v2 (visible-first): rowCount ${TOTAL.toLocaleString()}, window ${WINDOW}, sync-visible ${VISIBLE} ===`);
    const t0 = performance.now();
    const snap = buildWindowedSnapshot(WINDOW);
    push(`buildSnapshot:        ${(performance.now() - t0).toFixed(0)} ms   (header + ${WINDOW} rows only)`);
    setSheetData(snap);
  }, [push]);

  useEffect(() => { run(); }, [run]);

  const onReady = useCallback((u: Univer) => { univerRef.current = u; }, []);

  // ── Low-level range write / clear at ABSOLUTE indices via the facade ──────
  const activeSheet = useCallback(() => {
    const u = univerRef.current;
    return u ? getFacade(u).getActiveWorkbook()?.getActiveSheet() : null;
  }, []);

  const writeRange = useCallback((a: number, b: number) => { // [a, b)
    if (b <= a) return;
    const values: (string | number)[][] = [];
    for (let r = a; r < b; r++) values.push(makeRow(r));
    activeSheet()?.getRange(a, 0, values.length, COLS)?.setValues(values as any);
  }, [activeSheet]);

  const clearRange = useCallback((a: number, b: number) => { // [a, b)
    if (b <= a) return;
    const empty = Array.from({ length: b - a }, () => Array(COLS).fill(''));
    activeSheet()?.getRange(a, 0, b - a, COLS)?.setValues(empty as any);
  }, [activeSheet]);

  const setLabel = useCallback(() => {
    const { start, end } = loadedRef.current;
    setWindowLabel(`rows ${start.toLocaleString()}–${(end - 1).toLocaleString()}`);
  }, []);

  // Move the actual viewport (the discovered scroll command).
  const scrollViewportTo = useCallback((topRow: number) => {
    const u = univerRef.current;
    if (!u) return;
    try {
      (getFacade(u) as any).executeCommand('sheet.command.scroll-view', {
        sheetViewStartRow: topRow, sheetViewStartColumn: 0, offsetX: 0, offsetY: 0,
      });
    } catch (e) { console.warn('[wbench] scrollViewportTo failed', e); }
  }, []);

  // ── Background: reconcile the loaded band toward [target] in small chunks ──
  const runBackground = useCallback((centerRow: number) => {
    if (fillTimerRef.current) clearTimeout(fillTimerRef.current);
    const targetStart = Math.max(1, centerRow - Math.floor(WINDOW / 2));
    const targetEnd = Math.min(TOTAL + 1, centerRow + Math.floor(WINDOW / 2));

    const step = () => {
      // 1) drain queued clears (old windows / evictions) one chunk at a time
      const cq = clearQueueRef.current;
      if (cq.length) {
        const [a, b] = cq.shift()!;
        clearRange(a, b);
        fillTimerRef.current = setTimeout(step, 0); return;
      }
      const loaded = loadedRef.current;
      // 2) grow downward toward target
      if (loaded.end < targetEnd) {
        const to = Math.min(targetEnd, loaded.end + CHUNK);
        writeRange(loaded.end, to); loaded.end = to;
        setLabel(); fillTimerRef.current = setTimeout(step, 0); return;
      }
      // 3) grow upward toward target
      if (loaded.start > targetStart) {
        const from = Math.max(targetStart, loaded.start - CHUNK);
        writeRange(from, loaded.start); loaded.start = from;
        setLabel(); fillTimerRef.current = setTimeout(step, 0); return;
      }
      // 4) evict anything beyond target (trailing side after a scroll)
      if (loaded.start < targetStart) { clearRange(loaded.start, targetStart); loaded.start = targetStart; }
      if (loaded.end > targetEnd) { clearRange(targetEnd, loaded.end); loaded.end = targetEnd; }
      setLabel();
      fillTimerRef.current = null;
    };
    fillTimerRef.current = setTimeout(step, 0);
  }, [clearRange, writeRange, setLabel]);

  // ── SYNCHRONOUS: guarantee the visible band around topRow is painted NOW ──
  // Returns the felt latency (ms). Everything else is deferred to background.
  const ensureVisible = useCallback((topRow: number, doScroll: boolean): number => {
    const loaded = loadedRef.current;
    const vs = Math.max(1, topRow - 5);
    const ve = Math.min(TOTAL + 1, topRow + VISIBLE);
    const t0 = performance.now();

    if (vs >= loaded.end || ve <= loaded.start) {
      // Disjoint (jump/slam): write ONLY the visible band now; the old window
      // is queued for background clear, not cleared synchronously.
      clearQueueRef.current.push([loaded.start, loaded.end]);
      writeRange(vs, ve);
      loadedRef.current = { start: vs, end: ve };
    } else {
      // Overlapping (scroll): write only the newly-exposed edge(s). If the band
      // is already inside the loaded range this writes nothing (~0 ms).
      if (vs < loaded.start) { writeRange(vs, loaded.start); loaded.start = vs; }
      if (ve > loaded.end) { writeRange(loaded.end, ve); loaded.end = ve; }
    }
    const syncMs = performance.now() - t0;

    if (doScroll) scrollViewportTo(topRow);
    setLabel();
    runBackground(topRow); // fill the rest of the ~2k band behind the paint
    return syncMs;
  }, [writeRange, scrollViewportTo, setLabel, runBackground]);

  // Simulate a SCROLLBAR SLAM.
  const jumpTo = useCallback((topRow: number) => {
    const syncMs = ensureVisible(topRow, true);
    push(`jump → row ${topRow.toLocaleString()}: VISIBLE write ${syncMs.toFixed(0)} ms  (bg fills the ~2k band)`);
  }, [ensureVisible, push]);

  // ── Measure initial load + attach scroll auto-follow ─────────────────────
  useEffect(() => {
    if (!sheetData || measuredRef.current) return;
    measuredRef.current = true;
    const heapBefore = heap();

    const waitStart = performance.now();
    const poll = () => {
      const u = univerRef.current;
      const snap = u ? getWorkbookSnapshot(u) : null;
      const loaded = snap?.sheets?.[SHEET_ID]?.cellData
        ? Object.keys(snap.sheets[SHEET_ID].cellData).length : 0;
      const waited = performance.now() - waitStart;
      if (loaded >= WINDOW * 0.99 || waited > 30000) {
        push(`createUnit+populate:  ${waited.toFixed(0)} ms   (model holds ${loaded.toLocaleString()} rows — NOT ${TOTAL.toLocaleString()})`);
        push(`heap after load:      ${mb(heap())} MB   (was ${mb(heapBefore)} MB before)`);
        push(`scrollbar spans:      ${TOTAL.toLocaleString()} rows`);
        push('→ Jump or scroll. Watch "VISIBLE write" ms — that is the felt latency.');
        attachScrollListener(univerRef.current);
      } else { setTimeout(poll, 100); }
    };
    requestAnimationFrame(() => requestAnimationFrame(poll));

    function attachScrollListener(u: Univer | null) {
      if (!u) return;
      const facade: any = getFacade(u);
      const seen = new Set<string>();
      let debounce: any = null;
      facade.onCommandExecuted?.((command: any) => {
        const id: string = command?.id ?? '';
        if (!/scroll/i.test(id)) return;
        if (!seen.has(id)) {
          seen.add(id);
          push(`[scroll cmd] ${id}  params=${JSON.stringify(command?.params ?? {}).slice(0, 140)}`);
        }
        const p = command?.params ?? {};
        const topRow: number | undefined = p.sheetViewStartRow ?? p.startRow ?? p.row;
        if (typeof topRow !== 'number') return;
        clearTimeout(debounce);
        debounce = setTimeout(() => {
          const before = loadedRef.current;
          const syncMs = ensureVisible(topRow, false);
          // Only log when the sync path actually wrote something.
          if (loadedRef.current.start !== before.start || loadedRef.current.end !== before.end) {
            push(`[auto] follow → row ${topRow.toLocaleString()}: VISIBLE write ${syncMs.toFixed(0)} ms`);
          }
        }, 40);
      });
    }
  }, [sheetData, push, ensureVisible]);

  return (
    <div style={{ display: 'flex', flexDirection: 'column', height: '100vh', fontFamily: 'monospace' }}>
      <div style={{ padding: 8, borderBottom: '1px solid #ccc', background: '#fafafa' }}>
        <strong>Univer WINDOWED bench v2</strong>{' '}
        <button onClick={run} style={{ margin: '0 4px', padding: '2px 8px' }}>reload</button>
        {[10_000, 50_000, 90_000, 99_000].map((n) => (
          <button key={n} onClick={() => jumpTo(n)} style={{ margin: '0 4px', padding: '2px 8px' }}>
            jump {n.toLocaleString()}
          </button>
        ))}
        <span style={{ marginLeft: 12 }}>window: <b>{windowLabel}</b></span>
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
