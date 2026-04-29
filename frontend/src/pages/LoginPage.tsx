import React, { useState, useEffect } from 'react';
import { useNavigate, Link } from 'react-router-dom';
import { useUserStore } from '../stores/userStore';

export const LoginPage = () => {
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const navigate = useNavigate();
  
  const { login, isLoading, error, user, clearError } = useUserStore();

  useEffect(() => {
    clearError();
    // Only redirect if the user is actually authenticated (token + user object loaded).
    // Checking just `token` causes a redirect loop when a stale/expired token
    // is in localStorage but the backend rejects it.
    if (user) {
      navigate('/');
    }
  }, [user, navigate, clearError]);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    await login(email, password);
  };

  return (
    <div className="min-h-screen flex items-center justify-center bg-primary font-sans text-base">
      <div className="bg-white p-8 rounded-xl shadow-sm border border-border max-w-sm w-full">
        <div className="flex justify-center mb-6">
          <div className="w-8 h-8 rounded-full bg-accent-green flex items-center justify-center">
            <span className="text-white font-bold text-lg">S</span>
          </div>
        </div>
        
        <h1 className="text-2xl font-medium text-text-primary mb-1 text-center">Welcome back</h1>
        <p className="text-text-muted text-center mb-6">Log in to your SheetAI account</p>

        {error && (
          <div className="bg-accent-red-bg text-accent-red-text p-3 rounded-lg text-sm mb-4">
            {error}
          </div>
        )}

        <form onSubmit={handleSubmit}>
          <div className="mb-4">
            <label className="block text-text-secondary text-sm mb-1.5" htmlFor="email">
              Email Address
            </label>
            <input
              id="email"
              type="email"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              className="w-full px-3 py-2 border border-border-input rounded-lg text-text-primary focus:outline-none focus:ring-2 focus:ring-accent-green/20 focus:border-accent-green transition-colors"
              placeholder="you@example.com"
              required
            />
          </div>

          <div className="mb-6">
            <label className="block text-text-secondary text-sm mb-1.5" htmlFor="password">
              Password
            </label>
            <input
              id="password"
              type="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              className="w-full px-3 py-2 border border-border-input rounded-lg text-text-primary focus:outline-none focus:ring-2 focus:ring-accent-green/20 focus:border-accent-green transition-colors"
              placeholder="••••••••"
              required
            />
          </div>

          <button
            type="submit"
            disabled={isLoading}
            className="w-full bg-button-primary text-button-text py-2.5 rounded-lg font-medium hover:bg-black transition-colors disabled:opacity-50"
          >
            {isLoading ? 'Signing in...' : 'Sign In'}
          </button>
        </form>

        <p className="text-center text-text-secondary text-sm mt-6">
          Don't have an account?{' '}
          <Link to="/register" className="text-accent-green font-medium hover:underline">
            Sign up
          </Link>
        </p>
      </div>
    </div>
  );
};
