/**
 * analyticsStream.ts — SSE client for POST /api/analytics/agent/stream.
 *
 * Streams the agent loop's progress:
 *   {"type": "status", "text": ...}        → visible thinking steps
 *   {"type": "text_delta", "content": ...} → final answer, token by token
 *   {"type": "result", "payload": {...}}   → terminal AgentResponse payload
 *   {"type": "error", "detail": ...}       → failure mid-stream
 *
 * Resolves with the terminal payload, which is byte-identical in shape to the
 * JSON endpoint's response — callers treat it exactly the same, so the agent
 * loop protocol is unchanged.
 *
 * Uses fetch (axios can't stream in browsers). On transport-level failure
 * (endpoint missing, proxy trouble, non-OK status) it falls back to the plain
 * JSON endpoint via axios — streaming is an enhancement, never a dependency.
 */
import api from './api';

export interface AgentPayload {
  session_id: string;
  text: string;
  tools: Array<{ name: string; params: Record<string, unknown> }>;
  chart: { option?: object; title?: string } | null;
  charts: Array<{ option?: object; title?: string }>;
  done: boolean;
}

export interface StreamCallbacks {
  signal?: AbortSignal;
  onStatus?: (text: string) => void;
  onDelta?: (chunk: string) => void;
}

async function jsonFallback(body: unknown, signal?: AbortSignal): Promise<AgentPayload> {
  const res = await api.post('/api/analytics/agent', body, { signal });
  return res.data as AgentPayload;
}

export async function streamAgentRequest(
  body: unknown,
  { signal, onStatus, onDelta }: StreamCallbacks = {}
): Promise<AgentPayload> {
  const base = import.meta.env.VITE_API_URL || '';
  const token = localStorage.getItem('token');

  let resp: Response;
  try {
    resp = await fetch(`${base}/api/analytics/agent/stream`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
      },
      body: JSON.stringify(body),
      signal,
    });
  } catch (err: any) {
    if (err?.name === 'AbortError') throw err;
    console.warn('[analyticsStream] fetch failed, falling back to JSON endpoint:', err);
    return jsonFallback(body, signal);
  }

  if (!resp.ok || !resp.body) {
    // 401 goes through axios so its interceptor can handle the redirect;
    // 404 covers a backend that hasn't been restarted with the new endpoint.
    console.warn(`[analyticsStream] stream endpoint returned ${resp.status}, falling back`);
    return jsonFallback(body, signal);
  }

  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  let result: AgentPayload | null = null;

  const handleEvent = (raw: string) => {
    let ev: any;
    try {
      ev = JSON.parse(raw);
    } catch {
      return;
    }
    switch (ev.type) {
      case 'status':
        if (typeof ev.text === 'string') onStatus?.(ev.text);
        break;
      case 'text_delta':
        if (typeof ev.content === 'string') onDelta?.(ev.content);
        break;
      case 'result':
        result = ev.payload as AgentPayload;
        break;
      case 'error':
        throw new Error(ev.detail || 'Analysis failed');
    }
  };

  // Parse SSE frames: events are separated by a blank line; each data line
  // is prefixed with "data: ".
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let sep: number;
    while ((sep = buffer.indexOf('\n\n')) !== -1) {
      const frame = buffer.slice(0, sep);
      buffer = buffer.slice(sep + 2);
      for (const line of frame.split('\n')) {
        if (line.startsWith('data: ')) handleEvent(line.slice(6));
      }
    }
  }

  if (!result) {
    throw new Error('Stream ended unexpectedly without a result');
  }
  return result;
}
