import React from 'react';
import { useLocation } from 'react-router-dom';
import { Sidebar } from './sidebar/Sidebar';
import { TopNav } from './TopNav';
import { useUiStore } from '../stores/uiStore';

export const Layout = ({ children }: { children: React.ReactNode }) => {
  const location = useLocation();
  // Focus mode strips the chrome so the sheet gets the whole window. Only the
  // Sheet page can turn it on, and it clears itself on the way out — every
  // other page needs the nav to be navigable at all.
  const focusMode = useUiStore((s) => s.focusMode);

  // The global Projects sidebar should only be visible when actually inside a project (the Sheet page).
  // It shouldn't clutter the Dashboard or the Analytics page.
  const showProjectsSidebar = location.pathname.startsWith('/projects/') && !focusMode;

  return (
    <div className="flex flex-col h-screen w-full bg-white overflow-hidden font-sans">
      {!focusMode && <TopNav />}
      <div className="flex flex-1 min-h-0 w-full">
        {showProjectsSidebar && <Sidebar />}
        <main className="flex flex-1 min-w-0 flex-col overflow-hidden">
          {children}
        </main>
      </div>
    </div>
  );
};
