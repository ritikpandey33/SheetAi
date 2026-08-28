import { create } from 'zustand';
import api from '../services/api';

export interface SheetSummary {
  id: string;
  file_id: string;
  name: string;
  created_at: string;
}

export interface FileSummary {
  id: string;
  original_filename: string;
  parse_status: string;
  table_metadata?: TablePreview[];
  created_at: string;
}

export interface TablePreview {
  index: number;
  name: string;
  headers: string[];
  row_count: number;
  col_count: number;
  preview_rows: string[][];
}

export interface Project {
  id: string;
  name: string;
  created_at: string;
  updated_at: string;
  sheets: SheetSummary[];
  files: FileSummary[];
}

interface ProjectState {
  projects: Project[];
  isLoading: boolean;
  error: string | null;
  
  fetchProjects: () => Promise<void>;
  createProject: (name: string) => Promise<Project | null>;
  deleteProject: (id: string) => Promise<boolean>;
  deleteFile: (id: string) => Promise<boolean>;
}

export const useProjectStore = create<ProjectState>((set) => ({
  projects: [],
  isLoading: false,
  error: null,

  fetchProjects: async () => {
    set({ isLoading: true, error: null });
    try {
      const response = await api.get('/api/projects');
      set({ projects: response.data, isLoading: false });
    } catch (err: any) {
      set({ error: err.response?.data?.detail || 'Failed to fetch projects', isLoading: false });
    }
  },

  createProject: async (name: string) => {
    set({ isLoading: true, error: null });
    try {
      const response = await api.post('/api/projects', { name });
      const newProject = response.data;
      set((state) => ({ 
        projects: [newProject, ...state.projects], 
        isLoading: false 
      }));
      return newProject;
    } catch (err: any) {
      set({ error: err.response?.data?.detail || 'Failed to create project', isLoading: false });
      return null;
    }
  },

  deleteProject: async (id: string) => {
    set({ isLoading: true, error: null });
    try {
      await api.delete(`/api/projects/${id}`);
      set((state) => ({
        projects: state.projects.filter(p => p.id !== id),
        isLoading: false
      }));
      return true;
    } catch (err: any) {
      set({ error: err.response?.data?.detail || 'Failed to delete project', isLoading: false });
      return false;
    }
  },

  // Removes the file AND the sheet built from it — in the sidebar they are one
  // row, so the store prunes both rather than leaving a sheet the UI can no
  // longer show but SheetPage would still happily load.
  deleteFile: async (id: string) => {
    set({ isLoading: true, error: null });
    try {
      await api.delete(`/api/files/${id}`);
      set((state) => ({
        projects: state.projects.map((p) => ({
          ...p,
          files: (p.files || []).filter((f) => f.id !== id),
          sheets: (p.sheets || []).filter((s) => s.file_id !== id),
        })),
        isLoading: false,
      }));
      return true;
    } catch (err: any) {
      set({ error: err.response?.data?.detail || 'Failed to delete file', isLoading: false });
      return false;
    }
  }
}));
