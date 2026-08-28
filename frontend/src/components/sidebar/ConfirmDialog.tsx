import { useEffect, useRef } from 'react';
import { AlertTriangle } from 'lucide-react';

interface Props {
  title: string;
  /** What will actually be lost. Say it in nouns the user recognises — "the
   *  sheet, its chat history and every change you've made" — not "this item". */
  body: React.ReactNode;
  confirmLabel?: string;
  busy?: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}

/**
 * Blocking confirm for a destructive, irreversible action.
 *
 * There is no trash and no soft delete behind these buttons: deleting a file
 * removes its Parquet base file from disk. So the dialog's job is to make the
 * consequence readable in the half-second before someone clicks — which is why
 * `body` names what is lost rather than asking "are you sure?".
 */
export const ConfirmDialog = ({
  title,
  body,
  confirmLabel = 'Delete',
  busy = false,
  onConfirm,
  onCancel,
}: Props) => {
  const cancelRef = useRef<HTMLButtonElement | null>(null);

  useEffect(() => {
    // Focus lands on CANCEL, not on the destructive button: an Enter keypress
    // still in flight from whatever opened this must not confirm it.
    cancelRef.current?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onCancel();
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [onCancel]);

  return (
    <div
      className="fixed inset-0 z-[100] flex items-center justify-center bg-black/30 px-4"
      onClick={onCancel}
    >
      <div
        role="alertdialog"
        aria-modal="true"
        className="w-full max-w-sm bg-white border border-border rounded-xl shadow-xl p-5"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-start gap-3">
          <div className="mt-0.5 w-8 h-8 rounded-full bg-red-50 flex items-center justify-center shrink-0">
            <AlertTriangle size={15} className="text-red-500" />
          </div>
          <div className="min-w-0">
            <h3 className="text-[14px] font-semibold text-text-primary">{title}</h3>
            <div className="mt-1 text-[12.5px] text-text-secondary leading-relaxed">{body}</div>
          </div>
        </div>

        <div className="mt-5 flex justify-end gap-2">
          <button
            ref={cancelRef}
            onClick={onCancel}
            disabled={busy}
            className="text-[12.5px] px-3 py-1.5 rounded-md border border-border text-text-secondary hover:bg-hover disabled:opacity-60"
          >
            Cancel
          </button>
          <button
            onClick={onConfirm}
            disabled={busy}
            className="text-[12.5px] px-3 py-1.5 rounded-md bg-red-500 text-white hover:bg-red-600 disabled:opacity-60"
          >
            {busy ? 'Deleting…' : confirmLabel}
          </button>
        </div>
      </div>
    </div>
  );
};
