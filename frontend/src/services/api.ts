import axios from 'axios';

const api = axios.create({
  // Empty baseURL = use the Vite dev proxy (vite.config.ts routes /api → 127.0.0.1:8000).
  // This avoids all CORS issues in development because the browser sees all requests
  // as same-origin (localhost:5173). Set VITE_API_URL in production to the real backend URL.
  baseURL: import.meta.env.VITE_API_URL || '',
  headers: {
    'Content-Type': 'application/json',
  },
});

// Request interceptor to attach JWT token
api.interceptors.request.use(
  (config) => {
    const token = localStorage.getItem('token');
    if (token && config.headers) {
      config.headers.Authorization = `Bearer ${token}`;
    }
    return config;
  },
  (error) => Promise.reject(error)
);

// 🔧 DEV BYPASS: mirrors the flag in ProtectedRoute.tsx
const DEV_BYPASS_AUTH = false;

// Response interceptor to handle global errors like 401
api.interceptors.response.use(
  (response) => response,
  (error) => {
    if (!DEV_BYPASS_AUTH && error.response?.status === 401) {
      // Clear token and redirect to login if unauthorized
      localStorage.removeItem('token');
      if (window.location.pathname !== '/login') {
        window.location.href = '/login';
      }
    }
    return Promise.reject(error);
  }
);

export default api;
