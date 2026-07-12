import React, { useState, useRef, useEffect, useCallback } from 'react';
import { Send, Plus, MessageSquare, Sparkles, Loader2, BarChart3, Paperclip, X, FileSpreadsheet, Upload, FileText, Image as ImageIcon, File } from 'lucide-react';
import ReactECharts from 'echarts-for-react';
import * as XLSX from 'xlsx';
import api from '../services/api';
import {
  initDuckDB, loadCSV, executeSQL, getSchema, isDuckDBReady,
  getScopedFileEntries, saveScopedFileEntries, migrateDraftFilesToSession,
  isTableReferencedElsewhere, clearLegacyGlobalFileMeta,
  makeTableName, dropTables,
} from '../services/duckdbService';
import { MarkdownMessage } from '../components/MarkdownMessage';
import { streamAgentRequest } from '../services/analyticsStream';
import { useAnalyticsStore } from '../stores/analyticsStore';
import type { UploadedFileInfo } from '../stores/analyticsStore';
import type { SchemaInfo } from '../services/duckdbService';

// ── Types ──────────────────────────────────────────────────────────────────

interface ChatSession {
  id: string;
  title: string;
  created_at: string;
}

type MessageType = 'text' | 'chart' | 'status' | 'error' | 'table' | 'queries';

interface Message {
  id?: string; // backend message id (used for "load earlier" pagination)
  role: 'user' | 'assistant' | 'status';
  type: MessageType;
  content?: string;
  chartOption?: object;
  chartTitle?: string;
  tableData?: Record<string, unknown>[];
  tableSql?: string;
}

// File types accepted for upload
const SHEET_EXTENSIONS = ['.xlsx', '.xls', '.csv'];
const ACCEPTED_FILE_TYPES = '.xlsx,.xls,.csv,.pdf,.png,.jpg,.jpeg';

const DEFAULT_PROMPTS = [
  'How many rows are in my data?',
  'Show a summary of all columns',
  'What are the top categories?',
  'Show a bar chart of totals',
];

// ── Chart message component ────────────────────────────────────────────────

const ChartMessage = ({ option, title }: { option: object; title: string }) => {
  const chartKey = React.useMemo(() => JSON.stringify(option), [option]);

  // Validate: ensure series has data OR a dataset is provided
  const opt = option as any;
  const hasSeriesData = Array.isArray(opt.series) && opt.series.length > 0 &&
    opt.series.some((s: any) => Array.isArray(s.data) && s.data.length > 0);
  const hasDataset = !!opt.dataset;
  const hasData = hasSeriesData || hasDataset;

  const mergedOption = {
    backgroundColor: 'transparent',
    color: ['#6366f1', '#22c55e', '#f59e0b', '#3b82f6', '#ec4899', '#14b8a6'],
    tooltip: { trigger: 'axis' },
    grid: { left: '3%', right: '4%', bottom: '3%', containLabel: true },
    ...option,
  };

  console.log('[ECharts] Chart option:', title, JSON.stringify(mergedOption, null, 2));

  if (!hasData) {
    return (
      <div className="bg-white border border-border rounded-xl overflow-hidden w-full max-w-2xl">
        <div className="flex items-center gap-2 px-4 py-2.5 border-b border-border bg-primary">
          <BarChart3 size={13} className="text-text-muted" />
          <span className="text-[12px] font-medium text-text-secondary">{title}</span>
        </div>
        <div className="p-4 text-[12px] text-text-muted italic">
          <p className="mb-2">Chart data was not populated by the AI. Check the query results table above.</p>
          <p className="font-semibold mt-3 mb-1">Debug - What the AI actually generated:</p>
          <pre className="bg-gray-100 p-2 rounded text-[10px] overflow-auto max-h-40">
            {JSON.stringify(opt, null, 2)}
          </pre>
        </div>
      </div>
    );
  }

  return (
    <div className="bg-white border border-border rounded-xl overflow-hidden w-full max-w-2xl">
      <div className="flex items-center gap-2 px-4 py-2.5 border-b border-border bg-primary">
        <BarChart3 size={13} className="text-text-muted" />
        <span className="text-[12px] font-medium text-text-secondary">{title}</span>
      </div>
      <div className="p-3">
        <ReactECharts
          key={chartKey}
          option={mergedOption}
          style={{ height: '320px', width: '100%' }}
          opts={{ renderer: 'canvas' }}
          notMerge={true}
          lazyUpdate={false}
        />
      </div>
    </div>
  );
};


// ── Table message component ────────────────────────────────────────────────

const TableMessage = ({ data, sql }: { data: Record<string, unknown>[]; sql?: string }) => {
  if (!data.length) return null;
  const columns = Object.keys(data[0]);
  const displayRows = data.slice(0, 100);

  return (
    <div className="bg-white border border-border rounded-xl overflow-hidden w-full max-w-2xl">
      <div className="flex items-center justify-between px-4 py-2.5 border-b border-border bg-primary">
        <div className="flex items-center gap-2">
          <FileSpreadsheet size={13} className="text-text-muted" />
          <span className="text-[12px] font-medium text-text-secondary">
            Query Results — {data.length} row{data.length !== 1 ? 's' : ''}
          </span>
        </div>
        {sql && (
          <code className="text-[10px] text-text-muted bg-hover px-2 py-0.5 rounded max-w-[300px] truncate">
            {sql}
          </code>
        )}
      </div>
      <div className="overflow-x-auto max-h-[320px] overflow-y-auto">
        <table className="w-full text-[12px]">
          <thead className="bg-primary sticky top-0">
            <tr>
              {columns.map(col => (
                <th key={col} className="text-left px-3 py-2 font-semibold text-text-secondary border-b border-border whitespace-nowrap">
                  {col}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {displayRows.map((row, i) => (
              <tr key={i} className="border-b border-border/50 hover:bg-hover/50 transition-colors">
                {columns.map(col => (
                  <td key={col} className="px-3 py-1.5 text-text-primary whitespace-nowrap">
                    {row[col] != null ? String(row[col]) : '—'}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {data.length > 100 && (
        <div className="px-4 py-2 text-[11px] text-text-muted border-t border-border bg-primary">
          Showing first 100 of {data.length} rows
        </div>
      )}
    </div>
  );
};

// ── Attachment preview component (ChatGPT-style) ───────────────────────────

interface AttachedFile {
  file: File;
  previewUrl?: string;
}

const AttachmentPreview = ({ 
  attachments, 
  onRemove, 
  onSend 
}: { 
  attachments: AttachedFile[]; 
  onRemove: (index: number) => void;
  onSend: () => void;
}) => {
  return (
    <div className="px-4 pt-2">
      <div className="max-w-2xl mx-auto">
        <div className="flex flex-wrap gap-2 items-center">
          {attachments.map((att, i) => {
            const ext = '.' + att.file.name.split('.').pop()?.toLowerCase();
            const isImage = ['.png', '.jpg', '.jpeg', '.gif', '.webp'].includes(ext);
            const isPdf = ext === '.pdf';
            const isSheet = ['.xlsx', '.xls', '.csv'].includes(ext);

            return (
              <div
                key={i}
                className="relative inline-flex items-center gap-2 px-3 py-1.5 bg-accent-green/10 border border-accent-green/20 rounded-full group"
              >
                {isImage && att.previewUrl ? (
                  <img src={att.previewUrl} alt={att.file.name} className="w-6 h-6 rounded object-cover" />
                ) : isPdf ? (
                  <FileText size={14} className="text-accent-green" />
                ) : isSheet ? (
                  <FileSpreadsheet size={14} className="text-accent-green" />
                ) : (
                  <File size={14} className="text-accent-green" />
                )}
                <span className="text-[11px] font-medium text-text-primary max-w-[120px] truncate">
                  {att.file.name}
                </span>
                <button
                  onClick={(e) => { e.stopPropagation(); onRemove(i); }}
                  className="ml-0.5 text-text-muted hover:text-red-500 transition-colors"
                >
                  <X size={11} />
                </button>
              </div>
            );
          })}
          {attachments.length > 0 && (
            <button
              onClick={onSend}
              className="ml-2 px-3 py-1.5 bg-accent-green text-white rounded-lg text-[12px] font-medium hover:bg-accent-green/90 transition-colors"
            >
              Send with files
            </button>
          )}
        </div>
      </div>
    </div>
  );
};

// ── Main page ──────────────────────────────────────────────────────────────

export const AnalyticsPage = () => {
  const [sessions, setSessions] = useState<ChatSession[]>([]);
  const [activeSessionId, setActiveSessionId] = useState<string | null>(null);
  const [messages, setMessages] = useState<Message[]>([]);
  const [hasEarlier, setHasEarlier] = useState(false);
  const [input, setInput] = useState('');
  const [isStreaming, setIsStreaming] = useState(false);
  const [streamingText, setStreamingText] = useState(''); // status line ("Querying: …")
  const [liveText, setLiveText] = useState(''); // token-streamed answer in progress
  const bottomRef = useRef<HTMLDivElement>(null);
  const abortRef = useRef<AbortController | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const dropZoneRef = useRef<HTMLDivElement>(null);
  const [isDragging, setIsDragging] = useState(false);

  // ChatGPT-style attachments
  const [attachments, setAttachments] = useState<AttachedFile[]>([]);

  // Analytics store (schemas are read fresh via getState() where staleness matters)
  const {
    uploadedFiles,
    suggestionChips, isFileLoading, fileError,
    addUploadedFile, setUploadedFiles, setDuckDBReady, setDuckDBInitializing,
    setTableSchema, setSuggestionChips, setFileLoading, setFileError,
    mergeSheetSchemas, setAllSheetsSchema, clearFiles,
  } = useAnalyticsStore();

  // ── Restore persisted file context on mount ─────────────────────────────
  // This returns the file metadata that should be sent to the AI as context
  const getPersistedFileContext = useCallback((): string | null => {
    try {
      const raw = localStorage.getItem('analytics_file_context');
      if (!raw) return null;
      const parsed = JSON.parse(raw);
      // Validate it's a non-empty string
      if (typeof parsed === 'string' && parsed.trim().length > 0) {
        return parsed;
      }
      return null;
    } catch {
      return null;
    }
  }, []);

  const persistFileContext = useCallback((context: string): void => {
    try {
      localStorage.setItem('analytics_file_context', JSON.stringify(context));
    } catch {
      // localStorage may be unavailable
    }
  }, []);

  const clearPersistedFileContext = useCallback((): void => {
    try {
      localStorage.removeItem('analytics_file_context');
    } catch {
      // localStorage may be unavailable
    }
  }, []);

  // ── Per-session file context (prevents multi-session overwrites) ─────────
  const persistSessionFileContext = useCallback((sessionId: string, context: string): void => {
    try {
      localStorage.setItem(`analytics_file_context_${sessionId}`, JSON.stringify(context));
    } catch {}
  }, []);

  const getSessionFileContext = useCallback((sessionId: string): string | null => {
    try {
      const raw = localStorage.getItem(`analytics_file_context_${sessionId}`);
      if (!raw) return null;
      const parsed = JSON.parse(raw);
      return typeof parsed === 'string' && parsed.trim().length > 0 ? parsed : null;
    } catch { return null; }
  }, []);

  const clearSessionFileContext = useCallback((sessionId: string): void => {
    try {
      localStorage.removeItem(`analytics_file_context_${sessionId}`);
    } catch {}
  }, []);

  // Rebuild the accumulated file context from the file registry and persist it.
  // Single source of truth: the joined per-file contexts. This is what makes
  // add/remove of individual files keep the AI context consistent.
  // sessionId is EXPLICIT (not read from state) so callers switching sessions
  // can never write into the previous conversation's context key.
  const syncFileContext = useCallback((files: UploadedFileInfo[], sessionId: string | null): string => {
    const joined = files
      .map((f) => f.context)
      .filter(Boolean)
      .join('\n\n')
      .slice(-30000); // cap: keep the most recent ~30k chars
    if (joined) {
      persistFileContext(joined);
      if (sessionId) persistSessionFileContext(sessionId, joined);
    } else {
      clearPersistedFileContext();
      if (sessionId) clearSessionFileContext(sessionId);
    }
    return joined;
  }, [persistFileContext, persistSessionFileContext, clearPersistedFileContext, clearSessionFileContext]);

  // ── Conversation-scoped file restore ─────────────────────────────────────
  // Loads the file registry belonging to ONE conversation (or the draft scope
  // for a new chat) and rebuilds store state from it. Tables live globally in
  // OPFS (namespaced by filename); what's scoped is which ones this
  // conversation can SEE. Race-guarded: rapid session switches can interleave
  // async restores — only the latest call is allowed to apply.
  const restoreTokenRef = useRef(0);
  const restoreFilesForScope = useCallback(async (sessionId: string | null): Promise<UploadedFileInfo[]> => {
    const token = ++restoreTokenRef.current;
    try { await initDuckDB(); } catch { /* DuckDB unavailable — entries restore without schemas */ }

    const entries = getScopedFileEntries(sessionId);
    const files: UploadedFileInfo[] = [];
    const schemas: Record<string, SchemaInfo> = {};

    for (const entry of entries) {
      const validTables: string[] = [];
      for (const tName of entry.tableNames) {
        try {
          schemas[tName] = await getSchema(tName);
          validTables.push(tName);
        } catch { /* table missing from OPFS (e.g. different device) — skip */ }
      }
      files.push({
        name: entry.fileName,
        size: entry.fileSize,
        kind: entry.fileType ?? 'sheet',
        tableNames: validTables,
        context: entry.context ?? '',
      });
    }

    if (token !== restoreTokenRef.current) return files; // superseded by a newer switch

    const lastWithTables = [...files].reverse().find((f) => f.tableNames.length > 0);
    setUploadedFiles(files);
    setAllSheetsSchema(schemas);
    setTableSchema(lastWithTables ? schemas[lastWithTables.tableNames[0]] ?? null : null);
    return files;
  }, [setUploadedFiles, setAllSheetsSchema, setTableSchema]);

  // Scroll to bottom on new message / streaming progress
  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [messages, streamingText, liveText]);

  // ── Initialize DuckDB on mount + restore persisted file state ─────────────
  useEffect(() => {
    const init = async () => {
      setDuckDBInitializing(true);
      try {
        await initDuckDB();
        setDuckDBReady(true);

        // One-time cleanup of the pre-scoping GLOBAL file registry — files are
        // now attached to conversations, so a global registry has no meaning.
        clearLegacyGlobalFileMeta();

        // Restore the DRAFT scope (uploads from a new chat that never sent a
        // message). If a session auto-loads right after, loadSession's own
        // restore supersedes this via the restore token.
        await restoreFilesForScope(null);
      } catch (err) {
        console.error('[Analytics] DuckDB init failed:', err);
      } finally {
        setDuckDBInitializing(false);
      }
    };
    init();
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  // ── Load sessions + auto-restore latest session messages on mount ─────────
  useEffect(() => {
    const initSessions = async () => {
      const data = await fetchSessions();
      // Auto-select the most recent session and load its messages
      if (data.length > 0 && !activeSessionId) {
        loadSession(data[0]);
      }
    };
    initSessions();
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  // Auto-load the most recent session when sessions list populates
  // (handles the case where fetchSessions resolves after the initial effect)
  useEffect(() => {
    if (sessions.length > 0 && !activeSessionId) {
      loadSession(sessions[0]);
    }
  }, [sessions]); // eslint-disable-line react-hooks/exhaustive-deps

  const fetchSessions = async () => {
    try {
      const res = await api.get('/api/analytics/sessions');
      const data: ChatSession[] = res.data || [];
      setSessions(data);
      return data;
    } catch (err) {
      console.error('Failed to load sessions:', err);
      return [];
    }
  };

  const startNewChat = async () => {
    setActiveSessionId(null);
    setMessages([]);
    setStreamingText('');
    setLiveText('');
    setAttachments([]);
    setHasEarlier(false);
    // A new chat sees ONLY its own (draft) uploads — never another
    // conversation's files. Context follows the same scope.
    const draftFiles = await restoreFilesForScope(null);
    syncFileContext(draftFiles, null);
  };

  // Convert backend chat messages into renderable frontend messages,
  // rehydrating EVERY persisted artifact: text, charts, and executed queries.
  const mapBackendMessages = (
    backendMessages: Array<{ id: string; role: string; content: string; actions_json: any }>
  ): Message[] => {
    const frontendMessages: Message[] = [];
    for (const m of backendMessages) {
      if (m.role === 'user') {
        frontendMessages.push({ id: m.id, role: 'user', type: 'text', content: m.content || '' });
      } else if (m.role === 'assistant') {
        const actions = m.actions_json;

        // Compact summary of the SQL queries this turn ran (persisted server-side)
        if (actions && Array.isArray(actions.queries) && actions.queries.length > 0) {
          const parts = actions.queries.map((q: any) => {
            const label = q.label || 'query';
            return q.row_count != null ? `${label} (${q.row_count} rows)` : label;
          });
          frontendMessages.push({
            id: m.id,
            role: 'assistant',
            type: 'queries',
            content: `🔍 Ran ${actions.queries.length} quer${actions.queries.length === 1 ? 'y' : 'ies'}: ${parts.join(' · ')}`,
          });
        }

        frontendMessages.push({ id: m.id, role: 'assistant', type: 'text', content: m.content || '' });

        if (actions) {
          // Current format: charts array
          if (Array.isArray(actions.charts)) {
            for (const c of actions.charts) {
              if (c?.option) {
                frontendMessages.push({
                  id: m.id,
                  role: 'assistant',
                  type: 'chart',
                  chartOption: c.option,
                  chartTitle: c.title || 'Chart',
                });
              }
            }
          }
          // Legacy format: array of action objects with .option
          else if (Array.isArray(actions)) {
            for (const action of actions) {
              if (action.option) {
                frontendMessages.push({
                  id: m.id,
                  role: 'assistant',
                  type: 'chart',
                  chartOption: action.option,
                  chartTitle: action.title || 'Chart',
                });
              }
            }
          }
          // Legacy format: single chart object
          else if (actions.chart?.option) {
            frontendMessages.push({
              id: m.id,
              role: 'assistant',
              type: 'chart',
              chartOption: actions.chart.option,
              chartTitle: actions.chart?.title?.text || 'Chart',
            });
          }
        }
      }
    }
    return frontendMessages;
  };

  const loadSession = async (session: ChatSession) => {
    setActiveSessionId(session.id);
    setMessages([]);
    setStreamingText('');
    setLiveText('');
    setHasEarlier(false);

    // Swap the visible file registry to THIS conversation's files (pills,
    // schemas, and the schema_info the AI sees all derive from it).
    restoreFilesForScope(session.id);

    // Restore session-specific file context. When this session has none,
    // CLEAR the global key — otherwise the previous conversation's context
    // would leak into this one.
    const sessionCtx = getSessionFileContext(session.id);
    if (sessionCtx) {
      persistFileContext(sessionCtx); // Update global key to match this session
    } else {
      clearPersistedFileContext();
    }

    // Fetch messages for this session from the backend
    try {
      const res = await api.get(`/api/chat/sessions/${session.id}/messages`, {
        params: { limit: 100 },
      });

      // Server-side file context (survives cross-device / cleared localStorage).
      // Local context wins when present — it may be fresher.
      if (!sessionCtx && res.data.file_context) {
        persistFileContext(res.data.file_context);
        persistSessionFileContext(session.id, res.data.file_context);
      }

      setMessages(mapBackendMessages(res.data.messages || []));
      setHasEarlier(res.data.has_earlier || false);
    } catch (err) {
      console.error('Failed to load session messages:', err);
    }
  };

  // Pagination: fetch messages older than the oldest currently displayed
  const loadEarlier = async () => {
    if (!activeSessionId) return;
    const oldest = messages.find((m) => m.id);
    if (!oldest?.id) return;
    try {
      const res = await api.get(`/api/chat/sessions/${activeSessionId}/messages`, {
        params: { limit: 100, before_id: oldest.id },
      });
      const earlier = mapBackendMessages(res.data.messages || []);
      setMessages((prev) => [...earlier, ...prev]);
      setHasEarlier(res.data.has_earlier || false);
    } catch (err) {
      console.error('Failed to load earlier messages:', err);
    }
  };

  // Register a processed file in the store + persistence layers (merge, never replace).
  // Scoped to the OPEN conversation: activeSessionId, or the draft scope when a
  // new chat hasn't created its session yet (migrated on first response).
  // Reads fresh state via getState() — processUploadedFile runs in loops where
  // closure state is stale.
  const registerFile = useCallback((info: UploadedFileInfo) => {
    addUploadedFile(info);
    const scope = activeSessionId; // null → draft scope
    const entries = getScopedFileEntries(scope).filter((e) => e.fileName !== info.name);
    entries.push({
      fileName: info.name,
      fileSize: info.size,
      fileType: info.kind,
      tableNames: info.tableNames,
      uploadedAt: new Date().toISOString(),
      context: info.context,
    });
    saveScopedFileEntries(scope, entries);
    syncFileContext(useAnalyticsStore.getState().uploadedFiles, scope);
  }, [addUploadedFile, syncFileContext, activeSessionId]);

  // ── File upload handler (ChatGPT-style: also stores persistent context) ──
  const processUploadedFile = useCallback(async (file: File): Promise<{ summary: string }> => {
    const ext = '.' + file.name.split('.').pop()?.toLowerCase();
    const isSheet = SHEET_EXTENSIONS.includes(ext);

    setFileLoading(true);
    setFileError(null);

    let summary = '';

    if (isSheet) {
      try {
        // Parse with SheetJS
        const buffer = await file.arrayBuffer();
        const workbook = XLSX.read(buffer, { type: 'array' });

        // Load ALL sheets into DuckDB — each as its own table, namespaced by
        // filename so two files with a "Sheet1" can't silently replace each other.
        if (!isDuckDBReady()) await initDuckDB();

        const sheetTableNames: string[] = [];
        const newSchemas: Record<string, SchemaInfo> = {};
        let firstSchema: SchemaInfo | null = null;

        for (const sheetName of workbook.SheetNames) {
          const sheet = workbook.Sheets[sheetName];
          const csvString = XLSX.utils.sheet_to_csv(sheet);
          if (!csvString.trim()) continue; // skip empty worksheets
          const tableName = makeTableName(file.name, sheetName);
          const schema = await loadCSV(csvString, tableName);
          sheetTableNames.push(tableName);
          newSchemas[tableName] = schema;
          if (!firstSchema) firstSchema = schema;
        }

        if (firstSchema) {
          mergeSheetSchemas(newSchemas);
          setTableSchema(firstSchema);
          setDuckDBReady(true);

          // Per-file AI context (schema summary)
          let contextText = `Uploaded spreadsheet: ${file.name}\n`;
          for (const t of sheetTableNames) {
            const s = newSchemas[t];
            contextText += `Table "${t}": ${s.rowCount} rows, columns: ${s.columns.map(c => `${c.name} (${c.type})`).join(', ')}\n`;
          }

          registerFile({
            name: file.name,
            size: file.size,
            kind: 'sheet',
            tableNames: sheetTableNames,
            context: contextText,
          });

          summary = `✓ Loaded "${file.name}" — tables: ${sheetTableNames.join(', ')}. First sheet: ${firstSchema.rowCount.toLocaleString()} rows × ${firstSchema.columns.length} cols`;

          // Generate dynamic suggestions
          try {
            const res = await api.post('/api/analytics/suggestions', {
              schema_info: {
                columns: firstSchema.columns,
                rowCount: firstSchema.rowCount,
                sampleRows: firstSchema.sampleRows,
              },
            });
            if (res.data.suggestions?.length > 0) setSuggestionChips(res.data.suggestions);
          } catch { /* keep default chips */ }

          setMessages(prev => [...prev, {
            role: 'status' as const,
            type: 'status' as const,
            content: summary,
          }]);
        } else {
          setFileError(`No data found in ${file.name}`);
          summary = `No data found in ${file.name}`;
        }
      } catch (err: any) {
        setFileError(`Failed to parse file: ${err.message}`);
        summary = `Failed to load ${file.name}: ${err.message}`;
      }
    } else {
      // PDF or Image — extract server-side (LlamaParse / vision), then route the
      // two lanes: detected tables → DuckDB (SQL-queryable), narrative → context.
      try {
        if (!isDuckDBReady()) await initDuckDB();

        const formData = new FormData();
        formData.append('files', file);
        const res = await api.post('/api/analytics/extract', formData, {
          headers: { 'Content-Type': 'multipart/form-data' },
        });

        const fileResult = res.data.files?.[0] || {};
        const markdown: string = fileResult.markdown || '';
        const tables: Array<{ name: string; csv: string; row_count: number }> =
          fileResult.tables || [];

        // Lane 1: tabular content → DuckDB tables, namespaced by filename
        const tableNames: string[] = [];
        const newSchemas: Record<string, SchemaInfo> = {};
        for (const t of tables) {
          try {
            const tableName = makeTableName(file.name, t.name);
            const schema = await loadCSV(t.csv, tableName);
            tableNames.push(tableName);
            newSchemas[tableName] = schema;
          } catch (loadErr) {
            console.warn(`[Analytics] Failed to load extracted table "${t.name}":`, loadErr);
          }
        }
        if (tableNames.length > 0) {
          mergeSheetSchemas(newSchemas);
          setTableSchema(newSchemas[tableNames[0]]);
        }
        setDuckDBReady(true);

        // Lane 2: narrative content → persistent AI context
        const contextText = `Uploaded document: ${file.name}\nExtracted content:\n${markdown}`;

        registerFile({
          name: file.name,
          size: file.size,
          kind: ext === '.pdf' ? 'pdf' : 'image',
          tableNames,
          context: contextText,
        });

        summary = tableNames.length > 0
          ? `📄 Loaded "${file.name}" — extracted ${tableNames.length} table(s): ${tableNames.join(', ')}`
          : `📄 Loaded "${file.name}" — ready for questions`;

        setMessages(prev => [...prev, {
          role: 'status' as const,
          type: 'status' as const,
          content: summary,
        }]);

      } catch (err: any) {
        const detail = err.response?.data?.detail || err.message || 'Unknown error';
        setFileError(`Failed to process ${ext === '.pdf' ? 'PDF' : 'image'}: ${detail}`);
        summary = `Failed to process ${file.name}`;
      }
    }
    setFileLoading(false);
    return { summary };
  }, [setFileLoading, setFileError, setTableSchema, setDuckDBReady, setSuggestionChips, mergeSheetSchemas, registerFile]);

  // ChatGPT-style attachment handler (preview without immediately processing)
  const handleAttachFiles = useCallback((files: FileList | File[]) => {
    const newAttachments: AttachedFile[] = [];
    for (const file of Array.from(files)) {
      const ext = '.' + file.name.split('.').pop()?.toLowerCase();
      const isImage = ['.png', '.jpg', '.jpeg', '.gif', '.webp'].includes(ext);
      // Create preview URL for images
      const previewUrl = isImage ? URL.createObjectURL(file) : undefined;
      newAttachments.push({ file, previewUrl });
    }
    setAttachments(prev => [...prev, ...newAttachments]);
  }, []);

  const removeAttachment = useCallback((index: number) => {
    setAttachments(prev => {
      const updated = [...prev];
      // Clean up preview URL if it exists
      if (updated[index]?.previewUrl) {
        URL.revokeObjectURL(updated[index].previewUrl!);
      }
      updated.splice(index, 1);
      return updated;
    });
  }, []);

  // Modified handleSend: processes attachments first, then sends message with file context
  const handleSend = useCallback(async (attachmentInput?: string) => {
    const messageText = attachmentInput || input.trim();
    const hasAttachments = attachments.length > 0;
    
    if (!messageText && !hasAttachments) return;
    if (isStreaming) return;

    // Process all attachments first (upload files)
    let fileContextSummary = '';
    if (hasAttachments) {
      setIsStreaming(true);
      setStreamingText('Processing files...');
      
      for (const att of attachments) {
        try {
          const result = await processUploadedFile(att.file);
          fileContextSummary += result.summary + '\n';
        } catch (err) {
          console.error('Failed to process attachment:', att.file.name, err);
        }
        // Clean up preview URLs
        if (att.previewUrl) {
          URL.revokeObjectURL(att.previewUrl);
        }
      }
      setAttachments([]);
    }

    if (!messageText) {
      setIsStreaming(false);
      setStreamingText('');
      return;
    }

    setInput('');
    setIsStreaming(true);
    setStreamingText('');

    // File context is sent via the dedicated `file_context` field in the API request.
    // No need to embed it in the user message text — the backend handles injection.
    const persistedContext = getPersistedFileContext();
    const fileContext = persistedContext || fileContextSummary || undefined;

    setMessages(prev => [...prev, { role: 'user', type: 'text', content: messageText }]);

    abortRef.current = new AbortController();

    try {
      // Read FRESH store state — attachments processed just above updated the
      // store, and this closure's captured values predate that.
      const freshState = useAnalyticsStore.getState();
      const freshSchemas = freshState.allSheetsSchema;
      const freshPrimary = freshState.tableSchema;
      const hasTables = Object.keys(freshSchemas).length > 0;

      // Mode detection: 'file' if any DuckDB tables are loaded OR file context
      // exists (e.g. PDF text restored from a previous session).
      const mode = hasTables || fileContext ? 'file' : 'server';

      // Build conversation history from previous messages for multi-turn AI context.
      // This gives the AI memory of what was discussed before (like ChatGPT/Claude).
      // Note: `messages` still has the OLD value here (before the setMessages above),
      // which is correct — the current user message is sent via request.message.
      const conversationHistory = messages
        .filter(m => m.type === 'text' && (m.role === 'user' || m.role === 'assistant'))
        .slice(-20) // Cap at last 20 messages to manage token budget
        .map(m => ({ role: m.role, content: m.content || '' }));

      // Dedicated agent history — tracks tool calls/results for the current message's AI loop.
      const agentHistory: Array<Record<string, unknown>> = [];

      const MAX_ITERATIONS = 10;
      let localSessionId = activeSessionId;

      for (let iteration = 0; iteration < MAX_ITERATIONS; iteration++) {
        let schemaInfo = undefined;
        if (mode === 'file' && hasTables && freshPrimary) {
          schemaInfo = {
            columns: freshPrimary.columns,
            rowCount: freshPrimary.rowCount,
            sampleRows: freshPrimary.sampleRows,
            // Union of every loaded file's tables — the AI must see ALL of them
            availableTables: Object.keys(freshSchemas),
            allSheetsSchema: Object.fromEntries(
              Object.entries(freshSchemas).map(([k, v]) => [
                k, { columns: v.columns, rowCount: v.rowCount },
              ]),
            ),
          };
        }

        const payload = await streamAgentRequest(
          {
            session_id: localSessionId,
            message: messageText,
            mode,
            schema_info: schemaInfo,
            file_context: fileContext,
            history: agentHistory,
            conversation_history: conversationHistory,
          },
          {
            signal: abortRef.current?.signal,
            // Visible thinking: backend streams what it's doing right now
            onStatus: (t) => { setLiveText(''); setStreamingText(t); },
            // Token streaming: the final answer accumulates as it's generated
            onDelta: (d) => { setStreamingText(''); setLiveText((prev) => prev + d); },
          },
        );
        setLiveText(''); // round trip finished — payload supersedes the live view

        const { session_id, text, tools, chart, done } = payload;

        if (session_id && !localSessionId) {
          localSessionId = session_id;
          setActiveSessionId(session_id);
          fetchSessions();

          // Files uploaded before the session existed live in the draft scope —
          // attach them to this conversation now.
          migrateDraftFilesToSession(session_id);

          // Persist file context for this specific session
          if (fileContext) {
            persistSessionFileContext(session_id, typeof fileContext === 'string' ? fileContext : '');
          }
        }

        // Progress indicator
        setStreamingText(
          iteration === 0
            ? 'Analyzing your data...'
            : `Processing step ${iteration + 1}...`,
        );

        if (done) {
          // Agent is finished — show final answer + ALL charts
          const newMsgs: Message[] = [];
          if (text) newMsgs.push({ role: 'assistant', type: 'text', content: text });

          // Render every chart the AI generated
          const allCharts: Array<{option?: object; title?: string}> = payload.charts?.length
            ? payload.charts
            : (chart && chart.option ? [chart] : []);

          for (const c of allCharts) {
            if (c?.option) {
              newMsgs.push({
                role: 'assistant',
                type: 'chart',
                chartOption: c.option,
                chartTitle: (c as any).title || 'Chart',
              });
            }
          }

          setMessages(prev => [...prev.filter(m => m.role !== 'status'), ...newMsgs]);
          setIsStreaming(false);
          setStreamingText('');
          return;
        }

        // ── Charts on NON-final responses ───────────────────────────────────
        // The model can call render_chart and execute_sql in the same batch.
        // Previously these charts were silently dropped. Display them now and
        // echo them into the agent history so (a) the model knows the chart
        // already rendered and (b) the backend can persist them at done-time.
        const midLoopCharts: Array<{ option?: object; title?: string }> = payload.charts || [];
        if (midLoopCharts.length > 0) {
          for (const c of midLoopCharts) {
            if (!c?.option) continue;
            setMessages(prev => [...prev, {
              role: 'assistant',
              type: 'chart',
              chartOption: c.option,
              chartTitle: c.title || 'Chart',
            }]);
            const chartCallId = `call_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
            agentHistory.push({
              role: 'assistant',
              content: '',
              tool_calls: [{
                id: chartCallId,
                type: 'function',
                function: {
                  name: 'render_chart',
                  arguments: JSON.stringify({ echarts_option: c.option, chart_title: c.title || 'Chart' }),
                },
              }],
            });
            agentHistory.push({
              role: 'tool',
              tool_call_id: chartCallId,
              content: JSON.stringify({ status: 'chart_rendered', chart_title: c.title || 'Chart' }),
            });
          }
        }

        // ── Execute client-side tools & feed results into agent history ────
        if (tools && tools.length > 0) {
          for (const tool of tools) {
            if (tool.name === 'execute_sql') {
              const { sql, label } = tool.params as { sql: string; label?: string };
              const toolCallId = `call_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;

              // Push assistant tool_call to agent history
              agentHistory.push({
                role: 'assistant',
                content: '',
                tool_calls: [{
                  id: toolCallId,
                  type: 'function',
                  function: { name: 'execute_sql', arguments: JSON.stringify({ sql, label }) },
                }],
              });

              try {
                const sqlRows = await executeSQL(sql);

                // Push tool result to agent history
                agentHistory.push({
                  role: 'tool',
                  tool_call_id: toolCallId,
                  content: JSON.stringify({ rows: sqlRows, row_count: sqlRows.length, status: 'success' }),
                });

                setStreamingText(
                  `Ran query: ${label || 'SQL query'} (${sqlRows.length} rows)...`,
                );
              } catch (sqlErr: any) {
                const errMsg = sqlErr.message || '';
                const isTableMissing = errMsg.toLowerCase().includes('does not exist') ||
                  errMsg.toLowerCase().includes('table not found');

                // Push error to agent history so AI knows something went wrong
                agentHistory.push({
                  role: 'tool',
                  tool_call_id: toolCallId,
                  content: JSON.stringify({ error: errMsg, status: 'error' }),
                });

                if (isTableMissing) {
                  // Graceful error: ask user to re-upload
                  setMessages(prev => [...prev.filter(m => m.role !== 'status'), {
                    role: 'assistant', type: 'error',
                    content: '🔄 It looks like the data file needs to be reloaded. Please re-upload your file to continue.',
                  }]);
                  setIsStreaming(false);
                  setStreamingText('');
                  return;
                }
                // For non-fatal SQL errors, the AI will see the error in history and can retry
                setStreamingText(`Query error, retrying...`);
              }
            }
          }
          continue;
        }

        // If partial text came back but not done, store it in history for context
        if (text) {
          agentHistory.push({ role: 'assistant', content: text });
        }
        break;
      }

      setIsStreaming(false);
      setStreamingText('');
    } catch (err: any) {
      if (err.name !== 'AbortError') {
        const detail = err.response?.data?.detail || err.message || 'Unknown error';
        setMessages(prev => [...prev.filter(m => m.role !== 'status'), {
          role: 'assistant', type: 'error', content: `Error: ${detail}`,
        }]);
      }
      setIsStreaming(false);
      setStreamingText('');
      setLiveText('');
    }
  }, [input, isStreaming, activeSessionId, attachments, processUploadedFile, getPersistedFileContext, fetchSessions, persistSessionFileContext, messages]);

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      handleSend();
    }
  };

  // Remove ONE file from THIS conversation: drop its DuckDB tables only if no
  // other conversation references them, remove it from this conversation's
  // registry, rebuild schemas + context from the remaining files.
  const handleRemoveFile = useCallback(async (fileName: string) => {
    const current = useAnalyticsStore.getState();
    const target = current.uploadedFiles.find((f) => f.name === fileName);
    if (!target) return;

    const droppable = target.tableNames.filter(
      (t) => !isTableReferencedElsewhere(t, activeSessionId)
    );
    if (droppable.length > 0) {
      try { await dropTables(droppable); } catch { /* best effort */ }
    }

    const remaining = current.uploadedFiles.filter((f) => f.name !== fileName);
    const remainingSchemas = Object.fromEntries(
      Object.entries(current.allSheetsSchema).filter(([k]) => !target.tableNames.includes(k))
    );
    setUploadedFiles(remaining);
    setAllSheetsSchema(remainingSchemas);

    const lastWithTables = [...remaining].reverse().find((f) => f.tableNames.length > 0);
    setTableSchema(lastWithTables ? remainingSchemas[lastWithTables.tableNames[0]] ?? null : null);

    saveScopedFileEntries(
      activeSessionId,
      getScopedFileEntries(activeSessionId).filter((e) => e.fileName !== fileName)
    );
    syncFileContext(remaining, activeSessionId);
  }, [activeSessionId, setUploadedFiles, setAllSheetsSchema, setTableSchema, syncFileContext]);

  const handleClearFile = useCallback(async () => {
    const scopeTables = useAnalyticsStore.getState().uploadedFiles.flatMap((f) => f.tableNames);
    const droppable = scopeTables.filter(
      (t) => !isTableReferencedElsewhere(t, activeSessionId)
    );
    if (droppable.length > 0) {
      try { await dropTables(droppable); } catch { /* best effort */ }
    }
    saveScopedFileEntries(activeSessionId, []);
    clearFiles();
    clearPersistedFileContext();
    if (activeSessionId) clearSessionFileContext(activeSessionId);
    setAttachments([]);
  }, [clearFiles, clearPersistedFileContext, activeSessionId, clearSessionFileContext]);

  // ── Drag & drop handlers ──────────────────────────────────────────────────
  const handleDragOver = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
    setIsDragging(true);
  }, []);

  const handleDragLeave = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
    setIsDragging(false);
  }, []);

  const handleDrop = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
    setIsDragging(false);
    if (e.dataTransfer.files?.length) {
      handleAttachFiles(e.dataTransfer.files);
    }
  }, [handleAttachFiles]);

  const isNewChat = messages.length === 0 && !streamingText && !liveText && attachments.length === 0;

  return (
    <div className="flex h-full w-full overflow-hidden font-sans">

      {/* ── Left Sidebar: Conversation History ── */}
      <div className="w-[210px] h-full bg-primary border-r border-border flex flex-col flex-shrink-0">
        <div className="p-3 border-b border-border">
          <button
            onClick={startNewChat}
            className="w-full flex items-center gap-2 px-3 py-2 text-[12.5px] font-medium text-text-primary bg-white border border-border rounded-lg hover:bg-hover transition-colors"
          >
            <Plus size={13} />
            New analysis
          </button>
        </div>

        <div className="flex-1 overflow-y-auto py-2 px-2 space-y-0.5">
          {sessions.length > 0 && (
            <p className="text-[10px] uppercase font-bold text-text-muted tracking-[0.6px] px-2 mb-2">
              Conversations
            </p>
          )}
          {sessions.map(session => (
            <button
              key={session.id}
              onClick={() => loadSession(session)}
              className={`w-full text-left flex items-start gap-2 px-2 py-[6px] rounded-[7px] text-[12.5px] transition-colors ${
                activeSessionId === session.id
                  ? 'bg-active text-text-primary'
                  : 'text-text-secondary hover:bg-hover hover:text-text-primary'
              }`}
            >
              <MessageSquare size={12} className="mt-0.5 flex-shrink-0 text-text-muted" />
              <span className="truncate">{session.title}</span>
            </button>
          ))}
        </div>
      </div>

      {/* ── Main Chat Area ── */}
      <div
        className="flex flex-col flex-1 min-w-0 bg-white"
        onDragOver={handleDragOver}
        onDragLeave={handleDragLeave}
        onDrop={handleDrop}
        ref={dropZoneRef}
      >
        {/* Drag overlay */}
        {isDragging && (
          <div className="absolute inset-0 z-50 bg-white/90 backdrop-blur-sm flex items-center justify-center border-2 border-dashed border-accent-green rounded-xl m-2">
            <div className="text-center">
              <Upload size={40} className="text-accent-green mx-auto mb-3" />
              <p className="text-[14px] font-semibold text-text-primary">Drop your file here</p>
              <p className="text-[12px] text-text-muted">CSV, XLSX, XLS, PDF, Images supported</p>
            </div>
          </div>
        )}

        {/* File pill badges — one per loaded file */}
        {uploadedFiles.length > 0 && (
          <div className="px-4 pt-3 pb-0">
            <div className="max-w-2xl mx-auto flex flex-wrap items-center gap-2">
              {uploadedFiles.map((f) => (
                <div
                  key={f.name}
                  className="inline-flex items-center gap-2 px-3 py-1.5 bg-accent-green/10 border border-accent-green/20 rounded-full"
                >
                  {f.kind === 'pdf' ? (
                    <FileText size={13} className="text-accent-green" />
                  ) : f.kind === 'image' ? (
                    <ImageIcon size={13} className="text-accent-green" />
                  ) : (
                    <FileSpreadsheet size={13} className="text-accent-green" />
                  )}
                  <span className="text-[12px] font-medium text-text-primary">{f.name}</span>
                  {f.tableNames.length > 0 && (
                    <span className="text-[11px] text-text-muted">
                      {f.tableNames.length} table{f.tableNames.length !== 1 ? 's' : ''}
                    </span>
                  )}
                  <button
                    onClick={() => handleRemoveFile(f.name)}
                    className="ml-1 text-text-muted hover:text-red-500 transition-colors"
                    title={`Remove ${f.name}`}
                  >
                    <X size={12} />
                  </button>
                </div>
              ))}
              {uploadedFiles.length > 1 && (
                <button
                  onClick={handleClearFile}
                  className="text-[11px] text-text-muted hover:text-red-500 transition-colors underline"
                >
                  Clear all
                </button>
              )}
            </div>
          </div>
        )}

        {/* Messages / Empty state */}
        <div className="flex-1 overflow-y-auto px-4 py-6">
          {isNewChat ? (
            /* Empty state with upload zone */
            <div className="h-full flex flex-col items-center justify-center text-center max-w-lg mx-auto">
              <div className="w-14 h-14 rounded-2xl bg-accent-green/10 flex items-center justify-center mb-5">
                <Sparkles size={28} className="text-accent-green" />
              </div>
              <h2 className="text-xl font-bold text-text-primary mb-2">Data Scientist Agent</h2>
              <p className="text-text-muted text-[13px] mb-5 leading-relaxed">
                Upload a spreadsheet, PDF, or image — then chat with your data like ChatGPT.
                I'll generate SQL, run queries, and create charts instantly.
              </p>

              {/* Upload zone */}
              {uploadedFiles.length === 0 && (
                <button
                  onClick={() => fileInputRef.current?.click()}
                  className="w-full max-w-sm mb-6 p-6 border-2 border-dashed border-border rounded-xl hover:border-accent-green hover:bg-accent-green/5 transition-all group cursor-pointer"
                >
                  <Upload size={28} className="text-text-muted group-hover:text-accent-green mx-auto mb-2 transition-colors" />
                  <p className="text-[13px] font-medium text-text-primary">Upload a file</p>
                  <p className="text-[11px] text-text-muted mt-1">CSV, XLSX, XLS, PDF, Images • or drag & drop</p>
                </button>
              )}

              {/* Dynamic suggestion chips */}
              <div className="flex flex-wrap gap-2 justify-center">
                {(suggestionChips.length > 0 ? suggestionChips : DEFAULT_PROMPTS).map(prompt => (
                  <button
                    key={prompt}
                    onClick={() => setInput(prompt)}
                    className="px-3 py-1.5 text-[12px] rounded-full border border-border text-text-secondary hover:bg-hover hover:text-text-primary transition-colors"
                  >
                    {prompt}
                  </button>
                ))}
              </div>
            </div>
          ) : (
            /* Chat messages */
            <div className="max-w-2xl mx-auto space-y-5">
              {hasEarlier && (
                <button
                  onClick={loadEarlier}
                  className="block w-full py-1.5 text-[11px] text-text-muted hover:text-text-primary transition-colors"
                >
                  ↑ Load earlier messages
                </button>
              )}
              {messages.map((msg, i) => {
                if (msg.role === 'status') {
                  return (
                    <div key={i} className="flex items-center gap-2 text-[12px] text-text-muted py-1">
                      <Loader2 size={13} className="animate-spin" />
                      {msg.content}
                    </div>
                  );
                }

                if (msg.role === 'user') {
                  return (
                    <div key={i} className="flex justify-end">
                      <div className="max-w-[80%] bg-text-primary text-white rounded-2xl rounded-br-sm px-4 py-3 text-[13px] leading-relaxed">
                        {msg.content}
                      </div>
                    </div>
                  );
                }

                if (msg.type === 'chart') {
                  return (
                    <div key={i} className="flex justify-start">
                      <ChartMessage option={msg.chartOption!} title={msg.chartTitle!} />
                    </div>
                  );
                }

                if (msg.type === 'table' && msg.tableData) {
                  return (
                    <div key={i} className="flex justify-start">
                      <TableMessage data={msg.tableData} sql={msg.tableSql} />
                    </div>
                  );
                }

                // Compact summary of the SQL queries a restored turn ran
                if (msg.type === 'queries') {
                  return (
                    <div key={i} className="flex justify-start">
                      <div className="text-[11px] text-text-muted italic px-1">
                        {msg.content}
                      </div>
                    </div>
                  );
                }

                // Assistant text (rendered markdown) or error (plain text)
                return (
                  <div key={i} className="flex justify-start">
                    <div className={`max-w-[85%] rounded-2xl rounded-bl-sm px-4 py-3 ${
                      msg.type === 'error'
                        ? 'bg-red-50 border border-red-200 text-red-700 text-[13px] leading-relaxed whitespace-pre-wrap'
                        : 'bg-primary border border-border'
                    }`}>
                      {msg.type === 'error'
                        ? msg.content
                        : <MarkdownMessage content={msg.content || ''} />}
                    </div>
                  </div>
                );
              })}

              {/* Token-streamed answer in progress (rendered as live markdown) */}
              {liveText ? (
                <div className="flex justify-start">
                  <div className="max-w-[85%] bg-primary border border-border rounded-2xl rounded-bl-sm px-4 py-3">
                    <MarkdownMessage content={liveText} />
                    <span className="inline-block w-1.5 h-3.5 bg-text-primary ml-0.5 animate-pulse rounded-sm" />
                  </div>
                </div>
              ) : streamingText ? (
                /* Visible thinking state: what the agent is doing right now */
                <div className="flex justify-start">
                  <div className="flex items-center gap-2 max-w-[85%] bg-primary border border-border rounded-2xl rounded-bl-sm px-4 py-2.5 text-[12px] text-text-muted italic">
                    <Loader2 size={13} className="animate-spin flex-shrink-0" />
                    {streamingText}
                  </div>
                </div>
              ) : null}

              <div ref={bottomRef} />
            </div>
          )}
        </div>

        {/* Attachment preview bar (ChatGPT-style) */}
        <AttachmentPreview 
          attachments={attachments} 
          onRemove={removeAttachment}
          onSend={() => handleSend(input)}
        />

        {/* Hidden file input */}
        <input
          ref={fileInputRef}
          type="file"
          accept={ACCEPTED_FILE_TYPES}
          multiple
          className="hidden"
          onChange={e => { 
            if (e.target.files?.length) handleAttachFiles(e.target.files); 
            e.target.value = ''; 
          }}
        />

        {/* Input bar */}
        <div className="border-t border-border px-4 py-3 bg-white">
          {/* Loading indicator */}
          {isFileLoading && (
            <div className="max-w-2xl mx-auto mb-2 flex items-center gap-2 text-[12px] text-accent-green">
              <Loader2 size={13} className="animate-spin" />
              Parsing file...
            </div>
          )}
          {fileError && (
            <div className="max-w-2xl mx-auto mb-2 text-[12px] text-red-500">{fileError}</div>
          )}
          <div className="max-w-2xl mx-auto flex items-end gap-2">
            <button
              onClick={() => fileInputRef.current?.click()}
              disabled={isStreaming || isFileLoading}
              className="w-9 h-9 rounded-xl border border-border bg-primary text-text-muted flex items-center justify-center hover:bg-hover hover:text-text-primary disabled:opacity-30 transition-all flex-shrink-0"
              title="Attach files (spreadsheet, PDF, images)"
            >
              <Paperclip size={15} />
            </button>
            <div className="flex-1 flex items-end bg-primary border border-border rounded-xl px-4 py-2.5 focus-within:border-text-primary transition-colors">
              <textarea
                value={input}
                onChange={e => setInput(e.target.value)}
                onKeyDown={handleKeyDown}
                placeholder={uploadedFiles.length > 0 ? 'Ask a question about your data...' : 'Ask anything about your data or upload files...'}
                rows={1}
                className="flex-1 bg-transparent border-none outline-none resize-none text-[13px] text-text-primary placeholder:text-text-muted max-h-[120px] overflow-y-auto"
                style={{ lineHeight: '1.5' }}
              />
              <button
                onClick={() => handleSend()}
                disabled={(!input.trim() && attachments.length === 0) || isStreaming}
                className="w-7 h-7 rounded-lg bg-text-primary text-white flex items-center justify-center hover:bg-text-secondary disabled:opacity-25 transition-all ml-2 flex-shrink-0"
              >
                {isStreaming ? <Loader2 size={12} className="animate-spin" /> : <Send size={12} />}
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
};