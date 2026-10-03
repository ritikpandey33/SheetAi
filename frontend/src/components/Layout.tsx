import React, { useEffect, useState } from 'react';
import { useLocation } from 'react-router-dom';
import { TopBar } from './shell/TopBar';
import { SideNav } from './shell/SideNav';
import { useUiStore } from '../stores/uiStore';
import { useProjectStore } from '../stores/projectStore';
import { workflowsSummary } from '../services/workflows';

/**
 * The app frame: top bar, left navigation, page.
 *
 * Every signed-in page sits in it, so sheets and workflows look like one
 * product. Focus mode (sheet page only) removes the frame entirely.
 */
export const Layout = ({ children }: { children: React.ReactNode }) => {
  const focusMode = useUiStore((s) => s.focusMode);
  const sheetOnly = useUiStore((s) => s.sheetOnly);
  const navHidden = useUiStore((s) => s.navHidden);
  const frameless = focusMode || sheetOnly;
  const fetchProjects = useProjectStore((s) => s.fetchProjects);
  const location = useLocation();
  const [waiting, setWaiting] = useState(0);

  useEffect(() => {
    fetchProjects();
  }, [fetchProjects]);

  // Re-read on navigation: cheap, and the count changes as runs are reviewed.
  useEffect(() => {
    workflowsSummary()
      .then((s) => setWaiting(s.waiting))
      .catch(() => setWaiting(0));
  }, [location.pathname]);

  return (
    <div className="flex flex-col h-screen w-full bg-primary overflow-hidden font-sans">
      {!frameless && <TopBar />}
      <div className="flex flex-1 min-h-0 w-full">
        {!frameless && !navHidden && <SideNav waiting={waiting} />}
        <main className="flex flex-1 min-w-0 flex-col overflow-hidden">{children}</main>
      </div>
    </div>
  );
};
