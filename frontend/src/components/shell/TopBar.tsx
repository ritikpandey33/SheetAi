/**
 * The app's top bar: brand, jump-to search, Sheets | Workflows, inbox status,
 * and the signed-in user.
 *
 * Search jumps to things that exist — projects, sheets and workflows — and
 * nothing else. It is a navigator, not a promise of full-text search.
 */
import { useEffect, useMemo, useRef, useState } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import {
  FileSpreadsheet,
  FolderClosed,
  LayoutGrid,
  LogOut,
  PanelLeftClose,
  PanelLeftOpen,
  Search,
  Workflow,
} from 'lucide-react';
import { useUserStore } from '../../stores/userStore';
import { useUiStore } from '../../stores/uiStore';
import { useProjectStore } from '../../stores/projectStore';
import { inboxStatus, listWorkflows, type Workflow as WorkflowT } from '../../services/workflows';

interface Hit {
  kind: 'project' | 'sheet' | 'workflow';
  label: string;
  detail: string;
  to: string;
}

const initials = (name: string) =>
  name
    .split(/[\s@._-]+/)
    .filter(Boolean)
    .slice(0, 2)
    .map((p) => p[0]?.toUpperCase())
    .join('') || 'U';

export const TopBar = () => {
  const { user, logout } = useUserStore();
  const navCollapsed = useUiStore((s) => s.navCollapsed);
  const navHidden = useUiStore((s) => s.navHidden);
  const toggleNavHidden = useUiStore((s) => s.toggleNavHidden);
  // With the nav hidden there is no column to line the brand up with.
  const brandWidth = navHidden ? 'w-auto px-4' : navCollapsed ? 'w-[64px] justify-center' : 'w-[264px] px-4';
  const projects = useProjectStore((s) => s.projects);
  const navigate = useNavigate();
  const location = useLocation();

  const [query, setQuery] = useState('');
  const [open, setOpen] = useState(false);
  const [workflows, setWorkflows] = useState<WorkflowT[]>([]);
  const [mailbox, setMailbox] = useState<string | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const boxRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    inboxStatus()
      .then((s) => setMailbox(s.configured ? s.mailbox : null))
      .catch(() => setMailbox(null));
  }, []);

  // Ctrl/Cmd+K focuses search from anywhere.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        inputRef.current?.focus();
        setOpen(true);
      }
      if (e.key === 'Escape') setOpen(false);
    };
    const onDown = (e: MouseEvent) => {
      if (!boxRef.current?.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener('keydown', onKey);
    document.addEventListener('mousedown', onDown);
    return () => {
      document.removeEventListener('keydown', onKey);
      document.removeEventListener('mousedown', onDown);
    };
  }, []);

  const loadWorkflows = () => {
    if (!workflows.length) listWorkflows().then(setWorkflows).catch(() => undefined);
  };

  const hits: Hit[] = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return [];
    const out: Hit[] = [];
    for (const p of projects) {
      if (p.name.toLowerCase().includes(q))
        out.push({ kind: 'project', label: p.name, detail: 'Project', to: `/projects/${p.id}` });
      for (const s of p.sheets || []) {
        if (s.name.toLowerCase().includes(q))
          out.push({
            kind: 'sheet',
            label: s.name,
            detail: p.name,
            to: `/projects/${p.id}/sheets/${s.id}`,
          });
      }
    }
    for (const w of workflows) {
      if (w.name.toLowerCase().includes(q))
        out.push({ kind: 'workflow', label: w.name, detail: 'Workflow', to: `/workflows/${w.id}` });
    }
    return out.slice(0, 8);
  }, [query, projects, workflows]);

  const go = (to: string) => {
    setOpen(false);
    setQuery('');
    navigate(to);
  };

  const onWorkflows = location.pathname.startsWith('/workflows');
  const displayName = user?.name || user?.email || '';

  return (
    <header className="h-14 shrink-0 bg-nav text-nav-text flex items-center gap-4 pr-4 border-b border-nav-line z-50">
      {/* Brand — exactly as wide as the sidebar below it, so the two read as one column */}
      <button
        onClick={() => navigate('/')}
        className={`flex items-center gap-2.5 h-full shrink-0 border-r border-nav-line ${brandWidth}`}
      >
        <span className="w-8 h-8 rounded-lg bg-brand flex items-center justify-center">
          <LayoutGrid size={16} className="text-white" />
        </span>
        <span className={`text-left leading-tight ${navCollapsed && !navHidden ? 'hidden' : ''}`}>
          <span className="block text-[14px] font-semibold text-white">SheetAI</span>
          <span className="block text-[11px] text-nav-muted truncate max-w-[150px]">
            {onWorkflows ? 'Workflows' : 'Projects'}
          </span>
        </span>
      </button>

      <button
        onClick={toggleNavHidden}
        className="p-2 -ml-2 rounded-md text-nav-muted hover:text-white hover:bg-nav-hover"
        title={navHidden ? 'Show the side menu' : 'Hide the side menu'}
        aria-pressed={!navHidden}
      >
        {navHidden ? <PanelLeftOpen size={17} /> : <PanelLeftClose size={17} />}
      </button>

      {/* Jump-to search */}
      <div ref={boxRef} className="relative flex-1 max-w-[520px]">
        <div className="flex items-center gap-2 h-9 rounded-lg bg-nav-raised border border-nav-line px-3 focus-within:border-brand">
          <Search size={15} className="text-nav-muted" />
          <input
            ref={inputRef}
            value={query}
            onChange={(e) => {
              setQuery(e.target.value);
              setOpen(true);
            }}
            onFocus={() => {
              setOpen(true);
              loadWorkflows();
            }}
            onKeyDown={(e) => e.key === 'Enter' && hits[0] && go(hits[0].to)}
            placeholder="Search projects, sheets, workflows…"
            className="flex-1 bg-transparent outline-none text-[13px] text-white placeholder:text-nav-muted"
          />
          <kbd className="text-[10px] text-nav-muted border border-nav-line rounded px-1.5 py-0.5">
            Ctrl K
          </kbd>
        </div>
        {open && query.trim() && (
          <div className="absolute left-0 right-0 top-11 bg-white text-text-primary rounded-lg shadow-xl border border-border py-1 max-h-80 overflow-y-auto">
            {hits.length === 0 ? (
              <div className="px-3 py-2 text-[12.5px] text-text-muted">Nothing matches "{query}".</div>
            ) : (
              hits.map((h) => (
                <button
                  key={h.to}
                  onClick={() => go(h.to)}
                  className="w-full flex items-center gap-2.5 px-3 py-2 text-left hover:bg-hover"
                >
                  {h.kind === 'project' ? (
                    <FolderClosed size={14} className="text-text-muted" />
                  ) : h.kind === 'sheet' ? (
                    <FileSpreadsheet size={14} className="text-accent-green" />
                  ) : (
                    <Workflow size={14} className="text-brand" />
                  )}
                  <span className="text-[13px] truncate flex-1">{h.label}</span>
                  <span className="text-[11px] text-text-muted truncate">{h.detail}</span>
                </button>
              ))
            )}
          </div>
        )}
      </div>

      {/* Sheets | Workflows */}
      <div className="flex items-center bg-nav-raised border border-nav-line rounded-lg p-0.5">
        {[
          { label: 'Sheets', to: '/', active: !onWorkflows },
          { label: 'Workflows', to: '/workflows', active: onWorkflows },
        ].map((t) => (
          <button
            key={t.label}
            onClick={() => navigate(t.to)}
            className={`px-3.5 h-8 rounded-md text-[12.5px] font-medium transition-colors ${
              t.active ? 'bg-nav-hover text-white' : 'text-nav-muted hover:text-white'
            }`}
          >
            {t.label}
          </button>
        ))}
      </div>

      <div className="flex-1" />

      {/* Inbox — only when one is actually being read */}
      {mailbox && (
        <div
          className="hidden lg:flex flex-col leading-tight bg-nav-raised border border-nav-line rounded-lg px-3 py-1"
          title="Workflows read attachments from listed senders in this inbox"
        >
          <span className="text-[10px] text-nav-muted">Inbox</span>
          <span className="flex items-center gap-1.5 text-[12px] text-white font-mono">
            {mailbox}
            <span className="w-1.5 h-1.5 rounded-full bg-accent-green" />
          </span>
        </div>
      )}

      {/* User */}
      {user && (
        <div className="flex items-center gap-2.5">
          <span className="w-8 h-8 rounded-full bg-brand text-white text-[12px] font-semibold flex items-center justify-center">
            {initials(displayName)}
          </span>
          <span className="hidden md:block text-[12.5px] text-white max-w-[160px] truncate">
            {displayName}
          </span>
          <button
            onClick={logout}
            className="p-1.5 rounded-md text-nav-muted hover:text-white hover:bg-nav-hover"
            title="Log out"
          >
            <LogOut size={15} />
          </button>
        </div>
      )}
    </header>
  );
};
