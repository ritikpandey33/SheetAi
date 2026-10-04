/**
 * UploadLinkPage — the page a supplier opens from an upload link. No account.
 *
 * They drop a file; it is checked at once against the workflow's rules. Clean:
 * accepted. Problems: each one is shown (the check, the line, the values), and
 * nothing has been sent — they upload a corrected file, or send this one anyway
 * with a note. Their earlier uploads through this link are listed below.
 *
 * Talks to `/api/public/upload/{token}` with plain fetch: there is no session
 * here, and the app's API client would redirect to the login page on a 401.
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { useParams } from 'react-router-dom';
import { Check, FileText, Loader2, Lock, Upload } from 'lucide-react';

interface Info {
  company: string;
  label: string;
  accepts: string[];
  max_mb: number;
  checks: string[];
  duplicate_key: string[];
  previous: { filename: string | null; at: string | null; result: string }[];
}
interface Outcome {
  accepted: boolean;
  error: string | null;
  problems: { line: number | null; check: string; values: Record<string, string | null> }[];
  rows?: number;
  good?: number;
  held?: number;
  already_received?: number;
  with_note?: boolean;
}

const API = `${import.meta.env.VITE_API_URL || ''}/api/public/upload`;
const when = (iso: string | null) =>
  iso ? new Date(`${iso}Z`).toLocaleString(undefined, { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }) : '';
const lines = (v: number) => `${v.toLocaleString()} ${v === 1 ? 'line' : 'lines'}`;

export const UploadLinkPage = () => {
  const { token } = useParams();
  const [info, setInfo] = useState<Info | null>(null);
  const [missing, setMissing] = useState(false);
  const [file, setFile] = useState<File | null>(null);
  const [busy, setBusy] = useState(false);
  const [outcome, setOutcome] = useState<Outcome | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [noting, setNoting] = useState(false);
  const [note, setNote] = useState('');
  const [over, setOver] = useState(false);
  const inputRef = useRef<HTMLInputElement | null>(null);

  const loadInfo = useCallback(async () => {
    try {
      const r = await fetch(`${API}/${token}`);
      if (!r.ok) {
        setMissing(true);
        return;
      }
      setInfo(await r.json());
    } catch {
      setError('Could not reach the server. Check your connection and reload.');
    }
  }, [token]);

  useEffect(() => {
    loadInfo();
  }, [loadInfo]);

  const send = async (f: File, sendAnyway = false) => {
    setBusy(true);
    setError(null);
    try {
      const form = new FormData();
      form.append('file', f);
      if (sendAnyway) {
        form.append('send_anyway', 'true');
        form.append('note', note);
      }
      const r = await fetch(`${API}/${token}`, { method: 'POST', body: form });
      const body = await r.json().catch(() => ({}));
      if (!r.ok) {
        setOutcome(null);
        setError(typeof body.detail === 'string' ? body.detail : 'That file could not be accepted.');
        return;
      }
      setOutcome(body);
      setNoting(false);
      if (body.accepted) {
        setNote('');
        loadInfo();
      }
    } catch {
      setError('The upload did not get through. Check your connection and try again.');
    } finally {
      setBusy(false);
      if (inputRef.current) inputRef.current.value = '';
    }
  };

  const pick = (f: File | undefined) => {
    if (!f) return;
    setFile(f);
    setOutcome(null);
    send(f);
  };

  if (missing) {
    return (
      <div className="min-h-screen bg-primary flex items-center justify-center px-6">
        <div className="bg-white border border-border rounded-xl px-8 py-10 text-center max-w-[440px]">
          <div className="text-[17px] font-semibold text-text-primary">This upload link is not active</div>
          <div className="text-[13.5px] text-text-secondary mt-2">
            It may have been switched off or replaced. Ask the person who sent it to you for a new link.
          </div>
        </div>
      </div>
    );
  }
  if (!info) {
    return (
      <div className="min-h-screen bg-primary flex items-center justify-center text-[13px] text-text-muted gap-2">
        {error ?? (<><Loader2 size={16} className="animate-spin" /> Loading…</>)}
      </div>
    );
  }

  const initials = info.company.split(/\s+/).slice(0, 2).map((p) => p[0]?.toUpperCase()).join('');
  const problems = outcome && !outcome.accepted ? outcome.problems : [];

  return (
    <div className="min-h-screen bg-primary font-sans">
      <header className="bg-nav text-white h-16 flex items-center px-6 gap-3">
        <span className="w-10 h-10 rounded-lg bg-[#F5B544] text-[#3A2A00] font-semibold flex items-center justify-center">
          {initials || 'S'}
        </span>
        <span className="leading-tight flex-1">
          <span className="block text-[15px] font-semibold">{info.company}</span>
          <span className="block text-[12px] text-nav-muted">Upload page for {info.label}</span>
        </span>
        <span className="hidden sm:flex items-center gap-1.5 text-[12px] text-nav-muted">
          <Lock size={13} /> Private link · powered by SheetAI
        </span>
      </header>

      <main className="max-w-[1080px] mx-auto px-6 py-9">
        <h1 className="text-[28px] font-semibold text-text-primary leading-tight">Send your file to {info.company}</h1>
        <p className="text-[14px] text-text-secondary mt-2">
          We check your file the moment you upload it, so you can fix problems right away — no back-and-forth emails.
        </p>

        <div className="mt-7 grid grid-cols-1 md:grid-cols-[360px_minmax(0,1fr)] gap-5 items-start">
          {/* What to send */}
          <div className="bg-white border border-border rounded-xl overflow-hidden">
            <div className="px-5 py-3.5 text-[14px] font-semibold text-text-primary border-b border-border">What to send</div>
            <Item title="One file" note={`Excel, CSV, PDF or a clear photo — up to ${info.max_mb} MB`} />
            {info.checks.map((c) => (
              <Item key={c} title={c.charAt(0).toUpperCase() + c.slice(1)} note="Checked on every line" />
            ))}
            {info.duplicate_key.length > 0 && (
              <Item
                title={`A new ${info.duplicate_key.join(' + ')} on each line`}
                note="Lines we already have are skipped, not added twice"
              />
            )}
            {info.checks.length === 0 && info.duplicate_key.length === 0 && (
              <div className="px-5 py-3 text-[12.5px] text-text-muted border-t border-border">
                No special checks — your file is read and passed on.
              </div>
            )}
          </div>

          {/* Upload */}
          <div className="bg-white border border-border rounded-xl">
            <div className="px-5 py-3.5 border-b border-border flex items-baseline gap-2">
              <span className="text-[14px] font-semibold text-text-primary">Upload</span>
              <span className="text-[12px] text-text-muted">Checked instantly</span>
            </div>
            <div className="p-5 flex flex-col gap-4">
              <input
                ref={inputRef}
                type="file"
                accept=".csv,.xlsx,.xls,.pdf,.png,.jpg,.jpeg,.webp"
                className="hidden"
                onChange={(e) => pick(e.target.files?.[0])}
              />
              <button
                type="button"
                disabled={busy}
                onClick={() => inputRef.current?.click()}
                onDragOver={(e) => {
                  e.preventDefault();
                  setOver(true);
                }}
                onDragLeave={() => setOver(false)}
                onDrop={(e) => {
                  e.preventDefault();
                  setOver(false);
                  pick(e.dataTransfer.files?.[0]);
                }}
                className={`w-full border-2 border-dashed rounded-xl px-6 py-9 text-center transition-colors ${
                  over ? 'border-brand bg-brand-light' : 'border-[#C9D5EA] hover:border-brand'
                }`}
              >
                {busy ? (
                  <span className="flex items-center justify-center gap-2 text-[14px] text-text-secondary">
                    <Loader2 size={18} className="animate-spin" /> Checking {file?.name}…
                  </span>
                ) : (
                  <>
                    <Upload size={22} className="mx-auto text-brand" />
                    <div className="text-[15px] font-semibold text-text-primary mt-2.5">Drop your file here, or choose a file</div>
                    <div className="text-[12.5px] text-text-muted mt-1">
                      Up to {info.max_mb} MB · {info.accepts.map((a) => `.${a}`).join(' ')}
                    </div>
                  </>
                )}
              </button>

              {error && (
                <div className="text-[13px] text-accent-red-text bg-accent-red-bg rounded-lg px-4 py-3">{error}</div>
              )}

              {/* Could not be read at all */}
              {outcome && !outcome.accepted && outcome.error && (
                <div className="border border-accent-red-text/30 bg-accent-red-bg rounded-xl px-5 py-4">
                  <div className="text-[14px] font-semibold text-accent-red-text">We could not read {file?.name}</div>
                  <div className="text-[13px] text-text-primary mt-1">{outcome.error}</div>
                  <div className="text-[12.5px] text-text-secondary mt-2">Nothing has been sent to {info.company}.</div>
                </div>
              )}

              {/* Problems */}
              {outcome && !outcome.accepted && !outcome.error && (
                <div className="border border-accent-amber-text/30 rounded-xl overflow-hidden">
                  <div className="flex items-center gap-3 bg-accent-amber-bg/60 px-5 py-3.5">
                    <FileText size={18} className="text-accent-amber-text shrink-0" />
                    <div className="flex-1 min-w-0">
                      <div className="text-[13.5px] font-semibold font-mono text-text-primary truncate">{file?.name}</div>
                      <div className="text-[12px] text-text-secondary">Uploaded just now · {lines(outcome.rows ?? 0)} read</div>
                    </div>
                    <span className="text-[12px] font-medium rounded-full bg-accent-amber-bg text-accent-amber-text px-3 py-1 whitespace-nowrap">
                      {problems.length} {problems.length === 1 ? 'problem' : 'problems'} — not accepted yet
                    </span>
                  </div>
                  {problems.map((p, i) => (
                    <div key={i} className="flex gap-3 px-5 py-3.5 border-t border-border">
                      <span className="w-6 h-6 rounded-md bg-accent-amber-bg text-accent-amber-text text-[12px] font-semibold flex items-center justify-center shrink-0">
                        {i + 1}
                      </span>
                      <div className="min-w-0">
                        <div className="text-[13.5px] font-semibold text-text-primary">
                          {p.line ? `Line ${p.line}: ` : ''}{p.check}
                        </div>
                        {Object.keys(p.values).length > 0 && (
                          <div className="text-[12.5px] text-text-secondary mt-0.5">
                            Your file has{' '}
                            {Object.entries(p.values).map(([k, v], j) => (
                              <span key={k}>
                                {j > 0 && ', '}
                                {k}: <span className="font-semibold text-text-primary">{v === null || v === '' ? 'blank' : v}</span>
                              </span>
                            ))}
                            . Correct it and upload again.
                          </div>
                        )}
                      </div>
                    </div>
                  ))}
                  <div className="border-t border-border px-5 py-3.5 bg-primary">
                    {noting ? (
                      <div className="flex flex-col gap-2">
                        <textarea
                          autoFocus
                          value={note}
                          onChange={(e) => setNote(e.target.value)}
                          rows={2}
                          placeholder={`A note for ${info.company} explaining these lines`}
                          className="w-full rounded-lg border border-border px-3 py-2 text-[13px] outline-none focus:border-brand"
                        />
                        <div className="flex gap-2">
                          <button
                            className="h-9 px-4 rounded-lg bg-brand text-white text-[13px] font-medium disabled:opacity-40"
                            disabled={busy || !note.trim() || !file}
                            onClick={() => file && send(file, true)}
                          >
                            {busy ? 'Sending…' : 'Send it with this note'}
                          </button>
                          <button className="h-9 px-3.5 rounded-lg border border-border bg-white text-[13px] text-text-secondary" onClick={() => setNoting(false)}>
                            Cancel
                          </button>
                        </div>
                      </div>
                    ) : (
                      <div className="flex flex-wrap items-center gap-3">
                        <div className="flex-1 min-w-[220px] text-[12.5px] text-text-secondary">
                          {(outcome.good ?? 0) > 0 && `The other ${lines(outcome.good ?? 0)} look good. `}
                          {(outcome.already_received ?? 0) > 0 && `${lines(outcome.already_received ?? 0)} we already have. `}
                          Nothing has been sent to {info.company} yet.
                        </div>
                        <button className="h-9 px-3.5 rounded-lg border border-border bg-white text-[13px] text-text-secondary hover:bg-hover" onClick={() => setNoting(true)}>
                          Send anyway with a note
                        </button>
                        <button className="h-9 px-4 rounded-lg bg-brand text-white text-[13px] font-medium hover:bg-brand-hover" onClick={() => inputRef.current?.click()}>
                          Upload corrected file
                        </button>
                      </div>
                    )}
                  </div>
                </div>
              )}

              {/* Accepted */}
              {outcome?.accepted && (
                <div className="border border-accent-green/40 bg-accent-green-light rounded-xl px-5 py-4 flex items-start gap-3">
                  <span className="w-7 h-7 rounded-full bg-accent-green text-white flex items-center justify-center shrink-0">
                    <Check size={16} />
                  </span>
                  <div>
                    <div className="text-[14.5px] font-semibold text-accent-green-text">
                      {file?.name} was sent to {info.company}
                    </div>
                    <div className="text-[13px] text-text-primary mt-0.5">
                      {lines(outcome.rows ?? 0)} read
                      {outcome.with_note
                        ? ` · ${lines(outcome.held ?? 0)} flagged, sent with your note`
                        : ' · every check passed'}
                      {(outcome.already_received ?? 0) > 0 && ` · ${lines(outcome.already_received ?? 0)} they already had`}.
                      You can close this page.
                    </div>
                  </div>
                </div>
              )}
            </div>
          </div>
        </div>

        {/* Earlier uploads through this link */}
        {info.previous.length > 0 && (
          <div className="mt-5 bg-white border border-border rounded-xl overflow-hidden">
            <div className="px-5 py-3.5 text-[14px] font-semibold text-text-primary">Your previous uploads</div>
            <table className="w-full text-[13px]">
              <thead>
                <tr className="bg-primary text-text-muted text-[11px] tracking-wider">
                  <th className="text-left font-semibold px-5 py-2">WHEN</th>
                  <th className="text-left font-semibold px-5 py-2">FILE</th>
                  <th className="text-left font-semibold px-5 py-2">RESULT</th>
                </tr>
              </thead>
              <tbody>
                {info.previous.map((p, i) => (
                  <tr key={i} className="border-t border-border">
                    <td className="px-5 py-2.5 text-text-secondary whitespace-nowrap">{when(p.at)}</td>
                    <td className="px-5 py-2.5 font-mono text-[12.5px] text-text-primary">{p.filename}</td>
                    <td className="px-5 py-2.5">
                      <span className={`text-[12px] rounded-full px-2.5 py-0.5 ${p.result.startsWith('Accepted ·') ? 'bg-accent-green-light text-accent-green-text' : 'bg-accent-amber-bg text-accent-amber-text'}`}>
                        {p.result}
                      </span>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </main>
    </div>
  );
};

const Item = ({ title, note }: { title: string; note: string }) => (
  <div className="flex items-start gap-3 px-5 py-3 border-t border-border first:border-t-0">
    <span className="w-5 h-5 rounded-full bg-brand-light flex items-center justify-center shrink-0 mt-0.5">
      <Check size={12} className="text-brand" />
    </span>
    <div>
      <div className="text-[13.5px] font-medium text-text-primary">{title}</div>
      <div className="text-[12px] text-text-muted">{note}</div>
    </div>
  </div>
);
