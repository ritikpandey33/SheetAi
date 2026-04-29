import React from 'react';
import { NavLink, useNavigate, useLocation } from 'react-router-dom';
import { useUserStore } from '../stores/userStore';
import { LogOut } from 'lucide-react';

export const TopNav = () => {
  const { user, logout } = useUserStore();
  const navigate = useNavigate();
  const location = useLocation();

  // Track the last visited sheet URL so the "Sheet" link always returns to it
  const isOnSheet = location.pathname.startsWith('/projects/');
  if (isOnSheet) {
    localStorage.setItem('lastSheetUrl', location.pathname);
  }
  const lastSheetUrl = localStorage.getItem('lastSheetUrl') || '/';

  const navLinkClasses = ({ isActive }: { isActive: boolean }) =>
    `px-4 py-1.5 rounded-lg text-[13px] font-medium transition-colors border ${
      isActive
        ? 'border-border text-text-primary shadow-sm bg-white'
        : 'border-transparent text-text-secondary hover:text-text-primary hover:bg-hover'
    }`;

  return (
    <div className="h-[48px] w-full border-b border-border bg-primary flex items-center justify-between px-4 flex-shrink-0 z-50">
      {/* Left: Logo + Nav */}
      <div className="flex items-center gap-6">
        <div
          className="flex items-center gap-2 cursor-pointer"
          onClick={() => navigate('/')}
        >
          <div className="w-2 h-2 rounded-full bg-accent-green" />
          <span className="font-bold text-[14px] text-text-primary tracking-tight">SheetAI</span>
        </div>

        <nav className="flex items-center gap-1">
          {/* Sheet — highlights when on any /projects/ route */}
          <button
            onClick={() => navigate(lastSheetUrl)}
            className={`px-4 py-1.5 rounded-lg text-[13px] font-medium transition-colors border ${
              isOnSheet
                ? 'border-border text-text-primary shadow-sm bg-white'
                : 'border-transparent text-text-secondary hover:text-text-primary hover:bg-hover'
            }`}
          >
            Sheet
          </button>
          <NavLink to="/analytics" className={navLinkClasses}>
            Analytics
          </NavLink>
          <NavLink to="/" className={navLinkClasses} end>
            Dashboard
          </NavLink>
          <NavLink to="/settings" className={navLinkClasses}>
            Settings
          </NavLink>
          {!user && (
            <NavLink to="/login" className={navLinkClasses}>
              Login
            </NavLink>
          )}
        </nav>
      </div>

      {/* Right: User avatar + logout */}
      {user && (
        <div className="flex items-center gap-2">
          <span className="text-[12px] text-text-muted hidden sm:block">{user.email}</span>
          <button
            onClick={logout}
            className="flex items-center gap-1.5 px-3 py-1.5 text-[12px] text-text-secondary hover:text-text-primary hover:bg-hover rounded-lg transition-colors border border-transparent hover:border-border"
            title="Log out"
          >
            <LogOut size={13} />
            <span className="hidden sm:block">Logout</span>
          </button>
        </div>
      )}
    </div>
  );
};
