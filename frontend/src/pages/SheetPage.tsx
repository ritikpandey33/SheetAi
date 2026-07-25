import { useEffect, useState, useRef, useCallback } from 'react';
import { useParams } from 'react-router-dom';
import { SpreadsheetShell } from '../components/spreadsheet/SpreadsheetShell';
import { ChatPanel } from '../components/chat/ChatPanel';
import { useProjectStore } from '../stores/projectStore';
import { executeActions } from '../services/commandExecutor';
import type { ActionItem, ExecutionResult } from '../services/commandExecutor';
import {
  getSheetContext,
  getWorkbookSnapshot,
  resetFacade,
  onSheetMutation,
} from '../services/univerAdapter';
import api from '../services/api';
import {
  buildBaseSnapshot,
  fetchRows,
  WindowedSheetController,
} from '../services/windowedSheet';
import type { EditCapture } from '../services/windowedSheet';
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

type SaveStatus = 'saved' | 'unsaved' | 'saving' | 'error';

export const SheetPage = () => {
  const { projectId, sheetId } = useParams();
  const { projects } = useProjectStore();
  const [sheetData, setSheetData] = useState<any>(null);
  const [sheetName, setSheetName] = useState<string>('Loading...');
  const [error, setError] = useState<string | null>(null);
  const [saveStatus, setSaveStatus] = useState<SaveStatus>('saved');
  // Surfaced when a manual edit could NOT be persisted — the cell will revert,
  // so staying silent would be a phantom save.
  const [editNotice, setEditNotice] = useState<string | null>(null);

  const univerInstanceRef = useRef<Univer | null>(null);
  const sheetIdRef = useRef<string | null>(null);
  const dirtyRef = useRef(false);
  const savingRef = useRef(false);
  const saveTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const retryTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const disposeMutationRef = useRef<() => void>(() => {});
  // Set only for storage_mode="base_file" sheets; drives the windowed renderer.
  const baseMetaRef = useRef<{
    totalRows: number;
    colCount: number;
    columns: string[];
    loaded: { start: number; end: number; rowids: number[] };
  } | null>(null);
  const windowedRef = useRef<WindowedSheetController | null>(null);

  // Find project name
  const project = projects.find(p => p.id === projectId);
  const projectName = project ? project.name : 'Unknown Project';

  // ── Unified save pipeline ─────────────────────────────────────────────────
  // Every save (manual-edit debounce, AI action, retry, sheet-switch flush)
  // goes through saveNow(), so the status indicator is always truthful and
  // failures are never silent.

  const saveNow = useCallback(async (): Promise<boolean> => {
    const univer = univerInstanceRef.current;
    const id = sheetIdRef.current;
    if (!univer || !id) return false;

    if (saveTimerRef.current) {
      clearTimeout(saveTimerRef.current);
      saveTimerRef.current = null;
    }
    if (savingRef.current) {
      // A save is already in flight; the dirty flag makes it re-save after.
      dirtyRef.current = true;
      return false;
    }

    // Snapshot synchronously BEFORE any await — the Univer instance can be
    // disposed right after a sheet switch triggers a flush.
    const snapshot = getWorkbookSnapshot(univer);
    if (!snapshot) return false;

    savingRef.current = true;
    dirtyRef.current = false;
    setSaveStatus('saving');

    try {
      await api.patch(`/api/sheets/${id}`, { sheet_data: snapshot });
      savingRef.current = false;
      if (dirtyRef.current) {
        // Edits arrived while saving — save again shortly.
        setSaveStatus('unsaved');
        saveTimerRef.current = setTimeout(() => { saveTimerRef.current = null; saveNow(); }, 800);
      } else {
        setSaveStatus('saved');
      }
      return true;
    } catch (e) {
      console.error('[SheetPage] Save failed:', e);
      savingRef.current = false;
      dirtyRef.current = true;
      setSaveStatus('error');
      // Auto-retry — a failed save must never be the last word.
      if (retryTimerRef.current) clearTimeout(retryTimerRef.current);
      retryTimerRef.current = setTimeout(() => { retryTimerRef.current = null; saveNow(); }, 5000);
      return false;
    }
  }, []);

  const scheduleSave = useCallback((delayMs = 1500) => {
    dirtyRef.current = true;
    setSaveStatus((s) => (s === 'saving' || s === 'error' ? s : 'unsaved'));
    if (saveTimerRef.current) clearTimeout(saveTimerRef.current);
    saveTimerRef.current = setTimeout(() => {
      saveTimerRef.current = null;
      saveNow();
    }, delayMs);
  }, [saveNow]);

  // Warn before closing the tab with unsaved changes
  useEffect(() => {
    const handler = (e: BeforeUnloadEvent) => {
      if (dirtyRef.current || savingRef.current || windowedRef.current?.hasPendingEdits()) {
        e.preventDefault();
        e.returnValue = '';
      }
    };
    window.addEventListener('beforeunload', handler);
    return () => window.removeEventListener('beforeunload', handler);
  }, []);

  // Dispose the mutation listener + timers on unmount
  useEffect(() => {
    return () => {
      disposeMutationRef.current();
      windowedRef.current?.dispose();
      windowedRef.current = null;
      if (saveTimerRef.current) clearTimeout(saveTimerRef.current);
      if (retryTimerRef.current) clearTimeout(retryTimerRef.current);
    };
  }, []);

  // ── Sheet loading ────────────────────────────────────────────────────────

  const fetchSheet = useCallback(async () => {
    if (!sheetId) return;
    setError(null);
    setSheetData(null);   // ← null only on initial/sheet-switch load
    try {
      const response = await api.get(`/api/sheets/${sheetId}`);
      setSheetName(response.data.name);

      if (response.data.storage_mode === 'base_file') {
        // ── Base-file sheet: values live in a columnar file, not in a
        // document. Declare the full row count so the scrollbar is real, but
        // only populate a first window; WindowedSheetController streams the
        // rest as the viewport moves.
        const first = await fetchRows(sheetId, 0, 2000);
        // Headers + total come from the WINDOW (delta-aware): a dropped/renamed
        // column or a delete is reflected there, unlike the static base_*.
        const columns: string[] = first.columns ?? response.data.base_columns ?? [];
        const totalRows: number = first.total_rows ?? response.data.base_row_count ?? 0;
        baseMetaRef.current = {
          totalRows,
          colCount: Math.max(columns.length + 3, 26),
          columns,
          // rowids for the rows buildBaseSnapshot is about to paint — the seed
          // for the controller's position→__rowid map.
          loaded: { start: 1, end: 1 + first.rows.length, rowids: first.rowids ?? [] },
        };
        setSheetData(
          buildBaseSnapshot(response.data.name || 'Sheet', columns, totalRows, first)
        );
      } else {
        baseMetaRef.current = null;
        setSheetData(response.data.sheet_data);
      }

      setError(null);
      setSaveStatus('saved');
    } catch (err: any) {
      console.error("Failed to fetch sheet:", err);
      setError(getReadableErrorMessage(err.response?.data?.detail));
    }
  }, [sheetId]);

  useEffect(() => {
    sheetIdRef.current = sheetId ?? null;
    dirtyRef.current = false;
    fetchSheet();
    // Reset facade when switching sheets
    resetFacade();

    return () => {
      // Leaving this sheet — flush any pending edits before the instance is
      // torn down. saveNow() snapshots synchronously, so this is safe even
      // though the PATCH completes after cleanup.
      if (dirtyRef.current) {
        saveNow();
      }
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sheetId]);

  // Called after undo restore — silently updates sheet data IN PLACE.
  // Does NOT set sheetData to null so ChatPanel stays mounted (chat preserved).
  // The restore endpoint returns the restored state, so the common path needs
  // no refetch; the GET remains as fallback only.
  const handleSheetRestore = useCallback(async (restoredData?: any) => {
    if (!sheetId) return;
    try {
      const data = restoredData ?? (await api.get(`/api/sheets/${sheetId}`)).data.sheet_data;
      dirtyRef.current = false; // the restored DB state IS the saved state
      setSheetData(data);  // in-place update, no unmount
      setSaveStatus('saved');
      resetFacade();
    } catch (err: any) {
      console.error('[SheetPage] Restore re-fetch failed:', err);
    }
  }, [sheetId]);

  // A base-file sheet's data changed (AI write) or was undone. Refresh the
  // windowed view IN PLACE via the controller — NEVER remount Univer, which
  // would tear down the whole grid for a simple edit.
  const handleBaseDataChanged = useCallback(() => {
    windowedRef.current?.refresh();
  }, []);

  // Persist MANUAL cell edits on a base-file sheet as deltas. Each batch is one
  // write → one batch_id → one undo unit, exactly like an AI write.
  // Returns false on failure so the controller re-queues the batch.
  const flushBaseEdits = useCallback(async (capture: EditCapture): Promise<boolean> => {
    const id = sheetIdRef.current;
    if (!id) return false;
    const { edits, headerEdits, rejected } = capture;

    if (rejected.length) {
      // Never silently swallow an edit we couldn't map. The cell reverts on the
      // next repaint, so the user must be told rather than left believing it saved.
      console.warn('[SheetPage] edits not persisted:', rejected);
      setEditNotice(
        `${rejected.length} edit(s) couldn't be saved (${rejected[0].reason}).`
      );
    }
    if (!edits.length && !headerEdits.length) return true;

    setSaveStatus('saving');
    try {
      // Headers first: a rename must land before values keyed on the new name.
      for (const h of headerEdits) {
        await api.post(`/api/sheets/${id}/write`, {
          action: 'rename_header',
          params: { index: h.index, value: h.value },
        });
      }
      if (edits.length) {
        await api.post(`/api/sheets/${id}/write`, {
          action: 'set_cells_by_rowid',
          params: { edits },
        });
      }
      setSaveStatus('saved');
      // A header rename changes the schema every other read depends on, so the
      // grid must be repainted from truth. Value edits are already on screen.
      if (headerEdits.length) windowedRef.current?.refresh();
      return true;
    } catch (e: any) {
      console.error('[SheetPage] Manual edit save failed:', e);
      setSaveStatus('error');
      const detail = e?.response?.data?.detail;
      setEditNotice(
        detail ? `Edit not saved: ${getReadableErrorMessage(detail)}` : 'Edit could not be saved — retrying.'
      );
      return false;
    }
  }, []);

  // Callback when Univer is ready — also (re)attach the mutation listener so
  // MANUAL edits (typing, toolbar formatting, undo/redo) autosave. Previously
  // only AI actions saved; typed edits were lost on refresh.
  const handleUniverReady = useCallback((univer: Univer) => {
    univerInstanceRef.current = univer;
    disposeMutationRef.current();
    windowedRef.current?.dispose();
    windowedRef.current = null;

    const meta = baseMetaRef.current;
    if (meta && sheetId) {
      // Base-file sheets get the WINDOWED writer, never the whole-document
      // autosave: PATCHing a snapshot here would overwrite truth with a ~2k-row
      // window of it. Manual edits become deltas instead (see flushBaseEdits).
      const controller = new WindowedSheetController(
        univer, sheetId, meta.totalRows, meta.colCount, meta.columns, meta.loaded
      );
      controller.attach();
      controller.attachEditCapture(flushBaseEdits);
      windowedRef.current = controller;
      console.log('[SheetPage] Windowed renderer attached (base_file, edits → deltas)');
      return;
    }

    disposeMutationRef.current = onSheetMutation(univer, () => scheduleSave());
    console.log('[SheetPage] Univer instance ready (mutation autosave attached)');
  }, [scheduleSave, sheetId, flushBaseEdits]);

  // Get sheet context for GPT — reads from LIVE Univer state via Facade API
  const handleGetSheetContext = useCallback(() => {
    if (!univerInstanceRef.current) {
      return {
        headers: [], sample_rows: [], total_rows: 0, total_cols: 0,
        sheet_name: '', header_row: 1, mixed_type_columns: [],
      };
    }
    return getSheetContext(univerInstanceRef.current);
  }, []);

  // Flush pending autosaves before a chat message is sent, so the backend's
  // read_range/aggregate tools operate on CURRENT data, not a stale copy.
  // Bounded wait: chat must never hang on a stuck save.
  const flushPendingSaves = useCallback(async () => {
    for (let i = 0; i < 20 && savingRef.current; i++) {
      await new Promise((r) => setTimeout(r, 250));
    }
    if (dirtyRef.current || saveTimerRef.current) {
      await saveNow();
    }
  }, [saveNow]);

  // Execute AI actions on Univer, save, and return the REAL result so the
  // chat can render honest per-action chips instead of trusting the AI's
  // own claims of success.
  const handleActionsReceived = useCallback(
    async (actions: ActionItem[]): Promise<{ result: ExecutionResult; saved: boolean } | null> => {
      if (!univerInstanceRef.current || !sheetIdRef.current) return null;

      const result = executeActions(univerInstanceRef.current, actions);
      console.log('[SheetPage] Execution result:', result);

      let saved = false;
      if (result.succeeded > 0) {
        saved = await saveNow();
      } else if (result.total > 0) {
        // Every action failed — nothing changed, so do NOT autosave a
        // phantom "success" over the previous state.
        console.warn('[SheetPage] All actions failed — skipping autosave');
      }
      return { result, saved };
    },
    [saveNow]
  );

  // ── Save status indicator ────────────────────────────────────────────────
  const statusView: Record<SaveStatus, { text: string; className: string }> = {
    saved:   { text: 'Saved',                     className: 'text-text-muted' },
    unsaved: { text: 'Unsaved changes…',          className: 'text-amber-600' },
    saving:  { text: 'Saving…',                   className: 'text-text-muted' },
    error:   { text: '⚠ Save failed — retrying',  className: 'text-red-500' },
  };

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
        <div className="flex items-center gap-3">
          {editNotice && (
            <button
              onClick={() => setEditNotice(null)}
              className="text-[11px] text-amber-700 bg-amber-50 border border-amber-200 rounded px-2 py-0.5"
              title="Click to dismiss"
            >
              ⚠ {editNotice}
            </button>
          )}
          <span className={`text-[11px] ${statusView[saveStatus].className}`} title="Autosave status">
            {statusView[saveStatus].text}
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
            onBeforeSend={flushPendingSaves}
            onActionsReceived={handleActionsReceived}
            onSheetRestore={handleSheetRestore}
            onDataChanged={handleBaseDataChanged}
          />
        )}
      </div>
    </div>
  );
};
