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

import '@univerjs/sheets/facade';

import DesignEnUS from '@univerjs/design/lib/locale/en-US';
import UIEnUS from '@univerjs/ui/lib/locale/en-US';
import SheetsEnUS from '@univerjs/sheets/lib/locale/en-US';
import SheetsUIEnUS from '@univerjs/sheets-ui/lib/locale/en-US';
import DocsUIEnUS from '@univerjs/docs-ui/lib/locale/en-US';

interface SpreadsheetShellProps {
  sheetData: any;
  onUniverReady?: (univer: Univer) => void;
}

const CONTAINER_ID = 'univer-spreadsheet-container';

// Normalise raw sheet_data JSON into the shape Univer expects.
const buildCleanData = (sheetData: any) => {
  const firstSheetId = sheetData?.sheets
    ? Object.keys(sheetData.sheets)[0]
    : 'sheet-1';

  const cleanData: any = {
    id: sheetData?.id || 'workbook-1',
    name: sheetData?.name || 'Sheet',
    sheetOrder: sheetData?.sheetOrder || [firstSheetId],
    sheets: {},
  };

  if (sheetData?.sheets) {
    for (const key of Object.keys(sheetData.sheets)) {
      const s = sheetData.sheets[key];
      cleanData.sheets[key] = {
        id: s.id,
        name: s.name,
        cellData: s.cellData ?? {},
        rowCount: s.rowCount || 1000,
        columnCount: s.columnCount || 20,
      };
    }
  }
  return cleanData;
};

export const SpreadsheetShell = ({ sheetData, onUniverReady }: SpreadsheetShellProps) => {
  const univerRef = useRef<Univer | null>(null);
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
          DocsUIEnUS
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
    univer.registerPlugin(UniverSheetsUIPlugin);
    univer.registerPlugin(UniverFindReplacePlugin);
    univer.registerPlugin(UniverSheetsFindReplacePlugin);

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
          const existing = instanceService.getAllUnitsForType(
            UniverInstanceType.UNIVER_SHEET
          );
          existing.forEach((wb: any) =>
            instanceService.disposeUnit(wb.getUnitId())
          );
          univer.createUnit(UniverInstanceType.UNIVER_SHEET, cleanData);
          console.log('[Univer] ✓ Sheet hot-swapped (no reload)');
        } else {
          // Fallback if injector is unavailable (should not happen in practice)
          console.warn('[Univer] IUniverInstanceService unavailable — skipping hot-swap');
        }
      } catch (e) {
        console.error('[Univer] Hot-swap failed:', e);
      }
    }
  }, [sheetData]);

  return (
    <div
      id={CONTAINER_ID}
      style={{ width: '100%', height: '100%', display: 'block' }}
    />
  );
};
