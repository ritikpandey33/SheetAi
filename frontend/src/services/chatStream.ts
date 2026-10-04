/**
 * Client for the streaming chat endpoints — a turn reported as it happens.
 *
 * Server-sent events over a POST, so `fetch` rather than EventSource (which
 * can only GET) and rather than axios (which hands over the body only once it
 * has all arrived — the exact problem this exists to fix).
 */

export type ChatStreamEvent =
  | { type: 'status'; text: string }
  | { type: 'thinking'; text: string; new_part?: boolean }
  | { type: 'text'; text: string }
  | { type: 'reset' }
  | { type: 'step'; text: string; detail?: string | null; ok: boolean }
  | { type: 'done'; response: any }
  | { type: 'error'; status: number; detail: string };

/** The sheet chat. */
export const streamChat = (
  body: unknown,
  signal: AbortSignal,
  onEvent: (event: ChatStreamEvent) => void
): Promise<void> => streamEvents('/api/ai/chat/stream', body, signal, onEvent);

/** The assistant on the workflow screens (read-only answers). */
export const streamWorkflowAssistant = (
  body: { workflow_id?: string; run_id?: string; message: string; history: { role: string; content: string }[] },
  signal: AbortSignal,
  onEvent: (event: ChatStreamEvent) => void
): Promise<void> => streamEvents('/api/workflow-assistant/stream', body, signal, onEvent);

/** Any streaming endpoint that speaks the same events (the workflow builder). */
export const streamEventsFrom = (
  path: string,
  body: unknown,
  signal: AbortSignal,
  onEvent: (event: ChatStreamEvent) => void
): Promise<void> => streamEvents(path, body, signal, onEvent);

async function streamEvents(
  path: string,
  body: unknown,
  signal: AbortSignal,
  onEvent: (event: ChatStreamEvent) => void
): Promise<void> {
  const token = localStorage.getItem('token');
  const res = await fetch(`${import.meta.env.VITE_API_URL || ''}${path}`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
    body: JSON.stringify(body),
    signal,
  });

  if (res.status === 401) {
    // Same handling as the axios interceptor in api.ts.
    localStorage.removeItem('token');
    if (window.location.pathname !== '/login') window.location.href = '/login';
    throw new Error('Signed out');
  }
  if (!res.ok || !res.body) {
    let detail = `${res.status} ${res.statusText}`;
    try {
      detail = (await res.json()).detail || detail;
    } catch {
      /* not JSON — keep the status line */
    }
    throw new Error(detail);
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    // Events are separated by a blank line; the last piece may be partial.
    let cut = buffer.indexOf('\n\n');
    while (cut !== -1) {
      const block = buffer.slice(0, cut);
      buffer = buffer.slice(cut + 2);
      for (const line of block.split('\n')) {
        if (line.startsWith('data: ')) onEvent(JSON.parse(line.slice(6)) as ChatStreamEvent);
      }
      cut = buffer.indexOf('\n\n');
    }
  }
}
