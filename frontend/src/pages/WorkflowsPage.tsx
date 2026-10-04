/**
 * WorkflowsPage — the overview of every workflow, and each workflow's home.
 *
 * A pipeline workflow has a target sheet, a column mapping, rules and a
 * duplicate key. Dropping a file on it does NOT change the target: the server
 * stages the file, replays the cleaning steps, checks the rules and reports
 * measured counts. Landing is a second, explicit click (unless the workflow is
 * set to land on its own) — the same two-step shape as every other write here.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import {
  Download,
  FileSpreadsheet,
  Mail,
  Plus,
  Repeat,
  ShieldCheck,
  Trash2,
  Undo2,
  Upload,
  Workflow as WorkflowIcon,
} from 'lucide-react';
import { useProjectStore } from '../stores/projectStore';
import { OverviewExtras } from '../components/workflows/OverviewExtras';
import { LinksPanel } from '../components/workflows/LinksPanel';
import {
  createPipeline,
  deleteWorkflow,
  discardRun,
  downloadBatch,
  getRun,
  landRun,
  listRuns,
  listWorkflows,
  reprocessRun,
  ruleFromText,
  sheetColumns,
  startRun,
  undoRun,
  uploadSheet,
  updateWorkflow,
  workflowError,
  allowSender,
  checkInbox,
  inboxStatus,
  processAttachment,
  workflowInbox,
  workflowsSummary,
  type InboundMessage,
  type WorkflowsSummary,
  type PipelineInput,
  type Workflow,
  type WorkflowRule,
  type WorkflowRun,
} from '../services/workflows';

const btn =
  'text-[12.5px] px-3 py-1.5 rounded-md border border-border text-text-secondary hover:bg-hover disabled:opacity-40';
const btnPrimary =
  'text-[12.5px] px-3 py-1.5 rounded-md bg-brand text-white hover:bg-brand-hover disabled:opacity-40';
const input =
  'text-[12.5px] border border-border rounded-md px-2.5 py-1.5 outline-none focus:border-text-muted bg-white';

// ── Mapping: what the user types <-> the SQL the server runs ─────────────────
//
// Most mappings are "their column is called X". Typing a name is enough; a
// leading "=" is the escape hatch into a real SQL expression over `s`.

const toExpr = (typed: string): string => {
  const t = typed.trim();
  if (!t) return '';
  if (t.startsWith('=')) return t.slice(1).trim();
  return `s."${t.replace(/"/g, '""')}"`;
};

const fromExpr = (expr: string): string => {
  const m = /^s\."((?:[^"]|"")+)"$/.exec(expr.trim());
  return m ? m[1].replace(/""/g, '"') : `=${expr}`;
};

interface Draft {
  name: string;
  targetSheetId: string;
  mapping: Record<string, string>; // target column -> what the user typed
  dedupeKey: string[];
  rules: WorkflowRule[];
  stepsFromSheetId: string;
  autoLand: boolean;
  instructions: string;
  emailEnabled: boolean;
  allowedSenders: string; // one per line
}

const emptyDraft = (): Draft => ({
  instructions: '',
  emailEnabled: false,
  allowedSenders: '',
  name: '',
  targetSheetId: '',
  mapping: {},
  dedupeKey: [],
  rules: [],
  stepsFromSheetId: '',
  autoLand: false,
});

const draftFrom = (w: Workflow): Draft => {
  const t = w.targets[0];
  return {
    name: w.name,
    targetSheetId: t?.sheet_id ?? '',
    mapping: Object.fromEntries(Object.entries(t?.mapping ?? {}).map(([c, e]) => [c, fromExpr(e)])),
    dedupeKey: t?.dedupe_key ?? [],
    rules: w.rules.map((r) => ({ ...r })),
    stepsFromSheetId: '',
    autoLand: w.auto_land,
    instructions: w.instructions ?? '',
    emailEnabled: w.email_enabled,
    allowedSenders: (w.allowed_senders ?? []).join('\n'),
  };
};

const inputFrom = (d: Draft, existing?: Workflow): PipelineInput => {
  const mapping: Record<string, string> = {};
  for (const [col, typed] of Object.entries(d.mapping)) {
    const expr = toExpr(typed);
    if (expr) mapping[col] = expr;
  }
  const first = {
    sheet_id: d.targetSheetId,
    mapping,
    route_where: existing?.targets[0]?.route_where ?? '',
    dedupe_key: d.dedupeKey,
  };
  const body: PipelineInput = {
    name: d.name.trim(),
    rules: d.rules.filter((r) => r.predicate_sql.trim()),
    // Only the first target is editable here; any others are kept as they are.
    targets: [first, ...(existing?.targets.slice(1) ?? [])],
    auto_land: d.autoLand,
    instructions: d.instructions,
    email_enabled: d.emailEnabled,
    allowed_senders: d.allowedSenders
      .split(/[\n,;]+/)
      .map((x) => x.trim())
      .filter(Boolean),
  };
  if (d.stepsFromSheetId) body.steps_from_sheet_id = d.stepsFromSheetId;
  return body;
};

// ── Setup form (create and edit) ─────────────────────────────────────────────

interface SheetOption {
  id: string;
  label: string;
  projectId: string;
}

const SetupForm = ({
  draft,
  setDraft,
  sheets,
  stepCount,
  incomingColumns,
  sampleSheetId,
  emailAddress,
  mailboxConfigured,
}: {
  draft: Draft;
  setDraft: (d: Draft) => void;
  sheets: SheetOption[];
  stepCount: number;
  /** Column names of the last file this workflow received, if any. Rules are
   *  written over the INCOMING file, whose names can differ from the sheet's. */
  incomingColumns?: string[];
  /** The last staged file, whose rows show how dates and numbers are written. */
  sampleSheetId?: string | null;
  /** This workflow's address, once email is on and saved. */
  emailAddress?: string | null;
  /** Whether the server has a mailbox to read from at all. */
  mailboxConfigured?: boolean;
}) => {
  const [ruleText, setRuleText] = useState('');
  const [writingRule, setWritingRule] = useState(false);
  const [ruleError, setRuleError] = useState<string | null>(null);
  const [columns, setColumns] = useState<string[]>([]);
  const [colError, setColError] = useState<string | null>(null);

  // Uploading the template right here, instead of sending the user away to a
  // project to upload it and back again to pick it.
  const projects = useProjectStore((s) => s.projects);
  const fetchProjects = useProjectStore((s) => s.fetchProjects);
  const createProject = useProjectStore((s) => s.createProject);
  const [uploadProjectId, setUploadProjectId] = useState('');
  const [uploading, setUploading] = useState(false);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const templateRef = useRef<HTMLInputElement | null>(null);

  const uploadTemplate = async (file: File | undefined) => {
    if (!file) return;
    setUploading(true);
    setUploadError(null);
    try {
      let projectId: string | undefined = uploadProjectId || projects[0]?.id;
      if (!projectId) {
        projectId = (await createProject('Workflow sheets'))?.id;
        if (!projectId) throw new Error('Could not create a project to hold the sheet');
      }
      const sheetId = await uploadSheet(projectId, file);
      await fetchProjects();
      setDraft({ ...draft, targetSheetId: sheetId, mapping: {}, dedupeKey: [] });
    } catch (e) {
      setUploadError(workflowError(e));
    } finally {
      setUploading(false);
      if (templateRef.current) templateRef.current.value = '';
    }
  };

  useEffect(() => {
    setColumns([]);
    setColError(null);
    if (!draft.targetSheetId) return;
    let live = true;
    sheetColumns(draft.targetSheetId)
      .then((c) => live && setColumns(c))
      .catch((e) => live && setColError(workflowError(e)));
    return () => {
      live = false;
    };
  }, [draft.targetSheetId]);

  const writeRule = async () => {
    // One rule per line, so a pasted list becomes separate rules — each with
    // its own name and its own count of rows held — not one long condition.
    const lines = ruleText.split('\n').map((l) => l.trim()).filter(Boolean);
    if (!lines.length) return;
    setWritingRule(true);
    setRuleError(null);
    const names = incomingColumns?.length ? incomingColumns : columns;
    // Rows to learn the format from and try the rule on: the last file this
    // workflow received, else the sheet being filled (empty for a template).
    const sample = sampleSheetId || draft.targetSheetId;
    const results = await Promise.allSettled(lines.map((l) => ruleFromText(l, names, sample)));
    const written: WorkflowRule[] = [];
    const failed: string[] = [];
    const problems: string[] = [];
    results.forEach((r, i) => {
      if (r.status === 'fulfilled') written.push(r.value);
      else {
        failed.push(lines[i]);
        problems.push(`"${lines[i]}": ${workflowError(r.reason)}`);
      }
    });
    setDraft({ ...draft, rules: [...draft.rules, ...written] });
    // Keep only the lines that did not work, so they can be reworded.
    setRuleText(failed.join('\n'));
    setRuleError(problems.length ? problems.join(' · ') : null);
    setWritingRule(false);
  };

  const setRule = (i: number, patch: Partial<WorkflowRule>) =>
    setDraft({ ...draft, rules: draft.rules.map((r, j) => (j === i ? { ...r, ...patch } : r)) });

  return (
    <div className="flex flex-col gap-5">
      <label className="flex flex-col gap-1">
        <span className="text-[12px] text-text-secondary">Name</span>
        <input
          className={input}
          value={draft.name}
          onChange={(e) => setDraft({ ...draft, name: e.target.value })}
          placeholder="e.g. Supplier invoices into the ledger"
        />
      </label>

      <label className="flex flex-col gap-1">
        <span className="text-[12px] text-text-secondary">Sheet to fill</span>
        <span className="text-[11px] text-text-muted">
          The sheet the incoming rows are added to, in its columns. Pick one you already have,
          or upload a new file below.
        </span>
        <select
          className={input}
          value={draft.targetSheetId}
          onChange={(e) =>
            setDraft({ ...draft, targetSheetId: e.target.value, mapping: {}, dedupeKey: [] })
          }
        >
          <option value="">Pick one of your existing sheets…</option>
          {sheets.map((s) => (
            <option key={s.id} value={s.id}>
              {s.label}
            </option>
          ))}
        </select>
        {draft.targetSheetId && (
          <span className="text-[11.5px] text-accent-green-text">
            Rows will be added to:{' '}
            {sheets.find((s) => s.id === draft.targetSheetId)?.label ?? 'the selected sheet'}
          </span>
        )}
      </label>

      <div className="-mt-3 flex flex-wrap items-center gap-2">
        <span className="text-[12px] text-text-secondary">or, if the sheet isn't in SheetAI yet:</span>
        <button
          type="button"
          className={btn}
          disabled={uploading}
          onClick={() => templateRef.current?.click()}
        >
          <Upload size={12} className="inline mr-1 -mt-0.5" />
          {uploading ? 'Uploading…' : 'Upload a file from your computer'}
        </button>
        {projects.length > 1 && (
          <label className="flex items-center gap-1 text-[11.5px] text-text-secondary">
            and keep it in the project
            <select
              className={`${input} py-1`}
              value={uploadProjectId || projects[0].id}
              onChange={(e) => setUploadProjectId(e.target.value)}
            >
              {projects.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.name}
                </option>
              ))}
            </select>
          </label>
        )}
        <input
          ref={templateRef}
          type="file"
          accept=".csv,.xlsx,.xls"
          className="hidden"
          onChange={(e) => uploadTemplate(e.target.files?.[0])}
        />
        <span className="basis-full text-[11px] text-text-muted">
          A .csv, .xlsx or .xls. It becomes a new sheet and is selected above for you. A file
          with only a header row works: it becomes an empty sheet with those columns. A
          workbook's first tab is used.
        </span>
        {uploadError && <span className="basis-full text-[12px] text-red-700">{uploadError}</span>}
      </div>

      {colError && <div className="text-[12px] text-red-700">{colError}</div>}

      {columns.length > 0 && (
        <div>
          <div className="text-[12px] text-text-secondary">Where each column comes from</div>
          <div className="text-[11px] text-text-muted mt-0.5">
            Leave a box empty when the incoming file uses the same column name. Otherwise type
            the incoming file's column name. Start with <code>=</code> to write a SQL expression
            over <code>s</code>, e.g. <code>=upper(s."code")</code>.
          </div>
          <div className="mt-2 border border-border rounded-md divide-y divide-border">
            {columns.map((c) => (
              <div key={c} className="flex items-center gap-3 px-3 py-1.5">
                <span className="text-[12.5px] text-text-primary w-[38%] truncate" title={c}>
                  {c}
                </span>
                <input
                  className={`${input} flex-1 py-1`}
                  value={draft.mapping[c] ?? ''}
                  onChange={(e) =>
                    setDraft({ ...draft, mapping: { ...draft.mapping, [c]: e.target.value } })
                  }
                  placeholder="same name"
                />
                <label
                  className="flex items-center gap-1 text-[11px] text-text-secondary whitespace-nowrap"
                  title="Rows whose key is already in the sheet are skipped"
                >
                  <input
                    type="checkbox"
                    checked={draft.dedupeKey.includes(c)}
                    onChange={(e) =>
                      setDraft({
                        ...draft,
                        dedupeKey: e.target.checked
                          ? [...draft.dedupeKey, c]
                          : draft.dedupeKey.filter((k) => k !== c),
                      })
                    }
                  />
                  duplicate key
                </label>
              </div>
            ))}
          </div>
          <div className="text-[11px] text-text-muted mt-1">
            {draft.dedupeKey.length
              ? `A row is skipped when its ${draft.dedupeKey.join(' + ')} is already in the sheet, or appears earlier in the same file.`
              : 'No duplicate key: the same file sent twice will be added twice.'}
          </div>
        </div>
      )}

      <div>
        <div className="flex items-center">
          <span className="text-[12px] text-text-secondary flex-1">Rules</span>
          <button
            className="text-[11.5px] text-text-secondary hover:text-text-primary"
            onClick={() =>
              setDraft({
                ...draft,
                rules: [...draft.rules, { name: '', predicate_sql: '', severity: 'block' }],
              })
            }
          >
            + Add a rule
          </button>
        </div>
        <div className="text-[11px] text-text-muted mt-0.5">
          A condition every incoming row must meet. Describe it and it is written for you; the
          condition is shown so you can check it. A blank cell fails a rule unless you say blanks
          are allowed.
        </div>
        <div className="flex gap-2 mt-2">
          <textarea
            className={`${input} flex-1 min-h-[34px]`}
            rows={Math.min(6, Math.max(1, ruleText.split('\n').length))}
            value={ruleText}
            onChange={(e) => setRuleText(e.target.value)}
            onKeyDown={(e) => {
              // Enter adds; Shift+Enter starts another line (another rule).
              if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault();
                writeRule();
              }
            }}
            placeholder="e.g. units sold must be a number above zero  (one rule per line)"
          />
          <button
            type="button"
            className={btn}
            disabled={writingRule || !ruleText.trim() || !draft.targetSheetId}
            onClick={writeRule}
          >
            {writingRule
              ? 'Writing…'
              : ruleText.split('\n').filter((l) => l.trim()).length > 1
                ? 'Add rules'
                : 'Add rule'}
          </button>
        </div>
        {ruleError && <div className="text-[12px] text-red-700 mt-1">{ruleError}</div>}
        <div className="flex flex-col gap-1.5 mt-2">
          {draft.rules.map((r, i) => (
            <div key={i} className="flex flex-col gap-0.5">
            <div className="flex items-center gap-2">
              <input
                className={`${input} w-[30%]`}
                value={r.name}
                onChange={(e) => setRule(i, { name: e.target.value })}
                placeholder="Amount is present"
              />
              <input
                className={`${input} flex-1 font-mono text-[11.5px]`}
                value={r.predicate_sql}
                onChange={(e) => setRule(i, { predicate_sql: e.target.value })}
                placeholder={'TRY_CAST(s."Amount" AS DOUBLE) > 0'}
              />
              <select
                className={input}
                value={r.severity}
                onChange={(e) => setRule(i, { severity: e.target.value as 'block' | 'warn' })}
              >
                <option value="block">hold the row</option>
                <option value="warn">only report</option>
              </select>
              <button
                className="text-text-muted hover:text-red-500 p-1"
                title="Remove rule"
                onClick={() =>
                  setDraft({ ...draft, rules: draft.rules.filter((_, j) => j !== i) })
                }
              >
                <Trash2 size={12} />
              </button>
            </div>
            {r.sample_check && (
              <span
                className={`text-[11px] ${
                  r.sample_check.rows > 0 && r.sample_check.failing / r.sample_check.rows > 0.5
                    ? 'text-[#8A5C00]'
                    : 'text-text-muted'
                }`}
              >
                Would hold {r.sample_check.failing.toLocaleString()} of{' '}
                {r.sample_check.rows.toLocaleString()} rows in {r.sample_check.sheet}
                {r.sample_check.rows > 0 && r.sample_check.failing / r.sample_check.rows > 0.5
                  ? ' — that is most of them; check the condition says what you meant.'
                  : '.'}
              </span>
            )}
            </div>
          ))}
        </div>
      </div>

      <label className="flex flex-col gap-1">
        <span className="text-[12px] text-text-secondary">
          About the documents (PDFs and images only)
        </span>
        <textarea
          className={`${input} min-h-[56px]`}
          value={draft.instructions}
          onChange={(e) => setDraft({ ...draft, instructions: e.target.value })}
          placeholder="e.g. Each PDF is one supplier invoice. One row per line item. Amount is the line total before tax."
        />
        <span className="text-[11px] text-text-muted">
          A PDF or image is read into this sheet's columns. Values are copied exactly as printed,
          and a row with a value that is not in the document is held back.
        </span>
      </label>

      <label className="flex flex-col gap-1">
        <span className="text-[12px] text-text-secondary">Cleaning steps</span>
        <select
          className={input}
          value={draft.stepsFromSheetId}
          onChange={(e) => setDraft({ ...draft, stepsFromSheetId: e.target.value })}
        >
          <option value="">
            {stepCount ? `Keep the current ${stepCount} step(s)` : 'None'}
          </option>
          {sheets.map((s) => (
            <option key={s.id} value={s.id}>
              Copy from what was done to: {s.label}
            </option>
          ))}
        </select>
        <span className="text-[11px] text-text-muted">
          Upload one sample of the incoming file, clean it with the assistant, then pick it here.
          Those changes run on every file before the rules are checked.
        </span>
      </label>

      <div className="flex flex-col gap-1.5">
        <label className="flex items-start gap-2">
          <input
            type="checkbox"
            className="mt-0.5"
            checked={draft.emailEnabled}
            onChange={(e) => setDraft({ ...draft, emailEnabled: e.target.checked })}
          />
          <span className="text-[12px] text-text-secondary">
            Receive files by email
            <span className="block text-[11px] text-text-muted">
              {!mailboxConfigured
                ? 'No mailbox is set up on the server yet (INBOX_IMAP_USER / INBOX_IMAP_PASSWORD in backend/.env), so no mail will arrive.'
                : 'Senders keep writing to your normal address. Attachments from the senders listed below, received from now on, are read here. Other mail is never touched.'}
            </span>
          </span>
        </label>
        {draft.emailEnabled && (
          <label className="flex flex-col gap-1 ml-6">
            <span className="text-[12px] text-text-secondary">Who may send</span>
            <textarea
              className={`${input} min-h-[56px] font-mono text-[11.5px]`}
              value={draft.allowedSenders}
              onChange={(e) => setDraft({ ...draft, allowedSenders: e.target.value })}
              placeholder={'orders@supplier.com\n@another-supplier.com'}
            />
            <span className="text-[11px] text-text-muted">
              One per line, the exact address they send from. <code>@company.com</code> allows
              anyone there. Only emails with attachments are looked at.
              {emailAddress && (
                <>
                  {' '}To forward something yourself, send it to{' '}
                  <span className="font-mono select-all">{emailAddress}</span>.
                </>
              )}
            </span>
          </label>
        )}
      </div>

      <label className="flex items-start gap-2">
        <input
          type="checkbox"
          className="mt-0.5"
          checked={draft.autoLand}
          onChange={(e) => setDraft({ ...draft, autoLand: e.target.checked })}
        />
        <span className="text-[12px] text-text-secondary">
          Add rows to the sheet without asking
          <span className="block text-[11px] text-text-muted">
            Off: every file waits for you to look at the counts and confirm.
          </span>
        </span>
      </label>
    </div>
  );
};

const n = (v: number | undefined) => (v ?? 0).toLocaleString();
/** "1 row", "3 rows". */
const rowsN = (v: number | undefined) => `${n(v)} ${(v ?? 0) === 1 ? 'row' : 'rows'}`;

// ── Email received by a workflow ─────────────────────────────────────────────

const OUTCOME: Record<string, { label: string; cls: string }> = {
  run: { label: 'Read', cls: 'text-accent-green-text' },
  skipped: { label: 'Skipped', cls: 'text-text-secondary' },
  unsure: { label: 'Needs you', cls: 'text-[#8A5C00]' },
  duplicate: { label: 'Already sent', cls: 'text-text-secondary' },
  ignored: { label: 'Ignored', cls: 'text-text-muted' },
  failed: { label: 'Could not read', cls: 'text-[#8A2020]' },
  pending: { label: 'Waiting', cls: 'text-text-muted' },
};

const InboxPanel = ({
  workflow,
  configured,
  runs,
  onRunsChanged,
}: {
  workflow: Workflow;
  configured: boolean;
  onRunsChanged: () => void;
  /** The workflow's runs, so each attachment can say what became of it NOW —
   *  the status saved on the message is only what it was when it arrived. */
  runs: WorkflowRun[];
}) => {
  const [messages, setMessages] = useState<InboundMessage[]>([]);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);

  const load = useCallback(
    () => workflowInbox(workflow.id).then(setMessages).catch((e) => setError(workflowError(e))),
    [workflow.id]
  );
  useEffect(() => {
    load();
  }, [load]);

  const act = async (key: string, fn: () => Promise<unknown>) => {
    setBusy(key);
    setError(null);
    setNote(null);
    try {
      await fn();
      await load();
      onRunsChanged();
    } catch (e) {
      setError(workflowError(e));
    } finally {
      setBusy(null);
    }
  };

  const checkNow = () =>
    act('check', async () => {
      const r = await checkInbox();
      setNote(r.fetched ? `${r.fetched} new email(s) read.` : 'No new email for any workflow.');
    });

  return (
    <div className="mt-6">
      <div className="flex items-center gap-2 mb-2">
        <h3 className="text-[12px] text-text-secondary flex-1">
          Email{' '}
          <span className="text-text-muted">
            {workflow.allowed_senders.length
              ? `· attachments that ${workflow.allowed_senders.join(', ')} send to ${
                  workflow.mailbox ?? 'your inbox'
                }`
              : '· no senders listed yet, so nothing is read. Add them in Edit setup.'}
          </span>
        </h3>
        {configured && (
          <button className={btn} disabled={busy !== null} onClick={checkNow}>
            {busy === 'check' ? 'Checking…' : 'Check inbox now'}
          </button>
        )}
      </div>
      {note && <div className="text-[11.5px] text-text-muted mb-2">{note}</div>}
      {error && <div className="text-[12px] text-red-700 mb-2">{error}</div>}
      {messages.length === 0 ? (
        <div className="text-[12px] text-text-muted">No email received yet.</div>
      ) : (
        <div className="flex flex-col gap-2">
          {messages.map((m) => (
            <div key={m.id} className="border border-border rounded-xl px-4 py-3">
              <div className="flex items-baseline gap-2">
                <span className="text-[12.5px] text-text-primary font-medium truncate flex-1">
                  {m.subject || '(no subject)'}
                </span>
                <span className="text-[11px] text-text-muted whitespace-nowrap">
                  {m.received_at ? new Date(`${m.received_at}Z`).toLocaleString() : ''}
                </span>
              </div>
              <div className="text-[11.5px] text-text-secondary">from {m.from_addr}</div>
              {m.status === 'unknown_sender' && (
                <div className="mt-2 flex items-center gap-2 text-[12px] text-[#8A5C00] bg-[#FEF3DE] rounded-md px-3 py-2">
                  <span className="flex-1">
                    Held: {m.from_addr} is not on the list of senders. Nothing was read.
                  </span>
                  <button
                    className={btn}
                    disabled={busy !== null}
                    onClick={() => act(`allow-${m.id}`, () => allowSender(m.id))}
                  >
                    {busy === `allow-${m.id}` ? 'Reading…' : 'Allow this sender and read it'}
                  </button>
                </div>
              )}
              {m.status === 'no_attachments' && (
                <div className="text-[11.5px] text-text-muted mt-1">No attachments to read.</div>
              )}
              {m.status !== 'unknown_sender' && m.attachments.length > 0 && (
                <div className="mt-2 flex flex-col gap-1">
                  {m.attachments.map((a) => {
                    const o = OUTCOME[a.outcome] ?? OUTCOME.pending;
                    const canForce = ['skipped', 'unsure', 'failed', 'duplicate'].includes(a.outcome);
                    return (
                      <div key={a.index} className="flex items-center gap-2 text-[11.5px]">
                        <span className="text-text-primary truncate max-w-[40%]" title={a.filename}>
                          {a.filename}
                        </span>
                        <span className={`font-medium ${o.cls}`}>{o.label}</span>
                        {a.run_id && <RunNote run={runs.find((r) => r.id === a.run_id)} />}
                        <span className="text-text-muted truncate flex-1" title={a.reason}>
                          {a.reason}
                        </span>
                        {canForce && (
                          <button
                            className="text-[11px] text-text-secondary hover:text-text-primary underline whitespace-nowrap"
                            disabled={busy !== null}
                            onClick={() =>
                              act(`p-${m.id}-${a.index}`, () => processAttachment(m.id, a.index))
                            }
                          >
                            {busy === `p-${m.id}-${a.index}` ? 'Reading…' : 'Read it anyway'}
                          </button>
                        )}
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  );
};

/** One line on what a run from an email attachment came to. */
const RunNote = ({ run }: { run?: WorkflowRun }) => {
  if (!run) return null;
  const t = run.report?.targets?.[0];
  const held = run.report?.held ?? 0;
  let text = '';
  let cls = 'text-text-secondary';
  if (run.status === 'ready') {
    text = t && t.landing > 0 ? `· ${rowsN(t.landing)} waiting for you to add` : '· nothing to add';
    if (held) {
      text += ` · ${n(held)} held by a rule`;
      cls = 'text-[#8A5C00]';
    }
  } else if (run.status === 'landed') {
    text = `· ${rowsN(run.landed.reduce((a, l) => a + l.rows, 0))} added`;
  } else if (run.status === 'needs_review') {
    text = `· added, ${n(held)} held by a rule`;
    cls = 'text-[#8A5C00]';
  } else if (run.status === 'failed') {
    text = '· could not be added (see below)';
    cls = 'text-[#8A2020]';
  } else if (run.status === 'undone') {
    text = '· undone';
  } else if (run.status === 'closed') {
    text = '· nothing to add';
  }
  return <span className={`whitespace-nowrap ${cls}`}>{text}</span>;
};

// ── One run ──────────────────────────────────────────────────────────────────

const STATUS: Record<string, { label: string; cls: string }> = {
  staged: { label: 'Reading…', cls: 'bg-hover text-text-secondary' },
  ready: { label: 'Waiting for you', cls: 'bg-[#FEF3DE] text-[#8A5C00]' },
  landed: { label: 'Added', cls: 'bg-accent-green-light text-accent-green-text' },
  needs_review: { label: 'Added · rows held', cls: 'bg-[#FEF3DE] text-[#8A5C00]' },
  failed: { label: 'Failed', cls: 'bg-[#FDEAEA] text-[#8A2020]' },
  undone: { label: 'Undone', cls: 'bg-hover text-text-secondary' },
  closed: { label: 'Nothing to add', cls: 'bg-hover text-text-secondary' },
};

const RunCard = ({
  run,
  onChanged,
  onRemoved,
  sheetUrl,
}: {
  run: WorkflowRun;
  onChanged: (r: WorkflowRun) => void;
  onRemoved: () => void;
  /** Where a target sheet opens, or null if it is gone. */
  sheetUrl: (sheetId: string) => string | null;
}) => {
  const navigate = useNavigate();
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const status = STATUS[run.status] ?? STATUS.staged;
  const report = run.report ?? {};
  const landed = run.status === 'landed' || run.status === 'needs_review';
  const totalLanding = (report.targets ?? []).reduce((a, t) => a + t.landing, 0);

  const act = async (name: string, fn: () => Promise<WorkflowRun | void>) => {
    setBusy(name);
    setError(null);
    try {
      const next = await fn();
      if (next) onChanged(next);
    } catch (e) {
      setError(workflowError(e));
    } finally {
      setBusy(null);
    }
  };

  const openStaged = () =>
    run.staging_project_id &&
    run.staging_sheet_id &&
    navigate(`/projects/${run.staging_project_id}/sheets/${run.staging_sheet_id}`);

  return (
    <div className="border border-border rounded-xl px-4 py-3">
      <div className="flex items-center gap-2">
        <button
          onClick={() => navigate(`/workflows/${run.workflow_id}/runs/${run.id}`)}
          className="text-[13px] font-medium text-text-primary truncate flex-1 text-left hover:text-brand-text hover:underline"
          title="Open this file's page: every row, and what was held and why"
        >
          {run.source_filename ?? 'file'}
        </button>
        <span className={`text-[10.5px] font-medium px-2 py-0.5 rounded-[20px] ${status.cls}`}>
          {status.label}
        </span>
      </div>
      <div className="text-[11px] text-text-muted mt-0.5">
        {run.created_at ? new Date(`${run.created_at}Z`).toLocaleString() : ''}
        {report.rows_in !== undefined && ` · ${rowsN(report.rows_in)} in the file`}
      </div>

      {run.error && (
        <div className="text-[12px] text-red-700 bg-red-50 border border-red-200 rounded-md px-3 py-2 mt-2">
          {run.error}
          {report.incoming_columns && report.incoming_columns.length > 0 && (
            <div className="text-[11px] text-red-700/80 mt-1">
              This file's columns: {report.incoming_columns.join(', ')}
            </div>
          )}
        </div>
      )}

      {report.document && (
        <div className="text-[11.5px] text-text-secondary mt-2">
          Read from the document: {rowsN(report.document.rows_extracted)}
          {report.document.unverified > 0 &&
            ` · ${n(report.document.unverified)} with a value not found in the document`}
          {report.document.rows_dropped > 0 &&
            ` · ${n(report.document.rows_dropped)} could not be read and were left out`}
        </div>
      )}

      {(report.steps ?? []).length > 0 && (
        <div className="text-[11.5px] text-text-secondary mt-2">
          Cleaning:{' '}
          {(report.steps ?? [])
            .map((s) =>
              s.ok
                ? `${s.purpose} (${s.is_schema_change ? 'columns changed' : rowsN(s.rows_affected)})`
                : `${s.purpose} (could not run)`
            )
            .join(' · ')}
        </div>
      )}

      {(report.targets ?? []).map((t) => (
        <div key={t.sheet_id} className="mt-2 border border-border rounded-md px-3 py-2">
          <div className="text-[12px] text-text-primary">
            <span className="font-medium">{rowsN(t.landing)}</span>{' '}
            {landed ? 'added to' : 'will be added to'}{' '}
            <span className="font-medium">{t.sheet_name}</span>
          </div>
          <div className="text-[11.5px] text-text-secondary mt-0.5">
            {n(t.duplicates)} skipped as already there · {n(t.held)} held back by a rule
          </div>
          {landed && t.landing > 0 && (
            <div className="text-[11px] text-text-muted mt-0.5">
              {t.landing === 1
                ? 'It is the last row of the sheet.'
                : `They are the last ${n(t.landing)} rows of the sheet.`}
            </div>
          )}
          {t.columns_empty.length > 0 && (
            <div className="text-[11px] text-[#8A5C00] mt-0.5">
              Left empty (nothing in the file matches): {t.columns_empty.join(', ')}
            </div>
          )}
        </div>
      ))}

      {(report.rules ?? []).some((r) => r.failing > 0) && (
        <div className="text-[11.5px] text-text-secondary mt-2">
          {(report.rules ?? [])
            .filter((r) => r.failing > 0)
            .map((r) => `${r.name}: ${n(r.failing)} ${r.severity === 'warn' ? 'flagged' : 'held'}`)
            .join(' · ')}
        </div>
      )}

      {error && <div className="text-[12px] text-red-700 mt-2">{error}</div>}

      <div className="flex flex-wrap gap-2 mt-3">
        {(run.status === 'ready' || run.status === 'undone') && (
          <button
            className={btnPrimary}
            disabled={busy !== null || (run.status === 'ready' && totalLanding === 0)}
            onClick={() => act('land', () => landRun(run.id))}
            title={totalLanding === 0 ? 'There is nothing to add' : undefined}
          >
            {busy === 'land'
              ? 'Adding…'
              : run.status === 'undone'
                ? 'Add the rows again'
                : `Add ${rowsN(totalLanding)}`}
          </button>
        )}
        {landed &&
          run.landed.map((l) => {
            const url = sheetUrl(l.sheet_id);
            return url ? (
              <button
                key={`open-${l.sheet_id}`}
                className={btnPrimary}
                onClick={() => navigate(url)}
                title="The new rows are at the bottom of the sheet"
              >
                Open {l.sheet_name}
              </button>
            ) : null;
          })}
        {landed &&
          run.landed.map((l) => (
            <button
              key={l.sheet_id}
              className={btn}
              disabled={busy !== null}
              onClick={() =>
                act('download', () =>
                  downloadBatch(run.id, l.sheet_id, `${l.sheet_name} - batch`)
                )
              }
              title="Only the rows this file added, in the sheet's columns"
            >
              <Download size={12} className="inline mr-1 -mt-0.5" />
              This batch (.xlsx)
            </button>
          ))}
        {landed && run.landed.length > 0 && (
          <button
            className={btn}
            disabled={busy !== null}
            onClick={() => act('undo', () => undoRun(run.id))}
            title="Take these rows back out. Only possible while nothing has changed the sheet since."
          >
            <Undo2 size={12} className="inline mr-1 -mt-0.5" />
            {busy === 'undo' ? 'Undoing…' : 'Undo'}
          </button>
        )}
        {(run.status === 'failed' || run.status === 'ready' || run.status === 'undone') && (
          <button
            className={btn}
            disabled={busy !== null}
            onClick={() => act('reprocess', () => reprocessRun(run.id))}
            title="Check this file again after changing the workflow's setup"
          >
            {busy === 'reprocess' ? 'Checking…' : 'Check again'}
          </button>
        )}
        {run.staging_project_id && run.staging_sheet_id && (
          <button className={btn} onClick={openStaged}>
            {(report.held ?? 0) > 0
              ? `See the incoming file (${n(report.held)} held)`
              : 'See the incoming file'}
          </button>
        )}
        {!(landed && run.landed.length > 0) && (
          <button
            className={`${btn} ml-auto`}
            disabled={busy !== null}
            onClick={() =>
              act('discard', async () => {
                await discardRun(run.id);
                onRemoved();
              })
            }
          >
            Discard
          </button>
        )}
      </div>
    </div>
  );
};

// ── Page ─────────────────────────────────────────────────────────────────────

export const WorkflowsPage = () => {
  const { workflowId } = useParams();
  const navigate = useNavigate();
  const projects = useProjectStore((s) => s.projects);
  const fetchProjects = useProjectStore((s) => s.fetchProjects);

  const [workflows, setWorkflows] = useState<Workflow[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [runs, setRuns] = useState<WorkflowRun[]>([]);
  const [creating, setCreating] = useState(false);
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState<Draft>(emptyDraft());
  const [saving, setSaving] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [dragOver, setDragOver] = useState(false);
  const fileRef = useRef<HTMLInputElement | null>(null);
  const [mailboxConfigured, setMailboxConfigured] = useState(false);
  const [summary, setSummary] = useState<WorkflowsSummary | null>(null);
  const [tab, setTab] = useState<'happened' | 'checks' | 'emails' | 'links'>('happened');
  const [landing, setLanding] = useState(false);

  const loadSummary = useCallback(() => {
    workflowsSummary().then(setSummary).catch(() => undefined);
  }, []);

  const sheets: SheetOption[] = useMemo(
    () =>
      projects.flatMap((p) =>
        p.sheets.map((s) => ({ id: s.id, label: `${p.name} / ${s.name}`, projectId: p.id }))
      ),
    [projects]
  );

  const selected = workflows.find((w) => w.id === workflowId) ?? null;

  const refresh = useCallback(async () => {
    try {
      setWorkflows(await listWorkflows());
    } catch (e) {
      setError(workflowError(e));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    refresh();
    loadSummary();
    fetchProjects();
    inboxStatus()
      .then((s) => setMailboxConfigured(s.configured))
      .catch(() => setMailboxConfigured(false));
  }, [refresh, fetchProjects, loadSummary]);

  const reloadRuns = () => {
    if (selected) listRuns(selected.id).then(setRuns).catch(() => undefined);
    refresh();
  };

  const selectedId = selected?.id;
  const selectedKind = selected?.kind;
  useEffect(() => {
    setRuns([]);
    setEditing(false);
    setError(null);
    setTab('happened');
    if (!selectedId || selectedKind !== 'pipeline') return;
    let live = true;
    listRuns(selectedId)
      .then((r) => live && setRuns(r))
      .catch((e) => live && setError(workflowError(e)));
    return () => {
      live = false;
    };
  }, [selectedId, selectedKind]);

  // Files arrive on their own (email, an upload link), so the page has to
  // look for them: without this a file that came in a minute ago stays
  // invisible until a manual reload, and "Nothing has arrived yet" is a lie.
  // Every 15 s, only while the tab is in front and nothing is being edited.
  useEffect(() => {
    if (creating || editing) return;
    const tick = () => {
      if (document.visibilityState !== 'visible') return;
      loadSummary();
      if (selectedId && selectedKind === 'pipeline') {
        listRuns(selectedId).then(setRuns).catch(() => undefined);
      }
    };
    const timer = setInterval(tick, 15000);
    document.addEventListener('visibilitychange', tick);
    return () => {
      clearInterval(timer);
      document.removeEventListener('visibilitychange', tick);
    };
  }, [selectedId, selectedKind, creating, editing, loadSummary]);

  const save = async () => {
    setSaving(true);
    setError(null);
    try {
      if (creating) {
        const w = await createPipeline(inputFrom(draft));
        setCreating(false);
        await refresh();
        navigate(`/workflows/${w.id}`);
      } else if (selected) {
        await updateWorkflow(selected.id, inputFrom(draft, selected));
        setEditing(false);
        await refresh();
      }
    } catch (e) {
      setError(workflowError(e));
    } finally {
      setSaving(false);
    }
  };

  const send = async (file: File | undefined) => {
    if (!file || !selected) return;
    setUploading(true);
    setError(null);
    try {
      const run = await startRun(selected.id, file);
      setRuns((prev) => [run, ...prev]);
      refresh(); // run_count
    } catch (e) {
      setError(workflowError(e));
    } finally {
      setUploading(false);
      if (fileRef.current) fileRef.current.value = '';
    }
  };

  const replaceRun = async (next: WorkflowRun) => {
    // The action's response has no staging project id or can_undo; re-read it.
    const full = await getRun(next.id).catch(() => next);
    setRuns((prev) => prev.map((r) => (r.id === full.id ? { ...r, ...full } : r)));
    refresh();
  };

  const remove = async (w: Workflow) => {
    if (!window.confirm(`Delete "${w.name}"? Rows it already added to sheets stay where they are.`))
      return;
    try {
      await deleteWorkflow(w.id);
      if (w.id === workflowId) navigate('/workflows');
      await refresh();
    } catch (e) {
      setError(workflowError(e));
    }
  };

  const targetSheet = (w: Workflow) => sheets.find((s) => s.id === w.targets[0]?.sheet_id);

  const sourceLine = (w: Workflow) => {
    const parts = ['Files you drop in'];
    if (w.email_enabled && w.allowed_senders.length)
      parts.unshift(`Email from ${w.allowed_senders.join(', ')}`);
    return parts.join(' · ');
  };

  const when = (iso: string | null) =>
    iso
      ? new Date(`${iso}Z`).toLocaleString(undefined, {
          day: 'numeric',
          month: 'short',
          hour: '2-digit',
          minute: '2-digit',
        })
      : '';

  const startNew = () => {
    setDraft(emptyDraft());
    setCreating(true);
    setEditing(false);
    setError(null);
    navigate('/workflows');
  };

  // The builder's "or set it up with a form" link lands here.
  useEffect(() => {
    if (new URLSearchParams(window.location.search).get('form') === '1') startNew();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const pipelines = workflows.filter((w) => w.kind === 'pipeline');
  const replays = workflows.filter((w) => w.kind === 'replay');
  // Waiting = nothing added yet, or some rows added and others still held.
  const waitingRun = runs.find((r) => r.status === 'ready' || r.status === 'needs_review');

  const landWaiting = async () => {
    if (!waitingRun) return;
    setLanding(true);
    setError(null);
    try {
      await replaceRun(await landRun(waitingRun.id));
      loadSummary();
    } catch (e) {
      setError(workflowError(e));
    } finally {
      setLanding(false);
    }
  };

  const errorBox = error && (
    <div className="text-[12.5px] text-accent-red-text bg-accent-red-bg rounded-lg px-3 py-2 mb-4">
      {error}
    </div>
  );

  return (
    <div className="flex-1 min-w-0 overflow-y-auto">
      <div className="px-9 py-7 max-w-[1680px]">
        {/* ── New workflow ─────────────────────────────────────────────── */}
        {creating ? (
          <>
            <div className="text-[12.5px] text-text-muted mb-1">
              <button onClick={() => setCreating(false)} className="hover:text-text-primary">
                Workflows
              </button>
              <span className="mx-1.5">›</span>
              <span className="text-text-secondary">New workflow</span>
            </div>
            <h1 className="text-[26px] font-semibold text-text-primary">New workflow</h1>
            <p className="text-[13.5px] text-text-secondary mt-1 mb-6">
              A workflow takes files as they arrive, checks them, and adds the good rows to a sheet
              in that sheet's columns.
            </p>
            {errorBox}
            <div className="bg-white border border-border rounded-xl p-6">
              <SetupForm
                draft={draft}
                setDraft={setDraft}
                sheets={sheets}
                stepCount={0}
                mailboxConfigured={mailboxConfigured}
              />
              <div className="flex gap-2 mt-6">
                <button
                  className={btnPrimary}
                  disabled={saving || !draft.name.trim() || !draft.targetSheetId}
                  onClick={save}
                >
                  {saving ? 'Creating…' : 'Create workflow'}
                </button>
                <button className={btn} onClick={() => setCreating(false)}>
                  Cancel
                </button>
              </div>
            </div>
          </>
        ) : !selected ? (
          /* ── Overview ─────────────────────────────────────────────────── */
          <>
            <div className="text-[12.5px] text-text-muted mb-1">Workflows › Overview</div>
            <div className="flex items-end gap-4">
              <div className="flex-1">
                <h1 className="text-[26px] font-semibold text-text-primary leading-tight">Workflows</h1>
                <p className="text-[13.5px] text-text-secondary mt-1">
                  Your recurring data jobs — files come in, checked rows land in your sheets.
                  Anything wrong is held back and explained.
                </p>
              </div>
              <button
                onClick={() => navigate('/workflows/new')}
                className="flex items-center gap-1.5 h-10 px-4 rounded-lg bg-brand text-white text-[13px] font-medium hover:bg-brand-hover"
              >
                <Plus size={16} /> New workflow
              </button>
            </div>

            <div className="mt-5">{errorBox}</div>

            {summary && summary.waiting > 0 && (
              <div className="bg-brand-light border border-brand/20 rounded-xl px-4 py-3 text-[13px] text-brand-text flex items-center gap-2">
                <span className="w-2 h-2 rounded-full bg-brand" />
                {summary.waiting} file{summary.waiting === 1 ? ' is' : 's are'} waiting for you —
                nothing from {summary.waiting === 1 ? 'it' : 'them'} has been added yet.
                <button
                  onClick={() =>
                    document.getElementById('waiting')?.scrollIntoView({ behavior: 'smooth' })
                  }
                  className="font-medium underline"
                >
                  Review now →
                </button>
              </div>
            )}

            {/* Numbers for the last 7 days */}
            {summary && (
              <div className="mt-4 grid grid-cols-2 md:grid-cols-4 gap-4">
                {[
                  { label: 'Files received', value: summary.week.files, sub: 'last 7 days', dot: 'bg-text-muted' },
                  { label: 'Rows added', value: summary.week.rows_added, sub: 'into your sheets', dot: 'bg-accent-green' },
                  { label: 'Rows held back', value: summary.week.rows_held, sub: 'none added silently', dot: 'bg-accent-amber-text', tone: 'text-accent-amber-text' },
                  { label: 'Duplicates skipped', value: summary.week.duplicates, sub: 'already in the sheet', dot: 'bg-text-muted' },
                ].map((c) => (
                  <div key={c.label} className="bg-white border border-border rounded-xl px-5 py-4">
                    <div className="flex items-center justify-between text-[12.5px] text-text-secondary">
                      {c.label}
                      <span className={`w-2 h-2 rounded-full ${c.dot}`} />
                    </div>
                    <div className={`text-[28px] font-semibold mt-1 ${c.tone ?? 'text-text-primary'}`}>
                      {n(c.value)}
                    </div>
                    <div className="text-[12px] text-text-muted">{c.sub}</div>
                  </div>
                ))}
              </div>
            )}

            {/* Waiting for you */}
            {summary && summary.waiting_runs.length > 0 && (
              <div id="waiting" className="mt-6 bg-white border border-border rounded-xl overflow-hidden">
                <div className="px-5 py-3.5 border-b border-border">
                  <div className="text-[14px] font-semibold text-text-primary">Waiting for you</div>
                  <div className="text-[12px] text-text-muted">Nothing below has changed your sheets yet</div>
                </div>
                {summary.waiting_runs.map((r) => (
                  <div key={r.id} className="flex items-center gap-4 px-5 py-3.5 border-t border-border first:border-t-0">
                    <span
                      className={`text-[11px] font-medium rounded-full px-2.5 py-1 ${
                        r.held ? 'bg-accent-amber-bg text-accent-amber-text' : 'bg-brand-light text-brand-text'
                      }`}
                    >
                      {r.held ? 'Held' : 'Ready'}
                    </span>
                    <div className="flex-1 min-w-0">
                      <div className="text-[13px] font-medium text-text-primary truncate">
                        {r.workflow_name} · {r.source_filename}
                      </div>
                      <div className="text-[12px] text-text-secondary">
                        {rowsN(r.landing)} ready to add
                        {r.duplicates ? ` · ${n(r.duplicates)} already there` : ''}
                        {r.held ? ` · ${n(r.held)} held back` : ''} · {r.from_email ? 'by email' : 'dropped in'},{' '}
                        {when(r.created_at)}
                      </div>
                    </div>
                    <button className={btn} onClick={() => navigate(`/workflows/${r.workflow_id}/runs/${r.id}`)}>
                      Review
                    </button>
                  </div>
                ))}
              </div>
            )}

            {/* All workflows */}
            <div className="mt-6 bg-white border border-border rounded-xl overflow-hidden">
              <div className="grid grid-cols-[minmax(0,1fr)_200px_240px_70px_36px] gap-4 px-5 py-2.5 bg-primary text-[11px] font-semibold tracking-[0.04em] text-text-muted uppercase">
                <span>Workflow</span>
                <span>Fills</span>
                <span>Last run</span>
                <span className="text-right">Runs</span>
                <span />
              </div>
              {loading ? (
                <div className="px-5 py-6 text-[13px] text-text-muted">Loading…</div>
              ) : pipelines.length === 0 ? (
                <div className="px-6 py-12 text-center">
                  <WorkflowIcon size={26} className="mx-auto text-text-muted" />
                  <div className="text-[15px] font-medium text-text-primary mt-3">No workflows yet</div>
                  <div className="text-[13px] text-text-secondary mt-1">
                    Create one to have files checked and added to a sheet as they arrive.
                  </div>
                  <button onClick={() => navigate('/workflows/new')} className={`${btnPrimary} mt-4`}>
                    New workflow
                  </button>
                </div>
              ) : (
                pipelines.map((w) => {
                  const last = summary?.per_workflow[w.id]?.last_run;
                  const st = last ? STATUS[last.status] ?? STATUS.staged : null;
                  return (
                    <div
                      key={w.id}
                      onClick={() => navigate(`/workflows/${w.id}`)}
                      className="group grid grid-cols-[minmax(0,1fr)_200px_240px_70px_36px] gap-4 items-center px-5 py-3.5 border-t border-border first:border-t-0 cursor-pointer hover:bg-primary/60"
                    >
                      <div className="min-w-0">
                        <div className="text-[13.5px] font-medium text-text-primary group-hover:text-brand truncate">
                          {w.name}
                        </div>
                        <div className="text-[12px] text-text-muted truncate">
                          {sourceLine(w)} · {w.rules.length} rule{w.rules.length === 1 ? '' : 's'}
                        </div>
                      </div>
                      <div className="min-w-0">
                        <span className="inline-block max-w-full truncate text-[12px] bg-primary border border-border rounded-md px-2 py-0.5 text-text-secondary">
                          {targetSheet(w)?.label.split(' / ').pop() ?? 'missing sheet'}
                        </span>
                      </div>
                      <div className="min-w-0">
                        {last && st ? (
                          <>
                            <span className={`text-[11px] font-medium rounded-full px-2.5 py-0.5 ${st.cls}`}>
                              {st.label}
                            </span>
                            <div className="text-[12px] text-text-muted mt-1 truncate">
                              {when(last.created_at)}
                              {last.status === 'ready' && ` · ${rowsN(last.landing)} to add`}
                              {(last.status === 'landed' || last.status === 'needs_review') &&
                                ` · ${n(last.added)} added`}
                              {last.held ? ` · ${n(last.held)} held` : ''}
                            </div>
                          </>
                        ) : (
                          <span className="text-[12px] text-text-muted">Nothing received yet</span>
                        )}
                      </div>
                      <div className="text-[13px] text-text-secondary text-right">{n(w.run_count)}</div>
                      <button
                        onClick={(e) => {
                          e.stopPropagation();
                          remove(w);
                        }}
                        className="opacity-0 group-hover:opacity-100 p-1.5 rounded-md text-text-muted hover:text-accent-red-text hover:bg-accent-red-bg"
                        title="Delete workflow"
                      >
                        <Trash2 size={14} />
                      </button>
                    </div>
                  );
                })
              )}
            </div>

            {summary && <OverviewExtras summary={summary} />}

            {replays.length > 0 && (
              <div className="mt-6">
                <div className="text-[13px] font-semibold text-text-primary">Saved cleaning steps</div>
                <div className="text-[12px] text-text-muted mb-2">
                  Run these from a sheet's Workflows button.
                </div>
                <div className="flex flex-wrap gap-2">
                  {replays.map((w) => (
                    <button
                      key={w.id}
                      onClick={() => navigate(`/workflows/${w.id}`)}
                      className="flex items-center gap-1.5 text-[12.5px] bg-white border border-border rounded-lg px-3 py-1.5 text-text-secondary hover:border-brand"
                    >
                      <Repeat size={13} /> {w.name} · {w.step_count} step{w.step_count === 1 ? '' : 's'}
                    </button>
                  ))}
                </div>
              </div>
            )}
          </>
        ) : selected.kind === 'replay' ? (
          /* ── A saved set of steps ─────────────────────────────────────── */
          <>
            <div className="text-[12.5px] text-text-muted mb-1">
              <button onClick={() => navigate('/workflows')} className="hover:text-text-primary">
                Workflows
              </button>
              <span className="mx-1.5">›</span>
              <span className="text-text-secondary">{selected.name}</span>
            </div>
            <h1 className="text-[26px] font-semibold text-text-primary">{selected.name}</h1>
            <p className="text-[13.5px] text-text-secondary mt-1 mb-5">
              A saved set of cleaning steps
              {selected.source_sheet_name ? `, from ${selected.source_sheet_name}` : ''}. To run it,
              open a sheet and use its Workflows button.
            </p>
            <div className="bg-white border border-border rounded-xl overflow-hidden">
              {selected.steps.map((s, i) => (
                <div key={i} className="px-5 py-3 border-t border-border first:border-t-0">
                  <div className="text-[13px] text-text-primary">
                    {i + 1}. {s.purpose}
                  </div>
                  <code className="block text-[11px] text-text-muted mt-1 truncate">{s.sql}</code>
                </div>
              ))}
            </div>
          </>
        ) : (
          /* ── A workflow's home ────────────────────────────────────────── */
          <>
            <div className="text-[12.5px] text-text-muted mb-1">
              <button onClick={() => navigate('/workflows')} className="hover:text-text-primary">
                Workflows
              </button>
              <span className="mx-1.5">›</span>
              <span className="text-text-secondary">{selected.name}</span>
            </div>
            <div className="flex items-center gap-3">
              <h1 className="text-[26px] font-semibold text-text-primary truncate">{selected.name}</h1>
              {selected.email_enabled && (
                <span className="text-[11px] font-medium bg-accent-green-light text-accent-green-text rounded-full px-2.5 py-1">
                  Receives email
                </span>
              )}
              <div className="flex-1" />
              <button
                className={btn}
                onClick={() => {
                  setDraft(draftFrom(selected));
                  setEditing(!editing);
                }}
              >
                {editing ? 'Close setup' : 'Edit setup'}
              </button>
              <button
                onClick={() => remove(selected)}
                className="p-2 rounded-md text-text-muted hover:text-accent-red-text hover:bg-accent-red-bg"
                title="Delete workflow"
              >
                <Trash2 size={15} />
              </button>
            </div>

            {/* How the email router describes this workflow. Shown so a file
                that went to the wrong place can be traced to a wrong card. */}
            {selected.card && (
              <div className="mt-2 text-[12.5px] text-text-secondary max-w-[980px]">
                <span className="text-text-muted">What the AI thinks this workflow takes: </span>
                {selected.card}
              </div>
            )}

            {/* 1 · 2 · 3 */}
            <div className="mt-5 grid grid-cols-1 md:grid-cols-3 gap-3">
              {[
                {
                  icon: selected.email_enabled ? Mail : Upload,
                  title: selected.email_enabled ? 'Files arrive by email' : 'You drop in a file',
                  sub: selected.email_enabled && selected.allowed_senders.length
                    ? `from ${selected.allowed_senders.join(', ')} — or drop one in`
                    : 'Excel, CSV, PDF or a photo',
                },
                {
                  icon: ShieldCheck,
                  title: 'SheetAI checks it',
                  sub: `${selected.rules.length} rule${selected.rules.length === 1 ? '' : 's'}${
                    selected.targets[0]?.dedupe_key.length
                      ? ` · duplicates on ${selected.targets[0].dedupe_key.join(' + ')}`
                      : ''
                  } · anything wrong is held back`,
                },
                {
                  icon: FileSpreadsheet,
                  title: selected.auto_land
                    ? `It goes into ${targetSheet(selected)?.label.split(' / ').pop() ?? 'the sheet'}`
                    : `You approve, it goes into ${targetSheet(selected)?.label.split(' / ').pop() ?? 'the sheet'}`,
                  sub: targetSheet(selected) ? 'Open the sheet' : 'This sheet no longer exists',
                  link: targetSheet(selected)
                    ? `/projects/${targetSheet(selected)!.projectId}/sheets/${targetSheet(selected)!.id}`
                    : undefined,
                },
              ].map((s, i) => (
                <div key={i} className="flex items-start gap-3 bg-white border border-border rounded-xl px-4 py-3.5">
                  <span className="w-7 h-7 rounded-full bg-brand-light text-brand-text text-[12px] font-semibold flex items-center justify-center shrink-0">
                    {i + 1}
                  </span>
                  <div className="min-w-0">
                    <div className="flex items-center gap-1.5 text-[13px] font-medium text-text-primary">
                      <s.icon size={14} className="text-text-muted" /> {s.title}
                    </div>
                    {s.link ? (
                      <button onClick={() => navigate(s.link!)} className="text-[12px] text-brand hover:underline">
                        {s.sub} →
                      </button>
                    ) : (
                      <div className="text-[12px] text-text-muted truncate">{s.sub}</div>
                    )}
                  </div>
                </div>
              ))}
            </div>

            <div className="mt-5">{errorBox}</div>

            {editing ? (
              <div className="bg-white border border-border rounded-xl p-6">
                <SetupForm
                  draft={draft}
                  setDraft={setDraft}
                  sheets={sheets}
                  stepCount={selected.step_count}
                  incomingColumns={runs[0]?.report?.incoming_columns}
                  sampleSheetId={runs[0]?.staging_sheet_id}
                  emailAddress={selected.email_address}
                  mailboxConfigured={mailboxConfigured}
                />
                <div className="flex gap-2 mt-5">
                  <button
                    className={btnPrimary}
                    disabled={saving || !draft.name.trim() || !draft.targetSheetId}
                    onClick={save}
                  >
                    {saving ? 'Saving…' : 'Save setup'}
                  </button>
                  <button className={btn} onClick={() => setEditing(false)}>
                    Cancel
                  </button>
                </div>
              </div>
            ) : (
              <>
                {/* The one thing waiting, front and centre */}
                {waitingRun && (() => {
                  const t = waitingRun.report?.targets?.[0];
                  const failing = (waitingRun.report?.rules ?? []).filter((r) => r.failing > 0);
                  return (
                    <div className="bg-accent-amber-bg/50 border border-accent-amber-text/30 rounded-xl px-6 py-5">
                      <div className="flex items-start gap-3">
                        <div className="flex-1">
                          <div className="text-[18px] font-semibold text-text-primary">
                            {t && t.landing > 0
                              ? `${rowsN(t.landing)} ready to add to ${t.sheet_name}`
                              : 'Nothing in this file can be added yet'}
                          </div>
                          <div className="text-[12px] text-text-muted mt-0.5">
                            {waitingRun.source_filename} · arrived {when(waitingRun.created_at)}
                          </div>
                        </div>
                      </div>
                      <ul className="mt-3 space-y-1.5 text-[13.5px] text-text-primary">
                        {t && t.landing > 0 && (
                          <li className="flex items-center gap-2">
                            <span className="w-2 h-2 rounded-full bg-accent-green" />
                            {rowsN(t.landing)} look{t.landing === 1 ? 's' : ''} good
                          </li>
                        )}
                        {t && t.duplicates > 0 && (
                          <li className="flex items-center gap-2">
                            <span className="w-2 h-2 rounded-full bg-text-muted" />
                            {rowsN(t.duplicates)} already in {t.sheet_name} — skipped
                          </li>
                        )}
                        {failing.map((r) => (
                          <li key={r.name} className="flex items-center gap-2">
                            <span className="w-2 h-2 rounded-full bg-accent-amber-text" />
                            {rowsN(r.failing)} {r.severity === 'warn' ? 'flagged' : 'held back'} — {r.name}
                          </li>
                        ))}
                      </ul>
                      <div className="flex items-center gap-2 mt-4">
                        <button
                          className="h-10 px-4 rounded-lg bg-brand text-white text-[13px] font-medium hover:bg-brand-hover disabled:opacity-40"
                          disabled={landing || !t || t.landing === 0}
                          onClick={landWaiting}
                        >
                          {landing ? 'Adding…' : `Add ${rowsN(t?.landing)} to ${t?.sheet_name ?? 'the sheet'}`}
                        </button>
                        <button
                          className="h-10 px-4 rounded-lg border border-border bg-white text-[13px] text-text-secondary hover:bg-hover"
                          onClick={() => navigate(`/workflows/${waitingRun.workflow_id}/runs/${waitingRun.id}`)}
                        >
                          Look at them first
                        </button>
                        <span className="text-[12px] text-text-muted ml-1">Nothing is added until you click.</span>
                      </div>
                    </div>
                  );
                })()}

                {/* Drop zone */}
                <div
                  onDragOver={(e) => {
                    e.preventDefault();
                    setDragOver(true);
                  }}
                  onDragLeave={() => setDragOver(false)}
                  onDrop={(e) => {
                    e.preventDefault();
                    setDragOver(false);
                    send(e.dataTransfer.files?.[0]);
                  }}
                  onClick={() => !uploading && fileRef.current?.click()}
                  className={`mt-4 flex items-center gap-3 border border-dashed rounded-xl px-5 py-4 cursor-pointer transition-colors ${
                    dragOver ? 'border-brand bg-brand-light' : 'border-border-input bg-white hover:bg-primary'
                  }`}
                >
                  <Upload size={17} className="text-text-muted" />
                  <span className="text-[13px] text-text-secondary">
                    {uploading ? (
                      'Reading the file… a PDF takes about 20 seconds.'
                    ) : (
                      <>
                        Have a file yourself? Drop it here, or <span className="text-brand underline">choose one</span>.
                        <span className="text-text-muted">
                          {' '}
                          .csv, .xlsx, .pdf or a photo ·{' '}
                          {selected.auto_land ? 'rows are added straight away' : 'nothing is added until you confirm'}
                        </span>
                      </>
                    )}
                  </span>
                  <input
                    ref={fileRef}
                    type="file"
                    accept=".csv,.xlsx,.xls,.pdf,.png,.jpg,.jpeg,.webp"
                    className="hidden"
                    onChange={(e) => send(e.target.files?.[0])}
                  />
                </div>

                {/* Tabs */}
                <div className="mt-6 flex gap-6 border-b border-border">
                  {[
                    { id: 'happened' as const, label: 'What happened', count: runs.length },
                    { id: 'checks' as const, label: 'What it checks', count: selected.rules.length },
                    ...(selected.email_enabled ? [{ id: 'emails' as const, label: 'Emails', count: undefined }] : []),
                    { id: 'links' as const, label: 'Upload links', count: undefined },
                  ].map((t) => (
                    <button
                      key={t.id}
                      onClick={() => setTab(t.id)}
                      className={`pb-2.5 -mb-px text-[13.5px] font-medium border-b-2 ${
                        tab === t.id
                          ? 'border-brand text-text-primary'
                          : 'border-transparent text-text-muted hover:text-text-primary'
                      }`}
                    >
                      {t.label}
                      {t.count !== undefined && t.count > 0 && (
                        <span className="ml-1.5 text-[11px] text-text-muted">{t.count}</span>
                      )}
                    </button>
                  ))}
                </div>

                <div className="mt-4">
                  {tab === 'happened' &&
                    (runs.length === 0 ? (
                      <div className="text-[13px] text-text-muted py-6">
                        Nothing has arrived yet. Files sent to this workflow will show here.
                      </div>
                    ) : (
                      <div className="flex flex-col gap-3">
                        {runs.map((r) => (
                          <div key={r.id} id={`run-${r.id}`}>
                            <RunCard
                              run={r}
                              onChanged={(next) => {
                                replaceRun(next);
                                loadSummary();
                              }}
                              sheetUrl={(id) => {
                                const sheet = sheets.find((x) => x.id === id);
                                return sheet ? `/projects/${sheet.projectId}/sheets/${id}` : null;
                              }}
                              onRemoved={() => setRuns((prev) => prev.filter((x) => x.id !== r.id))}
                            />
                          </div>
                        ))}
                      </div>
                    ))}

                  {tab === 'checks' && (
                    <div className="bg-white border border-border rounded-xl overflow-hidden">
                      {selected.targets[0]?.dedupe_key.length ? (
                        <div className="px-5 py-3.5 border-b border-border">
                          <div className="text-[13.5px] text-text-primary">
                            Skip a row if its {selected.targets[0].dedupe_key.join(' + ')} is already in{' '}
                            {targetSheet(selected)?.label.split(' / ').pop() ?? 'the sheet'}, or appears twice in one file
                          </div>
                          <div className="text-[12px] text-text-muted">Duplicate check</div>
                        </div>
                      ) : null}
                      {selected.rules.length === 0 && !selected.targets[0]?.dedupe_key.length ? (
                        <div className="px-5 py-6 text-[13px] text-text-muted">
                          No checks yet. Add them in Edit setup — describe each in plain English.
                        </div>
                      ) : (
                        selected.rules.map((r) => {
                          const last = runs[0]?.report?.rules?.find((x) => x.name === r.name);
                          return (
                            <div key={r.id ?? r.name} className="px-5 py-3.5 border-t border-border first:border-t-0 flex items-start gap-4">
                              <div className="flex-1 min-w-0">
                                <div className="text-[13.5px] text-text-primary">{r.text || r.name}</div>
                                <code className="block text-[11px] text-text-muted mt-1 truncate">{r.predicate_sql}</code>
                              </div>
                              <span className="text-[11px] text-text-muted whitespace-nowrap">
                                {r.severity === 'warn' ? 'Only reports' : 'Holds the row'}
                              </span>
                              {last && (
                                <span
                                  className={`text-[11px] font-medium rounded-full px-2.5 py-0.5 whitespace-nowrap ${
                                    last.failing
                                      ? 'bg-accent-amber-bg text-accent-amber-text'
                                      : 'bg-accent-green-light text-accent-green-text'
                                  }`}
                                  title="On the most recent file"
                                >
                                  {last.failing ? `Held ${n(last.failing)} last time` : 'Passed last time'}
                                </span>
                              )}
                            </div>
                          );
                        })
                      )}
                    </div>
                  )}

                  {tab === 'links' && <LinksPanel workflowId={selected.id} />}

                  {tab === 'emails' && selected.email_enabled && (
                    <InboxPanel
                      workflow={selected}
                      runs={runs}
                      configured={mailboxConfigured}
                      onRunsChanged={() => {
                        reloadRuns();
                        loadSummary();
                      }}
                    />
                  )}
                </div>
              </>
            )}
          </>
        )}
      </div>
    </div>
  );
};
