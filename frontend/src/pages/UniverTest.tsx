import { useEffect, useRef } from 'react';
import '@univerjs/design/lib/index.css';
import '@univerjs/ui/lib/index.css';
import '@univerjs/docs-ui/lib/index.css';
import '@univerjs/sheets-ui/lib/index.css';

import { Univer, UniverInstanceType, LocaleType, merge } from '@univerjs/core';
import { UniverRenderEnginePlugin } from '@univerjs/engine-render';
import { UniverFormulaEnginePlugin } from '@univerjs/engine-formula';
import { UniverUIPlugin } from '@univerjs/ui';
import { UniverSheetsPlugin } from '@univerjs/sheets';
import { UniverSheetsUIPlugin } from '@univerjs/sheets-ui';
import { UniverDocsPlugin } from '@univerjs/docs';
import { UniverDocsUIPlugin } from '@univerjs/docs-ui';
import { UniverSheetsFormulaPlugin } from '@univerjs/sheets-formula';
import { UniverSheetsFormulaUIPlugin } from '@univerjs/sheets-formula-ui';

import DesignEnUS from '@univerjs/design/lib/locale/en-US';
import UIEnUS from '@univerjs/ui/lib/locale/en-US';
import SheetsEnUS from '@univerjs/sheets/lib/locale/en-US';
import SheetsUIEnUS from '@univerjs/sheets-ui/lib/locale/en-US';
import DocsUIEnUS from '@univerjs/docs-ui/lib/locale/en-US';

const MOCK_DATA = {
  id: 'test-workbook',
  name: 'Test Workbook',
  sheetOrder: ['test-sheet-1'],
  sheets: {
    'test-sheet-1': {
      id: 'test-sheet-1',
      name: 'Test Data',
      cellData: {
        '0': { '0': { v: 'Header A' }, '1': { v: 'Header B' }, '2': { v: 'Header C' } },
        '1': { '0': { v: 'Row 1 Col A' }, '1': { v: 'Row 1 Col B' }, '2': { v: 'Row 1 Col C' } },
        '2': { '0': { v: 'Row 2 Col A' }, '1': { v: 'Row 2 Col B' }, '2': { v: 'Row 2 Col C' } },
      },
      rowCount: 100,
      columnCount: 10,
    },
  },
};

export default function UniverTest() {
  const containerRef = useRef<HTMLDivElement>(null);
  const univerRef = useRef<Univer | null>(null);

  useEffect(() => {
    if (!containerRef.current) return;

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
      container: containerRef.current,
      header: true,
      toolbar: true,
      footer: true,
    });
    univer.registerPlugin(UniverDocsPlugin, { hasScroll: false });
    univer.registerPlugin(UniverDocsUIPlugin);
    univer.registerPlugin(UniverSheetsPlugin);
    univer.registerPlugin(UniverSheetsUIPlugin);
    univer.registerPlugin(UniverSheetsFormulaPlugin);
    univer.registerPlugin(UniverSheetsFormulaUIPlugin);

    univer.createUnit(UniverInstanceType.UNIVER_SHEET, MOCK_DATA);
    console.log('[UniverTest] ✓ Initialized successfully');

    return () => {
      univerRef.current?.dispose();
      univerRef.current = null;
    };
  }, []);

  return (
    <div style={{ width: '100vw', height: '100vh', display: 'flex', flexDirection: 'column' }}>
      <h2 style={{ padding: 8, margin: 0, background: '#333', color: '#fff', fontSize: 14 }}>
        Univer Standalone Test Page
      </h2>
      <div ref={containerRef} style={{ flex: 1, width: '100%' }} />
    </div>
  );
}
