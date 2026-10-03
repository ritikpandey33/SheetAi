import { useEffect, useState, useRef, useCallback } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { SpreadsheetShell } from '../components/spreadsheet/SpreadsheetShell';
import { ExportButton } from '../components/spreadsheet/ExportButton';
import { ChatPanel } from '../components/chat/ChatPanel';
import { useChatLayout, ChatResizeHandle, ChatReopenButton } from '../components/chat/ChatDock';
import { AttachmentBar } from '../components/spreadsheet/AttachmentBar';
import { ScanPanel } from '../components/spreadsheet/ScanPanel';
import { WorkflowModal } from '../components/spreadsheet/WorkflowModal';
import { useUiStore } from '../stores/uiStore';
import {
  attachFile,
  attachErrorMessage,
  removeAttachment,
  type Attachment,
} from '../services/attachments';
import { useProjectStore } from '../stores/projectStore';
import { executeActions } from '../services/commandExecutor';
import type { ActionItem, ExecutionResult } from '../services/commandExecutor';
import { getSheetContext, resetFacade } from '../services/univerAdapter';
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
  const navigate = useNavigate();
  const { projects } = useProjectStore();
  const [sheetData, setSheetData] = useState<any>(null);
  const [sheetName, setSheetName] = useState<string>('Loading...');
  const [error, setError] = useState<string | null>(null);
  const [saveStatus, setSaveStatus] = useState<SaveStatus>('saved');
  // Surfaced when a manual edit could NOT be persisted — the cell will revert,
  // so staying silent would be a phantom save.
  const [editNotice, setEditNotice] = useState<string | null>(null);

  // Width / fullscreen / hidden for the chat panel, persisted across sessions.
  const chat = useChatLayout();

  // Focus mode hides the projects sidebar and the top nav, so the sheet and
  // chat get the whole window. Lives in a store because the chrome it hides is
  // rendered by Layout, above this page.
  const focusMode = useUiStore((s) => s.focusMode);
  const setFocusMode = useUiStore((s) => s.setFocusMode);
  // Sheet only goes one step further: the sheet header and findings bar go
  // too, leaving Univer and the assistant. Toggled from Univer's own toolbar.
  const sheetOnly = useUiStore((s) => s.sheetOnly);
  const setSheetOnly = useUiStore((s) => s.setSheetOnly);
  const toggleSheetOnly = useCallback(
    () => setSheetOnly(!useUiStore.getState().sheetOnly),
    [setSheetOnly]
  );

  // Leaving the sheet must always restore the nav — otherwise the Dashboard
  // renders with no way to navigate anywhere and the app looks broken.
  useEffect(
    () => () => {
      setFocusMode(false);
      setSheetOnly(false);
    },
    [setFocusMode, setSheetOnly]
  );

  // Extra tables attached to this sheet. They live server-side in the same
  // DuckDB connection as the sheet, so the AI can JOIN them.
  const [attachments, setAttachments] = useState<Attachment[]>([]);
  const [attaching, setAttaching] = useState<string | null>(null);
  const [attachError, setAttachError] = useState<string | null>(null);
  const [dragging, setDragging] = useState(false);

  // The scan re-runs whenever the data changes — a report describing the state
  // before a fix is worse than none, because the user has been told it is
  // current.
  const [scanKey, setScanKey] = useState(0);
  const [showWorkflows, setShowWorkflows] = useState(false);
  const [sheetMenu, setSheetMenu] = useState(false);
  // A finding's Fix button fills the composer. The nonce lets the same finding
  // be clicked twice.
  const [chatPrefill, setChatPrefill] = useState<
    { text: string; goalMode?: boolean; nonce: number } | null
  >(null);

  const univerInstanceRef = useRef<Univer | null>(null);
  const sheetIdRef = useRef<string | null>(null);
  // Set only for storage_mode="base_file" sheets; drives the windowed renderer.
  // The sheet's formatting rules. Held here so the controller can be given them
  // whenever Univer remounts — formatting is derived on every paint, not stored
  // per cell, so it has to be re-supplied rather than re-fetched.
  const formatRulesRef = useRef<any[]>([]);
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

  // Warn before closing the tab with unsaved changes
  useEffect(() => {
    const handler = (e: BeforeUnloadEvent) => {
      if (windowedRef.current?.hasPendingEdits()) {
        e.preventDefault();
        e.returnValue = '';
      }
    };
    window.addEventListener('beforeunload', handler);
    return () => window.removeEventListener('beforeunload', handler);
  }, []);

  // Ctrl+/ toggles the panel, Esc leaves fullscreen. Both are for the same
  // moment: the answer is read, and the grid is what you now want to look at.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key === '/') {
        e.preventDefault();
        chat.setMode(chat.mode === 'hidden' ? 'normal' : 'hidden');
      } else if ((e.ctrlKey || e.metaKey) && e.shiftKey && e.key.toLowerCase() === 'f') {
        e.preventDefault();
        setFocusMode(!focusMode);
      } else if (e.key === 'Escape') {
        // Escape inside a text field (the composer, a cell being edited) is
        // that field's — cancelling an edit must not also drop the layout.
        const t = e.target as HTMLElement | null;
        if (t && (t.isContentEditable || t.tagName === 'INPUT' || t.tagName === 'TEXTAREA')) return;
        // Layered on purpose: Escape backs out of one thing at a time, the
        // innermost first, rather than dumping the user all the way out.
        if (chat.mode === 'full') chat.setMode('normal');
        else if (sheetOnly) setSheetOnly(false);
        else if (focusMode) setFocusMode(false);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [chat.mode, chat.setMode, focusMode, setFocusMode, sheetOnly, setSheetOnly]);

  // Dispose the mutation listener + timers on unmount
  useEffect(() => {
    return () => {
      windowedRef.current?.dispose();
      windowedRef.current = null;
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
      // Attachments arrive with the sheet rather than on a second request —
      // they are needed on first paint, not on demand.
      setAttachments(response.data.attachments ?? []);

      // Values live in a columnar base file, not a document. Declare the full
      // row count so the scrollbar is real, but only populate a first window;
      // WindowedSheetController streams the rest as the viewport moves.
      {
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
        formatRulesRef.current = response.data.format_rules ?? [];
        setSheetData(
          buildBaseSnapshot(response.data.name || 'Sheet', columns, totalRows, first)
        );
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
    fetchSheet();
    // Reset facade when switching sheets
    resetFacade();

    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sheetId]);

  // A base-file sheet's data changed (AI write) or was undone. Refresh the
  // windowed view IN PLACE via the controller — NEVER remount Univer, which
  // would tear down the whole grid for a simple edit.
  const handleBaseDataChanged = useCallback(() => {
    windowedRef.current?.refresh();
    // Re-scan: a report describing the state BEFORE a fix is worse than none,
    // because the user has been told it is current.
    setScanKey((k) => k + 1);
  }, []);

  /** New formatting rules from the AI — store and apply without a refetch. */
  const handleFormatRules = useCallback((rules: any[]) => {
    formatRulesRef.current = rules ?? [];
    windowedRef.current?.setFormatRules(formatRulesRef.current);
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

  // Callback when Univer is ready — mount the windowed renderer. Manual edits
  // are captured and written as DELTAS (flushBaseEdits); there is no
  // whole-document autosave, because saving a snapshot here would overwrite
  // truth with the ~2k-row window currently painted.
  const handleUniverReady = useCallback((univer: Univer) => {
    univerInstanceRef.current = univer;
    windowedRef.current?.dispose();
    windowedRef.current = null;

    const meta = baseMetaRef.current;
    if (!meta || !sheetId) return;

    const controller = new WindowedSheetController(
      univer, sheetId, meta.totalRows, meta.colCount, meta.columns, meta.loaded
    );
    controller.attach();
    controller.attachEditCapture(flushBaseEdits);
    controller.setFormatRules(formatRulesRef.current);
    windowedRef.current = controller;
    console.log('[SheetPage] Windowed renderer attached (edits → deltas)');
  }, [sheetId, flushBaseEdits]);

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

  // Flush pending manual edits before a chat message is sent, so run_sql reads
  // CURRENT data rather than a stale copy. Bounded: chat must never hang.
  const flushPendingSaves = useCallback(async () => {
    await windowedRef.current?.flushPendingEdits();
  }, []);

  // Execute AI actions on Univer, save, and return the REAL result so the
  // chat can render honest per-action chips instead of trusting the AI's
  // own claims of success.
  const handleActionsReceived = useCallback(
    async (actions: ActionItem[]): Promise<{ result: ExecutionResult; saved: boolean } | null> => {
      if (!univerInstanceRef.current || !sheetIdRef.current) return null;

      // Only FORMATTING reaches the client now — data changes are SQL and are
      // already committed as deltas server-side before this runs.
      const result = executeActions(univerInstanceRef.current, actions);
      console.log('[SheetPage] Execution result:', result);
      return { result, saved: result.succeeded > 0 };
    },
    []
  );

  // ── Attachments ──────────────────────────────────────────────────────────

  const handleAttach = useCallback(
    async (files: File[]) => {
      if (!sheetId || !files.length) return;
      setAttachError(null);
      // One at a time and sequential: each upload rebuilds the sheet's DuckDB
      // projection server-side, so firing three at once would pay for three
      // rebuilds and race over the same cache entry.
      for (const file of files) {
        setAttaching(file.name);
        try {
          const added = await attachFile(sheetId, file);
          setAttachments((prev) => [...prev, added]);
        } catch (e) {
          setAttachError(attachErrorMessage(e));
          break;
        } finally {
          setAttaching(null);
        }
      }
    },
    [sheetId]
  );

  const handleRemoveAttachment = useCallback(
    async (a: Attachment) => {
      if (!sheetId) return;
      // Optimistic: the row is gone from the user's point of view the moment
      // they click. Restored if the server disagrees.
      setAttachments((prev) => prev.filter((x) => x.id !== a.id));
      try {
        await removeAttachment(sheetId, a.id);
      } catch (e) {
        setAttachments((prev) => [...prev, a]);
        setAttachError(attachErrorMessage(e));
      }
    },
    [sheetId]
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
      <div className={`h-12 border-b border-border flex items-center px-4 justify-between bg-white shrink-0 shadow-sm z-10 ${sheetOnly ? 'hidden' : ''}`}>
        <div className="flex items-center gap-1.5 min-w-0 text-[13px]">
          {/* Breadcrumb. In focus mode this bar is the ONLY navigation left on
              screen, so every part of it leaves focus mode on the way out. */}
          <button
            onClick={() => {
              setFocusMode(false);
              navigate('/');
            }}
            className="text-text-muted hover:text-text-primary shrink-0"
          >
            Projects
          </button>
          <span className="text-text-muted">›</span>
          <button
            onClick={() => {
              setFocusMode(false);
              navigate(`/projects/${projectId}`);
            }}
            className="text-text-muted hover:text-text-primary truncate max-w-[200px]"
          >
            {projectName}
          </button>
          <span className="text-text-muted">›</span>
          {/* Jump to another sheet in the same project without going back. */}
          <div className="relative min-w-0">
            <button
              onClick={() => setSheetMenu((o) => !o)}
              className="flex items-center gap-1 font-medium text-text-primary hover:bg-hover rounded-md px-1.5 py-1 min-w-0"
              title="Switch sheet"
            >
              <span className="truncate max-w-[380px]">{sheetName}</span>
              {(project?.sheets?.length ?? 0) > 1 && (
                <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" className="shrink-0 text-text-muted">
                  <polyline points="6 9 12 15 18 9" />
                </svg>
              )}
            </button>
            {sheetMenu && (project?.sheets?.length ?? 0) > 1 && (
              <>
                <div className="fixed inset-0 z-40" onClick={() => setSheetMenu(false)} />
                <div className="absolute left-0 top-9 z-50 bg-white border border-border rounded-lg shadow-lg py-1 min-w-[260px] max-h-80 overflow-y-auto">
                  {project!.sheets.map((s) => (
                    <button
                      key={s.id}
                      onClick={() => {
                        setSheetMenu(false);
                        navigate(`/projects/${projectId}/sheets/${s.id}`);
                      }}
                      className={`block w-full text-left px-3 py-2 text-[12.5px] truncate hover:bg-hover ${
                        s.id === sheetId ? 'text-brand font-medium' : 'text-text-primary'
                      }`}
                    >
                      {s.name}
                    </button>
                  ))}
                </div>
              </>
            )}
          </div>
        </div>
        <div className="flex items-center gap-3 shrink-0">
          {/* Focus mode: hide the projects panel and the top nav so the grid
              gets the window. The sheet is what people came to look at; by
              default it renders in whatever is left over after three panels
              have taken their share. */}
          <button
            onClick={() => setFocusMode(!focusMode)}
            className={`flex items-center gap-1.5 text-[12px] font-medium border rounded-md px-2.5 py-1 transition-colors ${
              focusMode
                ? 'border-accent-green text-accent-green bg-accent-green/5'
                : 'border-border text-text-secondary hover:text-text-primary hover:bg-hover'
            }`}
            title={
              focusMode
                ? 'Exit focus mode (Esc) — brings back the projects panel and top nav'
                : 'Focus mode (Ctrl+Shift+F) — hide the projects panel and top nav'
            }
            aria-pressed={focusMode}
          >
            {focusMode ? (
              <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                <polyline points="4 14 10 14 10 20" />
                <polyline points="20 10 14 10 14 4" />
                <line x1="14" y1="10" x2="21" y2="3" />
                <line x1="3" y1="21" x2="10" y2="14" />
              </svg>
            ) : (
              <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                <polyline points="15 3 21 3 21 9" />
                <polyline points="9 21 3 21 3 15" />
                <line x1="21" y1="3" x2="14" y2="10" />
                <line x1="3" y1="21" x2="10" y2="14" />
              </svg>
            )}
            {focusMode ? 'Exit focus' : 'Focus'}
          </button>
          {sheetId && sheetData && (
            <button
              onClick={() => setShowWorkflows(true)}
              className="flex items-center gap-1.5 text-[12px] font-medium text-text-secondary hover:text-text-primary border border-border rounded-md px-2.5 py-1 hover:bg-hover"
              title="Save what you've done here, or replay a saved sequence on this sheet"
            >
              <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                <polyline points="17 1 21 5 17 9" />
                <path d="M3 11V9a4 4 0 0 1 4-4h14" />
                <polyline points="7 23 3 19 7 15" />
                <path d="M21 13v2a4 4 0 0 1-4 4H3" />
              </svg>
              Workflows
            </button>
          )}
          {sheetId && sheetData && (
            <ExportButton
              sheetId={sheetId}
              sheetName={sheetName}
              onBeforeExport={flushPendingSaves}
            />
          )}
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

      {/* What is wrong with this sheet — shown before the user has to ask */}
      {sheetId && sheetData && !sheetOnly && (
        <ScanPanel
          sheetId={sheetId}
          refreshKey={scanKey}
          onFix={(goal) =>
            setChatPrefill({ text: goal, goalMode: false, nonce: Date.now() })
          }
        />
      )}

      {showWorkflows && sheetId && (
        <WorkflowModal
          sheetId={sheetId}
          sheetName={sheetName}
          onClose={() => setShowWorkflows(false)}
          onApplied={handleBaseDataChanged}
        />
      )}

      {/* Tables attached to this sheet, if any */}
      {!sheetOnly && (
      <AttachmentBar
        attachments={attachments}
        busyName={attaching}
        error={attachError}
        onRemove={handleRemoveAttachment}
        onDismissError={() => setAttachError(null)}
      />
      )}

      {/* Main content area: spreadsheet + chat panel.
          Dropping a file here attaches it as a second table rather than
          replacing the sheet — "add this vendor list" almost always means
          bring it alongside, not overwrite what I am looking at. */}
      <div
        className="relative flex flex-1 min-h-0 w-full"
        onDragOver={(e) => {
          // Both preventDefaults are required: without the dragover one the
          // browser refuses the drop entirely and navigates to the file.
          if (e.dataTransfer.types.includes('Files')) {
            e.preventDefault();
            setDragging(true);
          }
        }}
        onDragLeave={(e) => {
          // Only when the pointer leaves the whole region — dragging across a
          // child fires dragleave and would flicker the overlay off.
          if (!e.currentTarget.contains(e.relatedTarget as Node)) setDragging(false);
        }}
        onDrop={(e) => {
          e.preventDefault();
          setDragging(false);
          handleAttach(Array.from(e.dataTransfer.files || []));
        }}
      >
        {dragging && (
          <div className="absolute inset-0 z-40 flex items-center justify-center bg-white/80 border-2 border-dashed border-accent-green rounded-lg pointer-events-none">
            <div className="text-center">
              <div className="text-[15px] font-medium text-text-primary">
                Drop to attach as a second table
              </div>
              <div className="text-[12px] text-text-muted mt-1">
                .csv, .xlsx or .xls — your sheet is not replaced
              </div>
            </div>
          </div>
        )}
        {/* Spreadsheet area. Hidden rather than unmounted in fullscreen: Univer
            is expensive to build and would lose scroll position and the loaded
            window on every toggle. */}
        <div className={`flex flex-1 min-h-0 min-w-0 ${chat.mode === 'full' ? 'hidden' : ''}`}>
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
              onToggleSheetOnly={toggleSheetOnly}
            />
          )}
        </div>

        {/* AI Chat Panel. Kept MOUNTED when hidden — unmounting would drop an
            in-flight agent run, the draft in the composer and the scroll
            position, so "hide" is a layout state, not a teardown. */}
        {sheetId && sheetData && (
          <>
            {chat.mode === 'normal' && (
              <ChatResizeHandle width={chat.width} onWidth={chat.setWidth} />
            )}
            <div
              className={
                chat.mode === 'hidden'
                  ? 'hidden'
                  : chat.mode === 'full'
                  ? 'flex-1 min-w-0 min-h-0'
                  : 'shrink-0 min-h-0'
              }
              style={chat.mode === 'normal' ? { width: chat.width } : undefined}
            >
              <ChatPanel
                sheetId={sheetId}
                getSheetContext={handleGetSheetContext}
                onBeforeSend={flushPendingSaves}
                onActionsReceived={handleActionsReceived}
                onDataChanged={handleBaseDataChanged}
                onFormatRules={handleFormatRules}
                prefill={chatPrefill}
                contextTitle={sheetName}
                contextDetail={projectName}
                tables={[
                  { name: 'sheet', hint: 'this sheet' },
                  ...attachments.map((a) => ({
                    name: a.table_name,
                    hint: `${a.row_count.toLocaleString()} rows · ${a.filename}`,
                  })),
                ]}
                isFullscreen={chat.mode === 'full'}
                onToggleFullscreen={chat.toggleFullscreen}
                onHide={chat.hide}
              />
            </div>
            {chat.mode === 'hidden' && <ChatReopenButton onClick={chat.show} />}
          </>
        )}
      </div>
    </div>
  );
};
