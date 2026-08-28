import { useEffect, useRef, useState } from 'react';
import api from '../../services/api';

type Format = 'xlsx' | 'csv';

const FORMATS: { id: Format; label: string; hint: string }[] = [
  { id: 'xlsx', label: 'Excel (.xlsx)', hint: 'Opens in Excel, Sheets, Numbers' },
  { id: 'csv', label: 'CSV (.csv)', hint: 'Plain text, for other tools' },
];

/** Pull the server's filename out of Content-Disposition.
 *
 * Same-origin in dev (Vite proxies /api), so the header is readable. It will
 * NOT be readable cross-origin unless the backend exposes it, hence the
 * caller's fallback — a download named `undefined` would be worse than a
 * slightly less exact one. */
const filenameFrom = (disposition: unknown): string | null => {
  if (typeof disposition !== 'string') return null;
  const match = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(disposition);
  return match ? decodeURIComponent(match[1]) : null;
};

interface Props {
  sheetId: string;
  sheetName: string;
  /** Manual edits are debounced. Without flushing them first the user
   *  downloads a file that is missing the cell they just typed — and has no
   *  way to tell. */
  onBeforeExport?: () => Promise<void>;
}

export const ExportButton = ({ sheetId, sheetName, onBeforeExport }: Props) => {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState<Format | null>(null);
  const [error, setError] = useState<string | null>(null);
  const wrapRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      if (!wrapRef.current?.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && setOpen(false);
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onDown);
      document.removeEventListener('keydown', onKey);
    };
  }, [open]);

  const download = async (format: Format) => {
    setBusy(format);
    setError(null);
    try {
      await onBeforeExport?.();
      // Blob, not a plain link: the endpoint needs the Authorization header,
      // and an <a href> cannot carry one.
      const res = await api.get(`/api/sheets/${sheetId}/export`, {
        params: { format },
        responseType: 'blob',
      });

      const name =
        filenameFrom(res.headers?.['content-disposition']) ??
        `${(sheetName || 'sheet').replace(/[^\w \-]/g, '_').trim() || 'sheet'}.${format}`;

      const url = URL.createObjectURL(res.data as Blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = name;
      document.body.appendChild(a);
      a.click();
      a.remove();
      // Revoked on the next tick: revoking synchronously can beat the browser
      // to the download in Safari and produce an empty file.
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      setOpen(false);
    } catch (e: any) {
      // The error body arrives as a Blob because we asked for one, so the
      // usual `detail` is not readable without unpacking it.
      let detail = 'Export failed';
      try {
        const body = e?.response?.data;
        if (body instanceof Blob) {
          const parsed = JSON.parse(await body.text());
          if (parsed?.detail) detail = String(parsed.detail);
        }
      } catch {
        /* keep the generic message */
      }
      setError(detail);
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="relative" ref={wrapRef}>
      <button
        onClick={() => setOpen((v) => !v)}
        disabled={busy !== null}
        className="flex items-center gap-1.5 text-[12px] font-medium text-text-secondary hover:text-text-primary border border-border rounded-md px-2.5 py-1 hover:bg-hover disabled:opacity-60"
        title="Download this sheet"
      >
        {busy ? (
          <span className="w-3 h-3 rounded-full border-2 border-text-muted border-t-transparent animate-spin" />
        ) : (
          <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
            <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" />
            <polyline points="7 10 12 15 17 10" />
            <line x1="12" y1="15" x2="12" y2="3" />
          </svg>
        )}
        {busy ? 'Preparing…' : 'Export'}
      </button>

      {open && !busy && (
        <div className="absolute right-0 top-full mt-1 w-56 bg-white border border-border rounded-md shadow-lg z-20 py-1">
          {FORMATS.map((f) => (
            <button
              key={f.id}
              onClick={() => download(f.id)}
              className="w-full text-left px-3 py-2 hover:bg-hover"
            >
              <div className="text-[12px] font-medium text-text-primary">{f.label}</div>
              <div className="text-[11px] text-text-muted">{f.hint}</div>
            </button>
          ))}
        </div>
      )}

      {error && (
        <button
          onClick={() => setError(null)}
          className="absolute right-0 top-full mt-1 whitespace-nowrap text-[11px] text-red-700 bg-red-50 border border-red-200 rounded px-2 py-1 z-20"
          title="Click to dismiss"
        >
          ⚠ {error}
        </button>
      )}
    </div>
  );
};
