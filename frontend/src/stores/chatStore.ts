import { create } from 'zustand';
import api from '../services/api';

export interface ChatMessage {
  id: string;
  role: 'user' | 'assistant';
  content: string;
  actions?: ActionItem[];
  createdAt: Date;
}

export interface ActionItem {
  name: string;
  params: Record<string, any>;
}

interface SheetContext {
  headers: string[];
  sample_rows: string[][];
}

interface ChatState {
  sessionId: string | null;
  messages: ChatMessage[];
  isRunning: boolean;
  error: string | null;

  sendMessage: (
    text: string,
    sheetId: string,
    context?: SheetContext
  ) => Promise<ActionItem[]>;
  clearChat: () => void;
  setSessionId: (id: string | null) => void;
}

export const useChatStore = create<ChatState>((set, get) => ({
  sessionId: null,
  messages: [],
  isRunning: false,
  error: null,

  sendMessage: async (text, sheetId, context) => {
    const state = get();

    // Add user message to UI immediately
    const userMsg: ChatMessage = {
      id: crypto.randomUUID(),
      role: 'user',
      content: text,
      createdAt: new Date(),
    };
    set((s) => ({
      messages: [...s.messages, userMsg],
      isRunning: true,
      error: null,
    }));

    try {
      const response = await api.post('/api/ai/chat', {
        session_id: state.sessionId,
        sheet_id: sheetId,
        message: text,
        context: context || null,
      });

      const { message_id, session_id, explanation, actions } = response.data;

      // Update session ID if new
      if (!state.sessionId) {
        set({ sessionId: session_id });
      }

      // Add assistant message
      const assistantMsg: ChatMessage = {
        id: message_id,
        role: 'assistant',
        content: explanation,
        actions: actions,
        createdAt: new Date(),
      };

      set((s) => ({
        messages: [...s.messages, assistantMsg],
        isRunning: false,
      }));

      return actions as ActionItem[];
    } catch (err: any) {
      const errorText =
        err.response?.data?.detail || 'Failed to get AI response';
      
      // Add error as assistant message
      const errorMsg: ChatMessage = {
        id: crypto.randomUUID(),
        role: 'assistant',
        content: `Sorry, something went wrong: ${errorText}`,
        createdAt: new Date(),
      };
      set((s) => ({
        messages: [...s.messages, errorMsg],
        isRunning: false,
        error: errorText,
      }));

      return [];
    }
  },

  clearChat: () =>
    set({ messages: [], sessionId: null, error: null }),

  setSessionId: (id) => set({ sessionId: id }),
}));
