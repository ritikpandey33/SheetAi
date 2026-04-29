import React, { useState } from 'react';
import { ProjectList } from './ProjectList';
import { UploadModal } from './UploadModal';

export const Sidebar = () => {
  const [isUploadModalOpen, setIsUploadModalOpen] = useState(false);
  const [selectedProjectId, setSelectedProjectId] = useState<string | null>(null);

  const handleOpenUpload = (projectId: string) => {
    setSelectedProjectId(projectId);
    setIsUploadModalOpen(true);
  };

  return (
    <>
      <div className="w-[210px] h-full bg-primary border-r border-border flex flex-col font-sans">
        <div className="flex-1 overflow-y-auto py-2">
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
