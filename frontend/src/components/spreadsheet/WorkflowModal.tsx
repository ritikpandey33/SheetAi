import { useEffect, useState } from 'react';
import { Play, Repeat, Trash2, X } from 'lucide-react';
import {
  deleteWorkflow,
  listWorkflows,
  preflightWorkflow,
  runWorkflow,
  saveWorkflow,
  workflowError,
  type Preflight,
  type Workflow,
} from '../../services/workflows';

interface Props {
  sheetId: string;
  sheetName: string;
  onClose: () => void;
  /** Data changed — the grid and scan need to re-read. */
  onApplied: () => void;
}

/**
 * Save what you did to this sheet, replay it on next month's file.
 *
 * Running is deliberately two steps. A workflow saved last month may not fit
 * this month's export — a renamed column, a different shape — so the preflight
 * executes every step server-side inside a transaction and rolls back, and the
 * user sees the real row counts (or the real database error) before anything
 * is committed. Same principle as every other write here: the preview IS the
 * commit statement, not something that resembles it.
 */
export const WorkflowModal = ({ sheetId, sheetName, onClose, onApplied }: Props) => {
  const [workflows, setWorkflows] = useState<Workflow[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [name, setName] = useState('');
  const [saving, setSaving] = useState(false);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [preview, setPreview] = useState<Preflight | null>(null);

  const refresh = () =>
    listWorkflows()
      // Pipelines take a file in from the Workflows page; only replay
      // workflows are something to "run here".
      .then((all) => setWorkflows(all.filter((w) => w.kind !== 'pipeline')))
      .catch((e) => setError(workflowError(e)))
      .finally(() => setLoading(false));

  useEffect(() => {
    refresh();
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && !busyId && onClose();
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  const save = async () => {
    if (!name.trim()) return;
    setSaving(true);
    setError(null);
    try {
      await saveWorkflow(sheetId, name.trim(), `From ${sheetName}`);
      setName('');
      await refresh();
    } catch (e) {
      setError(workflowError(e));
    } finally {
      setSaving(false);
    }
  };

  const check = async (w: Workflow) => {
    setBusyId(w.id);
    setError(null);
    setPreview(null);
    try {
      setPreview(await preflightWorkflow(w.id, sheetId));
    } catch (e) {
      setError(workflowError(e));
    } finally {
      setBusyId(null);
    }
  };

  const apply = async () => {
    if (!preview) return;
    setBusyId(preview.workflow.id);
    try {
      await runWorkflow(preview.workflow.id, sheetId);
      setPreview(null);
      onApplied();
      onClose();
    } catch (e) {
      setError(workflowError(e));
    } finally {
      setBusyId(null);
    }
  };

  return (
    <div className="fixed inset-0 z-[90] flex items-center justify-center bg-black/30 px-4" onClick={onClose}>
      <div
        className="w-full max-w-2xl max-h-[80vh] flex flex-col bg-white border border-border rounded-xl shadow-xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center gap-2 px-5 py-3 border-b border-border shrink-0">
          <Repeat size={15} className="text-text-secondary" />
          <h2 className="text-[14px] font-semibold text-text-primary flex-1">Workflows</h2>
          <button onClick={onClose} className="text-text-muted hover:text-text-primary p-1">
            <X size={15} />
          </button>
        </div>

        <div className="overflow-y-auto px-5 py-4 flex flex-col gap-4">
          {error && (
            <div className="text-[12px] text-red-700 bg-red-50 border border-red-200 rounded-md px-3 py-2">
              {error}
            </div>
          )}

          {/* Preview takes over the body: it is a decision, not a list item. */}
          {preview ? (
            <div>
              <div className="text-[13px] font-medium text-text-primary">
                {preview.workflow.name} on {preview.sheet_name}
              </div>
              <div className="text-[11.5px] text-text-muted mt-0.5">
                Nothing has been changed yet. Every step below was run and rolled back, so
                these counts are what will actually happen.
              </div>

              <div className="mt-3 flex flex-col gap-1">
                {preview.steps.map((s) => (
                  <div
                    key={s.index}
                    className={`border rounded-md px-3 py-2 ${
                      s.ok ? 'border-border bg-white' : 'border-red-200 bg-red-50'
                    }`}
                  >
                    <div className="flex items-baseline gap-2">
                      <span className="text-[11px] text-text-muted">{s.index + 1}.</span>
                      <span className="text-[12px] text-text-primary flex-1">{s.purpose}</span>
                      {s.ok ? (
                        <span className="text-[11px] font-medium text-text-secondary">
                          {s.is_schema_change ? 'schema change' : `${s.rows_affected?.toLocaleString()} rows`}
                        </span>
                      ) : (
                        <span className="text-[11px] font-medium text-red-600">won't run</span>
                      )}
                    </div>
                    {s.error && (
                      <div className="text-[11px] text-red-700 mt-1 font-mono">{s.error}</div>
                    )}
                    <code className="block text-[10.5px] text-text-muted mt-1 truncate">{s.sql}</code>
                  </div>
                ))}
              </div>

              {!preview.ok && (
                <div className="text-[11.5px] text-text-secondary mt-2">
                  This workflow doesn't fit this sheet — usually a column that has been renamed
                  or is missing. Nothing was changed.
                </div>
              )}

              <div className="flex justify-end gap-2 mt-4">
                <button
                  onClick={() => setPreview(null)}
                  className="text-[12.5px] px-3 py-1.5 rounded-md border border-border text-text-secondary hover:bg-hover"
                >
                  Back
                </button>
                <button
                  onClick={apply}
                  disabled={!preview.ok || busyId !== null}
                  className="text-[12.5px] px-3 py-1.5 rounded-md bg-text-primary text-white hover:opacity-90 disabled:opacity-40"
                >
                  {busyId ? 'Applying…' : `Apply ${preview.steps.length} step(s)`}
                </button>
              </div>
            </div>
          ) : (
            <>
              <div>
                <div className="text-[12.5px] font-medium text-text-primary">
                  Save what you've done to this sheet
                </div>
                <div className="text-[11.5px] text-text-muted mt-0.5">
                  Every change you've made becomes a reusable sequence you can run on next
                  month's file. Manual cell edits aren't included — they're tied to specific
                  rows and can't be replayed elsewhere.
                </div>
                <div className="flex gap-2 mt-2">
                  <input
                    value={name}
                    onChange={(e) => setName(e.target.value)}
                    onKeyDown={(e) => e.key === 'Enter' && save()}
                    placeholder="e.g. Monthly vendor cleanup"
                    className="flex-1 text-[12.5px] border border-border rounded-md px-2.5 py-1.5 outline-none focus:border-text-muted"
                  />
                  <button
                    onClick={save}
                    disabled={!name.trim() || saving}
                    className="text-[12.5px] px-3 py-1.5 rounded-md bg-text-primary text-white hover:opacity-90 disabled:opacity-40"
                  >
                    {saving ? 'Saving…' : 'Save'}
                  </button>
                </div>
              </div>

              <div className="border-t border-border pt-3">
                {loading ? (
                  <div className="text-[12px] text-text-muted">Loading…</div>
                ) : workflows.length === 0 ? (
                  <div className="text-[12px] text-text-muted">
                    No saved workflows yet.
                  </div>
                ) : (
                  <div className="flex flex-col gap-1.5">
                    {workflows.map((w) => (
                      <div
                        key={w.id}
                        className="group flex items-center gap-2 border border-border rounded-md px-3 py-2"
                      >
                        <div className="flex-1 min-w-0">
                          <div className="text-[12.5px] font-medium text-text-primary truncate">
                            {w.name}
                          </div>
                          <div className="text-[11px] text-text-muted truncate">
                            {w.step_count} step{w.step_count === 1 ? '' : 's'}
                            {w.columns_required.length > 0 &&
                              ` · needs ${w.columns_required.slice(0, 3).join(', ')}${
                                w.columns_required.length > 3 ? '…' : ''
                              }`}
                            {w.run_count > 0 && ` · run ${w.run_count}x`}
                          </div>
                        </div>
                        <button
                          onClick={() => check(w)}
                          disabled={busyId !== null}
                          className="flex items-center gap-1 text-[11.5px] font-medium text-accent-green border border-accent-green/40 rounded px-2 py-1 hover:bg-accent-green/5 disabled:opacity-50"
                        >
                          <Play size={11} />
                          {busyId === w.id ? 'Checking…' : 'Run here'}
                        </button>
                        <button
                          onClick={async () => {
                            await deleteWorkflow(w.id);
                            refresh();
                          }}
                          className="opacity-0 group-hover:opacity-100 text-text-muted hover:text-red-500 p-1 transition-opacity"
                          title="Delete workflow"
                        >
                          <Trash2 size={12} />
                        </button>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  );
};
