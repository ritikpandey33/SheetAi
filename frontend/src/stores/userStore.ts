import { create } from 'zustand';
import api from '../services/api';

export interface User {
  id: string;
  email: string;
  name: string;
  plan: string;
}

interface UserState {
  user: User | null;
  token: string | null;
  isLoading: boolean;
  // true once the initial token validation has finished (success OR failure).
  // ProtectedRoute must not redirect to /login before this — doing so loses
  // the deep-linked URL on every page refresh.
  authChecked: boolean;
  error: string | null;
  
  // Actions
  login: (email: string, password: string) => Promise<void>;
  register: (name: string, email: string, password: string) => Promise<void>;
  logout: () => void;
  fetchUser: () => Promise<void>;
  clearError: () => void;
}

export const useUserStore = create<UserState>((set) => ({
  user: null,
  token: localStorage.getItem('token'),
  isLoading: false,
  authChecked: false,
  error: null,

  login: async (email, password) => {
    set({ isLoading: true, error: null });
    try {
      const response = await api.post('/api/auth/login', { email, password });
      const token = response.data.access_token;
      localStorage.setItem('token', token);
      set({ token });
      
      // Fetch user details immediately after login
      await useUserStore.getState().fetchUser();
    } catch (err: any) {
      set({ error: err.response?.data?.detail || 'Failed to login', isLoading: false });
    }
  },

  register: async (name, email, password) => {
    set({ isLoading: true, error: null });
    try {
      // 1. Register the user
      await api.post('/api/auth/register', { name, email, password });
      
      // 2. Automatically log them in
      await useUserStore.getState().login(email, password);
    } catch (err: any) {
      set({ error: err.response?.data?.detail || 'Failed to register', isLoading: false });
    }
  },

  logout: () => {
    localStorage.removeItem('token');
    set({ user: null, token: null });
  },

  fetchUser: async () => {
    const token = useUserStore.getState().token;
    if (!token) {
      set({ authChecked: true });
      return;
    }

    set({ isLoading: true, error: null });
    try {
      const response = await api.get('/api/auth/me');
      set({ user: response.data, isLoading: false, authChecked: true });
    } catch (err) {
      // Backend returned an error (e.g. 401 invalid token) — clear auth state
      localStorage.removeItem('token');
      set({ user: null, token: null, isLoading: false, authChecked: true, error: 'Session expired. Please log in again.' });
    }
  },

  clearError: () => set({ error: null })
}));
