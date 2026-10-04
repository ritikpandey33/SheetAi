/**
 * The assistant beside the workflow screens.
 *
 * It answers from what the screen is showing — a workflow's setup, a file's
 * held rows and the rules they broke — and changes nothing. The context card
 * and the suggested questions come from the server and reflect what is really
 * there: "Why was this row held?" is only offered when a row is held.
 *
 * The conversation lives in this component and is sent back with each
 * question; it is not stored, and it starts again when the screen changes.
 */
import { useEffect, useRef, useState } from 'react';
import { ChevronDown, ChevronRight, PanelRightClose, Plus, Send, Sparkles } from 'lucide-react';
import api from '../../services/api';
import { streamWorkflowAssistant } from '../../services/chatStream';
import { MarkdownMessage } from '../MarkdownMessage';

interface Turn {
  id: string;
  role: 'user' | 'assistant';
  content: string;
  live?: boolean;
  status?: string;
  thinking?: string;
  isError?: boolean;
}

interface Context {
  title: string;
  detail: string;
  placeholder: string;
  suggestions: string[];
}

const HIDDEN_KEY = 'sheetai.workflowAssistantHidden';

export const AssistantPanel = ({ workflowId, runId }: { workflowId?: string; runId?: string }) => {
  const [hidden, setHidden] = useState(() => {
    try {
      return localStorage.getItem(HIDDEN_KEY) === '1';
    } catch {
      return false;
    }
  });
  const [context, setContext] = useState<Context | null>(null);
  const [turns, setTurns] = useState<Turn[]>([]);
  const [input, setInput] = useState('');
  const [running, setRunning] = useState(false);
  const abortRef = useRef<AbortController | null>(null);
  const bottomRef = useRef<HTMLDivElement | null>(null);

  const setHiddenSaved = (on: boolean) => {
    setHidden(on);
    try {
      localStorage.setItem(HIDDEN_KEY, on ? '1' : '0');
    } catch {
      /* storage unavailable: the toggle still works this session */
    }
  };

  // A different screen is a different subject: new context, new conversation.
  useEffect(() => {
    abortRef.current?.abort();
    setTurns([]);
    setRunning(false);
    setContext(null);
    let cancelled = false;
    api
      .get('/api/workflow-assistant/context', {
        params: { workflow_id: runId ? undefined : workflowId, run_id: runId },
      })
      .then((r) => !cancelled && setContext(r.data))
      .catch(() => !cancelled && setContext(null));
    return () => {
      cancelled = true;
    };
  }, [workflowId, runId]);

  useEffect(() => () => abortRef.current?.abort(), []);
  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [turns]);

  const ask = async (question: string) => {
    const text = question.trim();
    if (!text || running) return;
    setInput('');
    setRunning(true);
    const history = turns
      .filter((t) => !t.isError && t.content)
      .map((t) => ({ role: t.role, content: t.content }));
    const liveId = crypto.randomUUID();
    setTurns((prev) => [
      ...prev,
      { id: crypto.randomUUID(), role: 'user', content: text },
      { id: liveId, role: 'assistant', content: '', live: true, status: 'Thinking…' },
    ]);
    const patch = (fn: (t: Turn) => Turn) =>
      setTurns((prev) => prev.map((t) => (t.id === liveId ? fn(t) : t)));

    abortRef.current = new AbortController();
    let final: string | null = null;
    let failure: string | null = null;
    try {
      await streamWorkflowAssistant(
        { workflow_id: runId ? undefined : workflowId, run_id: runId, message: text, history },
        abortRef.current.signal,
        (ev) => {
          if (ev.type === 'status') patch((t) => ({ ...t, status: ev.text }));
          else if (ev.type === 'thinking')
            patch((t) => ({
              ...t,
              thinking: (t.thinking || '') + (ev.new_part && t.thinking ? '\n\n' : '') + ev.text,
            }));
          else if (ev.type === 'text') patch((t) => ({ ...t, content: t.content + ev.text }));
          else if (ev.type === 'reset') patch((t) => ({ ...t, content: '' }));
          else if (ev.type === 'done') final = ev.response?.explanation ?? '';
          else if (ev.type === 'error') failure = ev.detail || `error ${ev.status}`;
        }
      );
      if (failure || final === null) throw new Error(failure || 'The answer stopped before it finished.');
      patch((t) => ({ ...t, content: final || 'I have no answer for that.', live: false }));
    } catch (e: any) {
      if (e?.name === 'AbortError') return;
      patch((t) => ({
        ...t,
        live: false,
        isError: true,
        content: `Sorry, something went wrong: ${e?.message || 'no answer'}`,
      }));
    } finally {
      setRunning(false);
    }
  };

  if (hidden) {
    return (
      <button
        onClick={() => setHiddenSaved(false)}
        className="fixed right-4 bottom-4 z-40 flex items-center gap-2 h-10 px-3.5 rounded-full bg-brand text-white text-[13px] font-medium shadow-lg hover:bg-brand-hover"
        title="Open the assistant"
      >
        <Sparkles size={15} /> Ask SheetAI
      </button>
    );
  }

  return (
    <aside className="w-[340px] shrink-0 border-l border-border bg-white flex flex-col min-h-0">
      {/* Header */}
      <div className="h-14 flex items-center pl-3.5 pr-2.5 border-b border-border shrink-0 gap-1.5">
        <span className="w-8 h-8 rounded-lg bg-brand flex items-center justify-center shrink-0">
          <Sparkles size={15} className="text-white" />
        </span>
        <span className="flex-1 min-w-0 leading-tight ml-1">
          <span className="block text-[13px] font-semibold text-text-primary truncate">SheetAI Assistant</span>
          <span className="block text-[11px] text-text-muted truncate">Reads this screen · changes nothing</span>
        </span>
        {turns.length > 0 && (
          <button
            className="flex items-center gap-1 text-[11.5px] font-medium text-brand-text border border-border hover:border-brand px-2 h-7 rounded-md"
            onClick={() => {
              abortRef.current?.abort();
              setTurns([]);
              setRunning(false);
            }}
            title="Start again"
          >
            <Plus size={13} /> New
          </button>
        )}
        <button
          className="text-text-muted hover:text-text-primary hover:bg-hover p-1.5 rounded-md"
          onClick={() => setHiddenSaved(true)}
          title="Hide the assistant"
        >
          <PanelRightClose size={15} />
        </button>
      </div>

      {/* Thread */}
      <div className="flex-1 overflow-y-auto px-3 py-3 flex flex-col gap-3">
        {turns.length === 0 && (
          <div className="flex flex-col gap-4 pt-1">
            {context && (
              <div>
                <div className="text-[10.5px] font-semibold tracking-wider text-text-muted mb-1.5">CONTEXT</div>
                <div className="border border-border rounded-lg px-3 py-2.5 bg-primary">
                  <div className="text-[12.5px] font-medium text-text-primary truncate">{context.title}</div>
                  <div className="text-[11px] text-text-muted">{context.detail}</div>
                </div>
              </div>
            )}
            {context && context.suggestions.length > 0 && (
              <div>
                <div className="text-[10.5px] font-semibold tracking-wider text-text-muted mb-1.5">
                  SUGGESTED FOR THIS SCREEN
                </div>
                <div className="flex flex-col gap-1.5">
                  {context.suggestions.map((s) => (
                    <button
                      key={s}
                      type="button"
                      onClick={() => ask(s)}
                      className="text-left text-[12.5px] text-text-primary border border-border rounded-lg px-3 py-2 hover:border-brand hover:bg-brand-light transition-colors"
                    >
                      {s}
                    </button>
                  ))}
                </div>
              </div>
            )}
          </div>
        )}

        {turns.map((t) =>
          t.role === 'user' ? (
            <div key={t.id} className="flex justify-end">
              <div className="max-w-[90%] bg-brand-light rounded-[8px_8px_2px_8px] px-2.5 py-1.5 text-[12px] leading-[18px] text-text-primary">
                {t.content}
              </div>
            </div>
          ) : (
            <div key={t.id} className="flex flex-col gap-1 max-w-[96%]">
              <span className="text-[10px] font-medium text-text-muted">SheetAI</span>
              <Thinking turn={t} />
              {t.isError ? (
                <div className="text-[12px] leading-[18px] text-red-600">{t.content}</div>
              ) : t.content ? (
                <div className="text-[12px] leading-[18px]">
                  <MarkdownMessage content={t.content} />
                  {t.live && (
                    <span className="inline-block w-[6px] h-[13px] bg-brand/70 align-[-2px] ml-0.5 animate-pulse" />
                  )}
                </div>
              ) : null}
            </div>
          )
        )}
        <div ref={bottomRef} />
      </div>

      {/* Composer */}
      <div className="border-t border-border shrink-0 p-2">
        <div className="flex items-end gap-1.5 bg-white border border-border rounded-lg px-2 py-1.5 focus-within:border-brand transition-colors">
          <textarea
            value={input}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault();
                ask(input);
              }
            }}
            rows={1}
            placeholder={context?.placeholder || 'Ask about your workflows…'}
            className="flex-1 bg-transparent outline-none resize-none text-[12px] leading-[20px] text-text-primary placeholder:text-text-muted max-h-[120px]"
          />
          <button
            className="w-[27px] h-[27px] rounded-md bg-brand hover:bg-brand-hover text-white flex items-center justify-center shrink-0 disabled:opacity-30"
            onClick={() => ask(input)}
            disabled={running || !input.trim()}
            title="Ask"
          >
            <Send size={13} />
          </button>
        </div>
        <div className="text-[10.5px] text-text-muted text-center mt-1.5">
          Answers come from this screen · it cannot change or send anything
        </div>
      </div>
    </aside>
  );
};

/** What it is doing, then its thinking, folded away once the answer starts. */
const Thinking = ({ turn }: { turn: Turn }) => {
  const [open, setOpen] = useState<boolean | null>(null);
  const now = !!turn.live && !turn.content;
  const has = !!turn.thinking?.trim();
  if (!now && !has) return null;
  const isOpen = open ?? now;
  return (
    <div>
      <button
        type="button"
        onClick={() => has && setOpen(!isOpen)}
        className={`flex items-center gap-1 text-[11px] text-text-muted ${has ? 'hover:text-text-primary' : 'cursor-default'}`}
      >
        {now && <span className="w-2.5 h-2.5 rounded-full border-[1.5px] border-brand border-t-transparent animate-spin" />}
        <span className={now ? 'italic' : ''}>{now ? turn.status || 'Thinking…' : 'Thinking'}</span>
        {has && (isOpen ? <ChevronDown size={12} /> : <ChevronRight size={12} />)}
      </button>
      {isOpen && has && (
        <div className="mt-1 border-l-2 border-border pl-2.5 text-[11px] leading-[17px] text-text-secondary whitespace-pre-wrap">
          {turn.thinking!.trim()}
        </div>
      )}
    </div>
  );
};
