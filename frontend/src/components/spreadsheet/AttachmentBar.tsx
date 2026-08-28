import { useState } from 'react';
import { Paperclip, X } from 'lucide-react';
import type { Attachment } from '../../services/attachments';

interface Props {
  attachments: Attachment[];
  busyName?: string | null;
  error?: string | null;
  onRemove: (a: Attachment) => void;
  onDismissError?: () => void;
}

/**
 * The attached tables, shown above the grid.
 *
 * These have to be visible somewhere. An attachment is a table the AI can see
 * and the user cannot — drop a file, get no feedback, and the only way to find
 * out whether it worked is to ask a question and interpret the answer. The
 * chip also carries the name the model uses (`vendors`), which is what someone
 * needs in order to refer to it in a sentence.
 */
export const AttachmentBar = ({
  attachments,
  busyName,
  error,
  onRemove,
  onDismissError,
}: Props) => {
  const [open, setOpen] = useState<string | null>(null);

  if (!attachments.length && !busyName && !error) return null;

  return (
    <div className="flex items-center gap-1.5 px-4 py-1.5 border-b border-border bg-[#FAFAF8] shrink-0 overflow-x-auto">
      <Paperclip size={12} className="text-text-muted shrink-0" />
      <span className="text-[11px] text-text-muted shrink-0 mr-0.5">Attached:</span>

      {attachments.map((a) => (
        <div key={a.id} className="relative shrink-0">
          <button
            onClick={() => setOpen(open === a.id ? null : a.id)}
            className="flex items-center gap-1.5 bg-white border border-border rounded-full pl-2 pr-1 py-0.5 hover:border-text-muted transition-colors"
            title={`${a.filename} — click for columns`}
          >
            <span className="text-[11px] font-medium text-text-primary">{a.table_name}</span>
            <span className="text-[10px] text-text-muted">{a.row_count.toLocaleString()} rows</span>
            <span
              role="button"
              tabIndex={0}
              onClick={(e) => {
                e.stopPropagation();
                onRemove(a);
              }}
              onKeyDown={(e) => e.key === 'Enter' && onRemove(a)}
              className="text-text-muted hover:text-red-500 p-0.5 rounded-full"
              title="Remove attachment"
            >
              <X size={11} />
            </span>
          </button>

          {open === a.id && (
            <div className="absolute left-0 top-full mt-1 z-30 bg-white border border-border rounded-lg shadow-lg p-2.5 min-w-[200px] max-w-[320px]">
              <div className="text-[11px] font-medium text-text-primary truncate" title={a.filename}>
                {a.filename}
              </div>
              <div className="text-[10px] text-text-muted mt-0.5">
                Queryable as <code className="text-text-primary">{a.table_name}</code> · read-only
              </div>
              <div className="mt-1.5 flex flex-wrap gap-1">
                {a.columns.map((c) => (
                  <span
                    key={c}
                    className="text-[10px] bg-hover text-text-secondary rounded px-1.5 py-0.5"
                  >
                    {c}
                  </span>
                ))}
              </div>
            </div>
          )}
        </div>
      ))}

      {busyName && (
        <span className="flex items-center gap-1.5 text-[11px] text-text-muted shrink-0">
          <span className="w-3 h-3 rounded-full border-2 border-text-muted border-t-transparent animate-spin" />
          Attaching {busyName}…
        </span>
      )}

      {error && (
        <button
          onClick={onDismissError}
          className="text-[11px] text-red-700 bg-red-50 border border-red-200 rounded px-2 py-0.5 shrink-0"
          title="Click to dismiss"
        >
          ⚠ {error}
        </button>
      )}
    </div>
  );
};
