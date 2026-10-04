/**
 * ActivityPage — everything the workflows did, with exact numbers.
 *
 * Each line is read back from the run or the email it describes (see
 * backend `workflow_activity.py`), so it cannot disagree with the page it
 * links to. Filters narrow it; the CSV is the list as filtered.
 */
import { useEffect, useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  AlertTriangle,
  Check,
  Download,
  Inbox,
  Loader2,
  Mail,
  Plus,
  Undo2,
  User,
} from 'lucide-react';
import { listActivity, workflowError, type ActivityEvent } from '../services/workflows';

const select =
  'h-9 rounded-lg border border-border bg-white px-2.5 text-[13px] text-text-primary outline-none focus:border-brand';
const btnSmall =
  'h-8 px-3 rounded-md border border-border bg-white text-[12.5px] text-text-secondary hover:bg-hover whitespace-nowrap';

const KINDS: { value: string; label: string }[] = [
  { value: '', label: 'All events' },
  { value: 'received', label: 'Files read' },
  { value: 'added', label: 'Rows added' },
  { value: 'decision', label: 'Your decisions' },
  { value: 'undone', label: 'Undone' },
  { value: 'failed', label: "Couldn't read" },
  { value: 'email', label: 'Emails not used' },
];

const TONE: Record<string, string> = {
  green: 'bg-accent-green-light text-accent-green-text',
  amber: 'bg-accent-amber-bg text-accent-amber-text',
  red: 'bg-accent-red-bg text-accent-red-text',
  purple: 'bg-[#F1EBFF] text-[#6D3FD0]',
  grey: 'bg-hover text-text-secondary',
};

const ICON: Record<string, { icon: typeof Check; cls: string }> = {
  received: { icon: Inbox, cls: 'bg-brand-light text-brand' },
  added: { icon: Plus, cls: 'bg-accent-green-light text-accent-green-text' },
  decision: { icon: User, cls: 'bg-[#F1EBFF] text-[#6D3FD0]' },
  undone: { icon: Undo2, cls: 'bg-[#F1EBFF] text-[#6D3FD0]' },
  failed: { icon: AlertTriangle, cls: 'bg-accent-red-bg text-accent-red-text' },
  email: { icon: Mail, cls: 'bg-hover text-text-secondary' },
};

const asDate = (iso: string) => new Date(iso.endsWith('Z') ? iso : `${iso}Z`);

const dayLabel = (d: Date) => {
  const today = new Date();
  const yest = new Date();
  yest.setDate(today.getDate() - 1);
  const date = d.toLocaleDateString(undefined, { weekday: 'short', day: 'numeric', month: 'short' });
  if (d.toDateString() === today.toDateString()) return `TODAY · ${date.toUpperCase()}`;
  if (d.toDateString() === yest.toDateString()) return `YESTERDAY · ${date.toUpperCase()}`;
  return date.toUpperCase();
};

export const ActivityPage = () => {
  const navigate = useNavigate();
  const [events, setEvents] = useState<ActivityEvent[]>([]);
  const [workflows, setWorkflows] = useState<{ id: string; name: string }[]>([]);
  const [workflowId, setWorkflowId] = useState('');
  const [kind, setKind] = useState('');
  const [days, setDays] = useState(7);
  const [q, setQ] = useState('');
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    // Search waits for a pause in typing; the selects apply at once.
    const t = setTimeout(
      () =>
        listActivity({ workflow_id: workflowId || undefined, kind: kind || undefined, days, q: q || undefined })
          .then((r) => {
            if (cancelled) return;
            setEvents(r.events);
            setWorkflows(r.workflows);
            setError(null);
          })
          .catch((e) => !cancelled && setError(workflowError(e)))
          .finally(() => !cancelled && setLoading(false)),
      q ? 300 : 0
    );
    return () => {
      cancelled = true;
      clearTimeout(t);
    };
  }, [workflowId, kind, days, q]);

  const groups = useMemo(() => {
    const out: { label: string; items: ActivityEvent[] }[] = [];
    for (const e of events) {
      const label = dayLabel(asDate(e.at));
      const last = out[out.length - 1];
      if (last && last.label === label) last.items.push(e);
      else out.push({ label, items: [e] });
    }
    return out;
  }, [events]);

  const exportCsv = () => {
    const cell = (v: string) => `"${v.replace(/"/g, '""')}"`;
    const lines = [
      ['When', 'Workflow', 'Event', 'What happened', 'Status'].map(cell).join(','),
      ...events.map((e) =>
        [asDate(e.at).toLocaleString(), e.workflow_name ?? '', e.kind, e.text, e.chip ?? ''].map(cell).join(',')
      ),
    ];
    const url = URL.createObjectURL(new Blob([lines.join('\n')], { type: 'text/csv' }));
    const a = document.createElement('a');
    a.href = url;
    a.download = 'sheetai-activity.csv';
    a.click();
    URL.revokeObjectURL(url);
  };

  const open = (e: ActivityEvent) => {
    if (e.action === 'sheet' && e.sheet) navigate(`/projects/${e.sheet.project_id}/sheets/${e.sheet.sheet_id}`);
    else if (e.run_id) navigate(`/workflows/${e.workflow_id}/runs/${e.run_id}`);
    else if (e.workflow_id) navigate(`/workflows/${e.workflow_id}`);
  };
  const actionLabel = (e: ActivityEvent) =>
    e.action === 'review' ? 'Review' : e.action === 'sheet' && e.sheet ? 'Open sheet' : e.action === 'emails' ? 'Open workflow' : 'Open';

  return (
    <div className="flex-1 min-w-0 overflow-y-auto">
      <div className="px-9 py-7 max-w-[1680px]">
        <div className="text-[12.5px] text-text-muted mb-1">
          <button onClick={() => navigate('/workflows')} className="hover:text-text-primary">Workflows</button>
          <span className="mx-1.5">›</span>
          <span className="text-text-primary">Activity log</span>
        </div>
        <div className="flex items-end gap-4">
          <div className="flex-1">
            <h1 className="text-[26px] font-semibold text-text-primary leading-tight">Activity log</h1>
            <p className="text-[13.5px] text-text-secondary mt-1">
              Everything your workflows did — with exact numbers, reasons, and a way back.
            </p>
          </div>
          <button className={`${btnSmall} h-9`} onClick={exportCsv} disabled={!events.length}>
            <Download size={14} className="inline mr-1.5 -mt-0.5" />
            Export log (CSV)
          </button>
        </div>

        {/* Filters */}
        <div className="mt-5 bg-white border border-border rounded-xl px-3 py-2.5 flex flex-wrap items-center gap-2">
          <select className={select} value={workflowId} onChange={(e) => setWorkflowId(e.target.value)}>
            <option value="">All workflows</option>
            {workflows.map((w) => (
              <option key={w.id} value={w.id}>{w.name}</option>
            ))}
          </select>
          <select className={select} value={kind} onChange={(e) => setKind(e.target.value)}>
            {KINDS.map((k) => (
              <option key={k.value} value={k.value}>{k.label}</option>
            ))}
          </select>
          <select className={select} value={days} onChange={(e) => setDays(Number(e.target.value))}>
            <option value={1}>Last 24 hours</option>
            <option value={7}>Last 7 days</option>
            <option value={30}>Last 30 days</option>
            <option value={365}>Last 12 months</option>
          </select>
          <input
            value={q}
            onChange={(e) => setQ(e.target.value)}
            placeholder="Search a file name, sender, rule…"
            className={`${select} flex-1 min-w-[220px]`}
          />
          <span className="text-[12px] text-text-muted px-1">
            {loading ? <Loader2 size={14} className="animate-spin inline" /> : `${events.length} event${events.length === 1 ? '' : 's'}`}
          </span>
        </div>

        {error && (
          <div className="mt-4 text-[12.5px] text-accent-red-text bg-accent-red-bg rounded-lg px-3 py-2">{error}</div>
        )}

        {!loading && events.length === 0 && !error && (
          <div className="mt-4 bg-white border border-border rounded-xl px-6 py-10 text-center text-[13px] text-text-secondary">
            Nothing matches. Widen the time range or clear the filters.
          </div>
        )}

        {groups.map((g) => (
          <div key={g.label} className="mt-4 bg-white border border-border rounded-xl overflow-hidden">
            <div className="flex items-center px-5 py-2.5 bg-primary text-[11px] font-semibold tracking-wider text-text-muted">
              <span className="flex-1">{g.label}</span>
              <span className="font-normal tracking-normal">{g.items.length} event{g.items.length === 1 ? '' : 's'}</span>
            </div>
            {g.items.map((e, i) => {
              const ic = ICON[e.kind] ?? ICON.received;
              return (
                <div key={`${e.at}-${i}`} className="flex items-start gap-4 px-5 py-3.5 border-t border-border">
                  <span className="w-12 text-[12.5px] text-text-muted pt-1 shrink-0">
                    {asDate(e.at).toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit', hour12: false })}
                  </span>
                  <span className={`w-7 h-7 rounded-lg flex items-center justify-center shrink-0 ${ic.cls}`}>
                    <ic.icon size={14} />
                  </span>
                  <div className="flex-1 min-w-0">
                    <div className="text-[13px] text-text-primary leading-[20px]">{e.text}</div>
                    {e.workflow_name && (
                      <span className="inline-block mt-1.5 text-[11.5px] text-text-secondary border border-border rounded-md px-2 py-0.5">
                        {e.workflow_name}
                      </span>
                    )}
                  </div>
                  {e.chip && (
                    <span className={`text-[11.5px] font-medium rounded-full px-2.5 py-1 whitespace-nowrap ${TONE[e.tone] ?? TONE.grey}`}>
                      {e.chip}
                    </span>
                  )}
                  {(e.run_id || e.workflow_id) && (
                    <button className={btnSmall} onClick={() => open(e)}>
                      {actionLabel(e)}
                    </button>
                  )}
                </div>
              );
            })}
          </div>
        ))}
      </div>
    </div>
  );
};
