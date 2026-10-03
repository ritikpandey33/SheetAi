/**
 * Projects — the home screen. Every project, a way to create one, and a way
 * into each. Replaces the old dashboard; its templates live here now.
 */
import { useEffect, useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  Briefcase,
  ClipboardList,
  FileSpreadsheet,
  FileText,
  FolderClosed,
  Plus,
  Receipt,
  Stethoscope,
  Users,
  Workflow as WorkflowIcon,
} from 'lucide-react';
import { useProjectStore } from '../stores/projectStore';
import { listWorkflows, type Workflow } from '../services/workflows';
import api from '../services/api';

const TEMPLATES = [
  { id: 'medical_billing', title: 'Medical Billing', description: 'Patient records, claims, billing status', icon: Stethoscope },
  { id: 'inventory_report', title: 'Inventory Report', description: 'Stock levels, reorder alerts, suppliers', icon: ClipboardList },
  { id: 'invoice_tracker', title: 'Invoice Tracker', description: 'Outstanding invoices, payment status', icon: Receipt },
  { id: 'crm', title: 'CRM / Contacts', description: 'Customers, lead status, follow-ups', icon: Users },
  { id: 'hr_records', title: 'HR Records', description: 'Employees, attendance, performance', icon: Briefcase },
  { id: 'expense_tracker', title: 'Expense Tracker', description: 'Expenses, categories, monthly totals', icon: FileText },
];

const ago = (iso: string) => {
  const d = new Date(iso.endsWith('Z') ? iso : `${iso}Z`);
  const mins = Math.round((Date.now() - d.getTime()) / 60000);
  if (mins < 60) return `${Math.max(1, mins)} min ago`;
  const hrs = Math.round(mins / 60);
  if (hrs < 24) return `${hrs} h ago`;
  const days = Math.round(hrs / 24);
  if (days < 30) return `${days} day${days === 1 ? '' : 's'} ago`;
  return d.toLocaleDateString();
};

export const ProjectsPage = () => {
  const { projects, fetchProjects, createProject, isLoading } = useProjectStore();
  const navigate = useNavigate();
  const [workflows, setWorkflows] = useState<Workflow[]>([]);
  const [creating, setCreating] = useState(false);
  const [name, setName] = useState('');
  const [busyTemplate, setBusyTemplate] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    fetchProjects();
    listWorkflows().then(setWorkflows).catch(() => undefined);
  }, [fetchProjects]);

  // Which workflows fill a sheet in each project.
  const feedsByProject = useMemo(() => {
    const out: Record<string, Workflow[]> = {};
    for (const p of projects) {
      const ids = new Set((p.sheets || []).map((s) => s.id));
      out[p.id] = workflows.filter(
        (w) => w.kind === 'pipeline' && w.targets.some((t) => ids.has(t.sheet_id))
      );
    }
    return out;
  }, [projects, workflows]);

  const submit = async () => {
    if (!name.trim()) return;
    const p = await createProject(name.trim());
    if (p) {
      setCreating(false);
      setName('');
      navigate(`/projects/${p.id}`);
    }
  };

  const fromTemplate = async (templateId: string) => {
    setBusyTemplate(templateId);
    setError(null);
    try {
      const res = await api.post('/api/projects/from-template', { template_id: templateId });
      const { project_id, sheet_id } = res.data;
      // An existing project with that template's name is opened rather than
      // duplicated; either way the user lands on the sheet.
      await fetchProjects();
      navigate(`/projects/${project_id}/sheets/${sheet_id}`);
    } catch (e: any) {
      setError(e?.response?.data?.detail || 'Could not create that template');
    } finally {
      setBusyTemplate(null);
    }
  };

  const sorted = [...projects].sort(
    (a, b) => new Date(b.updated_at).getTime() - new Date(a.updated_at).getTime()
  );

  return (
    <div className="flex-1 overflow-y-auto">
      <div className="px-9 py-7 max-w-[1680px]">
        <div className="text-[12.5px] text-text-muted mb-1">Projects</div>
        <div className="flex items-end gap-4">
          <div className="flex-1">
            <h1 className="text-[26px] font-semibold text-text-primary leading-tight">Projects</h1>
            <p className="text-[13.5px] text-text-secondary mt-1">
              Each project holds your sheets and the files they came from. Open one to work in it.
            </p>
          </div>
          <button
            onClick={() => setCreating(true)}
            className="flex items-center gap-1.5 h-10 px-4 rounded-lg bg-brand text-white text-[13px] font-medium hover:bg-brand-hover"
          >
            <Plus size={16} /> New project
          </button>
        </div>

        {creating && (
          <div className="mt-5 flex items-center gap-2 bg-white border border-border rounded-xl p-3">
            <FolderClosed size={18} className="text-text-muted ml-1" />
            <input
              autoFocus
              value={name}
              onChange={(e) => setName(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter') submit();
                if (e.key === 'Escape') setCreating(false);
              }}
              placeholder="Project name, e.g. Purchases FY26"
              className="flex-1 h-9 text-[13.5px] outline-none"
            />
            <button
              onClick={submit}
              disabled={!name.trim() || isLoading}
              className="h-9 px-4 rounded-lg bg-brand text-white text-[13px] font-medium disabled:opacity-40"
            >
              Create
            </button>
            <button
              onClick={() => setCreating(false)}
              className="h-9 px-3 rounded-lg text-[13px] text-text-secondary hover:bg-hover"
            >
              Cancel
            </button>
          </div>
        )}

        {error && (
          <div className="mt-4 text-[12.5px] text-accent-red-text bg-accent-red-bg rounded-lg px-3 py-2">
            {error}
          </div>
        )}

        {/* Projects */}
        {sorted.length === 0 ? (
          <div className="mt-6 bg-white border border-border rounded-xl px-6 py-12 text-center">
            <FolderClosed size={28} className="mx-auto text-text-muted" />
            <div className="text-[15px] font-medium text-text-primary mt-3">No projects yet</div>
            <div className="text-[13px] text-text-secondary mt-1">
              Create one, or start from a template below.
            </div>
          </div>
        ) : (
          <div className="mt-6 grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 2xl:grid-cols-4 gap-4">
            {sorted.map((p) => {
              const sheets = p.sheets || [];
              const feeds = feedsByProject[p.id] || [];
              return (
                <button
                  key={p.id}
                  onClick={() => navigate(`/projects/${p.id}`)}
                  className="text-left bg-white border border-border rounded-xl p-5 hover:border-brand hover:shadow-sm transition-all"
                >
                  <div className="flex items-start gap-3">
                    <span className="w-10 h-10 rounded-lg bg-brand-light flex items-center justify-center shrink-0">
                      <FolderClosed size={18} className="text-brand" />
                    </span>
                    <div className="min-w-0 flex-1">
                      <div className="text-[15px] font-semibold text-text-primary truncate">{p.name}</div>
                      <div className="text-[12px] text-text-muted mt-0.5">Updated {ago(p.updated_at)}</div>
                    </div>
                  </div>
                  <div className="flex items-center gap-4 mt-4 text-[12.5px] text-text-secondary">
                    <span className="flex items-center gap-1.5">
                      <FileSpreadsheet size={14} className="text-accent-green" />
                      {sheets.length} sheet{sheets.length === 1 ? '' : 's'}
                    </span>
                    <span>
                      {(p.files || []).length} file{(p.files || []).length === 1 ? '' : 's'}
                    </span>
                  </div>
                  {sheets.length > 0 && (
                    <div className="mt-3 text-[12px] text-text-muted truncate">
                      {sheets.slice(0, 3).map((s) => s.name).join(' · ')}
                      {sheets.length > 3 ? ` · +${sheets.length - 3}` : ''}
                    </div>
                  )}
                  {feeds.length > 0 && (
                    <div className="mt-3 flex items-center gap-1.5 text-[12px] text-brand-text">
                      <WorkflowIcon size={13} />
                      <span className="truncate">
                        Filled by {feeds.map((w) => w.name).join(', ')}
                      </span>
                    </div>
                  )}
                </button>
              );
            })}
          </div>
        )}

        {/* Templates */}
        <div className="mt-10">
          <h2 className="text-[14px] font-semibold text-text-primary">Start from a template</h2>
          <p className="text-[12.5px] text-text-muted mt-0.5">A new project with a ready-made sheet.</p>
          <div className="mt-4 grid grid-cols-2 md:grid-cols-3 gap-3">
            {TEMPLATES.map((t) => (
              <button
                key={t.id}
                onClick={() => fromTemplate(t.id)}
                disabled={!!busyTemplate}
                className="flex items-start gap-3 text-left bg-white border border-border rounded-xl p-4 hover:border-brand transition-colors disabled:opacity-60"
              >
                <span className="w-9 h-9 rounded-lg bg-primary flex items-center justify-center shrink-0">
                  {busyTemplate === t.id ? (
                    <span className="w-4 h-4 border-2 border-brand border-t-transparent rounded-full animate-spin" />
                  ) : (
                    <t.icon size={17} className="text-text-secondary" />
                  )}
                </span>
                <span>
                  <span className="block text-[13px] font-medium text-text-primary">{t.title}</span>
                  <span className="block text-[12px] text-text-muted mt-0.5">{t.description}</span>
                </span>
              </button>
            ))}
          </div>
        </div>
      </div>
    </div>
  );
};
