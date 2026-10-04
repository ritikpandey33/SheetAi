/**
 * Upload links for one workflow: make a link for a supplier, copy it, switch
 * it off, delete it. Whoever has the link can send files to THIS workflow
 * without an account, and is told at once if a row breaks a check.
 */
import { useEffect, useState } from 'react';
import { Check, Copy, Link2, Trash2 } from 'lucide-react';
import api from '../../services/api';
import { workflowError } from '../../services/workflows';

interface UploadLink {
  token: string;
  label: string;
  active: boolean;
  created_at: string;
  uploads: number;
  last_upload: string | null;
}

const when = (iso: string) =>
  new Date(`${iso}Z`).toLocaleString(undefined, { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });

export const LinksPanel = ({ workflowId }: { workflowId: string }) => {
  const [links, setLinks] = useState<UploadLink[]>([]);
  const [label, setLabel] = useState('');
  const [busy, setBusy] = useState(false);
  const [copied, setCopied] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const url = (token: string) => `${window.location.origin}/u/${token}`;

  const load = () =>
    api
      .get(`/api/workflows/${workflowId}/links`)
      .then((r) => setLinks(r.data))
      .catch((e) => setError(workflowError(e)));

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [workflowId]);

  const create = async () => {
    if (!label.trim()) return;
    setBusy(true);
    setError(null);
    try {
      await api.post(`/api/workflows/${workflowId}/links`, { label });
      setLabel('');
      await load();
    } catch (e) {
      setError(workflowError(e));
    } finally {
      setBusy(false);
    }
  };

  const copy = async (token: string) => {
    try {
      await navigator.clipboard.writeText(url(token));
      setCopied(token);
      setTimeout(() => setCopied(null), 1800);
    } catch {
      setError('Could not copy. Select the link and copy it by hand.');
    }
  };

  return (
    <div className="bg-white border border-border rounded-xl overflow-hidden">
      <div className="px-5 py-4 border-b border-border">
        <div className="text-[13.5px] font-medium text-text-primary">Give a supplier a link to upload files themselves</div>
        <div className="text-[12px] text-text-muted mt-0.5">
          No account needed. Their file is checked against this workflow's rules as they upload it, and they are
          told what to fix. A clean file arrives here like any other. Anyone with the link can use it, so make one
          per supplier and switch it off when it is no longer needed.
        </div>
        <div className="flex gap-2 mt-3 max-w-[560px]">
          <input
            value={label}
            onChange={(e) => setLabel(e.target.value)}
            onKeyDown={(e) => e.key === 'Enter' && create()}
            placeholder="Who is it for? e.g. Vendor X Supplies"
            className="flex-1 h-9 px-3 rounded-lg border border-border text-[13px] outline-none focus:border-brand"
          />
          <button
            className="h-9 px-4 rounded-lg bg-brand text-white text-[13px] font-medium hover:bg-brand-hover disabled:opacity-40"
            disabled={busy || !label.trim()}
            onClick={create}
          >
            {busy ? 'Creating…' : 'Create link'}
          </button>
        </div>
        {error && <div className="text-[12.5px] text-accent-red-text mt-2">{error}</div>}
      </div>

      {links.length === 0 ? (
        <div className="px-5 py-8 text-center text-[13px] text-text-muted">No upload links yet.</div>
      ) : (
        links.map((l) => (
          <div key={l.token} className="flex items-center gap-4 px-5 py-3.5 border-t border-border first:border-t-0">
            <span className={`w-9 h-9 rounded-lg flex items-center justify-center shrink-0 ${l.active ? 'bg-brand-light' : 'bg-primary'}`}>
              <Link2 size={16} className={l.active ? 'text-brand' : 'text-text-muted'} />
            </span>
            <div className="flex-1 min-w-0">
              <div className="text-[13.5px] font-medium text-text-primary">
                {l.label}
                {!l.active && <span className="ml-2 text-[11.5px] font-normal text-text-muted">switched off</span>}
              </div>
              <div className="text-[12px] font-mono text-text-muted truncate">{url(l.token)}</div>
              <div className="text-[12px] text-text-muted">
                {l.uploads} file{l.uploads === 1 ? '' : 's'} accepted
                {l.last_upload ? ` · last ${when(l.last_upload)}` : ''} · made {when(l.created_at)}
              </div>
            </div>
            <button
              className="h-8 px-3 rounded-md border border-border text-[12.5px] text-text-secondary hover:bg-hover"
              onClick={() => copy(l.token)}
            >
              {copied === l.token ? <><Check size={13} className="inline mr-1 -mt-0.5 text-accent-green" />Copied</> : <><Copy size={13} className="inline mr-1 -mt-0.5" />Copy link</>}
            </button>
            <button
              className="h-8 px-3 rounded-md border border-border text-[12.5px] text-text-secondary hover:bg-hover"
              onClick={async () => {
                await api.patch(`/api/workflows/${workflowId}/links/${l.token}`, { active: !l.active }).catch((e) => setError(workflowError(e)));
                load();
              }}
            >
              {l.active ? 'Switch off' : 'Switch on'}
            </button>
            <button
              className="p-1.5 rounded-md text-text-muted hover:text-accent-red-text hover:bg-accent-red-bg"
              title="Delete this link. Files already received stay."
              onClick={async () => {
                if (!window.confirm(`Delete the link for "${l.label}"? It stops working at once. Files already received stay.`)) return;
                await api.delete(`/api/workflows/${workflowId}/links/${l.token}`).catch((e) => setError(workflowError(e)));
                load();
              }}
            >
              <Trash2 size={14} />
            </button>
          </div>
        ))
      )}
    </div>
  );
};
