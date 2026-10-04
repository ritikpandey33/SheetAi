import api from './api';

export interface ReconSide {
  sheet_id: string;
  name: string;
  project_id: string;
}

export interface ReconCounts {
  rows_a: number;
  rows_b: number;
  matched: number;
  differs: number;
  only_a: number;
  only_b: number;
  blank_a: number;
  blank_b: number;
  duplicate_a: number;
  duplicate_b: number;
  /** Fine on its own side, but its key repeats on the other side. */
  ambiguous_a: number;
  ambiguous_b: number;
}

export interface Reconciliation {
  id: string;
  name: string;
  /** null when that sheet has been deleted */
  a: ReconSide | null;
  b: ReconSide | null;
  /** [[column in A, column in B], ...] */
  keys: [string, string][];
  compare: [string, string][];
  last: { at: string; counts: ReconCounts } | null;
  created_at: string | null;
}

export interface ReconPair {
  key: (string | null)[];
  a: (string | null)[];
  b: (string | null)[];
  /** A minus B on the first compared column, when both are numbers */
  diff: number | null;
  /** positions in `compare` that disagree */
  unequal: number[];
}

export interface ReconResult {
  counts: ReconCounts;
  sums: { matched?: number | null; difference?: number | null; only_a?: number | null; only_b?: number | null };
  differs: ReconPair[];
  matched: ReconPair[];
  only_a: Record<string, string | null>[];
  only_b: Record<string, string | null>[];
  duplicate_a: Record<string, string | null>[];
  duplicate_b: Record<string, string | null>[];
}

export const listReconciliations = async (): Promise<Reconciliation[]> =>
  (await api.get('/api/reconciliations')).data;

export const createReconciliation = async (body: {
  name: string;
  a_sheet_id: string;
  b_sheet_id: string;
  keys: [string, string][];
  compare: [string, string][];
}): Promise<Reconciliation> => (await api.post('/api/reconciliations', body)).data;

export const deleteReconciliation = async (id: string): Promise<void> => {
  await api.delete(`/api/reconciliations/${id}`);
};

/** Compares the two sheets as they are now. */
export const runReconciliation = async (
  id: string,
  limit = 200
): Promise<Reconciliation & { result: ReconResult }> =>
  (await api.get(`/api/reconciliations/${id}/result`, { params: { limit } })).data;
