import { useEffect, useState, useRef, useCallback } from 'react';
import { useParams } from 'react-router-dom';
import { SpreadsheetShell } from '../components/spreadsheet/SpreadsheetShell';
import { ChatPanel } from '../components/chat/ChatPanel';
import { useProjectStore } from '../stores/projectStore';
import { executeActions } from '../services/commandExecutor';
import { getSheetContext, getWorkbookSnapshot, resetFacade } from '../services/univerAdapter';
import api from '../services/api';
import type { Univer } from '@univerjs/core';

const getReadableErrorMessage = (detail: unknown) => {
  if (typeof detail === 'string' && detail.trim()) {
    return detail;
  }

  if (Array.isArray(detail)) {
    return detail
      .map((item) => {
        if (typeof item === 'string') return item;
        if (item && typeof item === 'object' && 'msg' in item) {
          return String(item.msg);
        }
        return JSON.stringify(item);
      })
      .join(', ');
  }

  if (detail && typeof detail === 'object') {
    if ('msg' in detail) {
      return String(detail.msg);
    }

    return JSON.stringify(detail);
  }

  return 'Failed to load spreadsheet data';
};

export const SheetPage = () => {
  const { projectId, sheetId } = useParams();
  const { projects } = useProjectStore();
  const [sheetData, setSheetData] = useState<any>(null);
  const [sheetName, setSheetName] = useState<string>('Loading...');
  const [error, setError] = useState<string | null>(null);
  const univerInstanceRef = useRef<Univer | null>(null);

  // Find project name
  const project = projects.find(p => p.id === projectId);
  const projectName = project ? project.name : 'Unknown Project';

  const fetchSheet = useCallback(async () => {
    if (!sheetId) return;
    setError(null);
    setSheetData(null);   // ← null only on initial/sheet-switch load
    try {
      const response = await api.get(`/api/sheets/${sheetId}`);
      setSheetName(response.data.name);
      setSheetData(response.data.sheet_data);
      setError(null);
    } catch (err: any) {
      console.error("Failed to fetch sheet:", err);
      setError(getReadableErrorMessage(err.response?.data?.detail));
    }
  }, [sheetId]);

  useEffect(() => {
    fetchSheet();
    // Reset facade when switching sheets
    resetFacade();
  }, [sheetId]);

  // Called after undo restore — silently updates sheet data IN PLACE.
  // Does NOT set sheetData to null so ChatPanel stays mounted (chat preserved).
  const handleSheetRestore = useCallback(async () => {
    if (!sheetId) return;
    try {
      const response = await api.get(`/api/sheets/${sheetId}`);
      setSheetData(response.data.sheet_data);  // in-place update, no unmount
      resetFacade();
    } catch (err: any) {
      console.error('[SheetPage] Restore re-fetch failed:', err);
    }
  }, [sheetId]);


  // Callback when Univer is ready
  const handleUniverReady = useCallback((univer: Univer) => {
    univerInstanceRef.current = univer;
    console.log('[SheetPage] Univer instance ready');
  }, []);

  // Get sheet context for GPT — reads from LIVE Univer state via Facade API
  const handleGetSheetContext = useCallback(() => {
    if (!univerInstanceRef.current) {
      return { headers: [], sample_rows: [] };
    }
    return getSheetContext(univerInstanceRef.current);
  }, []);

  // Execute AI actions on Univer and autosave
  const handleActionsReceived = useCallback(
    async (actions: { name: string; params: Record<string, any> }[]) => {
      if (!univerInstanceRef.current || !sheetId) return;

      // Execute actions on Univer via Facade API
      const result = executeActions(univerInstanceRef.current, actions);
      console.log('[SheetPage] Execution result:', result);

      // Autosave: get snapshot from Facade API and PATCH to backend
      try {
        const snapshot = getWorkbookSnapshot(univerInstanceRef.current);
        if (snapshot) {
          await api.patch(`/api/sheets/${sheetId}`, {
            sheet_data: snapshot,
          });
          console.log('[SheetPage] Sheet autosaved');
        }
      } catch (e) {
        console.error('[SheetPage] Autosave failed:', e);
      }
    },
    [sheetId]
  );

  return (
    <div className="flex flex-1 min-h-0 w-full flex-col bg-white">
      {/* Top header bar for the sheet */}
      <div className="h-12 border-b border-border flex items-center px-4 justify-between bg-white shrink-0 shadow-sm z-10">
        <div className="flex items-center gap-3">
          <span className="text-[13px] font-medium text-text-primary bg-hover px-2 py-1 rounded-md">
            {projectName}
          </span>
          <span className="text-border-input">/</span>
          <span className="text-[13px] font-medium text-text-secondary">
            {sheetName}
          </span>
        </div>
      </div>
      
      {/* Main content area: spreadsheet + chat panel */}
      <div className="flex flex-1 min-h-0 w-full">
        {/* Spreadsheet area */}
        <div className="flex flex-1 min-h-0 min-w-0">
          {error ? (
            <div className="flex flex-1 items-center justify-center text-red-500 text-sm">
              {error}
            </div>
          ) : !sheetData ? (
            <div className="flex flex-1 items-center justify-center text-text-muted text-sm">
              <div className="flex items-center gap-2">
                <div className="w-4 h-4 rounded-full border-2 border-accent-green border-t-transparent animate-spin" />
                Loading spreadsheet data...
              </div>
            </div>
          ) : (
            <SpreadsheetShell
              sheetData={sheetData}
              onUniverReady={handleUniverReady}
            />
          )}
        </div>

        {/* AI Chat Panel */}
        {sheetId && sheetData && (
          <ChatPanel
            sheetId={sheetId}
            getSheetContext={handleGetSheetContext}
            onActionsReceived={handleActionsReceived}
            onSheetRestore={handleSheetRestore}
          />
        )}
      </div>
    </div>
  );
};
