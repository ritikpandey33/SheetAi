import { useEffect, useState } from 'react';
import { AlertCircle, AlertTriangle, ChevronDown, ChevronRight, Info } from 'lucide-react';
import api from '../../services/api';

export interface Finding {
  kind: string;
  severity: 'error' | 'warning' | 'info';
  title: string;
  count: number;
  column: string | null;
  detail: string;
  examples: string[];
  /** The sentence handed to the agent when Fix is clicked. Null means we can
   *  detect this but cannot safely repair it. */
  fix_goal: string | null;
}

interface Report {
  total_rows: number;
  total_columns: number;
  findings: Finding[];
  counts: { error: number; warning: number; info: number };
}

const LOOK = {
  error: { icon: AlertCircle, cls: 'text-red-600', chip: 'bg-red-50 text-red-700 border-red-200' },
  warning: { icon: AlertTriangle, cls: 'text-amber-600', chip: 'bg-amber-50 text-amber-700 border-amber-200' },
  info: { icon: Info, cls: 'text-text-muted', chip: 'bg-hover text-text-secondary border-border' },
} as const;

interface Props {
  sheetId: string;
  /** Hand a finding's goal to the chat panel. */
  onFix: (goal: string) => void;
  /** Bumped by the page whenever data changes, so the report re-runs. */
  refreshKey?: number;
}

/**
 * What is wrong with this sheet, shown before the user has to ask.
 *
 * The product sells labour, but a blank chat box asks the user to already know
 * what labour they need — on a file too large to eyeball. This inverts that:
 * the sheet says what is wrong with it, with exact counts, and each finding is
 * one click from being fixed.
 *
 * Every number here is computed deterministically server-side, never by a
 * model, so it is safe to show as fact.
 */
export const ScanPanel = ({ sheetId, onFix, refreshKey = 0 }: Props) => {
  const [report, setReport] = useState<Report | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [open, setOpen] = useState(true);
  const [expanded, setExpanded] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    api
      .get(`/api/sheets/${sheetId}/scan`)
      .then((r) => !cancelled && setReport(r.data))
      .catch((e) => !cancelled && setError(e?.response?.data?.detail || 'Could not scan this sheet'))
      .finally(() => !cancelled && setLoading(false));
    return () => {
      cancelled = true;
    };
  }, [sheetId, refreshKey]);

  if (loading) {
    return (
      <div className="flex items-center gap-2 px-4 py-2 border-b border-border bg-[#FAFAF8] text-[12px] text-text-muted shrink-0">
        <span className="w-3 h-3 rounded-full border-2 border-text-muted border-t-transparent animate-spin" />
        Checking this sheet…
      </div>
    );
  }

  if (error) return null;          // a failed scan must never block the grid
  if (!report) return null;

  const { findings, counts } = report;

  // A clean sheet is worth saying out loud — it is the reassurance that makes
  // the report trustworthy the next time it does find something.
  if (findings.length === 0) {
    return (
      <div className="flex items-center gap-2 px-4 py-1.5 border-b border-border bg-[#F3F9F4] text-[12px] text-green-800 shrink-0">
        ✓ No problems found in {report.total_rows.toLocaleString()} rows.
      </div>
    );
  }

  return (
    <div className="border-b border-border bg-[#FAFAF8] shrink-0">
      <button
        onClick={() => setOpen((v) => !v)}
        className="flex items-center gap-2 w-full px-4 py-1.5 hover:bg-hover transition-colors"
      >
        {open ? <ChevronDown size={13} className="text-text-muted" /> : <ChevronRight size={13} className="text-text-muted" />}
        <span className="text-[12px] font-medium text-text-primary">
          {findings.length} thing{findings.length === 1 ? '' : 's'} to look at
        </span>
        {counts.error > 0 && (
          <span className={`text-[10px] border rounded-full px-1.5 py-0.5 ${LOOK.error.chip}`}>
            {counts.error} will break something
          </span>
        )}
        {counts.warning > 0 && (
          <span className={`text-[10px] border rounded-full px-1.5 py-0.5 ${LOOK.warning.chip}`}>
            {counts.warning} to check
          </span>
        )}
        <span className="flex-1" />
        <span className="text-[11px] text-text-muted">
          {report.total_rows.toLocaleString()} rows · {report.total_columns} columns
        </span>
      </button>

      {open && (
        <div className="max-h-[240px] overflow-y-auto px-3 pb-2 flex flex-col gap-1">
          {findings.map((f, i) => {
            const look = LOOK[f.severity] ?? LOOK.info;
            const Icon = look.icon;
            const key = `${f.kind}-${f.column ?? ''}-${i}`;
            const isOpen = expanded === key;
            return (
              <div key={key} className="bg-white border border-border rounded-md">
                <div className="flex items-start gap-2 px-2.5 py-1.5">
                  <Icon size={13} className={`${look.cls} mt-0.5 shrink-0`} />
                  <button
                    onClick={() => setExpanded(isOpen ? null : key)}
                    className="flex-1 text-left min-w-0"
                  >
                    <div className="text-[12px] text-text-primary">{f.title}</div>
                    {isOpen && (
                      <>
                        <div className="text-[11px] text-text-secondary mt-1 leading-relaxed">
                          {f.detail}
                        </div>
                        {f.examples.length > 0 && (
                          <div className="mt-1 flex flex-wrap gap-1">
                            {f.examples.map((e, j) => (
                              <code
                                key={j}
                                className="text-[10px] bg-hover text-text-secondary rounded px-1.5 py-0.5"
                              >
                                {e}
                              </code>
                            ))}
                          </div>
                        )}
                      </>
                    )}
                  </button>
                  {f.fix_goal ? (
                    <button
                      onClick={() => onFix(f.fix_goal!)}
                      className="text-[11px] font-medium text-accent-green border border-accent-green/40 rounded px-2 py-0.5 hover:bg-accent-green/5 shrink-0"
                    >
                      Fix
                    </button>
                  ) : (
                    // No button rather than a disabled one: some findings are
                    // genuinely unrepairable (Excel already destroyed the
                    // digits), and offering a fix would be a lie.
                    <span className="text-[10px] text-text-muted shrink-0 pt-0.5">
                      can't auto-fix
                    </span>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
};
