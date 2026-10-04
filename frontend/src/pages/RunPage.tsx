/**
 * RunPage — one file that came into a workflow, and what to do about it.
 *
 * The workflow home says "1 row held back". This page answers the questions
 * that sentence raises: which row, which value, which of your rules, and what
 * can I do about it. Every held row can be fixed in place (the fix is written
 * to the incoming file and checked again), added anyway, or left out. Nothing
 * reaches a sheet until Add is clicked — the same two-step shape as the rest
 * of the product. Layout follows the "batch" screen of the workflow mockups.
 */
import { useCallback, useEffect, useMemo, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import {
  AlertTriangle,
  Check,
  ChevronDown,
  ChevronRight,
  Download,
  FileSpreadsheet,
  FileText,
  Loader2,
  Mail,
  Undo2,
} from 'lucide-react';
import {
  actOnRows,
  downloadBatch,
  getRunDetail,
  landRun,
  undoRun,
  workflowError,
  type RowDecision,
  type RunDetail,
  type RunRow,
} from '../services/workflows';

const btn =
  'h-9 px-3.5 rounded-lg border border-border bg-white text-[13px] text-text-secondary hover:bg-hover disabled:opacity-40';
const btnPrimary =
  'h-9 px-4 rounded-lg bg-brand text-white text-[13px] font-medium hover:bg-brand-hover disabled:opacity-40';
const btnSmall =
  'h-7 px-2.5 rounded-md border border-border bg-white text-[12px] text-text-secondary hover:bg-hover disabled:opacity-40';

const n = (v: number | undefined) => (v ?? 0).toLocaleString();
const rowsN = (v: number | undefined) => `${n(v)} ${(v ?? 0) === 1 ? 'row' : 'rows'}`;
const when = (iso: string | null | undefined) => {
  if (!iso) return '';
  const d = new Date(iso.endsWith('Z') || iso.includes('+') ? iso : `${iso}Z`);
  return d.toLocaleString(undefined, { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
};

export const RunPage = () => {
  const { workflowId, runId } = useParams();
  const navigate = useNavigate();
  const [data, setData] = useState<RunDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    if (!runId) return;
    try {
      setData(await getRunDetail(runId));
      setError(null);
    } catch (e) {
      setError(workflowError(e));
    } finally {
      setLoading(false);
    }
  }, [runId]);

  useEffect(() => {
    setLoading(true);
    load();
  }, [load]);

  /** Run one action, then re-read the page: every count on it is measured. */
  const act = async (key: string, fn: () => Promise<unknown>) => {
    setBusy(key);
    setError(null);
    try {
      await fn();
      await load();
    } catch (e) {
      setError(workflowError(e));
    } finally {
      setBusy(null);
    }
  };

  const decide = (key: string, body: RowDecision) => act(key, () => actOnRows(runId!, body));

  if (loading) {
    return (
      <div className="flex-1 flex items-center justify-center text-text-muted text-[13px] gap-2">
        <Loader2 size={16} className="animate-spin" /> Checking this file…
      </div>
    );
  }
  if (!data) {
    return (
      <div className="flex-1 p-9 text-[13px] text-accent-red-text">{error || 'This run could not be loaded.'}</div>
    );
  }

  const { run, workflow, source, plan, target, detail } = data;
  const sheetName = target?.sheet_name ?? 'the sheet';
  const landedRows = run.landed.reduce((a, l) => a + l.rows, 0);
  const canAdd = !!plan && plan.landing > 0 && run.status !== 'failed';
  const heldRules = (data.rule_results ?? []).filter((r) => r.failing > 0 && r.severity === 'block');
  const ruleText = (name: string) => data.rules.find((r) => r.name === name)?.text || name;
  const added = new Set(data.decisions.add);

  return (
    <div className="flex-1 min-w-0 overflow-y-auto">
      <div className="px-9 py-7 max-w-[1680px]">
        {/* Breadcrumb */}
        <div className="flex items-center gap-4">
          <div className="flex-1 text-[12.5px] text-text-muted">
            <button onClick={() => navigate('/workflows')} className="hover:text-text-primary">
              Workflows
            </button>
            <span className="mx-1.5">›</span>
            <button onClick={() => navigate(`/workflows/${workflowId}`)} className="hover:text-text-primary">
              {workflow.name}
            </button>
            <span className="mx-1.5">›</span>
            <span className="text-text-primary">
              {source.kind === 'email' ? 'Email' : source.kind === 'link' ? 'Upload link' : 'File you dropped in'} · {when(source.received_at)}
            </span>
          </div>
          {target && (
            <span className="text-[11.5px] text-text-secondary border border-border rounded-full px-2.5 py-0.5 bg-white">
              Goes into: {sheetName}
            </span>
          )}
        </div>

        {/* Title + main actions */}
        <div className="flex items-end gap-4 mt-2">
          <div className="flex-1 min-w-0">
            <h1 className="text-[24px] font-semibold text-text-primary leading-tight truncate">
              {source.kind === 'email' ? source.subject || run.source_filename : run.source_filename}
            </h1>
            <p className="text-[13px] text-text-secondary mt-1">
              {source.kind === 'email' ? (
                <>
                  <span className="font-mono text-[12.5px]">{source.from}</span> · received{' '}
                  {when(source.received_at)} · {source.files.length}{' '}
                  {source.files.length === 1 ? 'attachment' : 'attachments'}
                </>
              ) : source.kind === 'link' ? (
                <>Uploaded by {source.label} through their upload link · {when(source.received_at)}</>
              ) : (
                <>Dropped in {when(source.received_at)}</>
              )}
            </p>
          </div>
          {run.can_undo && (
            <button
              className={btn}
              disabled={busy !== null}
              onClick={() => act('undo', () => undoRun(run.id))}
              title="Take the most recent addition from this file back out of the sheet"
            >
              <Undo2 size={14} className="inline mr-1.5 -mt-0.5" />
              {busy === 'undo' ? 'Undoing…' : 'Undo last addition'}
            </button>
          )}
          <button
            className={btnPrimary}
            disabled={!canAdd || busy !== null}
            onClick={() => act('add', () => landRun(run.id))}
          >
            {busy === 'add' ? 'Adding…' : `Add ${rowsN(plan?.landing)} to ${sheetName}`}
          </button>
        </div>

        {error && (
          <div className="mt-4 text-[12.5px] text-accent-red-text bg-accent-red-bg rounded-lg px-3 py-2">{error}</div>
        )}
        {(data.problem || run.status === 'failed') && (
          <div className="mt-4 text-[13px] text-accent-red-text bg-accent-red-bg rounded-lg px-4 py-3">
            {data.problem || run.error}
          </div>
        )}

        {source.kind === 'link' && source.note && (
          <div className="mt-4 bg-white border border-border rounded-xl px-4 py-3 text-[13px]">
            <span className="text-text-muted">Note from {source.label}: </span>
            <span className="text-text-primary">“{source.note}”</span>
          </div>
        )}

        {/* What is going on, in one or two sentences */}
        {plan && (
          <div className="mt-5 bg-brand-light border border-[#D6E2FF] rounded-xl px-4 py-3 text-[13px] text-text-primary flex flex-col gap-1">
            <div>
              {landedRows > 0
                ? `${rowsN(landedRows)} from this file ${landedRows === 1 ? 'is' : 'are'} already in ${sheetName}. `
                : 'Nothing has been added yet. '}
              {plan.landing > 0 && `${rowsN(plan.landing)} ${plan.landing === 1 ? 'is' : 'are'} ready to add. `}
              {plan.held > 0 &&
                `${rowsN(plan.held)} ${plan.held === 1 ? 'is' : 'are'} held back by ${
                  heldRules.length === 1 ? `your rule “${ruleText(heldRules[0].name)}”` : 'your rules'
                }.`}
              {plan.left_out > 0 && `${rowsN(plan.left_out)} left out by you. `}
              {plan.held === 0 && plan.landing === 0 && 'Nothing else is waiting.'}
            </div>
            {plan.held > 0 && (
              <button
                className="self-start text-[12.5px] text-brand-text font-medium hover:underline"
                onClick={() => document.getElementById('held')?.scrollIntoView({ behavior: 'smooth' })}
              >
                See {plan.held === 1 ? 'the held row' : 'the held rows'} →
              </button>
            )}
          </div>
        )}

        {/* The email's other files */}
        {source.kind === 'email' && source.files.length > 1 && (
          <div className="mt-4 bg-white border border-border rounded-xl flex overflow-x-auto">
            <div className="px-4 py-3 bg-primary border-r border-border shrink-0 w-[200px]">
              <div className="text-[10.5px] font-semibold tracking-wider text-text-muted">ATTACHMENTS</div>
              <div className="text-[11.5px] text-text-secondary mt-1">What each file in this email was, and what happened to it</div>
            </div>
            {source.files.map((f) => (
              <button
                key={f.run_id}
                onClick={() => f.run_id !== run.id && navigate(`/workflows/${workflowId}/runs/${f.run_id}`)}
                className={`text-left px-4 py-3 border-r border-border min-w-[220px] ${
                  f.run_id === run.id ? 'bg-brand-light/50' : 'hover:bg-hover'
                }`}
              >
                <div className="text-[12.5px] font-mono text-text-primary truncate">{f.filename}</div>
                <div className={`text-[12px] mt-1 ${f.held ? 'text-accent-amber-text' : 'text-accent-green-text'}`}>
                  {rowsN(f.rows_in)} · {f.status === 'landed' ? 'added' : f.held ? `${n(f.held)} held` : f.status === 'closed' ? 'nothing to add' : 'ready'}
                </div>
              </button>
            ))}
          </div>
        )}

        {/* Four numbers */}
        {plan && (
          <div className="mt-4 grid grid-cols-2 lg:grid-cols-4 gap-3">
            <Stat label="Rows found" value={data.rows_in} note={source.kind === 'email' ? 'in this attachment' : 'in the file'} />
            <Stat label="Will be added" value={plan.landing} note="after you click Add" tone="green" />
            <Stat
              label="Duplicates skipped"
              value={plan.duplicates}
              note={
                detail?.dedupe_key.length
                  ? `${detail.dedupe_key.join(', ')} already in ${sheetName}`
                  : 'no duplicate check set'
              }
            />
            <Stat
              label="Held back"
              value={plan.held}
              note={
                plan.held === 0
                  ? heldRules.length ? 'nothing waiting on a rule' : 'every rule passed'
                  : `by ${heldRules.length} ${heldRules.length === 1 ? 'rule' : 'rules'}`
              }
              tone="amber"
            />
          </div>
        )}

        {/* What happened, step by step */}
        {plan && (
          <div className="mt-4 bg-white border border-border rounded-xl px-5 py-4 grid grid-cols-2 lg:grid-cols-5 gap-4">
            <StepItem done title="Received" note={source.kind === 'email' ? `${when(source.received_at)} · by email` : when(source.received_at)} />
            <StepItem
              done
              title={run.report.document ? 'Read the document' : 'Read the file'}
              note={rowsN(data.rows_in)}
            />
            <StepItem
              done
              title={`Fitted to ${sheetName}`}
              note={`${n(plan.columns_filled.length)} of ${n(plan.columns_filled.length + plan.columns_empty.length)} columns matched`}
            />
            <StepItem
              done
              title={`Checked ${data.rules.length} ${data.rules.length === 1 ? 'rule' : 'rules'}`}
              note={`${data.rules.length - heldRules.length} pass · ${heldRules.length} held`}
            />
            <StepItem
              done={plan.held === 0 && plan.landing === 0}
              waiting={plan.held > 0 || plan.landing > 0}
              title={
                plan.held > 0 || plan.landing > 0
                  ? 'Waiting for you'
                  : landedRows > 0 ? 'Done' : 'Nothing to add'
              }
              note={
                plan.held > 0 || plan.landing > 0
                  ? workflow.auto_land
                    ? 'held rows need a decision'
                    : 'you chose to review before adding'
                  : landedRows > 0
                    ? `${rowsN(landedRows)} added`
                    : 'every row was left out or already there'
              }
            />
          </div>
        )}

        {/* Ready to add */}
        {detail && plan && plan.landing > 0 && (
          <Section
            badge={`Ready to add · ${n(plan.landing)}`}
            badgeTone="green"
            title={`Rows that will go into ${sheetName}`}
            note="Exactly as they will appear in the sheet"
          >
            <RowsTable
              columns={detail.columns}
              rows={detail.to_add}
              extra={(r) =>
                added.has(r.rowid) ? (
                  <div className="flex items-center gap-2">
                    <span className="text-[11px] text-accent-amber-text">added anyway</span>
                    <button
                      className={btnSmall}
                      disabled={busy !== null}
                      onClick={() => decide(`hold-${r.rowid}`, { action: 'hold', rowids: [r.rowid] })}
                    >
                      Hold again
                    </button>
                  </div>
                ) : null
              }
              highlight={(r) => (added.has(r.rowid) ? new Set(r.failed?.flatMap((f) => f.columns)) : undefined)}
            />
            {plan.landing > detail.to_add.length && (
              <div className="px-4 py-2 text-[12px] text-text-muted border-t border-border">
                Showing the first {n(detail.to_add.length)} of {n(plan.landing)}.
              </div>
            )}
          </Section>
        )}

        {/* Held back */}
        {detail && plan && plan.held > 0 && (
          <div id="held">
            <Section
              badge={`Held back · ${n(plan.held)}`}
              badgeTone="amber"
              title="Rows kept out of your sheet"
              note="Fix the value, add it anyway, or leave it out — nothing is added until you click Add"
            >
              {detail.held.map((r) => (
                <HeldRow
                  key={r.rowid}
                  row={r}
                  columns={detail.columns}
                  editable={detail.editable}
                  busy={busy}
                  onFix={(column, value) =>
                    decide(`fix-${r.rowid}`, { action: 'fix', rowids: [r.rowid], column, value })
                  }
                  onAddAnyway={() => decide(`add-${r.rowid}`, { action: 'add_anyway', rowids: [r.rowid] })}
                  onLeaveOut={() => decide(`out-${r.rowid}`, { action: 'leave_out', rowids: [r.rowid] })}
                />
              ))}
            </Section>
          </div>
        )}

        {/* Left out */}
        {detail && detail.left_out.length > 0 && (
          <Collapsible title={`Left out · ${n(plan?.left_out)}`} note="You chose not to add these. Nothing about them is lost.">
            <RowsTable
              columns={detail.columns}
              rows={detail.left_out}
              extra={(r) => (
                <button
                  className={btnSmall}
                  disabled={busy !== null}
                  onClick={() => decide(`back-${r.rowid}`, { action: 'hold', rowids: [r.rowid] })}
                >
                  Put back
                </button>
              )}
            />
          </Collapsible>
        )}

        {/* Duplicates */}
        {detail && detail.duplicates.length > 0 && (
          <Collapsible
            title={`Skipped as duplicates · ${n(plan?.duplicates)}`}
            note={`Same ${detail.dedupe_key.join(', ')} as a row already in ${sheetName}, or earlier in this file`}
          >
            <RowsTable columns={detail.columns} rows={detail.duplicates} />
          </Collapsible>
        )}

        {/* Where to go from here */}
        <div className="mt-5 bg-white border border-border rounded-xl grid grid-cols-1 md:grid-cols-3">
          {target && (
            <ActionTile
              icon={<FileSpreadsheet size={17} className="text-accent-green" />}
              title={`Open ${sheetName}`}
              note="The sheet these rows go into"
              onClick={() => navigate(`/projects/${target.project_id}/sheets/${target.sheet_id}`)}
            />
          )}
          {run.landed.length > 0 && (
            <ActionTile
              icon={<Download size={17} className="text-text-secondary" />}
              title="Download this batch"
              note="Only the rows just added, in the sheet's columns (.xlsx)"
              onClick={() => {
                const last = run.landed[run.landed.length - 1];
                act('download', () => downloadBatch(run.id, last.sheet_id, `${last.sheet_name} - batch`));
              }}
            />
          )}
          {run.staging_project_id && run.staging_sheet_id && (
            <ActionTile
              icon={source.kind === 'email' ? <Mail size={17} className="text-text-secondary" /> : <FileText size={17} className="text-text-secondary" />}
              title="See the incoming file"
              note="Every row as it arrived, with any fixes"
              onClick={() => navigate(`/projects/${run.staging_project_id}/sheets/${run.staging_sheet_id}`)}
            />
          )}
        </div>
      </div>
    </div>
  );
};

// ── Pieces ───────────────────────────────────────────────────────────────────

const Stat = ({
  label, value, note, tone,
}: { label: string; value?: number; note: string; tone?: 'green' | 'amber' }) => (
  <div className="bg-white border border-border rounded-xl px-5 py-4">
    <div className="flex items-center text-[12.5px] text-text-secondary">
      <span className="flex-1">{label}</span>
      <span
        className={`w-2 h-2 rounded-full ${
          tone === 'green' ? 'bg-accent-green' : tone === 'amber' ? 'bg-accent-amber-text' : 'bg-border'
        }`}
      />
    </div>
    <div
      className={`text-[26px] font-semibold mt-1 ${
        tone === 'amber' && (value ?? 0) > 0 ? 'text-accent-amber-text' : 'text-text-primary'
      }`}
    >
      {n(value)}
    </div>
    <div className="text-[12px] text-text-muted mt-0.5 truncate">{note}</div>
  </div>
);

const StepItem = ({
  title, note, done, waiting,
}: { title: string; note: string; done?: boolean; waiting?: boolean }) => (
  <div className="flex items-start gap-2.5 min-w-0">
    <span
      className={`w-5 h-5 rounded-full flex items-center justify-center shrink-0 mt-0.5 ${
        waiting ? 'bg-accent-amber-bg' : done ? 'bg-accent-green-light' : 'bg-primary'
      }`}
    >
      {waiting ? (
        <span className="w-1.5 h-1.5 rounded-full bg-accent-amber-text" />
      ) : (
        <Check size={12} className="text-accent-green-text" />
      )}
    </span>
    <div className="min-w-0">
      <div className="text-[13px] font-medium text-text-primary truncate">{title}</div>
      <div className="text-[12px] text-text-muted truncate">{note}</div>
    </div>
  </div>
);

const Section = ({
  badge, badgeTone, title, note, children,
}: {
  badge: string; badgeTone: 'green' | 'amber'; title: string; note: string; children: React.ReactNode;
}) => (
  <div className="mt-4 bg-white border border-border rounded-xl overflow-hidden">
    <div className="flex items-center gap-3 px-4 py-3 border-b border-border">
      <span
        className={`text-[11.5px] font-medium rounded-full px-2.5 py-0.5 ${
          badgeTone === 'green' ? 'bg-accent-green-light text-accent-green-text' : 'bg-accent-amber-bg text-accent-amber-text'
        }`}
      >
        {badge}
      </span>
      <span className="text-[14px] font-semibold text-text-primary">{title}</span>
      <span className="text-[12px] text-text-muted truncate">{note}</span>
    </div>
    {children}
  </div>
);

const Collapsible = ({ title, note, children }: { title: string; note: string; children: React.ReactNode }) => {
  const [open, setOpen] = useState(false);
  return (
    <div className="mt-4 bg-white border border-border rounded-xl overflow-hidden">
      <button className="w-full flex items-center gap-2 px-4 py-3 text-left hover:bg-hover" onClick={() => setOpen(!open)}>
        {open ? <ChevronDown size={15} /> : <ChevronRight size={15} />}
        <span className="text-[13.5px] font-semibold text-text-primary">{title}</span>
        <span className="text-[12px] text-text-muted truncate">{note}</span>
      </button>
      {open && <div className="border-t border-border">{children}</div>}
    </div>
  );
};

const RowsTable = ({
  columns, rows, extra, highlight,
}: {
  columns: string[];
  rows: RunRow[];
  extra?: (r: RunRow) => React.ReactNode;
  highlight?: (r: RunRow) => Set<string> | undefined;
}) => (
  <div className="overflow-x-auto">
    <table className="w-full text-[12.5px]">
      <thead>
        <tr className="bg-primary text-text-muted text-[11px] tracking-wider">
          {extra && <th className="px-3 py-2" />}
          {columns.map((c) => (
            <th key={c} className="text-left font-semibold px-3 py-2 whitespace-nowrap">{c.toUpperCase()}</th>
          ))}
        </tr>
      </thead>
      <tbody>
        {rows.map((r) => {
          const hl = highlight?.(r);
          return (
            <tr key={r.rowid} className="border-t border-border">
              {/* Controls go FIRST: a 14-column sheet scrolls sideways, and a
                  button in the last column is a button nobody finds. */}
              {extra && <td className="px-3 py-2 whitespace-nowrap">{extra(r)}</td>}
              {columns.map((c) => (
                <td key={c} className="px-3 py-2 whitespace-nowrap text-text-primary">
                  <span className={hl?.has(c) ? 'bg-accent-amber-bg text-accent-amber-text rounded px-1.5 py-0.5' : ''}>
                    {r.values[c] ?? <span className="text-text-muted">—</span>}
                  </span>
                </td>
              ))}
            </tr>
          );
        })}
      </tbody>
    </table>
  </div>
);

/** One held row: what it broke, the cells involved, and the three ways out. */
const HeldRow = ({
  row, columns, editable, busy, onFix, onAddAnyway, onLeaveOut,
}: {
  row: RunRow;
  columns: string[];
  editable: Record<string, string>;
  busy: string | null;
  onFix: (column: string, value: string) => void;
  onAddAnyway: () => void;
  onLeaveOut: () => void;
}) => {
  const flagged = useMemo(() => new Set(row.failed?.flatMap((f) => f.columns)), [row.failed]);
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState<Record<string, string>>({});
  // The cells offered for editing: the ones a broken rule read, if they can be
  // written back to the incoming file; otherwise every editable cell.
  const fixable = columns.filter((c) => c in editable && (flagged.size === 0 || flagged.has(c)));

  const startEdit = () => {
    setDraft(Object.fromEntries(fixable.map((c) => [c, row.values[c] ?? ''])));
    setEditing(true);
  };
  const save = () => {
    const changed = fixable.filter((c) => (draft[c] ?? '') !== (row.values[c] ?? ''));
    setEditing(false);
    // One change per save: the page re-checks after each, so several edits in
    // a row would each be measured against a stale view.
    if (changed.length) onFix(changed[0], draft[changed[0]]);
  };
  const isBusy = busy !== null;

  return (
    <div className="border-t border-border first:border-t-0">
      <RowsTable columns={columns} rows={[row]} highlight={() => flagged} />
      <div className="px-4 pb-3 flex flex-col gap-2">
        {(row.failed ?? []).map((f) => (
          <div key={f.rule_id} className="flex items-start gap-2 text-[12.5px]">
            <AlertTriangle size={14} className="text-accent-amber-text mt-0.5 shrink-0" />
            <span className="text-text-primary">
              Breaks your rule <span className="font-medium">“{f.text}”</span>
              {f.columns.length > 0 && (
                <span className="text-text-muted">
                  {' '}— {f.columns.map((c) => `${c}: ${row.values[c] ?? 'blank'}`).join(', ')}
                </span>
              )}
            </span>
          </div>
        ))}

        {editing ? (
          <div className="flex flex-wrap items-end gap-3 bg-primary rounded-lg px-3 py-2.5">
            {fixable.map((c) => (
              <label key={c} className="flex flex-col gap-1 text-[11.5px] text-text-secondary">
                {c}
                <input
                  autoFocus={c === fixable[0]}
                  value={draft[c] ?? ''}
                  onChange={(e) => setDraft({ ...draft, [c]: e.target.value })}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') save();
                    if (e.key === 'Escape') setEditing(false);
                  }}
                  className="h-8 px-2 rounded-md border border-border bg-white text-[12.5px] text-text-primary outline-none focus:border-brand w-[160px]"
                />
              </label>
            ))}
            <button className={btnPrimary} onClick={save}>Save and check again</button>
            <button className={btn} onClick={() => setEditing(false)}>Cancel</button>
          </div>
        ) : (
          <div className="flex items-center gap-2">
            {fixable.length > 0 && (
              <button className={btnSmall} disabled={isBusy} onClick={startEdit}>
                {busy === `fix-${row.rowid}` ? 'Checking…' : 'Fix the value'}
              </button>
            )}
            <button className={btnSmall} disabled={isBusy} onClick={onAddAnyway} title="Add this row even though it breaks the rule">
              {busy === `add-${row.rowid}` ? 'Saving…' : 'Add anyway'}
            </button>
            <button className={btnSmall} disabled={isBusy} onClick={onLeaveOut} title="Don't add this row. You can put it back later.">
              {busy === `out-${row.rowid}` ? 'Saving…' : 'Leave it out'}
            </button>
          </div>
        )}
      </div>
    </div>
  );
};

const ActionTile = ({
  icon, title, note, onClick,
}: { icon: React.ReactNode; title: string; note: string; onClick: () => void }) => (
  <button onClick={onClick} className="flex items-start gap-3 text-left px-5 py-4 hover:bg-hover border-b md:border-b-0 md:border-r border-border last:border-0">
    <span className="w-9 h-9 rounded-lg bg-primary flex items-center justify-center shrink-0">{icon}</span>
    <span>
      <span className="block text-[13px] font-medium text-text-primary">{title}</span>
      <span className="block text-[12px] text-text-muted mt-0.5">{note}</span>
    </span>
  </button>
);

