/**
 * ChatPanel.tsx — AI chat sidebar for the Sheet page.
 *
 * Rebuilt on the same plain-message-list pattern as AnalyticsPage (no
 * assistant-ui). One message array, one renderer — live and restored
 * messages flow through the same list, which is what makes honest chips,
 * markdown, history undo, and per-session document context all simple.
 *
 * Honesty contract:
 *  - Action chips render from the REAL ExecutionResult returned by
 *    onActionsReceived (✓ executed / ✗ failed with the error on hover) —
 *    never from the AI's own claims.
 *  - Actions the backend validator dropped (unsupported/unknown/malformed)
 *    render as ✗ chips too, so nothing is silently swallowed.
 *  - If changes applied but the autosave failed, the message says so.
 *
 * Document context is scoped to the conversation it was attached in
 * (persisted per-session in localStorage; draft scope for brand-new chats),
 * so attaching a file in one conversation can never leak into another.
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import {
  ArrowLeft,
  Check,
  ChevronDown,
  ChevronRight,
  FileSpreadsheet,
  History,
  Plus,
  Sparkles,
  X,
} from 'lucide-react';
import { streamChat } from '../../services/chatStream';
import type { ActionItem, ExecutionResult } from '../../services/commandExecutor';
import api from '../../services/api';
import { MarkdownMessage } from '../MarkdownMessage';
import { ChatHistorySidebar, type SessionSummary } from './ChatHistorySidebar';

// ── Types ───────────────────────────────────────────────────────────────────

interface Chip {
  name: string;
  ok: boolean | null; // true = executed, false = failed/dropped, null = historical (result unknown)
  detail?: string; // failure reason OR quantitative outcome ("112 row(s) deleted")
}

// A SQL query the AI generated and ran to answer a question. Always shown
// (collapsed) — a silently wrong answer is the worst failure this product can
// produce, and visible SQL turns a mystery into a bug the user can report.
interface ExecutedQuery {
  purpose: string;
  sql: string;
  row_count?: number | null;
  ms?: number | null;
  error?: string | null;
}

/** A change the agent wants to make. The count was MEASURED server-side by
 *  running the statement and rolling it back — never estimated by the model. */
interface PendingWrite {
  approval_id: string;
  purpose: string;
  sql: string;
  rows_affected: number;
  // DDL changes the sheet's SHAPE. DuckDB reports no count for it, so showing
  // one ("1 row affected" for a dropped column) is a number that means nothing.
  is_schema_change?: boolean;
}

/** A change that actually landed. Server-authored, like writeSummary. */
interface WriteRecord {
  purpose: string;
  sql: string;
  rows_affected: number;
  batch_id: string;
  is_schema_change?: boolean;
}

/** Something a reactive turn actually did — a query it ran, a change it made. */
interface TraceStep {
  text: string;
  detail?: string | null;
  ok: boolean;
}

interface ChatMsg {
  id: string;
  role: 'user' | 'assistant';
  content: string;
  // ── Streaming (reactive turns) ───────────────────────────────────────────
  live?: boolean; // still arriving
  status?: string; // what the turn is doing right now
  thinking?: string; // the model's reasoning summary
  trace?: TraceStep[]; // queries and changes that ran
  thoughtMs?: number; // time until the answer started
  plan?: string[]; // model's checklist for mutating/multi-step turns
  chips?: Chip[];
  sql?: ExecutedQuery[]; // queries run to answer this turn
  // base-file sheet data changed via delta this turn (undo via /sheets/{id}/undo)
  dataChanged?: boolean;
  // SERVER-authored outcome of the writes ("Done: …"). Rendered as its own
  // verified line, visually distinct from the model's prose — the assistant's
  // text states intent, only this states what actually happened.
  writeSummary?: string | null;
  saveWarning?: boolean; // changes applied but autosave failed (retrying)
  isError?: boolean;
  restored?: boolean; // loaded from history (slightly dimmed)
  // ── Agent turns ──────────────────────────────────────────────────────────
  // A goal-driven run pauses before writing. `pending` is what it wants to do,
  // with real counts; `conversation` is the opaque state we hand straight back
  // on resume — approval is stateless, nothing is held on the server.
  pending?: PendingWrite[];
  conversation?: any[];
  committed?: WriteRecord[];
  resolved?: boolean; // approvals already submitted for this turn
}

interface ChatPanelProps {
  sheetId: string;
  getSheetContext: () => {
    headers: string[];
    sample_rows: string[][];
    total_rows: number;
    total_cols: number;
    sheet_name: string;
    header_row: number;
    mixed_type_columns: string[];
  };
  // Flush pending autosaves so backend data tools see current cell values
  onBeforeSend?: () => Promise<void>;
  onActionsReceived: (
    actions: ActionItem[]
  ) => Promise<{ result: ExecutionResult; saved: boolean } | null>;
  // Called after a base-file sheet's data changed (AI write) or was undone, so
  // the windowed renderer refetches. No payload — it re-reads from the server.
  onDataChanged?: () => void;
  /** New formatting rules from a turn — applied without refetching the sheet. */
  onFormatRules?: (rules: any[]) => void;
  /** Layout controls. Owned by the page (see ChatDock) — the panel only
   *  renders the buttons, so dragging the divider never touches the thread. */
  isFullscreen?: boolean;
  onToggleFullscreen?: () => void;
  onHide?: () => void;
  /** Tables the AI can query on this sheet, offered as `@` completions. */
  tables?: { name: string; hint: string }[];
  /** A prompt pushed in from elsewhere (a scan finding's Fix button). Fills
   *  the composer rather than sending: the user still decides. */
  prefill?: { text: string; goalMode?: boolean; nonce: number } | null;
  /** What the assistant is looking at, for the empty state's context card. */
  contextTitle?: string;
  contextDetail?: string;
}

// Starters for an empty conversation. Each is a request the assistant can
// actually answer from any sheet — none assumes a column that may not exist.
const SUGGESTIONS = [
  "What's in this sheet?",
  'What needs fixing here?',
  'Find duplicate rows',
  'Summarise the totals by a column',
];

const ACCEPTED_TYPES = '.pdf,.png,.jpg,.jpeg,.webp';
const MAX_FILES = 5;
const HISTORY_PAGE = 30;
// Stored instead of a session id when the user explicitly starts a new chat,
// so the mount-time fallback doesn't resurrect the previous conversation.
const NEW_CHAT_SENTINEL = '__new__';

// Strip the [Attached Document] block so user messages show what was typed
const getDisplayText = (content: string): string => {
  const marker = 'User message:';
  const idx = content.indexOf(marker);
  if (idx !== -1) return content.slice(idx + marker.length).trim();
  return content;
};

/**
 * The "Thinking" block above an answer: the model's reasoning summary and the
 * queries/changes the turn ran. Open while it is happening, folded to one line
 * once the answer starts — the answer is what was asked for.
 */
const ThinkingBlock = ({ msg }: { msg: ChatMsg }) => {
  const [open, setOpen] = useState<boolean | null>(null);
  const hasBody = !!msg.thinking?.trim() || (msg.trace?.length ?? 0) > 0;
  // Until the user chooses: open while thinking, closed once the answer flows.
  const isOpen = open ?? (!!msg.live && !msg.content);
  const thinkingNow = !!msg.live && !msg.content;
  if (!thinkingNow && !hasBody) return null;

  const secs = msg.thoughtMs != null ? Math.max(1, Math.round(msg.thoughtMs / 1000)) : null;
  const n = msg.trace?.length ?? 0;
  const label = thinkingNow
    ? msg.status || 'Thinking…'
    : `Thought${secs ? ` for ${secs}s` : ''}${n ? ` · ${n} ${n === 1 ? 'step' : 'steps'}` : ''}`;

  return (
    <div className="mb-0.5">
      <button
        type="button"
        onClick={() => hasBody && setOpen(!isOpen)}
        className={`flex items-center gap-1 text-[11px] text-text-muted ${hasBody ? 'hover:text-text-primary' : 'cursor-default'}`}
      >
        {thinkingNow && (
          <span className="w-2.5 h-2.5 rounded-full border-[1.5px] border-brand border-t-transparent animate-spin" />
        )}
        <span className={thinkingNow ? 'italic' : ''}>{label}</span>
        {hasBody && (isOpen ? <ChevronDown size={12} /> : <ChevronRight size={12} />)}
      </button>
      {isOpen && hasBody && (
        <div className="mt-1 border-l-2 border-border pl-2.5 flex flex-col gap-1.5">
          {msg.thinking?.trim() && (
            <div className="text-[11px] leading-[17px] text-text-secondary whitespace-pre-wrap">
              {msg.thinking.trim()}
            </div>
          )}
          {msg.trace && msg.trace.length > 0 && (
            <ul className="flex flex-col gap-0.5">
              {msg.trace.map((s, i) => (
                <li key={i} className="flex items-start gap-1.5 text-[11px] leading-[16px]">
                  {s.ok ? (
                    <Check size={12} className="text-accent-green mt-[2px] shrink-0" />
                  ) : (
                    <X size={12} className="text-accent-red-text mt-[2px] shrink-0" />
                  )}
                  <span className="text-text-secondary">
                    {s.text}
                    {s.detail && <span className="text-text-muted"> — {s.detail}</span>}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </div>
  );
};

export const ChatPanel = ({
  sheetId,
  getSheetContext,
  onBeforeSend,
  onActionsReceived,
  onDataChanged,
  onFormatRules,
  isFullscreen = false,
  onToggleFullscreen,
  onHide,
  tables = [],
  prefill = null,
  contextTitle,
  contextDetail,
}: ChatPanelProps) => {
  const [messages, setMessages] = useState<ChatMsg[]>([]);
  // True while the previous conversation is being fetched, so the empty
  // state's suggestions don't flash up in front of a thread that exists.
  const [restoring, setRestoring] = useState(false);
  const [input, setInput] = useState('');
  const [isRunning, setIsRunning] = useState(false);
  const [isExtracting, setIsExtracting] = useState(false);
  const [attachedFiles, setAttachedFiles] = useState<File[]>([]);
  const [showHistory, setShowHistory] = useState(false);
  const [hasEarlier, setHasEarlier] = useState(false);
  // Messages whose change has been undone. Value is unused — presence in the
  // map is the whole signal.
  const [undoneIds, setUndoneIds] = useState<Map<string, string | null>>(new Map());
  const [undoingId, setUndoingId] = useState<string | null>(null);
  // Goal mode: one request drives several steps and pauses for approval.
  // Off by default — a plain question must never pay an agent's latency.
  const [agentMode, setAgentMode] = useState(false);
  const [skipped, setSkipped] = useState<Set<string>>(new Set());
  const [approvingId, setApprovingId] = useState<string | null>(null);
  // Live progress for the goal run in flight. A goal takes ~30s across several
  // model calls; without this the panel looks frozen.
  const [steps, setSteps] = useState<string[]>([]);
  // Document context attached to THIS conversation (persisted per-session)
  const [docContext, setDocContext] = useState<{ filename: string; markdown: string } | null>(null);

  const sessionIdRef = useRef<string | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const bottomRef = useRef<HTMLDivElement>(null);
  const composerRef = useRef<HTMLTextAreaElement>(null);
  // The `@word` being typed at the caret, or null. Attached tables have names
  // the model uses in SQL (`vendors`) that a person has no way to guess, so
  // this is how they learn what they can refer to.
  const [mention, setMention] = useState<{ query: string; start: number } | null>(null);
  const abortRef = useRef<AbortController | null>(null);

  // ── Per-session document context persistence ──────────────────────────────
  // Key: session id, or a per-sheet draft scope before the session exists.
  const docCtxKey = useCallback(
    (sessionId: string | null) => `sheet_doc_ctx_${sessionId ?? `draft_${sheetId}`}`,
    [sheetId]
  );

  const loadDocCtx = useCallback((sessionId: string | null) => {
    try {
      const raw = localStorage.getItem(docCtxKey(sessionId));
      if (!raw) return null;
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed.markdown === 'string' && typeof parsed.filename === 'string') {
        return parsed as { filename: string; markdown: string };
      }
    } catch { /* ignore */ }
    return null;
  }, [docCtxKey]);

  const saveDocCtx = useCallback(
    (sessionId: string | null, ctx: { filename: string; markdown: string } | null) => {
      try {
        if (ctx) localStorage.setItem(docCtxKey(sessionId), JSON.stringify(ctx));
        else localStorage.removeItem(docCtxKey(sessionId));
      } catch { /* ignore */ }
    },
    [docCtxKey]
  );

  // ── History mapping (single renderer for restored + live messages) ────────
  // Chips on restored messages show the REAL recorded outcome when the
  // executor reported one (actions_json[i].result), else the neutral dot.
  const mapBackendMessages = (raw: any[]): ChatMsg[] =>
    raw.map((m) => ({
      id: m.id,
      role: m.role,
      content: m.role === 'user' ? getDisplayText(m.content || '') : m.content || '',
      chips:
        m.role === 'assistant' && Array.isArray(m.actions_json) && m.actions_json.length > 0
          ? m.actions_json.map((a: any) => ({
              name: a.name ?? 'action',
              ok: typeof a.result?.success === 'boolean' ? a.result.success : null,
              detail:
                a.result?.success === false
                  ? a.result?.error ?? 'failed'
                  : a.result?.detail ?? undefined,
            }))
          : undefined,
      restored: true,
    }));

  // ── Session restore on mount / sheet change ───────────────────────────────
  // Restore order: localStorage session id → (if missing or stale) the most
  // recent session for this sheet from the backend. History must survive a
  // page refresh even if localStorage was cleared or points at a deleted
  // session — same behavior as the Analytics page.
  useEffect(() => {
    const key = `chat_session_${sheetId}`;
    const saved = localStorage.getItem(key);
    sessionIdRef.current = saved && saved !== NEW_CHAT_SENTINEL ? saved : null;
    setMessages([]);
    setHasEarlier(false);
    setUndoneIds(new Map());
    setDocContext(loadDocCtx(sessionIdRef.current));

    // User explicitly started a new chat — don't resurrect the old one
    if (saved === NEW_CHAT_SENTINEL) {
      setRestoring(false);
      return;
    }

    let cancelled = false;
    setRestoring(true);
    const loadSession = async (sessionId: string) => {
      const res = await api.get(`/api/chat/sessions/${sessionId}/messages`, {
        params: { limit: HISTORY_PAGE },
      });
      if (cancelled) return;
      sessionIdRef.current = sessionId;
      localStorage.setItem(key, sessionId);
      setMessages(mapBackendMessages(res.data.messages || []));
      setHasEarlier(res.data.has_earlier || false);
      setDocContext(loadDocCtx(sessionId));
    };

    (async () => {
      if (saved) {
        try {
          await loadSession(saved);
          return;
        } catch (err: any) {
          if (err?.response?.status === 404) {
            // Stale id (session deleted / DB changed) — clear and fall back
            localStorage.removeItem(key);
          } else {
            // Transient failure — keep the stored id, don't switch sessions
            console.error('[ChatPanel] Failed to load history:', err);
            return;
          }
        }
      }
      try {
        const res = await api.get('/api/chat/sessions', { params: { sheet_id: sheetId } });
        const latest = (res.data || [])[0]; // newest first
        if (latest && !cancelled) await loadSession(latest.id);
      } catch (err) {
        console.error('[ChatPanel] Session fallback failed:', err);
      }
    })().finally(() => {
      if (!cancelled) setRestoring(false);
    });

    return () => {
      cancelled = true;
    };
  }, [sheetId, loadDocCtx]);

  // Abort in-flight request on unmount
  useEffect(() => () => abortRef.current?.abort(), []);

  // Auto-scroll
  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [messages, isRunning, isExtracting]);

  // ── Session management ────────────────────────────────────────────────────
  const clearSession = useCallback(() => {
    sessionIdRef.current = null;
    // Sentinel (not a plain remove): a missing key means "restore the latest
    // conversation from the backend", which would undo the user's New-chat.
    localStorage.setItem(`chat_session_${sheetId}`, NEW_CHAT_SENTINEL);
    setMessages([]);
    setHasEarlier(false);
    setUndoneIds(new Map());
    setShowHistory(false);
    // A new chat starts with NO document context (draft scope only)
    saveDocCtx(null, null);
    setDocContext(null);
  }, [sheetId, saveDocCtx]);

  const switchSession = useCallback(async (session: SessionSummary) => {
    try {
      const res = await api.get(`/api/chat/sessions/${session.id}/messages`, {
        params: { limit: HISTORY_PAGE },
      });
      sessionIdRef.current = session.id;
      localStorage.setItem(`chat_session_${sheetId}`, session.id);
      setMessages(mapBackendMessages(res.data.messages || []));
      setHasEarlier(res.data.has_earlier || false);
      setUndoneIds(new Map());
      // Load THIS conversation's document context — never the previous one's
      setDocContext(loadDocCtx(session.id));
    } catch (err) {
      console.error('[ChatPanel] Failed to switch session:', err);
    }
    setShowHistory(false);
  }, [sheetId, loadDocCtx]);

  const loadEarlier = useCallback(async () => {
    const sessionId = sessionIdRef.current;
    const oldest = messages.find((m) => m.restored);
    if (!sessionId || !oldest) return;
    try {
      const res = await api.get(`/api/chat/sessions/${sessionId}/messages`, {
        params: { limit: HISTORY_PAGE, before_id: oldest.id },
      });
      setMessages((prev) => [...mapBackendMessages(res.data.messages || []), ...prev]);
      setHasEarlier(res.data.has_earlier || false);
    } catch (err) {
      console.error('[ChatPanel] Failed to load earlier:', err);
    }
  }, [messages]);

  // ── File attachments ──────────────────────────────────────────────────────
  const handleFileSelect = useCallback((e: React.ChangeEvent<HTMLInputElement>) => {
    const selected = Array.from(e.target.files || []);
    if (selected.length === 0) return;
    setAttachedFiles((prev) => [...prev, ...selected].slice(0, MAX_FILES));
    if (fileInputRef.current) fileInputRef.current.value = '';
  }, []);

  const removeFile = useCallback((index: number) => {
    setAttachedFiles((prev) => prev.filter((_, i) => i !== index));
  }, []);

  const handlePaste = useCallback((e: React.ClipboardEvent) => {
    const items = Array.from(e.clipboardData.items);
    const imageItems = items.filter((item) => item.type.startsWith('image/'));
    if (imageItems.length === 0) return;
    e.preventDefault();
    const files = imageItems.map((i) => i.getAsFile()).filter((f): f is File => f !== null);
    if (files.length > 0) setAttachedFiles((prev) => [...prev, ...files].slice(0, MAX_FILES));
  }, []);

  // ── Undo ──────────────────────────────────────────────────────────────────
  // Undo a DATA change: drop the last delta batch. Truth is base + remaining
  // deltas, so this exactly restores the prior state — there is no snapshot to
  // restore from, and none is needed.
  const handleBaseUndo = useCallback(async (msg: ChatMsg) => {
    setUndoingId(msg.id);
    try {
      await api.post(`/api/sheets/${sheetId}/undo`);
      setUndoneIds((prev) => new Map(prev).set(msg.id, null));
      onDataChanged?.();
    } catch (err: any) {
      console.error('[ChatPanel] Base undo failed:', err);
      setMessages((prev) => [...prev, {
        id: crypto.randomUUID(),
        role: 'assistant',
        content: `Undo failed: ${err.response?.data?.detail || err.message}`,
        isError: true,
      }]);
    } finally {
      setUndoingId(null);
    }
  }, [sheetId, onDataChanged]);

  // ── Agent (goal) mode ─────────────────────────────────────────────────────

  /** Turn an agent response into a chat message. */
  const agentMsg = (d: any, id?: string): ChatMsg => ({
    id: id ?? crypto.randomUUID(),
    role: 'assistant',
    content: d.explanation || '',
    sql: d.executed_sql ?? [],
    dataChanged: !!d.data_changed,
    pending: d.pending ?? [],
    conversation: d.conversation ?? [],
    committed: d.committed ?? [],
    writeSummary: (d.committed ?? []).length
      ? `Done: ${d.committed.map((c: WriteRecord) =>
          c.is_schema_change
            ? c.purpose
            : `${c.purpose} — ${c.rows_affected.toLocaleString()} row(s)`
        ).join('; ')}. You can undo this.`
      : null,
  });

  const runAgent = useCallback(async (goal: string) => {
    setSteps([]);
    try {
      // Streamed, so the user sees what it is doing. Plain fetch rather than
      // axios: this is a byte stream, not a JSON body.
      const res = await fetch(`/api/sheets/${sheetId}/agent/stream`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          ...(localStorage.getItem('token')
            ? { Authorization: `Bearer ${localStorage.getItem('token')}` }
            : {}),
        },
        body: JSON.stringify({ goal }),
      });
      if (!res.ok || !res.body) throw new Error(`Agent request failed (${res.status})`);

      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buf = '';
      let finished = false;

      while (!finished) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        // Events are separated by a blank line; the last chunk may be partial.
        const chunks = buf.split('\n\n');
        buf = chunks.pop() ?? '';
        for (const chunk of chunks) {
          const line = chunk.split('\n').find((l) => l.startsWith('data: '));
          if (!line) continue;
          const ev = JSON.parse(line.slice(6));
          if (ev.type === 'step') {
            setSteps((prev) => [...prev, [ev.label, ev.detail].filter(Boolean).join(' — ')]);
          } else if (ev.type === 'step_failed') {
            setSteps((prev) => [...prev, `⚠ ${ev.detail}`]);
          } else if (ev.type === 'error') {
            throw new Error(ev.detail);
          } else if (ev.type === 'done') {
            setMessages((prev) => [...prev, agentMsg(ev.turn)]);
            if (ev.turn.data_changed) onDataChanged?.();
            finished = true;
          }
        }
      }
    } catch (err: any) {
      setMessages((prev) => [...prev, {
        id: crypto.randomUUID(), role: 'assistant', isError: true,
        content: `Agent run failed: ${err.response?.data?.detail || err.message}`,
      }]);
    } finally {
      setSteps([]);
    }
  }, [sheetId, onDataChanged]);

  /** Submit the user's keep/skip decisions and let the run continue. */
  const submitApprovals = useCallback(async (msg: ChatMsg) => {
    if (!msg.pending?.length) return;
    setApprovingId(msg.id);
    const approvals: Record<string, boolean> = {};
    const counted: Record<string, [string, string, number]> = {};
    for (const p of msg.pending) {
      approvals[p.approval_id] = !skipped.has(p.approval_id);
      // Echo the measured count so an approved write does not re-run its
      // execute-and-rollback server-side.
      counted[p.approval_id] = [p.sql, p.purpose, p.rows_affected];
    }
    try {
      const res = await api.post(`/api/sheets/${sheetId}/agent/resume`, {
        approvals, conversation: msg.conversation ?? [], counted,
      });
      setMessages((prev) => [
        ...prev.map((m) => (m.id === msg.id ? { ...m, resolved: true } : m)),
        agentMsg(res.data),
      ]);
      if (res.data.data_changed) onDataChanged?.();
    } catch (err: any) {
      setMessages((prev) => [...prev, {
        id: crypto.randomUUID(), role: 'assistant', isError: true,
        content: `Couldn't apply: ${err.response?.data?.detail || err.message}`,
      }]);
    } finally {
      setApprovingId(null);
    }
  }, [sheetId, skipped, onDataChanged]);

  // ── Send ──────────────────────────────────────────────────────────────────
  const handleSend = useCallback(async () => {
    const displayText = input.trim();
    if ((!displayText && attachedFiles.length === 0) || isRunning) return;

    setInput('');
    setIsRunning(true);
    setMessages((prev) => [...prev, {
      id: crypto.randomUUID(),
      role: 'user',
      content: displayText || '(attached document)',
    }]);

    abortRef.current = new AbortController();
    const signal = abortRef.current.signal;
    // The streaming answer's placeholder message, while there is one.
    let liveId: string | null = null;

    try {
      let messageToSend = displayText;
      let newDocCtx: { filename: string; markdown: string } | null = null;

      // ── File extraction path ─────────────────────────────────────────────
      if (attachedFiles.length > 0) {
        setIsExtracting(true);
        const formData = new FormData();
        for (const file of attachedFiles) formData.append('files', file);
        const names = attachedFiles.map((f) => f.name).join(', ');
        setAttachedFiles([]);

        let extractedMarkdown = '';
        try {
          const extractRes = await api.post('/api/files/extract-for-chat', formData, {
            headers: { 'Content-Type': 'multipart/form-data' },
            signal,
          });
          extractedMarkdown = extractRes.data.markdown || '';
        } catch (extractErr) {
          console.error('[ChatPanel] File extraction failed:', extractErr);
          extractedMarkdown = '[Document extraction failed. Proceeding without file content.]';
        } finally {
          setIsExtracting(false);
        }

        if (extractedMarkdown) {
          newDocCtx = { filename: names, markdown: extractedMarkdown };
          setDocContext(newDocCtx);
          saveDocCtx(sessionIdRef.current, newDocCtx);
          messageToSend = `[Attached Document(s)]\n${extractedMarkdown}\n\nUser message: ${displayText || 'Please process the attached document.'}`;
        }
      } else if (docContext) {
        // Re-inject THIS conversation's document context for follow-ups
        messageToSend = `[Attached Document: ${docContext.filename} — re-injected for context]\n${docContext.markdown}\n\nUser message: ${displayText}`;
      }

      // Flush pending manual edits first: the backend reads the persisted
      // sheet, which must reflect what is currently on screen.
      try {
        await onBeforeSend?.();
      } catch { /* a failed flush must not block chat */ }

      // ── Goal mode: one request, several steps, pauses to be approved ─────
      if (agentMode) {
        await runAgent(messageToSend);
        setIsRunning(false);
        return;
      }

      // ── Main AI call (reactive: one question, one answer), streamed ───────
      // A live message shows the thinking and then the answer as they arrive;
      // the `done` event's response replaces it with the server's final word.
      const context = getSheetContext();
      liveId = crypto.randomUUID();
      const startedAt = Date.now();
      setMessages((prev) => [...prev, {
        id: liveId!, role: 'assistant', content: '', live: true, status: 'Thinking…', trace: [],
      }]);
      const patch = (fn: (m: ChatMsg) => ChatMsg) =>
        setMessages((prev) => prev.map((m) => (m.id === liveId ? fn(m) : m)));

      let final: any = null;
      let failure: string | null = null;
      await streamChat(
        { session_id: sessionIdRef.current, sheet_id: sheetId, message: messageToSend, context },
        signal,
        (ev) => {
          switch (ev.type) {
            case 'status':
              patch((m) => ({ ...m, status: ev.text }));
              break;
            case 'thinking':
              patch((m) => ({
                ...m,
                thinking: (m.thinking || '') + (ev.new_part && m.thinking ? '\n\n' : '') + ev.text,
              }));
              break;
            case 'text':
              patch((m) => ({
                ...m,
                content: m.content + ev.text,
                thoughtMs: m.thoughtMs ?? Date.now() - startedAt,
              }));
              break;
            case 'reset':
              patch((m) => ({ ...m, content: '' }));
              break;
            case 'step':
              patch((m) => ({
                ...m,
                trace: [...(m.trace || []), { text: ev.text, detail: ev.detail, ok: ev.ok }],
              }));
              break;
            case 'done':
              final = ev.response;
              break;
            case 'error':
              failure = ev.detail || `error ${ev.status}`;
              break;
          }
        }
      );
      if (failure || !final) throw new Error(failure || 'The answer stopped before it finished.');
      const response = { data: final };

      const {
        message_id,
        session_id,
        explanation,
        actions,
        dropped_actions,
        plan,
        executed_sql,
        data_changed,
        write_summary,
        format_rules,
      } = response.data;

      // Persist / migrate session identity
      if (session_id && session_id !== sessionIdRef.current) {
        const hadDraftCtx = sessionIdRef.current === null;
        sessionIdRef.current = session_id;
        localStorage.setItem(`chat_session_${sheetId}`, session_id);
        // Migrate draft-scope doc context to the real session
        if (hadDraftCtx) {
          const ctx = newDocCtx ?? docContext ?? loadDocCtx(null);
          if (ctx) saveDocCtx(session_id, ctx);
          saveDocCtx(null, null);
        }
      } else if (newDocCtx && session_id) {
        saveDocCtx(session_id, newDocCtx);
      }

      // ── Execute actions and build HONEST chips from the real result ─────
      const chips: Chip[] = [];
      let saveWarning = false;
      let anySucceeded = false;

      if (actions && actions.length > 0) {
        const outcome = await onActionsReceived(actions as ActionItem[]);
        if (outcome) {
          for (const r of outcome.result.results) {
            chips.push({
              name: r.action,
              ok: r.success,
              detail: r.success ? r.detail : r.error || 'failed to execute',
            });
          }
          anySucceeded = outcome.result.succeeded > 0;
          saveWarning = anySucceeded && !outcome.saved;
          // Report the REAL outcomes to the backend (fire-and-forget): they
          // get stored on the message and included in conversation history,
          // so the AI knows on later turns what actually happened.
          if (message_id) {
            api.post(`/api/chat/messages/${message_id}/results`, {
              results: outcome.result.results.map((r) => ({
                action: r.action,
                success: r.success,
                error: r.error ?? null,
                detail: r.detail ?? null,
              })),
            }).catch((err) => console.warn('[ChatPanel] Result report failed:', err));
          }
        } else {
          for (const a of actions) {
            chips.push({ name: a.name, ok: false, detail: 'sheet not ready' });
          }
        }
      }
      for (const d of dropped_actions || []) {
        chips.push({ name: d.name, ok: false, detail: d.reason });
      }

      // Base-file sheet data changed via delta — refresh the windowed view.
      if (data_changed) onDataChanged?.();
      if (format_rules) onFormatRules?.(format_rules);

      const finishedLiveId = liveId;
      liveId = null;
      setMessages((prev) => prev.map((m) => (m.id !== finishedLiveId ? m : {
        id: message_id || crypto.randomUUID(),
        role: 'assistant',
        // The server's final text, not the streamed copy: it is the one that
        // went through validation (e.g. a phantom "Done:" line removed).
        content: explanation || 'Done.',
        thinking: m.thinking,
        trace: m.trace,
        thoughtMs: m.thoughtMs ?? Date.now() - startedAt,
        plan: Array.isArray(plan) && plan.length > 0 ? plan : undefined,
        chips: chips.length > 0 ? chips : undefined,
        sql: Array.isArray(executed_sql) && executed_sql.length > 0 ? executed_sql : undefined,
        // Undo only when something actually changed
        dataChanged: !!data_changed,
        writeSummary: write_summary ?? null,
        saveWarning,
      })));
    } catch (err: any) {
      // A half-streamed answer must not stay on screen as if it were one.
      if (liveId) {
        const dead = liveId;
        setMessages((prev) => prev.filter((m) => m.id !== dead));
      }
      if (err.name === 'AbortError' || err.name === 'CanceledError') return;
      setIsExtracting(false);
      const errorText = err.response?.data?.detail || err.message || 'Failed to get AI response';
      setMessages((prev) => [...prev, {
        id: crypto.randomUUID(),
        role: 'assistant',
        content: `Sorry, something went wrong: ${errorText}`,
        isError: true,
      }]);
    } finally {
      setIsRunning(false);
    }
  }, [
    input, attachedFiles, isRunning, sheetId, docContext,
    getSheetContext, onBeforeSend, onActionsReceived, saveDocCtx, loadDocCtx,
    agentMode, runAgent,
  ]);

  // ── `@` table mentions ───────────────────────────────────────────────────

  const matches = mention
    ? tables.filter((t) => t.name.toLowerCase().startsWith(mention.query.toLowerCase()))
    : [];

  /** Track an `@word` at the caret. Only fires directly after whitespace or at
   *  the start, so an email address in a question doesn't open the menu. */
  const syncMention = (value: string, caret: number) => {
    const upto = value.slice(0, caret);
    const at = upto.lastIndexOf('@');
    if (at === -1 || (at > 0 && !/\s/.test(upto[at - 1]))) {
      setMention(null);
      return;
    }
    const query = upto.slice(at + 1);
    if (/[\s@]/.test(query)) {
      setMention(null);
      return;
    }
    setMention({ query, start: at });
  };

  const applyMention = (name: string) => {
    if (!mention) return;
    const before = input.slice(0, mention.start);
    const after = input.slice(mention.start + 1 + mention.query.length);
    const next = `${before}${name}${after.startsWith(' ') ? '' : ' '}${after}`;
    setInput(next);
    setMention(null);
    // Caret goes after the inserted name, not to the end — people mention a
    // table mid-sentence at least as often as at the end.
    const caret = before.length + name.length + 1;
    requestAnimationFrame(() => {
      composerRef.current?.focus();
      composerRef.current?.setSelectionRange(caret, caret);
    });
  };

  const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    // The menu owns Enter/Tab/Escape while it is open, or picking a table
    // would send the message instead.
    if (mention && matches.length) {
      if (e.key === 'Enter' || e.key === 'Tab') {
        e.preventDefault();
        applyMention(matches[0].name);
        return;
      }
      if (e.key === 'Escape') {
        e.preventDefault();
        setMention(null);
        return;
      }
    }
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      handleSend();
    }
  };

  // A finding's Fix button lands here. Deliberately fills the box instead of
  // sending: the user reads what is about to be asked, and can edit it. The
  // nonce is what lets the SAME finding be clicked twice.
  useEffect(() => {
    if (!prefill) return;
    setInput(prefill.text);
    if (prefill.goalMode) setAgentMode(true);
    requestAnimationFrame(() => {
      const el = composerRef.current;
      el?.focus();
      el?.setSelectionRange(prefill.text.length, prefill.text.length);
    });
  }, [prefill?.nonce]);   // eslint-disable-line react-hooks/exhaustive-deps

  // Grow the composer to fit what's been typed, up to a cap.
  //
  // A one-line box for "clean the Vendor column, fold the spelling variants,
  // and drop rows with no invoice number" hides most of the sentence behind a
  // 20px scroll — which makes people write shorter, vaguer instructions, and
  // vague instructions are what the agent handles worst.
  //
  // Height is reset to auto before measuring: scrollHeight only ever grows
  // against a fixed height, so without the reset the box can never shrink back
  // down after text is deleted.
  useEffect(() => {
    const el = composerRef.current;
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = `${Math.min(el.scrollHeight, 168)}px`;
  }, [input]);

  // ── Render ────────────────────────────────────────────────────────────────
  return (
    <div className="w-full h-full min-w-0 flex flex-col border-l border-border bg-white">
      {/* Header */}
      <div className="h-14 flex items-center pl-3.5 pr-2.5 border-b border-border shrink-0 gap-1.5">
        <span className="w-8 h-8 rounded-lg bg-brand flex items-center justify-center shrink-0">
          <Sparkles size={15} className="text-white" />
        </span>
        <span className="flex-1 min-w-0 leading-tight ml-1">
          <span className="block text-[13px] font-semibold text-text-primary truncate">SheetAI Assistant</span>
          <span className="block text-[11px] text-text-muted truncate">
            Reads this sheet · data changes can be undone
          </span>
        </span>
        <button
          className="text-text-muted hover:text-text-primary hover:bg-hover p-1.5 rounded-md transition-colors"
          onClick={() => setShowHistory((v) => !v)}
          title={showHistory ? 'Back to chat' : 'Chat history'}
          type="button"
        >
          {showHistory ? <ArrowLeft size={15} /> : <History size={15} />}
        </button>
        {onToggleFullscreen && (
          <button
            className="text-text-muted hover:text-text-primary px-1 py-1 rounded-md transition-colors"
            onClick={onToggleFullscreen}
            title={isFullscreen ? 'Exit fullscreen (Esc)' : 'Fullscreen — for reading long answers'}
            type="button"
            aria-pressed={isFullscreen}
          >
            {isFullscreen ? (
              <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                <polyline points="4 14 10 14 10 20" />
                <polyline points="20 10 14 10 14 4" />
              </svg>
            ) : (
              <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                <polyline points="15 3 21 3 21 9" />
                <polyline points="9 21 3 21 3 15" />
                <line x1="21" y1="3" x2="14" y2="10" />
                <line x1="3" y1="21" x2="10" y2="14" />
              </svg>
            )}
          </button>
        )}
        {onHide && (
          <button
            className="text-text-muted hover:text-text-primary px-1 py-1 rounded-md transition-colors"
            onClick={onHide}
            title="Hide panel (Ctrl+/) — the conversation is kept"
            type="button"
          >
            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
              <polyline points="13 17 18 12 13 7" />
              <polyline points="6 17 11 12 6 7" />
            </svg>
          </button>
        )}
        <button
          className="flex items-center gap-1 text-[11.5px] font-medium text-brand-text border border-border hover:border-brand px-2 h-7 rounded-md transition-colors ml-0.5"
          onClick={clearSession}
          title="New chat"
          type="button"
        >
          <Plus size={13} /> New
        </button>
      </div>

      {/* History sidebar (replaces the thread visually) */}
      {showHistory ? (
        <ChatHistorySidebar
          sheetId={sheetId}
          activeSessionId={sessionIdRef.current}
          onBack={() => setShowHistory(false)}
          onSelectSession={switchSession}
          onNewChat={clearSession}
        />
      ) : (
        <>
          {/* Messages */}
          {/* Capped to a reading width once the panel is wide. Text running
              the full span of a 1400px window is measurably harder to read,
              and answers here are often several paragraphs. */}
          <div
            className={`flex-1 overflow-y-auto px-3 py-3 flex flex-col gap-3 w-full ${
              isFullscreen ? 'max-w-[820px] mx-auto' : ''
            }`}
          >
            {hasEarlier && (
              <button
                className="w-full py-1 text-[11px] text-text-muted hover:text-text-primary transition-colors"
                onClick={loadEarlier}
                type="button"
              >
                ↑ Load earlier messages
              </button>
            )}

            {messages.length === 0 && !isRunning && !restoring && (
              <div className="flex flex-col gap-4 pt-1">
                {contextTitle && (
                  <div>
                    <div className="text-[10.5px] font-semibold tracking-wider text-text-muted mb-1.5">
                      CONTEXT
                    </div>
                    <div className="flex items-center gap-2.5 border border-border rounded-lg px-3 py-2.5 bg-primary">
                      <FileSpreadsheet size={16} className="text-accent-green shrink-0" />
                      <div className="min-w-0">
                        <div className="text-[12.5px] font-medium text-text-primary truncate">
                          {contextTitle}
                        </div>
                        {contextDetail && (
                          <div className="text-[11px] text-text-muted truncate">{contextDetail}</div>
                        )}
                      </div>
                    </div>
                  </div>
                )}
                <div>
                  <div className="text-[10.5px] font-semibold tracking-wider text-text-muted mb-1.5">
                    SUGGESTED FOR THIS SHEET
                  </div>
                  <div className="flex flex-col gap-1.5">
                    {SUGGESTIONS.map((s) => (
                      <button
                        key={s}
                        type="button"
                        onClick={() => {
                          // Fills, never sends: the user still decides.
                          setInput(s);
                          requestAnimationFrame(() => composerRef.current?.focus());
                        }}
                        className="text-left text-[12.5px] text-text-primary border border-border rounded-lg px-3 py-2 hover:border-brand hover:bg-brand-light transition-colors"
                      >
                        {s}
                      </button>
                    ))}
                  </div>
                </div>
              </div>
            )}

            {messages.map((msg) =>
              msg.role === 'user' ? (
                <div key={msg.id} className="flex justify-end">
                  <div
                    className={`max-w-[90%] bg-brand-light rounded-[8px_8px_2px_8px] px-2.5 py-1.5 text-[12px] leading-[18px] text-text-primary ${msg.restored ? 'opacity-75' : ''}`}
                  >
                    {msg.content}
                  </div>
                </div>
              ) : (
                <div key={msg.id} className={`flex flex-col gap-1 max-w-[96%] ${msg.restored ? 'opacity-75' : ''}`}>
                  <span className="text-[10px] font-medium text-text-muted">SheetAI</span>
                  <ThinkingBlock msg={msg} />
                  {/* Model's checklist — visible plan before the answer */}
                  {msg.plan && msg.plan.length > 0 && (
                    <div className="bg-[#F7F5F0] border border-border rounded-md px-2 py-1.5 mb-0.5">
                      {msg.plan.map((step, i) => (
                        <div key={i} className="text-[10.5px] text-text-secondary leading-[16px]">
                          {i + 1}. {step}
                        </div>
                      ))}
                    </div>
                  )}
                  {msg.isError ? (
                    <div className="text-[12px] leading-[18px] text-red-600">{msg.content}</div>
                  ) : msg.live && !msg.content ? null : (
                    <div className="text-[12px] leading-[18px]">
                      <MarkdownMessage content={msg.content} />
                      {msg.live && (
                        <span className="inline-block w-[6px] h-[13px] bg-brand/70 align-[-2px] ml-0.5 animate-pulse" />
                      )}
                    </div>
                  )}

                  {/* Honest action chips — from real execution results */}
                  {msg.chips && msg.chips.length > 0 && (
                    <>
                      <div className="flex flex-wrap gap-1 mt-0.5">
                        {msg.chips.map((chip, i) => (
                          <span
                            key={i}
                            title={chip.detail}
                            className={`text-[10px] px-1.5 py-0.5 rounded border font-medium ${
                              chip.ok === true
                                ? 'bg-[#EEF5F1] border-[#C8E4D4] text-[#1E6B40]'
                                : chip.ok === false
                                  ? 'bg-red-50 border-red-200 text-red-600'
                                  : 'bg-hover border-border text-text-secondary'
                            }`}
                          >
                            {chip.ok === true ? '✓' : chip.ok === false ? '✗' : '·'} {chip.name}
                          </span>
                        ))}
                      </div>
                      {/* Quantitative outcomes — what ACTUALLY happened */}
                      {msg.chips.some((c) => c.ok === true && c.detail) && (
                        <div className="mt-0.5">
                          {msg.chips.filter((c) => c.ok === true && c.detail).map((c, i) => (
                            <div key={i} className="text-[10.5px] text-text-muted">
                              → {c.detail}
                            </div>
                          ))}
                        </div>
                      )}
                    </>
                  )}

                  {/* The SQL behind the answer — collapsed, never hidden.
                      Silent-wrong-answer is the P0 failure class; showing the
                      query is what lets a user catch one. */}
                  {msg.sql && msg.sql.length > 0 && (
                    <details className="mt-1 group">
                      <summary className="text-[10px] text-text-muted cursor-pointer select-none hover:text-text-secondary list-none">
                        <span className="inline-block transition-transform group-open:rotate-90">›</span>{' '}
                        {msg.sql.length === 1 ? 'View the query' : `View ${msg.sql.length} queries`}
                        {msg.sql.some((q) => q.error) && (
                          <span className="text-red-600"> · {msg.sql.filter((q) => q.error).length} failed</span>
                        )}
                      </summary>
                      <div className="mt-1 flex flex-col gap-1.5">
                        {msg.sql.map((q, i) => (
                          <div key={i} className="bg-[#F7F5F0] border border-border rounded-md px-2 py-1.5">
                            <div className="flex items-baseline justify-between gap-2">
                              <span className="text-[10px] font-medium text-text-secondary">{q.purpose}</span>
                              <span className="text-[9.5px] text-text-muted shrink-0">
                                {q.error
                                  ? 'failed'
                                  : `${q.row_count ?? 0} row${q.row_count === 1 ? '' : 's'}${
                                      q.ms != null ? ` · ${q.ms}ms` : ''
                                    }`}
                              </span>
                            </div>
                            <pre className="mt-1 text-[10px] leading-[15px] text-text-primary whitespace-pre-wrap break-words font-mono">
                              {q.sql}
                            </pre>
                            {q.error && (
                              <div className="mt-1 text-[10px] text-red-600 break-words">{q.error}</div>
                            )}
                          </div>
                        ))}
                      </div>
                    </details>
                  )}

                  {msg.saveWarning && (
                    <div className="text-[10.5px] text-amber-600 mt-0.5">
                      ⚠ Changes applied but not yet saved — autosave is retrying.
                    </div>
                  )}

                  {/* The server's VERIFIED outcome. The message text above is
                      the model's stated intent; this line is the only claim
                      that something actually happened. */}
                  {/* Goal mode paused: these are the changes it wants to
                      make, each with a count the SERVER measured. Nothing has
                      been written yet. */}
                  {!!msg.pending?.length && !msg.resolved && (
                    <div className="mt-1.5 rounded border border-amber-300 bg-amber-50 p-2">
                      <div className="text-[10.5px] font-semibold uppercase tracking-wide text-amber-700 mb-1.5">
                        {msg.pending.length} change{msg.pending.length > 1 ? 's' : ''} need your approval
                      </div>
                      <div className="flex flex-col gap-1.5">
                        {msg.pending.map((p) => {
                          const skip = skipped.has(p.approval_id);
                          return (
                            <label
                              key={p.approval_id}
                              className={`flex gap-2 items-start cursor-pointer text-[11.5px] ${skip ? 'opacity-45' : ''}`}
                            >
                              <input
                                type="checkbox"
                                className="mt-0.5"
                                checked={!skip}
                                disabled={approvingId === msg.id}
                                onChange={() =>
                                  setSkipped((prev) => {
                                    const next = new Set(prev);
                                    if (next.has(p.approval_id)) next.delete(p.approval_id);
                                    else next.add(p.approval_id);
                                    return next;
                                  })
                                }
                              />
                              <span>
                                <span className={skip ? 'line-through' : ''}>{p.purpose}</span>
                                <span className="ml-1 font-semibold tabular-nums">
                                  {p.is_schema_change
                                    ? '· changes the sheet’s columns'
                                    : `· ${p.rows_affected.toLocaleString()} row(s)`}
                                </span>
                                <code className="block mt-0.5 text-[10px] text-text-muted whitespace-pre-wrap break-all">
                                  {p.sql}
                                </code>
                              </span>
                            </label>
                          );
                        })}
                      </div>
                      <button
                        type="button"
                        className="mt-2 rounded bg-amber-700 px-2.5 py-1 text-[11px] font-medium text-white disabled:opacity-50"
                        disabled={approvingId === msg.id}
                        onClick={() => submitApprovals(msg)}
                      >
                        {approvingId === msg.id
                          ? 'Applying…'
                          : msg.pending.every((p) => skipped.has(p.approval_id))
                            ? 'Skip all and continue'
                            : 'Apply selected'}
                      </button>
                    </div>
                  )}

                  {msg.writeSummary && (
                    <div className="text-[11px] text-emerald-700 bg-emerald-50 border border-emerald-200 rounded px-2 py-1 mt-1">
                      ✓ {msg.writeSummary}
                    </div>
                  )}

                  {/* Base-file data change — undo drops the last delta batch */}
                  {msg.dataChanged && (
                    <div className="flex items-center gap-2 mt-0.5">
                      <button
                        className="text-[10.5px] text-text-muted hover:text-text-primary disabled:opacity-50 transition-colors"
                        onClick={() => handleBaseUndo(msg)}
                        disabled={undoingId === msg.id || undoneIds.has(msg.id)}
                        title="Revert this change"
                        type="button"
                      >
                        {undoneIds.has(msg.id)
                          ? '✓ Undone'
                          : undoingId === msg.id
                            ? 'Undoing…'
                            : '↩ Undo this change'}
                      </button>
                    </div>
                  )}

                </div>
              )
            )}

            {isExtracting && (
              <div className="flex items-center gap-1.5 px-2.5 py-1.5 bg-[#F5F3EE] rounded-lg text-[11px] italic text-text-secondary">
                <span className="animate-pulse">●</span>
                Extracting document… this may take 15–30 seconds
              </div>
            )}
            {isRunning && !isExtracting && !messages.some((m) => m.live) && (
              <div className="px-1">
                <div className="flex items-center gap-1.5 text-[11px] italic text-text-muted">
                  <span className="animate-pulse">●</span>
                  {steps.length ? 'Working…' : 'SheetAI is thinking…'}
                </div>
                {/* What it is actually doing. A goal run takes ~30s across
                    several model calls; silence for that long reads as hung. */}
                {steps.length > 0 && (
                  <ol className="mt-1 flex flex-col gap-0.5 border-l border-border pl-2">
                    {steps.map((s, i) => (
                      <li
                        key={i}
                        className={`text-[10.5px] ${
                          i === steps.length - 1 ? 'text-text-primary' : 'text-text-muted'
                        }`}
                      >
                        {i === steps.length - 1 ? '▸ ' : '✓ '}
                        {s}
                      </li>
                    ))}
                  </ol>
                )}
              </div>
            )}
            <div ref={bottomRef} />
          </div>

          {/* Composer */}
          <div className="border-t border-border shrink-0" onPaste={handlePaste}>
            <div className={`relative p-2 w-full ${isFullscreen ? 'max-w-[820px] mx-auto' : ''}`}>
              {/* `@` table picker. Attached tables carry names the model uses
                  in SQL (`vendors`) that a person has no way to guess, so this
                  is where they find out what they can point at. Mousedown, not
                  click: the textarea's blur fires first and would close it. */}
              {mention && matches.length > 0 && (
                <div className="absolute bottom-full left-2 right-2 mb-1 z-30 bg-white border border-border rounded-lg shadow-lg py-1 max-h-[180px] overflow-y-auto">
                  {matches.map((t, i) => (
                    <button
                      key={t.name}
                      onMouseDown={(e) => {
                        e.preventDefault();
                        applyMention(t.name);
                      }}
                      className={`w-full text-left px-2.5 py-1.5 hover:bg-hover ${
                        i === 0 ? 'bg-hover/60' : ''
                      }`}
                      type="button"
                    >
                      <span className="text-[11.5px] font-medium text-text-primary">{t.name}</span>
                      <span className="text-[10px] text-text-muted ml-1.5">{t.hint}</span>
                    </button>
                  ))}
                </div>
              )}

              {/* Document context badge (scoped to this conversation) */}
              {docContext && attachedFiles.length === 0 && (
                <div className="flex items-center gap-1 bg-[#EEF4FF] border border-[#C7D9FF] rounded-md px-1.5 py-[3px] mb-1.5">
                  <span className="text-[10px]">📄</span>
                  <span className="flex-1 text-[10px] text-[#3B63CC] truncate" title={docContext.filename}>
                    Context: {docContext.filename}
                  </span>
                  <button
                    className="text-[#3B63CC] text-[13px] leading-none opacity-70 hover:opacity-100"
                    onClick={() => {
                      setDocContext(null);
                      saveDocCtx(sessionIdRef.current, null);
                    }}
                    title="Clear document context"
                    type="button"
                  >
                    ×
                  </button>
                </div>
              )}

              {/* Attached file pills */}
              {attachedFiles.length > 0 && (
                <div className="flex flex-wrap gap-1 mb-1.5">
                  {attachedFiles.map((file, idx) => (
                    <div
                      key={idx}
                      className="flex items-center gap-1 bg-[#F0EDE6] border border-border-input rounded-md px-1.5 py-0.5 max-w-[160px]"
                    >
                      <span className="text-[10px]">📄</span>
                      <span className="text-[10px] text-text-primary truncate" title={file.name}>
                        {file.name}
                      </span>
                      <button
                        className="text-text-muted text-[13px] leading-none"
                        onClick={() => removeFile(idx)}
                        title="Remove file"
                        type="button"
                      >
                        ×
                      </button>
                    </div>
                  ))}
                </div>
              )}

              {/* Composer. Two rows, not one: the text field owns the full
                  width and the controls sit under it, so a long instruction is
                  readable while being written instead of scrolling inside a
                  20px slot squeezed between four buttons. */}
              <div className="flex flex-col gap-1 bg-white border border-border rounded-lg px-2 pt-1.5 pb-1 focus-within:border-brand transition-colors">
                <input
                  ref={fileInputRef}
                  type="file"
                  accept={ACCEPTED_TYPES}
                  multiple
                  className="hidden"
                  onChange={handleFileSelect}
                />

                <textarea
                  ref={composerRef}
                  value={input}
                  onChange={(e) => {
                    setInput(e.target.value);
                    syncMention(e.target.value, e.target.selectionStart ?? 0);
                  }}
                  onKeyDown={handleKeyDown}
                  onBlur={() => setMention(null)}
                  placeholder={agentMode ? 'Describe the job — e.g. clean this sheet…' : 'Ask about this sheet, or tell it what to change…'}
                  rows={1}
                  className="w-full bg-transparent border-none outline-none resize-none text-[12px] leading-[20px] text-text-primary placeholder:text-text-muted overflow-y-auto"
                />

                <div className="flex items-center gap-1">
                  {/* Goal mode. Off by default: a plain question must never pay
                      an agent's latency, so this is opt-in per message. */}
                  <button
                    className={`h-6 px-1.5 flex items-center justify-center rounded text-[10px] font-semibold uppercase tracking-wide shrink-0 transition-colors ${
                      agentMode
                        ? 'bg-amber-600 text-white'
                        : 'text-text-muted hover:text-text-primary border border-border'
                    }`}
                    onClick={() => setAgentMode((v) => !v)}
                    title={
                      agentMode
                        ? 'Goal mode ON — plans several steps and asks before writing. Click to turn off.'
                        : 'Goal mode — for open-ended jobs like "clean this sheet". Slower; asks before it writes.'
                    }
                    type="button"
                    aria-pressed={agentMode}
                  >
                    Goal
                  </button>
                  <button
                    className="w-6 h-6 flex items-center justify-center text-text-muted hover:text-text-primary shrink-0 transition-colors"
                    onClick={() => fileInputRef.current?.click()}
                    title={`Attach files (PDF, PNG, JPG) — max ${MAX_FILES}`}
                    type="button"
                  >
                    <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                      <path d="M21.44 11.05l-9.19 9.19a6 6 0 0 1-8.49-8.49l9.19-9.19a4 4 0 0 1 5.66 5.66l-9.2 9.19a2 2 0 0 1-2.83-2.83l8.49-8.48" />
                    </svg>
                  </button>

                  <span className="flex-1" />

                  {/* Only shown once there is a reason to know it — an empty
                      composer doesn't need a keyboard lesson. */}
                  {input.trim() && (
                    <span className="text-[10px] text-text-muted select-none pr-0.5">
                      ⏎ send · ⇧⏎ newline
                    </span>
                  )}
                  <button
                    className="w-[27px] h-[27px] rounded-md bg-brand hover:bg-brand-hover text-white flex items-center justify-center shrink-0 disabled:opacity-30"
                    onClick={handleSend}
                    disabled={isRunning || (!input.trim() && attachedFiles.length === 0)}
                    type="button"
                    title="Send"
                  >
                    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                      <line x1="22" y1="2" x2="11" y2="13" />
                      <polygon points="22 2 15 22 11 13 2 9 22 2" />
                    </svg>
                  </button>
                </div>
              </div>
              {/* Answers are read from the sheet, and a DATA change lands with an
                  Undo on the message that made it. Formatting has no undo yet,
                  so this must not say "every change". */}
              <div className="text-[10.5px] text-text-muted text-center mt-1.5">
                Answers come from your sheet · data changes can be undone
              </div>
            </div>
          </div>
        </>
      )}
    </div>
  );
};
