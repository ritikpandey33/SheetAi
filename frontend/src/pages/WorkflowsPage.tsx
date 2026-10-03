/**
 * WorkflowsPage — send a file to a workflow and watch it land.
 *
 * A pipeline workflow has a target sheet, a column mapping, rules and a
 * duplicate key. Dropping a file on it does NOT change the target: the server
 * stages the file, replays the cleaning steps, checks the rules and reports
 * measured counts. Landing is a second, explicit click (unless the workflow is
 * set to land on its own) — the same two-step shape as every other write here.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { Download, Plus, Repeat, Trash2, Undo2, Upload, Workflow as WorkflowIcon } from 'lucide-react';
import { useProjectStore } from '../stores/projectStore';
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
  type InboundMessage,
  type PipelineInput,
  type Workflow,
  type WorkflowRule,
  type WorkflowRun,
} from '../services/workflows';

const btn =
  'text-[12.5px] px-3 py-1.5 rounded-md border border-border text-text-secondary hover:bg-hover disabled:opacity-40';
const btnPrimary =
  'text-[12.5px] px-3 py-1.5 rounded-md bg-text-primary text-white hover:opacity-90 disabled:opacity-40';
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
        <select
          className={input}
          value={draft.targetSheetId}
          onChange={(e) =>
            setDraft({ ...draft, targetSheetId: e.target.value, mapping: {}, dedupeKey: [] })
          }
        >
          <option value="">Choose a sheet…</option>
          {sheets.map((s) => (
            <option key={s.id} value={s.id}>
              {s.label}
            </option>
          ))}
        </select>
        <span className="text-[11px] text-text-muted">
          Incoming rows are added to this sheet, in its columns.
        </span>
      </label>

      <div className="-mt-3 flex flex-wrap items-center gap-2">
        <span className="text-[12px] text-text-secondary">or</span>
        <button
          type="button"
          className={btn}
          disabled={uploading}
          onClick={() => templateRef.current?.click()}
        >
          <Upload size={12} className="inline mr-1 -mt-0.5" />
          {uploading ? 'Uploading…' : 'Upload a template or sheet'}
        </button>
        {projects.length > 1 && (
          <label className="flex items-center gap-1 text-[11.5px] text-text-secondary">
            into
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
          A .csv, .xlsx or .xls. A file with only a header row works: it becomes an empty sheet
          with those columns. A workbook's first tab is used.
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
        <span className="text-[13px] font-medium text-text-primary truncate flex-1">
          {run.source_filename ?? 'file'}
        </span>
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
    fetchProjects();
    inboxStatus()
      .then((s) => setMailboxConfigured(s.configured))
      .catch(() => setMailboxConfigured(false));
  }, [refresh, fetchProjects]);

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
    if (!selectedId || selectedKind !== 'pipeline') return;
    let live = true;
    listRuns(selectedId)
      .then((r) => live && setRuns(r))
      .catch((e) => live && setError(workflowError(e)));
    return () => {
      live = false;
    };
  }, [selectedId, selectedKind]);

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

  const targetLabel = (w: Workflow) =>
    sheets.find((s) => s.id === w.targets[0]?.sheet_id)?.label ?? 'a sheet that no longer exists';

  return (
    <div className="flex flex-1 min-h-0 bg-white">
      {/* List */}
      <div className="w-[280px] shrink-0 border-r border-border bg-primary flex flex-col">
        <div className="flex items-center px-4 py-3 border-b border-border">
          <h1 className="text-[14px] font-medium text-text-primary flex-1">Workflows</h1>
          <button
            className="flex items-center gap-1 text-[12px] text-text-secondary hover:text-text-primary"
            onClick={() => {
              setDraft(emptyDraft());
              setCreating(true);
              setEditing(false);
              setError(null);
              navigate('/workflows');
            }}
          >
            <Plus size={13} /> New
          </button>
        </div>
        <div className="flex-1 overflow-y-auto p-2 flex flex-col gap-0.5">
          {loading ? (
            <div className="text-[12px] text-text-muted px-2 py-2">Loading…</div>
          ) : workflows.length === 0 ? (
            <div className="text-[12px] text-text-muted px-2 py-2">No workflows yet.</div>
          ) : (
            workflows.map((w) => (
              <div
                key={w.id}
                onClick={() => {
                  setCreating(false);
                  navigate(`/workflows/${w.id}`);
                }}
                className={`group flex items-center gap-2 px-2 py-1.5 rounded-[7px] cursor-pointer ${
                  w.id === workflowId && !creating ? 'bg-active' : 'hover:bg-hover'
                }`}
              >
                {w.kind === 'pipeline' ? (
                  <WorkflowIcon size={13} className="text-text-muted shrink-0" />
                ) : (
                  <Repeat size={13} className="text-text-muted shrink-0" />
                )}
                <div className="flex-1 min-w-0">
                  <div className="text-[12.5px] text-text-primary truncate">{w.name}</div>
                  <div className="text-[10.5px] text-text-muted truncate">
                    {w.kind === 'pipeline' ? 'Takes files in' : 'Replays steps on a sheet'}
                    {w.run_count > 0 && ` · run ${w.run_count}x`}
                  </div>
                </div>
                <button
                  className="opacity-0 group-hover:opacity-100 text-text-muted hover:text-red-500 p-1"
                  title="Delete workflow"
                  onClick={(e) => {
                    e.stopPropagation();
                    remove(w);
                  }}
                >
                  <Trash2 size={12} />
                </button>
              </div>
            ))
          )}
        </div>
      </div>

      {/* Detail */}
      <div className="flex-1 min-w-0 overflow-y-auto">
        <div className="max-w-3xl mx-auto px-6 py-8">
          {error && (
            <div className="text-[12px] text-red-700 bg-red-50 border border-red-200 rounded-md px-3 py-2 mb-4">
              {error}
            </div>
          )}

          {creating ? (
            <>
              <h2 className="text-[16px] font-medium text-text-primary mb-1">New workflow</h2>
              <p className="text-[12px] text-text-muted mb-5">
                A workflow takes a file, cleans and checks it, and adds its rows to a sheet in
                that sheet's columns.
              </p>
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
            </>
          ) : !selected ? (
            <div className="text-[13px] text-text-muted">
              {workflows.length
                ? 'Pick a workflow on the left, or create a new one.'
                : 'Create a workflow to send files into a sheet.'}
            </div>
          ) : selected.kind === 'replay' ? (
            <>
              <h2 className="text-[16px] font-medium text-text-primary">{selected.name}</h2>
              <p className="text-[12px] text-text-muted mt-1 mb-4">
                A saved set of cleaning steps
                {selected.source_sheet_name ? `, from ${selected.source_sheet_name}` : ''}. To run
                it, open a sheet and use its Workflows button.
              </p>
              <div className="flex flex-col gap-1">
                {selected.steps.map((s, i) => (
                  <div key={i} className="border border-border rounded-md px-3 py-2">
                    <div className="text-[12px] text-text-primary">
                      {i + 1}. {s.purpose}
                    </div>
                    <code className="block text-[10.5px] text-text-muted mt-1 truncate">{s.sql}</code>
                  </div>
                ))}
              </div>
            </>
          ) : (
            <>
              <div className="flex items-start gap-3">
                <div className="flex-1 min-w-0">
                  <h2 className="text-[16px] font-medium text-text-primary truncate">
                    {selected.name}
                  </h2>
                  <p className="text-[12px] text-text-muted mt-1">
                    Fills <span className="text-text-secondary">{targetLabel(selected)}</span>
                    {` · ${selected.step_count} cleaning step(s) · ${selected.rules.length} rule(s)`}
                    {selected.targets[0]?.dedupe_key.length
                      ? ` · duplicates checked on ${selected.targets[0].dedupe_key.join(' + ')}`
                      : ' · no duplicate check'}
                    {selected.auto_land ? ' · adds rows without asking' : ''}
                    {selected.email_enabled ? ' · receives email' : ''}
                  </p>
                </div>
                <button
                  className={btn}
                  onClick={() => {
                    setDraft(draftFrom(selected));
                    setEditing(!editing);
                  }}
                >
                  {editing ? 'Close setup' : 'Edit setup'}
                </button>
              </div>

              {editing ? (
                <div className="mt-5 border border-border rounded-xl px-4 py-4">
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
                    className={`mt-5 border border-dashed rounded-xl px-4 py-7 text-center cursor-pointer transition-colors ${
                      dragOver ? 'border-accent-green bg-accent-green-light' : 'border-border hover:bg-primary'
                    }`}
                  >
                    <Upload size={16} className="mx-auto text-text-muted" />
                    <div className="text-[12.5px] text-text-primary mt-2">
                      {uploading ? 'Reading the file…' : 'Drop a file here, or click to choose one'}
                    </div>
                    <div className="text-[11px] text-text-muted mt-0.5">
                      .csv, .xlsx, .xls, .pdf or an image. A PDF takes around 20 seconds.{' '}
                      {selected.auto_land
                        ? 'Its rows are added to the sheet straight away.'
                        : 'Nothing is added to the sheet until you confirm.'}
                    </div>
                    <input
                      ref={fileRef}
                      type="file"
                      accept=".csv,.xlsx,.xls,.pdf,.png,.jpg,.jpeg,.webp"
                      className="hidden"
                      onChange={(e) => send(e.target.files?.[0])}
                    />
                  </div>

                  {selected.email_enabled && (
                    <InboxPanel
                      workflow={selected}
                      runs={runs}
                      configured={mailboxConfigured}
                      onRunsChanged={reloadRuns}
                    />
                  )}

                  <h3 className="text-[12px] text-text-secondary mt-7 mb-2">Files sent to this workflow</h3>
                  {runs.length === 0 ? (
                    <div className="text-[12px] text-text-muted">None yet.</div>
                  ) : (
                    <div className="flex flex-col gap-2">
                      {runs.map((r) => (
                        <RunCard
                          key={r.id}
                          run={r}
                          onChanged={replaceRun}
                          sheetUrl={(id) => {
                            const sheet = sheets.find((x) => x.id === id);
                            return sheet ? `/projects/${sheet.projectId}/sheets/${id}` : null;
                          }}
                          onRemoved={() => setRuns((prev) => prev.filter((x) => x.id !== r.id))}
                        />
                      ))}
                    </div>
                  )}
                </>
              )}
            </>
          )}
        </div>
      </div>
    </div>
  );
};
