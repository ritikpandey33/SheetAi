import React, { useEffect, useState, useRef, useCallback } from 'react';
import { useProjectStore, type TablePreview } from '../../stores/projectStore';
import { Folder, ChevronRight, ChevronDown, Plus, FileSpreadsheet, MoreHorizontal, Trash2, Upload, RefreshCw } from 'lucide-react';
import { useNavigate, useLocation } from 'react-router-dom';
import { TablePreviewModal } from './TablePreviewModal';
import { ConfirmDialog } from './ConfirmDialog';
import api from '../../services/api';

interface ProjectListProps {
  onUploadClick: (projectId: string) => void;
}

export const ProjectList = ({ onUploadClick }: ProjectListProps) => {
  const { projects, fetchProjects, createProject, deleteProject, deleteFile } = useProjectStore();
  const [expandedProjects, setExpandedProjects] = useState<Record<string, boolean>>({});
  const [isCreating, setIsCreating] = useState(false);
  const [newProjectName, setNewProjectName] = useState('');
  const [menuOpenFor, setMenuOpenFor] = useState<string | null>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const navigate = useNavigate();
  const location = useLocation();

  // Table preview modal state
  const [previewFile, setPreviewFile] = useState<{
    fileId: string;
    fileName: string;
    tables: TablePreview[];
  } | null>(null);

  // Track which files we're polling for status
  const pollingRef = useRef<Set<string>>(new Set());

  // Pending destructive action. Deleting removes the Parquet base file from
  // disk — there is no trash to recover it from — so it goes through a dialog
  // that names what is lost.
  const [confirmTarget, setConfirmTarget] = useState<
    | { kind: 'project'; id: string; name: string }
    | { kind: 'file'; id: string; name: string; projectId: string; sheetIds: string[] }
    | null
  >(null);
  const [deleting, setDeleting] = useState(false);

  useEffect(() => {
    fetchProjects();
  }, [fetchProjects]);

  // Close menu on outside click
  useEffect(() => {
    const handleClickOutside = (e: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) {
        setMenuOpenFor(null);
      }
    };
    document.addEventListener('mousedown', handleClickOutside);
    return () => document.removeEventListener('mousedown', handleClickOutside);
  }, []);

  // Poll for processing files
  const pollFileStatus = useCallback(async (fileId: string, fileName: string) => {
    if (pollingRef.current.has(fileId)) return;
    pollingRef.current.add(fileId);

    const poll = async () => {
      try {
        const response = await api.get(`/api/files/${fileId}/status`);
        const { status, tables } = response.data;

        if (status === 'tables_ready' && tables) {
          pollingRef.current.delete(fileId);
          setPreviewFile({ fileId, fileName, tables });
          fetchProjects(); // Refresh to update status
          return;
        }

        if (status === 'done' || status === 'failed') {
          pollingRef.current.delete(fileId);
          fetchProjects(); // Refresh
          return;
        }

        // Still processing — poll again in 2 seconds
        setTimeout(poll, 2000);
      } catch {
        pollingRef.current.delete(fileId);
      }
    };

    // Start polling after a short delay
    setTimeout(poll, 1500);
  }, [fetchProjects]);

  // Start polling for any files that are pending/processing
  useEffect(() => {
    for (const project of projects) {
      for (const file of project.files || []) {
        if (
          (file.parse_status === 'pending' || file.parse_status === 'processing') &&
          !pollingRef.current.has(file.id)
        ) {
          pollFileStatus(file.id, file.original_filename);
        }
        // If a file is already "tables_ready" and we haven't shown the modal yet
        if (file.parse_status === 'tables_ready' && file.table_metadata && !previewFile) {
          setPreviewFile({
            fileId: file.id,
            fileName: file.original_filename,
            tables: file.table_metadata,
          });
        }
      }
    }
  }, [projects, pollFileStatus, previewFile]);

  const toggleExpand = (projectId: string) => {
    setExpandedProjects(prev => ({
      ...prev,
      [projectId]: !prev[projectId]
    }));
  };

  const handleCreateProject = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newProjectName.trim()) {
      setIsCreating(false);
      return;
    }

    const newProject = await createProject(newProjectName.trim());
    if (newProject) {
      setExpandedProjects(prev => ({
        ...prev,
        [newProject.id]: true
      }));
    }
    setNewProjectName('');
    setIsCreating(false);
  };

  const runDelete = async () => {
    if (!confirmTarget) return;
    setDeleting(true);
    // Navigate away FIRST if the thing being deleted is what's on screen.
    // SheetPage polls rows; leaving it mounted over a deleted sheet turns the
    // grid into a wall of 404s instead of a clean exit.
    const viewingIt =
      confirmTarget.kind === 'project'
        ? location.pathname.includes(confirmTarget.id)
        : confirmTarget.sheetIds.some((id) => location.pathname.includes(id));
    if (viewingIt) {
      navigate(confirmTarget.kind === 'file' ? `/projects/${confirmTarget.projectId}` : '/');
    }

    const ok =
      confirmTarget.kind === 'project'
        ? await deleteProject(confirmTarget.id)
        : await deleteFile(confirmTarget.id);

    setDeleting(false);
    setConfirmTarget(null);
    // A failure leaves the store's error set and the row still there, which is
    // the honest outcome — re-syncing hides a delete that didn't happen.
    if (ok) fetchProjects();
  };

  const handleReprocessFile = async (fileId: string, fileName: string) => {
    setMenuOpenFor(null);
    try {
      await api.post(`/api/files/${fileId}/reprocess`);
      fetchProjects();
      pollFileStatus(fileId, fileName);
    } catch (err: any) {
      console.error('Reprocess failed:', err);
    }
  };

  const handleSheetsCreated = async (sheetId: string, projectId?: string) => {
    const file = previewFile;
    setPreviewFile(null);
    // Refresh FIRST so the sidebar shows the new sheet and the file's updated
    // status ("done") before we navigate away.
    await fetchProjects();
    // Prefer the project_id the backend returned with the created sheet;
    // fall back to scanning the (possibly stale) projects list only if the
    // backend didn't send it.
    const pid =
      projectId ??
      projects.find((p) => (p.files || []).some((f) => f.id === file?.fileId))?.id;
    if (pid) {
      navigate(`/projects/${pid}/sheets/${sheetId}`);
    } else {
      console.error('[ProjectList] Sheet created but no project id resolved — staying put');
    }
  };

  return (
    <div className="mt-6">
      <div className="flex items-center justify-between px-3 mb-1">
        <h3 className="text-[10px] uppercase font-bold text-text-muted tracking-[0.6px]">
          Projects
        </h3>
        <button
          onClick={() => {
            setIsCreating(true);
            setNewProjectName('');
          }}
          className="text-text-muted hover:text-text-primary p-1 rounded-md transition-colors"
          title="New Project"
        >
          <Plus size={14} />
        </button>
      </div>

      {isCreating && (
        <div className="px-3 py-1 mb-2">
          <form onSubmit={handleCreateProject} className="flex items-center gap-1">
            <input
              type="text"
              autoFocus
              value={newProjectName}
              onChange={(e) => setNewProjectName(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Escape') {
                  setIsCreating(false);
                  setNewProjectName('');
                }
              }}
              placeholder="Project name + Enter"
              className="w-full text-[12.5px] px-2 py-1 border border-border-input rounded-[7px] text-text-primary focus:outline-none focus:border-accent-green"
            />
          </form>
        </div>
      )}

      {projects.length === 0 && !isCreating ? (
        <div className="px-4 py-2 text-[12.5px] text-text-muted">
          No projects. Create one!
        </div>
      ) : (
        <div className="space-y-0.5 px-2">
          {projects.map((project) => (
            <div key={project.id}>
              {/* Project Folder Row */}
              <div
                className="group flex items-center justify-between w-full px-2 py-[6px] text-[12.5px] text-text-secondary hover:bg-hover hover:text-text-primary rounded-[7px] cursor-pointer transition-colors relative"
                onClick={() => toggleExpand(project.id)}
              >
                <div className="flex items-center gap-2 overflow-hidden flex-1 min-w-0">
                  <span className="text-text-muted flex-shrink-0">
                    {expandedProjects[project.id] ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                  </span>
                  <Folder size={14} className="text-text-muted flex-shrink-0" />
                  <span className="truncate">{project.name}</span>
                </div>

                {/* 3-dot menu button */}
                <button
                  onClick={(e) => {
                    e.stopPropagation();
                    setMenuOpenFor(menuOpenFor === project.id ? null : project.id);
                  }}
                  className="opacity-0 group-hover:opacity-100 text-text-muted hover:text-text-primary p-0.5 rounded transition-all flex-shrink-0"
                  title="Project options"
                >
                  <MoreHorizontal size={14} />
                </button>

                {/* Dropdown menu */}
                {menuOpenFor === project.id && (
                  <div
                    ref={menuRef}
                    className="absolute right-0 top-full mt-1 z-50 bg-white border border-border rounded-lg shadow-lg py-1 min-w-[160px]"
                    onClick={(e) => e.stopPropagation()}
                  >
                    <button
                      onClick={() => {
                        setMenuOpenFor(null);
                        onUploadClick(project.id);
                        setExpandedProjects(prev => ({ ...prev, [project.id]: true }));
                      }}
                      className="flex items-center gap-2 w-full px-3 py-[6px] text-[12.5px] text-text-secondary hover:bg-hover transition-colors"
                    >
                      <Upload size={13} />
                      Upload file
                    </button>
                    <div className="border-t border-border my-1" />
                    <button
                      onClick={() => {
                        setMenuOpenFor(null);
                        setConfirmTarget({ kind: 'project', id: project.id, name: project.name });
                      }}
                      className="flex items-center gap-2 w-full px-3 py-[6px] text-[12.5px] text-red-500 hover:bg-red-50 transition-colors"
                    >
                      <Trash2 size={13} />
                      Delete project
                    </button>
                  </div>
                )}
              </div>

              {/* Files inside Project */}
              {expandedProjects[project.id] && (
                <div className="pl-8 pr-2 py-1">
                  {(!project.files || project.files.length === 0) ? (
                    <div className="flex flex-col gap-1">
                      <div className="flex items-center gap-2 py-[6px] px-2 text-[12.5px] text-text-muted italic border-l border-border ml-1">
                        No files yet
                      </div>
                      <button
                        onClick={() => onUploadClick(project.id)}
                        className="flex items-center gap-2 py-[6px] px-2 text-[12.5px] text-accent-green hover:text-text-primary border-l border-border ml-1 transition-colors"
                      >
                        <Upload size={12} />
                        Upload a file
                      </button>
                    </div>
                  ) : (
                    <>
                      {project.files.map((file) => {
                        const associatedSheet = project.sheets?.find(s => s.file_id === file.id);
                        const isProcessing = file.parse_status === 'pending' || file.parse_status === 'processing';
                        const isTablesReady = file.parse_status === 'tables_ready';
                        const isFailed = file.parse_status === 'failed';

                        return (
                          <div
                            key={file.id}
                            className="group/file flex items-center justify-between py-[6px] px-2 text-[12.5px] rounded-[7px] border-l border-border ml-1 transition-colors relative"
                          >
                            <div
                              onClick={() => {
                                if (associatedSheet) {
                                  navigate(`/projects/${project.id}/sheets/${associatedSheet.id}`);
                                } else if (isTablesReady) {
                                  // Show preview modal
                                  setPreviewFile({
                                    fileId: file.id,
                                    fileName: file.original_filename,
                                    tables: file.table_metadata || [],
                                  });
                                }
                              }}
                              className={`flex items-center gap-2 overflow-hidden flex-1 min-w-0
                                ${associatedSheet ? 'text-text-secondary hover:text-text-primary cursor-pointer' :
                                  isTablesReady ? 'text-accent-green cursor-pointer' :
                                  'text-text-muted cursor-not-allowed'}
                              `}
                            >
                              <FileSpreadsheet size={13} className={`${associatedSheet ? 'text-accent-green' : 'text-text-muted'} flex-shrink-0`} />
                              <span className="truncate">{file.original_filename}</span>
                            </div>

                            {/* Status badges */}
                            {isProcessing && (
                              <span className="text-[10px] bg-accent-blue-light text-accent-blue-text px-1.5 py-0.5 rounded-full ml-2 flex-shrink-0 animate-pulse">
                                Processing...
                              </span>
                            )}
                            {isTablesReady && (
                              <button
                                onClick={() => {
                                  setPreviewFile({
                                    fileId: file.id,
                                    fileName: file.original_filename,
                                    tables: file.table_metadata || [],
                                  });
                                }}
                                className="text-[10px] bg-green-100 text-green-700 px-1.5 py-0.5 rounded-full ml-2 flex-shrink-0 cursor-pointer hover:bg-green-200 transition-colors"
                              >
                                Select tables
                              </button>
                            )}
                            {isFailed && (
                              <span className="text-[10px] bg-red-100 text-red-600 px-1.5 py-0.5 rounded-full ml-2 flex-shrink-0">
                                Failed
                              </span>
                            )}

                            {/* Re-process button (on hover) */}
                            {(isFailed || associatedSheet) && (
                              <button
                                onClick={(e) => {
                                  e.stopPropagation();
                                  handleReprocessFile(file.id, file.original_filename);
                                }}
                                className="opacity-0 group-hover/file:opacity-100 text-text-muted hover:text-accent-green p-0.5 rounded transition-all flex-shrink-0 ml-1"
                                title="Re-process file"
                              >
                                <RefreshCw size={12} />
                              </button>
                            )}

                            {/* Delete. Shown for EVERY file, including one that
                                failed to parse or is still processing — a bad
                                upload is exactly the thing users most want to
                                get rid of, and until now the only way was to
                                delete the whole project. */}
                            <button
                              onClick={(e) => {
                                e.stopPropagation();
                                setConfirmTarget({
                                  kind: 'file',
                                  id: file.id,
                                  name: file.original_filename,
                                  projectId: project.id,
                                  sheetIds: (project.sheets || [])
                                    .filter((sh) => sh.file_id === file.id)
                                    .map((sh) => sh.id),
                                });
                              }}
                              className="opacity-0 group-hover/file:opacity-100 text-text-muted hover:text-red-500 p-0.5 rounded transition-all flex-shrink-0 ml-0.5"
                              title="Delete file"
                            >
                              <Trash2 size={12} />
                            </button>
                          </div>
                        );
                      })}

                      {/* Upload more files option */}
                      <button
                        onClick={() => onUploadClick(project.id)}
                        className="flex items-center gap-2 py-[6px] px-2 text-[12.5px] text-text-muted hover:text-accent-green border-l border-border ml-1 transition-colors mt-0.5"
                      >
                        <Plus size={12} />
                        Add file
                      </button>
                    </>
                  )}
                </div>
              )}
            </div>
          ))}
        </div>
      )}

      {confirmTarget && (
        <ConfirmDialog
          title={confirmTarget.kind === 'project' ? 'Delete project?' : 'Delete file?'}
          busy={deleting}
          onCancel={() => setConfirmTarget(null)}
          onConfirm={runDelete}
          body={
            confirmTarget.kind === 'project' ? (
              <>
                <span className="font-medium text-text-primary">{confirmTarget.name}</span> and
                every file, sheet, chat and change inside it will be permanently deleted. This
                cannot be undone.
              </>
            ) : (
              <>
                <span className="font-medium text-text-primary">{confirmTarget.name}</span>
                {confirmTarget.sheetIds.length > 0
                  ? ', its sheet, and every change and chat on that sheet'
                  : ''}{' '}
                will be permanently deleted. This cannot be undone.
              </>
            )
          }
        />
      )}

      {/* Table Preview Modal */}
      {previewFile && (
        <TablePreviewModal
          fileId={previewFile.fileId}
          fileName={previewFile.fileName}
          tables={previewFile.tables}
          onClose={() => setPreviewFile(null)}
          onSheetsCreated={handleSheetsCreated}
        />
      )}
    </div>
  );
};
