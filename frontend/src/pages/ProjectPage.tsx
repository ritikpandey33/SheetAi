/**
 * One project: its files and the sheets built from them.
 *
 * A file is what was uploaded; a sheet is the table SheetAI made from it. For a
 * spreadsheet upload they appear together. A PDF is first read in the
 * background, then the user picks which of its tables become sheets — that
 * step is followed here (status polling, "Select tables").
 */
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import {
  FileSpreadsheet,
  FileText,
  FolderClosed,
  Loader2,
  RefreshCw,
  Trash2,
  Upload,
  Workflow as WorkflowIcon,
} from 'lucide-react';
import { useProjectStore, type TablePreview } from '../stores/projectStore';
import { UploadModal } from '../components/sidebar/UploadModal';
import { TablePreviewModal } from '../components/sidebar/TablePreviewModal';
import { ConfirmDialog } from '../components/sidebar/ConfirmDialog';
import { listWorkflows, type Workflow } from '../services/workflows';
import api from '../services/api';

type Confirm =
  | { kind: 'project'; id: string; name: string }
  | { kind: 'file'; id: string; name: string; sheetIds: string[] };

const when = (iso: string) =>
  new Date(iso.endsWith('Z') ? iso : `${iso}Z`).toLocaleDateString(undefined, {
    day: 'numeric',
    month: 'short',
    year: 'numeric',
  });

export const ProjectPage = () => {
  const { projectId } = useParams();
  const navigate = useNavigate();
  const { projects, fetchProjects, deleteProject, deleteFile } = useProjectStore();
  const project = projects.find((p) => p.id === projectId);

  const [uploadOpen, setUploadOpen] = useState(false);
  const [preview, setPreview] = useState<{ fileId: string; fileName: string; tables: TablePreview[] } | null>(null);
  const [confirm, setConfirm] = useState<Confirm | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [workflows, setWorkflows] = useState<Workflow[]>([]);
  const polling = useRef<Set<string>>(new Set());

  useEffect(() => {
    fetchProjects();
    listWorkflows().then(setWorkflows).catch(() => undefined);
  }, [fetchProjects]);

  // Follow a PDF being read until its tables are ready (or it fails).
  const poll = useCallback(
    (fileId: string, fileName: string) => {
      if (polling.current.has(fileId)) return;
      polling.current.add(fileId);
      const tick = async () => {
        try {
          const { status, tables } = (await api.get(`/api/files/${fileId}/status`)).data;
          if (status === 'tables_ready' && tables) {
            polling.current.delete(fileId);
            setPreview({ fileId, fileName, tables });
            fetchProjects();
            return;
          }
          if (status === 'done' || status === 'failed') {
            polling.current.delete(fileId);
            fetchProjects();
            return;
          }
          setTimeout(tick, 2000);
        } catch {
          polling.current.delete(fileId);
        }
      };
      setTimeout(tick, 1500);
    },
    [fetchProjects]
  );

  useEffect(() => {
    for (const f of project?.files || []) {
      if (f.parse_status === 'pending' || f.parse_status === 'processing') poll(f.id, f.original_filename);
    }
  }, [project, poll]);

  const fedBy = useMemo(() => {
    const out: Record<string, Workflow[]> = {};
    for (const w of workflows) {
      if (w.kind !== 'pipeline') continue;
      for (const t of w.targets) (out[t.sheet_id] ||= []).push(w);
    }
    return out;
  }, [workflows]);

  const runDelete = async () => {
    if (!confirm) return;
    setDeleting(true);
    const ok = confirm.kind === 'project' ? await deleteProject(confirm.id) : await deleteFile(confirm.id);
    setDeleting(false);
    setConfirm(null);
    if (ok && confirm.kind === 'project') navigate('/');
    else if (ok) fetchProjects();
  };

  const reprocess = async (fileId: string, fileName: string) => {
    await api.post(`/api/files/${fileId}/reprocess`).catch(() => undefined);
    await fetchProjects();
    poll(fileId, fileName);
  };

  if (!project) {
    return (
      <div className="flex-1 flex items-center justify-center text-[13px] text-text-muted">
        {projects.length ? 'This project does not exist, or was deleted.' : 'Loading…'}
      </div>
    );
  }

  const files = [...(project.files || [])].sort(
    (a, b) => new Date(b.created_at).getTime() - new Date(a.created_at).getTime()
  );
  // Sheets with no file behind them (templates, AI-created) still belong here.
  const loose = (project.sheets || []).filter((s) => !s.file_id);

  const Row = ({
    icon,
    name,
    sub,
    status,
    feeds,
    onOpen,
    actions,
  }: {
    icon: ReactNode;
    name: string;
    sub: string;
    status: ReactNode;
    feeds: Workflow[];
    onOpen?: () => void;
    actions: ReactNode;
  }) => (
    <div className="group grid grid-cols-[minmax(0,1fr)_200px_220px_88px] items-center gap-4 px-5 py-3.5 border-t border-border first:border-t-0 hover:bg-primary/60">
      <button
        onClick={onOpen}
        disabled={!onOpen}
        className="flex items-center gap-3 min-w-0 text-left disabled:cursor-default"
      >
        <span className="w-9 h-9 rounded-lg bg-primary flex items-center justify-center shrink-0">{icon}</span>
        <span className="min-w-0">
          <span className={`block text-[13.5px] font-medium truncate ${onOpen ? 'text-text-primary group-hover:text-brand' : 'text-text-secondary'}`}>
            {name}
          </span>
          <span className="block text-[12px] text-text-muted truncate">{sub}</span>
        </span>
      </button>
      <div className="text-[12.5px]">{status}</div>
      <div className="text-[12px] min-w-0">
        {feeds.length ? (
          feeds.map((w) => (
            <button
              key={w.id}
              onClick={() => navigate(`/workflows/${w.id}`)}
              className="flex items-center gap-1.5 text-brand-text hover:underline truncate max-w-full"
            >
              <WorkflowIcon size={12} className="shrink-0" />
              <span className="truncate">{w.name}</span>
            </button>
          ))
        ) : (
          <span className="text-text-muted">—</span>
        )}
      </div>
      <div className="flex justify-end gap-1 opacity-0 group-hover:opacity-100">{actions}</div>
    </div>
  );

  return (
    <div className="flex-1 overflow-y-auto">
      <div className="max-w-[1120px] mx-auto px-8 py-8">
        <div className="text-[12.5px] text-text-muted mb-1">
          <button onClick={() => navigate('/')} className="hover:text-text-primary">Projects</button>
          <span className="mx-1.5">›</span>
          <span className="text-text-secondary">{project.name}</span>
        </div>
        <div className="flex items-end gap-3">
          <div className="flex-1 min-w-0">
            <h1 className="text-[26px] font-semibold text-text-primary leading-tight truncate">{project.name}</h1>
            <p className="text-[13.5px] text-text-secondary mt-1">
              {(project.sheets || []).length} sheet{(project.sheets || []).length === 1 ? '' : 's'} ·{' '}
              {files.length} file{files.length === 1 ? '' : 's'}
            </p>
          </div>
          <button
            onClick={() => setConfirm({ kind: 'project', id: project.id, name: project.name })}
            className="h-10 px-3 rounded-lg border border-border bg-white text-[13px] text-text-secondary hover:text-accent-red-text hover:border-accent-red-text/40"
          >
            Delete project
          </button>
          <button
            onClick={() => setUploadOpen(true)}
            className="flex items-center gap-1.5 h-10 px-4 rounded-lg bg-brand text-white text-[13px] font-medium hover:bg-brand-hover"
          >
            <Upload size={15} /> Add file
          </button>
        </div>

        <div className="mt-6 bg-white border border-border rounded-xl overflow-hidden">
          <div className="grid grid-cols-[minmax(0,1fr)_200px_220px_88px] gap-4 px-5 py-2.5 bg-primary text-[11px] font-semibold tracking-[0.04em] text-text-muted uppercase">
            <span>Sheet / file</span>
            <span>Status</span>
            <span>Filled by workflow</span>
            <span />
          </div>

          {files.length === 0 && loose.length === 0 ? (
            <div className="px-6 py-12 text-center">
              <FolderClosed size={26} className="mx-auto text-text-muted" />
              <div className="text-[14px] font-medium text-text-primary mt-3">This project is empty</div>
              <div className="text-[12.5px] text-text-secondary mt-1">
                Add a spreadsheet (.csv, .xlsx) or a PDF to start.
              </div>
              <button
                onClick={() => setUploadOpen(true)}
                className="mt-4 h-9 px-4 rounded-lg bg-brand text-white text-[13px] font-medium"
              >
                Add file
              </button>
            </div>
          ) : (
            <>
              {files.map((f) => {
                const sheets = (project.sheets || []).filter((s) => s.file_id === f.id);
                const sheet = sheets[0];
                const isPdf = /\.(pdf|png|jpe?g|webp)$/i.test(f.original_filename);
                const processing = f.parse_status === 'pending' || f.parse_status === 'processing';
                const tablesReady = f.parse_status === 'tables_ready';
                const failed = f.parse_status === 'failed';
                const status = processing ? (
                  <span className="flex items-center gap-1.5 text-brand-text">
                    <Loader2 size={13} className="animate-spin" /> Reading the document…
                  </span>
                ) : tablesReady ? (
                  <button
                    onClick={() =>
                      setPreview({ fileId: f.id, fileName: f.original_filename, tables: f.table_metadata || [] })
                    }
                    className="text-[12px] font-medium bg-accent-green-light text-accent-green-text rounded-full px-2.5 py-1"
                  >
                    Tables found — choose
                  </button>
                ) : failed ? (
                  <span className="text-[12px] font-medium bg-accent-red-bg text-accent-red-text rounded-full px-2.5 py-1">
                    Couldn't read it
                  </span>
                ) : sheet ? (
                  <span className="text-text-secondary">Ready</span>
                ) : (
                  <span className="text-text-muted">No sheet</span>
                );
                return (
                  <Row
                    key={f.id}
                    icon={
                      isPdf ? (
                        <FileText size={17} className="text-accent-red-text" />
                      ) : (
                        <FileSpreadsheet size={17} className="text-accent-green" />
                      )
                    }
                    name={sheet ? sheet.name : f.original_filename}
                    sub={`${sheet ? `${f.original_filename} · ` : ''}added ${when(f.created_at)}`}
                    status={status}
                    feeds={sheets.flatMap((s) => fedBy[s.id] || [])}
                    onOpen={sheet ? () => navigate(`/projects/${project.id}/sheets/${sheet.id}`) : undefined}
                    actions={
                      <>
                        {(failed || isPdf) && !processing && (
                          <button
                            onClick={() => reprocess(f.id, f.original_filename)}
                            className="p-1.5 rounded-md text-text-muted hover:text-brand hover:bg-hover"
                            title="Read the file again"
                          >
                            <RefreshCw size={14} />
                          </button>
                        )}
                        <button
                          onClick={() =>
                            setConfirm({
                              kind: 'file',
                              id: f.id,
                              name: f.original_filename,
                              sheetIds: sheets.map((s) => s.id),
                            })
                          }
                          className="p-1.5 rounded-md text-text-muted hover:text-accent-red-text hover:bg-accent-red-bg"
                          title="Delete file"
                        >
                          <Trash2 size={14} />
                        </button>
                      </>
                    }
                  />
                );
              })}
              {loose.map((s) => (
                <Row
                  key={s.id}
                  icon={<FileSpreadsheet size={17} className="text-accent-green" />}
                  name={s.name}
                  sub={`created ${when(s.created_at)}`}
                  status={<span className="text-text-secondary">Ready</span>}
                  feeds={fedBy[s.id] || []}
                  onOpen={() => navigate(`/projects/${project.id}/sheets/${s.id}`)}
                  actions={null}
                />
              ))}
            </>
          )}
        </div>
      </div>

      <UploadModal isOpen={uploadOpen} onClose={() => setUploadOpen(false)} projectId={project.id} />

      {preview && (
        <TablePreviewModal
          fileId={preview.fileId}
          fileName={preview.fileName}
          tables={preview.tables}
          onClose={() => setPreview(null)}
          onSheetsCreated={async (sheetId, pid) => {
            setPreview(null);
            await fetchProjects();
            navigate(`/projects/${pid ?? project.id}/sheets/${sheetId}`);
          }}
        />
      )}

      {confirm && (
        <ConfirmDialog
          title={confirm.kind === 'project' ? 'Delete project?' : 'Delete file?'}
          busy={deleting}
          onCancel={() => setConfirm(null)}
          onConfirm={runDelete}
          body={
            confirm.kind === 'project' ? (
              <>
                <span className="font-medium text-text-primary">{confirm.name}</span> and every file,
                sheet, chat and change inside it will be permanently deleted. This cannot be undone.
              </>
            ) : (
              <>
                <span className="font-medium text-text-primary">{confirm.name}</span>
                {confirm.sheetIds.length > 0 ? ', its sheet, and every change and chat on that sheet' : ''}{' '}
                will be permanently deleted. This cannot be undone.
              </>
            )
          }
        />
      )}
    </div>
  );
};
