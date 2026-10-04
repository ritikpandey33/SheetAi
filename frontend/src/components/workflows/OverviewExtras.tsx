/**
 * The lower half of the Workflows overview: which rules are holding rows,
 * what became of each file this week, and the most recent files.
 *
 * Every number is measured by the server from real runs (`/workflows/summary`).
 * A section with nothing to show is left out rather than drawn empty.
 */
import { useNavigate } from 'react-router-dom';
import type { WorkflowsSummary } from '../../services/workflows';

const n = (v: number | undefined) => (v ?? 0).toLocaleString();

const OUTCOMES: { key: string; label: string; color: string }[] = [
  { key: 'added', label: 'All rows added', color: '#16A34A' },
  { key: 'held', label: 'Some rows held back', color: '#D97706' },
  { key: 'waiting', label: 'Waiting for you to add', color: '#2563EB' },
  { key: 'nothing', label: 'Nothing to add (duplicates or left out)', color: '#94A3B8' },
  { key: 'failed', label: "Couldn't be read", color: '#DC2626' },
];

const when = (iso: string | null) => {
  if (!iso) return '';
  const d = new Date(`${iso}Z`);
  const today = new Date();
  const day =
    d.toDateString() === today.toDateString()
      ? 'Today'
      : d.toLocaleDateString(undefined, { day: 'numeric', month: 'short' });
  return `${day} ${d.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' })}`;
};

export const OverviewExtras = ({ summary }: { summary: WorkflowsSummary }) => {
  const navigate = useNavigate();
  const byRule = summary.held_by_rule ?? [];
  const outcomes = summary.outcomes ?? {};
  const files = OUTCOMES.reduce((a, o) => a + (outcomes[o.key] ?? 0), 0);
  const recent = summary.recent_runs ?? [];
  const maxHeld = Math.max(1, ...byRule.map((r) => r.rows));
  const heldTotal = byRule.reduce((a, r) => a + r.rows, 0);

  // Donut: one arc per outcome, drawn as dashes on a circle.
  const R = 52;
  const C = 2 * Math.PI * R;
  let offset = 0;
  const arcs = OUTCOMES.filter((o) => outcomes[o.key]).map((o) => {
    const len = ((outcomes[o.key] ?? 0) / Math.max(files, 1)) * C;
    const arc = { ...o, len, offset };
    offset += len;
    return arc;
  });

  return (
    <>
      {(byRule.length > 0 || files > 0) && (
        <div className="mt-6 grid grid-cols-1 lg:grid-cols-2 gap-4">
          {byRule.length > 0 && (
            <div className="bg-white border border-border rounded-xl px-5 py-4">
              <div className="flex items-baseline gap-2">
                <span className="text-[14px] font-semibold text-text-primary">Rows held back, by rule</span>
                <span className="text-[12px] text-text-muted">
                  Last 7 days · {n(heldTotal)} {heldTotal === 1 ? 'row' : 'rows'}
                </span>
              </div>
              <div className="mt-4 flex flex-col gap-3">
                {byRule.map((r) => (
                  <div key={r.rule} className="flex items-center gap-3 text-[13px]">
                    <span className="flex-1 min-w-0 truncate text-text-primary">{r.rule}</span>
                    <span className="w-[120px] h-2.5 rounded-full bg-primary overflow-hidden">
                      <span
                        className="block h-full rounded-full bg-[#D97706]"
                        style={{ width: `${Math.max(8, (r.rows / maxHeld) * 100)}%` }}
                      />
                    </span>
                    <span className="w-8 text-right font-semibold text-text-primary">{n(r.rows)}</span>
                  </div>
                ))}
              </div>
            </div>
          )}

          {files > 0 && (
            <div className="bg-white border border-border rounded-xl px-5 py-4">
              <div className="flex items-baseline gap-2">
                <span className="text-[14px] font-semibold text-text-primary">What happened to each file</span>
                <span className="text-[12px] text-text-muted">Last 7 days · {n(files)} files</span>
              </div>
              <div className="mt-3 flex items-center gap-6">
                <svg width="132" height="132" viewBox="0 0 132 132" className="shrink-0">
                  <circle cx="66" cy="66" r={R} fill="none" stroke="#EEF1F6" strokeWidth="18" />
                  {arcs.map((a) => (
                    <circle
                      key={a.key}
                      cx="66"
                      cy="66"
                      r={R}
                      fill="none"
                      stroke={a.color}
                      strokeWidth="18"
                      strokeDasharray={`${a.len} ${C - a.len}`}
                      strokeDashoffset={-a.offset}
                      transform="rotate(-90 66 66)"
                    />
                  ))}
                  <text x="66" y="64" textAnchor="middle" className="fill-text-primary" fontSize="22" fontWeight="600">
                    {n(files)}
                  </text>
                  <text x="66" y="82" textAnchor="middle" fill="#64748B" fontSize="11">
                    files
                  </text>
                </svg>
                <div className="flex-1 flex flex-col gap-2 min-w-0">
                  {OUTCOMES.filter((o) => outcomes[o.key]).map((o) => (
                    <div key={o.key} className="flex items-center gap-2 text-[13px]">
                      <span className="w-2.5 h-2.5 rounded-sm shrink-0" style={{ background: o.color }} />
                      <span className="flex-1 min-w-0 truncate text-text-primary">{o.label}</span>
                      <span className="font-semibold text-text-primary">{n(outcomes[o.key])}</span>
                    </div>
                  ))}
                </div>
              </div>
            </div>
          )}
        </div>
      )}

      {recent.length > 0 && (
        <div className="mt-4 bg-white border border-border rounded-xl overflow-hidden">
          <div className="flex items-baseline gap-2 px-5 py-3.5">
            <span className="text-[14px] font-semibold text-text-primary">Recent files</span>
            <span className="text-[12px] text-text-muted flex-1">Exact counts from each one</span>
            <button
              onClick={() => navigate('/workflows/activity')}
              className="text-[12.5px] text-brand-text font-medium hover:underline"
            >
              Full activity log →
            </button>
          </div>
          <div className="overflow-x-auto">
            <table className="w-full text-[12.5px]">
              <thead>
                <tr className="bg-primary text-text-muted text-[11px] tracking-wider">
                  {['WHEN', 'WORKFLOW', 'WHAT ARRIVED', 'FOUND', 'ADDED', 'DUPLICATES', 'HELD'].map((h, i) => (
                    <th key={h} className={`font-semibold px-5 py-2 whitespace-nowrap ${i > 2 ? 'text-right' : 'text-left'}`}>
                      {h}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {recent.map((r) => (
                  <tr
                    key={r.id}
                    onClick={() => navigate(`/workflows/${r.workflow_id}/runs/${r.id}`)}
                    className="border-t border-border hover:bg-hover cursor-pointer"
                  >
                    <td className="px-5 py-2.5 whitespace-nowrap text-text-secondary">{when(r.created_at)}</td>
                    <td className="px-5 py-2.5 whitespace-nowrap text-brand-text font-medium">{r.workflow_name}</td>
                    <td className="px-5 py-2.5 text-text-primary">
                      {r.source_filename}
                      <span className="text-text-muted"> · {r.from_email ? 'email' : 'dropped in'}</span>
                    </td>
                    <td className="px-5 py-2.5 text-right">{n(r.rows_in)}</td>
                    <td className="px-5 py-2.5 text-right text-accent-green-text">{r.added ? n(r.added) : '–'}</td>
                    <td className="px-5 py-2.5 text-right">{r.duplicates ? n(r.duplicates) : '–'}</td>
                    <td className="px-5 py-2.5 text-right text-accent-amber-text">{r.held ? n(r.held) : '–'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </>
  );
};
