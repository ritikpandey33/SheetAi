import { useEffect, useRef } from 'react';
import '@univerjs/design/lib/index.css';
import '@univerjs/ui/lib/index.css';
import '@univerjs/docs-ui/lib/index.css';
import '@univerjs/sheets-ui/lib/index.css';

import {
  Univer,
  UniverInstanceType,
  LocaleType,
  merge,
  IUniverInstanceService,
} from '@univerjs/core';
import { UniverRenderEnginePlugin } from '@univerjs/engine-render';
import { UniverFormulaEnginePlugin } from '@univerjs/engine-formula';
import { UniverUIPlugin } from '@univerjs/ui';
import { UniverSheetsPlugin } from '@univerjs/sheets';
import { UniverSheetsUIPlugin } from '@univerjs/sheets-ui';
import { UniverDocsPlugin } from '@univerjs/docs';
import { UniverDocsUIPlugin } from '@univerjs/docs-ui';
import { UniverFindReplacePlugin } from '@univerjs/find-replace';
import { UniverSheetsFindReplacePlugin } from '@univerjs/sheets-find-replace';
// The formula plugins are REQUIRED for cell editing: sheets-formula-ui is what
// registers the editor component (EMBEDDING_FORMULA_EDITOR_COMPONENT_KEY) that
// sheets-ui's cell editor and formula bar render. Without them, double-click
// silently does nothing and the formula bar stays empty.
import { UniverSheetsFormulaPlugin } from '@univerjs/sheets-formula';
import { UniverSheetsFormulaUIPlugin } from '@univerjs/sheets-formula-ui';
import { UniverSheetsSortPlugin } from '@univerjs/sheets-sort';
import { UniverSheetsSortUIPlugin } from '@univerjs/sheets-sort-ui';

import '@univerjs/sheets/facade';
// Adds createMenu / registerComponent, for the "sheet only" toolbar button.
import '@univerjs/ui/facade';
import { FUniver } from '@univerjs/core/facade';
import { FullscreenIcon } from '@univerjs/icons';
// Adds FRange.sort() — required by the sort_range AI action
import '@univerjs/sheets-sort/facade';

import DesignEnUS from '@univerjs/design/lib/locale/en-US';
import UIEnUS from '@univerjs/ui/lib/locale/en-US';
import SheetsEnUS from '@univerjs/sheets/lib/locale/en-US';
import SheetsUIEnUS from '@univerjs/sheets-ui/lib/locale/en-US';
import DocsUIEnUS from '@univerjs/docs-ui/lib/locale/en-US';
import SheetsFormulaUIEnUS from '@univerjs/sheets-formula-ui/locale/en-US';
import SheetsSortUIEnUS from '@univerjs/sheets-sort-ui/locale/en-US';

interface SpreadsheetShellProps {
  sheetData: any;
  onUniverReady?: (univer: Univer) => void;
  /** The toolbar's "sheet only" button: hide everything but the grid and
   *  the assistant. Absent = no button. */
  onToggleSheetOnly?: () => void;
}

const CONTAINER_ID = 'univer-spreadsheet-container';

// Normalise raw sheet_data JSON into the shape Univer expects.
// Two shapes exist in the DB: the PDF parser writes a dict keyed by sheet id
// (plus sheetOrder), while templates write `{"sheets": [...]}` as an ARRAY.
// Univer requires the sheets map keys, each sheet's `id`, and sheetOrder to
// all agree — any mismatch renders a degenerate one-cell grid.
const buildCleanData = (sheetData: any) => {
  const cleanData: any = {
    id: sheetData?.id || 'workbook-1',
    name: sheetData?.name || 'Sheet',
    sheetOrder: [] as string[],
    sheets: {} as Record<string, any>,
  };

  const rawSheets = sheetData?.sheets;
  const entries: any[] = Array.isArray(rawSheets)
    ? rawSheets
    : rawSheets
      ? Object.entries(rawSheets).map(([key, s]: [string, any]) => ({
          ...(s as object),
          id: s?.id || key,
        }))
      : [];

  entries.forEach((s: any, i: number) => {
    const id = s?.id || `sheet-${i + 1}`;
    cleanData.sheets[id] = {
      id,
      name: s?.name || `Sheet ${i + 1}`,
      cellData: s?.cellData ?? {},
      rowCount: s?.rowCount || 1000,
      columnCount: s?.columnCount || 20,
    };
  });

  // Keep the declared order only when it references every normalised sheet
  const declared = Array.isArray(sheetData?.sheetOrder)
    ? sheetData.sheetOrder.filter((id: string) => cleanData.sheets[id])
    : [];
  cleanData.sheetOrder =
    declared.length === Object.keys(cleanData.sheets).length && declared.length > 0
      ? declared
      : Object.keys(cleanData.sheets);

  return cleanData;
};

export const SpreadsheetShell = ({ sheetData, onUniverReady, onToggleSheetOnly }: SpreadsheetShellProps) => {
  const univerRef = useRef<Univer | null>(null);
  // The menu is registered once with Univer; the latest callback is read at click time.
  const sheetOnlyRef = useRef(onToggleSheetOnly);
  sheetOnlyRef.current = onToggleSheetOnly;
  // true after the first workbook unit has been created
  const unitCreatedRef = useRef(false);

  // ── Effect 1: Create the Univer instance ONCE on mount ──────────────
  // Plugins and the render engine are expensive to initialise; we never
  // tear them down except on actual unmount.
  useEffect(() => {
    const container = document.getElementById(CONTAINER_ID);
    if (!container) {
      console.error('[Univer] Container not found');
      return;
    }

    const univer = new Univer({
      locale: LocaleType.EN_US,
      locales: {
        [LocaleType.EN_US]: merge(
          {},
          DesignEnUS,
          UIEnUS,
          SheetsEnUS,
          SheetsUIEnUS,
          DocsUIEnUS,
          SheetsFormulaUIEnUS,
          SheetsSortUIEnUS
        ),
      },
    });
    univerRef.current = univer;

    univer.registerPlugin(UniverRenderEnginePlugin);
    univer.registerPlugin(UniverFormulaEnginePlugin);
    univer.registerPlugin(UniverUIPlugin, {
      container: CONTAINER_ID,
      header: true,
      toolbar: true,
      footer: true,
    });
    univer.registerPlugin(UniverDocsPlugin, { hasScroll: false });
    univer.registerPlugin(UniverDocsUIPlugin);
    univer.registerPlugin(UniverSheetsPlugin);
    // Every value in a base file is stored as text by design (see backend
    // ingest.py) and typed at read time, so Univer's "Number stored as text"
    // corner marks and hover alert would flag nearly every number in every
    // sheet. They are noise here, not a finding.
    univer.registerPlugin(UniverSheetsUIPlugin, {
      disableForceStringAlert: true,
      disableForceStringMark: true,
    });
    univer.registerPlugin(UniverSheetsFormulaPlugin);
    univer.registerPlugin(UniverSheetsFormulaUIPlugin);
    univer.registerPlugin(UniverSheetsSortPlugin);
    univer.registerPlugin(UniverSheetsSortUIPlugin);
    univer.registerPlugin(UniverFindReplacePlugin);
    univer.registerPlugin(UniverSheetsFindReplacePlugin);

    // "Sheet only": a button at the end of the toolbar's Start group.
    if (sheetOnlyRef.current) {
      try {
        const api = FUniver.newAPI(univer);
        api.registerComponent('SheetAiSheetOnlyIcon', FullscreenIcon);
        api
          .createMenu({
            id: 'sheetai.sheet-only',
            title: '',
            tooltip: 'Sheet only — hide everything but the grid and the assistant (Esc to leave)',
            icon: 'SheetAiSheetOnlyIcon',
            action: () => sheetOnlyRef.current?.(),
          })
          .appendTo('ribbon.start.others');
      } catch (e) {
        // A Univer upgrade that moves this API must not take the sheet down;
        // the button is a convenience, the page header has the same toggle.
        console.warn('[Univer] could not add the sheet-only button', e);
      }
    }

    // Notify SheetPage so it can store the instance for Facade API calls.
    onUniverReady?.(univer);

    return () => {
      univerRef.current?.dispose();
      univerRef.current = null;
      unitCreatedRef.current = false;
    };
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  // ── Effect 2: Load / hot-swap the workbook when sheetData changes ────
  // First call: createUnit normally.
  // Subsequent calls (e.g. after undo restore): dispose only the workbook
  // unit via IUniverInstanceService, then create a new one.  The Univer
  // instance itself (plugins, render engine) stays alive — no flicker.
  useEffect(() => {
    const univer = univerRef.current;
    if (!univer || !sheetData) return;

    const cleanData = buildCleanData(sheetData);

    if (!unitCreatedRef.current) {
      // ── Initial load ──
      try {
        univer.createUnit(UniverInstanceType.UNIVER_SHEET, cleanData);
        unitCreatedRef.current = true;
        console.log('[Univer] ✓ Sheet created');
      } catch (e) {
        console.error('[Univer] Failed to create unit:', e);
      }
    } else {
      // ── Hot-swap after undo / data refresh ──
      // Access IUniverInstanceService through the DI injector to dispose
      // the current workbook without touching plugins.
      try {
        const injector = (univer as any)._injector;
        const instanceService: IUniverInstanceService | null =
          injector?.get(IUniverInstanceService) ?? null;

        if (instanceService) {
          const t0 = performance.now();
          const existing = instanceService.getAllUnitsForType(
            UniverInstanceType.UNIVER_SHEET
          );
          existing.forEach((wb: any) =>
            instanceService.disposeUnit(wb.getUnitId())
          );
          const t1 = performance.now();
          univer.createUnit(UniverInstanceType.UNIVER_SHEET, cleanData);
          console.log(
            `[Univer] ✓ Sheet hot-swapped (dispose ${(t1 - t0).toFixed(0)}ms, createUnit ${(performance.now() - t1).toFixed(0)}ms)`
          );
        } else {
          // Fallback if injector is unavailable (should not happen in practice)
          console.warn('[Univer] IUniverInstanceService unavailable — skipping hot-swap');
        }
      } catch (e) {
        console.error('[Univer] Hot-swap failed:', e);
      }
    }
  }, [sheetData]);

  // ── Effect 3: reflow when the CONTAINER resizes, not just the window ──
  //
  // Univer's canvas listens for window resize. Dragging the chat divider (or
  // toggling fullscreen) changes this container's width without any window
  // event, so the canvas keeps its old width and the grid is left clipped with
  // a dead strip beside it.
  //
  // A synthetic resize event is what Univer already knows how to handle, so it
  // beats reaching into the render engine's internals. Coalesced through rAF:
  // a drag fires the observer on every frame otherwise.
  useEffect(() => {
    const el = document.getElementById(CONTAINER_ID);
    if (!el || typeof ResizeObserver === 'undefined') return;
    let queued = 0;
    const observer = new ResizeObserver(() => {
      if (queued) return;
      queued = requestAnimationFrame(() => {
        queued = 0;
        window.dispatchEvent(new Event('resize'));
      });
    });
    observer.observe(el);
    return () => {
      if (queued) cancelAnimationFrame(queued);
      observer.disconnect();
    };
  }, []);

  return (
    <div
      id={CONTAINER_ID}
      style={{ width: '100%', height: '100%', display: 'block' }}
    />
  );
};
