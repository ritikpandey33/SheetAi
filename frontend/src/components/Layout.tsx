import React from 'react';
import { Sidebar } from './sidebar/Sidebar';

export const Layout = ({ children }: { children: React.ReactNode }) => {
  return (
    <div className="flex h-screen w-full bg-white overflow-hidden font-sans">
      <Sidebar />
      <main className="flex flex-1 min-h-0 flex-col overflow-hidden">
        {children}
      </main>
    </div>
  );
};
