import React, { useState, useRef } from 'react';
import { useNavigate } from 'react-router-dom';
import { X, UploadCloud, FileText, Loader2, File as FileIcon } from 'lucide-react';
import api from '../../services/api';
import { useProjectStore } from '../../stores/projectStore';
import {
  parseSpreadsheetFile,
  isSpreadsheetFile,
  spreadsheetFileType,
  SpreadsheetImportError,
} from '../../services/spreadsheetImport';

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
  const fetchProjects = useProjectStore((s) => s.fetchProjects);
  const navigate = useNavigate();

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
      if (spreadsheetFileType(selectedFile.name) === 'csv') {
        // ── CSV: send the RAW file. The server streams it into DuckDB and
        // writes a columnar base file keyed by __rowid. Nothing here parses
        // the file or builds a snapshot — that path inflated a 12 MB CSV into
        // a 39 MB JSON POST and died on the single JSONB insert.
        const baseForm = new FormData();
        baseForm.append('file', selectedFile);
        baseForm.append('project_id', projectId);

        const response = await api.post('/api/files/import-base', baseForm, {
          headers: { 'Content-Type': 'multipart/form-data' },
        });
        setSelectedFile(null);
        await fetchProjects();
        onClose();
        navigate(`/projects/${response.data.project_id}/sheets/${response.data.sheet_id}`);
        return;
      }

      if (isSpreadsheetFile(selectedFile.name)) {
        // ── XLSX/XLS: still parsed HERE in the browser (SheetJS) into a
        // snapshot. Bounded by MAX_IMPORT_CELLS; moves to the base-file path
        // once there is an XLSX→CSV conversion step.
        const { snapshot } = await parseSpreadsheetFile(selectedFile);
        const response = await api.post('/api/files/import-sheet', {
          project_id: projectId,
          filename: selectedFile.name,
          file_type: spreadsheetFileType(selectedFile.name),
          sheet_data: snapshot,
        });
        setSelectedFile(null);
        await fetchProjects();
        onClose();
        navigate(`/projects/${response.data.project_id}/sheets/${response.data.sheet_id}`);
        return;
      }

      // ── PDF: existing server-side parse + table-detection flow
      const formData = new FormData();
      formData.append('file', selectedFile);
      formData.append('project_id', projectId);

      const response = await api.post('/api/files/upload', formData, {
        headers: {
          'Content-Type': 'multipart/form-data'
        }
      });

      console.log("Upload success:", response.data);
      setSelectedFile(null);
      // Refresh the projects store so the new file appears in the sidebar
      // immediately AND ProjectList's status-polling effect picks it up —
      // without this the file (and the eventual "Tables Detected" modal)
      // only shows after a manual page refresh.
      await fetchProjects();
      onClose();
    } catch (err: any) {
      console.error("Upload error:", err);
      if (err instanceof SpreadsheetImportError) {
        setError(err.message);
      } else {
        setError(err.response?.data?.detail || 'Failed to upload file');
      }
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
            Upload file to Project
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
                      Click to select a file
                    </p>
                    <p className="text-[11px] text-text-muted mt-1">
                      Excel / CSV import instantly · PDF tables are auto-detected
                    </p>
                  </>
                )}
                <input
                  ref={fileInputRef}
                  type="file"
                  className="hidden"
                  accept=".pdf,.xlsx,.xls,.csv"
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
            {isUploading
              ? (selectedFile && isSpreadsheetFile(selectedFile.name) ? 'Importing…' : 'Uploading & Parsing...')
              : 'Upload Document'}
          </button>
        </div>
      </div>
    </div>
  );
};
