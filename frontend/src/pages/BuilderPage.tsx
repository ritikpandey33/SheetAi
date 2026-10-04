/**
 * BuilderPage — set up a workflow by describing it.
 *
 * Right: the conversation. Left: "Here's what I understood" — the draft the
 * conversation produced, every part of it editable by hand. Nothing exists
 * until Activate, which is the ordinary create-workflow call.
 *
 * Drop one example file and the draft is run on it for real (the same checks
 * and the same planning a live file gets): which rows would be added, skipped
 * as duplicates, or held, per row and per check. Nothing is added by a try.
 *
 * The draft, the conversation and the example survive a reload (localStorage).
 * Layout follows the "new workflow" screen of the workflow mockups; the parts
 * of that screen that are not built (email summaries, import files, test
 * sends, saved drafts) are left out rather than shown as dead buttons.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Loader2, Plus, Send, Sparkles, Upload, X } from 'lucide-react';
import { useProjectStore } from '../stores/projectStore';
import api from '../services/api';
import { streamEventsFrom } from '../services/chatStream';
import { MarkdownMessage } from '../components/MarkdownMessage';
import {
  createPipeline,
  inboxStatus,
  sheetColumns,
  workflowError,
  type RunRow,
  type WorkflowRule,
} from '../services/workflows';

interface DraftRule extends WorkflowRule {
  problem?: string;
}
interface Draft {
  name: string;
  target_sheet_id: string | null;
  senders: string[];
  auto_land: boolean | null;
  dedupe_key: string[];
  rules: DraftRule[];
  instructions: string;
  sample_sheet_id: string | null;
  /** target column -> `s."incoming column"`, only where the names differ */
  mapping: Record<string, string>;
}
interface Msg {
  id: string;
  role: 'user' | 'assistant';
  content: string;
  live?: boolean;
  status?: string;
  quick?: string[];
  isError?: boolean;
}
interface TryResult {
  rows_in: number;
  plan: { landing: number; duplicates: number; held: number; columns_filled: string[]; columns_empty: string[] };
  rules: { id?: string; name: string; failing: number }[];
  columns: string[];
  rows: (RunRow & { status: 'add' | 'duplicate' | 'held' })[];
  sheet_name: string;
}

const EMPTY: Draft = {
  name: '', target_sheet_id: null, senders: [], auto_land: null,
  dedupe_key: [], rules: [], instructions: '', sample_sheet_id: null, mapping: {},
};

/** `s."Their Column"` <-> Their Column */
const asExpr = (col: string) => `s."${col.replace(/"/g, '""')}"`;
const fromExpr = (expr: string | undefined) => {
  const m = /^s\."((?:[^"]|"")+)"$/.exec((expr ?? '').trim());
  return m ? m[1].replace(/""/g, '"') : '';
};
const STORE = 'sheetai.workflowDraft';
const HELLO: Msg = {
  id: 'hello',
  role: 'assistant',
  content:
    'Tell me what should happen, in your own words. For example:\n\n' +
    '*“When orders@nordicfoods.no emails order confirmations, add each order to my Sales sheet, ' +
    'skip ones I already have, and hold any where the ship date is before the order date.”*',
};

const btn =
  'h-9 px-3.5 rounded-lg border border-border bg-white text-[13px] text-text-secondary hover:bg-hover disabled:opacity-40';
const btnPrimary =
  'h-9 px-4 rounded-lg bg-brand text-white text-[13px] font-medium hover:bg-brand-hover disabled:opacity-40';
const label = 'text-[10.5px] font-semibold tracking-wider text-text-muted';
const n = (v: number | undefined) => (v ?? 0).toLocaleString();
const rowsN = (v: number) => `${n(v)} ${v === 1 ? 'row' : 'rows'}`;

const load = (): { draft: Draft; messages: Msg[]; sampleName: string | null; sampleCols: string[] } => {
  try {
    const raw = JSON.parse(localStorage.getItem(STORE) || 'null');
    if (raw?.draft)
      return {
        draft: { ...EMPTY, ...raw.draft },
        messages: raw.messages?.length ? raw.messages : [HELLO],
        sampleName: raw.sampleName ?? null,
        sampleCols: raw.sampleCols ?? [],
      };
  } catch {
    /* unreadable: start clean */
  }
  return { draft: EMPTY, messages: [HELLO], sampleName: null, sampleCols: [] };
};

export const BuilderPage = () => {
  const navigate = useNavigate();
  const { projects, fetchProjects } = useProjectStore();
  const initial = useMemo(load, []);
  const [draft, setDraft] = useState<Draft>(initial.draft);
  const [messages, setMessages] = useState<Msg[]>(initial.messages);
  const [sampleName, setSampleName] = useState<string | null>(initial.sampleName);
  // The example file's own column names: what a target column can be filled from.
  const [sampleCols, setSampleCols] = useState<string[]>(initial.sampleCols);
  const [showMatch, setShowMatch] = useState(false);
  const [input, setInput] = useState('');
  const [running, setRunning] = useState(false);
  const [targetCols, setTargetCols] = useState<string[]>([]);
  const [tried, setTried] = useState<TryResult | null>(null);
  const [trying, setTrying] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [activating, setActivating] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [mailbox, setMailbox] = useState<string | null>(null);
  const [newSender, setNewSender] = useState('');
  const [newRule, setNewRule] = useState('');
  const [addingRule, setAddingRule] = useState(false);
  const abortRef = useRef<AbortController | null>(null);
  const bottomRef = useRef<HTMLDivElement | null>(null);
  const fileRef = useRef<HTMLInputElement | null>(null);
  // Say what the try found in the conversation once, after the next try.
  const announce = useRef(false);

  useEffect(() => {
    fetchProjects();
    inboxStatus().then((s) => setMailbox(s.configured ? s.mailbox : null)).catch(() => undefined);
    return () => abortRef.current?.abort();
  }, [fetchProjects]);

  useEffect(() => {
    try {
      localStorage.setItem(
        STORE,
        JSON.stringify({ draft, sampleName, sampleCols, messages: messages.filter((m) => !m.live).slice(-40) })
      );
    } catch {
      /* storage full or unavailable: the draft still works this session */
    }
  }, [draft, messages, sampleName, sampleCols]);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [messages]);

  const sheets = useMemo(
    () => projects.flatMap((p) => p.sheets.map((s) => ({ id: s.id, label: `${p.name} / ${s.name}`, name: s.name }))),
    [projects]
  );
  const target = sheets.find((s) => s.id === draft.target_sheet_id) ?? null;

  useEffect(() => {
    setTargetCols([]);
    if (!draft.target_sheet_id) return;
    let cancelled = false;
    sheetColumns(draft.target_sheet_id)
      .then((c) => !cancelled && setTargetCols(c))
      .catch(() => !cancelled && setTargetCols([]));
    return () => {
      cancelled = true;
    };
  }, [draft.target_sheet_id]);

  // Run the draft on the example whenever either changes.
  const ruleSig = draft.rules.map((r) => `${r.id}:${r.predicate_sql}`).join('|');
  useEffect(() => {
    if (!draft.target_sheet_id || !draft.sample_sheet_id) {
      setTried(null);
      return;
    }
    let cancelled = false;
    setTrying(true);
    api
      .post('/api/workflow-builder/try', {
        target_sheet_id: draft.target_sheet_id,
        sample_sheet_id: draft.sample_sheet_id,
        dedupe_key: draft.dedupe_key,
        rules: draft.rules,
        mapping: draft.mapping,
      })
      .then((r) => {
        if (cancelled) return;
        const t: TryResult = r.data;
        setTried(t);
        setError(null);
        if (announce.current) {
          announce.current = false;
          setMessages((prev) => [...prev, {
            id: crypto.randomUUID(), role: 'assistant',
            content:
              `Tried on **${sampleName ?? 'the example'}** (${rowsN(t.rows_in)}): ` +
              `**${n(t.plan.landing)}** would be added, **${n(t.plan.duplicates)}** skipped as already in ` +
              `${t.sheet_name}, **${n(t.plan.held)}** held. Nothing was added.`,
          }]);
        }
      })
      .catch((e) => {
        if (cancelled) return;
        setTried(null);
        if (e?.response?.status === 410) setDraft((d) => ({ ...d, sample_sheet_id: null }));
        setError(workflowError(e));
      })
      .finally(() => !cancelled && setTrying(false));
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [draft.target_sheet_id, draft.sample_sheet_id, draft.dedupe_key.join('|'), ruleSig, JSON.stringify(draft.mapping)]);

  // ── Conversation ───────────────────────────────────────────────────────────
  const send = async (text: string) => {
    const message = text.trim();
    if (!message || running) return;
    setInput('');
    setRunning(true);
    setError(null);
    const history = messages
      .filter((m) => m.id !== 'hello' && !m.isError && m.content)
      .map((m) => ({ role: m.role, content: m.content }));
    const liveId = crypto.randomUUID();
    setMessages((prev) => [
      ...prev.map((m) => ({ ...m, quick: undefined })),
      { id: crypto.randomUUID(), role: 'user', content: message },
      { id: liveId, role: 'assistant', content: '', live: true, status: 'Thinking…' },
    ]);
    const patch = (fn: (m: Msg) => Msg) =>
      setMessages((prev) => prev.map((m) => (m.id === liveId ? fn(m) : m)));
    abortRef.current = new AbortController();
    let done: any = null;
    let failure: string | null = null;
    try {
      await streamEventsFrom(
        '/api/workflow-builder/chat',
        { message, history, draft },
        abortRef.current.signal,
        (ev) => {
          if (ev.type === 'status') patch((m) => ({ ...m, status: ev.text }));
          else if (ev.type === 'text') patch((m) => ({ ...m, content: m.content + ev.text }));
          else if (ev.type === 'reset') patch((m) => ({ ...m, content: '' }));
          else if (ev.type === 'done') done = ev.response;
          else if (ev.type === 'error') failure = ev.detail || `error ${ev.status}`;
        }
      );
      if (failure || !done) throw new Error(failure || 'The reply stopped before it finished.');
      const notes: string[] = done.notes ?? [];
      patch((m) => ({
        ...m,
        live: false,
        content: (done.explanation || 'Updated.') + (notes.length ? `\n\n${notes.map((x) => `- ${x}`).join('\n')}` : ''),
        quick: done.quick_replies ?? [],
      }));
      if (done.draft) {
        announce.current = !!done.draft.sample_sheet_id;
        if (!done.draft.sample_sheet_id) setSampleName(null);
        setDraft({ ...EMPTY, ...done.draft });
      }
    } catch (e: any) {
      if (e?.name === 'AbortError') return;
      patch((m) => ({ ...m, live: false, isError: true, content: `Sorry, something went wrong: ${e?.message || 'no reply'}` }));
    } finally {
      setRunning(false);
    }
  };

  // ── Edits made by hand ─────────────────────────────────────────────────────
  const addSender = () => {
    const s = newSender.trim().toLowerCase();
    if (!s) return;
    if (!/^(@[\w.-]+\.\w+|[\w.+-]+@[\w.-]+\.\w+)$/.test(s)) {
      setError(`"${s}" is not an email address. Use name@company.com, or @company.com for anyone there.`);
      return;
    }
    setError(null);
    setNewSender('');
    if (!draft.senders.includes(s)) setDraft({ ...draft, senders: [...draft.senders, s] });
  };

  const addRule = async () => {
    const text = newRule.trim();
    if (!text || !draft.target_sheet_id) return;
    setAddingRule(true);
    setError(null);
    try {
      const r = await api.post('/api/workflow-builder/rule', {
        text, target_sheet_id: draft.target_sheet_id, sample_sheet_id: draft.sample_sheet_id,
      });
      setDraft((d) => ({ ...d, rules: [...d.rules, r.data] }));
      setNewRule('');
    } catch (e) {
      setError(workflowError(e));
    } finally {
      setAddingRule(false);
    }
  };

  const discardSample = useCallback(async (id: string | null) => {
    if (id) await api.delete(`/api/workflow-builder/sample/${id}`).catch(() => undefined);
  }, []);

  const uploadSample = async (file: File | undefined) => {
    if (!file || !draft.target_sheet_id) return;
    setUploading(true);
    setError(null);
    try {
      const form = new FormData();
      form.append('file', file);
      form.append('target_sheet_id', draft.target_sheet_id);
      form.append('instructions', draft.instructions);
      const r = await api.post('/api/workflow-builder/sample', form, {
        headers: { 'Content-Type': 'multipart/form-data' },
      });
      await discardSample(draft.sample_sheet_id);
      // Which of the file's columns fills which column of the sheet. Same
      // names match on their own; the AI proposes the rest, and it is shown
      // for correction rather than applied out of sight.
      let mapping: Record<string, string> = {};
      let cols: string[] = r.data.columns ?? [];
      let matchNote = '';
      try {
        const m = await api.post('/api/workflow-builder/mapping', {
          target_sheet_id: draft.target_sheet_id,
          sample_sheet_id: r.data.sample_sheet_id,
        });
        cols = m.data.incoming_columns ?? cols;
        mapping = Object.fromEntries(
          Object.entries(m.data.proposed as Record<string, string>).map(([t, c]) => [t, asExpr(c)])
        );
        const proposed = Object.entries(m.data.proposed as Record<string, string>);
        if (proposed.length) {
          matchNote =
            `The file's column names differ from the sheet's, so I matched ${proposed.length} of them: ` +
            proposed.slice(0, 6).map(([t, c]) => `“${c}” → ${t}`).join(', ') +
            (proposed.length > 6 ? ', …' : '') +
            '. Check them under **See column match**.';
          setShowMatch(true);
        }
        if ((m.data.unfilled ?? []).length)
          matchNote += ` I could not find anything for: ${m.data.unfilled.join(', ')} — these would be left blank.`;
      } catch {
        /* no proposal: same-named columns still match, the rest can be set by hand */
      }
      // A check runs on the INCOMING file, so it has to name that file's
      // columns. Checks written before this file was known name the sheet's
      // columns; where the names differ they are written again, same words.
      let rules = draft.rules;
      if (Object.keys(mapping).length && rules.length) {
        const rewritten: DraftRule[] = [];
        for (const rule of rules) {
          try {
            const w = await api.post('/api/workflow-builder/rule', {
              text: rule.text || rule.name,
              target_sheet_id: draft.target_sheet_id,
              sample_sheet_id: r.data.sample_sheet_id,
            });
            rewritten.push(w.data);
          } catch (e) {
            rewritten.push({ ...rule, predicate_sql: '', problem: workflowError(e) });
          }
        }
        rules = rewritten;
      }
      if (matchNote)
        setMessages((prev) => [...prev, { id: crypto.randomUUID(), role: 'assistant', content: matchNote }]);
      announce.current = true;
      setSampleName(r.data.filename);
      setSampleCols(cols);
      setDraft((d) => ({ ...d, sample_sheet_id: r.data.sample_sheet_id, mapping, rules }));
    } catch (e) {
      setError(workflowError(e));
    } finally {
      setUploading(false);
      if (fileRef.current) fileRef.current.value = '';
    }
  };

  const startOver = async () => {
    abortRef.current?.abort();
    await discardSample(draft.sample_sheet_id);
    setDraft(EMPTY);
    setMessages([HELLO]);
    setSampleName(null);
    setSampleCols([]);
    setTried(null);
    setError(null);
  };

  const usable = draft.rules.filter((r) => r.predicate_sql);
  const broken = draft.rules.filter((r) => !r.predicate_sql);
  const canActivate = !!draft.name.trim() && !!draft.target_sheet_id && broken.length === 0;

  const activate = async () => {
    if (!canActivate || !draft.target_sheet_id) return;
    setActivating(true);
    setError(null);
    try {
      const w = await createPipeline({
        name: draft.name.trim(),
        targets: [{ sheet_id: draft.target_sheet_id, mapping: draft.mapping, dedupe_key: draft.dedupe_key }],
        rules: usable.map(({ problem: _p, sample_check: _s, ...r }) => r),
        auto_land: draft.auto_land === true,
        instructions: draft.instructions,
        email_enabled: draft.senders.length > 0,
        allowed_senders: draft.senders,
      });
      await discardSample(draft.sample_sheet_id);
      localStorage.removeItem(STORE);
      navigate(`/workflows/${w.id}`);
    } catch (e) {
      setError(workflowError(e));
      setActivating(false);
    }
  };

  // ── Dots: one per example row, per check ───────────────────────────────────
  const dots = (state: (r: TryResult['rows'][number]) => 'pass' | 'skip' | 'held') =>
    tried && (
      <span className="flex items-center gap-[3px] flex-wrap max-w-[260px]">
        {tried.rows.map((r) => {
          const s = state(r);
          return (
            <span
              key={r.rowid}
              className={`w-2.5 h-2.5 rounded-[3px] ${
                s === 'held' ? 'bg-[#D97706]' : s === 'skip' ? 'bg-[#94A3B8]' : 'bg-[#CFE9D8]'
              }`}
            />
          );
        })}
      </span>
    );
  const failingOf = (id?: string) => tried?.rules.find((r) => r.id === id)?.failing ?? 0;

  return (
    <div className="flex flex-1 min-h-0 min-w-0">
      {/* ── The draft ─────────────────────────────────────────────────────── */}
      <div className="flex-1 min-w-0 overflow-y-auto">
        <div className="px-9 py-7 max-w-[1280px]">
          <div className="flex items-center gap-3">
            <div className="flex-1 text-[12.5px] text-text-muted">
              <button onClick={() => navigate('/workflows')} className="hover:text-text-primary">Workflows</button>
              <span className="mx-1.5">›</span>
              <span className="text-text-primary">New workflow</span>
            </div>
            <span className="text-[11.5px] text-text-secondary border border-border rounded-full px-2.5 py-0.5 bg-white">
              Draft · not running
            </span>
          </div>

          <input
            value={draft.name}
            onChange={(e) => setDraft({ ...draft, name: e.target.value })}
            placeholder="Name this workflow"
            className="mt-2 w-full bg-transparent text-[24px] font-semibold text-text-primary outline-none placeholder:text-text-muted"
          />
          <p className="text-[13px] text-text-secondary">
            Here's what I understood from our chat — correct anything, then activate.
          </p>

          <div className="flex items-center gap-2 mt-4">
            <button className={btnPrimary} disabled={!canActivate || activating} onClick={activate}>
              {activating ? 'Activating…' : 'Activate workflow'}
            </button>
            <button className={btn} onClick={startOver}>Start over</button>
            <button className="text-[12.5px] text-text-muted hover:text-text-primary ml-2" onClick={() => navigate('/workflows?form=1')}>
              or set it up with a form
            </button>
          </div>

          {error && (
            <div className="mt-4 text-[12.5px] text-accent-red-text bg-accent-red-bg rounded-lg px-3 py-2">{error}</div>
          )}

          <div className="mt-4 bg-brand-light border border-[#D6E2FF] rounded-xl px-4 py-3 text-[13px] text-text-primary">
            Nothing runs or adds rows until you activate.
            {tried && ` The checks below were tried on the ${rowsN(tried.rows_in)} of ${sampleName ?? 'your example file'}.`}
            {!draft.target_sheet_id && ' Start by saying which sheet the rows should go into.'}
            {broken.length > 0 && ` ${broken.length === 1 ? 'One check' : `${broken.length} checks`} could not be written yet — see below.`}
          </div>

          {/* Four cards */}
          <div className="mt-4 grid grid-cols-1 md:grid-cols-2 gap-3">
            <div className="bg-white border border-border rounded-xl px-5 py-4">
              <div className={label}>FILES COME FROM</div>
              <div className="mt-2 text-[14px] font-semibold text-text-primary">
                {draft.senders.length ? 'Emails from' : 'Files you drop in by hand'}
              </div>
              <div className="flex flex-wrap gap-1.5 mt-2">
                {draft.senders.map((s) => (
                  <span key={s} className="flex items-center gap-1 text-[12.5px] font-mono bg-primary border border-border rounded-md pl-2 pr-1 py-0.5">
                    {s}
                    <button onClick={() => setDraft({ ...draft, senders: draft.senders.filter((x) => x !== s) })} className="text-text-muted hover:text-accent-red-text">
                      <X size={12} />
                    </button>
                  </span>
                ))}
              </div>
              <div className="flex gap-2 mt-2">
                <input
                  value={newSender}
                  onChange={(e) => setNewSender(e.target.value)}
                  onKeyDown={(e) => e.key === 'Enter' && addSender()}
                  placeholder="add a sender: name@company.com"
                  className="flex-1 h-8 px-2 rounded-md border border-border text-[12.5px] outline-none focus:border-brand"
                />
                <button className={`${btn} h-8`} onClick={addSender}>Add</button>
              </div>
              <div className="text-[11.5px] text-text-muted mt-2">
                {draft.senders.length
                  ? mailbox
                    ? `They keep writing to your normal address, ${mailbox}. PDFs, Excel, CSV and photos are read.`
                    : 'No inbox is connected yet, so email will not arrive until one is.'
                  : 'With no senders listed, files are added by dropping them on the workflow.'}
              </div>
            </div>

            <div className="bg-white border border-border rounded-xl px-5 py-4">
              <div className={label}>ROWS GO INTO</div>
              <select
                value={draft.target_sheet_id ?? ''}
                onChange={(e) => {
                  const id = e.target.value || null;
                  if (id !== draft.target_sheet_id) {
                    discardSample(draft.sample_sheet_id);
                    setSampleName(null);
                    setSampleCols([]);
                    setDraft({ ...draft, target_sheet_id: id, dedupe_key: [], sample_sheet_id: null, mapping: {} });
                  }
                }}
                className="mt-2 w-full h-9 rounded-lg border border-border bg-white px-2.5 text-[13.5px] font-semibold text-text-primary outline-none focus:border-brand"
              >
                <option value="">Pick one of your sheets…</option>
                {sheets.map((s) => (
                  <option key={s.id} value={s.id}>{s.label}</option>
                ))}
              </select>
              <div className="text-[12px] text-text-secondary mt-2">
                {target ? `${targetCols.length} columns` : 'Rows are added in this sheet’s columns.'}
                {tried && (
                  <span className="text-accent-green-text">
                    {' '}· {tried.plan.columns_filled.length} of {tried.plan.columns_filled.length + tried.plan.columns_empty.length} matched in the example
                  </span>
                )}
              </div>
              {tried && tried.plan.columns_empty.length > 0 && (
                <div className="text-[11.5px] text-accent-amber-text mt-1">
                  Not in the example file: {tried.plan.columns_empty.join(', ')} — these would be left blank.
                </div>
              )}
              {target && (
                <button
                  className="mt-2 text-[12.5px] text-brand-text font-medium hover:underline"
                  onClick={() => setShowMatch(!showMatch)}
                >
                  {showMatch ? 'Hide column match' : 'See column match'}
                  {Object.keys(draft.mapping).length > 0 && ` · ${Object.keys(draft.mapping).length} set`}
                </button>
              )}
              {showMatch && target && (
                <div className="mt-2 border border-border rounded-lg overflow-hidden">
                  {sampleCols.length === 0 ? (
                    <div className="px-3 py-2.5 text-[12px] text-text-muted">
                      Columns with the same name match on their own. Drop an example file below and I will match
                      the ones named differently — you can correct them here.
                    </div>
                  ) : (
                    <div className="max-h-[260px] overflow-y-auto">
                      {targetCols.map((t) => {
                        const same = sampleCols.find((c) => c.trim().toLowerCase() === t.trim().toLowerCase());
                        const chosen = fromExpr(draft.mapping[t]);
                        return (
                          <div key={t} className="flex items-center gap-2 px-3 py-1.5 border-t border-border first:border-t-0 text-[12.5px]">
                            <span className="w-[42%] truncate text-text-primary" title={t}>{t}</span>
                            <span className="text-text-muted">←</span>
                            <select
                              value={chosen || (same ? '__same__' : '')}
                              onChange={(e) => {
                                const v = e.target.value;
                                const next = { ...draft.mapping };
                                if (!v || v === '__same__') delete next[t];
                                else next[t] = asExpr(v);
                                setDraft({ ...draft, mapping: next });
                              }}
                              className={`flex-1 min-w-0 h-7 rounded-md border px-1.5 text-[12px] outline-none ${
                                chosen || same ? 'border-border text-text-primary' : 'border-accent-amber-text/40 text-accent-amber-text'
                              }`}
                            >
                              {same ? (
                                <option value="__same__">{same} (same name)</option>
                              ) : (
                                <option value="">(nothing — left blank)</option>
                              )}
                              {sampleCols.filter((c) => c !== same).map((c) => (
                                <option key={c} value={c}>{c}</option>
                              ))}
                            </select>
                          </div>
                        );
                      })}
                    </div>
                  )}
                </div>
              )}
            </div>

            <div className="bg-white border border-border rounded-xl px-5 py-4">
              <div className={label}>WHEN IT RUNS</div>
              <div className="mt-2 text-[14px] font-semibold text-text-primary">
                {draft.senders.length ? 'Whenever an email from them arrives' : 'When you drop a file on it'}
              </div>
              <div className="text-[11.5px] text-text-muted mt-1">
                {draft.senders.length ? 'The inbox is checked every few minutes. You can also drop files in.' : 'Add a sender to have it run on incoming email.'}
              </div>
            </div>

            <div className="bg-white border border-border rounded-xl px-5 py-4">
              <div className={label}>ADDING ROWS</div>
              <div className="mt-2 inline-flex bg-primary border border-border rounded-lg p-0.5">
                {[
                  { v: true, t: 'Automatically' },
                  { v: false, t: 'After I check the counts' },
                ].map((o) => (
                  <button
                    key={o.t}
                    onClick={() => setDraft({ ...draft, auto_land: o.v })}
                    className={`px-3.5 h-8 rounded-md text-[12.5px] font-medium ${
                      draft.auto_land === o.v ? 'bg-white shadow-sm text-text-primary' : 'text-text-secondary'
                    }`}
                  >
                    {o.t}
                  </button>
                ))}
              </div>
              <div className="text-[11.5px] text-text-muted mt-2">
                {draft.auto_land === null
                  ? 'Not chosen yet — it will wait for you unless you pick Automatically.'
                  : draft.auto_land
                    ? 'Rows that pass every check go straight in. Held rows still wait for you.'
                    : 'You get one card per file, and nothing is added until you click.'}
              </div>
            </div>
          </div>

          {/* Checks */}
          <div className="mt-4 bg-white border border-border rounded-xl overflow-hidden">
            <div className="flex items-center gap-3 px-5 py-3.5 border-b border-border">
              <span className="text-[14px] font-semibold text-text-primary">Checks on every row</span>
              <span className="text-[12px] text-text-muted flex-1">
                {tried ? `How each would behave on the ${rowsN(tried.rows_in)} of your example` : 'Drop an example file below to see how each behaves'}
              </span>
              {tried && (
                <span className="flex items-center gap-3 text-[11.5px] text-text-muted">
                  <span className="flex items-center gap-1"><span className="w-2.5 h-2.5 rounded-[3px] bg-[#CFE9D8]" /> passes</span>
                  <span className="flex items-center gap-1"><span className="w-2.5 h-2.5 rounded-[3px] bg-[#94A3B8]" /> skipped</span>
                  <span className="flex items-center gap-1"><span className="w-2.5 h-2.5 rounded-[3px] bg-[#D97706]" /> held</span>
                </span>
              )}
              {trying && <Loader2 size={14} className="animate-spin text-text-muted" />}
            </div>

            {/* Duplicates */}
            <div className="flex items-center gap-4 px-5 py-3.5 border-b border-border">
              <span className="w-6 h-6 rounded-md bg-primary text-[12px] font-semibold text-text-secondary flex items-center justify-center shrink-0">1</span>
              <div className="flex-1 min-w-0">
                <div className="text-[13.5px] font-medium text-text-primary">Skip rows I already have</div>
                <div className="flex items-center gap-2 text-[12px] text-text-muted mt-0.5">
                  Same
                  <select
                    value={draft.dedupe_key[0] ?? ''}
                    onChange={(e) => setDraft({ ...draft, dedupe_key: e.target.value ? [e.target.value] : [] })}
                    disabled={!targetCols.length}
                    className="h-7 rounded-md border border-border bg-white px-1.5 text-[12px] text-text-primary outline-none"
                  >
                    <option value="">(no duplicate check)</option>
                    {targetCols.map((c) => (
                      <option key={c} value={c}>{c}</option>
                    ))}
                  </select>
                  {target ? `already in ${target.name}` : ''}
                </div>
              </div>
              {draft.dedupe_key.length > 0 && dots((r) => (r.status === 'duplicate' ? 'skip' : 'pass'))}
              {tried && draft.dedupe_key.length > 0 && (
                <span className="w-[130px] text-right text-[12.5px] font-medium text-text-primary">
                  Would skip {n(tried.plan.duplicates)} of {n(tried.rows_in)}
                </span>
              )}
            </div>

            {draft.rules.map((r, i) => (
              <div key={r.id ?? i} className="flex items-center gap-4 px-5 py-3.5 border-b border-border">
                <span className="w-6 h-6 rounded-md bg-primary text-[12px] font-semibold text-text-secondary flex items-center justify-center shrink-0">{i + 2}</span>
                <div className="flex-1 min-w-0">
                  <div className="text-[13.5px] font-medium text-text-primary">{r.text || r.name}</div>
                  {r.problem ? (
                    <div className="text-[12px] text-accent-red-text mt-0.5">Could not be written: {r.problem}</div>
                  ) : (
                    <div className="text-[12px] text-text-muted mt-0.5">Hold the row and tell me why</div>
                  )}
                </div>
                {r.predicate_sql && dots((row) => (row.failed?.some((f) => f.rule_id === r.id) ? 'held' : 'pass'))}
                {tried && r.predicate_sql && (
                  <span className={`w-[130px] text-right text-[12.5px] font-medium ${failingOf(r.id) ? 'text-accent-amber-text' : 'text-text-primary'}`}>
                    Would hold {n(failingOf(r.id))} of {n(tried.rows_in)}
                  </span>
                )}
                <button
                  onClick={() => setDraft({ ...draft, rules: draft.rules.filter((x) => x !== r) })}
                  className="p-1 text-text-muted hover:text-accent-red-text"
                  title="Remove this check"
                >
                  <X size={14} />
                </button>
              </div>
            ))}

            <div className="flex items-center gap-2 px-5 py-3">
              <Plus size={14} className="text-text-muted" />
              <input
                value={newRule}
                onChange={(e) => setNewRule(e.target.value)}
                onKeyDown={(e) => e.key === 'Enter' && addRule()}
                disabled={!draft.target_sheet_id || addingRule}
                placeholder={draft.target_sheet_id ? 'Add a check, e.g. units sold must be above zero' : 'Pick the sheet first, then add checks'}
                className="flex-1 h-8 text-[13px] outline-none placeholder:text-text-muted disabled:bg-transparent"
              />
              {newRule.trim() && (
                <button className={`${btn} h-8`} onClick={addRule} disabled={addingRule}>
                  {addingRule ? 'Writing…' : 'Add check'}
                </button>
              )}
            </div>

            {tried && (
              <div className="flex items-center gap-2 px-5 py-3 bg-primary border-t border-border text-[12.5px]">
                <span className="font-medium text-text-primary mr-1">Result on these {rowsN(tried.rows_in)}:</span>
                <span className="rounded-full px-2.5 py-0.5 bg-accent-green-light text-accent-green-text">{n(tried.plan.landing)} would be added</span>
                <span className="rounded-full px-2.5 py-0.5 bg-hover text-text-secondary">{n(tried.plan.duplicates)} skipped as duplicates</span>
                <span className="rounded-full px-2.5 py-0.5 bg-accent-amber-bg text-accent-amber-text">{n(tried.plan.held)} held back</span>
              </div>
            )}
          </div>

          {/* Example file */}
          <div className="mt-4 bg-white border border-border rounded-xl overflow-hidden">
            <div className="flex items-center gap-3 px-5 py-3.5">
              <span className="text-[14px] font-semibold text-text-primary">Test data</span>
              <span className="text-[12px] text-text-muted flex-1">
                {tried
                  ? `${sampleName} · ${tried.rows.length < tried.rows_in ? `first ${tried.rows.length} of ` : ''}${rowsN(tried.rows_in)} · nothing here is added`
                  : 'One example of the files this workflow will get'}
              </span>
              <input ref={fileRef} type="file" accept=".csv,.xlsx,.xls,.pdf,.png,.jpg,.jpeg,.webp" className="hidden" onChange={(e) => uploadSample(e.target.files?.[0])} />
              {draft.sample_sheet_id && (
                <button
                  className="text-[12.5px] text-text-muted hover:text-accent-red-text"
                  onClick={() => {
                    discardSample(draft.sample_sheet_id);
                    setSampleName(null);
                    setSampleCols([]);
                    setDraft({ ...draft, sample_sheet_id: null, mapping: {} });
                  }}
                >
                  Remove
                </button>
              )}
              <button className={`${btn} h-8`} disabled={!draft.target_sheet_id || uploading} onClick={() => fileRef.current?.click()}>
                <Upload size={13} className="inline mr-1.5 -mt-0.5" />
                {uploading ? 'Reading…' : draft.sample_sheet_id ? 'Use another file' : 'Choose an example file'}
              </button>
            </div>
            {!tried && (
              <div
                onDragOver={(e) => e.preventDefault()}
                onDrop={(e) => {
                  e.preventDefault();
                  uploadSample(e.dataTransfer.files?.[0]);
                }}
                className="mx-5 mb-5 border border-dashed border-border rounded-lg px-4 py-6 text-center text-[13px] text-text-secondary"
              >
                {draft.target_sheet_id
                  ? 'Drop one example file here to see exactly what this workflow would do with it. Nothing is added.'
                  : 'Pick the sheet first; then drop an example file here to try the workflow on it.'}
              </div>
            )}
            {tried && (
              <div className="overflow-x-auto border-t border-border">
                <table className="w-full text-[12.5px]">
                  <thead>
                    <tr className="bg-primary text-text-muted text-[11px] tracking-wider">
                      <th className="text-left font-semibold px-4 py-2">WOULD BE</th>
                      {tried.columns.map((c) => (
                        <th key={c} className="text-left font-semibold px-3 py-2 whitespace-nowrap">{c.toUpperCase()}</th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {tried.rows.map((r) => {
                      const flagged = new Set(r.failed?.flatMap((f) => f.columns));
                      return (
                        <tr key={r.rowid} className="border-t border-border">
                          <td className="px-4 py-2 whitespace-nowrap">
                            <span
                              className={`text-[11.5px] rounded-full px-2 py-0.5 ${
                                r.status === 'add' ? 'bg-accent-green-light text-accent-green-text'
                                : r.status === 'held' ? 'bg-accent-amber-bg text-accent-amber-text'
                                : 'bg-hover text-text-secondary'
                              }`}
                              title={r.status === 'held' ? r.failed?.map((f) => f.text).join('; ') : undefined}
                            >
                              {r.status === 'add' ? 'added' : r.status === 'held' ? 'held' : 'duplicate'}
                            </span>
                          </td>
                          {tried.columns.map((c) => (
                            <td key={c} className="px-3 py-2 whitespace-nowrap text-text-primary">
                              <span className={r.status === 'held' && flagged.has(c) ? 'bg-accent-amber-bg text-accent-amber-text rounded px-1.5 py-0.5' : ''}>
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
            )}
          </div>
        </div>
      </div>

      {/* ── The conversation ──────────────────────────────────────────────── */}
      <aside className="w-[380px] shrink-0 border-l border-border bg-white flex flex-col min-h-0">
        <div className="h-14 flex items-center px-3.5 border-b border-border shrink-0 gap-2.5">
          <span className="w-8 h-8 rounded-lg bg-brand flex items-center justify-center shrink-0">
            <Sparkles size={15} className="text-white" />
          </span>
          <span className="leading-tight">
            <span className="block text-[13px] font-semibold text-text-primary">Describe your workflow</span>
            <span className="block text-[11px] text-text-muted">Say it in plain English · change it any time</span>
          </span>
        </div>
        <div className="flex-1 overflow-y-auto px-3 py-3 flex flex-col gap-3">
          {messages.map((m) =>
            m.role === 'user' ? (
              <div key={m.id} className="flex justify-end">
                <div className="max-w-[88%] bg-brand text-white rounded-[10px_10px_2px_10px] px-3 py-2 text-[12.5px] leading-[19px]">{m.content}</div>
              </div>
            ) : (
              <div key={m.id} className="flex flex-col gap-2 max-w-[94%]">
                <div className={`bg-primary border border-border rounded-[10px_10px_10px_2px] px-3 py-2 text-[12.5px] leading-[19px] ${m.isError ? 'text-red-600' : ''}`}>
                  {m.live && !m.content ? (
                    <span className="flex items-center gap-1.5 italic text-text-muted">
                      <span className="w-2.5 h-2.5 rounded-full border-[1.5px] border-brand border-t-transparent animate-spin" />
                      {m.status}
                    </span>
                  ) : (
                    <MarkdownMessage content={m.content} />
                  )}
                  {m.live && m.content && m.status === 'Writing the checks…' && (
                    <span className="block mt-1 italic text-[11.5px] text-text-muted">Writing the checks…</span>
                  )}
                </div>
                {m.quick && m.quick.length > 0 && !running && (
                  <div className="flex flex-wrap gap-1.5">
                    {m.quick.map((q) => (
                      <button key={q} onClick={() => send(q)} className="text-[12px] text-brand-text border border-[#C9D8FF] bg-white rounded-full px-3 py-1 hover:bg-brand-light">
                        {q}
                      </button>
                    ))}
                  </div>
                )}
              </div>
            )
          )}
          <div ref={bottomRef} />
        </div>
        <div className="border-t border-border shrink-0 p-2">
          <div className="flex items-end gap-1.5 bg-white border border-border rounded-lg px-2 py-1.5 focus-within:border-brand">
            <textarea
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter' && !e.shiftKey) {
                  e.preventDefault();
                  send(input);
                }
              }}
              rows={2}
              placeholder="Tell me what to change — e.g. “also hold orders above ₹1 lakh”"
              className="flex-1 bg-transparent outline-none resize-none text-[12.5px] leading-[20px] text-text-primary placeholder:text-text-muted max-h-[140px]"
            />
            <button
              className="w-[28px] h-[28px] rounded-md bg-brand hover:bg-brand-hover text-white flex items-center justify-center shrink-0 disabled:opacity-30"
              onClick={() => send(input)}
              disabled={running || !input.trim()}
              title="Send"
            >
              <Send size={13} />
            </button>
          </div>
          <div className="text-[10.5px] text-text-muted text-center mt-1.5">
            Every change shows up on the left before it takes effect
          </div>
        </div>
      </aside>
    </div>
  );
};
