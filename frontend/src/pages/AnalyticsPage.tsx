import React, { useState, useRef, useEffect, useCallback } from 'react';
import { Send, Plus, MessageSquare, Sparkles, Loader2, BarChart3, Paperclip, X, FileSpreadsheet, Upload } from 'lucide-react';
import ReactECharts from 'echarts-for-react';
import * as XLSX from 'xlsx';
import api from '../services/api';
import { initDuckDB, loadCSV, executeSQL, getSchema, hasUserData, isDuckDBReady } from '../services/duckdbService';
import { useAnalyticsStore } from '../stores/analyticsStore';
import type { SchemaInfo } from '../services/duckdbService';

// ── Types ──────────────────────────────────────────────────────────────────

interface ChatSession {
  id: string;
  title: string;
  created_at: string;
}

type MessageType = 'text' | 'chart' | 'status' | 'error' | 'table';

interface Message {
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

// ── Client-side chart generator from actual query results ──────────────────

const COLORS = ['#6366f1', '#22c55e', '#f59e0b', '#3b82f6', '#ec4899', '#14b8a6', '#f97316', '#8b5cf6'];

function generateChartFromData(
  rows: Record<string, unknown>[],
  userMessage: string,
  aiTitle?: string,
): object | null {
  if (!rows.length) return null;

  const cols = Object.keys(rows[0]);
  if (cols.length < 2) return null;

  // Identify numeric columns and label column
  const numericCols = cols.filter(c => rows.every(r => r[c] == null || !isNaN(Number(r[c]))));
  const labelCols = cols.filter(c => !numericCols.includes(c));

  if (!numericCols.length) return null;

  const labelCol = labelCols[0] || cols[0];
  const valueCol = numericCols[0];
  const title = aiTitle || `${valueCol} by ${labelCol}`;

  // Filter out null/blank label rows
  const cleanRows = rows.filter(r => r[labelCol] != null && String(r[labelCol]).trim() !== '' && String(r[labelCol]) !== '—');

  if (!cleanRows.length) return null;

  const labels = cleanRows.map(r => String(r[labelCol]));
  const values = cleanRows.map(r => Number(r[valueCol] ?? 0));

  const msgLower = userMessage.toLowerCase();
  const isPie = msgLower.includes('pie') || msgLower.includes('donut') || msgLower.includes('doughnut');
  const isHorizontal = msgLower.includes('horizontal');

  const baseConfig = {
    backgroundColor: 'transparent',
    color: COLORS,
    title: { text: title, left: 'center', textStyle: { fontSize: 14, fontWeight: 700, color: '#1e293b' } },
    tooltip: {
      trigger: isPie ? 'item' : 'axis',
      formatter: isPie ? '{b}: <b>{c}</b> ({d}%)' : undefined,
      backgroundColor: '#1e293b',
      borderColor: '#334155',
      textStyle: { color: '#f1f5f9', fontSize: 12 },
    },
    legend: isPie ? { orient: 'vertical', left: '2%', top: 'middle', textStyle: { fontSize: 11, color: '#475569' } } : undefined,
    animation: true,
    animationDuration: 600,
    animationEasing: 'cubicOut' as const,
  };

  if (isPie) {
    const pieData = cleanRows.map((r, i) => ({
      name: String(r[labelCol] ?? ''),
      value: Number(r[valueCol] ?? 0),
      itemStyle: { color: COLORS[i % COLORS.length] },
    }));
    return {
      ...baseConfig,
      series: [{
        type: 'pie',
        radius: ['42%', '68%'],
        center: ['62%', '52%'],
        data: pieData,
        label: { show: true, formatter: '{b}: {c}', fontSize: 11, color: '#334155' },
        labelLine: { smooth: true },
        emphasis: { scale: true, scaleSize: 8, itemStyle: { shadowBlur: 16, shadowColor: 'rgba(0,0,0,0.25)' } },
      }],
    };
  }

  if (isHorizontal) {
    const maxLabelLen = Math.max(...labels.map(l => l.length));
    return {
      ...baseConfig,
      grid: { left: maxLabelLen > 25 ? '28%' : '22%', right: '8%', top: '60px', bottom: '3%', containLabel: false },
      xAxis: { type: 'value', splitLine: { lineStyle: { type: 'dashed', color: '#e2e8f0' } }, axisLabel: { color: '#64748b', fontSize: 11 } },
      yAxis: { type: 'category', data: [...labels].reverse(), axisLabel: { fontSize: 11, color: '#475569', width: 150, overflow: 'truncate' as const } },
      series: [{
        type: 'bar', data: [...values].reverse(), name: valueCol, barMaxWidth: 32,
        itemStyle: { color: '#6366f1', borderRadius: [0, 6, 6, 0] },
        label: { show: true, position: 'right', fontSize: 11, color: '#334155', fontWeight: 600 },
      }],
    };
  }

  // Default: vertical bar with gradient
  const needsRotation = labels.some(l => l.length > 10) || labels.length > 6;
  return {
    ...baseConfig,
    grid: { left: '4%', right: '4%', top: '70px', bottom: needsRotation ? '80px' : '40px', containLabel: true },
    xAxis: {
      type: 'category', data: labels,
      axisLabel: { rotate: needsRotation ? 40 : 0, fontSize: 11, color: '#475569', interval: 0, width: 120, overflow: 'truncate' as const },
    },
    yAxis: { type: 'value', splitLine: { lineStyle: { type: 'dashed', color: '#e2e8f0' } }, axisLabel: { color: '#64748b', fontSize: 11 } },
    series: [{
      type: 'bar', data: values, name: valueCol, barMaxWidth: 52,
      itemStyle: {
        borderRadius: [6, 6, 0, 0],
        color: {
          type: 'linear', x: 0, y: 0, x2: 0, y2: 1,
          colorStops: [{ offset: 0, color: '#818cf8' }, { offset: 1, color: '#6366f1' }],
        },
      },
      label: { show: values.length <= 12, position: 'top', fontSize: 11, color: '#334155', fontWeight: 600 },
    }],
  };
}


// ── Chart message component ────────────────────────────────────────────────

const ChartMessage = ({ option, title }: { option: object; title: string }) => {
  const chartKey = React.useMemo(() => JSON.stringify(option), [option]);

  // Validate: ensure series exists and has data
  const opt = option as any;
  const hasData = Array.isArray(opt.series) && opt.series.length > 0 &&
    opt.series.some((s: any) => Array.isArray(s.data) && s.data.length > 0);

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
          Chart data was not populated by the AI. Check the query results table above.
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

// ── Main page ──────────────────────────────────────────────────────────────

export const AnalyticsPage = () => {
  const [sessions, setSessions] = useState<ChatSession[]>([]);
  const [activeSessionId, setActiveSessionId] = useState<string | null>(null);
  const [messages, setMessages] = useState<Message[]>([]);
  const [input, setInput] = useState('');
  const [isStreaming, setIsStreaming] = useState(false);
  const [streamingText, setStreamingText] = useState('');
  const bottomRef = useRef<HTMLDivElement>(null);
  const abortRef = useRef<AbortController | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const dropZoneRef = useRef<HTMLDivElement>(null);
  const [isDragging, setIsDragging] = useState(false);

  // Analytics store
  const {
    uploadedFile, fileType, duckdbReady, tableSchema, allSheetsSchema,
    suggestionChips, isFileLoading, fileError,
    setUploadedFile, setFileType, setDuckDBReady, setDuckDBInitializing,
    setTableSchema, setSuggestionChips, setFileLoading, setFileError,
    setAllSheetsSchema, clearFile,
  } = useAnalyticsStore();

  // Scroll to bottom on new message
  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [messages, streamingText]);

  // ── Initialize DuckDB on mount + check for persisted data ────────────────
  useEffect(() => {
    const init = async () => {
      setDuckDBInitializing(true);
      try {
        await initDuckDB();
        setDuckDBReady(true);
        // Check if user_data table persists from a previous session
        const hasData = await hasUserData();
        if (hasData) {
          const schema = await getSchema();
          setTableSchema(schema);
          setUploadedFile({ name: 'Previously loaded data', size: 0, type: 'sheet' });
          setFileType('sheet');
        } else {
          // DuckDB is fresh (page refresh) — clear any stale store state
          clearFile();
        }
      } catch (err) {
        console.error('[Analytics] DuckDB init failed:', err);
      } finally {
        setDuckDBInitializing(false);
      }
    };
    init();
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  // Load session history on mount
  useEffect(() => {
    fetchSessions();
  }, []);

  const fetchSessions = async () => {
    try {
      const res = await api.get('/api/analytics/sessions');
      setSessions(res.data);
    } catch (err) {
      console.error('Failed to load sessions:', err);
    }
  };

  const startNewChat = () => {
    setActiveSessionId(null);
    setMessages([]);
    setStreamingText('');
  };

  const loadSession = (session: ChatSession) => {
    setActiveSessionId(session.id);
    setMessages([]);
    setStreamingText('');
  };

  // ── File upload handler ──────────────────────────────────────────────────
  const handleFileUpload = useCallback(async (file: File) => {
    const ext = '.' + file.name.split('.').pop()?.toLowerCase();
    const isSheet = SHEET_EXTENSIONS.includes(ext);

    setFileLoading(true);
    setFileError(null);
    setUploadedFile({ name: file.name, size: file.size, type: file.type });
    setFileType(isSheet ? 'sheet' : ext === '.pdf' ? 'pdf' : 'image');

    if (isSheet) {
      try {
        // Parse with SheetJS
        const buffer = await file.arrayBuffer();
        const workbook = XLSX.read(buffer, { type: 'array' });

        // Load ALL sheets into DuckDB — each as its own table
        if (!isDuckDBReady()) await initDuckDB();

        const sheetTableNames: string[] = [];
        let firstSchema: Awaited<ReturnType<typeof loadCSV>> | null = null;

        for (let i = 0; i < workbook.SheetNames.length; i++) {
          const sheetName = workbook.SheetNames[i];
          const sheet = workbook.Sheets[sheetName];
          const csvString = XLSX.utils.sheet_to_csv(sheet);
          const tableName = sheetName.toLowerCase().replace(/\s+/g, '_');
          sheetTableNames.push(tableName);
          const schema = await loadCSV(csvString, tableName);
          if (i === 0) {
            firstSchema = schema;
            // Also load as user_data for backward compat
            await loadCSV(csvString, 'user_data');
          }
        }

        if (firstSchema) {
          const allSchemas: Record<string, SchemaInfo> = {};
          for (let i = 0; i < workbook.SheetNames.length; i++) {
            const tName = workbook.SheetNames[i].toLowerCase().replace(/\s+/g, '_');
            // getSchema already ran during loadCSV — just do a lightweight query here
            allSchemas[tName] = await getSchema(tName);
          }
          const augmented = { ...firstSchema, availableTables: sheetTableNames };
          setTableSchema(augmented as any);
          setAllSheetsSchema(allSchemas);
          setDuckDBReady(true);

          // Generate dynamic suggestions
          try {
            const res = await api.post('/api/analytics/suggestions', { schema_info: augmented });
            if (res.data.suggestions?.length > 0) setSuggestionChips(res.data.suggestions);
          } catch { /* keep default chips */ }

          setMessages(prev => [...prev, {
            role: 'status' as const,
            type: 'status' as const,
            content: `✓ Loaded "${file.name}" — tables: ${sheetTableNames.join(', ')}. First sheet: ${firstSchema.rowCount.toLocaleString()} rows × ${firstSchema.columns.length} cols`,
          }]);
        }
      } catch (err: any) {
        setFileError(`Failed to parse file: ${err.message}`);
      }
    }
    setFileLoading(false);
  }, [setFileLoading, setFileError, setUploadedFile, setFileType, setTableSchema, setDuckDBReady, setSuggestionChips]);

  // Drag and drop handlers
  const handleDragOver = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    setIsDragging(true);
  }, []);
  const handleDragLeave = useCallback(() => setIsDragging(false), []);
  const handleDrop = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    setIsDragging(false);
    const file = e.dataTransfer.files[0];
    if (file) handleFileUpload(file);
  }, [handleFileUpload]);

  const handleSend = useCallback(async () => {
    if (!input.trim() || isStreaming) return;

    const userText = input.trim();
    setInput('');
    setIsStreaming(true);
    setStreamingText('');

    // Add user message
    setMessages(prev => [...prev, { role: 'user', type: 'text', content: userText }]);

    abortRef.current = new AbortController();

    try {
      // ── DuckDB pipeline: uploaded file → AI SQL → local execution ──
      if (fileType === 'sheet' && tableSchema) {
        setMessages(prev => [...prev, {
          role: 'status' as const, type: 'status' as const,
          content: '🔍 Generating SQL query...',
        }]);

        const res = await api.post('/api/analytics/query', {
          session_id: activeSessionId,
          message: userText,
          schema_info: {
            ...tableSchema,
            allSheetsSchema: Object.fromEntries(
              Object.entries(allSheetsSchema).map(([k, v]) => [
                k,
                { columns: v.columns, rowCount: v.rowCount }
              ])
            ),
          },
          history: messages
            .filter(m => m.role === 'user' || (m.role === 'assistant' && m.type === 'text'))
            .map(m => ({ role: m.role, content: m.content || '' })),
        });

        const { session_id, sql, explanation, chart } = res.data;
        if (session_id && !activeSessionId) {
          setActiveSessionId(session_id);
          fetchSessions();
        }

        // Execute SQL locally in DuckDB — if table doesn't exist, prompt re-upload
        let tableRows: Record<string, unknown>[] = [];
        if (sql) {
          setMessages(prev => {
            const filtered = prev.filter(m => m.role !== 'status');
            return [...filtered, { role: 'status' as const, type: 'status' as const, content: '⚡ Running query locally...' }];
          });
          try {
            tableRows = await executeSQL(sql);
          } catch (sqlErr: any) {
            const errMsg = sqlErr.message || '';
            const isTableMissing = errMsg.toLowerCase().includes('does not exist') || errMsg.toLowerCase().includes('table not found');
            setMessages(prev => [
              ...prev.filter(m => m.role !== 'status'),
              {
                role: 'assistant' as const,
                type: 'error' as const,
                content: isTableMissing
                  ? 'The data was lost after a page refresh. Please re-upload your file using the 📎 button below.'
                  : `SQL Error: ${errMsg}`,
              },
            ]);
            setIsStreaming(false);
            return;
          }
        }

        // Build result messages
        const newMsgs: Message[] = [];
        if (explanation) {
          newMsgs.push({ role: 'assistant', type: 'text', content: explanation });
        }
        if (tableRows.length > 0 && tableRows.length <= 500) {
          newMsgs.push({ role: 'assistant', type: 'table', tableData: tableRows, tableSql: sql });
        }

        // Generate chart from ACTUAL data (not AI-hallucinated data)
        const wantsChart = /chart|graph|bar|pie|plot|visual|distribut/i.test(userText);
        const aiChartTitle = chart ? (chart as any).title?.text || 'Chart' : undefined;
        if (wantsChart && tableRows.length >= 2) {
          const clientChart = generateChartFromData(tableRows, userText, aiChartTitle);
          if (clientChart) {
            newMsgs.push({
              role: 'assistant', type: 'chart',
              chartOption: clientChart,
              chartTitle: aiChartTitle || 'Chart',
            });
          }
        } else if (chart) {
          // Only use AI chart as fallback for 1-row aggregation results
          newMsgs.push({
            role: 'assistant', type: 'chart',
            chartOption: chart, chartTitle: aiChartTitle || 'Chart',
          });
        }
        setMessages(prev => [...prev.filter(m => m.role !== 'status'), ...newMsgs]);

      } else {
        // ── Existing SSE streaming pipeline (project-based queries) ──
        const response = await fetch('/api/analytics/chat', {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            Authorization: `Bearer ${localStorage.getItem('token')}`,
          },
          body: JSON.stringify({
            session_id: activeSessionId,
            message: userText,
          }),
          signal: abortRef.current.signal,
        });

        if (!response.body) throw new Error('No response body');

        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let accumulatedText = '';

        while (true) {
          const { done, value } = await reader.read();
          if (done) break;

          const chunk = decoder.decode(value, { stream: true });
          const lines = chunk.split('\n');

          for (const line of lines) {
            if (!line.startsWith('data: ')) continue;
            try {
              const event = JSON.parse(line.slice(6));

              if (event.type === 'session') {
                setActiveSessionId(event.session_id);
                fetchSessions();
              }

              if (event.type === 'status') {
                setMessages(prev => {
                  const withoutStatus = prev.filter(m => m.role !== 'status');
                  return [...withoutStatus, { role: 'status', type: 'status', content: event.content }];
                });
              }

              if (event.type === 'text') {
                accumulatedText += event.content;
                setStreamingText(accumulatedText);
              }

              if (event.type === 'chart') {
                setMessages(prev => [
                  ...prev.filter(m => m.role !== 'status'),
                  { role: 'assistant', type: 'chart', chartOption: event.option, chartTitle: event.title },
                ]);
              }

              if (event.type === 'done') {
                if (accumulatedText) {
                  setMessages(prev => [
                    ...prev.filter(m => m.role !== 'status'),
                    { role: 'assistant', type: 'text', content: accumulatedText },
                  ]);
                } else {
                  setMessages(prev => prev.filter(m => m.role !== 'status'));
                }
                setStreamingText('');
              }

              if (event.type === 'error') {
                setMessages(prev => [
                  ...prev.filter(m => m.role !== 'status'),
                  { role: 'assistant', type: 'error', content: `Error: ${event.content}` },
                ]);
                setStreamingText('');
              }
            } catch {
              // Skip malformed lines
            }
          }
        }
      }
    } catch (err: any) {
      if (err.name !== 'AbortError') {
        const detail = err.response?.data?.detail || err.message || 'Unknown error';
        console.error('[Analytics] handleSend error:', err.response?.status, detail, err);
        setMessages(prev => [
          ...prev.filter(m => m.role !== 'status'),
          { role: 'assistant', type: 'error', content: `Error: ${detail}` },
        ]);
      }
    } finally {
      setIsStreaming(false);
      setStreamingText('');
    }
  }, [input, isStreaming, activeSessionId, fileType, tableSchema, messages]);

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      handleSend();
    }
  };

  const isNewChat = messages.length === 0 && !streamingText;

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
              <p className="text-[12px] text-text-muted">CSV, XLSX, XLS supported</p>
            </div>
          </div>
        )}

        {/* File pill badge */}
        {uploadedFile && (
          <div className="px-4 pt-3 pb-0">
            <div className="max-w-2xl mx-auto">
              <div className="inline-flex items-center gap-2 px-3 py-1.5 bg-accent-green/10 border border-accent-green/20 rounded-full">
                <FileSpreadsheet size={13} className="text-accent-green" />
                <span className="text-[12px] font-medium text-text-primary">{uploadedFile.name}</span>
                {tableSchema && (
                  <span className="text-[11px] text-text-muted">
                    {tableSchema.rowCount.toLocaleString()} rows × {tableSchema.columns.length} cols
                  </span>
                )}
                <button onClick={clearFile} className="ml-1 text-text-muted hover:text-red-500 transition-colors">
                  <X size={12} />
                </button>
              </div>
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
                Upload a spreadsheet or ask about your existing projects.
                I’ll generate SQL, run queries, and create charts instantly.
              </p>

              {/* Upload zone */}
              {!uploadedFile && (
                <button
                  onClick={() => fileInputRef.current?.click()}
                  className="w-full max-w-sm mb-6 p-6 border-2 border-dashed border-border rounded-xl hover:border-accent-green hover:bg-accent-green/5 transition-all group cursor-pointer"
                >
                  <Upload size={28} className="text-text-muted group-hover:text-accent-green mx-auto mb-2 transition-colors" />
                  <p className="text-[13px] font-medium text-text-primary">Upload a spreadsheet</p>
                  <p className="text-[11px] text-text-muted mt-1">CSV, XLSX, XLS • or drag & drop</p>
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

                // Assistant text or error
                return (
                  <div key={i} className="flex justify-start">
                    <div className={`max-w-[85%] rounded-2xl rounded-bl-sm px-4 py-3 text-[13px] leading-relaxed whitespace-pre-wrap ${
                      msg.type === 'error'
                        ? 'bg-red-50 border border-red-200 text-red-700'
                        : 'bg-primary border border-border text-text-primary'
                    }`}>
                      {msg.content}
                    </div>
                  </div>
                );
              })}

              {/* Live streaming text */}
              {streamingText && (
                <div className="flex justify-start">
                  <div className="max-w-[85%] bg-primary border border-border rounded-2xl rounded-bl-sm px-4 py-3 text-[13px] leading-relaxed text-text-primary whitespace-pre-wrap">
                    {streamingText}
                    <span className="inline-block w-1.5 h-3.5 bg-text-primary ml-0.5 animate-pulse rounded-sm" />
                  </div>
                </div>
              )}

              <div ref={bottomRef} />
            </div>
          )}
        </div>

        {/* Hidden file input */}
        <input
          ref={fileInputRef}
          type="file"
          accept={ACCEPTED_FILE_TYPES}
          className="hidden"
          onChange={e => { if (e.target.files?.[0]) handleFileUpload(e.target.files[0]); e.target.value = ''; }}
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
              title="Upload spreadsheet"
            >
              <Paperclip size={15} />
            </button>
            <div className="flex-1 flex items-end bg-primary border border-border rounded-xl px-4 py-2.5 focus-within:border-text-primary transition-colors">
              <textarea
                value={input}
                onChange={e => setInput(e.target.value)}
                onKeyDown={handleKeyDown}
                placeholder={uploadedFile ? 'Ask a question about your data...' : 'Ask anything about your data...'}
                rows={1}
                disabled={isStreaming || isFileLoading}
                className="flex-1 bg-transparent text-[13px] text-text-primary placeholder-text-muted resize-none outline-none max-h-32 leading-relaxed disabled:opacity-60"
                style={{ minHeight: '24px' }}
              />
            </div>
            <button
              onClick={handleSend}
              disabled={!input.trim() || isStreaming || isFileLoading}
              className="w-9 h-9 rounded-xl bg-text-primary text-white flex items-center justify-center hover:opacity-80 disabled:opacity-30 transition-all flex-shrink-0"
            >
              {isStreaming
                ? <Loader2 size={15} className="animate-spin" />
                : <Send size={15} />
              }
            </button>
          </div>
          <p className="text-center text-[11px] text-text-muted mt-2">
            Analytics Agent · Powered by DuckDB + ECharts · Your data stays in your browser
          </p>
        </div>

      </div>
    </div>
  );
};
