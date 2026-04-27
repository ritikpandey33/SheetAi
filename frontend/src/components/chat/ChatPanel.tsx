/**
 * ChatPanel.tsx — AI chat sidebar using assistant-ui.
 * 272px wide panel on the right side of the sheet page.
 * Uses useLocalRuntime with a ChatModelAdapter to bridge our backend.
 *
 * File upload flow:
 *  1. User attaches file(s) via paperclip button
 *  2. Files are shown as pills above the input
 *  3. On send: POST /api/files/extract-for-chat (parallel extraction)
 *  4. Extracted markdown is prepended to user message as [Attached Document] context
 *  5. Combined message goes to POST /api/ai/chat as normal
 *  6. AI reads content + user intent, decides what to do (append rows, answer question, etc.)
 *
 * Note: display_text (what user typed) is kept separate from document_context
 * for future chat history compatibility.
 */
import { useCallback, useContext, useEffect, useRef, useState, createContext } from 'react';
import {
  AssistantRuntimeProvider,
  useLocalRuntime,
  ThreadPrimitive,
  ComposerPrimitive,
  MessagePrimitive,
  type ChatModelAdapter,
  type ChatModelRunResult,
} from '@assistant-ui/react';
import type { ActionItem } from '../../stores/chatStore';
import api from '../../services/api';
import { ChatHistorySidebar, type SessionSummary } from './ChatHistorySidebar';

interface ChatPanelProps {
  sheetId: string;
  getSheetContext: () => { headers: string[]; sample_rows: string[][] };
  onActionsReceived: (actions: ActionItem[]) => void;
  onSheetRestore?: () => void;  // called after undo so the sheet reloads
}

// Allowed file types for chat attachment
const ACCEPTED_TYPES = '.pdf,.png,.jpg,.jpeg,.webp';
const MAX_FILES = 5;

// ── Undo Context ────────────────────────────────────────────────────
interface UndoContextValue {
  // UserMessage calls this on mount to get its stable turn index.
  // Both this counter and runTurnRef (in adapter.run) increment in lockstep
  // because UserMessage always mounts before adapter.run() is called for that turn.
  claimTurn: () => number;
  // React state — causes UserMessage to re-render when its version_id arrives
  // asynchronously (after the AI has responded).
  turnVersions: Record<number, string>;
  onUndo: (versionId: string) => Promise<void>;
}
const UndoContext = createContext<UndoContextValue | null>(null);

export const ChatPanel = ({ sheetId, getSheetContext, onActionsReceived, onSheetRestore }: ChatPanelProps) => {
  const sessionIdRef = useRef<string | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const [attachedFiles, setAttachedFiles] = useState<File[]>([]);
  const [isExtracting, setIsExtracting] = useState(false);
  const [showHistory, setShowHistory] = useState(false);  // sidebar vs chat view
  // Persists the last extracted document markdown for the session.
  // Auto-injected into every follow-up message so the AI always has fresh context.
  const [activeDocContext, setActiveDocContext] = useState<{ filename: string; markdown: string } | null>(null);

  // ── Undo — turn-indexed version tracking ─────────────────────────────
  // Each "turn" = one user message + one AI response.
  // UserMessage N mounts, calls claimTurn() → gets index N.
  // adapter.run() for turn N reads runTurnRef.current (also N) → stores version_id.
  // turnVersions is React STATE → UserMessage N re-renders automatically when version arrives.
  const [turnVersions, setTurnVersions] = useState<Record<number, string>>({});
  const userTurnRef = useRef(0);   // counter for UserMessage.claimTurn()
  const runTurnRef = useRef(0);    // counter for adapter.run()

  // ── Chat history ─────────────────────────────────────────────────
  // Messages fetched from the DB on mount. Rendered as a read-only list
  // above the live useLocalRuntime thread so the user sees full conversation
  // history even after a page refresh.
  interface HistoryMessage {
    id: string;
    role: 'user' | 'assistant';
    content: string;
    actions_json: any[];
  }
  const [historyMessages, setHistoryMessages] = useState<HistoryMessage[]>([]);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [hasEarlier, setHasEarlier] = useState(false);
  const historySessionRef = useRef<string | null>(null);  // session the history was loaded from

  // ── Session persistence + history fetch ─────────────────────────

  // On mount or sheetId change: restore session and fetch its history.
  useEffect(() => {
    const saved = localStorage.getItem(`chat_session_${sheetId}`);
    sessionIdRef.current = saved || null;

    // Reset history state when switching sheets
    setHistoryMessages([]);
    setHasEarlier(false);
    historySessionRef.current = null;

    if (!saved) return;

    // Fetch last 20 messages from the saved session
    historySessionRef.current = saved;
    setHistoryLoading(true);
    api
      .get(`/api/chat/sessions/${saved}/messages`, { params: { limit: 20 } })
      .then((res) => {
        setHistoryMessages(res.data.messages || []);
        setHasEarlier(res.data.has_earlier || false);
      })
      .catch((err) => console.error('[ChatPanel] Failed to load history:', err))
      .finally(() => setHistoryLoading(false));
  }, [sheetId]);

  // Call this to start a fresh session (New Chat button).
  const clearSession = useCallback(() => {
    sessionIdRef.current = null;
    localStorage.removeItem(`chat_session_${sheetId}`);
    setHistoryMessages([]);
    setHasEarlier(false);
    historySessionRef.current = null;
    setShowHistory(false);
    // Reset turn counters so the first message in the new session is turn 0.
    // Without this, the new session's UserMessages claim stale high indices
    // and turnVersions[N] would never match runTurnRef.current = N.
    userTurnRef.current = 0;
    runTurnRef.current = 0;
    setTurnVersions({});
  }, [sheetId]);

  // Switch to a different session from the History sidebar.
  // Loads that session's messages into historyMessages and makes it active.
  const switchSession = useCallback(async (session: SessionSummary) => {
    try {
      const res = await api.get(`/api/chat/sessions/${session.id}/messages`, {
        params: { limit: 20 },
      });
      // Update active session
      sessionIdRef.current = session.id;
      localStorage.setItem(`chat_session_${sheetId}`, session.id);
      historySessionRef.current = session.id;
      // Load messages + reset turn counters
      setHistoryMessages(res.data.messages || []);
      setHasEarlier(res.data.has_earlier || false);
      userTurnRef.current = 0;
      runTurnRef.current = 0;
      setTurnVersions({});
    } catch (err) {
      console.error('[ChatPanel] Failed to switch session:', err);
    }
    setShowHistory(false);  // close sidebar, show chat
  }, [sheetId]);

  // Pagination: load older messages before the oldest currently shown
  const loadEarlier = useCallback(async () => {
    const sessionId = historySessionRef.current;
    if (!sessionId || historyMessages.length === 0) return;
    const oldestId = historyMessages[0].id;
    try {
      const res = await api.get(`/api/chat/sessions/${sessionId}/messages`, {
        params: { limit: 20, before_id: oldestId },
      });
      setHistoryMessages((prev) => [...(res.data.messages || []), ...prev]);
      setHasEarlier(res.data.has_earlier || false);
    } catch (err) {
      console.error('[ChatPanel] Failed to load earlier:', err);
    }
  }, [historyMessages]);

  // ── File attachment handlers ──────────────────────────────────────────

  const handleFileSelect = useCallback((e: React.ChangeEvent<HTMLInputElement>) => {
    const selected = Array.from(e.target.files || []);
    if (selected.length === 0) return;

    setAttachedFiles(prev => {
      const combined = [...prev, ...selected];
      // Cap at MAX_FILES
      return combined.slice(0, MAX_FILES);
    });

    // Reset input so the same file can be re-attached if removed
    if (fileInputRef.current) fileInputRef.current.value = '';
  }, []);

  const removeFile = useCallback((index: number) => {
    setAttachedFiles(prev => prev.filter((_, i) => i !== index));
  }, []);

  const handlePaste = useCallback((e: React.ClipboardEvent) => {
    const items = Array.from(e.clipboardData.items);
    const imageItems = items.filter(item => item.type.startsWith('image/'));
    if (imageItems.length === 0) return; // let normal text paste work
    e.preventDefault();
    const files = imageItems
      .map(item => item.getAsFile())
      .filter((f): f is File => f !== null);
    if (files.length > 0) {
      setAttachedFiles(prev => [...prev, ...files].slice(0, MAX_FILES));
    }
  }, []);

  // ── ChatModelAdapter ──────────────────────────────────────────────────

  const adapter: ChatModelAdapter = {
    async run({ messages, abortSignal }): Promise<ChatModelRunResult> {
      const lastUserMsg = [...messages].reverse().find((m) => m.role === 'user');

      // display_text = what the user actually typed (stored separately for future history)
      const display_text =
        lastUserMsg?.content
          .filter((p): p is { type: 'text'; text: string } => p.type === 'text')
          .map((p) => p.text)
          .join(' ') || '';

      if (!display_text.trim() && attachedFiles.length === 0) {
        return { content: [{ type: 'text', text: 'Please type a message.' }] };
      }

      try {
        let message_to_send = display_text;

        // ── File upload path ─────────────────────────────────────────
        if (attachedFiles.length > 0) {
          setIsExtracting(true);

          const formData = new FormData();
          for (const file of attachedFiles) {
            formData.append('files', file);
          }

          let extractedMarkdown = '';
          let extractedFilename = '';
          try {
            const extractRes = await api.post('/api/files/extract-for-chat', formData, {
              headers: { 'Content-Type': 'multipart/form-data' },
              signal: abortSignal,
            });
            extractedMarkdown = extractRes.data.markdown || '';
            extractedFilename = attachedFiles.map(f => f.name).join(', ');
          } catch (extractErr: any) {
            console.error('[ChatPanel] File extraction failed:', extractErr);
            extractedMarkdown = '[Document extraction failed. Proceeding without file content.]';
            extractedFilename = '';
          } finally {
            setIsExtracting(false);
            setAttachedFiles([]);
          }

          // Persist the extracted context for follow-up messages
          if (extractedMarkdown && extractedFilename) {
            setActiveDocContext({ filename: extractedFilename, markdown: extractedMarkdown });
          }

          // Build combined message: document context + user intent
          if (extractedMarkdown) {
            message_to_send = `[Attached Document(s)]
${extractedMarkdown}

User message: ${display_text || 'Please process the attached document.'}`;
          }
        }

        if (!message_to_send.trim()) {
          return { content: [{ type: 'text', text: 'Please type a message.' }] };
        }

        // If no new file attached but a previous document context is active,
        // re-inject it so the AI reliably has access to the data for actions like append_rows.
        if (attachedFiles.length === 0 && activeDocContext && message_to_send === display_text) {
          message_to_send = `[Attached Document: ${activeDocContext.filename} — re-injected for context]
${activeDocContext.markdown}

User message: ${display_text}`;
        }

        // ── Main AI chat call ────────────────────────────────────────
        const context = getSheetContext();

        const response = await api.post(
          '/api/ai/chat',
          {
            session_id: sessionIdRef.current,
            sheet_id: sheetId,
            message: message_to_send,
            context,
          },
          { signal: abortSignal }
        );

        const { session_id, explanation, actions, version_id } = response.data;

        // Persist session_id to localStorage so it survives page refresh.
        // Only write when we get a new/different session_id from the server.
        if (session_id && session_id !== sessionIdRef.current) {
          sessionIdRef.current = session_id;
          localStorage.setItem(`chat_session_${sheetId}`, session_id);
        } else {
          sessionIdRef.current = session_id;
        }

        // Store version_id indexed by this run's turn number.
        // setTurnVersions is React state, so UserMessage N will re-render
        // automatically when turnVersions[N] becomes available.
        if (version_id) {
          const turn = runTurnRef.current;
          setTurnVersions(prev => ({ ...prev, [turn]: version_id }));
        }
        runTurnRef.current++;

        if (actions && actions.length > 0) {
          onActionsReceived(actions);
        }

        let responseText = explanation || 'Done.';
        if (actions && actions.length > 0) {
          const chips = actions.map((a: ActionItem) => `✓ ${a.name}`).join(' · ');
          responseText += `\n\n${chips}`;
        }

        return { content: [{ type: 'text', text: responseText }] };
      } catch (err: any) {
        setIsExtracting(false);
        const errorText =
          err.response?.data?.detail || err.message || 'Failed to get AI response';
        return {
          content: [{ type: 'text', text: `Sorry, something went wrong: ${errorText}` }],
        };
      }
    },
  };

  const runtime = useLocalRuntime(adapter);

  // ── Undo handler ────────────────────────────────────────────────────
  const handleUndo = useCallback(async (versionId: string) => {
    try {
      await api.post(`/api/sheets/${sheetId}/restore`, { version_id: versionId });
      // Tell the parent (SheetPage) to reload the sheet from DB
      onSheetRestore?.();
    } catch (err: any) {
      console.error('[ChatPanel] Undo failed:', err);
      alert('Undo failed: ' + (err.response?.data?.detail || err.message));
    }
  }, [sheetId, onSheetRestore]);

  const undoContextValue: UndoContextValue = {
    claimTurn: () => {
      const n = userTurnRef.current;
      userTurnRef.current++;
      return n;
    },
    turnVersions,
    onUndo: handleUndo,
  };

  // ── Render ────────────────────────────────────────────────────────────

  return (
    <div style={styles.panel}>
      {/* ── Header ─────────────────────────────────────────────── */}
      <div style={styles.header}>
        <span style={styles.title}>AI Assistant</span>
        <div style={styles.headerActions}>
          <button
            style={styles.headerBtn}
            onClick={() => setShowHistory((v) => !v)}
            title={showHistory ? 'Back to chat' : 'Chat history'}
            type="button"
          >
            {showHistory ? '←' : '🕐'}
          </button>
          <button
            style={{ ...styles.headerBtn, ...styles.headerBtnNew }}
            onClick={clearSession}
            title="New chat"
            type="button"
          >
            + New
          </button>
        </div>
      </div>

      {/* ── History Sidebar — CONDITIONALLY rendered, replaces thread visually ─── */}
      {showHistory && (
        <ChatHistorySidebar
          sheetId={sheetId}
          activeSessionId={sessionIdRef.current}
          onBack={() => setShowHistory(false)}
          onSelectSession={switchSession}
          onNewChat={clearSession}
        />
      )}

      {/* ── Thread — ALWAYS in DOM so UserMessage claimTurn() counters never
           reset on sidebar open/close. Hidden via display:none when sidebar shown.
           Counter desync root cause: if we unmount here, every UserMessage
           re-mounts and calls claimTurn() again, inflating userTurnRef while
           runTurnRef stays put. display:none prevents any unmount. ────────── */}
      <AssistantRuntimeProvider runtime={runtime}>
      <UndoContext.Provider value={undoContextValue}>
      <div style={{ ...styles.threadWrapper, display: showHistory ? 'none' : 'flex' }}>
          <ThreadPrimitive.Root style={styles.threadRoot}>
            <ThreadPrimitive.Viewport style={styles.viewport}>
              {/* ── Static history from DB ─────────────────────────────── */}
              {historyLoading && (
                <div style={styles.historyLoading}>
                  <span>Loading history…</span>
                </div>
              )}
              {historyMessages.length > 0 && (
                <>
                  {hasEarlier && (
                    <button style={styles.loadEarlierBtn} onClick={loadEarlier} type="button">
                      ↑ Load earlier messages
                    </button>
                  )}
                  {historyMessages.map((msg) => (
                    <HistoryMessageRow key={msg.id} message={msg} />
                  ))}
                  <div style={styles.historyDivider}>
                    <div style={styles.historyDividerLine} />
                    <span style={styles.historyDividerText}>New messages</span>
                    <div style={styles.historyDividerLine} />
                  </div>
                </>
              )}
              {/* ── Live thread (useLocalRuntime) ──────────────────────── */}
              <ThreadPrimitive.Messages
                components={{
                  UserMessage: UserMessage,
                  AssistantMessage: AssistantMessage,
                }}
              />

              {/* Extraction loading indicator — shown inside the chat stream */}
              {isExtracting && (
                <div style={styles.extractingBanner}>
                  <span style={styles.extractingDot}>●</span>
                  <span style={styles.extractingText}>
                    Extracting document... this may take 15–30 seconds
                  </span>
                </div>
              )}
            </ThreadPrimitive.Viewport>

            <div style={styles.composerWrapper} onPaste={handlePaste}>
              {/* Active document context badge */}
              {activeDocContext && attachedFiles.length === 0 && (
                <div style={styles.contextBadge}>
                  <span style={styles.contextIcon}>📄</span>
                  <span style={styles.contextText} title={activeDocContext.filename}>
                    Context: {activeDocContext.filename.length > 22
                      ? activeDocContext.filename.slice(0, 20) + '…'
                      : activeDocContext.filename}
                  </span>
                  <button
                    style={styles.contextDismiss}
                    onClick={() => setActiveDocContext(null)}
                    title="Clear document context"
                    type="button"
                  >
                    ×
                  </button>
                </div>
              )}
              {/* Attached file pills */}
              {attachedFiles.length > 0 && (
                <div style={styles.pillsRow}>
                  {attachedFiles.map((file, idx) => (
                    <div key={idx} style={styles.pill}>
                      <span style={styles.pillIcon}>📄</span>
                      <span style={styles.pillName} title={file.name}>
                        {file.name.length > 18 ? file.name.slice(0, 15) + '…' : file.name}
                      </span>
                      <button
                        style={styles.pillRemove}
                        onClick={() => removeFile(idx)}
                        title="Remove file"
                      >
                        ×
                      </button>
                    </div>
                  ))}
                </div>
              )}

              <ComposerPrimitive.Root style={styles.composer}>
                {/* Hidden file input */}
                <input
                  ref={fileInputRef}
                  type="file"
                  accept={ACCEPTED_TYPES}
                  multiple
                  style={{ display: 'none' }}
                  onChange={handleFileSelect}
                />

                {/* Paperclip button */}
                <button
                  style={styles.attachButton}
                  onClick={() => fileInputRef.current?.click()}
                  title={`Attach files (PDF, PNG, JPG) — max ${MAX_FILES}`}
                  type="button"
                >
                  <PaperclipIcon />
                </button>

                <ComposerPrimitive.Input
                  placeholder="Ask AI or attach a document..."
                  style={styles.input}
                />
                <ComposerPrimitive.Send style={styles.sendButton}>
                  <SendIcon />
                </ComposerPrimitive.Send>
              </ComposerPrimitive.Root>
            </div>
          </ThreadPrimitive.Root>
        </div>
        </UndoContext.Provider>
      </AssistantRuntimeProvider>
    </div>
  );
};


// ── Message Components ────────────────────────────────────────────────────

// UserMessage — shows the undo arrow (Antigravity style) when the AI response
// to this message had sheet-modifying actions. The version_id is claimed
// from the UndoContext on mount, after the AI has already responded.
const UserMessage = () => {
  const undoCtx = useContext(UndoContext);
  // Stable turn index — claimed once on mount, before adapter.run() is called.
  // adapter.run() uses the same index (runTurnRef) so they always match.
  const [myTurn] = useState(() => undoCtx?.claimTurn() ?? -1);
  const [undoing, setUndoing] = useState(false);

  // Read from turnVersions React STATE — triggers re-render when version arrives.
  // myTurn = N → version stored by adapter.run() for turn N → shows undo button.
  const versionId = myTurn >= 0 ? (undoCtx?.turnVersions[myTurn] ?? null) : null;

  const handleUndo = async () => {
    if (!versionId || !undoCtx) return;
    setUndoing(true);
    await undoCtx.onUndo(versionId);
    setUndoing(false);
  };

  return (
    <div style={styles.userMsgRow}>
      <div style={styles.userBubble}>
        <MessagePrimitive.Content
          components={{
            Text: ({ text }) => <span style={styles.userText}>{text}</span>,
          }}
        />
      </div>
      {/* Antigravity-style undo arrow — appears when this message's AI response
          had sheet-modifying actions. Clicking restores the pre-action state. */}
      {versionId && (
        <button
          style={{
            ...styles.undoButton,
            opacity: undoing ? 0.4 : 0.55,
            cursor: undoing ? 'not-allowed' : 'pointer',
          }}
          onClick={handleUndo}
          disabled={undoing}
          title="Undo changes up to this point"
          type="button"
        >
          {undoing ? '⏳' : '↩'}
        </button>
      )}
    </div>
  );
};


const AssistantMessage = () => (
  <div style={styles.assistantMsgRow}>
    <span style={styles.assistantLabel}>SheetAI</span>
    <div style={styles.assistantBubble}>
      <MessagePrimitive.Content
        components={{
          Text: ({ text }) => <span style={styles.assistantText}>{text}</span>,
        }}
      />
    </div>
  </div>
);
// History message row -- renders past messages from DB above the live thread
const getDisplayText = (content: string): string => {
  const marker = 'User message:';
  const idx = content.indexOf(marker);
  if (idx !== -1) return content.slice(idx + marker.length).trim();
  return content;
};

const HistoryMessageRow = ({ message }: { message: { id: string; role: string; content: string; actions_json: any[] } }) => {
  const isUser = message.role === 'user';
  return (
    <div style={isUser ? styles.userMsgRow : styles.assistantMsgRow}>
      {!isUser && <span style={{ ...styles.assistantLabel, opacity: 0.6 }}>SheetAI</span>}
      <div style={{ ...(isUser ? styles.userBubble : styles.assistantBubble), opacity: 0.72 }}>
        <span style={isUser ? styles.userText : styles.assistantText}>
          {isUser ? getDisplayText(message.content) : message.content}
        </span>
      </div>
    </div>
  );
};

// ── Icons ─────────────────────────────────────────────────────────────────

const SendIcon = () => (
  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <line x1="22" y1="2" x2="11" y2="13" />
    <polygon points="22 2 15 22 11 13 2 9 22 2" />
  </svg>
);

const PaperclipIcon = () => (
  <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <path d="M21.44 11.05l-9.19 9.19a6 6 0 0 1-8.49-8.49l9.19-9.19a4 4 0 0 1 5.66 5.66l-9.2 9.19a2 2 0 0 1-2.83-2.83l8.49-8.48" />
  </svg>
);

// ── Styles ────────────────────────────────────────────────────────────────

const styles: Record<string, React.CSSProperties> = {
  panel: {
    width: 272,
    minWidth: 272,
    height: '100%',
    display: 'flex',
    flexDirection: 'column',
    borderLeft: '1px solid #EEEBE4',
    background: '#FFFFFF',
  },
  header: {
    height: 48,
    display: 'flex',
    alignItems: 'center',
    padding: '0 10px 0 16px',
    borderBottom: '1px solid #EEEBE4',
    flexShrink: 0,
    gap: 6,
  },
  title: {
    flex: 1,
    fontFamily: "'DM Sans', sans-serif",
    fontSize: 13,
    fontWeight: 500,
    color: '#1C1C1A',
  },
  headerActions: {
    display: 'flex',
    alignItems: 'center',
    gap: 4,
  },
  headerBtn: {
    background: 'transparent',
    border: 'none',
    cursor: 'pointer',
    fontSize: 14,
    color: '#888',
    padding: '4px 6px',
    borderRadius: 6,
    lineHeight: 1,
    transition: 'background 0.12s',
  },
  headerBtnNew: {
    background: '#1C1C1A',
    color: '#FFFFFF',
    fontFamily: "'DM Sans', sans-serif",
    fontSize: 11,
    padding: '4px 10px',
    borderRadius: 6,
  },
  threadWrapper: {
    flex: 1,
    display: 'flex',
    flexDirection: 'column',
    overflow: 'hidden',
  },
  threadRoot: {
    flex: 1,
    display: 'flex',
    flexDirection: 'column',
    overflow: 'hidden',
  },
  viewport: {
    flex: 1,
    overflowY: 'auto',
    padding: '12px 12px 8px',
    display: 'flex',
    flexDirection: 'column',
    gap: 12,
  },
  composerWrapper: {
    borderTop: '1px solid #EEEBE4',
    padding: 8,
    flexShrink: 0,
  },
  pillsRow: {
    display: 'flex',
    flexWrap: 'wrap',
    gap: 4,
    marginBottom: 6,
  },
  // Active document context badge (persistent across follow-up messages)
  contextBadge: {
    display: 'flex',
    alignItems: 'center',
    gap: 4,
    background: '#EEF4FF',
    border: '1px solid #C7D9FF',
    borderRadius: 6,
    padding: '3px 7px 3px 6px',
    marginBottom: 6,
  },
  contextIcon: {
    fontSize: 10,
    flexShrink: 0,
  },
  contextText: {
    fontFamily: "'DM Sans', sans-serif",
    fontSize: 10,
    color: '#3B63CC',
    overflow: 'hidden',
    textOverflow: 'ellipsis',
    whiteSpace: 'nowrap' as const,
    flex: 1,
  },
  contextDismiss: {
    background: 'none',
    border: 'none',
    cursor: 'pointer',
    color: '#3B63CC',
    fontSize: 13,
    lineHeight: 1,
    padding: '0 0 0 2px',
    flexShrink: 0,
    opacity: 0.7,
  },
  pill: {
    display: 'flex',
    alignItems: 'center',
    gap: 4,
    background: '#F0EDE6',
    border: '1px solid #E0DDD6',
    borderRadius: 6,
    padding: '2px 6px 2px 5px',
    maxWidth: 160,
  },
  pillIcon: {
    fontSize: 10,
    flexShrink: 0,
  },
  pillName: {
    fontFamily: "'DM Sans', sans-serif",
    fontSize: 10,
    color: '#1C1C1A',
    overflow: 'hidden',
    textOverflow: 'ellipsis',
    whiteSpace: 'nowrap',
  },
  pillRemove: {
    background: 'none',
    border: 'none',
    cursor: 'pointer',
    color: '#888',
    fontSize: 13,
    lineHeight: 1,
    padding: '0 0 0 2px',
    flexShrink: 0,
  },
  composer: {
    display: 'flex',
    alignItems: 'center',
    gap: 6,
    background: '#FAFAF7',
    borderRadius: 8,
    padding: '4px 4px 4px 6px',
    border: '1px solid #EEEBE4',
  },
  attachButton: {
    width: 24,
    height: 24,
    borderRadius: 5,
    background: 'transparent',
    color: '#888',
    border: 'none',
    cursor: 'pointer',
    display: 'flex',
    alignItems: 'center',
    justifyContent: 'center',
    flexShrink: 0,
    padding: 0,
    transition: 'color 0.15s',
  },
  input: {
    flex: 1,
    border: 'none',
    outline: 'none',
    background: 'transparent',
    fontFamily: "'DM Sans', sans-serif",
    fontSize: 12,
    color: '#1C1C1A',
    lineHeight: '20px',
    resize: 'none' as const,
  },
  sendButton: {
    width: 25,
    height: 25,
    borderRadius: 6,
    background: '#1C1C1A',
    color: '#FFFFFF',
    border: 'none',
    cursor: 'pointer',
    display: 'flex',
    alignItems: 'center',
    justifyContent: 'center',
    flexShrink: 0,
  },
  extractingBanner: {
    display: 'flex',
    alignItems: 'center',
    gap: 6,
    padding: '6px 10px',
    background: '#F5F3EE',
    borderRadius: 8,
    margin: '0 0 4px',
  },
  extractingDot: {
    fontSize: 8,
    color: '#888',
    animation: 'pulse 1.5s infinite',
  },
  extractingText: {
    fontFamily: "'DM Sans', sans-serif",
    fontSize: 11,
    color: '#666',
    fontStyle: 'italic',
  },
  // User message
  userMsgRow: {
    display: 'flex',
    justifyContent: 'flex-end',
  },
  userBubble: {
    background: '#EDEAE2',
    borderRadius: '8px 8px 2px 8px',
    padding: '6px 10px',
    maxWidth: '90%',
  },
  userText: {
    fontFamily: "'DM Sans', sans-serif",
    fontSize: 12,
    color: '#1C1C1A',
    lineHeight: '18px',
  },
  // Assistant message
  assistantMsgRow: {
    display: 'flex',
    flexDirection: 'column',
    gap: 2,
    maxWidth: '96%',
  },
  assistantLabel: {
    fontFamily: "'DM Sans', sans-serif",
    fontSize: 10,
    fontWeight: 500,
    color: '#AAAAAA',
  },
  assistantBubble: {
    padding: '2px 0',
  },
  assistantText: {
    fontFamily: "'DM Sans', sans-serif",
    fontSize: 12,
    color: '#1C1C1A',
    lineHeight: '18px',
  },
  undoButton: {
    alignSelf: 'center',
    marginLeft: 4,
    padding: '3px 5px',
    background: 'transparent',
    border: 'none',
    borderRadius: 4,
    fontSize: 13,
    color: '#BBBBBB',
    cursor: 'pointer',
    transition: 'color 0.15s, opacity 0.15s',
    lineHeight: 1,
    flexShrink: 0,
  },

  historyLoading: {
    textAlign: 'center' as const,
    padding: '8px',
    fontFamily: "'DM Sans', sans-serif",
    fontSize: 11,
    color: '#AAAAAA',
  },
  loadEarlierBtn: {
    display: 'block',
    width: '100%',
    padding: '5px 0',
    background: 'transparent',
    border: 'none',
    fontFamily: "'DM Sans', sans-serif",
    fontSize: 11,
    color: '#AAAAAA',
    cursor: 'pointer',
    textAlign: 'center' as const,
    marginBottom: 4,
  },
  historyDivider: {
    display: 'flex',
    alignItems: 'center',
    gap: 8,
    margin: '8px 0',
  },
  historyDividerLine: {
    flex: 1,
    height: 1,
    background: '#EEEBE4',
  },
  historyDividerText: {
    fontFamily: "'DM Sans', sans-serif",
    fontSize: 10,
    color: '#CCCCCC',
    whiteSpace: 'nowrap' as const,
  },};
