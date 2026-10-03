import { BrowserRouter, Routes, Route } from 'react-router-dom';
import { useEffect } from 'react';
import { LoginPage } from './pages/LoginPage';
import { RegisterPage } from './pages/RegisterPage';
import { SheetPage } from './pages/SheetPage';
import { ProjectsPage } from './pages/ProjectsPage';
import { ProjectPage } from './pages/ProjectPage';
import { SettingsPage } from './pages/SettingsPage';
import { WorkflowsPage } from './pages/WorkflowsPage';
import { RunPage } from './pages/RunPage';
import { ProtectedRoute } from './components/ProtectedRoute';
import { Layout } from './components/Layout';
import UniverTest from './pages/UniverTest';
import BenchPage from './pages/BenchPage';
import WindowedBenchPage from './pages/WindowedBenchPage';
import { useUserStore } from './stores/userStore';

function App() {
  const fetchUser = useUserStore((state) => state.fetchUser);

  // On mount: if there's a token in localStorage, validate it with the backend.
  // This populates the `user` object so ProtectedRoute can correctly allow access.
  // If the token is expired/invalid, fetchUser will clear it and redirect to /login.
  useEffect(() => {
    fetchUser();
  }, [fetchUser]);
  return (
    <BrowserRouter>
      <Routes>
        <Route path="/test" element={<UniverTest />} />
        <Route path="/bench" element={<BenchPage />} />
        <Route path="/bench-windowed" element={<WindowedBenchPage />} />
        <Route path="/login" element={<LoginPage />} />
        <Route path="/register" element={<RegisterPage />} />
        
        {/* Projects: the home screen, then one project */}
        <Route
          path="/"
          element={
            <ProtectedRoute>
              <Layout>
                <ProjectsPage />
              </Layout>
            </ProtectedRoute>
          }
        />
        <Route
          path="/projects/:projectId"
          element={
            <ProtectedRoute>
              <Layout>
                <ProjectPage />
              </Layout>
            </ProtectedRoute>
          }
        />

        {/* Sheet Route */}
        <Route 
          path="/projects/:projectId/sheets/:sheetId" 
          element={
            <ProtectedRoute>
              <Layout>
                <SheetPage />
              </Layout>
            </ProtectedRoute>
          } 
        />
        {/* Workflows: send a file to a workflow and watch it land */}
        {['/workflows', '/workflows/:workflowId'].map((path) => (
          <Route
            key={path}
            path={path}
            element={
              <ProtectedRoute>
                <Layout>
                  <WorkflowsPage />
                </Layout>
              </ProtectedRoute>
            }
          />
        ))}
        {/* One file that came into a workflow: its rows, and what was held and why */}
        <Route
          path="/workflows/:workflowId/runs/:runId"
          element={
            <ProtectedRoute>
              <Layout>
                <RunPage />
              </Layout>
            </ProtectedRoute>
          }
        />
        {/* Settings Route */}
        <Route
          path="/settings"
          element={
            <ProtectedRoute>
              <Layout>
                <SettingsPage />
              </Layout>
            </ProtectedRoute>
          }
        />
      </Routes>
    </BrowserRouter>
  );
}

export default App;
