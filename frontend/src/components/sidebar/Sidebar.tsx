import React, { useState } from 'react';
import { useUserStore } from '../../stores/userStore';
import { ProjectList } from './ProjectList';
import { UploadModal } from './UploadModal';
import { LayoutDashboard, Settings, LogOut } from 'lucide-react';

export const Sidebar = () => {
  const { user, logout } = useUserStore();
  const [isUploadModalOpen, setIsUploadModalOpen] = useState(false);
  const [selectedProjectId, setSelectedProjectId] = useState<string | null>(null);

  const handleOpenUpload = (projectId: string) => {
    setSelectedProjectId(projectId);
    setIsUploadModalOpen(true);
  };

  return (
    <>
      <div className="w-[210px] h-screen bg-primary border-r border-border flex flex-col font-sans">
        {/* User Profile Header */}
        <div className="p-4 border-b border-border flex items-center justify-between">
          <div className="flex items-center gap-2 overflow-hidden">
            <div className="w-6 h-6 rounded bg-accent-green flex items-center justify-center flex-shrink-0">
              <span className="text-white font-bold text-[11px]">
                {user?.name?.charAt(0).toUpperCase() || 'U'}
              </span>
            </div>
            <span className="text-[13px] font-medium text-text-primary truncate">
              {user?.name || 'User'}
            </span>
          </div>
          <button 
            onClick={logout}
            className="text-text-muted hover:text-accent-red-text transition-colors"
            title="Log out"
          >
            <LogOut size={14} />
          </button>
        </div>

        {/* Main Navigation */}
        <div className="flex-1 overflow-y-auto py-4">
          <div className="px-2 space-y-0.5">
            <button className="w-full flex items-center gap-2 px-2 py-[6px] text-[12.5px] font-medium text-text-primary bg-active rounded-[7px]">
              <LayoutDashboard size={14} className="text-text-muted" />
              Dashboard
            </button>
            <button className="w-full flex items-center gap-2 px-2 py-[6px] text-[12.5px] text-text-secondary hover:bg-hover hover:text-text-primary rounded-[7px] transition-colors">
              <Settings size={14} className="text-text-muted" />
              Settings
            </button>
          </div>

          <ProjectList onUploadClick={handleOpenUpload} />
        </div>
      </div>

      <UploadModal 
        isOpen={isUploadModalOpen} 
        onClose={() => setIsUploadModalOpen(false)} 
        projectId={selectedProjectId}
      />
    </>
  );
};
