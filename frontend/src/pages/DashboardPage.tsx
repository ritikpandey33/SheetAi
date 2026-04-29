import React, { useEffect, useState } from 'react';
import { useUserStore } from '../stores/userStore';
import { useProjectStore } from '../stores/projectStore';
import { useNavigate } from 'react-router-dom';
import { FileSpreadsheet, Plus, FileText, ClipboardList, Stethoscope, Users, Receipt, Briefcase } from 'lucide-react';
import api from '../services/api';

const TEMPLATES = [
  {
    id: 'medical_billing',
    title: 'Medical Billing',
    description: 'Patient records, insurance claims, billing status',
    icon: <Stethoscope size={20} className="text-pink-500" />,
    color: 'bg-pink-50',
  },
  {
    id: 'inventory_report',
    title: 'Inventory Report',
    description: 'Stock levels, reorder alerts, supplier tracking',
    icon: <ClipboardList size={20} className="text-orange-500" />,
    color: 'bg-orange-50',
  },
  {
    id: 'invoice_tracker',
    title: 'Invoice Tracker',
    description: 'Outstanding invoices, payment status, totals',
    icon: <Receipt size={20} className="text-blue-500" />,
    color: 'bg-blue-50',
  },
  {
    id: 'crm',
    title: 'CRM / Contacts',
    description: 'Customer list, lead status, follow-up tracking',
    icon: <Users size={20} className="text-purple-500" />,
    color: 'bg-purple-50',
  },
  {
    id: 'hr_records',
    title: 'HR Records',
    description: 'Employee data, attendance, performance tracking',
    icon: <Briefcase size={20} className="text-red-500" />,
    color: 'bg-red-50',
  },
  {
    id: 'expense_tracker',
    title: 'Expense Tracker',
    description: 'Business expenses, categories, monthly totals',
    icon: <FileText size={20} className="text-green-500" />,
    color: 'bg-green-50',
  },
];

interface ConflictState {
  projectName: string;
  projectId: string;
  sheetId: string;
  templateId: string;
}

export const DashboardPage = () => {
  const { user } = useUserStore();
  const { projects, fetchProjects } = useProjectStore();
  const navigate = useNavigate();
  const [loadingTemplate, setLoadingTemplate] = useState<string | null>(null);
  const [conflict, setConflict] = useState<ConflictState | null>(null);

  useEffect(() => {
    fetchProjects();
  }, [fetchProjects]);

  const recentFiles = projects
    .flatMap(p => (p.files || []).map(f => ({ ...f, projectName: p.name, projectId: p.id })))
    .sort((a, b) => new Date(b.created_at).getTime() - new Date(a.created_at).getTime())
    .slice(0, 5);

  const handleTemplateClick = async (templateId: string) => {
    setLoadingTemplate(templateId);
    try {
      const res = await api.post('/api/projects/from-template', { template_id: templateId });
      const { project_id, sheet_id, project_name, existed } = res.data;

      if (existed) {
        setConflict({ projectName: project_name, projectId: project_id, sheetId: sheet_id, templateId });
      } else {
        await fetchProjects(); // Refresh sidebar
        navigate(`/projects/${project_id}/sheets/${sheet_id}`);
      }
    } catch (err) {
      console.error('Template creation failed:', err);
    } finally {
      setLoadingTemplate(null);
    }
  };

  const handleFileClick = (projectId: string, fileId: string) => {
    const project = projects.find(p => p.id === projectId);
    if (!project) return;
    const associatedSheet = project.sheets?.find(s => s.file_id === fileId);
    if (associatedSheet) {
      navigate(`/projects/${projectId}/sheets/${associatedSheet.id}`);
    }
  };

  return (
    <div className="flex-1 overflow-y-auto bg-primary/30 p-8 font-sans">
      <div className="max-w-4xl mx-auto space-y-8">

        {/* Header */}
        <div>
          <h1 className="text-2xl font-bold text-text-primary">
            Good morning, {user?.name ? user.name.split(' ')[0] : 'User'}
          </h1>
          <p className="text-text-secondary mt-1">Start from a template or open a recent file.</p>
        </div>

        {/* Templates Section */}
        <div>
          <h2 className="text-sm font-bold text-text-primary mb-4">Templates</h2>
          <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
            {TEMPLATES.map((template) => (
              <button
                key={template.id}
                onClick={() => handleTemplateClick(template.id)}
                disabled={!!loadingTemplate}
                className="flex flex-col text-left bg-white border border-border rounded-xl p-4 hover:border-accent-green hover:shadow-sm transition-all group disabled:opacity-60 disabled:cursor-wait"
              >
                <div className={`w-10 h-10 rounded-lg ${template.color} flex items-center justify-center mb-3 group-hover:scale-105 transition-transform`}>
                  {loadingTemplate === template.id ? (
                    <div className="w-4 h-4 border-2 border-current border-t-transparent rounded-full animate-spin opacity-50" />
                  ) : (
                    template.icon
                  )}
                </div>
                <h3 className="text-[13px] font-bold text-text-primary mb-1">{template.title}</h3>
                <p className="text-[12px] text-text-muted leading-tight">{template.description}</p>
              </button>
            ))}
          </div>
        </div>

        {/* Recent Files Section */}
        <div>
          <h2 className="text-sm font-bold text-text-primary mb-4">Recent files</h2>
          <div className="bg-white border border-border rounded-xl overflow-hidden flex flex-col">
            {recentFiles.length === 0 ? (
              <div className="p-8 text-center text-text-muted text-[13px]">
                No recent files found. Upload a PDF or start from a template to begin!
              </div>
            ) : (
              recentFiles.map((file, index) => (
                <div
                  key={file.id}
                  onClick={() => handleFileClick(file.projectId, file.id)}
                  className={`flex items-center justify-between p-4 hover:bg-hover cursor-pointer transition-colors ${
                    index !== recentFiles.length - 1 ? 'border-b border-border' : ''
                  }`}
                >
                  <div className="flex items-center gap-3">
                    <div className="w-10 h-10 rounded-lg bg-gray-50 flex items-center justify-center border border-border">
                      <FileSpreadsheet size={20} className="text-text-muted" />
                    </div>
                    <div>
                      <h4 className="text-[13px] font-medium text-text-primary">{file.original_filename}</h4>
                      <p className="text-[12px] text-text-muted mt-0.5">
                        Added {new Date(file.created_at).toLocaleDateString()}
                      </p>
                    </div>
                  </div>
                  <span className="px-2.5 py-1 rounded-full bg-primary text-text-muted text-[11px] border border-border">
                    {file.projectName}
                  </span>
                </div>
              ))
            )}
          </div>
        </div>
      </div>

      {/* ── Template Conflict Modal ── */}
      {conflict && (
        <div className="fixed inset-0 bg-black/40 backdrop-blur-sm flex items-center justify-center z-50 p-4">
          <div className="bg-white rounded-2xl shadow-xl max-w-sm w-full p-6 space-y-4">
            <h3 className="text-[15px] font-bold text-text-primary">Project already exists</h3>
            <p className="text-[13px] text-text-secondary leading-relaxed">
              You already have a project named <strong>"{conflict.projectName}"</strong>. 
              Would you like to open it, or create a brand new project?
            </p>
            <div className="flex flex-col gap-2 pt-1">
              <button
                onClick={() => {
                  setConflict(null);
                  navigate(`/projects/${conflict.projectId}/sheets/${conflict.sheetId}`);
                }}
                className="w-full py-2.5 text-[13px] font-medium text-white bg-text-primary rounded-xl hover:opacity-80 transition-opacity"
              >
                Open existing project
              </button>
              <button
                onClick={async () => {
                  setConflict(null);
                  // Force create a new project by calling a regular project create
                  // and appending a timestamp suffix to avoid name collision
                  const suffix = new Date().toLocaleDateString('en-US', { month: 'short', day: 'numeric' });
                  const res = await api.post('/api/projects', { name: `${conflict.projectName} — ${suffix}` });
                  const projectId = res.data.id;
                  // Then create the template sheet inside it
                  const sheetRes = await api.post('/api/projects/from-template', {
                    template_id: conflict.templateId,
                  });
                  await fetchProjects();
                  navigate(`/projects/${sheetRes.data.project_id}/sheets/${sheetRes.data.sheet_id}`);
                }}
                className="w-full py-2.5 text-[13px] font-medium text-text-secondary border border-border rounded-xl hover:bg-hover transition-colors"
              >
                Create new project
              </button>
              <button
                onClick={() => setConflict(null)}
                className="text-[12px] text-text-muted hover:text-text-primary transition-colors pt-1"
              >
                Cancel
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};


