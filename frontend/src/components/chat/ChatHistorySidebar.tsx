/**
 * ChatHistorySidebar.tsx
 * Slides in to replace the chat thread when the user clicks the History (🕐) button.
 * Shows all past sessions for the current sheet, grouped by date.
 * Allows switching sessions, deleting sessions, and starting a new chat.
 */
import { useEffect, useState, useCallback } from 'react';
import api from '../../services/api';

export interface SessionSummary {
  id: string;
  title: string;
  sheet_id: string | null;
  created_at: string;
  message_count: number;
}

interface ChatHistorySidebarProps {
  sheetId: string;
  activeSessionId: string | null;
  onBack: () => void;                          // close sidebar, return to chat
  onSelectSession: (session: SessionSummary) => void;
  onNewChat: () => void;
}

// ── Date grouping helper ─────────────────────────────────────────────────────

const getDateGroup = (isoDate: string): string => {
  const d = new Date(isoDate);
  const now = new Date();
  const diffMs = now.getTime() - d.getTime();
  const diffDays = Math.floor(diffMs / 86_400_000);

  if (diffDays === 0) return 'Today';
  if (diffDays === 1) return 'Yesterday';
  if (diffDays < 7)  return 'This week';
  if (diffDays < 30) return 'This month';
  return 'Older';
};

const GROUP_ORDER = ['Today', 'Yesterday', 'This week', 'This month', 'Older'];

const formatTime = (isoDate: string): string => {
  const d = new Date(isoDate);
  const now = new Date();
  const diffDays = Math.floor((now.getTime() - d.getTime()) / 86_400_000);
  if (diffDays === 0) return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  if (diffDays < 7)  return d.toLocaleDateString([], { weekday: 'short' });
  return d.toLocaleDateString([], { month: 'short', day: 'numeric' });
};

// ── Component ────────────────────────────────────────────────────────────────

export const ChatHistorySidebar = ({
  sheetId,
  activeSessionId,
  onBack,
  onSelectSession,
  onNewChat,
}: ChatHistorySidebarProps) => {
  const [sessions, setSessions] = useState<SessionSummary[]>([]);
  const [loading, setLoading] = useState(true);
  const [deletingId, setDeletingId] = useState<string | null>(null);

  // Fetch all sessions for this sheet on mount
  useEffect(() => {
    setLoading(true);
    api
      .get('/api/chat/sessions', { params: { sheet_id: sheetId } })
      .then((res) => setSessions(res.data || []))
      .catch((err) => console.error('[History] Failed to load sessions:', err))
      .finally(() => setLoading(false));
  }, [sheetId]);

  const handleDelete = useCallback(
    async (e: React.MouseEvent, sessionId: string) => {
      e.stopPropagation(); // don't fire onSelectSession
      if (!window.confirm('Delete this conversation? This cannot be undone.')) return;
      setDeletingId(sessionId);
      try {
        await api.delete(`/api/chat/sessions/${sessionId}`);
        setSessions((prev) => prev.filter((s) => s.id !== sessionId));
        // If we deleted the active session, go back to chat and start fresh
        if (sessionId === activeSessionId) onNewChat();
      } catch (err) {
        console.error('[History] Delete failed:', err);
      } finally {
        setDeletingId(null);
      }
    },
    [activeSessionId, onNewChat]
  );

  // Group sessions by date
  const groups: Record<string, SessionSummary[]> = {};
  for (const s of sessions) {
    const g = getDateGroup(s.created_at);
    if (!groups[g]) groups[g] = [];
    groups[g].push(s);
  }

  return (
    <div style={S.sidebar}>
      {/* Header */}
      <div style={S.header}>
        <button style={S.backBtn} onClick={onBack} title="Back to chat" type="button">
          ←
        </button>
        <span style={S.title}>Conversations</span>
        <button style={S.newBtn} onClick={onNewChat} title="New chat" type="button">
          + New
        </button>
      </div>

      {/* Session list */}
      <div style={S.list}>
        {loading && (
          <div style={S.empty}>Loading conversations…</div>
        )}

        {!loading && sessions.length === 0 && (
          <div style={S.empty}>No conversations yet for this sheet.</div>
        )}

        {!loading &&
          GROUP_ORDER.filter((g) => groups[g]?.length).map((group) => (
            <div key={group}>
              <div style={S.groupLabel}>{group}</div>
              {groups[group].map((session) => {
                const isActive = session.id === activeSessionId;
                const isDeleting = session.id === deletingId;
                return (
                  <div
                    key={session.id}
                    style={{
                      ...S.sessionCard,
                      ...(isActive ? S.sessionCardActive : {}),
                      opacity: isDeleting ? 0.4 : 1,
                    }}
                    onClick={() => onSelectSession(session)}
                  >
                    <div style={S.sessionIcon}>🗒</div>
                    <div style={S.sessionBody}>
                      <div style={S.sessionTitle} title={session.title}>
                        {session.title || 'New conversation'}
                      </div>
                      <div style={S.sessionMeta}>
                        {session.message_count} msg{session.message_count !== 1 ? 's' : ''} · {formatTime(session.created_at)}
                      </div>
                    </div>
                    <button
                      style={S.deleteBtn}
                      onClick={(e) => handleDelete(e, session.id)}
                      title="Delete conversation"
                      type="button"
                      disabled={isDeleting}
                    >
                      ×
                    </button>
                  </div>
                );
              })}
            </div>
          ))}
      </div>
    </div>
  );
};

// ── Styles ───────────────────────────────────────────────────────────────────

const S: Record<string, React.CSSProperties> = {
  sidebar: {
    display: 'flex',
    flexDirection: 'column',
    height: '100%',
    background: '#FFFFFF',
  },
  header: {
    height: 48,
    display: 'flex',
    alignItems: 'center',
    padding: '0 10px',
    borderBottom: '1px solid #EEEBE4',
    gap: 6,
    flexShrink: 0,
  },
  backBtn: {
    background: 'transparent',
    border: 'none',
    cursor: 'pointer',
    fontSize: 16,
    color: '#666',
    padding: '2px 6px',
    borderRadius: 4,
    lineHeight: 1,
  },
  title: {
    flex: 1,
    fontFamily: "'DM Sans', sans-serif",
    fontSize: 13,
    fontWeight: 500,
    color: '#1C1C1A',
  },
  newBtn: {
    background: '#1C1C1A',
    border: 'none',
    color: '#FFFFFF',
    borderRadius: 6,
    padding: '4px 10px',
    fontFamily: "'DM Sans', sans-serif",
    fontSize: 11,
    cursor: 'pointer',
    whiteSpace: 'nowrap',
  },
  list: {
    flex: 1,
    overflowY: 'auto',
    padding: '8px 8px 16px',
  },
  empty: {
    textAlign: 'center',
    padding: '24px 16px',
    fontFamily: "'DM Sans', sans-serif",
    fontSize: 12,
    color: '#AAAAAA',
  },
  groupLabel: {
    fontFamily: "'DM Sans', sans-serif",
    fontSize: 10,
    fontWeight: 600,
    color: '#BBBBBB',
    textTransform: 'uppercase',
    letterSpacing: '0.05em',
    padding: '10px 4px 4px',
  },
  sessionCard: {
    display: 'flex',
    alignItems: 'center',
    gap: 8,
    padding: '8px 6px',
    borderRadius: 8,
    cursor: 'pointer',
    transition: 'background 0.12s',
    marginBottom: 2,
  },
  sessionCardActive: {
    background: '#F5F3EE',
  },
  sessionIcon: {
    fontSize: 14,
    flexShrink: 0,
    lineHeight: 1,
    paddingTop: 1,
  },
  sessionBody: {
    flex: 1,
    minWidth: 0,
  },
  sessionTitle: {
    fontFamily: "'DM Sans', sans-serif",
    fontSize: 12,
    fontWeight: 500,
    color: '#1C1C1A',
    whiteSpace: 'nowrap',
    overflow: 'hidden',
    textOverflow: 'ellipsis',
  },
  sessionMeta: {
    fontFamily: "'DM Sans', sans-serif",
    fontSize: 10,
    color: '#AAAAAA',
    marginTop: 1,
  },
  deleteBtn: {
    background: 'transparent',
    border: 'none',
    cursor: 'pointer',
    fontSize: 16,
    color: '#CCCCCC',
    padding: '0 2px',
    lineHeight: 1,
    flexShrink: 0,
    transition: 'color 0.1s',
  },
};
