import React, { useState, useRef } from 'react';
import { X, UploadCloud, FileText, Loader2, File as FileIcon } from 'lucide-react';
import api from '../../services/api';

interface UploadModalProps {
  isOpen: boolean;
  onClose: () => void;
  projectId: string | null;
}

export const UploadModal = ({ isOpen, onClose, projectId }: UploadModalProps) => {
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [isUploading, setIsUploading] = useState(false);
  const [error, setError] = useState('');
  const fileInputRef = useRef<HTMLInputElement>(null);

  if (!isOpen) return null;

  const handleFileSelect = (e: React.ChangeEvent<HTMLInputElement>) => {
    if (e.target.files && e.target.files[0]) {
      setSelectedFile(e.target.files[0]);
      setError('');
    }
  };

  const handleUpload = async () => {
    if (!selectedFile || !projectId) return;
    
    setIsUploading(true);
    setError('');
    
    try {
      const formData = new FormData();
      formData.append('file', selectedFile);
      formData.append('project_id', projectId);
      
      const response = await api.post('/api/files/upload', formData, {
        headers: {
          'Content-Type': 'multipart/form-data'
        }
      });
      
      console.log("Upload success:", response.data);
      // For now, close immediately. Later we can add a polling state.
      onClose();
    } catch (err: any) {
      console.error("Upload error:", err);
      setError(err.response?.data?.detail || 'Failed to upload file');
    } finally {
      setIsUploading(false);
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 backdrop-blur-sm">
      <div className="bg-white rounded-xl shadow-lg border border-border w-[400px] overflow-hidden">
        
        {/* Header */}
        <div className="flex items-center justify-between px-4 py-3 border-b border-border bg-primary">
          <h2 className="text-[13px] font-medium text-text-primary flex items-center gap-2">
            <UploadCloud size={16} className="text-accent-green" />
            Upload PDF to Project
          </h2>
          <button 
            onClick={!isUploading ? onClose : undefined}
            disabled={isUploading}
            className={`transition-colors ${isUploading ? 'text-text-muted cursor-not-allowed' : 'text-text-muted hover:text-text-primary'}`}
          >
            <X size={16} />
          </button>
        </div>

        {/* Body */}
        <div className="p-6">
          {!projectId ? (
            <div className="text-center text-[13px] text-text-secondary py-4">
              Please select or create a project first.
            </div>
          ) : (
            <>
              {error && (
                <div className="mb-4 text-xs text-red-500 bg-red-50 p-2 rounded border border-red-100">
                  {error}
                </div>
              )}
              
              {/* Dropzone */}
              <div 
                className={`border-2 border-dashed ${selectedFile ? 'border-accent-green bg-accent-green-light/20' : 'border-border-input bg-primary hover:bg-hover'} rounded-lg p-8 flex flex-col items-center justify-center text-center transition-colors cursor-pointer mb-4`}
                onClick={() => !isUploading && fileInputRef.current?.click()}
              >
                {selectedFile ? (
                  <>
                    <FileIcon size={28} className="text-accent-green mb-2" />
                    <p className="text-[13px] font-medium text-text-primary">
                      {selectedFile.name}
                    </p>
                    <p className="text-[11px] text-text-muted mt-1">
                      {(selectedFile.size / 1024 / 1024).toFixed(2)} MB
                    </p>
                  </>
                ) : (
                  <>
                    <FileText size={28} className="text-text-muted mb-2" />
                    <p className="text-[13px] font-medium text-text-primary">
                      Click to select a PDF
                    </p>
                    <p className="text-[11px] text-text-muted mt-1">
                      only .pdf files supported
                    </p>
                  </>
                )}
                <input 
                  ref={fileInputRef}
                  type="file" 
                  className="hidden" 
                  accept=".pdf" 
                  onChange={handleFileSelect}
                  disabled={isUploading} 
                />
              </div>
              
              {/* Info */}
              <div className="text-[11px] text-text-muted flex gap-2">
                <span className="bg-accent-green-light text-accent-green-text px-2 py-0.5 rounded-[20px] font-medium">
                  Stage 3 Active
                </span>
                Extracting tables via AI
              </div>
            </>
          )}
        </div>

        {/* Footer */}
        <div className="px-4 py-3 border-t border-border bg-primary flex justify-end gap-2">
          <button 
            onClick={onClose}
            disabled={isUploading}
            className="px-3 py-1.5 text-[12.5px] font-medium text-text-secondary hover:bg-hover rounded-[7px] transition-colors disabled:opacity-50"
          >
            Cancel
          </button>
          <button 
            onClick={handleUpload}
            disabled={!selectedFile || isUploading}
            className="flex items-center gap-2 px-3 py-1.5 text-[12.5px] font-medium bg-button-primary text-button-text hover:bg-button-hover rounded-[7px] transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
          >
            {isUploading && <Loader2 size={14} className="animate-spin" />}
            {isUploading ? 'Uploading & Parsing...' : 'Upload Document'}
          </button>
        </div>
      </div>
    </div>
  );
};
