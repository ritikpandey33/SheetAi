/**
 * ReconciliationsPage — saved comparisons of two sheets, and a form to make one.
 *
 * A reconciliation says: these two sheets describe the same things; this
 * column identifies a thing in each; these values should agree. Opening one
 * compares the sheets as they are now.
 */
import { useEffect, useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { GitCompareArrows, Plus, Trash2 } from 'lucide-react';
import { useProjectStore } from '../stores/projectStore';
import { sheetColumns, workflowError } from '../services/workflows';
import {
  createReconciliation,
  deleteReconciliation,
  listReconciliations,
  type Reconciliation,
} from '../services/reconciliations';

const input =
  'h-9 rounded-lg border border-border bg-white px-2.5 text-[13px] text-text-primary outline-none focus:border-brand disabled:bg-primary';
const btn =
  'h-9 px-3.5 rounded-lg border border-border bg-white text-[13px] text-text-secondary hover:bg-hover disabled:opacity-40';
const btnPrimary =
  'h-9 px-4 rounded-lg bg-brand text-white text-[13px] font-medium hover:bg-brand-hover disabled:opacity-40';
const n = (v: number | undefined) => (v ?? 0).toLocaleString();

const when = (iso: string) =>
  new Date(`${iso}Z`).toLocaleString(undefined, { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });

/** The column of `others` most likely to be the same thing as `col`. */
const sameName = (col: string, others: string[]) =>
  others.find((o) => o.trim().toLowerCase() === col.trim().toLowerCase()) ?? '';

export const ReconciliationsPage = () => {
  const navigate = useNavigate();
  const { projects, fetchProjects } = useProjectStore();
  const [items, setItems] = useState<Reconciliation[]>([]);
  const [loading, setLoading] = useState(true);
  const [creating, setCreating] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [name, setName] = useState('');
  const [aId, setAId] = useState('');
  const [bId, setBId] = useState('');
  const [aCols, setACols] = useState<string[]>([]);
  const [bCols, setBCols] = useState<string[]>([]);
  const [keyA, setKeyA] = useState('');
  const [keyB, setKeyB] = useState('');
  const [cmp, setCmp] = useState<[string, string][]>([['', '']]);
  const [saving, setSaving] = useState(false);

  const sheets = useMemo(
    () => projects.flatMap((p) => p.sheets.map((s) => ({ id: s.id, label: `${p.name} / ${s.name}`, name: s.name }))),
    [projects]
  );

  const refresh = () =>
    listReconciliations()
      .then(setItems)
      .catch((e) => setError(workflowError(e)))
      .finally(() => setLoading(false));

  useEffect(() => {
    fetchProjects();
    refresh();
  }, [fetchProjects]);

  useEffect(() => {
    setACols([]);
    setKeyA('');
    if (aId) sheetColumns(aId).then(setACols).catch(() => setACols([]));
  }, [aId]);
  useEffect(() => {
    setBCols([]);
    setKeyB('');
    if (bId) sheetColumns(bId).then(setBCols).catch(() => setBCols([]));
  }, [bId]);

  const aName = sheets.find((s) => s.id === aId)?.name ?? 'the first sheet';
  const bName = sheets.find((s) => s.id === bId)?.name ?? 'the second sheet';

  const save = async () => {
    setSaving(true);
    setError(null);
    try {
      const r = await createReconciliation({
        name: name.trim() || `${aName} vs ${bName}`,
        a_sheet_id: aId,
        b_sheet_id: bId,
        keys: [[keyA, keyB]],
        compare: cmp.filter(([x, y]) => x && y),
      });
      navigate(`/workflows/reconciliations/${r.id}`);
    } catch (e) {
      setError(workflowError(e));
      setSaving(false);
    }
  };

  const remove = async (r: Reconciliation) => {
    if (!window.confirm(`Delete "${r.name}"? The two sheets are not touched.`)) return;
    try {
      await deleteReconciliation(r.id);
      setItems((prev) => prev.filter((x) => x.id !== r.id));
    } catch (e) {
      setError(workflowError(e));
    }
  };

  return (
    <div className="flex-1 min-w-0 overflow-y-auto">
      <div className="px-9 py-7 max-w-[1680px]">
        <div className="text-[12.5px] text-text-muted mb-1">
          <button onClick={() => navigate('/workflows')} className="hover:text-text-primary">Workflows</button>
          <span className="mx-1.5">›</span>
          <span className="text-text-primary">Reconciliations</span>
        </div>
        <div className="flex items-end gap-4">
          <div className="flex-1">
            <h1 className="text-[26px] font-semibold text-text-primary leading-tight">Reconciliations</h1>
            <p className="text-[13.5px] text-text-secondary mt-1">
              Check that two sheets agree — which rows match, which differ and by how much, and which are in one only.
            </p>
          </div>
          {!creating && (
            <button className={`${btnPrimary} h-10 flex items-center gap-1.5`} onClick={() => setCreating(true)}>
              <Plus size={16} /> New reconciliation
            </button>
          )}
        </div>

        {error && (
          <div className="mt-4 text-[12.5px] text-accent-red-text bg-accent-red-bg rounded-lg px-3 py-2">{error}</div>
        )}

        {creating && (
          <div className="mt-5 bg-white border border-border rounded-xl px-6 py-5 flex flex-col gap-5">
            <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
              <label className="flex flex-col gap-1.5">
                <span className="text-[12px] text-text-secondary">First sheet (for example, the bank or payment file)</span>
                <select className={input} value={aId} onChange={(e) => setAId(e.target.value)}>
                  <option value="">Pick a sheet…</option>
                  {sheets.filter((s) => s.id !== bId).map((s) => (
                    <option key={s.id} value={s.id}>{s.label}</option>
                  ))}
                </select>
              </label>
              <label className="flex flex-col gap-1.5">
                <span className="text-[12px] text-text-secondary">Second sheet (for example, your orders or ledger)</span>
                <select className={input} value={bId} onChange={(e) => setBId(e.target.value)}>
                  <option value="">Pick a sheet…</option>
                  {sheets.filter((s) => s.id !== aId).map((s) => (
                    <option key={s.id} value={s.id}>{s.label}</option>
                  ))}
                </select>
              </label>
            </div>

            <div>
              <div className="text-[13px] font-medium text-text-primary">Which column says two rows are the same thing?</div>
              <div className="text-[12px] text-text-muted mb-2">An order id, invoice number, payment reference — in each sheet.</div>
              <div className="flex flex-wrap items-center gap-2">
                <select
                  className={`${input} min-w-[220px]`}
                  value={keyA}
                  disabled={!aCols.length}
                  onChange={(e) => {
                    setKeyA(e.target.value);
                    if (!keyB) setKeyB(sameName(e.target.value, bCols));
                  }}
                >
                  <option value="">Column in {aName}…</option>
                  {aCols.map((c) => <option key={c} value={c}>{c}</option>)}
                </select>
                <span className="text-[13px] text-text-muted">is the same as</span>
                <select className={`${input} min-w-[220px]`} value={keyB} disabled={!bCols.length} onChange={(e) => setKeyB(e.target.value)}>
                  <option value="">Column in {bName}…</option>
                  {bCols.map((c) => <option key={c} value={c}>{c}</option>)}
                </select>
              </div>
            </div>

            <div>
              <div className="text-[13px] font-medium text-text-primary">Which values should agree?</div>
              <div className="text-[12px] text-text-muted mb-2">
                Usually an amount. Leave empty to only check which rows exist on both sides.
              </div>
              <div className="flex flex-col gap-2">
                {cmp.map(([x, y], i) => (
                  <div key={i} className="flex flex-wrap items-center gap-2">
                    <select
                      className={`${input} min-w-[220px]`}
                      value={x}
                      disabled={!aCols.length}
                      onChange={(e) =>
                        setCmp(cmp.map((p, j) => (j === i ? [e.target.value, p[1] || sameName(e.target.value, bCols)] : p)))
                      }
                    >
                      <option value="">Column in {aName}…</option>
                      {aCols.map((c) => <option key={c} value={c}>{c}</option>)}
                    </select>
                    <span className="text-[13px] text-text-muted">should equal</span>
                    <select
                      className={`${input} min-w-[220px]`}
                      value={y}
                      disabled={!bCols.length}
                      onChange={(e) => setCmp(cmp.map((p, j) => (j === i ? [p[0], e.target.value] : p)))}
                    >
                      <option value="">Column in {bName}…</option>
                      {bCols.map((c) => <option key={c} value={c}>{c}</option>)}
                    </select>
                    {cmp.length > 1 && (
                      <button className="text-text-muted hover:text-accent-red-text p-1" onClick={() => setCmp(cmp.filter((_, j) => j !== i))}>
                        <Trash2 size={14} />
                      </button>
                    )}
                  </div>
                ))}
                <button className="self-start text-[12.5px] text-brand-text hover:underline" onClick={() => setCmp([...cmp, ['', '']])}>
                  + Compare another pair of columns
                </button>
              </div>
            </div>

            <label className="flex flex-col gap-1.5 max-w-[520px]">
              <span className="text-[12px] text-text-secondary">Name (optional)</span>
              <input className={input} value={name} onChange={(e) => setName(e.target.value)} placeholder={`${aName} vs ${bName}`} />
            </label>

            <div className="flex gap-2">
              <button className={btnPrimary} disabled={saving || !aId || !bId || !keyA || !keyB} onClick={save}>
                {saving ? 'Comparing…' : 'Compare the two sheets'}
              </button>
              <button className={btn} onClick={() => setCreating(false)}>Cancel</button>
            </div>
          </div>
        )}

        <div className="mt-5 bg-white border border-border rounded-xl overflow-hidden">
          {loading ? (
            <div className="px-6 py-10 text-center text-[13px] text-text-muted">Loading…</div>
          ) : items.length === 0 ? (
            <div className="px-6 py-12 text-center">
              <GitCompareArrows size={26} className="mx-auto text-text-muted" />
              <div className="text-[15px] font-medium text-text-primary mt-3">No reconciliations yet</div>
              <div className="text-[13px] text-text-secondary mt-1">
                Compare a payment or bank file with your orders, or a supplier statement with your ledger.
              </div>
            </div>
          ) : (
            items.map((r) => (
              <div
                key={r.id}
                onClick={() => navigate(`/workflows/reconciliations/${r.id}`)}
                className="group flex items-center gap-4 px-5 py-3.5 border-t border-border first:border-t-0 hover:bg-hover cursor-pointer"
              >
                <span className="w-9 h-9 rounded-lg bg-brand-light flex items-center justify-center shrink-0">
                  <GitCompareArrows size={17} className="text-brand" />
                </span>
                <div className="flex-1 min-w-0">
                  <div className="text-[13.5px] font-medium text-text-primary truncate">{r.name}</div>
                  <div className="text-[12px] text-text-muted truncate">
                    {r.a?.name ?? 'a deleted sheet'} ↔ {r.b?.name ?? 'a deleted sheet'} · matched on {r.keys.map((k) => k[0]).join(', ')}
                  </div>
                </div>
                {r.last ? (
                  <div className="text-right text-[12px]">
                    <div className="text-text-primary">
                      <span className="text-accent-green-text font-medium">{n(r.last.counts.matched)} matched</span>
                      {r.last.counts.differs > 0 && <span className="text-accent-amber-text"> · {n(r.last.counts.differs)} differ</span>}
                      {r.last.counts.only_a + r.last.counts.only_b > 0 && (
                        <span className="text-text-secondary"> · {n(r.last.counts.only_a + r.last.counts.only_b)} on one side only</span>
                      )}
                    </div>
                    <div className="text-text-muted">last compared {when(r.last.at)}</div>
                  </div>
                ) : (
                  <span className="text-[12px] text-text-muted">not compared yet</span>
                )}
                <button
                  onClick={(e) => {
                    e.stopPropagation();
                    remove(r);
                  }}
                  className="opacity-0 group-hover:opacity-100 p-1.5 rounded-md text-text-muted hover:text-accent-red-text hover:bg-accent-red-bg"
                  title="Delete this reconciliation"
                >
                  <Trash2 size={14} />
                </button>
              </div>
            ))
          )}
        </div>
      </div>
    </div>
  );
};
