import api from './api';

export interface WorkflowStep {
  sql: string;
  purpose: string;
  columns: string[];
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
