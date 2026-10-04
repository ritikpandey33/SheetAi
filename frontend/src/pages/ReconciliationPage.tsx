/**
 * ReconciliationPage — one comparison of two sheets, as they are now.
 *
 * Four answers: matched, differs (and by how much), in the first sheet only,
 * in the second only. Rows that could not be lined up one-to-one (a blank
 * key, a key that repeats) are shown as their own group, never guessed into
 * one of the four. Layout follows the reconciliation screen of the mockups;
 * "most likely reason" and the per-row fixes on that screen are not built.
 */
import { useCallback, useEffect, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { Download, Loader2, RefreshCw } from 'lucide-react';
import { workflowError } from '../services/workflows';
import { runReconciliation, type Reconciliation, type ReconResult } from '../services/reconciliations';

const btn =
  'h-9 px-3.5 rounded-lg border border-border bg-white text-[13px] text-text-secondary hover:bg-hover disabled:opacity-40';
const btnPrimary =
  'h-9 px-4 rounded-lg bg-brand text-white text-[13px] font-medium hover:bg-brand-hover disabled:opacity-40';
const n = (v: number | undefined | null) => (v ?? 0).toLocaleString();
const money = (v: number | null | undefined) =>
  v === null || v === undefined ? null : v.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });

type Tab = 'differs' | 'only_a' | 'only_b' | 'matched' | 'unclear';

export const ReconciliationPage = () => {
  const { recId } = useParams();
  const navigate = useNavigate();
  const [data, setData] = useState<(Reconciliation & { result: ReconResult }) | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [tab, setTab] = useState<Tab>('differs');

  const run = useCallback(async () => {
    if (!recId) return;
    setLoading(true);
    setError(null);
    try {
      const d = await runReconciliation(recId);
      setData(d);
      const c = d.result.counts;
      setTab(c.differs ? 'differs' : c.only_a ? 'only_a' : c.only_b ? 'only_b' : 'matched');
    } catch (e) {
      setError(workflowError(e));
    } finally {
      setLoading(false);
    }
  }, [recId]);

  useEffect(() => {
    run();
  }, [run]);

  if (loading && !data) {
    return (
      <div className="flex-1 flex items-center justify-center text-text-muted text-[13px] gap-2">
        <Loader2 size={16} className="animate-spin" /> Comparing the two sheets…
      </div>
    );
  }
  if (!data) {
    return <div className="flex-1 p-9 text-[13px] text-accent-red-text">{error || 'This reconciliation could not be loaded.'}</div>;
  }

  const { result, a, b, keys, compare } = data;
  const c = result.counts;
  const aName = a?.name ?? 'the first sheet';
  const bName = b?.name ?? 'the second sheet';
  const unclear = c.blank_a + c.blank_b + c.duplicate_a + c.duplicate_b + (c.ambiguous_a ?? 0) + (c.ambiguous_b ?? 0);
  const lined = c.matched + c.differs + c.only_a + c.only_b;
  const pct = (v: number) => (lined ? (v / lined) * 100 : 0);
  const first = compare[0];

  // The CSV is everything that is NOT a clean match - the list someone has to work through.
  const download = async () => {
    const full = await runReconciliation(data.id, 5000);
    const cell = (v: unknown) => `"${String(v ?? '').replace(/"/g, '""')}"`;
    const lines: string[] = [];
    lines.push(['Problem', ...keys.map((k) => k[0]), ...compare.flatMap((p) => [`${p[0]} (${aName})`, `${p[1]} (${bName})`]), 'Difference'].map(cell).join(','));
    for (const d of full.result.differs)
      lines.push(['Differs', ...d.key, ...d.a.flatMap((v, i) => [v, d.b[i]]), d.diff ?? ''].map(cell).join(','));
    for (const r of full.result.only_a)
      lines.push([`In ${aName} only`, ...keys.map((k) => r[k[0]]), ...compare.flatMap((p) => [r[p[0]], '']), ''].map(cell).join(','));
    for (const r of full.result.only_b)
      lines.push([`In ${bName} only`, ...keys.map((k) => r[k[1]]), ...compare.flatMap((p) => ['', r[p[1]]]), ''].map(cell).join(','));
    const url = URL.createObjectURL(new Blob([lines.join('\n')], { type: 'text/csv' }));
    const el = document.createElement('a');
    el.href = url;
    el.download = `${data.name} - mismatches.csv`;
    el.click();
    URL.revokeObjectURL(url);
  };

  const tabs: { id: Tab; label: string; count: number }[] = [
    { id: 'differs', label: first ? `${first[0]} differs` : 'Differs', count: c.differs },
    { id: 'only_a', label: `In ${aName} only`, count: c.only_a },
    { id: 'only_b', label: `In ${bName} only`, count: c.only_b },
    { id: 'matched', label: 'Matched', count: c.matched },
    ...(unclear ? [{ id: 'unclear' as Tab, label: 'Could not be lined up', count: unclear }] : []),
  ];

  const sideTable = (rows: Record<string, string | null>[], total: number) => {
    if (!rows.length) return <Empty />;
    const cols = Object.keys(rows[0]);
    return (
      <>
        <div className="overflow-x-auto">
          <table className="w-full text-[12.5px]">
            <thead>
              <tr className="bg-primary text-text-muted text-[11px] tracking-wider">
                {cols.map((h) => <th key={h} className="text-left font-semibold px-4 py-2 whitespace-nowrap">{h.toUpperCase()}</th>)}
              </tr>
            </thead>
            <tbody>
              {rows.map((r, i) => (
                <tr key={i} className="border-t border-border">
                  {cols.map((h) => <td key={h} className="px-4 py-2 whitespace-nowrap text-text-primary">{r[h] ?? <span className="text-text-muted">—</span>}</td>)}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        {total > rows.length && <More shown={rows.length} total={total} />}
      </>
    );
  };

  const pairTable = (rows: typeof result.differs, total: number, showDiff: boolean) =>
    !rows.length ? <Empty /> : (
      <>
        <div className="overflow-x-auto">
          <table className="w-full text-[12.5px]">
            <thead>
              <tr className="bg-primary text-text-muted text-[11px] tracking-wider">
                {keys.map((k) => <th key={k[0]} className="text-left font-semibold px-4 py-2 whitespace-nowrap">{k[0].toUpperCase()}</th>)}
                {compare.map((p) => (
                  <th key={p[0]} className="text-right font-semibold px-4 py-2 whitespace-nowrap" colSpan={2}>
                    {p[0].toUpperCase()} · {aName.toUpperCase()} / {bName.toUpperCase()}
                  </th>
                ))}
                {showDiff && <th className="text-right font-semibold px-4 py-2">DIFFERENCE</th>}
              </tr>
            </thead>
            <tbody>
              {rows.map((r, i) => (
                <tr key={i} className="border-t border-border">
                  {r.key.map((k, j) => <td key={j} className="px-4 py-2 whitespace-nowrap font-mono text-[12px] text-text-primary">{k}</td>)}
                  {compare.map((_p, j) => {
                    const off = r.unequal.includes(j);
                    return [
                      <td key={`a${j}`} className={`px-4 py-2 text-right whitespace-nowrap ${off ? 'text-accent-amber-text font-medium' : 'text-text-primary'}`}>{r.a[j] ?? '—'}</td>,
                      <td key={`b${j}`} className={`px-4 py-2 text-right whitespace-nowrap ${off ? 'text-accent-amber-text font-medium' : 'text-text-primary'}`}>{r.b[j] ?? '—'}</td>,
                    ];
                  })}
                  {showDiff && (
                    <td className={`px-4 py-2 text-right whitespace-nowrap font-medium ${r.diff === null ? 'text-text-muted' : r.diff < 0 ? 'text-accent-red-text' : 'text-accent-green-text'}`}>
                      {r.diff === null ? 'not a number' : `${r.diff > 0 ? '+' : ''}${money(r.diff)}`}
                    </td>
                  )}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        {total > rows.length && <More shown={rows.length} total={total} />}
      </>
    );

  return (
    <div className="flex-1 min-w-0 overflow-y-auto">
      <div className="px-9 py-7 max-w-[1680px]">
        <div className="text-[12.5px] text-text-muted mb-1">
          <button onClick={() => navigate('/workflows')} className="hover:text-text-primary">Workflows</button>
          <span className="mx-1.5">›</span>
          <button onClick={() => navigate('/workflows/reconciliations')} className="hover:text-text-primary">Reconciliations</button>
          <span className="mx-1.5">›</span>
          <span className="text-text-primary">{data.name}</span>
        </div>
        <h1 className="text-[24px] font-semibold text-text-primary leading-tight">{aName} vs {bName}</h1>
        <p className="text-[13px] text-text-secondary mt-1">
          {n(c.rows_a)} rows in {aName} · {n(c.rows_b)} rows in {bName} · lined up by {keys.map((k) => (k[0] === k[1] ? k[0] : `${k[0]} = ${k[1]}`)).join(', ')}
        </p>

        <div className="flex flex-wrap items-center gap-2 mt-4">
          {a && <button className={btn} onClick={() => navigate(`/projects/${a.project_id}/sheets/${a.sheet_id}`)}>Open {a.name}</button>}
          {b && <button className={btn} onClick={() => navigate(`/projects/${b.project_id}/sheets/${b.sheet_id}`)}>Open {b.name}</button>}
          <button className={btn} onClick={download} disabled={c.differs + c.only_a + c.only_b === 0}>
            <Download size={14} className="inline mr-1.5 -mt-0.5" />
            Download mismatches
          </button>
          <button className={btnPrimary} onClick={run} disabled={loading}>
            <RefreshCw size={14} className={`inline mr-1.5 -mt-0.5 ${loading ? 'animate-spin' : ''}`} />
            {loading ? 'Comparing…' : 'Run match again'}
          </button>
        </div>

        {error && <div className="mt-4 text-[12.5px] text-accent-red-text bg-accent-red-bg rounded-lg px-3 py-2">{error}</div>}

        {/* Four numbers */}
        <div className="mt-5 grid grid-cols-2 lg:grid-cols-4 gap-3">
          <Stat label="Matched" value={c.matched} color="#16A34A" note={money(result.sums.matched) ? `${money(result.sums.matched)} · same on both sides` : 'same on both sides'} />
          <Stat label={first ? `${first[0]} differs` : 'Differs'} value={c.differs} color="#D97706"
                note={money(result.sums.difference) !== null ? `Net difference ${(result.sums.difference ?? 0) > 0 ? '+' : ''}${money(result.sums.difference)}` : 'same key, different values'} />
          <Stat label={`In ${aName}, not in ${bName}`} value={c.only_a} color="#2563EB" note={money(result.sums.only_a) ?? 'no matching row'} />
          <Stat label={`In ${bName}, not in ${aName}`} value={c.only_b} color="#DC2626" note={money(result.sums.only_b) ?? 'no matching row'} />
        </div>

        {/* Bar */}
        <div className="mt-4 bg-white border border-border rounded-xl px-5 py-4">
          <div className="flex items-baseline">
            <span className="flex-1 text-[13.5px] font-semibold text-text-primary">{n(lined)} items compared</span>
            <span className="text-[12px] text-text-muted">{lined ? `${pct(c.matched).toFixed(1)}% matched exactly` : ''}</span>
          </div>
          <div className="mt-2.5 flex h-2.5 rounded-full overflow-hidden bg-primary">
            {[
              [c.matched, '#16A34A'], [c.differs, '#D97706'], [c.only_a, '#2563EB'], [c.only_b, '#DC2626'],
            ].map(([v, color], i) =>
              (v as number) > 0 ? (
                // A sliver is widened so a handful of problems stays visible next to thousands of matches.
                <span key={i} style={{ width: `${Math.max(pct(v as number), 1.2)}%`, background: color as string }} />
              ) : null
            )}
          </div>
          {unclear > 0 && (
            <div className="text-[12px] text-accent-amber-text mt-2.5">
              {n(unclear)} row{unclear === 1 ? '' : 's'} could not be lined up one-to-one and {unclear === 1 ? 'is' : 'are'} not counted above:
              {' '}{[
                c.duplicate_a && `${n(c.duplicate_a)} in ${aName} share a key with another row`,
                c.duplicate_b && `${n(c.duplicate_b)} in ${bName} share a key with another row`,
                c.ambiguous_a && `${n(c.ambiguous_a)} in ${aName} match a key that repeats in ${bName}`,
                c.ambiguous_b && `${n(c.ambiguous_b)} in ${bName} match a key that repeats in ${aName}`,
                c.blank_a && `${n(c.blank_a)} in ${aName} have no key`,
                c.blank_b && `${n(c.blank_b)} in ${bName} have no key`,
              ].filter(Boolean).join('; ')}.
            </div>
          )}
        </div>

        {/* Tabs */}
        <div className="mt-4 bg-white border border-border rounded-xl overflow-hidden">
          <div className="flex border-b border-border px-3 overflow-x-auto">
            {tabs.map((t) => (
              <button
                key={t.id}
                onClick={() => setTab(t.id)}
                className={`flex items-center gap-2 px-3.5 py-3 text-[13px] whitespace-nowrap border-b-2 -mb-px ${
                  tab === t.id ? 'border-brand text-text-primary font-medium' : 'border-transparent text-text-secondary hover:text-text-primary'
                }`}
              >
                {t.label}
                <span className="text-[11px] bg-primary rounded-full px-2 py-0.5 text-text-secondary">{n(t.count)}</span>
              </button>
            ))}
          </div>
          {tab === 'differs' && pairTable(result.differs, c.differs, true)}
          {tab === 'matched' && pairTable(result.matched, c.matched, false)}
          {tab === 'only_a' && sideTable(result.only_a, c.only_a)}
          {tab === 'only_b' && sideTable(result.only_b, c.only_b)}
          {tab === 'unclear' && (
            <div>
              {result.duplicate_a.length > 0 && <Group title={`In ${aName}: the same key on more than one row`}>{sideTable(result.duplicate_a, c.duplicate_a)}</Group>}
              {result.duplicate_b.length > 0 && <Group title={`In ${bName}: the same key on more than one row`}>{sideTable(result.duplicate_b, c.duplicate_b)}</Group>}
              {(c.ambiguous_a ?? 0) + (c.ambiguous_b ?? 0) > 0 && (
                <div className="px-5 py-3 text-[12.5px] text-text-secondary border-t border-border">
                  {n((c.ambiguous_a ?? 0) + (c.ambiguous_b ?? 0))} row(s) on the other side belong to one of the repeated keys above.
                  Remove or merge the repeats in the sheet, then run the match again.
                </div>
              )}
              {c.blank_a + c.blank_b > 0 && (
                <div className="px-5 py-3 text-[12.5px] text-text-secondary border-t border-border">
                  Rows with no key: {n(c.blank_a)} in {aName}, {n(c.blank_b)} in {bName}. Fill the key in the sheet, then run the match again.
                </div>
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  );
};

const Stat = ({ label, value, note, color }: { label: string; value: number; note: string; color: string }) => (
  <div className="bg-white border border-border rounded-xl px-5 py-4">
    <div className="flex items-center text-[12.5px] text-text-secondary">
      <span className="flex-1 truncate">{label}</span>
      <span className="w-2 h-2 rounded-full shrink-0" style={{ background: color }} />
    </div>
    <div className="text-[26px] font-semibold mt-1" style={{ color }}>{n(value)}</div>
    <div className="text-[12px] text-text-muted mt-0.5 truncate">{note}</div>
  </div>
);

const Empty = () => <div className="px-5 py-8 text-center text-[13px] text-text-muted">Nothing here.</div>;

const More = ({ shown, total }: { shown: number; total: number }) => (
  <div className="px-5 py-2.5 text-[12px] text-text-muted border-t border-border">
    Showing the first {n(shown)} of {n(total)}. Download mismatches for the full list.
  </div>
);

const Group = ({ title, children }: { title: string; children: React.ReactNode }) => (
  <div className="border-t border-border first:border-t-0">
    <div className="px-5 py-2.5 text-[12.5px] font-medium text-text-primary">{title}</div>
    {children}
  </div>
);
