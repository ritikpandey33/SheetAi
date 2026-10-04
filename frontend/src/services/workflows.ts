import api from './api';

export interface WorkflowStep {
  sql: string;
  purpose: string;
  columns: string[];
}

/** A check every incoming row must pass. `predicate_sql` is what runs; `text`
 *  is the user's own wording, kept so the rule stays readable. */
export interface WorkflowRule {
  id?: string;
  name: string;
  text?: string;
  predicate_sql: string;
  severity: 'block' | 'warn';
  /** Only right after the rule was written: how it did on real rows. Not saved. */
  sample_check?: { sheet: string; failing: number; rows: number } | null;
}

export interface WorkflowTarget {
  sheet_id: string;
  /** target column -> SQL over the incoming file (`s."Their Column"`). Columns
   *  left out are matched by name. */
  mapping: Record<string, string>;
  route_where?: string;
  dedupe_key: string[];
}

export interface Workflow {
  id: string;
  name: string;
  description: string | null;
  steps: WorkflowStep[];
  step_count: number;
  columns_required: string[];
  source_sheet_name: string | null;
  run_count: number;
  created_at: string | null;
  /** 'replay' = steps run on a sheet you pick. 'pipeline' = a file is sent to
   *  the workflow and lands in its target. */
  kind: 'replay' | 'pipeline';
  rules: WorkflowRule[];
  targets: WorkflowTarget[];
  auto_land: boolean;
  /** What the user told the workflow about the documents it receives. */
  instructions: string;
  /** What the email router believes this workflow takes — written by the AI
   *  the first time an email is routed to it. Null until then. */
  card?: string | null;
  email_enabled: boolean;
  allowed_senders: string[];
  /** Optional extra address for this workflow (`mailbox+tag@`); null when no
   *  mailbox is configured. */
  email_address: string | null;
  /** The ordinary address suppliers write to. */
  mailbox: string | null;
}

export interface PreflightStep {
  index: number;
  purpose: string;
  sql: string;
  ok: boolean;
  rows_affected?: number;
  is_schema_change?: boolean;
  error?: string;
}

export interface Preflight {
  ok: boolean;
  steps: PreflightStep[];
  total_rows: number;
  sheet_name: string;
  workflow: Workflow;
}

export const listWorkflows = async (): Promise<Workflow[]> =>
  (await api.get('/api/workflows')).data.workflows ?? [];

export const saveWorkflow = async (
  sheetId: string,
  name: string,
  description?: string
): Promise<Workflow> =>
  (await api.post('/api/workflows', { sheet_id: sheetId, name, description })).data;

export const deleteWorkflow = async (id: string): Promise<void> => {
  await api.delete(`/api/workflows/${id}`);
};

/** What this workflow WOULD do to this sheet. Commits nothing — every step is
 *  executed inside a transaction server-side and rolled back. */
export const preflightWorkflow = async (
  id: string,
  sheetId: string
): Promise<Preflight> =>
  (await api.post(`/api/workflows/${id}/preflight`, null, { params: { sheet_id: sheetId } })).data;

export const runWorkflow = async (id: string, sheetId: string) =>
  (await api.post(`/api/workflows/${id}/run`, null, { params: { sheet_id: sheetId } })).data;

export const workflowError = (e: any): string => {
  const d = e?.response?.data?.detail;
  if (typeof d === 'string' && d.trim()) return d;
  return e?.message || 'Something went wrong';
};

// ── Pipelines: a file is sent to the workflow ────────────────────────────────

export interface PipelineInput {
  name?: string;
  description?: string;
  steps?: { sql: string; purpose: string }[];
  /** Lift the cleaning steps from a sheet that was cleaned by hand. */
  steps_from_sheet_id?: string;
  rules?: WorkflowRule[];
  targets?: WorkflowTarget[];
  auto_land?: boolean;
  instructions?: string;
  email_enabled?: boolean;
  allowed_senders?: string[];
}

/** Plain English -> the stored condition a run checks. The model writes it
 *  once, here; runs execute the SQL with no model involved. */
export const ruleFromText = async (
  text: string,
  columns: string[],
  sampleSheetId?: string
): Promise<WorkflowRule> =>
  (
    await api.post('/api/workflows/rule-from-text', {
      text,
      columns,
      sample_sheet_id: sampleSheetId || null,
    })
  ).data;

export const createPipeline = async (input: PipelineInput): Promise<Workflow> =>
  (await api.post('/api/workflows/pipeline', input)).data;

export const updateWorkflow = async (id: string, input: PipelineInput): Promise<Workflow> =>
  (await api.patch(`/api/workflows/${id}`, input)).data;

export interface RunTargetReport {
  sheet_id: string;
  sheet_name: string;
  routed: number;
  held: number;
  duplicates: number;
  landing: number;
  columns_filled: string[];
  columns_empty: string[];
}

export interface RunReport {
  rows_in?: number;
  held?: number;
  incoming_columns?: string[];
  /** Present when the file was a PDF or image read into the sheet's columns. */
  document?: { rows_extracted: number; unverified: number; rows_dropped: number };
  steps?: PreflightStep[];
  rules?: { id?: string; name: string; severity: 'block' | 'warn'; failing: number }[];
  targets?: RunTargetReport[];
}

export interface LandedEntry {
  sheet_id: string;
  sheet_name: string;
  batch_id: string;
  rows: number;
}

/** staged -> ready -> landed | needs_review (some rows added, others still held
 *  or waiting); failed; undone; closed. Nothing is in a target sheet before
 *  `landed` / `needs_review`. */
export type RunStatus =
  | 'staged' | 'ready' | 'landed' | 'needs_review' | 'failed' | 'undone'
  /** Nothing was added and nothing is waiting: all duplicates, or left out. */
  | 'closed';

export interface WorkflowRun {
  id: string;
  workflow_id: string;
  status: RunStatus;
  source_filename: string | null;
  staging_sheet_id: string | null;
  staging_project_id?: string | null;
  report: RunReport;
  landed: LandedEntry[];
  error: string | null;
  created_at: string | null;
  finished_at: string | null;
  can_undo?: boolean;
}

export const startRun = async (workflowId: string, file: File): Promise<WorkflowRun> => {
  const form = new FormData();
  form.append('file', file);
  return (
    await api.post(`/api/workflows/${workflowId}/runs`, form, {
      headers: { 'Content-Type': 'multipart/form-data' },
    })
  ).data;
};

export const listRuns = async (workflowId: string): Promise<WorkflowRun[]> =>
  (await api.get(`/api/workflows/${workflowId}/runs`)).data.runs ?? [];

export const getRun = async (runId: string): Promise<WorkflowRun> =>
  (await api.get(`/api/workflow-runs/${runId}`)).data;

export const landRun = async (runId: string): Promise<WorkflowRun> =>
  (await api.post(`/api/workflow-runs/${runId}/land`)).data;

export const undoRun = async (runId: string): Promise<WorkflowRun> =>
  (await api.post(`/api/workflow-runs/${runId}/undo`)).data;

export const reprocessRun = async (runId: string): Promise<WorkflowRun> =>
  (await api.post(`/api/workflow-runs/${runId}/reprocess`)).data;

export const discardRun = async (runId: string): Promise<void> => {
  await api.delete(`/api/workflow-runs/${runId}`);
};

/** The rows one run added to one sheet, in that sheet's columns. */
export const downloadBatch = async (
  runId: string,
  sheetId: string,
  fallbackName: string,
  format: 'xlsx' | 'csv' = 'xlsx'
): Promise<void> => {
  // Blob, not a link: the endpoint needs the Authorization header.
  const res = await api.get(`/api/workflow-runs/${runId}/download`, {
    params: { sheet_id: sheetId, format },
    responseType: 'blob',
  });
  const disposition = res.headers?.['content-disposition'];
  const match =
    typeof disposition === 'string'
      ? /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(disposition)
      : null;
  const url = URL.createObjectURL(res.data as Blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = match ? decodeURIComponent(match[1]) : `${fallbackName}.${format}`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
};

/** The sheet's CURRENT column names (after renames), which is what a mapping
 *  has to be written against. */
export const sheetColumns = async (sheetId: string): Promise<string[]> =>
  (await api.get(`/api/sheets/${sheetId}/rows`, { params: { start: 0, count: 1 } })).data
    .columns ?? [];

/** Upload a file as a new sheet in a project. Returns the new sheet's id (the
 *  first tab's, for a workbook). */
export const uploadSheet = async (projectId: string, file: File): Promise<string> => {
  const form = new FormData();
  form.append('file', file);
  form.append('project_id', projectId);
  return (
    await api.post('/api/files/import-base', form, {
      headers: { 'Content-Type': 'multipart/form-data' },
    })
  ).data.sheet_id;
};

// ── Email intake ─────────────────────────────────────────────────────────────

export type AttachmentOutcome =
  | 'pending' | 'run' | 'skipped' | 'unsure' | 'duplicate' | 'ignored' | 'failed';

export interface InboundAttachment {
  index: number;
  filename: string;
  content_type: string;
  size: number;
  outcome: AttachmentOutcome;
  reason: string;
  run_id?: string;
  run_status?: RunStatus;
}

/** processed | unknown_sender | no_workflow | no_attachments | failed */
export interface InboundMessage {
  id: string;
  from_addr: string;
  to_addr: string;
  subject: string;
  body_preview: string;
  received_at: string | null;
  status: string;
  error: string | null;
  attachments: InboundAttachment[];
}

export const inboxStatus = async (): Promise<{ configured: boolean; mailbox: string | null }> =>
  (await api.get('/api/inbox/status')).data;

export const checkInbox = async (): Promise<{ configured: boolean; fetched: number }> =>
  (await api.post('/api/inbox/check')).data;

export const workflowInbox = async (workflowId: string): Promise<InboundMessage[]> =>
  (await api.get(`/api/workflows/${workflowId}/inbox`)).data.messages ?? [];

export const allowSender = async (messageId: string): Promise<InboundMessage> =>
  (await api.post(`/api/inbox/messages/${messageId}/allow-sender`)).data;

export const processAttachment = async (messageId: string, index: number): Promise<InboundMessage> =>
  (await api.post(`/api/inbox/messages/${messageId}/attachments/${index}/process`)).data;

/** Counts across all of the user's workflows, for the frame and the overview. */
export interface RunBrief {
  id: string;
  workflow_id: string;
  workflow_name?: string;
  status: RunStatus;
  source_filename: string | null;
  created_at: string | null;
  landing: number;
  held: number;
  duplicates: number;
  added: number;
  error: string | null;
  from_email: boolean;
}

export interface WorkflowsSummary {
  per_workflow: Record<string, { runs: number; last_run: RunBrief }>;
  /** Newest first. */
  waiting_runs: RunBrief[];
  workflows: number;
  active: number;
  /** Runs waiting for the user to look at the counts and add the rows. */
  waiting: number;
  /** Rows held this week, per rule, most first. */
  held_by_rule?: { rule: string; rows: number }[];
  /** Files this week by what became of them: added | held | waiting | nothing | failed. */
  outcomes?: Record<string, number>;
  recent_runs?: (RunBrief & { rows_in: number })[];
  /** Measured over the last 7 days. */
  week: {
    files: number;
    rows_added: number;
    rows_held: number;
    duplicates: number;
    failed: number;
  };
}

export const workflowsSummary = async (): Promise<WorkflowsSummary> =>
  (await api.get('/api/workflows/summary')).data;

// ── One run, in full (the run page) ─────────────────────────────────────────

export interface RunRow {
  /** The row's id in the incoming file. */
  rowid: number;
  /** In the TARGET's columns — the shape it will land in. */
  values: Record<string, string | null>;
  /** Rules this row broke, and which of its cells each one read. */
  failed?: {
    rule_id: string;
    name: string;
    text: string;
    severity: 'block' | 'warn';
    columns: string[];
  }[];
}

export interface RunDetail {
  run: WorkflowRun;
  workflow: { id: string; name: string; auto_land: boolean };
  decisions: { add: number[]; exclude: number[] };
  source:
    | {
        kind: 'email';
        from: string | null;
        subject: string | null;
        received_at: string | null;
        files: { run_id: string; filename: string | null; status: RunStatus; held: number; rows_in: number }[];
      }
    | { kind: 'upload'; received_at: string | null }
    /** Uploaded by a supplier through an upload link. */
    | { kind: 'link'; label: string; note: string; received_at: string | null };
  rules: { id: string; name: string; text: string; severity: 'block' | 'warn' }[];
  problem?: string | null;
  rows_in?: number;
  rule_results?: { id?: string; name: string; severity: 'block' | 'warn'; failing: number }[];
  plan?: RunTargetReport & { left_out: number; already_added: number };
  target?: { sheet_id: string; sheet_name: string; project_id: string };
  detail?: {
    columns: string[];
    /** target column -> incoming column, for cells that can be fixed here */
    editable: Record<string, string>;
    to_add: RunRow[];
    held: RunRow[];
    left_out: RunRow[];
    duplicates: RunRow[];
    dedupe_key: string[];
  };
}

export const getRunDetail = async (runId: string): Promise<RunDetail> =>
  (await api.get(`/api/workflow-runs/${runId}/detail`)).data;

export type RowDecision =
  | { action: 'add_anyway' | 'leave_out' | 'hold'; rowids: number[] }
  | { action: 'fix'; rowids: [number]; column: string; value: string };

export const actOnRows = async (runId: string, body: RowDecision): Promise<WorkflowRun> =>
  (await api.post(`/api/workflow-runs/${runId}/rows`, body)).data;

// ── Activity log ─────────────────────────────────────────────────────────────

export interface ActivityEvent {
  at: string;
  kind: 'received' | 'added' | 'decision' | 'undone' | 'failed' | 'email';
  text: string;
  chip: string | null;
  tone: 'green' | 'amber' | 'red' | 'purple' | 'grey';
  /** review / open -> the file's page; sheet -> the target sheet; emails -> the workflow */
  action: 'review' | 'open' | 'sheet' | 'emails';
  workflow_id: string | null;
  workflow_name: string;
  run_id?: string;
  sheet?: { sheet_id: string; project_id: string };
}

export const listActivity = async (params: {
  workflow_id?: string;
  kind?: string;
  days?: number;
  q?: string;
}): Promise<{ events: ActivityEvent[]; total: number; workflows: { id: string; name: string }[] }> =>
  (await api.get('/api/workflow-activity', { params })).data;
